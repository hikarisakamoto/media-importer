#!/usr/bin/env bash
# install.sh: install the media client under a prefix, or remove what an earlier run installed there.
#
#   cli/install.sh [--force]     install into PREFIX (default: $HOME/.local)
#   cli/install.sh --uninstall   remove what this script installed into PREFIX, and nothing else
#
# It installs PREFIX/bin/media, the links PREFIX/bin/mimport and PREFIX/bin/media-<command> to it, and the
# decoder PREFIX/lib/media-inbox/stream.js that mimport and `media add --stream -` run with Node.js. It lists
# what it installed, and the folders it created, in PREFIX/lib/media-inbox/installed. Running it again updates
# the same files. A file in the way that this script did not install stops the run before anything changes,
# unless --force is given. It needs no network and no root: PREFIX must be a folder you can write to.
#
# Exit: 0 done; 1 refused or failed; 2 usage.
set -euo pipefail
umask 022

# The names the client answers to besides `media` (see the dispatch at the end of cli/media).
COMMANDS=(add status list show pause resume retry cancel fix release limits imports)
MANIFEST=lib/media-inbox/installed
ENTRY='^(file|link|dir) (bin|lib|bin/[a-z-]+|lib/media-inbox|lib/media-inbox/[a-z]+(\.[a-z]+)?)$'

usage() {
  cat >&2 <<'U'
usage: install.sh [--force]     install into PREFIX (default: $HOME/.local)
       install.sh --uninstall   remove what this script installed into PREFIX
U
  exit 2
}
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

force='' uninstall=''
for argument; do
  case $argument in
    --force) force=1;;
    --uninstall) uninstall=1;;
    -h|--help) usage;;
    *) printf 'install.sh: unknown argument %s\n' "$argument" >&2; usage;;
  esac
done
[[ -z $force || -z $uninstall ]] || { echo 'install.sh: --force is for installing only' >&2; usage; }

[[ -n ${PREFIX:-} || -n ${HOME:-} ]] || die "set PREFIX or HOME"
PREFIX=${PREFIX:-$HOME/.local}
while [[ $PREFIX == */ && $PREFIX != / ]]; do PREFIX=${PREFIX%/}; done
[[ $PREFIX == /* && $PREFIX != / ]] || die "PREFIX must be an absolute path below /, not '$PREFIX'"
[[ $PREFIX != *[[:space:][:cntrl:]]* ]] || die "PREFIX must not hold a space or a control character"

# What an earlier run recorded: OLD holds its lines. A line that is not one this script writes stops the run,
# so a changed list can never make --uninstall remove anything else.
OLD=()
if [[ -L $PREFIX/$MANIFEST || -e $PREFIX/$MANIFEST ]]; then
  [[ -f $PREFIX/$MANIFEST && ! -L $PREFIX/$MANIFEST ]] || die "$PREFIX/$MANIFEST is not a regular file"
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line =~ $ENTRY ]] || die "$PREFIX/$MANIFEST holds a line this script did not write; nothing changed"
    OLD+=("$line")
  done <"$PREFIX/$MANIFEST"
fi
recorded() {  # recorded KIND PATH: the earlier run installed or created it
  local line
  for line in "${OLD[@]}"; do [[ $line == "$1 $2" ]] && return 0; done
  return 1
}

if [[ -n $uninstall ]]; then
  ((${#OLD[@]})) || { echo "install.sh: nothing installed under $PREFIX"; exit 0; }
  for line in "${OLD[@]}"; do
    path=$PREFIX/${line#* }
    case $line in
      file\ *|link\ *)
        if [[ -d $path && ! -L $path ]]; then
          echo "install.sh: kept $path: it is now a folder" >&2
        else
          rm -f -- "$path"
        fi;;
    esac
  done
  rm -f -- "$PREFIX/$MANIFEST"
  # Folders this script created, deepest first; one that now holds something else stays.
  while IFS= read -r path; do
    [[ -n $path ]] || continue
    rmdir -- "$PREFIX/$path" 2>/dev/null || echo "install.sh: kept $PREFIX/$path: it is not empty" >&2
  done < <(for line in "${OLD[@]}"; do [[ $line == dir\ * ]] && printf '%s\n' "${line#dir }"; done | sort -r)
  echo "install.sh: removed the media client from $PREFIX"
  exit 0
fi

here=$(realpath -- "${BASH_SOURCE[0]}") || die "cannot locate this script"
here=${here%/*}
client=$here/media
decoder=''
for candidate in "$here/stream.js" "$here/../inbox/media_inbox/stream.js"; do
  if [[ -f $candidate && -r $candidate ]]; then decoder=$candidate; break; fi
done
[[ -f $client && -r $client ]] || die "cannot read the client $client"
[[ -n $decoder ]] || die "cannot find stream.js beside this script or in ../inbox/media_inbox"

# Everything this run puts in place, as "KIND PATH" lines relative to PREFIX.
WANT=("file bin/media")
for name in mimport "${COMMANDS[@]/#/media-}"; do WANT+=("link bin/$name"); done
WANT+=("file lib/media-inbox/stream.js")

# Check every target before changing anything.
blocked=()
for line in "${WANT[@]}"; do
  path=$PREFIX/${line#* }
  [[ -L $path || -e $path ]] || continue
  if [[ -d $path && ! -L $path ]]; then
    blocked+=("$path (a folder)")
  elif [[ -z $force ]] && ! recorded file "${line#* }" && ! recorded link "${line#* }"; then
    blocked+=("$path")
  fi
done
for path in bin lib lib/media-inbox; do
  if [[ ( -L $PREFIX/$path || -e $PREFIX/$path ) && ! -d $PREFIX/$path ]]; then
    blocked+=("$PREFIX/$path (not a folder)")
  fi
done
if ((${#blocked[@]})); then
  printf 'install.sh: in the way, not installed by this script: %s\n' "${blocked[@]}" >&2
  if [[ -z $force ]]; then die "nothing changed; move them away, or run again with --force to replace them"; fi
  die "nothing changed"
fi

# Folders: those created now are recorded, as are those an earlier run created.
mkdir -p -- "$PREFIX"
created=()
for path in bin lib lib/media-inbox; do
  if [[ ! -d $PREFIX/$path ]]; then
    mkdir -- "$PREFIX/$path"
    created+=("dir $path")
  fi
done

# The list goes first, so that a run that stops half-way can still be undone with --uninstall.
lines=()
declare -A seen=()
for line in "${OLD[@]}" "${created[@]}" "${WANT[@]}"; do
  if [[ -z ${seen[$line]:-} ]]; then seen[$line]=1; lines+=("$line"); fi
done
staged=''
trap '[[ -z $staged ]] || rm -f -- "$staged"' EXIT
staged=$(mktemp -- "$PREFIX/$MANIFEST.XXXXXX")
printf '%s\n' "${lines[@]}" >"$staged"
chmod 644 -- "$staged"
mv -f -- "$staged" "$PREFIX/$MANIFEST"
staged=''

place() {  # place SOURCE PATH MODE: copy beside the target, then rename over it
  staged=$(mktemp -- "$PREFIX/$2.XXXXXX")
  cp -- "$1" "$staged"
  chmod "$3" -- "$staged"
  mv -f -- "$staged" "$PREFIX/$2"
  staged=''
}
place "$client" bin/media 755
place "$decoder" lib/media-inbox/stream.js 644
for line in "${WANT[@]}"; do
  if [[ $line == link\ * ]]; then ln -sfn -- media "$PREFIX/${line#link }"; fi
done

echo "install.sh: installed media, mimport and ${#COMMANDS[@]} media-<command> links in $PREFIX/bin," \
  "and stream.js in $PREFIX/lib/media-inbox"
case ":${PATH:-}:" in
  *":$PREFIX/bin:"*) ;;
  *) echo "install.sh: note: $PREFIX/bin is not on PATH";;
esac
