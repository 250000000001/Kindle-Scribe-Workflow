#!/bin/sh
# Shared helpers are sourced by the start and stop scripts.
set -eu
umask 077
kit=/mnt/us/tailscale-kit
base=/var/local/tailscale
run=$base/run
sock=$run/tailscaled.sock
pidfile=$run/tailscaled.pid
daemon=$base/bin/tailscaled
say() {
    printf '%s\n' "$2"
    if command -v eips >/dev/null 2>&1; then eips 1 "$1" "$2" 2>/dev/null || :; fi
}
fail() { say 7 "$1"; exit 1; }
ts() { "$base/bin/tailscale" --socket="$sock" "$@"; }
owned() {
    case "$1" in ''|*[!0-9]*|0|1) return 1;; esac
    kill -0 "$1" 2>/dev/null || return 1
    exe=$(readlink "/proc/$1/exe" 2>/dev/null) || return 1
    [ "$exe" = "$daemon" ] || [ "$exe" = "$daemon (deleted)" ]
}
running() {
    pid=$(cat "$pidfile" 2>/dev/null || :)
    if owned "$pid"; then return 0; fi
    for proc in /proc/[0-9]*/exe; do
        candidate=${proc#/proc/}
        candidate=${candidate%/exe}
        if owned "$candidate"; then pid=$candidate; return 0; fi
    done
    return 1
}
backend() {
    ts status --json --peers=false 2>/dev/null |
        sed -n 's/.*"BackendState"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1
}
address() {
    ts ip -4 2>/dev/null | awk -F. 'NF==4 && $1==100 && $2>=64 && $2<128 {print; exit}'
}
listening() {
    # TCP 2022 = 07E6. Userspace networking needs a loopback-accessible listener.
    awk '$4=="0A" && $2 ~ /^(00000000|0100007F|00000000000000000000000000000000):07E6$/ {ok=1}
         END {exit !ok}' /proc/net/tcp /proc/net/tcp6 2>/dev/null ||
    awk '$4=="0A" && $2 ~ /^(00000000|0100007F):07E6$/ {ok=1}
         END {exit !ok}' /proc/net/tcp
}
report() {
    state=Stopped
    ip=unavailable
    if running; then
        say 3 "tailscaled running (PID $pid)"
        state=$(backend)
        ip=$(address)
    else
        say 3 "tailscaled stopped"
    fi
    say 4 "Backend: ${state:-unavailable}"
    say 5 "Tailscale IPv4: ${ip:-unavailable}"
    if listening; then
        say 6 "Dropbear :2022 listening"
    else
        say 6 "Run dropbear-ssh.sh for SSH :2022"
    fi
}
if [ "${TS_LIBRARY:-0}" != 1 ]; then report; fi
