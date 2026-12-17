#!/bin/sh
set -eu
umask 077
base=/var/local/tailscale
src=/mnt/us/tailscale-kit/bin
say() {
    printf '%s\n' "$1"
    if command -v eips >/dev/null 2>&1; then eips 1 3 "$1" 2>/dev/null || :; fi
}
fail() { say "$1"; exit 1; }
mkdir -p "$base/bin" "$base/state" "$base/run" || fail "Cannot create Tailscale folders"
chmod 700 "$base" "$base/state" "$base/run"
cd "$base/bin"
need=0
for name in tailscale tailscaled; do
    [ -s "$src/$name" ] || fail "Missing kit binary: $name"
    if ! cmp -s "$src/$name" "$name"; then
        bytes=$(wc -c < "$src/$name")
        need=$((need + bytes / 1024 + 1))
    fi
done
if [ "$need" -gt 0 ]; then
    free=$(df -Pk "$base" | awk 'END {print $4}')
    [ "$free" -ge "$((need + 8192))" ] || fail "Insufficient free space on /var/local"
    trap 'rm -f tailscale.new tailscaled.new' EXIT
    for name in tailscale tailscaled; do
        if ! cmp -s "$src/$name" "$name"; then
            cp "$src/$name" "$name.new" || fail "Copy failed: $name"
            chmod 0755 "$name.new"
            cmp -s "$src/$name" "$name.new" || fail "Copy mismatch: $name"
            "./$name.new" --version >/dev/null 2>&1 || fail "Cannot execute $name on /var/local"
        fi
    done
    for name in tailscale tailscaled; do
        if [ -f "$name.new" ]; then mv -f "$name.new" "$name"; fi
    done
fi
chmod 0755 tailscale tailscaled
./tailscale --version || fail "Tailscale version check failed"
say "Tailscale installed. Run ts-start.sh."
