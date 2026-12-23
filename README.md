# sphiment pacman repo

A personal pacman repository built by GitHub Actions and served from a GitHub release. Add it
to pacman once; after that its packages install with `pacman -S` and update with `pacman -Syu`.

## Use it

Add this to `/etc/pacman.conf`:

```ini
[sphiment]
SigLevel = Optional TrustAll
Server = https://github.com/Sphiment/pacman-repo/releases/download/x86_64
```

Then:

```sh
sudo pacman -Sy
sudo pacman -S <package>     # install
sudo pacman -Syu             # update, together with everything else
pacman -Sl sphiment          # list what the repo holds
```

## Read this first

- **A PKGBUILD change publishes only if the version changes, so bump `pkgrel`.** Publishing
  compares versions and nothing else. Edit a PKGBUILD without changing `pkgver`, `pkgrel` or
  `epoch` and nothing is rebuilt.
- **`pacman -Sy` can fail for a few seconds while a publish swaps the database. Just retry.**
  GitHub cannot replace a release file in place, so the old database is deleted a moment before
  the new one takes its name. GitHub also caches downloads for about two minutes, so right after
  a publish you can still be handed the previous database, or a 404 for a package file that was
  just replaced. Sync again a little later.
- **Updates are unattended and unsigned.** A new upstream release is picked up, built and
  published without anyone looking at it, and `pacman -Syu` installs it. Nothing is signed, so
  pacman only checks that a download matches the database, not who made it.
- **Everything here is redistributed publicly.** Built packages are public release files. Do
  not add software whose license forbids redistribution.

## How it works

Git is the desired state and the release tagged `x86_64` is the actual state.

| Workflow | Starts on | Does |
| --- | --- | --- |
| **Publish** | every push to `main`, or by hand | Makes the release match `main` |
| **Daily update** | once a day, or by hand | Bumps packages that have a new upstream version, commits, then runs Publish |
| **Lint** | pushes and pull requests | Lints the scripts and workflows; on a pull request also test-builds what it changes |

Publish (`scripts/publish.py`) never looks at what a push changed. It compares the version
each `packages/<name>/` would produce with the live database, builds what differs and removes
every package whose folder is gone. So a failed build is retried by the next run, whatever
started it, and running it twice in a row does nothing the second time.

Each package is built on its own, in dependency order, in a clean `archlinux:base-devel`
container as a non-root user. A package built earlier in a run can be installed by a later one
before anything is uploaded. Uploads go in this order: new package files, then the database,
then deletion of superseded files, so the database never points at a file that is not there.

## Add a package

1. Create `packages/<name>/PKGBUILD`, plus any files it needs next to it. The folder must be
   named after `pkgbase` (which is `pkgname`, unless it is a split package).
2. Add a section named after the folder to `nvchecker.toml`, saying where new versions come
   from. VCS (`-git`) packages get no section.
3. Push to `main`.

Dependencies may come from the official repos or from this repo. A dependency found in neither
fails the package, and the run names it.

### PKGBUILD examples

Fill in real checksums (`curl -fsSL <url> | sha256sum`, or `makepkg -g` in the folder). After
that the daily update keeps `pkgver` and the checksums current.

A prebuilt binary from a GitHub release:

```bash
pkgname=hello-bin
pkgver=1.2.3
pkgrel=1
pkgdesc="Says hello"
arch=('x86_64')
url="https://github.com/owner/hello"
license=('MIT')
provides=('hello')
conflicts=('hello')
source=("hello-$pkgver.tar.gz::$url/releases/download/v$pkgver/hello-x86_64-linux.tar.gz")
sha256sums=('0000000000000000000000000000000000000000000000000000000000000000')

package() {
    install -Dm755 hello "$pkgdir/usr/bin/hello"
}
```

An AppImage:

```bash
pkgname=hello-appimage
pkgver=1.2.3
pkgrel=1
pkgdesc="Says hello"
arch=('x86_64')
url="https://github.com/owner/hello"
license=('MIT')
depends=('fuse2')
options=('!strip') # stripping breaks an AppImage
source=("hello-$pkgver.AppImage::$url/releases/download/v$pkgver/Hello-x86_64.AppImage")
sha256sums=('0000000000000000000000000000000000000000000000000000000000000000')

package() {
    install -Dm755 "hello-$pkgver.AppImage" "$pkgdir/opt/hello/hello.AppImage"
    install -d "$pkgdir/usr/bin"
    ln -s /opt/hello/hello.AppImage "$pkgdir/usr/bin/hello"
}
```

A `.deb`:

```bash
pkgname=hello-bin
pkgver=1.2.3
pkgrel=1
pkgdesc="Says hello"
arch=('x86_64')
url="https://github.com/owner/hello"
license=('MIT')
depends=('gtk3')
source=("$url/releases/download/v$pkgver/hello_${pkgver}_amd64.deb")
sha256sums=('0000000000000000000000000000000000000000000000000000000000000000')

package() {
    # makepkg has already unpacked the .deb; its files are in data.tar.*
    bsdtar -xf data.tar.* -C "$pkgdir"
}
```

A source build:

```bash
pkgname=hello
pkgver=1.2.3
pkgrel=1
pkgdesc="Says hello"
arch=('x86_64')
url="https://github.com/owner/hello"
license=('GPL-3.0-or-later')
depends=('glibc')
makedepends=('cmake')
source=("$pkgname-$pkgver.tar.gz::$url/archive/refs/tags/v$pkgver.tar.gz")
sha256sums=('0000000000000000000000000000000000000000000000000000000000000000')

build() {
    cmake -B build -S "$pkgname-$pkgver" -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_TYPE=None
    cmake --build build
}

package() {
    DESTDIR="$pkgdir" cmake --install build
}
```

The `nvchecker.toml` section for any of them:

```toml
[hello-bin]
source = "github"
github = "owner/hello"
use_latest_release = true
prefix = "v"
```

## Update a package

Normally you do nothing: the daily update sets `pkgver`, resets `pkgrel` to 1, refreshes the
checksums, commits and publishes. To check now instead of waiting, run **Daily update** from
the Actions tab.

To update by hand, change `pkgver` and the checksums and push. To publish any other change to
a PKGBUILD, bump `pkgrel` and push.

If git holds an older version than the release, because you reverted a bump, that older
version is built and published. pacman does not downgrade on its own: run `pacman -Syuu`, or
raise `epoch`. Adjust or remove the package's `nvchecker.toml` section as well, or the next
daily update bumps it again.

### VCS (`-git`) packages

Their `pkgver` in git is stale by design and is never committed back. The daily update runs
`pkgver()` against upstream and rebuilds the package when the result differs from what is
published. A push does not check upstream.

A `pkgrel` bump alone is not seen for these, because makepkg resets `pkgrel` whenever
`pkgver()` changes the version. To publish a PKGBUILD change, force a rebuild (next section).

## Rebuild a package

Actions tab → **Publish** → **Run workflow**, tick **force** and give the package name. Leave
the name empty to rebuild everything. From a terminal:

```sh
gh workflow run publish.yml -R Sphiment/pacman-repo -f force=true -f package=<name>
```

The rebuild has the same version, so machines that already have the package keep what they
have. To push a rebuild out to them, bump `pkgrel` instead.

Only one publish runs at a time and GitHub keeps a single run waiting, so a forced run that is
still waiting when a newer run is queued gets cancelled. Start it again if that happens.

## Remove a package

Delete `packages/<name>/` and its section in `nvchecker.toml`, then push. The package leaves
the database and its files leave the release; a split package goes as a whole. Machines that
installed it keep it until you `pacman -R` it.

## Fix a failed build

A failed package keeps its last published version, packages that depend on it are skipped,
everything else still publishes, and the run ends red, so GitHub emails you.

1. Open the failed run. Its summary lists what failed and what was skipped, with the reason.
2. For the details, open the **Publish** step and expand the `build <name>` group.
3. Fix the PKGBUILD and push. No version bump is needed: the failed version was never
   published, so it still differs from the release.

A failure that was not your doing (a download that timed out, an upstream outage) needs
nothing: every later run retries it, the daily one included.

To reproduce a build on your own machine, with docker or podman and without touching your
system:

```sh
CONTAINER_ENGINE=podman scripts/publish.py --dry-run
```

It builds whatever differs from the release, uploads nothing and prints where the packages are.

## Good to know

- **The daily schedule can be switched off by GitHub.** In a public repo, scheduled workflows
  are disabled after 60 days without repository activity. Any commit counts, including the
  daily update's own bump commits, so this only happens when nothing has changed for two
  months. From day 50 without a commit the daily update fails on purpose, so that you get an
  email. Push any commit to reset the clock, or re-enable it afterwards in the Actions tab
  (**Daily update** → **Enable workflow**) or with `gh workflow enable daily.yml`. Publishing on
  push keeps working either way.
- **Limits.** A release holds at most 1,000 files and each file at most 2 GiB. Old versions are
  deleted as they are superseded, so the first limit means roughly 1,000 packages.
- **File names.** GitHub renames release files that contain a `:`, so a package with an epoch
  is stored as `name-1.2.0-1-…` instead of `name-1:2.0-1-…`, and a forced rebuild gets a `.1`
  before `.pkg.tar.zst`. The database records the real name, so pacman is not affected.
- **Hand edits to the release are undone.** Any file there that the database does not refer to
  is deleted by the next publish.
- **Official packages win.** If a package here has the same name as one in the official repos,
  pacman takes the one from whichever repo comes first in `pacman.conf`.

## Credits

`scripts/pkgreleaser.py` and the build-user setup in `scripts/container.sh` are adapted from
[jmelahman/PKGBUILDs-template](https://github.com/jmelahman/PKGBUILDs-template), MIT licensed;
see [LICENSES/PKGBUILDs-template.txt](LICENSES/PKGBUILDs-template.txt).
