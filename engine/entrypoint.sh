#!/bin/sh
# Waits for the host's egress proof, then builds the effective configuration in /tmp (tmpfs) from the reviewed
# base config plus the RPC secret, so the secret never appears on a command line or in the persistent config,
# and replaces itself with aria2c. Nothing here opens a connection, and aria2c does not start without the proof.
set -eu
umask 077
export LC_ALL=C
base=/config/aria2.conf
secret_file=/run/secrets/aria2_rpc_secret
proof_dir=/run/media-egress
proof=$proof_dir/aria2
[ -r "$base" ] || { echo "missing $base" >&2; exit 1; }
[ -s "$secret_file" ] || { echo "missing RPC secret" >&2; exit 1; }

# The host's egress filter writes "<ten-digit epoch> <network namespace inode> <start ticks>" into $proof once
# its rules cover this container's namespace. The directory is root-owned and bound read-only; the file is
# root-owned, regular, mode 0644. The proof counts while it is 0 to 30 s old, names the namespace this process
# is in and names this launch: the start ticks are field 22 of /proc/1/stat, the container's first process.
# That is this script when nothing runs before it (it then stays PID 1 through exec), or the init process a
# deployment puts in front of it (Compose `init: true`, as in examples/compose); either lives as long as the
# container. The image sets no USER, so this runs as whatever user the deployment chooses; every file read
# here is readable by any user. The kernel reuses namespace inode numbers, so the inode alone could be an
# earlier container's lease; require the start tick too. The command name may hold spaces, parentheses
# and newlines, so everything through the last ")" is dropped first: field 22 is then the 20th word.
# (../inbox/media_inbox/egress.py is the inbox's twin of this check). Anything else is no proof.
egress_verified() {
    [ "$(stat -c '%u %F' "$proof_dir" 2>/dev/null)" = "0 directory" ] || return 1
    case "$(stat -c '%a' "$proof_dir" 2>/dev/null)" in ''|*[2367]|*[2367]?) return 1;; esac
    options=
    while read -r _device point _type mounted _rest; do
        if [ "$point" = "$proof_dir" ]; then options=$mounted; fi
    done < /proc/mounts
    case ",$options," in *,ro,*) ;; *) return 1;; esac
    [ "$(stat -c '%u %a %F' "$proof" 2>/dev/null)" = "0 644 regular file" ] || return 1
    IFS= read -r line < "$proof" || return 1
    size=$(wc -c < "$proof") || return 1
    [ "$((size))" -eq "$((${#line} + 1))" ] || return 1
    stamp=${line%% *}
    rest=${line#* }
    inode=${rest%% *}
    ticks=${rest#* }
    [ "$line" = "$stamp $inode $ticks" ] || return 1
    case "$stamp" in ''|*[!0-9]*|0*) return 1;; esac
    [ "${#stamp}" -eq 10 ] || return 1
    case "$inode" in ''|*[!0-9]*|0*) return 1;; esac
    [ "${#inode}" -le 20 ] || return 1
    case "$ticks" in ''|*[!0-9]*|0*) return 1;; esac
    [ "${#ticks}" -le 20 ] || return 1
    age=$(($(date +%s) - stamp))
    [ "$age" -ge 0 ] && [ "$age" -le 30 ] || return 1
    [ "$(readlink /proc/self/ns/net)" = "net:[$inode]" ] || return 1
    started=$(cat /proc/1/stat 2>/dev/null) || return 1
    case "$started" in *\)*) ;; *) return 1;; esac
    set -f
    # shellcheck disable=SC2086  # split into words on purpose; globbing is off
    set -- ${started##*\)}
    set +f
    [ "$#" -ge 20 ] || return 1
    [ "${20}" = "$ticks" ] || return 1
}

# The filter can only cover the namespace after the container exists, so wait for it: up to 60 s, checking
# every second. Counted, not timed, so a clock step cannot stretch the wait.
waited=0
until egress_verified; do
    [ "$waited" -lt 60 ] || { echo "no egress proof for this network namespace" >&2; exit 1; }
    waited=$((waited + 1))
    sleep 1
done

secret=$(cat "$secret_file")
case "$secret" in *[!0-9a-fA-F]*) exit 1;; esac
[ "${#secret}" = 64 ] || exit 1
{ cat "$base"; printf '\nrpc-secret=%s\n' "$secret"; } > /tmp/aria2.conf
# An unpatched binary must refuse startup rather than silently ignore the RPC option.
exec aria2c --expected-size=0 --expected-etag= --conf-path=/tmp/aria2.conf
