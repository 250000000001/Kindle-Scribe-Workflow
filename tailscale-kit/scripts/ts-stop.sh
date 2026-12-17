#!/bin/sh
set -eu
TS_LIBRARY=1
. /mnt/us/tailscale-kit/scripts/ts-status.sh
if [ -d "$run/starting" ]; then
    starter=$(cat "$run/starting/pid" 2>/dev/null || :)
    case "$starter" in
        ''|*[!0-9]*) ;;
        *) if kill -0 "$starter" 2>/dev/null; then fail "Start in progress. Retry stop later."; fi ;;
    esac
    rm -f "$run/starting/pid"
    rmdir "$run/starting" || fail "Check stale start lock"
fi
if running; then
    kill -TERM "$pid" || fail "Could not signal tailscaled"
    i=0
    while owned "$pid" && [ "$i" -lt 10 ]; do
        sleep 1
        i=$((i+1))
    done
    if owned "$pid"; then fail "Still stopping. Check ts-status.sh."; fi
fi
rm -f "$pidfile" "$sock" "$run/auth.key.clean" "$kit/tailscale_ip.txt"
say 3 "Tailscale stopped"
