#!/usr/bin/env bash
# The Arch half of the pipeline. It runs as root inside a fresh archlinux:base-devel container,
# started by scripts/publish.py or by the daily workflow. Never run it on the host.
#
#   inspect          read every PKGBUILD and write what publish.py needs to /work/inspect
#   build <package>  build one package and add it to the staging repo in /work/new
#   merge [name...]  fold the staging repo into the database, then remove the named packages
#   bump             check upstream versions and update the PKGBUILDs in /src
#
# /src is the checkout and /work is publish.py's scratch directory.
set -euo pipefail
shopt -s nullglob

# makepkg refuses to run as root, so everything that reads a PKGBUILD runs as this user.
# Adapted from PKGBUILDs-template (MIT, see LICENSES/PKGBUILDs-template.txt).
add_builder() {
    useradd --create-home builder
    # `makepkg -s` installs dependencies with `sudo pacman`, which must not ask for a password.
    echo 'builder ALL=(ALL) NOPASSWD: /usr/bin/pacman' > /etc/sudoers.d/builder
    # No -debug packages: they would be published next to every real one.
    printf 'OPTIONS+=(!debug)\nMAKEFLAGS=-j%s\n' "$(nproc)" > /etc/makepkg.conf.d/repo.conf
}

as_builder() { sudo -u builder -- "$@"; }

# Copy a package folder to where the builder may write, and change into it. makepkg rewrites
# the PKGBUILD of a VCS package, so it cannot work on the read-only checkout.
enter() {
    mkdir -p /home/builder/pkg
    cp -R "/src/packages/$1" "/home/builder/pkg/$1"
    chown -R builder: /home/builder/pkg
    cd "/home/builder/pkg/$1"
}

inspect() {
    local dir name out
    pacman -Sy --noconfirm > /dev/null
    add_builder
    for dir in /src/packages/*/; do
        name=$(basename "$dir")
        out=/work/inspect/$name
        mkdir -p "$out"
        echo "==> $name"
        if inspect_one "$name" "$out" 2> "$out/error"; then
            rm "$out/error"
        else
            cat "$out/error"
        fi
    done
}

# Called from an `if`, where `set -e` is off, so every step that may fail returns explicitly.
inspect_one() {
    local name=$1 out=$2 dep clients
    enter "$name" || return 1
    as_builder makepkg --printsrcinfo > "$out/srcinfo" || return 1

    # A package that computes its own pkgver, as VCS packages do, has a stale version in git.
    if as_builder bash -c 'source ./PKGBUILD &> /dev/null; declare -F pkgver > /dev/null'; then
        touch "$out/dynamic"
    fi

    # Dependencies the official repos cannot satisfy. publish.py subtracts what this repo provides.
    sed -En "s/^\s*(check|make)?depends(_$(uname -m))? = //p" "$out/srcinfo" | sort -u |
        while read -r dep; do
            pacman -Sddp -- "$dep" &> /dev/null || echo "$dep"
        done > "$out/unresolved"

    if [[ -e $out/dynamic && -n ${CHECK_VCS:-} ]]; then
        # Run pkgver() against upstream as it is now. That only needs the VCS client, and
        # makepkg's own table says which of the makedepends that is.
        mapfile -t clients < <(
            # shellcheck source=/dev/null
            source /etc/makepkg.conf
            sed -En 's/^\s*makedepends = ([^<>=]+).*/\1/p' "$out/srcinfo" |
                grep -Fxf <(printf '%s\n' "${VCSCLIENTS[@]#*::}")
        )
        if ((${#clients[@]})); then
            pacman -S --needed --noconfirm "${clients[@]}" > /dev/null || return 1
        fi
        as_builder makepkg --nobuild --nodeps --noprepare --skippgpcheck >&2 || return 1
        as_builder makepkg --printsrcinfo > "$out/srcinfo.vcs" || return 1
    fi
}

# GitHub renames release assets whose names contain characters it does not accept (the ":" of an
# epoch becomes "."), and it cannot replace an asset in place. So name each file the way GitHub
# would, and give a rebuild of an already published version a name that is still free. The
# database records whichever name is picked, so it never points at a file that is not there.
asset_name() {
    local name=${1//[^A-Za-z0-9._+@-]/.} stem ext n=1
    stem=${name%.pkg.tar.*}
    ext=${name#"$stem"}
    while grep -qxF "$name" /work/assets || [[ -e /work/new/$name ]]; do
        name=$stem.$((n++))$ext
    done
    echo "$name"
}

build() {
    local name=$1 db=/work/new/${REPO_NAME:?}-new.db.tar.gz file asset keys files=()

    # Packages built earlier in this run must be installable before anything is uploaded, so they
    # are served from a local repo that takes precedence over the published one.
    [[ -e $db ]] || repo-add -q "$db"
    # LIVE_URL is unset before the first publish, when there is no database to sync yet.
    printf '[%s]\nSigLevel = Optional TrustAll\nServer = %s\n' \
        "$REPO_NAME-new" file:///work/new ${LIVE_URL:+"$REPO_NAME" "$LIVE_URL"} >> /etc/pacman.conf
    pacman -Syu --noconfirm
    add_builder
    enter "$name"

    # Sources signed by upstream are checked against the keys the PKGBUILD itself lists.
    mapfile -t keys < <(as_builder makepkg --printsrcinfo | sed -En 's/^\s*validpgpkeys = //p')
    if ((${#keys[@]})); then
        as_builder gpg --keyserver hkps://keyserver.ubuntu.com --recv-keys "${keys[@]}" || true
    fi

    as_builder makepkg --syncdeps --noconfirm --noprogressbar

    while read -r file; do
        [[ -f $file ]] || { echo "==> ERROR: makepkg did not produce $file" >&2; exit 1; }
        asset=$(asset_name "${file##*/}")
        install -m 644 "$file" "/work/new/$asset"
        files+=("/work/new/$asset")
    done < <(as_builder makepkg --packagelist)
    repo-add -q "$db" "${files[@]}"
    printf '%s\n' "${files[@]##*/}" > "/work/built/$name"
}

merge() {
    local db=/work/db/${REPO_NAME:?}.db.tar.gz list file files=()
    for list in /work/built/*; do
        while read -r file; do files+=("/work/new/$file"); done < "$list"
    done
    # With nothing to add this still writes a valid database: the empty one of the first run.
    repo-add -q "$db" "${files[@]}"
    (($# == 0)) || repo-remove -q "$db" "$@"
}

bump() {
    local status=0 file
    [[ -d /src/packages ]] || return 0
    # stdout carries only the "Bump ..." lines, which the workflow turns into commits.
    pacman -Syu --noconfirm --needed \
        git nvchecker pacman-contrib python-packaging python-lxml python-jq >&2
    add_builder
    mkdir /home/builder/bump
    cp -R /src/packages /src/nvchecker.toml /src/scripts/pkgreleaser.py /home/builder/bump/
    chown -R builder: /home/builder/bump
    cd /home/builder/bump
    sudo -u builder --preserve-env=GITHUB_TOKEN -- python pkgreleaser.py || status=$?
    # Only the PKGBUILDs go back; the sources that updpkgsums downloaded stay behind.
    for file in packages/*/PKGBUILD; do
        cmp -s "$file" "/src/$file" || cat "$file" > "/src/$file"
    done
    return "$status"
}

case ${1:-} in
    inspect | build | merge | bump) "$@" ;;
    *)
        echo "usage: container.sh inspect | build <package> | merge [name...] | bump" >&2
        exit 2
        ;;
esac
