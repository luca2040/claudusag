#!/bin/sh
# Installs or removes claudusag, for the current user only (Linux and macOS).
set -eu

usage() {
    cat <<'TEXT'
Usage:
  ./install.sh                       install or update, asking for the theme
  ./install.sh --theme light|dark    the same, without asking
  ./install.sh --uninstall           remove the program, its settings and cache
TEXT
}

say() { printf '%s\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

action=install
theme=
while [ $# -gt 0 ]; do
    case $1 in
        --theme) [ $# -ge 2 ] || die "--theme needs light or dark"; theme=$2; shift ;;
        --theme=*) theme=${1#--theme=} ;;
        --uninstall | uninstall) action=uninstall ;;
        -h | --help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done
case $theme in '' | light | dark) ;; *) die "the theme must be light or dark" ;; esac
case $(uname -s) in Linux | Darwin) ;; *) die "only Linux and macOS are supported" ;; esac

# The same places claudusag.py uses.
bin_dir=$HOME/.local/bin
program=$bin_dir/claudusag
config_dir=${XDG_CONFIG_HOME:-$HOME/.config}/claudusag
cache_dir=${XDG_CACHE_HOME:-$HOME/.cache}/claudusag

# Never replace or delete a program of the same name that isn't this one.
if [ -e "$program" ] && ! grep -q 'claudusag - a small live indicator' "$program" 2>/dev/null; then
    die "$program is a different program, nothing was changed"
fi

if [ "$action" = uninstall ]; then
    # A running copy would write its cache again.
    if pgrep -f "$program" >/dev/null 2>&1; then
        die "claudusag is still running, quit it (q) and try again"
    fi
    rm -f "$program" "$config_dir/config.json" \
        "$cache_dir/usage.json" "$cache_dir/usage.tmp" "$cache_dir/lock"
    for dir in "$config_dir" "$cache_dir"; do
        [ -d "$dir" ] || continue
        rmdir "$dir" 2>/dev/null || say "Kept $dir: it has files claudusag didn't create."
    done
    say "claudusag is uninstalled."
    exit 0
fi

source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
[ -f "$source_dir/claudusag.py" ] || die "claudusag.py must be next to this script"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null ||
    die "Python 3.9 or newer is needed (python3). On macOS: xcode-select --install"

if [ -z "$theme" ]; then
    [ -t 0 ] || die "no terminal to ask on, add --theme light or --theme dark"
    # When updating, Enter keeps the current choice.
    current=dark
    if grep -q '"light"' "$config_dir/config.json" 2>/dev/null; then current=light; fi
    while [ -z "$theme" ]; do
        printf 'Default theme, light or dark? [%s] ' "$current"
        read -r reply || die "no answer, nothing was installed"
        case $reply in
            '') theme=$current ;;
            [Ll] | [Ll]ight) theme=light ;;
            [Dd] | [Dd]ark) theme=dark ;;
            *) say "Please type light or dark." ;;
        esac
    done
fi

mkdir -p "$bin_dir" "$config_dir"
# Moved into place, so a running copy or an old symlink isn't written through.
cp "$source_dir/claudusag.py" "$program.new"
chmod 755 "$program.new"
mv -f "$program.new" "$program"
printf '{"theme": "%s"}\n' "$theme" >"$config_dir/config.json"

say "Installed $program, with the $theme theme."
case ":$PATH:" in
    *":$bin_dir:"*) say "Start it with: claudusag" ;;
    *)
        case ${SHELL:-} in */zsh) rc=.zshrc ;; *) rc=.bashrc ;; esac
        say "$bin_dir is not in your PATH yet. Add it with this, then open a new terminal:"
        say "  echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/$rc"
        ;;
esac
