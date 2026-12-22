#!/usr/bin/env bash
# Proves that the engine image carries the expected-size/expected-etag patch, and that this test can fail:
# the same checks run against a stock aria2 (Alpine's package, on the same base image) must reject the options,
# and the image's health probe (aria2-health) must fail against a running stock aria2.
#
# Usage: engine/tests/test_image.sh [IMAGE]
#   With no IMAGE, builds engine/ as media-importer-dev-engine:test first.
#   ALPINE_VERSION overrides the base of the stock image (default: the Dockerfile's default).
# Needs Docker. Network is used only to build images; every test container runs with --network none.
# Exits non-zero on the first failure.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
engine=$(dirname "$here")
stock=media-importer-dev-engine:stock-control-$$
secrets=$(mktemp -d)

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "ok: $*"; }

cleanup() {
    docker image rm -f "$stock" >/dev/null 2>&1 || true
    rm -rf "$secrets"
}
trap cleanup EXIT

image=${1:-}
if [ -z "$image" ]; then
    image=media-importer-dev-engine:test
    echo "building $image from $engine"
    docker build -q -t "$image" "$engine" >/dev/null
fi

alpine=${ALPINE_VERSION:-$(sed -n 's/^ARG ALPINE_VERSION=//p' "$engine/Dockerfile")}
[ -n "$alpine" ] || fail "no ALPINE_VERSION default in $engine/Dockerfile"
echo "building the stock control image on alpine:$alpine"
printf 'ARG ALPINE_VERSION\nFROM alpine:${ALPINE_VERSION}\nRUN apk add --no-cache aria2\n' |
    docker build -q --build-arg "ALPINE_VERSION=$alpine" -t "$stock" - >/dev/null

run() { docker run --rm --network none --entrypoint "$@"; }

# Starts aria2c with both options and a non-default value for each. aria2 parses every option before it acts
# on --version, so an unknown option fails here with exit code 28 (option error).
accepts_guard_options() {
    local out
    out=$(run aria2c "$1" --expected-size=1048576 '--expected-etag="test-etag"' --version 2>&1) || return 1
    case "$out" in "aria2 version "*) return 0;; *) return 1;; esac
}

# Negative control first: it shows the check is able to fail.
if accepts_guard_options "$stock"; then
    fail "stock aria2 accepted --expected-size/--expected-etag; the check cannot tell a patched binary apart"
fi
set +e
out=$(run aria2c "$stock" --expected-size=1 --version 2>&1)
code=$?
set -e
[ "$code" -eq 28 ] || fail "stock aria2 exited $code instead of 28 (option error): $out"
case "$out" in *"unrecognized option"*expected-size*) ;; *) fail "stock aria2 did not name the option: $out";; esac
pass "negative control: stock aria2 refuses the options (exit 28, unrecognized option)"

accepts_guard_options "$image" || fail "$image does not accept --expected-size/--expected-etag"
pass "$image accepts --expected-size and --expected-etag"

# The option is the patch's number handler with a minimum of 0, not a pass-through.
set +e
out=$(run aria2c "$image" --expected-size=-1 --version 2>&1)
code=$?
set -e
[ "$code" -eq 28 ] || fail "$image accepted --expected-size=-1 (exit $code)"
case "$out" in *"expected-size must be greater than or equal to 0"*) ;; *) fail "unexpected message: $out";; esac
pass "$image validates expected-size (refuses -1)"

# The health probe asks the running engine for its global options and passes only when expected-size is listed
# (a stock aria2 answers RPC calls too). Each run starts aria2c with RPC on loopback and a throwaway secret, waits
# until it answers, then runs the probe: exit 0 healthy, 1 probe failed, 2 the engine never answered.
head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$secrets/aria2_rpc_secret"
chmod 0644 "$secrets/aria2_rpc_secret"
probe_script='
s=$(cat /run/secrets/aria2_rpc_secret)
printf "enable-rpc=true\nrpc-listen-port=6800\nrpc-secret=%s\nquiet=true\n" "$s" > /tmp/aria2.conf
aria2c --conf-path=/tmp/aria2.conf --daemon=true || exit 2
body=$(printf "{\"jsonrpc\":\"2.0\",\"id\":\"up\",\"method\":\"aria2.getVersion\",\"params\":[\"token:%s\"]}" "$s")
tries=0
until printf "POST /jsonrpc HTTP/1.1\r\nHost: 127.0.0.1:6800\r\nConnection: close\r\nContent-Length: %s\r\n\r\n%s" \
        "${#body}" "$body" | nc -w 2 127.0.0.1 6800 | grep -q "\"version\""; do
    tries=$((tries + 1))
    [ "$tries" -lt 20 ] || exit 2
    sleep 1
done
sh "$0" || exit 1
'
health() {  # IMAGE PROBE [docker run options...]: the probe's exit code against aria2c running in IMAGE
    local image=$1 probe=$2
    shift 2
    docker run --rm --network none -v "$secrets/aria2_rpc_secret:/run/secrets/aria2_rpc_secret:ro" "$@" \
        --entrypoint sh "$image" -c "$probe_script" "$probe" >/dev/null 2>&1
}

code=0
health "$stock" /probe/aria2-health -v "$engine/aria2-health:/probe/aria2-health:ro" || code=$?
[ "$code" -eq 1 ] || fail "aria2-health against a running stock aria2 exited $code instead of 1 (probe failed)"
pass "negative control: aria2-health fails against a running stock aria2"

code=0
health "$image" /usr/local/bin/aria2-health || code=$?
[ "$code" -eq 0 ] || fail "aria2-health against $image exited $code instead of 0"
pass "aria2-health passes against $image"

# The binary uses OpenSSL, not GnuTLS (Dockerfile header: certificate Extended Key Usage).
libs=$(run sh "$image" -c 'ldd /usr/local/bin/aria2c')
case "$libs" in *libssl.so*) ;; *) fail "aria2c is not linked with OpenSSL: $libs";; esac
case "$libs" in *gnutls*) fail "aria2c is linked with GnuTLS: $libs";; esac
pass "aria2c links OpenSSL and not GnuTLS"

# The image carries the licence, the patch and the default configuration, unchanged.
same_file() {
    run cat "$image" "$1" | cmp -s - "$2" || fail "$1 in $image differs from $2 or is missing"
    pass "$1 matches $(basename "$2")"
}
same_file /usr/local/share/doc/aria2/COPYING "$engine/COPYING"
same_file /usr/local/share/doc/aria2/expected-size-etag-guard.patch "$engine/expected-size-etag-guard.patch"
same_file /config/aria2.conf "$engine/aria2.conf"
same_file /usr/local/bin/aria2-health "$engine/aria2-health"
same_file /usr/local/bin/entrypoint.sh "$engine/entrypoint.sh"
run test "$image" -s /usr/local/share/doc/aria2/LICENSE.OpenSSL || fail "LICENSE.OpenSSL missing from $image"
pass "/usr/local/share/doc/aria2/LICENSE.OpenSSL present"

echo "all engine image checks passed"
