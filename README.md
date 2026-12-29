# Intraday Zerodha Trading System

Engineering system for defined-risk Nifty and Bank Nifty CE/PE buys. Paper trading can hold up to 3 F&O positions at once, with a 5% stop and 10% target. Before 11:30 IST the loop chases morning momentum. After 11:30 it analyses 5/10/15-minute charts, with an optional LLM overlay, and then takes only the planned side. Deterministic code sizes, vetoes, and executes. This is not financial advice.

## What you need

- Python 3.11+
- Paid Kite Connect plan (history and WebSocket)
- Zerodha account; F&O enabled if you use the options book
- Static IPv4 before any live API order
- Daily manual Kite login; 2FA is never stored

## Setup

```powershell
cd e:\Trading
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env
```

Fill `KITE_API_KEY`, `KITE_API_SECRET`, and dashboard credentials in `.env`. In the Kite developer console set the redirect URL to `http://127.0.0.1:8000/kite/callback`.

## Run

```powershell
python -m trader serve
```

Open http://127.0.0.1:8000 (default user `admin` / password from `.env`). Log in with Zerodha, then confirm holdings and a live quote.

## Render deploy

Paper trading needs an always-on process. Use two Render services:

- **trader-phone**: https://trader-phone.onrender.com — open this on your phone.
- **trader-paper**: https://trader-paper-c53f.onrender.com — this runs the paper loop and serves the dashboard.

Free web services sleep after 15 minutes without traffic and cannot attach a disk. Paper trade history is stored in PostgreSQL when `DATABASE_BACKEND=postgres`. The filesystem JSON/CSV ledger is an export only. The app pings its own public `/health` URL every 8 minutes from 08:30 to 15:45 IST so paper trading can stay awake through 15:30. GitHub Actions also pings `https://trader-paper-c53f.onrender.com/health` as a backup.

1. Push this repo to GitHub.
2. In Render, create a Blueprint from `render.yaml`. The current Blueprint uses the free plan.
3. Set secrets: `KITE_API_KEY`, `KITE_API_SECRET`, `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD`, `SESSION_ENCRYPTION_KEY`, and `DATABASE_URL`.
4. For `DATABASE_URL`, copy the Supabase **Session pooler** URI, not the direct `db.<project>.supabase.co` URI. Render cannot reach the direct IPv6 host. The pooler host looks like `aws-<index>-<region>.pooler.supabase.com`, the user is `postgres.<project-ref>`, and the port is `5432`.
5. Confirm `DATABASE_BACKEND=postgres`, `DATABASE_SSL_MODE=require`, `LIVE_ORDERS_ENABLED=false`, `PAPER_LOOP_CLEAN=false`, and `AUTONOMY_LEVEL=L1`.
6. After the first successful deploy, initialize the paper account once with `PAPER_ACCOUNT_INITIALIZE=true`, then remove that variable. Do not leave it enabled.
7. In the Kite developer console set the redirect URL to `https://trader-paper-c53f.onrender.com/kite/callback`.
8. On the phone: open https://trader-phone.onrender.com, sign in, complete Zerodha 2FA, then leave it. Reopen anytime to see paper status.
9. Open **History** on the dashboard to see every saved day, trade, P&amp;L, and analysis. Download the JSON/CSV ledger if you want a copy off the server.

Kite tokens expire at 06:00 IST. Log in again each morning before 09:15. Live orders stay off.

Nightly research:

```powershell
python -m trader nightly
```

## Safety defaults

- Autonomy starts at **L1 paper**
- `LIVE_ORDERS_ENABLED=false`
- `PAPER_LOOP_CLEAN=false`
- Live executor refuses orders until paper is marked clean, live is enabled, and autonomy is L2/L3
- L2 still requires Approve on the dashboard or Telegram
- Kill switch on the dashboard flattens paper positions and blocks entries

## Tests

```powershell
pytest
```

## Autonomy ladder

L0 research → L1 paper → L2 approval-gated tiny live size → L3 only for whitelisted setups after clean L2. Demote on halt or unexplained mismatch.
