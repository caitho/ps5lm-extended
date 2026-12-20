#!/usr/bin/env bash
# PS5LM Extended — isolated regression runner
set -euo pipefail

cd "$(dirname "$0")/.."

image="${PS5LM_TEST_IMAGE:-nousresearch/hermes-sandbox:desktop}"

echo "PS5LM Extended — Isolated regression suite"
echo "Image: $image"

security_options=$(docker info --format '{{range .SecurityOptions}}{{println .}}{{end}}')
if ! grep -Fxq 'name=rootless' <<< "$security_options"; then
    echo "Rootless Docker required." >&2
    exit 1
fi

image_id=$(docker image inspect --format '{{.Id}}' "$image") || {
    echo "Required local Docker image unavailable. Set PS5LM_TEST_IMAGE to an installed image." >&2
    exit 1
}

git ls-files -z |
tar --null --no-recursion -T - -cf - |
docker run --rm -i \
    --pull=never \
    --network none \
    --cap-drop ALL \
    --security-opt no-new-privileges \
    --pids-limit 256 \
    --memory 2g \
    --memory-swap 2g \
    --read-only \
    --tmpfs /tmp:rw,exec,nosuid,nodev,size=512m \
    --entrypoint /bin/sh \
    -e HOME=/tmp/test-home \
    -e PYTHONDONTWRITEBYTECODE=1 \
    "$image_id" -c '
set -e

mkdir -p /tmp/project /tmp/test-home
cd /tmp/project
tar --no-same-owner -xf -

unset DISPLAY WAYLAND_DISPLAY DBUS_SESSION_BUS_ADDRESS

python3 --version
node --version

passed=0
failed=0

run_suite() {
    name="$1"
    directory="$2"
    script="$3"

    echo "=== $name ==="

    if (
        cd "$directory"
        timeout 300 python3 -B "$script"
    ) > "/tmp/$name.log" 2>&1; then
        passed=$((passed+1))
        tail -6 "/tmp/$name.log"
    else
        failed=$((failed+1))
        tail -25 "/tmp/$name.log"
    fi
}

run_suite Core . tests/test_all.py
run_suite Agent . tests/test_ps5agent.py
run_suite Chat . tests/test_ps5chat.py
run_suite WebApp . tests/test_webapp.py
run_suite Relay integrations/hermes-relay tests/test_relay.py
run_suite RelayLocal integrations/hermes-relay tests/test_local.py
run_suite RelayContext integrations/hermes-relay tests/test_context.py

echo "=== Additional coverage ==="
grep -F "[ok] GUI absence test launches no external processes" /tmp/Agent.log || {
    echo "FAIL: GUI absence check did not pass."
    exit 1
}
grep -F "[ok] UI logic harness (dom_harness) passes" /tmp/WebApp.log || {
    echo "FAIL: JavaScript UI harness did not pass."
    exit 1
}

screenshot=$(find /tmp -name "shot-*.png" -print -quit)
if [ -n "$screenshot" ]; then
    echo "FAIL: Unexpected screenshot artifact."
    exit 1
fi

echo "================================"
echo "Passed suites: $passed / 7"
echo "Failed suites: $failed"
echo "================================"

test "$failed" -eq 0
'
