# Intraday Zerodha Trading System

Engineering system for NSE cash MIS (long and short) plus defined-risk Nifty CE/PE buys. LLMs research off the live path. Deterministic code sizes, vetoes, and executes. This is not financial advice.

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

- **trader-phone**: free static site. Open this on your phone.
- **trader-paper**: free web service for now. This runs the paper loop and serves the dashboard.

Free web services sleep after 15 minutes without traffic, cannot attach a disk, and lose local SQLite on restart. The app now pings its own public `/health` URL every 8 minutes from 08:30 to 15:45 IST so paper trading can stay awake through 15:30. After deploy, also set GitHub Actions variable `RENDER_HEALTH_URL` to `https://<trader-paper>.onrender.com/health` as a backup ping. Upgrade to Starter and add a disk before relying on stored trade history across restarts.

1. Push this repo to GitHub.
2. In Render, create a Blueprint from `render.yaml`. The current Blueprint uses the free plan.
3. Set secrets: `KITE_API_KEY`, `KITE_API_SECRET`, `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD`, `SESSION_ENCRYPTION_KEY`.
4. Set `KITE_REDIRECT_URL` to `https://<trader-paper>.onrender.com/kite/callback` and add the same URL in the Kite developer console.
5. Set `PUBLIC_BASE_URL` to the web service URL and `STATIC_SITE_ORIGIN` to the static site URL.
6. Put the web service URL in `static-site/config.js` as `window.PAPER_DASHBOARD_URL`.
7. On the phone: open the static site, sign in, complete Zerodha 2FA, then leave it. Reopen anytime to see paper status.
8. In GitHub: Settings → Secrets and variables → Actions → Variables, add `RENDER_HEALTH_URL=https://<trader-paper>.onrender.com/health`.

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
