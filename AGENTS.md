# Working in this repo

This is a personal pacman repository named `sphiment` (x86_64), hosted as the assets of one
fixed GitHub release tagged `x86_64` on `Sphiment/pacman-repo`. `README.md` is the user-facing
guide; read it for the full picture. This file is what you need to change the repo safely.

## Layout

```
packages/<name>/PKGBUILD     one folder per package, plus any extra files the PKGBUILD needs
nvchecker.toml               one section per package, named after its folder
scripts/publish.py           makes the release match main (the only thing that builds or uploads)
scripts/container.sh         the Arch half of publish.py and of the daily bump; runs in containers
scripts/pkgreleaser.py       bumps PKGBUILDs from nvchecker results
.github/workflows/publish.yml   push to main, manual dispatch, and called by daily.yml
.github/workflows/daily.yml     schedule: bump, commit, then publish in the same run
.github/workflows/lint.yml      lint; on pull requests also a test build
```

## Rules

- **Git is the desired state, the release is the actual state.** Publish compares the version
  each folder would produce with the live database. Never add logic that looks at what a push
  changed, not even as an optimisation.
- **Never hardcode a package name** in a workflow or script, including name-mapping tables.
  Adding a package means adding its folder and its `nvchecker.toml` section, nothing else.
- **No per-type code.** A prebuilt binary, an AppImage, a `.deb` and a source build are all
  just `makepkg`. Only split packages and VCS packages may affect the pipeline.
- **Only the built-in `GITHUB_TOKEN`.** No personal access tokens, no other secrets. Never
  commit a secret: everything here is public.
- Each job gets the minimum permissions it needs, and actions are pinned to commit SHAs.
- Do not build or upload anywhere except through `scripts/publish.py`.

## What the user must be told, and what you must respect

- A PKGBUILD change publishes only if the version changes, so **bump `pkgrel`** whenever you
  change a PKGBUILD without changing `pkgver`.
- `pacman -Sy` can fail for a few seconds while a publish swaps the database. Retry.
- Updates are unattended and unsigned: a new upstream release reaches the user's machine
  without review. Point this out when adding software that runs with high privileges.
- The repo redistributes built packages publicly. **Do not add software whose license forbids
  redistribution.** Check the license first and say so if it is unclear.

## Add a package from a link

1. Find out what upstream ships: release assets (binary tarball, AppImage, `.deb`), or source
   only. Check the license allows redistribution. Check the package is not already in the
   official repos (`pacman -Si <name>`); if it is, stop and ask.
2. Pick the name. Follow Arch conventions: `-bin` for prebuilt binaries, `-git` for VCS builds,
   `-appimage` for AppImages. The folder name must equal `pkgbase` (which is `pkgname` unless it
   is a split package).
3. Write `packages/<name>/PKGBUILD`. Copy the closest example from `README.md`. Requirements:
   - `arch=('x86_64')`, or `('any')` for architecture-independent content.
   - Real checksums: `curl -fsSL <url> | sha256sum`. Never `SKIP` for a non-VCS source.
   - `pkgver` on its own line as `pkgver=<version>` with no quotes, and `pkgrel=1`. The daily
     bump rewrites those two lines with a regular expression.
   - Source URLs must use `$pkgver`, so that a bump changes what is downloaded.
   - Every runtime dependency in `depends`, every build tool beyond `base-devel` in
     `makedepends`. Each must exist in the official repos or in `packages/`.
   - `provides`/`conflicts` with the upstream name for `-bin`, `-git` and `-appimage` variants.
   - `options=('!strip')` for AppImages.
4. Add a section to `nvchecker.toml` named exactly like the folder. For a GitHub project:
   ```toml
   [<name>]
   source = "github"
   github = "owner/repo"
   use_latest_release = true
   prefix = "v"
   ```
   Use `use_max_tag = true` instead when upstream only pushes tags. The result must be a valid
   `pkgver` (no hyphens); shape it with `prefix`, `from_pattern` and `to_pattern`. VCS packages
   get no section.
5. Check it. With docker or podman available:
   ```sh
   CONTAINER_ENGINE=podman scripts/publish.py --dry-run
   ```
   builds whatever differs from the release in clean containers and uploads nothing. Without a
   container engine, at least run `makepkg --printsrcinfo` in the folder if `makepkg` exists.
6. Commit and push to `main`. Publish runs on the push. Watch it:
   ```sh
   gh run watch -R Sphiment/pacman-repo "$(gh run list -R Sphiment/pacman-repo -w Publish -L1 --json databaseId -q '.[0].databaseId')"
   ```
   A red run has a summary naming what failed and why.

## Other tasks

- **Update**: change `pkgver` and the checksums, push. Normally the daily update does it.
- **Change a PKGBUILD without a new upstream version**: bump `pkgrel`, push.
- **Rebuild at the same version**: `gh workflow run publish.yml -f force=true -f package=<name>`
  (omit `package` to rebuild everything).
- **Remove**: delete `packages/<name>/` and its `nvchecker.toml` section, push.
- **Fix a failed build**: read the run summary, fix the PKGBUILD, push. No version bump needed,
  because the failed version was never published. Every later run retries failed packages.
- **Run the upstream check now**: `gh workflow run daily.yml`.

## VCS (`-git`) packages

Detected by having a `pkgver()` function, not by name. Their `pkgver` in git is stale by design
and is never committed back. The daily update runs `pkgver()` against upstream and rebuilds
when the result differs from the published version. The VCS client (`git`) must be in
`makedepends`. A `pkgrel` bump alone does not republish them, because makepkg resets `pkgrel`
when `pkgver()` changes the version: force a rebuild instead.

## How publish decides

For each folder, from `makepkg --printsrcinfo`:

- not in the database, or version differs from the database: build
- VCS package: build only if it is missing, if `epoch` changed, if `pkgrel` changed on the same
  `pkgver`, or (daily only) if `pkgver()` now gives a different version
- a name in the database that no folder produces: remove
- failed or skipped: keep everything it has published, exit non-zero at the end

Build order follows `depends`, `makedepends` and `checkdepends` between folders. Each build
installs this repo's packages from a local working copy of the repo (the published database
plus what the run has built so far), never from the release URL: GitHub answers downloads by
name from a cache that can be two minutes old. Use the API (`gh release download`) to check
what is really published.

## Before you commit changes to scripts or workflows

```sh
podman run --rm -v "$PWD:/mnt" docker.io/koalaman/shellcheck:stable scripts/container.sh
podman run --rm -v "$PWD:/repo" -w /repo docker.io/rhysd/actionlint:latest
podman run --rm -v "$PWD:/repo" -w /repo ghcr.io/zizmorcore/zizmor:latest --offline .
podman run --rm -v "$PWD:/io" -w /io ghcr.io/astral-sh/ruff:latest check scripts
podman run --rm -v "$PWD:/io" -w /io ghcr.io/astral-sh/ruff:latest format --check scripts
```

The same checks run in `lint.yml`. Do not install anything on the user's system for this.
