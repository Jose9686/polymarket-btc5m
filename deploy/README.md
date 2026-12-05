# Hosting the trading server

```
git clone <repo> ~/polymarket-btc5m && cd ~/polymarket-btc5m
cp .env.example .env && nano .env && chmod 600 .env     # your Polymarket US API key
UI_PASSWORD='choose-one' deploy/install.sh              # prints https://<ip-with-dashes>.sslip.io
```

- `app/serve.py` (stdlib Python, no pip) serves the page, proxies Polymarket's public APIs with a disk cache
  (`~/desk-ui-cache`) and runs the trading loops. systemd unit `desk-ui`, loopback only, reads `.env`.
- Caddy is the public face: HTTPS from Let's Encrypt on `<ip>.sslip.io` (no domain to buy) and a login
  (`UI_LOGIN`, default `owner`). Ports 80 and 443 must be open in your cloud firewall; the script opens them in
  the host firewall.
- Update: `git pull && UI_PASSWORD=... deploy/install.sh`. Logs: `journalctl -u desk-ui -u caddy -n 50`.
- Stop: `sudo systemctl disable --now desk-ui caddy`.
- Local, no install: `python3 app/serve.py --port 8080` and open http://localhost:8080/btc.html.
