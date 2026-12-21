#!/bin/sh
set -eu
test "$(id -u)" = 65534
test "$(pwd)" = /workspace
test -f configured
test ! -e .git
test ! -e /var/run/docker.sock
test -z "${GITHUB_TOKEN+x}"
grep -q ' / [^ ]* ro,' /proc/mounts
grep -q '^CapEff:[[:space:]]*0*$' /proc/self/status
grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status
if test "$#" = 0; then
    echo 'GET /fixture'
else
    read -r reply
    test "$reply" = stub-ok
    echo PASS
fi
