#!/usr/bin/env bash
# Explicit installation only. Does not restart collector or alter frozen source/registry.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
BUNDLE=/opt/moex-research-forward-20261112-r2
DEST=/usr/local/lib/moex-research-network-diagnostics
DROPIN=/etc/systemd/system/moex-research-forward.service.d
[[ "$EUID" -eq 0 ]] || { echo 'ERROR: root required'; exit 1; }
[[ -f "$BUNDLE/BUNDLE_MANIFEST.sha256" && ! -L "$BUNDLE" ]]
(cd "$BUNDLE" && sha256sum --check --status BUNDLE_MANIFEST.sha256)
for path in "$DEST" "$DROPIN"; do
  [[ ! -L "$path" && "$(realpath -m "$path")" == "$path" ]]
  install -d -o root -g root -m 0755 "$path"
done
install -o root -g root -m 0644 "$ROOT/scripts/ops/research_network_observer.py" "$DEST/"
install -o root -g root -m 0644 "$ROOT/src/moex_bot/network_diagnostics.py" "$DEST/"
install -o root -g root -m 0644 "$ROOT/deploy/research-report/network.conf" "$DROPIN/20-network-diagnostics.conf"
echo 'PASS: diagnostics launcher installed; frozen code, registry and services unchanged until explicit reload/restart'
