"""
app.py — AFDE Flask application.

Run (dev):   python app.py                (set RUN_SCHEDULER_IN_WEB=1 to also run jobs)
Run (prod):  gunicorn -w 1 -k gthread --threads 8 app:app   +   python worker.py
"""
from __future__ import annotations
import asyncio, json, logging, os, re, sqlite3, uuid, sys, threading
from datetime import datetime
from functools import wraps
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import (Flask, render_template, request, jsonify, Response,
                   stream_with_context, redirect, url_for, flash, abort)
from flask_login import (LoginManager, UserMixin, login_user,
                         logout_user, login_required, current_user)
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

import config
from config import OPENAI_API_KEY, OPENAI_MODEL, APP_ENV, DATA_DIR
from db import connect, init_db
from security import (hash_password, verify_password, load_secret_key, is_admin)

from engine import run_afde
from document_processor import process_uploaded_file

from features.streaming     import create_session, get_events
from features.alerts        import (get_active_alerts, get_notifications,
                                    mark_notification_read, dismiss_alert)
from features.macro_regime  import get_current_regime
from features.memory        import get_ticker_history_summary, get_memory_context
from features.url_research  import fetch_url_content, UnsafeURLError
from features.backtest      import (check_outcomes, get_accuracy_stats, get_pending_decisions)
from features.morning_brief      import get_brief_preview
from features.email_notifications import (
    send_morning_brief, send_signout_summary,
    get_email_prefs, save_email_prefs,
)
from features.pdf_export    import generate_pdf
from features.plain_english import simplify_analysis
from features.ticker_search import search_tickers, get_ticker_info
from afde_agents.utils      import parse_json_output
from llm import get_sync_client, sampling_kwargs
import yfinance as yf

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("afde.app")

os.makedirs(os.path.join(DATA_DIR, "yf_cache"), exist_ok=True)
yf.set_tz_cache_location(os.path.join(DATA_DIR, "yf_cache"))

app = Flask(__name__)
app.secret_key = load_secret_key(APP_ENV)
app.config.update(
    MAX_CONTENT_LENGTH=int(os.getenv("MAX_UPLOAD_MB", "10")) * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=APP_ENV == "production",
    REMEMBER_COOKIE_SECURE=APP_ENV == "production",
)
if os.getenv("TRUST_PROXY") == "1":
    # Behind one reverse proxy (Railway/Render/nginx): trust X-Forwarded-* so
    # rate limiting sees the client IP rather than the proxy's.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

csrf = CSRFProtect(app)

UPLOAD_FOLDER = Path(DATA_DIR) / "uploads"; UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
ALLOWED_EXT   = {".pdf",".csv"}
TICKER_RE     = re.compile(r"^[A-Z0-9^][A-Z0-9.\-^=]{0,11}$")
SID_RE        = re.compile(r"^[A-Za-z0-9\-]{8,64}$")

init_db()   # tables are created on startup (web and worker)

# ── Rate limiting / daily caps (live-project guardrails) ────────────────────
# In-memory storage is correct here because the web app runs as ONE gunicorn
# worker (SSE queues are in-process too). Use a shared store (e.g. Redis via
# RATELIMIT_STORAGE_URI) if you ever scale out.
def _rate_key() -> str:
    return f"user:{current_user.id}" if current_user.is_authenticated else f"ip:{get_remote_address()}"

limiter = Limiter(_rate_key, app=app,
                  storage_uri=os.getenv("RATELIMIT_STORAGE_URI", "memory://"),
                  default_limits=[])
ANALYSIS_RATE_LIMIT = os.getenv("ANALYSIS_RATE_LIMIT", "5 per minute; 30 per hour")
LLM_RATE_LIMIT      = os.getenv("LLM_RATE_LIMIT", "20 per minute")
DAILY_ANALYSIS_CAP       = int(os.getenv("DAILY_ANALYSIS_CAP", "0"))        # per user, 0 = off
GUEST_DAILY_ANALYSIS_CAP = int(os.getenv("GUEST_DAILY_ANALYSIS_CAP", "0"))  # all guests, 0 = off


def _daily_cap_reached(uid: int) -> bool:
    cap = DAILY_ANALYSIS_CAP if uid else GUEST_DAILY_ANALYSIS_CAP
    if cap <= 0:
        return False
    conn = connect()
    n = conn.execute("SELECT COUNT(*) FROM analyses WHERE user_id=? AND created LIKE ?",
                     (uid, datetime.now().strftime("%Y-%m-%d") + "%")).fetchone()[0]
    conn.close()
    return n >= cap


@app.errorhandler(429)
def _rate_limited(e):
    return jsonify({"error": f"Rate limit exceeded ({e.description}). Try again shortly."}), 429


@app.errorhandler(CSRFError)
def _csrf_error(e):
    return jsonify({"error": "CSRF token missing or invalid — reload the page and try again."}), 400


# ── Auth ────────────────────────────────────────────────────────────────────
login_manager = LoginManager(app)
login_manager.login_view = "login_page"

class User(UserMixin):
    def __init__(self, id, username, email):
        self.id=id; self.username=username; self.email=email

@login_manager.user_loader
def load_user(uid):
    conn = connect()
    row  = conn.execute("SELECT id,username,email FROM users WHERE id=?",(uid,)).fetchone()
    conn.close()
    return User(*row) if row else None

@login_manager.unauthorized_handler
def _unauthorized():
    # Browser navigation → login page; fetch()/API calls → JSON 401
    wants_html = request.accept_mimetypes.best_match(["application/json", "text/html"]) == "text/html"
    if request.method == "GET" and wants_html:
        return redirect(url_for("login_page"))
    return jsonify({"error": "Login required"}), 401


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*a, **kw):
        if not is_admin(current_user):
            return jsonify({"error": "Admin only"}), 403
        return fn(*a, **kw)
    return wrapper


# ── DB helpers ───────────────────────────────────────────────────────────────
def save_result(result: dict, user_id:int=0, has_document:bool=False, doc_filename:str=""):
    conn = connect()
    mode = result.get("mode","single")
    ticker = result.get("ticker", result.get("winner",
             (result.get("holdings_analysed",["PORTFOLIO"])[0] if mode=="portfolio" else "MACRO")))
    decision = result.get("decision", result.get("overall_stance",
               result.get("winner_decision", result.get("overall_risk","?"))))
    cur = conn.execute("INSERT INTO analyses VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?)",
        (user_id, ticker, result.get("goal",""), decision, result.get("confidence",0),
         mode, result.get("loops_run",0), 1 if has_document else 0, doc_filename,
         json.dumps(result), datetime.now().strftime("%Y-%m-%d %H:%M")))
    conn.commit(); conn.close()
    return cur.lastrowid

def get_history(user_id:int=0, limit:int=30) -> list[dict]:
    if not user_id:
        return []   # guests share user_id 0, so never show "their" history
    conn = connect()
    rows = conn.execute(
        "SELECT ticker,decision,confidence,mode,created,loops_run,has_document,doc_filename "
        "FROM analyses WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id,limit)).fetchall()
    conn.close()
    return [{"ticker":r[0],"decision":r[1],"confidence":r[2],"mode":r[3],
             "created":r[4],"loops_run":r[5],"has_document":bool(r[6]),"doc_filename":r[7] or ""} for r in rows]

def get_watchlist(user_id:int) -> list[str]:
    conn = connect()
    rows = conn.execute("SELECT ticker FROM watchlist WHERE user_id=? ORDER BY added DESC",(user_id,)).fetchall()
    conn.close()
    return [r[0] for r in rows]

def get_uid(): return current_user.id if current_user.is_authenticated else 0
def allowed_file(f): return Path(f).suffix.lower() in ALLOWED_EXT

# ── Scheduler (only in single-process dev; production uses worker.py) ────────
scheduler = None
if os.getenv("RUN_SCHEDULER_IN_WEB") == "1":
    from jobs import start_background_scheduler
    scheduler = start_background_scheduler()
    logger.info("Scheduler running inside the web process (RUN_SCHEDULER_IN_WEB=1)")

# ── Auth routes ──────────────────────────────────────────────────────────────
@app.route("/login", methods=["GET","POST"])
@limiter.limit("10 per minute", methods=["POST"])
def login_page():
    if request.method == "POST":
        username = request.form.get("username","")
        password = request.form.get("password","")
        conn = connect()
        row  = conn.execute("SELECT id,username,email,password FROM users WHERE username=?",
                            (username,)).fetchone()
        ok, needs_rehash = verify_password(row[3], password) if row else (False, False)
        if ok and needs_rehash:
            # Transparent migration from legacy unsalted sha256
            conn.execute("UPDATE users SET password=? WHERE id=?", (hash_password(password), row[0]))
            conn.commit()
            logger.info("Migrated legacy password hash for user %s", row[0])
        conn.close()
        if ok: login_user(User(*row[:3])); return redirect(url_for("index"))
        flash("Invalid username or password")
    return render_template("login.html")

@app.route("/register", methods=["GET","POST"])
@limiter.limit("5 per minute", methods=["POST"])
def register_page():
    if request.method == "POST":
        username = request.form.get("username","").strip()
        email    = request.form.get("email","").strip()
        password = request.form.get("password","")
        if not username or not email or len(password) < 8:
            flash("Username, email and a password of at least 8 characters are required")
            return render_template("register.html")
        conn = connect()
        try:
            conn.execute("INSERT INTO users VALUES (NULL,?,?,?,?)",
                         (username, email, hash_password(password), datetime.now().isoformat()))
            conn.commit()
            row = conn.execute("SELECT id,username,email FROM users WHERE username=?",
                               (username,)).fetchone()
            login_user(User(*row)); return redirect(url_for("index"))
        except sqlite3.IntegrityError:
            flash("Username or email already exists")
        finally:
            conn.close()
    return render_template("register.html")

@app.route("/logout")
def logout():
    if current_user.is_authenticated:
        uid      = current_user.id
        username = current_user.username
        email    = current_user.email
        # Send session summary email in background thread (non-blocking)
        threading.Thread(
            target=send_signout_summary,
            args=(uid, username, email),
            daemon=True
        ).start()
    logout_user()
    return redirect(url_for("login_page"))

# ── Main routes ──────────────────────────────────────────────────────────────
@app.route("/")
def index():
    uid = get_uid()
    return render_template("index.html",
        history=get_history(uid), regime=get_current_regime(),
        alerts=get_active_alerts(uid) if uid else [],
        notifications=get_notifications(uid, unread_only=True) if uid else [],
        watchlist=get_watchlist(uid) if uid else [],
        unread_count=len(get_notifications(uid, unread_only=True)) if uid else 0,
        is_admin=is_admin(current_user))

@app.route("/analyse", methods=["POST"])
@limiter.limit(lambda: ANALYSIS_RATE_LIMIT)
def analyse():
    data = request.get_json(silent=True) or {}
    goal = data.get("goal","").strip()[:500]
    sid  = data.get("session_id","")
    if not goal: return jsonify({"error":"No goal provided"}),400
    if not config.OPENAI_API_KEY: return jsonify({"error":"OPENAI_API_KEY not configured"}),503
    uid = get_uid()
    if _daily_cap_reached(uid): return jsonify({"error":"Daily analysis limit reached. Try again tomorrow."}),429
    try:
        result = asyncio.run(run_afde(goal, verbose=False, session_id=sid, user_id=uid))
        save_result(result, uid)
        return jsonify(result)
    except ValueError as e: return jsonify({"error":str(e)}),400
    except Exception as e:
        logger.exception("Analysis failed")
        return jsonify({"error":f"Engine error: {e}"}),500

@app.route("/upload", methods=["POST"])
@limiter.limit(lambda: ANALYSIS_RATE_LIMIT)
def upload():
    if not config.OPENAI_API_KEY: return jsonify({"error":"OPENAI_API_KEY not configured"}),503
    goal = request.form.get("goal","").strip()[:500]
    sid  = request.form.get("session_id","")
    if "file" not in request.files: return jsonify({"error":"No file uploaded"}),400
    file = request.files["file"]
    if not file.filename or not allowed_file(file.filename):
        return jsonify({"error":"Only .pdf and .csv files supported"}),400
    uid = get_uid()
    if _daily_cap_reached(uid): return jsonify({"error":"Daily analysis limit reached. Try again tomorrow."}),429
    ext      = Path(file.filename).suffix.lower()
    filepath = str(UPLOAD_FOLDER / f"{uuid.uuid4().hex}{ext}")
    file.save(filepath)
    try:
        doc = asyncio.run(process_uploaded_file(filepath))
        if not goal:
            goal = ("Analyse my portfolio risk" if ext==".csv"
                    else f"Analyse {doc.ticker_hint or 'this company'} from the document")
        result = asyncio.run(run_afde(goal, verbose=False, doc_context=doc, session_id=sid, user_id=uid))
        result["uploaded_file"]         = file.filename
        result["doc_type"]              = doc.doc_type.value
        result["extraction_confidence"] = round(doc.extraction_confidence, 2)
        save_result(result, uid, has_document=True, doc_filename=file.filename)
        return jsonify(result)
    except ValueError as e: return jsonify({"error":str(e)}),400
    except Exception as e:
        logger.exception("Upload analysis failed")
        return jsonify({"error":f"Processing error: {e}"}),500
    finally:
        try: os.remove(filepath)
        except OSError: pass

@app.route("/stream/<sid>")
def stream(sid: str):
    if not SID_RE.match(sid): abort(400)
    create_session(sid)
    @stream_with_context
    def gen():
        yield ": connected\n\n"
        yield from get_events(sid)
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

# ── Profile / onboarding ─────────────────────────────────────────────────────
@app.route("/profile", methods=["GET","POST"])
@login_required
def profile():
    uid = get_uid()
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        conn = connect()
        conn.execute(
            """INSERT INTO user_profiles VALUES(?,?,?,?,1,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 investor_type=excluded.investor_type,sectors_interest=excluded.sectors_interest,
                 has_portfolio=excluded.has_portfolio,onboarding_done=1,updated=excluded.updated""",
            (uid, d.get("investor_type","general"), json.dumps(d.get("sectors_interest",[])),
             1 if d.get("has_portfolio") else 0, datetime.now().isoformat()))
        conn.commit(); conn.close()
        return jsonify({"status":"saved"})
    conn = connect()
    row  = conn.execute("SELECT investor_type,sectors_interest,has_portfolio,onboarding_done "
                        "FROM user_profiles WHERE user_id=?",(uid,)).fetchone()
    conn.close()
    if not row: return jsonify({"investor_type":"general","sectors_interest":[],"has_portfolio":False,"onboarding_done":False})
    return jsonify({"investor_type":row[0],"sectors_interest":json.loads(row[1] or "[]"),
                    "has_portfolio":bool(row[2]),"onboarding_done":bool(row[3])})

# ── LLM explanation routes ───────────────────────────────────────────────────
def _chat_json(system_prompt: str, payload: str, temperature: float) -> dict:
    resp = get_sync_client().chat.completions.create(
        model=OPENAI_MODEL,
        messages=[{"role":"system","content":system_prompt},{"role":"user","content":payload}],
        response_format={"type":"json_object"}, **sampling_kwargs(temperature))
    return parse_json_output(resp.choices[0].message.content)

@app.route("/plain_english", methods=["POST"])
@limiter.limit(lambda: LLM_RATE_LIMIT)
def plain_english_route():
    data = request.get_json(silent=True) or {}
    result = data.get("result",{})
    if not result: return jsonify({"error":"No result"}),400
    try:    return jsonify(asyncio.run(simplify_analysis(result)))
    except Exception as e:
        logger.exception("plain_english failed")
        return jsonify({"error":str(e)}),500

@app.route("/what_would_change", methods=["POST"])
@limiter.limit(lambda: LLM_RATE_LIMIT)
def what_would_change():
    from config import WHAT_WOULD_CHANGE_PROMPT
    data   = request.get_json(silent=True) or {}
    result = data.get("result",{})
    if not result: return jsonify({"error":"No result"}),400
    try:
        return jsonify(_chat_json(WHAT_WOULD_CHANGE_PROMPT, json.dumps({
            "ticker":result.get("ticker",""),"decision":result.get("decision",""),
            "confidence":result.get("confidence",0),"reasoning":result.get("reasoning",{}),
            "scorecard":result.get("scorecard",{}),
            "bull_case":result.get("bull_case",""),"bear_case":result.get("bear_case",""),
            "signals_used":result.get("signals_used",[]),}, default=str), 0.1))
    except Exception as e:
        logger.exception("what_would_change failed")
        return jsonify({"error":str(e)}),500

@app.route("/follow_up_questions", methods=["POST"])
@limiter.limit(lambda: LLM_RATE_LIMIT)
def follow_up_questions():
    from config import FOLLOW_UP_PROMPT
    data   = request.get_json(silent=True) or {}
    result = data.get("result",{})
    if not result: return jsonify({"error":"No result"}),400
    try:
        out = _chat_json(FOLLOW_UP_PROMPT, json.dumps({
            "ticker":result.get("ticker",""),"decision":result.get("decision",""),
            "mode":result.get("mode","single"),"reasoning":result.get("reasoning",{}),
            "macro_regime":result.get("macro_regime",""),}), 0.4)
        return jsonify({"questions":[str(q) for q in out.get("questions",[])][:3]})
    except Exception as e:
        logger.exception("follow_up_questions failed")
        return jsonify({"error":str(e)}),500

@app.route("/whats_changed/<ticker>")
@limiter.limit(lambda: LLM_RATE_LIMIT)
def whats_changed(ticker: str):
    from config import WHATS_CHANGED_PROMPT
    uid     = get_uid()
    mem_ctx = get_memory_context(ticker.upper(), uid) if uid else ""
    if not mem_ctx:
        return jsonify({"message":f"No prior analysis found for {ticker.upper()}."})
    if not config.OPENAI_API_KEY:
        return jsonify({"message":"OPENAI_API_KEY not configured"})
    try:
        return jsonify(_chat_json(WHATS_CHANGED_PROMPT, f"Ticker: {ticker.upper()}\n\n{mem_ctx}", 0.1))
    except Exception as e:
        logger.exception("whats_changed failed")
        return jsonify({"error":str(e)}),500

@app.route("/pdf", methods=["POST"])
def export_pdf():
    data   = request.get_json(silent=True) or {}
    result = data.get("result",{})
    if not result: return jsonify({"error":"No result provided"}),400
    try:
        pdf    = generate_pdf(result)
        if not pdf or len(pdf) < 100:
            return jsonify({"error":"PDF generation returned empty output"}),500
        ticker = re.sub(r"[^A-Za-z0-9.\-]", "", str(result.get("ticker","analysis")))[:12] or "analysis"
        fname  = f"afde_{ticker}_{datetime.now().strftime('%Y%m%d')}.pdf"
        return Response(pdf, mimetype="application/pdf",
                        headers={"Content-Disposition":f"attachment; filename={fname}"})
    except ImportError as e:
        return jsonify({"error":f"PDF library missing: {e}. Run: pip install reportlab"}),500
    except Exception as e:
        logger.exception("PDF generation failed")
        return jsonify({"error":f"PDF generation failed: {e}"}),500

# ── Forward tracking (route names kept as /backtest for compatibility) ───────
@app.route("/backtest")
@login_required
def backtest_stats():
    uid = get_uid()
    return jsonify({"stats":get_accuracy_stats(uid),"pending":get_pending_decisions(uid)})

@app.route("/backtest/resolve", methods=["POST"])
@admin_required
def backtest_resolve():
    try:    return jsonify({"resolved":asyncio.run(check_outcomes())})
    except Exception as e:
        logger.exception("Manual forward-tracking resolve failed")
        return jsonify({"error":str(e)}),500

@app.route("/ticker_search")
def ticker_search_route():
    q = request.args.get("q","").strip()[:20]
    return jsonify({"results":search_tickers(q, limit=6)})

@app.route("/ticker_info/<ticker>")
def ticker_info_route(ticker:str):
    if not TICKER_RE.match(ticker.upper()): return jsonify({"error":"Invalid ticker"}),400
    try:    return jsonify(asyncio.run(get_ticker_info(ticker.upper())))
    except Exception as e: return jsonify({"error":str(e)}),500

@app.route("/brief_preview")
@login_required
def brief_preview():
    uid = get_uid()
    tickers = get_watchlist(uid)
    if not tickers: return jsonify({"message":"Add tickers to your watchlist first."})
    try:    return jsonify(asyncio.run(get_brief_preview(uid, current_user.username, current_user.email, tickers)))
    except Exception as e: return jsonify({"error":str(e)}),500

# ── Watchlist ────────────────────────────────────────────────────────────────
@app.route("/watchlist/add", methods=["POST"])
@login_required
def watchlist_add():
    ticker = str((request.get_json(silent=True) or {}).get("ticker","")).upper().strip()
    if not ticker: return jsonify({"error":"No ticker"}),400
    if not TICKER_RE.match(ticker): return jsonify({"error":"Invalid ticker"}),400
    conn = connect()
    try:
        conn.execute("INSERT OR IGNORE INTO watchlist VALUES(NULL,?,?,?)",
                     (current_user.id, ticker, datetime.now().isoformat()))
        conn.commit()
    finally: conn.close()
    return jsonify({"status":"added","ticker":ticker})

@app.route("/watchlist/remove", methods=["POST"])
@login_required
def watchlist_remove():
    ticker = str((request.get_json(silent=True) or {}).get("ticker","")).upper().strip()
    conn = connect()
    conn.execute("DELETE FROM watchlist WHERE user_id=? AND ticker=?",(current_user.id,ticker))
    conn.commit(); conn.close()
    return jsonify({"status":"removed","ticker":ticker})

@app.route("/watchlist")
@login_required
def watchlist_list():
    return jsonify({"tickers":get_watchlist(current_user.id)})

# ── Alerts ───────────────────────────────────────────────────────────────────
@app.route("/alerts")
@login_required
def alerts_list():
    uid = get_uid()
    return jsonify({"alerts":get_active_alerts(uid),"notifications":get_notifications(uid)})

@app.route("/alerts/dismiss/<int:aid>", methods=["POST"])
@login_required
def alert_dismiss(aid:int):
    if not dismiss_alert(aid, current_user.id): return jsonify({"error":"Not found"}),404
    return jsonify({"status":"dismissed"})

@app.route("/notifications/read/<int:nid>", methods=["POST"])
@login_required
def notif_read(nid:int):
    if not mark_notification_read(nid, current_user.id): return jsonify({"error":"Not found"}),404
    return jsonify({"status":"read"})

# ── Other ────────────────────────────────────────────────────────────────────
@app.route("/history")
def history():
    return jsonify(get_history(get_uid(),50))

@app.route("/macro_regime")
def macro_regime_route():
    return jsonify(get_current_regime())

@app.route("/ticker_history/<ticker>")
def ticker_history(ticker:str):
    uid = get_uid()
    return jsonify(get_ticker_history_summary(ticker.upper(), uid) if uid else [])

@app.route("/clear", methods=["POST"])
@login_required
def clear():
    conn = connect()
    conn.execute("DELETE FROM analyses WHERE user_id=?",(get_uid(),))
    conn.commit(); conn.close()
    return jsonify({"status":"cleared"})

@app.route("/research_url", methods=["POST"])
@limiter.limit(lambda: LLM_RATE_LIMIT)
def research_url():
    from urllib.parse import urlparse
    data = request.get_json(silent=True) or {}
    url  = str(data.get("url","")).strip()[:2000]
    if not url: return jsonify({"error":"No URL"}),400
    blocked = ["reuters.com","bloomberg.com","wsj.com","ft.com","barrons.com","seekingalpha.com"]
    domain  = urlparse(url).netloc.lower().replace("www.","")
    if any(d in domain for d in blocked):
        return jsonify({"error":f"{domain} blocks automated access. Try: CNBC, MarketWatch, or Reddit.","blocked":True}),400
    try:
        ctx = asyncio.run(fetch_url_content(url))
        if not ctx or ctx.word_count < 50:
            return jsonify({"error":f"Could not fetch useful content from {domain}."}),400
        return jsonify({"title":ctx.title,"domain":ctx.domain,"word_count":ctx.word_count,
                        "snippet":ctx.text[:400],"is_news":ctx.is_news,"is_reddit":ctx.is_reddit})
    except UnsafeURLError as e: return jsonify({"error":f"URL not allowed: {e}"}),400
    except Exception as e:
        logger.exception("research_url failed")
        return jsonify({"error":str(e)}),500

# ── Email preferences routes ─────────────────────────────────────────────────
@app.route("/email_prefs", methods=["GET"])
@login_required
def email_prefs_get():
    return jsonify(get_email_prefs(get_uid()))

@app.route("/email_prefs", methods=["POST"])
@login_required
def email_prefs_save():
    d = request.get_json(silent=True) or {}
    save_email_prefs(
        get_uid(),
        verdict=d.get("verdict", True),
        morning=d.get("morning", True),
        signout=d.get("signout", True),
        alerts =d.get("alerts",  True),
    )
    return jsonify({"status": "saved"})

# ── Admin: manual morning brief (emails every opted-in user) ─────────────────
@app.route("/test_brief", methods=["POST"])
@admin_required
def test_brief():
    """Manually trigger the morning brief for all users — admin only."""
    try:
        return jsonify(asyncio.run(send_morning_brief()))
    except Exception as e:
        logger.exception("Manual morning brief failed")
        return jsonify({"error": str(e)}), 500

@app.route("/health")
@limiter.exempt
def health():
    try:
        conn = connect(); conn.execute("SELECT 1"); conn.close(); db_ok = True
    except Exception:
        db_ok = False
    return jsonify({"status":"ok" if db_ok else "degraded","db":db_ok,
                    "openai":bool(config.OPENAI_API_KEY)}), (200 if db_ok else 503)

if __name__ == "__main__":
    logger.info("AFDE → http://localhost:5000")
    app.run(debug=False, port=int(os.getenv("PORT", "5000")))
