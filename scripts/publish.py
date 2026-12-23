#!/usr/bin/env python3
"""Make the package release match main.

Git is the desired state and the GitHub release is the actual state. This compares the version
each packages/<name>/ would produce with the live pacman database, builds what differs, removes
what no longer has a folder, and uploads the result. It never looks at what a push changed, so
whatever a failed, cancelled or dropped run left undone is picked up by the next one.

It runs on the host: a GitHub runner, or your own machine with --dry-run. Everything specific
to Arch happens in clean containers, through scripts/container.sh.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

REPO_NAME = "sphiment"  # the [section] name in pacman.conf
ARCH = "x86_64"  # also the tag of the release that holds the packages
IMAGE = "docker.io/library/archlinux:base-devel"

ROOT = Path(__file__).resolve().parent.parent
ENGINE = os.environ.get("CONTAINER_ENGINE", "docker")
DATABASES = ("files", "db")  # in upload and swap order; see Release.settle


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, text=True, stdout=subprocess.PIPE).stdout


class Release:
    """The GitHub release whose assets are the pacman repo."""

    def __init__(self, slug: str, *, create: bool) -> None:
        self.slug = slug
        self.assets: dict[str, str] = {}  # name -> id, complete uploads only
        self.partial: dict[str, str] = {}  # the same for uploads that were cut short
        self.id = ""
        found = subprocess.run(
            ["gh", "api", f"repos/{slug}/releases/tags/{ARCH}", "--jq", ".id"],
            text=True,
            capture_output=True,
        )
        if found.returncode == 0:
            self.id = found.stdout.strip()
        elif "HTTP 404" not in found.stderr:
            sys.exit(found.stderr)
        elif create:
            notes = (
                f"The `{REPO_NAME}` pacman repository for {ARCH}. The publish workflow manages "
                "every file here; anything added by hand is deleted on the next run."
            )
            url = gh(
                "release", "create", ARCH, "--repo", slug, "--title", REPO_NAME, "--notes", notes
            )
            print(f"Created the release: {url.strip()}")
            self.id = gh("api", f"repos/{slug}/releases/tags/{ARCH}", "--jq", ".id").strip()
        self.refresh()

    def refresh(self) -> None:
        self.assets, self.partial = {}, {}
        if not self.id:
            return
        rows = gh(
            "api",
            "--paginate",
            f"repos/{self.slug}/releases/{self.id}/assets?per_page=100",
            "--jq",
            r'.[] | "\(.id)\t\(.state)\t\(.name)"',
        )
        for row in rows.splitlines():
            asset_id, state, name = row.split("\t", 2)
            (self.assets if state == "uploaded" else self.partial)[name] = asset_id

    def download(self, name: str, to: Path) -> None:
        gh("release", "download", ARCH, "--repo", self.slug, "--pattern", name, "--output", str(to))

    def upload(self, *paths: Path) -> None:
        gh("release", "upload", ARCH, "--repo", self.slug, *map(str, paths))
        self.refresh()

    def delete(self, name: str) -> None:
        asset_id = self.assets.pop(name, None) or self.partial.pop(name)
        gh("api", "--method", "DELETE", f"repos/{self.slug}/releases/assets/{asset_id}")
        print(f"Deleted {name}")

    def settle(self) -> None:
        """Swap freshly uploaded database files into place.

        GitHub cannot replace an asset, so a new database goes up as *.new (files first, then
        db) and is renamed over the old one, in the same order. A db.new therefore means the
        upload completed. Publish also calls this before anything else, where it finishes a swap
        that an earlier run was interrupted in.
        """
        if f"{REPO_NAME}.db.new" not in self.assets:
            if f"{REPO_NAME}.files.new" in self.assets:
                self.delete(f"{REPO_NAME}.files.new")
            return
        for kind in DATABASES:
            live, new = f"{REPO_NAME}.{kind}", f"{REPO_NAME}.{kind}.new"
            if new not in self.assets:
                continue
            if live in self.assets:
                self.delete(live)
            asset_id = self.assets.pop(new)
            gh(
                "api",
                "--method",
                "PATCH",
                f"repos/{self.slug}/releases/assets/{asset_id}",
                "-f",
                f"name={live}",
            )
            self.assets[live] = asset_id
            print(f"Published {live}")


@dataclass
class Published:
    version: str
    base: str
    filename: str


def read_db(path: Path) -> dict[str, Published]:
    """Package name -> what a pacman database says about it."""
    packages: dict[str, Published] = {}
    if not path.exists():
        return packages
    with tarfile.open(path) as tar:
        for member in tar:
            if not member.name.endswith("/desc"):
                continue
            blocks = tar.extractfile(member).read().decode().strip().split("\n\n")  # type: ignore[union-attr]
            desc = {key.strip("%"): value for key, _, value in (b.partition("\n") for b in blocks)}
            packages[desc["NAME"]] = Published(
                desc["VERSION"], desc.get("BASE", desc["NAME"]), desc["FILENAME"]
            )
    return packages


def version_of(info: dict[str, list[str]]) -> str:
    version = f"{info['pkgver'][0]}-{info['pkgrel'][0]}"
    epoch = info.get("epoch", ["0"])[0]
    return version if epoch == "0" else f"{epoch}:{version}"


def split_version(version: str) -> tuple[str, str, str]:
    epoch, _, rest = version.rpartition(":")
    pkgver, _, pkgrel = rest.rpartition("-")
    return epoch or "0", pkgver, pkgrel


def dep_name(dep: str) -> str:
    return re.split("[<>=]", dep)[0]


def parse_srcinfo(text: str) -> dict[str, list[str]]:
    """Every value of every key, across the pkgbase section and all pkgname sections."""
    info: dict[str, list[str]] = {}
    for line in text.splitlines():
        key, found, value = line.strip().partition(" = ")
        if found:
            info.setdefault(key, []).append(value)
    return info


@dataclass
class Package:
    """One packages/<name>/ folder, as `container.sh inspect` described it."""

    name: str
    error: str = ""
    info: dict[str, list[str]] = field(default_factory=dict)
    dynamic: bool = False  # has a pkgver() function, so the version in git is stale by design
    upstream: str = ""  # what pkgver() gives right now; only set under --check-vcs
    unresolved: list[str] = field(default_factory=list)  # dependencies not in the official repos

    @classmethod
    def load(cls, name: str, out: Path) -> Package:
        if (out / "error").exists() or not (out / "srcinfo").exists():
            lines = (out / "error").read_text().splitlines() if (out / "error").exists() else []
            reason = (
                lines[-1].removeprefix("==> ERROR: ") if lines else "the PKGBUILD could not be read"
            )
            return cls(name, error=reason)
        pkg = cls(name, info=parse_srcinfo((out / "srcinfo").read_text()))
        pkg.dynamic = (out / "dynamic").exists()
        pkg.unresolved = (out / "unresolved").read_text().split()
        if (out / "srcinfo.vcs").exists():
            pkg.upstream = version_of(parse_srcinfo((out / "srcinfo.vcs").read_text()))
        return pkg

    @property
    def version(self) -> str:
        return version_of(self.info)

    @property
    def names(self) -> list[str]:
        return self.info.get("pkgname", [])

    @property
    def provides(self) -> list[str]:
        return [dep_name(p) for p in self.info.get("provides", [])]

    @property
    def deps(self) -> set[str]:
        keys = [
            f"{kind}{suffix}"
            for kind in ("depends", "makedepends", "checkdepends")
            for suffix in ("", f"_{ARCH}")
        ]
        return {dep_name(dep) for key in keys for dep in self.info.get(key, [])}

    def build_reason(self, published: dict[str, Published], *, force: bool) -> str:
        """Why this has to be built, or "" when the release already matches git."""
        if force:
            return "forced rebuild"
        if any(name not in published for name in self.names):
            return "not published yet"
        live = sorted({published[name].version for name in self.names})
        if not self.dynamic:
            return "" if live == [self.version] else f"{', '.join(live)} → {self.version}"
        if self.upstream and live != [self.upstream]:
            return f"{', '.join(live)} → {self.upstream} (upstream moved)"
        # pkgver in git is stale by design, and makepkg resets pkgrel to 1 whenever pkgver()
        # changes the version. So the published version is expected to differ from git, and only
        # an edit that cannot be staleness counts: a new epoch, or a new pkgrel on the very
        # pkgver that is published.
        for version in live:
            epoch, pkgver, pkgrel = split_version(version)
            mine = split_version(self.version)
            if epoch != mine[0] or (pkgver == mine[1] and pkgrel != mine[2]):
                return f"{version} → {self.version}"
        return ""


def closure(name: str, graph: dict[str, set[str]]) -> set[str]:
    """Every folder the named one depends on, directly or through other folders."""
    seen: set[str] = set()
    todo = [name]
    while todo:
        for dep in graph.get(todo.pop(), set()) - seen:
            seen.add(dep)
            todo.append(dep)
    return seen


def container(work: Path, *command: str, env: dict[str, str] | None = None) -> tuple[bool, str]:
    """Run a container.sh command in a fresh container; return success and the last error line."""
    cmd = [ENGINE, "run", "--rm", "--volume", f"{ROOT}:/src:ro", "--volume", f"{work}:/work"]
    for key, value in {"REPO_NAME": REPO_NAME, **(env or {})}.items():
        cmd += ["--env", f"{key}={value}"]
    cmd += [IMAGE, "bash", "/src/scripts/container.sh", *command]
    print(f"::group::{' '.join(command)}")
    error = ""
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
    ) as proc:
        for line in proc.stdout:  # type: ignore[union-attr]
            print(line, end="")
            if "ERROR:" in line or line.startswith("error:"):
                error = line.strip().removeprefix("==> ERROR: ")
    print("::endgroup::")
    return proc.returncode == 0, error


def config_notes(packages: dict[str, Package]) -> list[str]:
    """Mismatches between nvchecker.toml and the package folders. They never fail a run."""
    try:
        sections = set(tomllib.loads((ROOT / "nvchecker.toml").read_text())) - {"__config__"}
    except (OSError, tomllib.TOMLDecodeError) as error:
        return [f"nvchecker.toml could not be read: {error}"]
    notes = [
        f"nvchecker.toml has a section `[{name}]`, but there is no `packages/{name}/`"
        for name in sorted(sections - set(packages))
    ]
    static = [
        f"`{pkg.name}`"
        for pkg in packages.values()
        if pkg.name not in sections and not pkg.dynamic and not pkg.error
    ]
    if static:
        notes.append(f"no section in nvchecker.toml, so never updated: {', '.join(static)}")
    return notes


def summarize(title: str, rows: list[tuple[str, str, str]], current: int, notes: list[str]) -> None:
    lines = [f"## {title}", ""]
    if rows:
        lines += ["| Package | Result | Detail |", "| --- | --- | --- |"]
        lines += [
            f"| `{name}` | {result} | {detail.replace('|', '/')} |" for name, result, detail in rows
        ]
        lines += [""]
    lines += [f"{current} package(s) already match the release.", ""]
    lines += [f"- {note}" for note in notes]
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(text + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Make the package release match main.")
    parser.add_argument("--force", action="store_true", help="rebuild at the current version")
    parser.add_argument("--package", help="with --force: rebuild only this package")
    parser.add_argument(
        "--check-vcs", action="store_true", help="rebuild VCS packages whose upstream has moved"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="build what differs, but change nothing on GitHub"
    )
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]

    root = ROOT / "packages"
    folders = (
        sorted(p.name for p in root.iterdir() if p.is_dir() and p.name[0] != ".")
        if root.is_dir()
        else []
    )
    if args.package and args.package not in folders:
        sys.exit(f"::error::there is no packages/{args.package}/")

    slug = (
        os.environ.get("GITHUB_REPOSITORY")
        or gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip()
    )
    release = Release(slug, create=not args.dry_run)
    if not args.dry_run:
        for name in list(release.partial):
            release.delete(name)
        release.settle()

    work = Path(tempfile.mkdtemp(prefix="publish-", dir=os.environ.get("RUNNER_TEMP")))
    work.chmod(0o755)  # pacman downloads as an unprivileged user, also from file:// repos
    for sub in ("repo", "built", "inspect", "upload"):
        (work / sub).mkdir()
    (work / "assets").write_text(
        "".join(f"{name}\n" for name in [*release.assets, *release.partial])
    )
    # work/repo is this run's working copy of the pacman repo. It starts as what is published;
    # builds add to it and it is uploaded at the end. Everything is fetched through the API,
    # because GitHub answers a download by name from a cache that can be minutes old.
    repo = work / "repo"
    for kind in DATABASES:
        if f"{REPO_NAME}.{kind}" in release.assets:
            release.download(f"{REPO_NAME}.{kind}", repo / f"{REPO_NAME}.{kind}.tar.gz")
            (repo / f"{REPO_NAME}.{kind}").symlink_to(f"{REPO_NAME}.{kind}.tar.gz")
    db = repo / f"{REPO_NAME}.db.tar.gz"
    published = read_db(db)

    ok, error = container(work, "inspect", env={"CHECK_VCS": "1"} if args.check_vcs else None)
    if not ok:
        sys.exit(f"::error::could not inspect the packages: {error}")
    packages = {name: Package.load(name, work / "inspect" / name) for name in folders}
    notes = config_notes(packages)
    if args.package and not args.force:
        notes.append(
            "--package only narrows --force; without it every package was compared as usual"
        )

    # Every name this repo provides and the folder it comes from. A folder that cannot be read
    # still stands for what it published, so that packages depending on it wait for it.
    provider: dict[str, str] = {}
    for pkg in packages.values():
        names = (
            pkg.names
            if not pkg.error
            else [pkg.name, *(n for n, p in published.items() if p.base == pkg.name)]
        )
        provider.update(dict.fromkeys(names, pkg.name))
    for pkg in packages.values():
        for name in pkg.provides:
            provider.setdefault(name, pkg.name)

    failed: dict[str, str] = {}
    for pkg in packages.values():
        missing = [dep for dep in pkg.unresolved if dep_name(dep) not in provider]
        if pkg.error:
            failed[pkg.name] = pkg.error
        elif pkg.info["pkgbase"] != [pkg.name]:
            failed[pkg.name] = (
                f"pkgbase is {pkg.info['pkgbase'][0]}, so the folder must be named that too"
            )
        elif missing:
            failed[pkg.name] = (
                f"dependency {', '.join(missing)} is in neither the official repos nor this repo"
            )

    # Build order: a package comes after the packages of this repo that it depends on.
    graph = {
        pkg.name: {provider[dep] for dep in pkg.deps if dep in provider} - {pkg.name}
        for pkg in packages.values()
    }
    while True:
        try:
            order = list(TopologicalSorter(graph).static_order())
            break
        except CycleError as cycle:
            # Legal for pacman. Build in any order, each against the published version of the other.
            members = set(cycle.args[1])
            notes.append(
                f"dependency cycle ({', '.join(sorted(members))}): built in no particular order"
            )
            for name in members:
                graph[name] -= members

    built: dict[str, str] = {}
    skipped: dict[str, str] = {}
    files: list[Path] = []
    for name in order:
        if name in failed:
            continue
        force = args.force and args.package in (None, "", name)
        reason = packages[name].build_reason(published, force=force)
        if not reason:
            continue
        blocked = sorted(dep for dep in graph[name] if dep in failed or dep in skipped)
        if blocked:
            skipped[name] = f"depends on {', '.join(blocked)}, which did not build"
            continue
        # The build installs its dependencies from the working copy, so the published files of
        # the packages it depends on have to be there. What this run built already is.
        for dep in published.values():
            wanted = dep.base in closure(name, graph) and dep.base not in built
            if wanted and not (repo / dep.filename).exists():
                release.download(dep.filename, repo / dep.filename)
        ok, error = container(work, "build", name)
        if ok:
            built[name] = reason
            files += [repo / asset for asset in (work / "built" / name).read_text().split()]
        else:
            failed[name] = error or "the build failed"

    # Remove what no longer has a folder. A package that failed or was skipped keeps everything
    # it has published, whatever its PKGBUILD says now.
    stuck = failed.keys() | skipped.keys()
    kept = {name for pkg in packages.values() if pkg.name not in stuck for name in pkg.names}
    kept |= {name for name, pkg in published.items() if pkg.base in stuck}
    removed = sorted(published.keys() - kept)

    incomplete = any(f"{REPO_NAME}.{kind}" not in release.assets for kind in DATABASES)
    changed = bool(built or removed or incomplete)
    if removed:
        ok, error = container(work, "remove", *removed)
        if not ok:
            sys.exit(f"::error::could not update the database: {error}")
    final = read_db(db)

    if not args.dry_run:
        if changed:
            # Package files first, then the database, so that it never points at a missing file.
            if files:
                release.upload(*files)
            absent = sorted(p.filename for p in final.values() if p.filename not in release.assets)
            if absent:
                sys.exit(f"::error::the database would point at missing files: {', '.join(absent)}")
            for kind in DATABASES:
                new = work / "upload" / f"{REPO_NAME}.{kind}.new"
                shutil.copy(repo / f"{REPO_NAME}.{kind}.tar.gz", new)
                release.upload(new)
            release.settle()
        # Last, delete what the database no longer refers to: superseded and removed packages,
        # and whatever an interrupted run left behind.
        keep = {f"{REPO_NAME}.{kind}" for kind in DATABASES} | {p.filename for p in final.values()}
        for name in sorted(release.assets.keys() - keep):
            release.delete(name)

    rows = [(name, "built", reason) for name, reason in built.items()]
    rows += [(name, "removed", "no folder provides it any more") for name in removed]
    rows += [(name, "**failed**", reason) for name, reason in failed.items()]
    rows += [(name, "**skipped**", reason) for name, reason in skipped.items()]
    if args.dry_run:
        title = "Dry run: nothing was uploaded"
    elif changed:
        title = f"Published {REPO_NAME}"
    elif stuck:
        title = "Nothing was published"
    else:
        title = f"Nothing to publish: {REPO_NAME} already matches main"
    summarize(title, rows, len(packages) - len(built) - len(stuck), notes)
    for name, reason in {**failed, **skipped}.items():
        print(f"::error title={name}::{reason}")
    if args.dry_run:
        print(f"The packages that were built are in {repo}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return 1 if stuck else 0


if __name__ == "__main__":
    sys.exit(main())
