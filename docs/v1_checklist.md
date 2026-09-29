# Paper Trading Platform v1 – Completion Checklist

Use this as our single source of truth for v1. Mark items as \[x]\ when complete.

---

## 0. Pre-work & Environment

- [ ] Oracle Cloud Ubuntu VM is running and reachable (SSH / RDP).
- [ ] Python 3.10+ installed on VM.
- [ ] Git repo created (private) and initial commit pushed.
- [ ] IB Gateway installed and configured on VM (paper mode, port 4002, 127.0.0.1).
- [ ] IB Gateway can be started and stays connected.
- [ ] Telegram bot created; bot token and chat ID saved locally (not committed).

---

## 1. Project Structure & Config

- [ ] Basic project layout created (folders: \pp/\, \config/\, \logs/\, \data/\, etc.).
- [ ] \config.yaml\ (or \config.json\) created with sections:
  - [ ] \execution_mode\ (RESEARCH_ONLY / PAPER_APPROVAL_REQUIRED / STOP)
  - [ ] \roker\ (mode, host, port, client_id)
  - [ ] \isk\ (max_open_positions, max_new_trades_per_day, risk_per_trade_pct, daily_loss_breaker_pct)
  - [ ] \strategy\ (name + params for trend_volume_swing_long_v1)
  - [ ] \	elegram\ (bot_token, chat_id – via env or secrets, not committed)
- [ ] Config loader module implemented (\config.py\) with validation and safe defaults.
- [ ] \.env\ + \.env.example\ created for secrets; \.env\ added to \.gitignore\.

---

## 2. IBKR Connectivity & Data

- [ ] IBKR client module implemented (\ib_client.py\):
  - [ ] Connect to IB Gateway (paper).
  - [ ] Handle disconnect/reconnect logic.
  - [ ] Fetch real-time/delayed quotes (bid/ask/last/volume).
  - [ ] Fetch historical bars (daily, at least 200 days).
- [ ] Data module implemented (\data.py\):
  - [ ] Compute SMA(50), SMA(200).
  - [ ] Compute 1-month and 3-month returns.
  - [ ] Compute 30-day average volume.
  - [ ] Compute RSI(14).
- [ ] End-to-end test:
  - [ ] Can fetch data for at least 5 watchlist symbols and print key metrics.

---

## 3. Earnings Gate (Minimal)

- [ ] Earnings data representation defined (e.g., \earnings.json\ or CSV with \symbol, earnings_date\).
- [ ] Loader for earnings data implemented.
- [ ] Earnings gate logic:
  - [ ] If earnings date missing ? BLOCKED.
  - [ ] If earnings within \earnings_block_days\ ? BLOCKED.
  - [ ] Otherwise ? PASS (from earnings perspective).
- [ ] Integration test:
  - [ ] Given test symbols with known earnings dates, gate returns correct BLOCKED/PASS.

---

## 4. Strategy Logic (v1)

- [ ] Strategy module implemented (\strategy.py\) for \	rend_volume_swing_long_v1\:
  - [ ] Price above SMA(50) and SMA(200).
  - [ ] 1-month return within configured range (e.g., 3–10%).
  - [ ] 30-day avg volume > configured threshold (e.g., 300k).
  - [ ] RSI within configured range (e.g., 45–70).
  - [ ] Combine with earnings gate ? final decision: PASS / WATCH / BLOCKED.
- [ ] Rule card output:
  - [ ] For each symbol, can generate a human-readable rule summary (pass/fail per rule).
- [ ] Test run:
  - [ ] Run scanner on watchlist (10–15 symbols) and verify classifications look reasonable.

---

## 5. Proposals & Risk Sizing

- [ ] Proposal data model defined (e.g., \proposal.json\ or simple DB/CSV):
  - [ ] Fields: id, symbol, side, entry_price, stop_price, target_price, size, risk_pct, risk_usd, rationale, status.
- [ ] Risk-sizing logic:
  - [ ] Given account equity, risk_per_trade_pct, entry, stop ? compute shares/notional.
  - [ ] Enforce max_open_positions and max_new_trades_per_day.
- [ ] Proposal generator:
  - [ ] For each PASS symbol, create a proposal record with sized position.
- [ ] Test:
  - [ ] Manually verify position sizes and risk numbers for a few examples.

---

## 6. Telegram Notifications & Approval

- [ ] Telegram module implemented (\
otifications.py\):
  - [ ] Send message with proposal details (ticker, entry/stop/target, size, risk, brief rationale).
  - [ ] Include inline buttons or clear commands: \APPROVE <id>\ / \REJECT <id>\.
- [ ] Command handler:
  - [ ] Listen for approval/rejection messages.
  - [ ] Update proposal status accordingly.
- [ ] End-to-end test:
  - [ ] Generate a test proposal ? receive Telegram message ? approve/reject ? see status update in logs.

---

## 7. Order Execution (Paper Only)

- [ ] Orders module implemented (\orders.py\):
  - [ ] Submit paper order via IBKR (limit or market) for approved proposals.
  - [ ] Track order ID, status, fill price, quantity.
- [ ] Order monitoring:
  - [ ] Periodically check order status (filled, canceled, rejected).
  - [ ] Update proposal/order records accordingly.
- [ ] Safety checks:
  - [ ] No order if \execution_mode\ is not \PAPER_APPROVAL_REQUIRED\.
  - [ ] No order if max positions or daily trade limit reached.
- [ ] Test:
  - [ ] Approve a test proposal ? confirm paper order appears in IBKR TWS/Gateway.
  - [ ] Verify fill/cancel handling works.

---

## 8. Exit Monitoring (Semi-Manual)

- [ ] Position tracking:
  - [ ] Maintain list of open paper positions from IBKR.
- [ ] Stop/target monitoring:
  - [ ] For each open position, check if last price crosses stop or target.
- [ ] Exit alerts:
  - [ ] When stop/target hit, send Telegram alert with proposed exit (SELL all).
  - [ ] Require manual approval before sending exit order (v1).
- [ ] Exit order execution:
  - [ ] On approval, submit exit order via IBKR.
- [ ] Test:
  - [ ] Simulate (or wait for) a stop/target hit ? confirm alert and exit flow.

---

## 9. Logging, Audit, and Trade Journal

- [ ] Audit log module (\udit.py\):
  - [ ] Append-only log of:
    - [ ] Scan start/end, errors, data-quality issues.
    - [ ] Execution-mode changes, kill-switch activation.
    - [ ] Proposal created/approved/rejected.
    - [ ] Order submitted/filled/canceled/rejected.
- [ ] Trade journal module (\journal.py\):
  - [ ] For each closed trade, record:
    - [ ] Entry/exit dates, prices, size.
    - [ ] P&L ($ and %), R-multiple.
    - [ ] Strategy version + rule snapshot.
    - [ ] Notes field.
- [ ] Log storage:
  - [ ] Logs written to \logs/\ as JSON/CSV files with dates.
- [ ] Test:
  - [ ] Run a full cycle (scan ? proposal ? order ? fill ? exit) and confirm entries appear in audit log and journal.

---

## 10. Safety & Kill Switch

- [ ] Kill switch implementation:
  - [ ] \execution_mode = STOP\ blocks scans, proposals, and orders.
  - [ ] Mode can be changed via config + safe reload (or simple restart).
- [ ] Daily loss circuit breaker:
  - [ ] Compute daily paper P&L.
  - [ ] If loss > \daily_loss_breaker_pct\, automatically pause new entries (mode change or internal flag).
- [ ] Test:
  - [ ] Set mode to STOP ? confirm nothing runs.
  - [ ] Simulate daily loss threshold (can be manual test) ? confirm new entries blocked.

---

## 11. End-to-End Dry Run

- [ ] Full dry run with real IBKR paper account:
  - [ ] Load watchlist (10–15 U.S. stocks/ETFs).
  - [ ] Run scanner for at least 3 separate days.
  - [ ] Generate proposals, approve at least 5–10 trades over time.
  - [ ] Let trades run to fill and exit (or manually close).
  - [ ] Verify:
    - [ ] All steps appear in audit log.
    - [ ] Trade journal has complete records.
    - [ ] P&L calculations look correct.
- [ ] Notes document:
  - [ ] Create \docs/v1_dry_run_notes.md\ with:
    - [ ] What worked well.
    - [ ] Issues encountered.
    - [ ] Ideas for v1.1 / v2.

---

## 12. v1 “Done” Decision

- [ ] Confirm success criteria met:
  - [ ] Stable IBKR paper integration.
  - [ ] Scanner + earnings gate + strategy working.
  - [ ] Telegram approval flow working.
  - [ ] Paper orders + exits working.
  - [ ] Audit log + trade journal complete.
  - [ ] At least 10–20 paper trades executed end-to-end.
- [ ] Decision:
  - [ ] [ ] v1 is DONE – ready to plan v2 (options / TSX / macro / portal).
  - [ ] [ ] v1 needs minor fixes – list them in \docs/v1_todo.md\.
  - [ ] [ ] v1 needs major changes – describe in \docs/v1_retrospective.md\.

---

Use this file as our working tracker. As we complete tasks, we will update the checkboxes together.
