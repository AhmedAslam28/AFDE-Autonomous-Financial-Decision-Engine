<div align="center">

<img src="static/logoname.png" alt="AFDE Logo" width="280" style="border-radius:12px"/>

# AFDE — Autonomous Financial Decision Engine

**Multi-agent system that analyses stocks, portfolios and markets: BUY / HOLD / SELL verdicts computed from sourced data by explicit rules, explained by LLM agents, and tracked against SPY afterwards.**

![Python](https://img.shields.io/badge/Python-3.11-3B82F6?style=flat-square&logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.1-111827?style=flat-square&logo=flask&logoColor=white)
![OpenAI](https://img.shields.io/badge/OpenAI_Agents_SDK-0.3.0-10B981?style=flat-square&logo=openai&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-Model_Context_Protocol-8B5CF6?style=flat-square)

</div>

---

▶️ **Watch Full Demo : AFDE in action**

<a href="https://youtu.be/SbgSi8ySSxc">
  <img src="https://img.shields.io/badge/Watch%20on%20YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white">
</a>

## What is AFDE?

You type a goal — *"Should I invest in NVIDIA long term?"* — and AFDE pulls live data from Yahoo Finance, SEC EDGAR, FRED and Tavily, scores it, runs four specialist agents and a bull/bear debate, and returns a sourced, explainable decision.

The key design rule: **the decision is made in code, not by the LLM.** Raw metrics flow into a deterministic scoring layer that produces factor scores, a composite score, a verdict and a confidence. The LLM agents and the debate *explain* those numbers; they cannot change them. The same data always gives the same verdict, and every number in the verdict can be traced to a source.

---

<img src="Architecture Diagram.png" alt="AFDE arch" style="border-radius:12px"/>

## Core Architecture

```
goal ──► orchestrator (parse ticker / mode)
           │
           ▼
   data layer (scoring/data_layer.py)       raw metrics + source URLs
   Yahoo · SEC Form 4 · FRED · Tavily  ─────────────────────────────┐
           │                                                        │
           ▼                                                        │
   deterministic scoring (scoring/)                                 │
   factor scores · coverage · composite · verdict · confidence      │
           │                                                        │
           ├── confidence < 70? re-fetch the lowest-coverage factor │
           │   (wider window), re-score, re-run only that agent     │
           ▼                                                        ▼
   4 LLM agents via MCP (explain their factor)      audit trail (data-level)
           ▼
   bull / bear / judge debate (explains the computed verdict)
           ▼
   result · forward tracking vs SPY · alerts · emails
```

### 1. Data layer
`scoring/data_layer.py` calls the same functions the MCP servers expose, in-process, and keeps every metric with its source and URL:

| Factor | Source | Raw metrics |
|--------|--------|-------------|
| **Fundamental** | Yahoo Finance | P/E, revenue growth, operating margin, debt/equity, FCF yield |
| **Insider** | SEC EDGAR Form 4 XML | open-market buys (code `P`) and sells (code `S`) by value, distinct buyers/sellers, cluster buying (≥3 distinct insiders buying within 30 days); grants/exercises/tax withholding are counted separately and ignored for scoring |
| **Macro** | FRED · CBOE VIX | 10y–2y spread, Fed funds trajectory, VIX |
| **Sentiment** | Tavily news | positive vs negative headline balance, article count |

SEC requests use a `SEC_USER_AGENT` header, a per-process rate limiter (`SEC_MAX_RPS`, default 3/s) and a ticker→CIK map cached on disk with a TTL.

### 2. Deterministic scoring (`scoring/`)
- Each factor maps raw metrics to a 0–100 sub-score with piecewise-linear rules (`scoring/factors.py`) and reports **coverage** (share of its inputs that were actually available).
- **Composite** = weighted average of factor scores (insider 3, fundamental 2, macro 1.5, sentiment 1).
- **Verdict**: composite ≥ 60 → BUY, ≤ 40 → SELL, otherwise HOLD; if confidence < 35 → HOLD (not enough data to act).
- **Confidence** = 100 × weighted coverage × (0.6 + 0.4 × agreement), where agreement falls as factor scores disagree (dispersion). It measures *how much data we had and whether it pointed the same way* — not how sure an LLM sounds.

All thresholds are configurable in `.env`.

### 3. Self-reflection loop
If computed confidence is below `CONFIDENCE_THRESHOLD` (70), the orchestrator picks the untried factor with the lowest coverage, re-fetches it with a wider window (e.g. insider 90 → 180 days), re-scores, and re-runs only that agent with a targeted prompt listing exactly what was missing. Up to `MAX_LOOPS` (3) times.

### 4. Agents and debate (explanation only)
Four OpenAI Agents SDK agents run concurrently, each connected to its MCP server(s) over stdio, and receive their computed factor block. They return a summary and cited data points. The Bull and Bear argue from the scorecard; the judge (temperature 0, fixed seed) explains the computed verdict and must cite the composite and factor numbers. Its reasoning is shown, but `decision` and `confidence` always come from the scoring layer.

### MCP servers
```
market_data_server.py  → Yahoo Finance (prices, fundamentals, analyst data)
sec_server.py          → SEC EDGAR (10-K list, Form 4 parsed transactions)
news_server.py         → Tavily (news search)
macro_server_proc.py   → FRED (Treasury yields, Fed funds) + VIX
document_server.py     → PDF/CSV parser (annual reports, portfolio files)
```
Each can be inspected on its own with the MCP Inspector (`npx @modelcontextprotocol/inspector`).

---

## Analysis Modes

- **Single stock** — the full pipeline above.
- **Compare two** — both tickers are scored independently; the higher composite wins. An LLM writes the comparison.
- **Macro only** — stance (BULLISH / NEUTRAL / BEARISH) from the macro factor score; an LLM explains it.
- **Portfolio** — CSV upload (`ticker, shares, cost_basis`). Top holdings are scored; concentration risk is computed by rule (top weight ≥ 40% or SELL weight ≥ 50% → HIGH; ≥ 25% or any SELL → MEDIUM).
- **Document upload** — PDF annual reports / earnings filings are parsed and given to the agents as context (they do not feed the scoring layer).
- **URL research** — paste a public article URL; it is fetched behind an SSRF guard (public IPs only, ports 80/443, redirects re-checked, 2 MB / 10 s limits) and added to the sentiment context.

## Features

- **Live streaming (SSE)** — stage changes, factor scores and agent output stream to the UI.
- **Forward tracking vs SPY** — every BUY/SELL/HOLD stores the entry price and SPY's price. After 30 days a job reads the historical close on the first trading day on/after decision + 30 days for both, and records the stock return, SPY return and excess return. The dashboard shows win rate (BUY and SELL only; HOLD is tracked but excluded), and average return and excess return per verdict. This is forward paper-tracking of live calls, not a historical backtest.
- **Macro regime** — a daily job classifies the regime (risk-on, rate shock, stagflation, recession, neutral) from FRED + VIX. It is shown as context; it does not adjust confidence.
- **Agent memory** — previous analyses of the same ticker are summarised for the agents ("what changed since last time").
- **Price alerts** — each BUY registers a 10% drop alert, checked daily.
- **Email** (SMTP, opt-in per user) — verdict email, daily watchlist brief with price moves and **signal reversals** (a factor moving ≥ 20 points or the verdict changing between a ticker's two latest analyses; each reversal is notified once), sign-out summary, price-drop alerts.
- **Audit trail** — every computed metric with its source and link (EDGAR links use the real CIK), each factor's score, coverage and missing inputs; LLM narrative is labelled separately as not used in scoring.
- **Plain-English mode**, **What would change this decision?**, **follow-up questions**, **watchlist**, **ticker autocomplete**, **PDF export** (ReportLab).

## Security

- Passwords hashed with Werkzeug (`scrypt`/`pbkdf2`); legacy SHA-256 hashes are upgraded on next login.
- `SECRET_KEY` is required when `APP_ENV=production`; secure, HttpOnly, SameSite cookies.
- CSRF protection on all forms and JSON POSTs.
- Admin-only routes (`/test_brief`, `/backtest/resolve`) via `ADMIN_EMAILS`; alerts/notifications are checked for ownership.
- Rate limits on analysis/LLM endpoints and optional daily caps per user and for guests.
- All user/LLM/external text is escaped before rendering (HTML, emails, PDF).

---

## Running locally

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                    # fill in OPENAI_API_KEY at minimum
python app.py                                           # http://localhost:5000
python worker.py                                        # scheduled jobs (separate terminal)
```

Only `OPENAI_API_KEY` is required to run an analysis. Without `FRED_API_KEY` / `TAVILY_API_KEY` the macro / sentiment factors have low coverage, which lowers confidence (and can push the verdict to HOLD) instead of failing. Set `SEC_USER_AGENT` to your name and email — SEC requires it.

Run a single job once: `python worker.py --once tracking|brief|alerts|macro`.

### Docker

```bash
cp .env.example .env
docker compose up --build
```
Runs `web` (gunicorn) and `worker` (APScheduler) sharing one SQLite file on the `afde-data` volume.

### Tests

```bash
pip install -r requirements-dev.txt
ruff check .
pytest -q
```
The suite is fully offline: network, LLM and SMTP are mocked and a socket guard fails any test that tries to reach the internet. It covers Form 4 parsing and insider scoring (XML fixtures), the scoring/verdict/confidence rules, the reflection loop and judge override, forward tracking vs SPY, SSRF, auth/CSRF/admin/rate limits, the single database, reversal de-duplication and import/scheduler smoke tests. CI runs the same on every push (`.github/workflows/ci.yml`).

## Deployment notes

- Run **one** gunicorn worker (threads are fine): SSE streams and the in-memory rate limiter live in-process. Scale out only after moving those to Redis.
- Run the scheduler in exactly one place: the `worker` process (default), or set `RUN_SCHEDULER_IN_WEB=1` for a single-process deployment.
- `DB_PATH` must point at persistent storage shared by web and worker. Default: `./data/afde.db`.
- Behind a reverse proxy (Railway, Render, nginx) set `TRUST_PROXY=1` and `APP_URL`.
- Scheduled jobs use `BRIEF_TIMEZONE` (default `Asia/Kolkata`); the brief runs at `BRIEF_TIME` (default `07:00`).

---

## Technology Stack

| Layer | Technology |
|-------|-----------|
| **LLM / Agents** | OpenAI GPT-4o · OpenAI Agents SDK (`openai-agents==0.3.0`) |
| **Agent Protocol** | Model Context Protocol (`mcp`) over stdio |
| **Decision logic** | Deterministic scoring layer (`scoring/`) |
| **Web** | Flask 3.1 · Flask-Login · Flask-WTF (CSRF) · Flask-Limiter · SSE |
| **Data** | yfinance · SEC EDGAR · FRED · Tavily · pdfplumber · pandas |
| **Scheduling** | APScheduler in a separate worker process |
| **Database** | SQLite (WAL), single file |
| **PDF / Email** | ReportLab · smtplib |
| **Ops** | Gunicorn · Docker / docker compose · GitHub Actions (ruff + pytest) |
| **Frontend** | Vanilla JS · CSS animations · SSE |

## Project Structure

```
├── app.py                 Flask routes, auth, rate limits, CSRF
├── worker.py              Scheduler process (or --once <job>)
├── jobs.py                Scheduled job definitions
├── engine.py              Pipeline coordinator for all modes
├── db.py                  Single SQLite connection + schema/migrations
├── llm.py                 Lazy OpenAI clients
├── security.py            Password hashing, secret key, admin check
├── config.py              Settings, thresholds, prompts
├── document_processor.py  PDF/CSV → DocumentContext
├── scoring/               data_layer · factors · engine · model (the decision)
├── afde_agents/           orchestrator + fundamental/insider/macro/sentiment agents
├── mcp_servers/           market data · SEC · FRED · news · document MCP servers
├── debate/                bull · bear · judge
├── features/              tracking (backtest.py), alerts, audit, memory, emails,
│                          macro regime, PDF export, plain English, URL research, …
├── output/formatter.py    Final result builder
├── templates/ static/     UI
├── tests/                 offline pytest suite + Form 4 fixtures
├── Dockerfile  docker-compose.yml  .env.example
└── requirements.txt  requirements-dev.txt  ruff.toml
```

---

*AI-assisted analysis for educational purposes only. Not financial advice.*
