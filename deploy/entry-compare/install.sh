#!/usr/bin/env bash
# Install a separate immutable OFFLINE experiment, not a trading executor.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
DEST=/opt/moex-entry-compare-20261128-v1
STAGE=""
if [[ $# == 2 && "$1" == --staging ]]; then
  STAGE="$2"
  [[ "$STAGE" == /* && "$STAGE" != / && ! -L "$STAGE" ]] || exit 2
elif [[ $# != 0 || "$EUID" != 0 ]]; then
  printf 'Usage: sudo install.sh OR install.sh --staging ABSOLUTE_DIR\n' >&2
  exit 2
fi
TARGET="${STAGE}${DEST}"
[[ ! -e "$TARGET" ]] || { echo 'FAIL: immutable experiment already exists; no reset'; exit 2; }
if [[ -z "$STAGE" ]]; then
  /usr/bin/python3 -I -c 'import json; from pathlib import Path; assert json.loads(Path("/etc/moex-tinvest-bot/prod-long-once.json").read_bytes())["enabled"] is False'
  (cd /opt/moex-research-forward-20261112-r2 && sha256sum --check --status BUNDLE_MANIFEST.sha256)
fi
install -d -m 0755 "$TARGET" "${STAGE}/etc/systemd/system"
for file in entry_compare.py entry_compare_service.py entry_compare.json forward_diagnostics.py; do
  install -m 0644 "$ROOT/scripts/research/$file" "$TARGET/$file"
done
revision="$(git -C "$ROOT" rev-parse HEAD)"
printf 'revision=%s\nexecution_allowed=false\nnetwork=disabled\n' "$revision" > "$TARGET/BUILD_INFO"
for unit in moex-entry-compare.service moex-entry-compare.timer; do
  install -m 0644 "$ROOT/deploy/entry-compare/$unit" "${STAGE}/etc/systemd/system/$unit"
done
if [[ -n "$STAGE" ]]; then
  echo 'PASS: staging only; registration, services and source untouched'
  exit 0
fi
/usr/bin/python3 -I -B "$TARGET/entry_compare_service.py" register --bundle "$TARGET" \
  --source /var/lib/moex-research-forward-v2/shadow-evidence.sqlite3
(cd "$TARGET" && sha256sum entry_compare.py entry_compare_service.py entry_compare.json \
  forward_diagnostics.py registration.json BUILD_INFO > MANIFEST.sha256 && \
  sha256sum --check --status MANIFEST.sha256)
systemd-analyze verify /etc/systemd/system/moex-entry-compare.service \
  /etc/systemd/system/moex-entry-compare.timer
systemctl daemon-reload
systemctl enable --now moex-entry-compare.timer
systemctl start moex-entry-compare.service
echo 'PASS: offline comparison timer active; no trading services changed'
