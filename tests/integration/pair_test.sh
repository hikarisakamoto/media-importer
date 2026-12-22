#!/usr/bin/env bash
# Pair test on real binaries: the inbox's own RPC client, driver and health check against the engine image and
# against a stock aria2, with a local HTTP source, on a Docker network that has no route out (--internal).
#
# Usage: tests/integration/pair_test.sh [ENGINE_IMAGE [INBOX_IMAGE]]
#   Without images, builds engine/ as media-importer-dev-engine:pair and inbox/ as media-importer-dev-inbox:pair
#   (the inbox build runs its unit tests). The stock control is Alpine's aria2 package on the engine's base image.
#   ALPINE_VERSION overrides that base (default: engine/Dockerfile's default).
# Needs Docker. Network is used only to build images. Everything this script creates is named
# media-importer-dev-pair-* or media-importer-dev-*:pair* and is removed on exit, images it was given excepted.
#
# The engine image's entrypoint waits up to 60 s for a host's egress proof and engine/README.md documents no way
# around it, so the engines here run aria2c directly with the image's configuration, the way the entrypoint
# starts it once the proof is there: /config/aria2.conf plus the RPC secret, and for the patched engine the two
# command-line options that make a stock binary refuse to start. The stock aria2 cannot take those options on
# its command line and is started without them: that is the wrong image a deployment could end up with.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
run=media-importer-dev-pair-$$
stock=media-importer-dev-engine:pair-stock-$$
secrets=$(mktemp -d)
built=()

fail() { echo "FAIL: $*" >&2; exit 1; }

cleanup() {
    docker rm -f "$run-engine" "$run-fixture" >/dev/null 2>&1 || true
    docker network rm "$run" >/dev/null 2>&1 || true
    docker image rm -f "$stock" "${built[@]}" >/dev/null 2>&1 || true
    rm -rf "$secrets"
}
trap cleanup EXIT

# Build without the layer-by-layer noise, but show the build's own output when it fails: the inbox image
# runs the unit tests while it builds, and only that output names the test that failed.
build() {
    local log
    log=$(mktemp)
    if ! docker build --progress=plain "$@" >"$log" 2>&1; then
        cat "$log"
        rm -f "$log"
        fail "docker build failed (its output is above)"
    fi
    rm -f "$log"
}

engine=${1:-}
inbox=${2:-}
if [ -z "$engine" ]; then
    engine=media-importer-dev-engine:pair
    echo "building $engine from $root/engine"
    build -t "$engine" "$root/engine"
    built+=("$engine")
fi
if [ -z "$inbox" ]; then
    inbox=media-importer-dev-inbox:pair
    echo "building $inbox from $root/inbox (runs its unit tests)"
    build -t "$inbox" "$root/inbox"
    built+=("$inbox")
fi
alpine=${ALPINE_VERSION:-$(sed -n 's/^ARG ALPINE_VERSION=//p' "$root/engine/Dockerfile")}
[ -n "$alpine" ] || fail "no ALPINE_VERSION default in $root/engine/Dockerfile"
echo "building the stock control image on alpine:$alpine"
printf 'ARG ALPINE_VERSION\nFROM alpine:${ALPINE_VERSION}\nRUN apk add --no-cache aria2 ca-certificates\n' |
    build --build-arg "ALPINE_VERSION=$alpine" -t "$stock" -

head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' > "$secrets/aria2_rpc_secret"
chmod 0644 "$secrets/aria2_rpc_secret"
secret=(-v "$secrets/aria2_rpc_secret:/run/secrets/aria2_rpc_secret:ro")

docker network create --internal "$run" >/dev/null
docker run -d --name "$run-fixture" --network "$run" --network-alias fixture \
    -v "$here/pair_fixture.py:/pair/pair_fixture.py:ro" --entrypoint python "$inbox" /pair/pair_fixture.py >/dev/null

# The entrypoint's own last steps: the configuration with the secret appended, in /tmp, then aria2c.
start='umask 077
{ cat /config/aria2.conf; printf "\nrpc-secret=%s\n" "$(cat /run/secrets/aria2_rpc_secret)"; } > /tmp/aria2.conf
exec aria2c "$@" --conf-path=/tmp/aria2.conf'

pair() {  # NAME IMAGE [docker run options...] -- [aria2c options...]
    local name=$1 image=$2 options=()
    shift 2
    while [ "$1" != "--" ]; do options+=("$1"); shift; done
    shift
    echo "--- $name engine ($image)"
    docker run -d --name "$run-engine" --network "$run" --network-alias engine-rpc "${secret[@]}" "${options[@]}" \
        --entrypoint sh "$image" -c "$start" aria2c "$@" >/dev/null
    local code=0
    docker run --rm --network "$run" "${secret[@]}" -v "$here/pair_client.py:/pair/pair_client.py:ro" \
        -e PYTHONPATH=/opt/inbox --entrypoint python "$inbox" /pair/pair_client.py "$name" || code=$?
    if [ "$code" -ne 0 ]; then
        docker logs "$run-engine" 2>&1 | tail -n 20 >&2
        fail "$name engine: the pair client exited $code"
    fi
    docker rm -f "$run-engine" >/dev/null
}

# Nothing on the network may reach outside it: a container on it must have no default route (read from the
# kernel's routing table, without sending anything).
routes=$(docker run --rm --network "$run" --entrypoint cat "$inbox" /proc/net/route)
if awk 'NR > 1 && $2 == "00000000" { found = 1 } END { exit !found }' <<<"$routes"; then
    fail "a container on $run has a default route"
fi
echo "ok: the test network has no default route"

pair patched "$engine" -- --expected-size=0 --expected-etag=
pair stock "$stock" -v "$root/engine/aria2.conf:/config/aria2.conf:ro" --
echo "all pair checks passed"
