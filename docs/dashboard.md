# Stats in Telegram and on the web dashboard

One stats record, `data/stats.json`, feeds both places, so they always show the
same numbers and the same "as of" time.

```
IB Gateway --(read-only)--> trade bot --writes--> data/stats.json --> /stats in Telegram
                                                                 \--> dashboard (view-only)
```

## When the file is written

- At bot start-up.
- Every 5 minutes while the market is open (09:30-16:00 New York, trading days).
- With the 16:10 daily summary.
- Every time you send `/stats` (it refreshes first, then reads the file).
- A few seconds after you tap Approve or Reject, and after `/kill` or `/resume`
  (this light refresh updates proposals and the kill switch without calling IB Gateway).

If IB Gateway is down, the file keeps the last account figures and says when they
were read. Writing stats never places, changes or cancels an order.

## Telegram

- `/stats`: account value, today's P&L, open positions with their exit orders,
  closed trades, proposals by outcome, kill switch and mode.
- `/dashboard`: a link to the web page.
- Approving, rejecting, `/kill` and `/resume` stay in Telegram only.
- With `DASHBOARD_URL` set, `/stats`, `/status`, new proposals and the daily summary
  get an **Open dashboard** link button. It is a link only; it cannot trade.

## The dashboard

`python3 -m dashboard` from the repo folder. Standard-library Python only, so no
virtual environment. It reads `data/stats.json` and nothing else, never imports the
bot's code, never connects to IB Gateway, and accepts GET only (no buttons or forms).
It listens on `127.0.0.1:8050`; Caddy in front gives it HTTPS on your domain.

`/` is the page (refreshes itself every minute), `/api/stats` is the same record as
JSON, `/healthz` is a no-login health check. After 10 wrong passwords from one
address in 15 minutes it refuses logins from that address for 15 minutes.

## Setup on the server

1. Add to `~/trading-bot/.env` (never commit it):

   ```
   DASHBOARD_URL=https://trades.yourdomain.com
   DASHBOARD_USER=krishna
   DASHBOARD_PASSWORD=pick-a-long-password
   ```

   `chmod 600 ~/trading-bot/.env`. Restart the bot so the button appears:
   `sudo systemctl restart trading-bot`.

2. Service:

   ```
   sudo cp ~/trading-bot/deploy/trading-dashboard.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now trading-dashboard
   curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8050/   # 401 = running, asks for login
   ```

3. Domain: an A record for `trades.yourdomain.com` pointing to the server's public IP.

4. Caddy: install from its official Ubuntu package, copy `deploy/Caddyfile.example`
   to `/etc/caddy/Caddyfile` with your subdomain, then `sudo systemctl reload caddy`.

5. Ports: open TCP 80 and 443 in Oracle's security list and in
   `/etc/iptables/rules.v4` (above the REJECT line), then
   `sudo iptables-restore < /etc/iptables/rules.v4`.
   Ports 4002 (IB Gateway), 5900 (VNC) and 8050 (dashboard app) stay closed.

## Later: Telegram Mini App

To open it inside Telegram with no password, the page would check Telegram's signed
login data with the bot token and allow only your Telegram user ID. Not built yet;
`/api/stats` is there for it.
