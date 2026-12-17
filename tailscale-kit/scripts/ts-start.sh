#!/bin/sh
set -eu
TS_LIBRARY=1
. /mnt/us/tailscale-kit/scripts/ts-status.sh
if [ ! -x "$daemon" ] || [ ! -x "$base/bin/tailscale" ]; then
    /bin/sh "$kit/scripts/ts-install.sh"
fi
mkdir -p "$run" "$base/state"
clean=$run/auth.key.clean
# An atomic lock prevents two taps racing the daemon or key cleanup.
if ! mkdir "$run/starting" 2>/dev/null; then
    fail "Start already pending. Check ts-status.sh."
fi
trap 'rm -f "$clean" "$run/starting/pid"; rmdir "$run/starting" 2>/dev/null || :' EXIT
trap 'exit 1' HUP INT TERM
echo "$$" > "$run/starting/pid"
rm -f "$clean" "$kit/tailscale_ip.txt"
if ! running; then
    rm -f "$pidfile" "$sock"
    nohup "$daemon" --tun=userspace-networking --state="$base/state/tailscaled.state" \
        --socket="$sock" </dev/null >"$run/tailscaled.log" 2>&1 &
    pid=$!
    echo "$pid" > "$pidfile"
else
    echo "$pid" > "$pidfile"
fi
i=0
while [ ! -S "$sock" ] && [ "$i" -lt 8 ]; do
    sleep 1
    i=$((i+1))
done
[ -S "$sock" ] && owned "$pid" || fail "Daemon failed. Check tailscaled.log"
ts status --peers=false >/dev/null 2>&1 || :
i=0
while :; do
    state=$(backend)
    case "$state" in
        Running|NeedsLogin|Stopped|NeedsMachineAuth) break ;;
    esac
    [ "$i" -lt 8 ] || break
    sleep 1
    i=$((i+1))
done
if [ "$state" = Stopped ]; then
    ts up --timeout=20s >/dev/null 2>&1 || :
    state=$(backend)
fi
if [ "$state" = NeedsLogin ]; then
    [ -s "$kit/auth.key" ] || fail "Add tailscale-kit/auth.key and retry"
    tr -d '[:space:]' < "$kit/auth.key" > "$clean"
    [ -s "$clean" ] || fail "Empty enrollment key"
    result=0
    ts up --auth-key="file:$clean" --hostname=kindle-scribe --accept-dns=false --reset \
        --timeout=35s >/dev/null 2>&1 || result=$?
    rm -f "$clean"
    state=$(backend)
    if [ "$state" = NeedsMachineAuth ]; then fail "Approve Kindle in Tailscale Admin"; fi
    [ "$result" -eq 0 ] || fail "Login failed. Check key, time and Wi-Fi."
fi
if [ "$state" = NeedsMachineAuth ]; then fail "Approve Kindle in Tailscale Admin"; fi
[ "$state" = Running ] || { report; fail "Check Internet access and retry"; }
ip=$(address)
[ -n "$ip" ] || fail "No Tailscale IPv4 yet. Retry start."
printf '%s\n' "$ip" > "$kit/tailscale_ip.txt"
if ! listening && [ -f /mnt/us/documents/dropbear-ssh.sh ]; then
    /bin/sh /mnt/us/documents/dropbear-ssh.sh </dev/null >/dev/null 2>&1 || :
    sleep 1
fi
report
