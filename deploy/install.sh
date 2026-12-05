#!/usr/bin/env bash
# deploy/install.sh — one command to host the trading UI on an Ubuntu box (Oracle or any VPS).
#
#   UI_PASSWORD='choose-one' deploy/install.sh            # from the repo root, as the normal user
#
# What it does (idempotent; re-run after every `git pull`):
#   1. checks app/serve.py exists
#   2. installs Caddy from Ubuntu's apt if missing
#   3. writes /etc/systemd/system/desk-ui.service (serve.py on 127.0.0.1:UI_PORT, loopback only)
#   4. writes /etc/caddy/Caddyfile: HTTPS on <ip>.sslip.io (or UI_HOST) with a login, proxying to it
#   5. opens TCP 80 and 443 in the host firewall (Oracle Ubuntu images reject them by default) and saves it
#   6. enables both services and checks /healthz
# Env: UI_PASSWORD (required for a real install), UI_LOGIN (owner), UI_PORT (8080), UI_HOST (auto),
#      UI_CACHE (~/desk-ui-cache), UI_DRY_RUN=<dir> renders the two files there and changes nothing.
# Still needed OUTSIDE the box (your cloud console): ingress TCP 80 and 443 in the VCN
# security list. Your API key goes in .env or ~/.polybot/, never in this script.
set -euo pipefail

DESK="$(cd "$(dirname "$0")/.." && pwd)"
HERE="$DESK/deploy"
LOGIN="${UI_LOGIN:-owner}"
PORT="${UI_PORT:-8080}"
CACHE="${UI_CACHE:-$HOME/desk-ui-cache}"
DRY="${UI_DRY_RUN:-}"

if [[ -z "${UI_HOST:-}" ]]; then
  IP="$(curl -fsS --max-time 5 https://ifconfig.me 2>/dev/null || true)"
  [[ -n "$IP" ]] || { echo "could not find the public IP; set UI_HOST=<name>"; exit 1; }
  UI_HOST="${IP//./-}.sslip.io"
fi

render() {  # render <template> <hash>
  sed -e "/^#/d" -e "s|__USER__|$(id -un)|g" -e "s|__DESK__|$DESK|g" -e "s|__CACHE__|$CACHE|g" -e "s|__HOME__|$HOME|g" \
      -e "s|__PORT__|$PORT|g" -e "s|__HOST__|$UI_HOST|g" -e "s|__LOGIN__|$LOGIN|g" \
      -e "s|__HASH__|$2|g" "$1"
}

if [[ -n "$DRY" ]]; then
  mkdir -p "$DRY"
  render "$HERE/desk-ui.service" "" > "$DRY/desk-ui.service"
  render "$HERE/Caddyfile" '$2a$14$DRYRUNHASH' > "$DRY/Caddyfile"
  echo "rendered to $DRY (host $UI_HOST, port $PORT)"; exit 0
fi

[[ -f "$DESK/app/serve.py" ]] || { echo "app/serve.py is missing"; exit 1; }
[[ -n "${UI_PASSWORD:-}" ]] || { echo "set UI_PASSWORD='...' (the login for the page)"; exit 1; }

command -v caddy >/dev/null || { sudo apt-get update -q && sudo apt-get install -y -q caddy; }
mkdir -p "$CACHE" "$HOME/.polybot" && chmod 700 "$HOME/.polybot"

HASH="$(caddy hash-password --plaintext "$UI_PASSWORD")"
render "$HERE/desk-ui.service" "" | sudo tee /etc/systemd/system/desk-ui.service >/dev/null
render "$HERE/Caddyfile" "$HASH" | sudo tee /etc/caddy/Caddyfile >/dev/null
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null

for p in 80 443; do
  sudo iptables -C INPUT -p tcp --dport "$p" -j ACCEPT 2>/dev/null \
    || sudo iptables -I INPUT 1 -p tcp -m state --state NEW --dport "$p" -j ACCEPT
done
command -v netfilter-persistent >/dev/null && sudo netfilter-persistent save >/dev/null || true

sudo systemctl daemon-reload
sudo systemctl enable --now desk-ui.service
sudo systemctl restart desk-ui.service
sudo systemctl enable caddy && sudo systemctl reload-or-restart caddy

for _ in $(seq 10); do curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null || { echo "desk-ui did not answer /healthz: journalctl -u desk-ui -n 50"; exit 1; }
echo "UI up: https://$UI_HOST  (login $LOGIN). Needs ingress TCP 80+443 in the Oracle security list."
