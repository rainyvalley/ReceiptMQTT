#!/usr/bin/env bash
# Make a self-signed certificate for the control panel's HTTPS.
# Usage: scripts/make-cert.sh [directory] [host name or IP ...]
# Default directory: ./certs. Writes panel.crt and panel.key there.
set -euo pipefail

dir="${1:-certs}"
[ $# -gt 0 ] && shift
names=("${@:-localhost}")
san="DNS:localhost,IP:127.0.0.1"
for n in "${names[@]}"; do
  if [[ "$n" =~ ^[0-9.]+$ || "$n" == *:* ]]; then san+=",IP:$n"; else san+=",DNS:$n"; fi
done

mkdir -p "$dir"
umask 077
openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -subj "/CN=${names[0]}" -addext "subjectAltName=$san" \
  -keyout "$dir/panel.key" -out "$dir/panel.crt" 2>/dev/null
# The certificate is public: world-readable so any container user can serve
# it. The key is private and belongs to the container's unprivileged app user
# (uid/gid 10001), so the app can read it and nobody else can.
chmod 644 "$dir/panel.crt"
if ! chown 10001:10001 "$dir/panel.key" 2>/dev/null; then
  echo "WARNING: could not give $dir/panel.key to uid 10001 (the container's" >&2
  echo "         app user). Run: sudo chown 10001:10001 $dir/panel.key" >&2
  echo "         or the panel cannot read the key and stays on plain HTTP." >&2
fi
chmod 600 "$dir/panel.key"
echo "Wrote $dir/panel.crt (mode 644) and $dir/panel.key (mode 600, uid 10001)"
echo "Certificate valid for: $san"
