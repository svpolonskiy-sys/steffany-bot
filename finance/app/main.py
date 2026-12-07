import asyncio
import os
import secrets
import sqlite3
import csv
import io
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

from fastapi import File, UploadFile, Depends, FastAPI, Form, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import audit_bot, categorize as cat, config, control, counterparties as cps, drill, monitor, payroll, payrun, pl, privat, reports, sync
from .db import (account_balances, add_audit, connect, get_setting, insert_tx, lock, now_local, set_setting,
                 update_tx)
from .security import encrypt, hash_password, verify_password

log = logging.getLogger("app")
BASE_DIR = __file__.rsplit("/", 1)[0]


def _oi(v):
    """HTML selects send '' for 'not chosen': -> None (a typed int field would answer 422)."""
    try:
        return int(v) if str(v).strip() else None
    except (TypeError, ValueError):
        raise HTTPException(400, "Некоректне значення поля")


ROLES = {"owner": "Власник", "accountant": "Бухгалтер", "director": "Директор", "admin": "Адміністратор"}
PERMS = {"analytics": "P&L, Зарплата, Кредити", "categories": "Керувати категоріями й правилами"}
ROLE_DEFAULT_PERMS = {"owner": "analytics,categories", "accountant": "analytics,categories", "director": "analytics", "admin": ""}
KINDS = {"income": "Надходження", "expense": "Витрата", "transfer": "Переказ"}
ACC_KINDS = {"fop": "Рахунок ФОП", "cash": "Готівкова каса", "card": "Приватна картка", "credit": "Кредитна лінія"}
SRC = {"manual": "вручну", "privat": "Приватбанк", "alteg": "Alteg"}

con = None  # set in create_app / lifespan


def get_con():
    global con
    if con is None:
        con = connect()
    return con


def bootstrap(c):
    if not c.execute("SELECT 1 FROM users").fetchone() and config.OWNER_EMAIL and config.OWNER_PASSWORD:
        c.execute("INSERT INTO users(email,name,role,pw_hash) VALUES(?,?,?,?)",
                  (config.OWNER_EMAIL.lower(), "Власник", "owner", hash_password(config.OWNER_PASSWORD)))
    if not c.execute("SELECT 1 FROM accounts").fetchone():
        rows = [("ФОП 1", "fop", "privat"), ("ФОП 2", "fop", "privat"), ("Каса салон", "cash", "alteg"),
                ("Сейф", "cash", "manual"), ("Робочі гроші", "card", "manual")]
        for i, (n, k, s) in enumerate(rows):
            c.execute("INSERT INTO accounts(name,kind,source,sort) VALUES(?,?,?,?)", (n, k, s, i))
        sid = c.execute("SELECT id FROM accounts WHERE name='Сейф'").fetchone()["id"]
        set_setting(c, "safe_account_id", str(sid))
    cat.seed(c)
    cat.migrate(c)
    c.commit()


async def scheduler():
    while True:
        await asyncio.sleep(60)
        try:
            c = get_con()
            last = get_setting(c, "last_sync_all")
            due = not last or (datetime.now(config.KYIV).replace(tzinfo=None)
                               - datetime.fromisoformat(last)).total_seconds() >= config.SYNC_INTERVAL_SEC
            if due and sync.in_work_window():
                await asyncio.to_thread(sync.sync_all, c)
            now_k = datetime.now(config.KYIV)
            if now_k.hour >= 9 and get_setting(c, "monitor_day") != now_k.date().isoformat():     # the daily self-check, 09:00 Kyiv
                set_setting(c, "monitor_day", now_k.date().isoformat())
                await asyncio.to_thread(monitor.run, c)
                control.run(c)
            if (now_k.hour, now_k.minute) >= (20, 30) and now_k.hour < 23 and get_setting(c, "audit_day") != now_k.date().isoformat() and audit_bot.configured(c):
                await asyncio.to_thread(audit_bot.run_scheduled, c)         # the evening audit -> Telegram, 20:30 Kyiv
            if audit_bot.configured(c):
                await asyncio.to_thread(audit_bot.poll_buttons, c)          # «Переслати» clicks in the bot
        except Exception:
            log.exception("scheduler error")


@asynccontextmanager
async def lifespan(app):
    bootstrap(get_con())
    task = asyncio.create_task(scheduler()) if config.SCHEDULER_ENABLED else None
    yield
    if task:
        task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, max_age=60 * 60 * 24 * 30,
                   same_site="lax", https_only=config.COOKIE_SECURE, session_cookie="sf_session")
app.mount("/static", StaticFiles(directory=f"{BASE_DIR}/static"), name="static")
tpl = Jinja2Templates(directory=f"{BASE_DIR}/templates")


def money(k, sign=False):
    if k is None:
        return "—"
    s = f"{abs(k) / 100:,.2f}".replace(",", " ").replace(".", ",")
    pre = "-" if k < 0 else ("+" if sign and k > 0 else "")
    return f"{pre}{s} ₴"


tpl.env.filters["money"] = money
tpl.env.globals["asset_v"] = str(int(os.path.getmtime(f"{BASE_DIR}/static/style.css")))
tpl.env.filters["dt"] = lambda s: (s or "").replace("T", " ")[:16]
tpl.env.globals.update(suggest_pattern=cat.suggest_pattern, pl_group_of=lambda c: pl.group_of(c["name"], c["kind"], c["exclude"], c["pl_group"]), PL_EXP=pl.EXPENSE_GROUPS, PL_INC=pl.INCOME_GROUPS, ROLES=ROLES, KINDS=KINDS, ACC_KINDS=ACC_KINDS, SRC=SRC)


class Redirect(Exception):
    def __init__(self, url):
        self.url = url


def _who(request: Request):
    try:
        uid = request.session.get("uid")
        u = get_con().execute("SELECT name, role FROM users WHERE id=?", (uid,)).fetchone() if uid else None
        return (u["name"], u["role"]) if u else ("", "")
    except Exception:
        return ("", "")


@app.exception_handler(StarletteHTTPException)
async def _http_exc(request, exc):
    if exc.status_code == 403:
        try:
            name, role = _who(request)
            monitor.record(get_con(), 403, request.method, request.url.path, name, role)
        except Exception:
            log.exception("monitor record failed")
    return await http_exception_handler(request, exc)


@app.exception_handler(Exception)
async def _unhandled(request, exc):
    log.error("unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    try:
        name, role = _who(request)
        monitor.record(get_con(), 500, request.method, request.url.path, name, role)
    except Exception:
        log.exception("monitor record failed")
    return Response("Internal Server Error", status_code=500, media_type="text/plain")


@app.exception_handler(Redirect)
async def _redir(request, exc):
    return RedirectResponse(exc.url, status_code=303)


@app.middleware("http")
async def csrf_origin(request: Request, call_next):
    if request.method == "POST":
        o = request.headers.get("origin") or request.headers.get("referer")
        if o and urlparse(o).netloc != request.headers.get("host"):
            return Response("Forbidden", status_code=403)
    return await call_next(request)


def current_user(request: Request):
    uid = request.session.get("uid")
    u = get_con().execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone() if uid else None
    if not u or request.session.get("ver", 0) != u["sess_ver"]:    # deactivated, or 'log out everywhere' was pressed
        request.session.clear()
        raise Redirect("/login")
    if u["must_change"] and request.url.path not in ("/password", "/logout"):
        raise Redirect("/password")                                  # temporary password: choose your own first
    return u


def has_perm(u, perm: str) -> bool:
    return u["role"] == "owner" or perm in (u["perms"] or "").split(",")


def need(perm: str):
    def dep(u=Depends(current_user)):
        if not has_perm(u, perm):
            raise HTTPException(403, "Немає доступу до цього розділу. Зверніться до власника.")
        return u
    return dep


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")) or ""


def log_act(request: Request, user, action: str, details: str = ""):
    """Who did what (settings, logins, exports...). Transaction changes have their own detailed history table."""
    get_con().execute("INSERT INTO activity(at,user_id,user_name,action,details,ip) VALUES(?,?,?,?,?,?)",
                      (now_local(), user["id"] if user else None, (user["name"] if user else ""), action, details[:500], client_ip(request)))
    get_con().commit()


def is_limited(u) -> bool:
    """A plain administrator (no extra rights): sees only the salon till and the operations of the last two days."""
    return u["role"] == "admin" and not has_perm(u, "analytics")


def full_access(u=Depends(current_user)):
    if is_limited(u):
        raise HTTPException(403, "Цей розділ недоступний для ролі «Адміністратор»")
    return u


def staff_only(u=Depends(current_user)):
    """Owner and accountant: the director and administrators may not do this (restoring, splitting, change journals...)."""
    if u["role"] not in ("owner", "accountant"):
        raise HTTPException(403, "Ця дія доступна лише власнику та бухгалтеру")
    return u


def can_edit_tx(u=Depends(current_user)):
    """Owner, accountant and director edit (and split) any operation; administrators are limited elsewhere."""
    if u["role"] not in ("owner", "accountant", "director"):
        raise HTTPException(403, "Ця дія доступна лише власнику, бухгалтеру та директору")
    return u


def _till_id(c):
    r = c.execute("SELECT id FROM accounts WHERE active=1 AND lower(name) LIKE '%каса салон%' ORDER BY id").fetchone()
    return r["id"] if r else None


def _own_recent(c, u, t) -> bool:
    """An administrator may touch only his own operation made during the last 24 hours."""
    if not is_limited(u):                        # owner, accountant, director and managers edit any operation; every change is logged with the name
        return True
    return bool(t) and t["created_by"] == u["id"] and t["created_at"] >= (datetime.now(config.KYIV) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")


def owner_only(u=Depends(current_user)):
    if u["role"] != "owner":
        raise HTTPException(403, "Лише для власника")
    return u


staff_cat = need("categories")
need_analytics = need("analytics")


def api_user(request: Request):
    tok = request.headers.get("x-api-token", "")
    if config.API_TOKEN and tok and tok == config.API_TOKEN:
        return True
    u = current_user(request)
    if is_limited(u):
        raise HTTPException(403, "Недоступно для ролі «Адміністратор»")
    return u


def render(request, name, user=None, **ctx):
    flash = request.session.pop("flash", None)
    can = {p_: (has_perm(user, p_) if user else False) for p_ in PERMS}
    ctl = control.open_count(get_con()) if user and can.get("analytics") else 0
    return tpl.TemplateResponse(request, name, {"user": user, "flash": flash, "now": now_local(), "can": can, "ctl_open": ctl,
                                                 "limited": bool(user) and is_limited(user), **ctx})


def flash(request, msg):
    request.session["flash"] = msg


def parse_amount(s: str) -> int:
    s = re.sub(r"[\s ₴грнUAH]", "", s or "", flags=re.I).replace(",", ".")
    try:
        v = round(float(s) * 100)
    except ValueError:
        raise HTTPException(400, "Некоректна сума")
    if v <= 0:
        raise HTTPException(400, "Сума має бути більшою за нуль")
    return v


def parse_dt(s: str) -> str:
    try:
        return datetime.fromisoformat(s).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise HTTPException(400, "Некоректна дата")


# ---------- auth ----------
_fail: dict[str, list[float]] = {}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html")


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...)):
    ip = request.client.host if request.client else "?"
    recent = [t for t in _fail.get(ip, []) if time.time() - t < 600]
    if len(recent) >= 8:
        flash(request, "Забагато спроб. Спробуйте за кілька хвилин.")
        return RedirectResponse("/login", status_code=303)
    who = email.strip().lower()
    u = get_con().execute("SELECT * FROM users WHERE (email=? OR login=?) AND active=1", (who, who)).fetchone()
    if not u or not verify_password(password, u["pw_hash"]):
        pend = get_con().execute("SELECT pw_hash FROM reg_requests WHERE status='pending' AND (email=? OR login=?)", (who, who)).fetchone()
        if pend and verify_password(password, pend["pw_hash"]):
            flash(request, "Ваш запит на реєстрацію ще очікує підтвердження власника. Після підтвердження ви зможете увійти.")
            return RedirectResponse("/login", status_code=303)
        _fail[ip] = recent + [time.time()]
        log_act(request, None, "вхід: невдала спроба", email.strip().lower()[:80])
        flash(request, "Невірний логін, email або пароль")
        return RedirectResponse("/login", status_code=303)
    request.session.clear()
    request.session["uid"] = u["id"]
    request.session["ver"] = u["sess_ver"]
    get_con().execute("UPDATE users SET last_login=?, last_ip=? WHERE id=?", (now_local(), client_ip(request), u["id"]))
    log_act(request, u, "вхід")
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    uid = request.session.get("uid")
    u = get_con().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None
    if u:
        log_act(request, u, "вихід")
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(open(f"{BASE_DIR}/static/favicon-32.png", "rb").read(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/status")
def status():
    """Result of the daily self-check without any details (for an external daily check)."""
    m = monitor.last(get_con())
    if not m:
        return {"ok": True, "checked_at": None, "problems": []}
    return {"ok": m["ok"], "checked_at": m["at"], "problems": [{"code": p["code"].split(":")[0], "title": p["title"]} for p in m["problems"]]}


# ---------- dashboard ----------
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, u=Depends(current_user)):
    c = get_con()
    today = datetime.now(config.KYIV).date()
    if is_limited(u):
        till = _till_id(c)
        bal = account_balances(c).get(till, 0) if till else 0
        y = today - timedelta(days=1)
        recent = c.execute(
            "SELECT t.*, a.name acc, a2.name acc2, c.name cat, u.name author FROM transactions t JOIN accounts a ON a.id=t.account_id "
            "LEFT JOIN accounts a2 ON a2.id=t.to_account_id LEFT JOIN categories c ON c.id=t.category_id LEFT JOIN users u ON u.id=t.created_by "
            "WHERE t.deleted_at IS NULL AND (t.account_id=? OR t.to_account_id=?) AND t.occurred_at>=? ORDER BY t.occurred_at DESC, t.id DESC LIMIT 300",
            (till, till, y.isoformat() + "T00:00:00")).fetchall()
        takings = reports.daily_cash(c, today.isoformat(), today.isoformat())["days"][0]
        return render(request, "dashboard_admin.html", u, till_bal=bal, takings=takings, recent=recent, today=today.isoformat())
    b = reports.balances(c)
    day = reports.build(c, today.isoformat(), today.isoformat())
    takings = reports.daily_cash(c, today.isoformat(), today.isoformat())["days"][0]
    month = reports.build(c, today.replace(day=1).isoformat(), today.isoformat())
    recent = c.execute(
        "SELECT t.*, a.name acc, a2.name acc2, c.name cat, u.name author, "
        "(SELECT u2.name FROM audit au JOIN users u2 ON u2.id=au.user_id WHERE au.tx_id=t.id AND au.action IN ('update','delete','restore') ORDER BY au.id DESC LIMIT 1) editor "
        "FROM transactions t JOIN accounts a ON a.id=t.account_id "
        "LEFT JOIN accounts a2 ON a2.id=t.to_account_id LEFT JOIN categories c ON c.id=t.category_id LEFT JOIN users u ON u.id=t.created_by "
        "WHERE t.deleted_at IS NULL AND t.occurred_at>=? AND t.occurred_at<? ORDER BY t.occurred_at DESC, t.id DESC LIMIT 300",
        (today.isoformat() + "T00:00:00", (today + timedelta(days=1)).isoformat() + "T00:00:00")).fetchall()
    uncategorised = c.execute(
        "SELECT COUNT(*) FROM transactions t JOIN categories c ON c.id=t.category_id WHERE t.deleted_at IS NULL "
        "AND t.user_edited=0 AND (c.auto=1 OR c.name IN ('Інші доходи','Інші витрати'))").fetchone()[0]
    return render(request, "dashboard.html", u, categories=lists(c)["categories"], bal=b, day=day, month=month, recent=recent,
                  takings=takings, last_sync=get_setting(c, "last_sync_all"), review=uncategorised,
                  in_window=sync.in_work_window())


_bg = {"running": False}


def _run_sync_bg():
    try:
        sync.sync_all(get_con(), force=True)
    except Exception:
        log.exception("manual sync failed")
    finally:
        _bg["running"] = False


@app.post("/sync")
def sync_now(request: Request, u=Depends(current_user)):
    """Runs in the background: a full history refresh can take minutes, longer than a web request may live."""
    import threading
    log_act(request, u, "ручне оновлення банків і Alteg")
    if _bg["running"]:
        flash(request, "Оновлення вже виконується, зачекайте 1–3 хвилини і оновіть сторінку")
    else:
        _bg["running"] = True
        threading.Thread(target=_run_sync_bg, daemon=True).start()
        flash(request, "Оновлення запущено. Оновіть сторінку через хвилину-дві: дані з банків і Alteg підтягнуться.")
    return RedirectResponse(request.headers.get("referer", "/"), status_code=303)


# ---------- transactions ----------
def parse_tx_filters(qp) -> dict:
    """Query string -> filter dict. Multi-value: account, category, kind, source."""
    def many(name):
        return [v for v in qp.getlist(name) if v]
    def kop(name):
        try:
            return round(float(qp.get(name, "").replace(" ", "").replace(",", ".")) * 100) if qp.get(name) else None
        except ValueError:
            return None
    f = dict(accounts=[int(x) for x in many("account") if x.isdigit()],
             categories=[x for x in many("category") if x.isdigit() or x == "none"],
             kinds=[x for x in many("kind") if x in KINDS], sources=[x for x in many("source") if x in SRC],
             authors=[x for x in many("author") if x.isdigit() or x == "system"],
             q=(qp.get("q") or "").strip(), date_from=qp.get("date_from") or "", date_to=qp.get("date_to") or "",
             amount_from=kop("amount_from"), amount_to=kop("amount_to"), deleted=qp.get("show") == "deleted",
             sort=qp.get("sort") if qp.get("sort") in ("date_desc", "date_asc", "amount_desc", "amount_asc") else "date_desc")
    return f


SORTS = {"date_desc": "t.occurred_at DESC, t.id DESC", "date_asc": "t.occurred_at ASC, t.id ASC",
         "amount_desc": "t.amount DESC, t.id DESC", "amount_asc": "t.amount ASC, t.id ASC"}


def tx_query(f: dict, order=True):
    where, args = ["t.deleted_at IS NOT NULL" if f["deleted"] else "t.deleted_at IS NULL"], []
    if f["date_from"]:
        where.append("t.occurred_at >= ?"); args.append(f["date_from"] + "T00:00:00")
    if f["date_to"]:
        where.append("t.occurred_at <= ?"); args.append(f["date_to"] + "T23:59:59")
    if f["accounts"]:
        ph = ",".join("?" * len(f["accounts"]))
        where.append(f"(t.account_id IN ({ph}) OR t.to_account_id IN ({ph}))"); args += f["accounts"] * 2
    if f["categories"]:
        ids = [int(x) for x in f["categories"] if x != "none"]
        parts = []
        if ids:
            parts.append(f"t.category_id IN ({','.join('?' * len(ids))})"); args += ids
        if "none" in f["categories"]:
            parts.append("(t.category_id IS NULL AND t.kind!='transfer')")
        where.append("(" + " OR ".join(parts) + ")")
    if f["kinds"]:
        where.append(f"t.kind IN ({','.join('?' * len(f['kinds']))})"); args += f["kinds"]
    if f["sources"]:
        where.append(f"t.source IN ({','.join('?' * len(f['sources']))})"); args += f["sources"]
    if f["authors"]:
        ids = [int(x) for x in f["authors"] if x != "system"]
        parts = []
        if ids:
            parts.append(f"t.created_by IN ({','.join('?' * len(ids))})"); args += ids
        if "system" in f["authors"]:
            parts.append("t.created_by IS NULL")
        where.append("(" + " OR ".join(parts) + ")")
    for word in f["q"].lower().split():   # every word must be found in the description or the counterparty
        where.append("(lower(t.description) LIKE ? OR lower(t.counterparty) LIKE ?)"); args += [f"%{word}%"] * 2
    if f["amount_from"] is not None:
        where.append("t.amount >= ?"); args.append(f["amount_from"])
    if f["amount_to"] is not None:
        where.append("t.amount <= ?"); args.append(f["amount_to"])
    sql = ("SELECT t.*, a.name acc, a2.name acc2, c.name cat, u.name author, "
           "(SELECT u2.name FROM audit au JOIN users u2 ON u2.id=au.user_id WHERE au.tx_id=t.id AND au.action IN ('update','delete','restore') "
           "ORDER BY au.id DESC LIMIT 1) editor FROM transactions t "
           "JOIN accounts a ON a.id=t.account_id LEFT JOIN accounts a2 ON a2.id=t.to_account_id "
           "LEFT JOIN categories c ON c.id=t.category_id LEFT JOIN users u ON u.id=t.created_by "
           "WHERE " + " AND ".join(where))
    if order:
        sql += " ORDER BY " + SORTS[f["sort"]]
    return sql, args


def _items(request):
    return [(k, v) for k, v in request.query_params.multi_items() if k != "page" and v != ""]


def fu(items, set=None, drop=None, add=None) -> str:
    """Builds a query string from the current filters: set (replace key), drop ((key, value) pairs or key), add (append value)."""
    from urllib.parse import urlencode
    out = list(items)
    for k, v in (drop or []):
        out = [(a, b) for a, b in out if not (a == k and (v is None or b == v))]
    for k, v in (set or {}).items():
        out = [(a, b) for a, b in out if a != k]
        if v not in (None, ""):
            out.append((k, v))
    for k, v in (add or []):
        out.append((k, v))
    return "?" + urlencode(out)


def hl(text, words):
    """Escapes text and highlights searched words."""
    from markupsafe import Markup, escape
    t = str(escape(text or ""))
    for w in sorted(set(words), key=len, reverse=True):
        if w:
            t = re.sub("(" + re.escape(str(escape(w))) + ")", r"<mark>\1</mark>", t, flags=re.I)
    return Markup(t)


tpl.env.globals["fu"] = fu
tpl.env.globals["hl"] = hl


def lists(c):
    return dict(accounts=c.execute("SELECT * FROM accounts WHERE active=1 AND kind!='credit' ORDER BY sort,id").fetchall(),
                categories=c.execute("SELECT * FROM categories WHERE archived=0 ORDER BY kind DESC, name").fetchall(),
                cps=[r[0] for r in c.execute("SELECT name FROM counterparties WHERE active=1 ORDER BY name LIMIT 800")])


def _tx_presets():
    today = datetime.now(config.KYIV).date()
    first = today.replace(day=1)
    pl_ = first - timedelta(days=1)
    return [("today", "Сьогодні", today, today), ("yesterday", "Вчора", today - timedelta(days=1), today - timedelta(days=1)),
            ("week", "7 днів", today - timedelta(days=6), today), ("month", "Цей місяць", first, today),
            ("prev_month", "Минулий місяць", pl_.replace(day=1), pl_)]


@app.get("/transactions", response_class=HTMLResponse)
def tx_list(request: Request, u=Depends(current_user)):
    c = get_con()
    qp = request.query_params
    f = parse_tx_filters(qp)
    page = max(int(qp.get("page", 1) or 1), 1) if (qp.get("page") or "1").isdigit() else 1
    if is_limited(u):                         # the till and the last two days only, no deleted
        till = _till_id(c)
        f["accounts"] = [till] if till else [0]
        f["deleted"] = False
        f["date_from"] = max(f["date_from"] or "", (datetime.now(config.KYIV).date() - timedelta(days=60)).isoformat())    # view 60 days, edit only own within 24 h
        f["date_to"] = ""
    sql, args = tx_query(f)
    total = c.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
    rows = c.execute(sql + " LIMIT 100 OFFSET ?", (*args, (page - 1) * 100)).fetchall()
    sums = {r["kind"]: (r["s"], r["n"]) for r in c.execute(f"SELECT kind, SUM(amount) s, COUNT(*) n FROM ({sql}) GROUP BY kind", args)}
    L = lists(c)
    items = _items(request)
    accn = {a["id"]: a["name"] for a in L["accounts"]}
    catn = {str(k["id"]): k["name"] for k in L["categories"]}
    chips = []
    for v in f["accounts"]:
        chips.append(("Рахунок: " + accn.get(v, str(v)), fu(items, drop=[("account", str(v))])))
    for v in f["categories"]:
        chips.append(("Категорія: " + ("без категорії" if v == "none" else catn.get(v, v)), fu(items, drop=[("category", v)])))
    for v in f["kinds"]:
        chips.append(("Тип: " + KINDS[v].lower(), fu(items, drop=[("kind", v)])))
    for v in f["sources"]:
        chips.append(("Джерело: " + SRC[v], fu(items, drop=[("source", v)])))
    usern = {str(r["id"]): r["name"] for r in c.execute("SELECT id,name FROM users")}
    for v in f["authors"]:
        chips.append(("Автор: " + ("система (банк/Alteg)" if v == "system" else usern.get(v, v)), fu(items, drop=[("author", v)])))
    if f["q"]:
        chips.append(("Опис: " + f["q"], fu(items, drop=[("q", None)])))
    if f["date_from"] or f["date_to"]:
        chips.append((f"Період: {f['date_from'] or '…'} — {f['date_to'] or '…'}", fu(items, drop=[("date_from", None), ("date_to", None)])))
    if f["amount_from"] is not None or f["amount_to"] is not None:
        chips.append((f"Сума: {qp.get('amount_from') or '0'} — {qp.get('amount_to') or '∞'}", fu(items, drop=[("amount_from", None), ("amount_to", None)])))
    if f["deleted"]:
        chips.append(("Видалені", fu(items, drop=[("show", None)])))
    # type counts for the segmented control (same filters but without the type)
    f2 = dict(f, kinds=[])
    sql2, args2 = tx_query(f2, order=False)
    kind_counts = {r["kind"]: r["n"] for r in c.execute(f"SELECT kind, COUNT(*) n FROM ({sql2}) GROUP BY kind", args2)}
    return render(request, "transactions.html", u, rows=rows, f=f, page=page, total=total, sums=sums, chips=chips, items=items,
                  kind_counts=kind_counts, presets=_tx_presets(), users=c.execute("SELECT id,name FROM users WHERE active=1 ORDER BY name").fetchall(), words=f["q"].lower().split(), **L,
                  qs=fu(items).lstrip("?"), SORT_LABELS={"date_desc": "спочатку нові", "date_asc": "спочатку старі",
                                                         "amount_desc": "сума ↓", "amount_asc": "сума ↑"})


@app.get("/transactions/export.csv")
def tx_csv(request: Request, u=Depends(full_access)):
    log_act(request, u, "експорт операцій (CSV)", str(request.url.query)[:200])
    sql, args = tx_query(parse_tx_filters(request.query_params))
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Дата", "Рахунок", "Тип", "Категорія", "Сума", "Контрагент", "Опис", "Джерело"])
    for t in get_con().execute(sql, args):
        w.writerow([t["occurred_at"].replace("T", " "), t["acc"] + (f" → {t['acc2']}" if t["acc2"] else ""),
                    KINDS[t["kind"]], t["cat"] or "", f"{t['amount'] / 100:.2f}".replace(".", ","),
                    t["counterparty"], t["description"], SRC.get(t["source"], t["source"])])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=transactions.csv"})


@app.get("/transactions/export.xlsx")
def tx_xlsx(request: Request, u=Depends(full_access)):
    from openpyxl import Workbook
    log_act(request, u, "експорт операцій (Excel)", str(request.url.query)[:200])
    sql, args = tx_query(parse_tx_filters(request.query_params))
    wb = Workbook()
    ws = wb.active
    ws.title = "Операції"
    ws.append(["Дата", "Рахунок", "Тип", "Категорія", "Сума", "Контрагент", "Опис", "Джерело"])
    for t in get_con().execute(sql, args):
        sign = -1 if t["kind"] == "expense" else 1
        ws.append([t["occurred_at"].replace("T", " "), t["acc"] + (f" → {t['acc2']}" if t["acc2"] else ""), KINDS[t["kind"]],
                   t["cat"] or "", sign * t["amount"] / 100, t["counterparty"], t["description"], SRC.get(t["source"], t["source"])])
    for col, wd in zip("ABCDEFGH", (18, 22, 14, 26, 14, 28, 60, 14)):
        ws.column_dimensions[col].width = wd
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=transactions.xlsx"})


def _tx_form_data(kind, account_id, to_account_id, amount, occurred_at, description, counterparty, category_id):
    to_account_id, category_id = _oi(to_account_id), _oi(category_id)
    if kind not in KINDS:
        raise HTTPException(400, "Невірний тип")
    d = dict(kind=kind, account_id=account_id, amount=parse_amount(amount), occurred_at=parse_dt(occurred_at),
             description=description.strip(), counterparty=counterparty.strip())
    if kind == "transfer":
        if not to_account_id or to_account_id == account_id:
            raise HTTPException(400, "Оберіть інший рахунок призначення")
        d.update(to_account_id=to_account_id, category_id=None)
    else:
        d.update(to_account_id=None, category_id=category_id or cat.categorize(
            get_con(), kind, description, counterparty))
    return d


@app.get("/transactions/new", response_class=HTMLResponse)
def tx_new(request: Request, kind: str = "expense", from_acc: int | None = None, to_acc: int | None = None,
           desc: str = "", withdraw: int = 0, u=Depends(current_user)):
    c = get_con()
    wd_cat = None
    if withdraw and not is_limited(u):            # owner's withdrawal: an expense-type record in its own category, not a business expense
        kind = "expense"
        r = c.execute("SELECT id FROM categories WHERE name=? AND kind='expense'", (drill.OWNER_CATEGORY,)).fetchone()
        wd_cat = r["id"] if r else None
    ids = {r["name"]: r["id"] for r in c.execute("SELECT id,name FROM accounts WHERE active=1 AND kind!='credit'")}

    def find(word):
        return next((i for n, i in ids.items() if word in n.lower()), None)
    presets = [(lbl, f, t, d) for lbl, f, t, d in (
        ("Інкасація: каса → сейф", find("каса"), find("сейф"), "Інкасація"),
        ("Поповнення карти: каса → робочі гроші", find("каса"), find("робочі"), "Поповнення карти через банкомат"))
        if f and t]
    if kind == "transfer" and not from_acc:      # the usual transfer is cash desk -> safe, never the first bank account
        from_acc, to_acc = find("каса салон") or find("каса"), to_acc or find("сейф")
    L = lists(c)
    if is_limited(u):                          # names only (no balances); the server allows only the till as source, or a transfer into the till
        till = _till_id(c)
        presets = [p for p in presets if p[1] == till]
        from_acc = from_acc or till
    return render(request, "tx_form.html", u, t=None, kind=kind, history=[], presets=presets,
                  pre=dict(from_acc=from_acc, to_acc=to_acc, desc=desc, cat=wd_cat), withdraw=bool(wd_cat),
                  default_dt=datetime.now(config.KYIV).strftime("%Y-%m-%dT%H:%M"), **L)


@app.post("/transactions/new")
def tx_create(request: Request, kind: str = Form(...), account_id: int = Form(...),
              to_account_id: str = Form(""), amount: str = Form(...), occurred_at: str = Form(...),
              description: str = Form(""), counterparty: str = Form(""), category_id: str = Form(""),
              u=Depends(current_user)):
    c = get_con()
    d = _tx_form_data(kind, account_id, to_account_id, amount, occurred_at, description, counterparty, category_id)
    till = _till_id(c)
    if is_limited(u) and d["account_id"] != till and not (d["kind"] == "transfer" and d["to_account_id"] == till):
        flash(request, "Адміністратор може вносити операції лише по «Каса салон»: витрати, надходження, інкасацію та поповнення каси переказом.")
        return RedirectResponse("/transactions/new", status_code=303)
    with lock():
        cps.ensure(c, d["counterparty"])
        insert_tx(c, user_id=u["id"], source="manual", **d)
        c.commit()
    if d["kind"] == "transfer" and is_limited(u):
        flash(request, f"Переказ {money(d['amount'])} з каси салону записано. Каса салон тепер: {money(account_balances(c)[d['account_id']])}.")
    elif d["kind"] == "transfer":
        bal = account_balances(c)
        nm = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM accounts")}
        flash(request, f"Переказ {money(d['amount'])}: {nm[d['account_id']]} → {nm[d['to_account_id']]}. "
                       f"Тепер: {nm[d['account_id']]} {money(bal[d['account_id']])}, {nm[d['to_account_id']]} {money(bal[d['to_account_id']])}.")
    else:
        flash(request, "Операцію додано")
    return RedirectResponse("/transactions", status_code=303)


@app.get("/transactions/{tid}", response_class=HTMLResponse)
def tx_edit_page(request: Request, tid: int, u=Depends(current_user)):
    c = get_con()
    t = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404)
    if not _own_recent(c, u, t):
        raise HTTPException(403, "Адміністратор може відкривати лише власні операції за останню добу")
    hist = c.execute("SELECT a.*, u.name uname FROM audit a LEFT JOIN users u ON u.id=a.user_id "
                     "WHERE a.tx_id=? ORDER BY a.id DESC", (tid,)).fetchall()
    parts, parent = _split_info(c, t)
    maker = c.execute("SELECT name, role, title, email, login FROM users WHERE id=?", (t["created_by"],)).fetchone() if t["created_by"] else None
    return render(request, "tx_form.html", u, t=t, kind=t["kind"], history=hist, parts=parts, parent=parent, maker=maker,
                  default_dt=t["occurred_at"][:16], **lists(c))


MIN_REASON = 5


def _reason(v: str) -> str:
    return (v or "").strip()


@app.post("/transactions/{tid}")
def tx_update(request: Request, tid: int, kind: str = Form(...), account_id: int = Form(...),
              to_account_id: str = Form(""), amount: str = Form(...), occurred_at: str = Form(...),
              description: str = Form(""), counterparty: str = Form(""), category_id: str = Form(""),
              make_rule: str = Form(""), rule_text: str = Form(""), reason: str = Form(""), u=Depends(current_user)):
    c = get_con()
    before = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not before:
        raise HTTPException(404)
    if not _own_recent(c, u, before):
        raise HTTPException(403, "Адміністратор може змінювати лише власні операції за останню добу")
    d = _tx_form_data(kind, account_id, to_account_id, amount, occurred_at, description, counterparty, category_id)
    if (before["category_id"] and not _oi(category_id)) and kind != "transfer":
        d["category_id"] = before["category_id"]          # an empty category box on edit keeps the current one
    changed = [k for k in ("account_id", "to_account_id", "kind", "amount", "description", "counterparty", "category_id")
               if d.get(k) != before[k]] + (["occurred_at"] if d["occurred_at"][:16] != before["occurred_at"][:16] else [])
    if not changed and not (make_rule and rule_text.strip()):
        flash(request, "Нічого не змінено.")
        return RedirectResponse(f"/transactions/{tid}", status_code=303)
    reason = _reason(reason)
    if changed and len(reason) < MIN_REASON:
        flash(request, "Вкажіть причину зміни (щонайменше 5 символів): без пояснення операцію змінити не можна.")
        return RedirectResponse(f"/transactions/{tid}", status_code=303)
    with lock():
        cps.ensure(c, d["counterparty"])
        if changed:
            update_tx(c, tid, u["id"], note="Причина: " + reason, **d)
        extra = ""
        if make_rule and rule_text.strip() and d.get("category_id"):
            cat.add_rule(c, d["category_id"], rule_text, kind if kind != "transfer" else "any", priority=10)
            n = cat.apply_rule_to_existing(c, d["category_id"], rule_text, kind, u["id"])
            extra = f" Правило «{rule_text.strip()}» створено, перерозподілено операцій: {n}."
        c.commit()
    flash(request, "Збережено, зміну записано в журнал." + extra)
    return RedirectResponse(f"/transactions/{tid}", status_code=303)


@app.post("/transactions/{tid}/category")
def tx_set_category(tid: int, category_id: int = Form(...), rule_text: str = Form(""), u=Depends(current_user)):
    """Inline category change from lists; with rule_text it becomes a rule for all similar transactions."""
    c = get_con()
    t = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    k = c.execute("SELECT * FROM categories WHERE id=?", (category_id,)).fetchone()
    if not t or not k or t["kind"] == "transfer" or k["kind"] != t["kind"]:
        raise HTTPException(400, "Категорія не підходить до цієї операції")
    if not _own_recent(c, u, t):
        raise HTTPException(403, "Адміністратор може змінювати лише власні операції за останню добу")
    n = 0
    with lock():
        update_tx(c, tid, u["id"], note="категорію змінено вручну", category_id=category_id)
        if rule_text.strip():
            cat.add_rule(c, category_id, rule_text, t["kind"], priority=10)
            n = cat.apply_rule_to_existing(c, category_id, rule_text, t["kind"], u["id"], override=True)
        c.commit()
    return {"ok": True, "similar": n}


@app.post("/transactions/{tid}/delete")
def tx_delete(request: Request, tid: int, reason: str = Form(""), u=Depends(current_user)):
    reason = _reason(reason)
    if not _own_recent(get_con(), u, get_con().execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()):
        raise HTTPException(403, "Адміністратор може видаляти лише власні операції за останню добу")
    if len(reason) < MIN_REASON:
        flash(request, "Вкажіть причину видалення (щонайменше 5 символів).")
        return RedirectResponse(f"/transactions/{tid}", status_code=303)
    if u["role"] == "director":                # the director only asks; the owner deletes
        c = get_con()
        if not c.execute("SELECT 1 FROM del_requests WHERE tx_id=? AND status='pending'", (tid,)).fetchone():
            c.execute("INSERT INTO del_requests(tx_id,user_id,reason,at) VALUES(?,?,?,?)", (tid, u["id"], reason, now_local()))
            c.commit()
        log_act(request, u, "запит на видалення операції", f"№{tid}: {reason}")
        flash(request, "Запит на видалення надіслано власнику. Операція лишається, доки власник не вирішить.")
        return RedirectResponse(f"/transactions/{tid}", status_code=303)
    with lock():
        update_tx(get_con(), tid, u["id"], note="Причина: " + reason, deleted_at=now_local())
        get_con().commit()
    flash(request, "Видалено (історію збережено, можна відновити)")
    return RedirectResponse("/transactions", status_code=303)


@app.post("/transactions/{tid}/restore")
def tx_restore(request: Request, tid: int, reason: str = Form(""), u=Depends(staff_only)):
    reason = _reason(reason)
    if len(reason) < MIN_REASON:
        flash(request, "Вкажіть причину відновлення (щонайменше 5 символів).")
        return RedirectResponse(f"/transactions/{tid}", status_code=303)
    with lock():
        update_tx(get_con(), tid, u["id"], note="Причина: " + reason, deleted_at=None)
        get_con().commit()
    flash(request, "Відновлено")
    return RedirectResponse(f"/transactions/{tid}", status_code=303)


# ---------- split a payment between categories ----------
def _split_info(c, t):
    parts = c.execute("SELECT * FROM transactions WHERE parent_id=? AND deleted_at IS NULL ORDER BY id", (t["id"],)).fetchall()
    parent = c.execute("SELECT * FROM transactions WHERE id=?", (t["parent_id"],)).fetchone() if t["parent_id"] else None
    return parts, parent


@app.get("/transactions/{tid}/split", response_class=HTMLResponse)
def tx_split_page(request: Request, tid: int, u=Depends(can_edit_tx)):
    c = get_con()
    t = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not t or t["deleted_at"] or t["kind"] == "transfer":
        raise HTTPException(404)
    return render(request, "split.html", u, t=t, **lists(c))


@app.post("/transactions/{tid}/split")
async def tx_split(request: Request, tid: int, u=Depends(can_edit_tx)):
    c = get_con()
    t = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    if not t or t["deleted_at"] or t["kind"] == "transfer":
        raise HTTPException(404)
    form = await request.form()
    cats, amts = form.getlist("category_id"), form.getlist("amount")
    parts = []
    for ci, am in zip(cats, amts):
        if not str(am).strip() and not str(ci).strip():
            continue
        parts.append((_oi(ci), parse_amount(am)))
    reason = _reason(form.get("reason", ""))
    kinds = {r["id"]: r["kind"] for r in c.execute("SELECT id,kind FROM categories")}
    err = ""
    if len(parts) < 2:
        err = "Потрібно щонайменше дві частини."
    elif any(not ci or kinds.get(ci) != t["kind"] for ci, _ in parts):
        err = "Для кожної частини оберіть категорію того ж типу, що й платіж."
    elif sum(a for _, a in parts) != t["amount"]:
        err = f"Сума частин ({money(sum(a for _, a in parts))}) має дорівнювати сумі платежу ({money(t['amount'])})."
    elif len(reason) < MIN_REASON:
        err = "Вкажіть причину розділення (щонайменше 5 символів)."
    if err:
        flash(request, err)
        return RedirectResponse(f"/transactions/{tid}/split", status_code=303)
    root = t["parent_id"] or tid
    with lock():
        update_tx(c, tid, u["id"], note=f"Розділено на {len(parts)} частини(-н). Причина: {reason}", amount=parts[0][1], category_id=parts[0][0])
        for ci, am in parts[1:]:
            nid = insert_tx(c, account_id=t["account_id"], kind=t["kind"], amount=am, occurred_at=t["occurred_at"],
                            description=t["description"], counterparty=t["counterparty"], category_id=ci,
                            source=t["source"], user_id=u["id"], note=f"Частина платежу №{tid}. Причина: {reason}")
            c.execute("UPDATE transactions SET parent_id=?, user_edited=1 WHERE id=?", (root, nid))
        if not t["parent_id"]:
            c.execute("UPDATE transactions SET user_edited=1 WHERE id=?", (tid,))
        c.commit()
    log_act(request, u, "платіж розділено", f"операція №{tid}: {len(parts)} частин, {money(t['amount'])}")
    flash(request, f"Платіж розділено на {len(parts)} частини(-н). Загальна сума не змінилась.")
    return RedirectResponse(f"/transactions/{tid}", status_code=303)


@app.post("/transactions/{tid}/unsplit")
def tx_unsplit(request: Request, tid: int, reason: str = Form(""), u=Depends(can_edit_tx)):
    c = get_con()
    t = c.execute("SELECT * FROM transactions WHERE id=?", (tid,)).fetchone()
    reason = _reason(reason)
    if not t:
        raise HTTPException(404)
    parts = c.execute("SELECT * FROM transactions WHERE parent_id=? AND deleted_at IS NULL", (tid,)).fetchall()
    if not parts:
        flash(request, "У цього платежу немає частин.")
        return RedirectResponse(f"/transactions/{tid}", status_code=303)
    if len(reason) < MIN_REASON:
        flash(request, "Вкажіть причину об'єднання (щонайменше 5 символів).")
        return RedirectResponse(f"/transactions/{tid}", status_code=303)
    total = t["amount"] + sum(p_["amount"] for p_ in parts)
    with lock():
        for p_ in parts:
            update_tx(c, p_["id"], u["id"], note=f"Частину об'єднано назад у №{tid}. Причина: {reason}", deleted_at=now_local())
        update_tx(c, tid, u["id"], note=f"Частини об'єднано назад. Причина: {reason}", amount=total)
        c.commit()
    log_act(request, u, "розділення скасовано", f"операція №{tid}: знову {money(total)}")
    flash(request, "Частини об'єднано в один платіж.")
    return RedirectResponse(f"/transactions/{tid}", status_code=303)


# ---------- credits ----------
@app.get("/credits", response_class=HTMLResponse)
def credits_page(request: Request, u=Depends(need_analytics)):
    c = get_con()
    ops = c.execute("SELECT o.*, a.name aname FROM credit_ops o JOIN accounts a ON a.id=o.account_id "
                    "ORDER BY o.occurred_at DESC, o.id DESC LIMIT 300").fetchall()
    repay = c.execute(
        "SELECT t.*, a.name acc FROM transactions t JOIN accounts a ON a.id=t.account_id JOIN categories k ON k.id=t.category_id "
        "WHERE t.deleted_at IS NULL AND k.name='Кредит' AND t.kind='expense' "
        "AND lower(t.description) NOT LIKE '%зняття готівки%' AND lower(t.description) NOT LIKE '%банкомат%' "   # cash withdrawals are not repayments
        "ORDER BY t.occurred_at DESC LIMIT 100").fetchall()
    summary = sync.credit_summary(c)
    show_all = request.query_params.get("all") == "1"
    if not show_all:
        live = {k["id"] for k in summary["credits"] if k["active"]}
        ops = [o for o in ops if o["account_id"] in live]
    return render(request, "credits.html", u, credit=summary, ops=ops, repay=repay, show_all=show_all)


# ---------- cash by day ----------
def _cash_period(request, default_preset: str | None = None):
    today = datetime.now(config.KYIV).date()
    q = request.query_params
    pr = q.get("preset")
    if not pr and default_preset and not q.get("date_from") and not q.get("date_to"):
        pr = default_preset
    first = today.replace(day=1)
    prev_last = first - timedelta(days=1)
    presets = {"today": (today, today), "yesterday": (today - timedelta(days=1),) * 2,
               "7": (today - timedelta(days=6), today), "30": (today - timedelta(days=29), today),
               "month": (first, today), "prev_month": (prev_last.replace(day=1), prev_last)}
    if pr in presets:
        a, b = presets[pr]
        return a.isoformat(), b.isoformat(), pr
    a = q.get("date_from") or (today - timedelta(days=29)).isoformat()
    b = q.get("date_to") or today.isoformat()
    try:
        da, db = date.fromisoformat(a), date.fromisoformat(b)
    except ValueError:
        raise HTTPException(400, "Некоректна дата")
    if db < da or (db - da).days > 400:
        raise HTTPException(400, "Період має бути від 1 до 400 днів")
    return a, b, ("30" if not q.get("date_from") and not q.get("date_to") else "")


@app.get("/cash", response_class=HTMLResponse)
def cash_page(request: Request, u=Depends(full_access)):
    a, b, pr = _cash_period(request)
    return render(request, "cash.html", u, cash=reports.daily_cash(get_con(), a, b), d_from=a, d_to=b, preset=pr)


@app.get("/cash/detail", response_class=HTMLResponse)
def cash_detail(request: Request, u=Depends(full_access)):
    a, b, pr = _cash_period(request, "today")
    return render(request, "cash_detail.html", u, det=reports.takings_detail(get_con(), a, b), d_from=a, d_to=b, preset=pr,
                  pay_error=get_setting(get_con(), "pay_sync_error", ""))


@app.get("/api/cash/detail")
def api_cash_detail(request: Request, _=Depends(api_user)):
    a, b, _p = _cash_period(request, "today")
    d = reports.takings_detail(get_con(), a, b)
    k = lambda v: v / 100
    return JSONResponse({"from": a, "to": b, "total": k(d["total"]), "cash": k(d["cash"]), "cashless": k(d["cashless"]),
                         "payments": d["n"],
                         "masters": [{"name": m["name"], "role": m["role"], "total": k(m["total"]), "cash": k(m["cash"]),
                                      "cashless": k(m["cashless"]), "payments": m["n"],
                                      "services": [{"direction": x["category"], "service": x["title"], "count": x["n"],
                                                    "total": k(x["total"])} for x in m["services"]]} for m in d["masters"]],
                         "directions": [{"direction": c["title"], "total": k(c["total"]), "payments": c["n"]} for c in d["categories"]],
                         "services": [{"direction": x["category"], "service": x["title"], "count": x["n"], "total": k(x["total"])}
                                      for x in d["services"]]})


@app.get("/cash/export.xlsx")
def cash_xlsx(request: Request, u=Depends(full_access)):
    from openpyxl import Workbook
    a, b, _ = _cash_period(request)
    rep = reports.daily_cash(get_con(), a, b)
    wb = Workbook()
    ws = wb.active
    ws.title = "Каса по днях"
    ws.append(["Дата", "Готівка (каса)", "Безготівка (ФОП)", "Інше", "Виручка разом", "Витрати з каси", "Інкасація", "Внесено в касу", "Залишок каси на кінець дня"])
    for d in rep["days"][::-1]:
        ws.append([d["date"]] + [reports.uah(d[k]) for k in ("cash", "cashless", "other", "total", "expense", "incasso", "deposit", "closing")])
    t = rep["totals"]
    ws.append(["Разом"] + [reports.uah(t[k]) for k in ("cash", "cashless", "other", "total", "expense", "incasso", "deposit")])
    for col in "ABCDEFGHI":
        ws.column_dimensions[col].width = 20
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=cash_{a}_{b}.xlsx"})


# ---------- P&L ----------
def _pl_period(request):
    today = datetime.now(config.KYIV).date()
    q = request.query_params
    first = today.replace(day=1)
    prev_last = first - timedelta(days=1)
    qs = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
    presets = {"month": (first, today), "prev_month": (prev_last.replace(day=1), prev_last), "quarter": (qs, today),
               "all": (date.fromisoformat(config.HISTORY_START), today)}
    pr = q.get("preset") or ("prev_month" if not q.get("date_from") and not q.get("date_to") else "")
    if pr in presets:
        a, b = presets[pr]
        return a.isoformat(), b.isoformat(), pr
    a = q.get("date_from") or first.isoformat()
    b = q.get("date_to") or today.isoformat()
    try:
        da, db = date.fromisoformat(a), date.fromisoformat(b)
    except ValueError:
        raise HTTPException(400, "Некоректна дата")
    if db < da or (db - da).days > 800:
        raise HTTPException(400, "Період має бути від 1 до 800 днів")
    return a, b, ""


@app.get("/pl", response_class=HTMLResponse)
def pl_page(request: Request, u=Depends(need_analytics)):
    a, b, pr = _pl_period(request)
    acc = request.query_params.get("accrual", "1") == "1"
    return render(request, "pl.html", u, rep=pl.build(get_con(), a, b, acc), d_from=a, d_to=b, preset=pr, accrual=acc,
                  taxes=drill.taxes(get_con(), a, b), owner=drill.owner_draws(get_con(), a, b),
                  comp=payroll.compensation(get_con(), date.fromisoformat(a), date.fromisoformat(b)),
                  pay_error=get_setting(get_con(), "pay_sync_error", ""),
                  closed=get_con().execute("SELECT * FROM pl_closed ORDER BY month DESC").fetchall(), payroll_months=payroll.covered_months(get_con()), payroll_at=get_setting(get_con(), "payroll_synced_at"),
                  payroll_err=get_setting(get_con(), "payroll_error", ""), can_payroll=u["role"] in ("owner", "accountant", "director"))


def _payroll_month(request):
    q = request.query_params.get("month")
    today = datetime.now(config.KYIV).date()
    if q and len(q) == 7:
        return q
    return (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


@app.get("/payroll", response_class=HTMLResponse)
def payroll_page(request: Request, u=Depends(need_analytics)):
    c = get_con()
    ym = _payroll_month(request)
    y, m = map(int, ym.split("-"))
    ms = date(y, m, 1)
    nxt = (ms.replace(day=28) + timedelta(days=4)).replace(day=1)
    plan, rec = payroll.payment_plan(c, ym), payroll.payments_recorded(c, ym)
    costs = payroll.month_costs(c, ym)
    acc = c.execute("SELECT id,name FROM accounts WHERE kind='cash' AND active=1 ORDER BY sort,id").fetchall()
    lo, hi = ms, nxt - timedelta(days=1)
    esv = pl._esv_sum(c, lo, hi)
    unrecorded = max(plan["cash"] - rec["cash"], 0)
    months = sorted(payroll.covered_months(c), reverse=True)
    return render(request, "payroll.html", u, ym=ym, plan=plan, rec=rec, costs=costs, esv=esv, unrecorded=unrecorded, months=months, fill=payroll.fill_status(c, ym),
                  accounts=acc, pay_date=(nxt + timedelta(days=6)).isoformat(), can_record=u["role"] in ("owner", "accountant", "director"),
                  order=payroll.SECTION_ORDER, month_name=ms.strftime("%m.%Y"))


@app.post("/payroll/record-cash")
async def payroll_record_cash(request: Request, u=Depends(need_analytics)):
    """Books the cash part of a month's payroll (paid on the 7th from the safe / cash desk). Today's real balances already
    include this payout, so the opening balance is raised by the same amount: balances stay as they are, history gets right."""
    form = await request.form()
    month, pay_date = form.get("month", ""), form.get("pay_date", "")
    c = get_con()
    cat_id = cat.get_or_create_category(c, "Зарплата", "expense")
    marker = f"Виплата ЗП за {month} готівкою (за зарплатною таблицею)"
    done, skipped = 0, 0
    with lock():
        for key, val in form.multi_items():
            if not key.startswith("amt_") or not str(val).strip():
                continue
            aid = int(key[4:])
            acc = c.execute("SELECT * FROM accounts WHERE id=? AND kind='cash'", (aid,)).fetchone()
            if not acc:
                continue
            if c.execute("SELECT 1 FROM transactions WHERE account_id=? AND description=? AND deleted_at IS NULL", (aid, marker)).fetchone():
                skipped += 1
                continue
            amt = parse_amount(str(val))
            insert_tx(c, account_id=aid, kind="expense", amount=amt, occurred_at=parse_dt(pay_date + "T10:00"), description=marker,
                      category_id=cat_id, source="manual", user_id=u["id"])
            c.execute("UPDATE accounts SET opening_balance=opening_balance+? WHERE id=?", (amt, aid))
            done += 1
        c.commit()
    log_act(request, u, "зарплата: записано готівкову виплату", f"{month}: записано {done}, пропущено {skipped}")
    flash(request, f"Записано виплат: {done}" + (f"; пропущено (вже записано): {skipped}" if skipped else "") + ". Поточні залишки не змінились.")
    return RedirectResponse(f"/payroll?month={month}", status_code=303)


@app.post("/payroll/sync")
def payroll_sync(request: Request, u=Depends(need_analytics)):
    try:
        months = payroll.sync(get_con())
        log_act(request, u, "зарплата: оновлено з таблиці", ", ".join(months))
        flash(request, "Зарплатну таблицю оновлено, місяці: " + ", ".join(months))
    except Exception as e:
        get_con().rollback()
        flash(request, f"Не вдалось оновити таблицю: {e}")
    return RedirectResponse(request.headers.get("referer", "/pl"), status_code=303)


@app.get("/pl/export.xlsx")
def pl_xlsx(request: Request, u=Depends(need_analytics)):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    a, b, _ = _pl_period(request)
    rep = pl.build(get_con(), a, b, request.query_params.get("accrual", "1") == "1")
    wb = Workbook()
    ws = wb.active
    ws.title = "P&L"
    ws.append([f"P&L {a} — {b}" + (" (за місяцем нарахування)" if rep["accrual"] else " (за датою оплати)")])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(["Стаття", "Сума, ₴", "% від виручки", f"Попередній період {rep['prev_from']} — {rep['prev_to']}", "Зміна, %"])
    for l in rep["lines"]:
        ws.append([("    " * l["indent"]) + l["label"], None if l["amount"] is None else reports.uah(l["amount"]), l["pct"],
                   None if l["prev"] is None else reports.uah(l["prev"]), l["delta"]])
        if l["kind"] in ("head", "sub", "total", "grand"):
            for c in ws[ws.max_row]:
                c.font = Font(bold=True)
    ws.append([])
    ws.append(["Поза P&L (довідково)"])
    for label, v in rep["memo"]:
        ws.append([label, reports.uah(v)])
    if rep["months"]:
        w2 = wb.create_sheet("По місяцях")
        w2.append(["Місяць", "Виручка", "Матеріали", "Валовий прибуток", "Оплата праці", "Опер. витрати", "EBITDA", "Відсотки", "Податки", "Чистий прибуток"])
        for m in rep["months"]:
            w2.append([m["label"]] + [reports.uah(m[k]) for k in ("revenue", "cogs", "gross", "labour", "opex", "ebitda", "interest", "tax", "net")])
    for w in wb.worksheets:
        w.column_dimensions["A"].width = 58
        for col in "BCDEFGHIJ":
            w.column_dimensions[col].width = 18
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=PnL_{a}_{b}.xlsx"})


@app.get("/api/pl")
def api_pl(request: Request, who=Depends(api_user)):
    if who is not True and not has_perm(who, "analytics"):
        raise HTTPException(403, "Немає доступу")
    a, b, _p = _pl_period(request)
    r = pl.build(get_con(), a, b, request.query_params.get("accrual", "1") == "1")
    k = lambda v: None if v is None else v / 100
    return JSONResponse({"from": a, "to": b, "accrual": r["accrual"], "kpis": {**r["kpis"], "avg_check": k(r["kpis"]["avg_check"]),
                         "rev_per_day": k(r["kpis"]["rev_per_day"]), "bep": k(r["kpis"]["bep"])},
                         "lines": [{"label": l["label"], "amount": k(l["amount"]), "pct": l["pct"], "prev": k(l["prev"]),
                                    "delta_pct": l["delta"], "kind": l["kind"], "indent": l["indent"]} for l in r["lines"]],
                         "memo": [{"label": a_, "amount": k(v)} for a_, v in r["memo"]],
                         "months": [{x: (y if x == "label" else y / 100) for x, y in m.items()} for m in r["months"]]})


# ---------- reports ----------
def _period(request):
    today = datetime.now(config.KYIV).date()
    q = request.query_params
    pr = q.get("preset")
    if pr in reports.presets(today):
        a, b = reports.presets(today)[pr]
        return a.isoformat(), b.isoformat(), pr
    a = q.get("date_from") or today.replace(day=1).isoformat()
    b = q.get("date_to") or today.isoformat()
    for s in (a, b):
        try:
            date.fromisoformat(s)
        except ValueError:
            raise HTTPException(400, "Некоректна дата")
    return a, b, ""


@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, u=Depends(full_access)):
    a, b, pr = _period(request)
    acc = int(request.query_params.get("account") or 0) or None
    c = get_con()
    show = has_perm(u, "analytics")
    return render(request, "reports.html", u, rep=reports.build(c, a, b, acc), d_from=a, d_to=b, preset=pr,
                  acc=acc, tr=drill.transfers(c, a, b, acc), taxes=drill.taxes(c, a, b) if show else None, owner=drill.owner_draws(c, a, b) if show else None,
                  comp=payroll.compensation(c, date.fromisoformat(a), date.fromisoformat(b)) if show else 0, **lists(c))


@app.get("/reports/export.xlsx")
def reports_xlsx(request: Request, u=Depends(full_access)):
    a, b, _ = _period(request)
    acc = int(request.query_params.get("account") or 0) or None
    c = get_con()
    data = reports.to_xlsx(reports.build(c, a, b, acc), reports.balances(c))
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=report_{a}_{b}.xlsx"})


# ---------- categories ----------
@app.get("/categories", response_class=HTMLResponse)
def categories_page(request: Request, u=Depends(full_access)):
    c = get_con()
    cats = c.execute("SELECT c.*, (SELECT COUNT(*) FROM transactions t WHERE t.category_id=c.id AND t.deleted_at IS NULL) n "
                     "FROM categories c WHERE archived=0 ORDER BY kind DESC, auto DESC, name").fetchall()
    rules = c.execute("SELECT r.*, c.name cname FROM rules r JOIN categories c ON c.id=r.category_id "
                      "ORDER BY c.name, r.pattern").fetchall()
    return render(request, "categories.html", u, cats=cats, rules=rules, can_edit=u["role"] in ("owner", "accountant"))


@app.post("/categories")
def category_add(request: Request, name: str = Form(...), kind: str = Form(...), u=Depends(staff_cat)):
    if kind not in ("income", "expense") or not name.strip():
        raise HTTPException(400)
    cat.get_or_create_category(get_con(), name, kind)
    get_con().commit()
    log_act(request, u, "категорії: додано", f"{name.strip()} ({kind})")
    flash(request, "Категорію додано")
    return RedirectResponse("/categories", status_code=303)


@app.post("/categories/{cid}/pl")
def category_pl(request: Request, cid: int, pl_group: str = Form(""), u=Depends(staff_cat)):
    if pl_group and pl_group not in pl.GROUP_NAMES:
        raise HTTPException(400)
    get_con().execute("UPDATE categories SET pl_group=? WHERE id=?", (pl_group, cid))
    get_con().commit()
    log_act(request, u, "категорії: змінено статтю P&L", f"категорія #{cid} → {pl_group or 'за замовчуванням'}")
    flash(request, "Стаття P&L збережена")
    return RedirectResponse("/categories", status_code=303)


@app.post("/categories/{cid}/exclude")
def category_exclude(request: Request, cid: int, exclude: str = Form("0"), u=Depends(staff_cat)):
    get_con().execute("UPDATE categories SET exclude=? WHERE id=?", (1 if exclude == "1" else 0, cid))
    get_con().commit()
    log_act(request, u, "категорії: «не в прибутку» змінено", f"категорія #{cid}: {'так' if exclude == '1' else 'ні'}")
    flash(request, "Збережено")
    return RedirectResponse("/categories", status_code=303)


@app.post("/categories/{cid}")
def category_edit(request: Request, cid: int, name: str = Form(""), merge_into: str = Form(""),
                  u=Depends(staff_cat)):
    c = get_con()
    merge_into = _oi(merge_into)
    with lock():
        if merge_into and merge_into != cid:
            n = cat.merge_category(c, cid, merge_into, u["id"])
            flash(request, f"Об'єднано, перенесено операцій: {n}")
        elif name.strip():
            c.execute("UPDATE categories SET name=?, auto=0 WHERE id=?", (name.strip(), cid))
            flash(request, "Збережено")
        c.commit()
    return RedirectResponse("/categories", status_code=303)


@app.post("/categories/{cid}/delete")
def category_delete(request: Request, cid: int, move_to: str = Form(""), u=Depends(staff_cat)):
    c = get_con()
    row = c.execute("SELECT * FROM categories WHERE id=?", (cid,)).fetchone()
    if not row:
        raise HTTPException(404)
    used = c.execute("SELECT COUNT(*) FROM transactions WHERE category_id=?", (cid,)).fetchone()[0]
    move_to = _oi(move_to)
    with lock():
        if used and not move_to:
            flash(request, f"Категорія використана в {used} операціях. Оберіть, куди їх перенести, і повторіть видалення.")
            return RedirectResponse("/categories", status_code=303)
        if used:
            n = cat.merge_category(c, cid, move_to, u["id"])      # moves operations and rules, then removes the category
            c.execute("UPDATE transactions SET category_id=? WHERE category_id=?", (move_to, cid))   # incl. already deleted ones
            c.execute("UPDATE counterparties SET default_category_id=? WHERE default_category_id=?", (move_to, cid))
            c.execute("DELETE FROM categories WHERE id=?", (cid,))
        else:
            c.execute("DELETE FROM rules WHERE category_id=?", (cid,))
            c.execute("UPDATE counterparties SET default_category_id=NULL WHERE default_category_id=?", (cid,))
            c.execute("DELETE FROM categories WHERE id=?", (cid,))
            n = 0
        c.commit()
    log_act(request, u, "категорії: видалено", f"{row['name']} (операцій перенесено: {n})")
    flash(request, f"Категорію «{row['name']}» видалено." + (f" Операцій перенесено: {n}." if n else ""))
    return RedirectResponse("/categories", status_code=303)


@app.post("/rules")
def rule_add(request: Request, pattern: str = Form(...), category_id: int = Form(...), direction: str = Form("any"),
             apply: str = Form(""), u=Depends(staff_cat)):
    c = get_con()
    if direction not in ("any", "income", "expense"):
        raise HTTPException(400)
    with lock():
        cat.add_rule(c, category_id, pattern, direction, priority=10)
        n = cat.apply_rule_to_existing(c, category_id, pattern, None if direction == "any" else direction,
                                       u["id"]) if apply else 0
        c.commit()
    log_act(request, u, "правила: додано", f"«{pattern.strip()}» → категорія #{category_id}, перерозподілено {n}")
    flash(request, f"Правило додано. Перерозподілено операцій: {n}")
    return RedirectResponse("/categories", status_code=303)


@app.post("/rules/{rid}/delete")
def rule_del(request: Request, rid: int, u=Depends(staff_cat)):
    get_con().execute("DELETE FROM rules WHERE id=?", (rid,))
    get_con().commit()
    log_act(request, u, "правила: видалено", f"правило #{rid}")
    return RedirectResponse("/categories", status_code=303)


# ---------- counterparties ----------
@app.get("/counterparties", response_class=HTMLResponse)
def counterparties_page(request: Request, u=Depends(full_access)):
    c = get_con()
    with lock():
        cps.sync(c)
        c.commit()
    q = (request.query_params.get("q") or "").strip().lower()
    show = request.query_params.get("show", "active")
    rows = c.execute(
        "SELECT p.*, k.name cname, COUNT(t.id) n, COALESCE(SUM(t.amount),0) total, MAX(t.occurred_at) last_at FROM counterparties p "
        "LEFT JOIN categories k ON k.id=p.default_category_id "
        "LEFT JOIN transactions t ON t.counterparty=p.name AND t.deleted_at IS NULL "
        "WHERE (? OR p.active=1) GROUP BY p.id ORDER BY (COUNT(t.id)=0), p.name", (1 if show == "all" else 0,)).fetchall()
    if q:
        rows = [r for r in rows if q in r["name"].lower() or q in (r["note"] or "").lower()]
    return render(request, "counterparties.html", u, rows=rows[:400], total=len(rows), q=q, show=show,
                  can_edit=has_perm(u, "categories"), **lists(c))


@app.post("/counterparties")
def counterparty_add(request: Request, name: str = Form(...), note: str = Form(""), default_category_id: str = Form(""),
                     u=Depends(staff_cat)):
    c = get_con()
    name = name.strip()
    if not name:
        raise HTTPException(400)
    with lock():
        if c.execute("SELECT 1 FROM counterparties WHERE name=?", (name,)).fetchone():
            flash(request, "Такий контрагент уже є в списку.")
            return RedirectResponse("/counterparties?q=" + name, status_code=303)
        c.execute("INSERT INTO counterparties(name,note,default_category_id,created_at) VALUES(?,?,?,?)",
                  (name, note.strip(), _oi(default_category_id), now_local()))
        c.commit()
    log_act(request, u, "контрагенти: додано", name)
    flash(request, f"Контрагента «{name}» додано.")
    return RedirectResponse("/counterparties?q=" + name, status_code=303)


@app.post("/counterparties/{pid}")
def counterparty_edit(request: Request, pid: int, name: str = Form(""), note: str = Form(""), default_category_id: str = Form(""),
                      active: str = Form("1"), merge_into: str = Form(""), u=Depends(staff_cat)):
    c = get_con()
    row = c.execute("SELECT * FROM counterparties WHERE id=?", (pid,)).fetchone()
    if not row:
        raise HTTPException(404)
    name, merge_into = name.strip(), _oi(merge_into)
    with lock():
        target = c.execute("SELECT * FROM counterparties WHERE id=?", (merge_into,)).fetchone() if merge_into else None
        if target and target["id"] != pid:                       # merge: every payment moves to the other name
            n = c.execute("UPDATE transactions SET counterparty=? WHERE counterparty=?", (target["name"], row["name"])).rowcount
            c.execute("DELETE FROM counterparties WHERE id=?", (pid,))
            log_act(request, u, "контрагенти: об'єднано", f"«{row['name']}» → «{target['name']}», операцій: {n}")
            flash(request, f"Об'єднано з «{target['name']}», операцій перенесено: {n}.")
        else:
            if name and name != row["name"]:
                clash = c.execute("SELECT * FROM counterparties WHERE name=? AND id!=?", (name, pid)).fetchone()
                if clash:
                    flash(request, "Контрагент з такою назвою вже існує — скористайтеся «Об'єднати з…».")
                    return RedirectResponse("/counterparties?q=" + row["name"], status_code=303)
                n = c.execute("UPDATE transactions SET counterparty=? WHERE counterparty=?", (name, row["name"])).rowcount
                log_act(request, u, "контрагенти: перейменовано", f"«{row['name']}» → «{name}», операцій: {n}")
            c.execute("UPDATE counterparties SET name=?, note=?, default_category_id=?, active=? WHERE id=?",
                      (name or row["name"], note.strip(), _oi(default_category_id), 0 if active == "0" else 1, pid))
            flash(request, "Збережено.")
        c.commit()
    return RedirectResponse("/counterparties?q=" + (name or row["name"]), status_code=303)


@app.post("/counterparties/{pid}/delete")
def counterparty_delete(request: Request, pid: int, u=Depends(staff_cat)):
    c = get_con()
    row = c.execute("SELECT * FROM counterparties WHERE id=?", (pid,)).fetchone()
    if not row:
        raise HTTPException(404)
    used = c.execute("SELECT COUNT(*) FROM transactions WHERE counterparty=?", (row["name"],)).fetchone()[0]
    if used:
        flash(request, f"«{row['name']}» використаний у {used} операціях — його можна сховати зі списку або об'єднати з іншим, але не видалити.")
        return RedirectResponse("/counterparties?q=" + row["name"], status_code=303)
    with lock():
        c.execute("DELETE FROM counterparties WHERE id=?", (pid,))
        c.commit()
    log_act(request, u, "контрагенти: видалено", row["name"])
    flash(request, f"Контрагента «{row['name']}» видалено.")
    return RedirectResponse("/counterparties", status_code=303)


# ---------- log of edits (who changed what, and why) ----------
@app.get("/edits", response_class=HTMLResponse)
def edits_page(request: Request, u=Depends(staff_only)):
    import json as _json
    c = get_con()
    q = request.query_params
    today = datetime.now(config.KYIV).date()
    d_from = q.get("date_from") or (today - timedelta(days=30)).isoformat()
    d_to = q.get("date_to") or today.isoformat()
    who = int(q["user"]) if (q.get("user") or "").isdigit() else None
    only_amount = q.get("amount") == "1"
    accn = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM accounts")}
    catn = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM categories")}
    sql = ("SELECT a.*, u.name uname FROM audit a JOIN users u ON u.id=a.user_id "
           "WHERE a.action IN ('update','delete','restore') AND a.at BETWEEN ? AND ?")
    args = [d_from + "T00:00:00", d_to + "T23:59:59"]
    if who:
        sql += " AND a.user_id=?"; args.append(who)
    rows = []
    for r in c.execute(sql + " ORDER BY a.id DESC LIMIT 1500", args):
        try:
            b, af = _json.loads(r["before_json"] or "{}"), _json.loads(r["after_json"] or "{}")
        except ValueError:
            b, af = {}, {}
        amt = b.get("amount") != af.get("amount") and r["action"] == "update"
        if only_amount and not amt:
            continue
        reason = (r["note"] or "")
        reason = reason[len("Причина: "):] if reason.startswith("Причина: ") else reason
        rows.append(dict(at=r["at"], who=r["uname"], tx=r["tx_id"], action={"update": "змінено", "delete": "видалено", "restore": "відновлено"}[r["action"]],
                         diff=_tx_diff(b, af, accn, catn) if r["action"] == "update" else (b.get("description") or "")[:60],
                         reason=reason, amount=amt))
    users = c.execute("SELECT id,name FROM users ORDER BY name").fetchall()
    return render(request, "edits.html", u, rows=rows[:500], users=users, d_from=d_from, d_to=d_to, who=who, only_amount=only_amount)


# ---------- accounts (owner) ----------
@app.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request, u=Depends(full_access)):
    c = get_con()
    bal = account_balances(c)
    accs = c.execute("SELECT * FROM accounts ORDER BY active DESC, sort, id").fetchall()
    logs = c.execute("SELECT l.*, a.name aname FROM sync_log l LEFT JOIN accounts a ON a.id=l.account_id "
                     "ORDER BY l.id DESC LIMIT 15").fetchall()
    show_all = request.query_params.get("all") == "1"
    active_credit = {k["id"]: k["active"] for k in sync.credit_summary(c)["credits"]}
    hidden = [a for a in accs if a["kind"] == "credit" and not active_credit.get(a["id"], True)]
    if not show_all:
        accs = [a for a in accs if a not in hidden]
    return render(request, "accounts.html", u, accs=accs, bal=bal, logs=logs, is_owner=u["role"] == "owner", hidden_n=len(hidden), show_all=show_all,
                  last_sync=get_setting(c, "last_sync_all"))


@app.post("/accounts")
def account_save(request: Request, id: str = Form(""), name: str = Form(...), kind: str = Form(...),
                 source: str = Form(...), iban: str = Form(""), token: str = Form(""), opening: str = Form(""),
                 current: str = Form(""),
                 active: str = Form("1"), u=Depends(owner_only)):
    if kind not in ACC_KINDS or source not in SRC:
        raise HTTPException(400)
    id = _oi(id)
    c = get_con()
    def money_in(v):
        try:
            return round(float(v.replace(" ", "").replace("\u00a0", "").replace(",", ".")) * 100)
        except ValueError:
            raise HTTPException(400, "Некоректна сума залишку")

    op = money_in(opening) if opening.strip() else None
    cur_target = money_in(current) if current.strip() else None
    with lock():
        if id:
            c.execute("UPDATE accounts SET name=?,kind=?,source=?,iban=?,active=? WHERE id=?",
                      (name.strip(), kind, source, iban.strip().replace(" ", ""), int(active), id))
            if token.strip():
                c.execute("UPDATE accounts SET token_enc=? WHERE id=?", (encrypt(token.strip()), id))
            if op is not None:
                c.execute("UPDATE accounts SET opening_balance=?, opening_auto=1 WHERE id=?", (op, id))
            if cur_target is not None:  # balance as of now: opening = target - everything booked so far
                booked = account_balances(c)[id] - c.execute("SELECT opening_balance FROM accounts WHERE id=?", (id,)).fetchone()[0]
                c.execute("UPDATE accounts SET opening_balance=?, opening_auto=1 WHERE id=?", (cur_target - booked, id))
        else:
            c.execute("INSERT INTO accounts(name,kind,source,iban,token_enc,opening_balance,sort) "
                      "VALUES(?,?,?,?,?,?,(SELECT COALESCE(MAX(sort),0)+1 FROM accounts))",
                      (name.strip(), kind, source, iban.strip().replace(" ", ""),
                       encrypt(token.strip()), cur_target if cur_target is not None else (op or 0)))
        c.commit()
    log_act(request, u, "рахунки: збережено", f"{name.strip()} ({ACC_KINDS.get(kind, kind)})")
    flash(request, "Рахунок збережено")
    return RedirectResponse("/accounts", status_code=303)


@app.post("/accounts/{aid}/test")
def account_test(request: Request, aid: int, u=Depends(owner_only)):
    from .security import decrypt
    a = get_con().execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    try:
        if a["source"] != "privat":
            raise privat.PrivatError("Перевірка лише для рахунків Приватбанку")
        bal = privat.fetch_balance(decrypt(a["token_enc"]), a["iban"])
        flash(request, f"З'єднання з банком працює. Залишок: {money(bal)}")
    except Exception as e:
        flash(request, f"Помилка: {e}")
    return RedirectResponse("/accounts", status_code=303)


# ---------- users (owner) ----------
def _perms_from(form_values) -> str:
    return ",".join(p_ for p_ in PERMS if p_ in form_values)


def _gen_password() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(10))


@app.get("/users", response_class=HTMLResponse)
def users_page(request: Request, u=Depends(owner_only)):
    c = get_con()
    tok, exp, ok = _join_state(c)
    return render(request, "users.html", u, users=c.execute("SELECT * FROM users ORDER BY id").fetchall(), PERMS=PERMS,
                  defaults=ROLE_DEFAULT_PERMS, temp=request.session.pop("temp", None),
                  join_link=(f"{request.url.scheme}://{request.url.netloc}/join/{tok}" if ok else ""), join_exp=exp, join_ok=ok,
                  reqs=c.execute("SELECT * FROM reg_requests WHERE status='pending' ORDER BY id").fetchall(),
                  done_reqs=c.execute("SELECT * FROM reg_requests WHERE status<>'pending' ORDER BY id DESC LIMIT 10").fetchall())


@app.post("/users")
async def user_save(request: Request, u=Depends(owner_only)):
    form = await request.form()
    email, name, role = form.get("email", "").strip().lower(), form.get("name", "").strip(), form.get("role", "")
    if role not in ROLES or not email or not name:
        raise HTTPException(400, "Вкажіть ім'я, email і роль")
    perms = _perms_from(form.getlist("perm")) if form.getlist("perm") or form.get("perms_set") else ROLE_DEFAULT_PERMS[role]
    pw = (form.get("password") or "").strip() or _gen_password()
    if len(pw) < 8:
        raise HTTPException(400, "Пароль мінімум 8 символів")
    c = get_con()
    try:
        c.execute("INSERT INTO users(email,name,title,role,perms,pw_hash,must_change) VALUES(?,?,?,?,?,?,1)",
                  (email, name, form.get("title", "").strip(), role, perms, hash_password(pw)))
        c.commit()
    except sqlite3.IntegrityError:
        flash(request, "Такий email вже існує")
        return RedirectResponse("/users", status_code=303)
    log_act(request, u, "користувачі: додано", f"{name} <{email}>, {ROLES[role]}, права: {perms or 'базові'}")
    request.session["temp"] = {"name": name, "email": email, "password": pw}
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}")
async def user_update(request: Request, uid: int, u=Depends(owner_only)):
    form = await request.form()
    role, active = form.get("role", ""), form.get("active", "1")
    if role not in ROLES:
        raise HTTPException(400)
    c = get_con()
    target = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not target:
        raise HTTPException(404)
    if uid == u["id"] and (role != "owner" or active != "1"):
        flash(request, "Не можна позбавити себе доступу власника")
        return RedirectResponse("/users", status_code=303)
    perms = _perms_from(form.getlist("perm"))
    c.execute("UPDATE users SET role=?, active=?, title=?, perms=? WHERE id=?",
              (role, int(active), form.get("title", target["title"]).strip(), perms, uid))
    if active != "1" or role != target["role"] or perms != target["perms"]:
        c.execute("UPDATE users SET sess_ver=sess_ver+1 WHERE id=?", (uid,))   # new rights apply at the next login
    c.commit()
    log_act(request, u, "користувачі: змінено", f"{target['name']}: роль {ROLES[role]}, права: {perms or 'базові'}, {'активний' if active == '1' else 'вимкнений'}")
    flash(request, "Збережено")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/reset")
def user_reset(request: Request, uid: int, u=Depends(owner_only)):
    c = get_con()
    t = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not t:
        raise HTTPException(404)
    pw = _gen_password()
    c.execute("UPDATE users SET pw_hash=?, must_change=1, sess_ver=sess_ver+1 WHERE id=?", (hash_password(pw), uid))
    c.commit()
    log_act(request, u, "користувачі: скинуто пароль", t["name"])
    request.session["temp"] = {"name": t["name"], "email": t["email"], "password": pw}
    return RedirectResponse("/users", status_code=303)


# ---------- self-registration of administrators by a link, approved by the owner ----------
JOIN_DAYS = 30
_join_hits: dict[str, list[float]] = {}


def _join_state(c):
    tok, exp = get_setting(c, "join_token", ""), get_setting(c, "join_expires", "")
    ok = bool(tok) and bool(exp) and exp >= datetime.now(config.KYIV).date().isoformat()
    return tok, exp, ok


def _join_valid(c, token: str) -> bool:
    tok, _exp, ok = _join_state(c)
    return ok and secrets.compare_digest(tok.encode(), token.encode())


def _norm_phone(s: str) -> str:
    d = re.sub(r"\D", "", s or "")
    if len(d) == 10 and d.startswith("0"):
        d = "38" + d
    return "+" + d if len(d) == 12 and d.startswith("380") else ""


def _join_errors(c, f: dict) -> str:
    login, email, pw = f["login"], f["email"], f["password"]
    if len(f["name"].split()) < 2:
        return "Вкажіть ім'я та прізвище."
    if not f["phone"]:
        return "Вкажіть телефон у форматі +380XXXXXXXXX."
    if not re.fullmatch(r"[a-z0-9._-]{3,32}", login):
        return "Логін: 3–32 символи, лише латинські літери, цифри, крапка, дефіс і підкреслення."
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return "Вкажіть коректну електронну пошту."
    if len(pw) < 8 or len(set(pw)) < 4 or pw.lower() in (login, email.lower()):
        return "Пароль має бути не коротшим за 8 символів, з різними літерами й цифрами, не збігатися з логіном чи поштою."
    if pw != f["password2"]:
        return "Пароль і його повторення не збігаються."
    if c.execute("SELECT 1 FROM users WHERE email=? OR login=? OR lower(email)=?", (email, login, login)).fetchone() or \
       c.execute("SELECT 1 FROM reg_requests WHERE status='pending' AND (email=? OR login=?)", (email, login)).fetchone():
        return "Такий логін або пошта вже зайняті. Оберіть інший логін."
    return ""


@app.get("/join/{token}", response_class=HTMLResponse)
def join_page(request: Request, token: str):
    c = get_con()
    if not _join_valid(c, token):
        return render(request, "join.html", state="bad")
    return render(request, "join.html", state="form", f={})


@app.post("/join/{token}", response_class=HTMLResponse)
async def join_submit(request: Request, token: str):
    c = get_con()
    ip = client_ip(request)
    recent = [t for t in _join_hits.get(ip, []) if time.time() - t < 3600]
    if len(recent) >= 8:
        return render(request, "join.html", state="bad", msg="Забагато спроб. Спробуйте пізніше.")
    _join_hits[ip] = recent + [time.time()]
    if not _join_valid(c, token):
        return render(request, "join.html", state="bad")
    form = await request.form()
    f = dict(name=" ".join(str(form.get("name", "")).split())[:80], phone=_norm_phone(str(form.get("phone", ""))), login=str(form.get("login", "")).strip().lower(),
             email=str(form.get("email", "")).strip().lower()[:120], password=str(form.get("password", "")), password2=str(form.get("password2", "")))
    err = _join_errors(c, f)
    if err:
        return render(request, "join.html", state="form", f=f, error=err)
    with lock():
        c.execute("INSERT INTO reg_requests(name,phone,login,email,pw_hash,created_at,ip) VALUES(?,?,?,?,?,?,?)",
                  (f["name"], f["phone"], f["login"], f["email"], hash_password(f["password"]), now_local(), ip))
        c.commit()
    log_act(request, None, "реєстрація: надіслано запит", f"{f['name']}, {f['phone']}, логін {f['login']}")
    return render(request, "join.html", state="sent", f=f)


@app.post("/users/join/new")
def join_new(request: Request, u=Depends(owner_only)):
    c = get_con()
    set_setting(c, "join_token", secrets.token_urlsafe(24))
    set_setting(c, "join_expires", (datetime.now(config.KYIV).date() + timedelta(days=JOIN_DAYS)).isoformat())
    log_act(request, u, "реєстрація: створено нове посилання", f"діє {JOIN_DAYS} днів")
    flash(request, f"Нове посилання створено, діє {JOIN_DAYS} днів. Старе більше не працює.")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/join/off")
def join_off(request: Request, u=Depends(owner_only)):
    set_setting(get_con(), "join_token", "")
    log_act(request, u, "реєстрація: посилання вимкнено")
    flash(request, "Посилання для реєстрації вимкнено")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/requests/{rid}/{action}")
def join_decide(request: Request, rid: int, action: str, u=Depends(owner_only)):
    c = get_con()
    r = c.execute("SELECT * FROM reg_requests WHERE id=? AND status='pending'", (rid,)).fetchone()
    if not r or action not in ("approve", "reject"):
        raise HTTPException(404)
    if action == "reject":
        c.execute("UPDATE reg_requests SET status='rejected', decided_at=?, decided_by=? WHERE id=?", (now_local(), u["name"], rid))
        c.commit()
        log_act(request, u, "реєстрація: відхилено", f"{r['name']} ({r['login']})")
        flash(request, f"Запит {r['name']} відхилено")
        return RedirectResponse("/users", status_code=303)
    try:
        with lock():
            cur = c.execute("INSERT INTO users(email,login,phone,name,title,role,perms,pw_hash,must_change) VALUES(?,?,?,?,?,?,?,?,0)",
                            (r["email"], r["login"], r["phone"], r["name"], "Адміністратор", "admin", ROLE_DEFAULT_PERMS["admin"], r["pw_hash"]))
            c.execute("UPDATE reg_requests SET status='approved', decided_at=?, decided_by=?, user_id=? WHERE id=?", (now_local(), u["name"], cur.lastrowid, rid))
            c.commit()
    except sqlite3.IntegrityError:
        flash(request, "Такий логін або пошта вже є в системі. Відхиліть запит або змініть дані наявного користувача.")
        return RedirectResponse("/users", status_code=303)
    log_act(request, u, "реєстрація: підтверджено", f"{r['name']} ({r['login']}, {r['phone']}), роль Адміністратор")
    flash(request, f"{r['name']} отримала доступ: увійти можна за логіном «{r['login']}» або поштою.")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/logout-all")
def user_logout_all(request: Request, uid: int, u=Depends(owner_only)):
    t = get_con().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    get_con().execute("UPDATE users SET sess_ver=sess_ver+1 WHERE id=?", (uid,))
    get_con().commit()
    if t:
        log_act(request, u, "користувачі: завершено всі сеанси", t["name"])
    flash(request, "Усі сеанси користувача завершено, увійти доведеться заново")
    if uid == u["id"]:
        request.session.clear()
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse("/users", status_code=303)


def _account_page(request, u, error="", status=200):
    c = get_con()
    last = c.execute("SELECT at, ip FROM activity WHERE user_id=? AND action LIKE '%змінено власний пароль%' ORDER BY id DESC LIMIT 1", (u["id"],)).fetchone()
    resp = render(request, "account.html", u, error=error, pw_changed=last, ROLE=ROLES.get(u["role"], u["role"]))
    resp.status_code = status
    return resp


@app.get("/account", response_class=HTMLResponse)
@app.get("/password", response_class=HTMLResponse)
def account_page(request: Request, u=Depends(current_user)):
    return _account_page(request, u)


@app.post("/account/password")
@app.post("/password")
def change_password(request: Request, old: str = Form(...), new: str = Form(...), new2: str = Form(""),
                    others: str = Form(""), u=Depends(current_user)):
    err = ""
    if not verify_password(old, u["pw_hash"]):
        err = "Поточний пароль введено невірно."
    elif len(new) < 8:
        err = "Новий пароль закороткий: потрібно щонайменше 8 символів."
    elif new == old:
        err = "Новий пароль збігається зі старим. Придумайте інший."
    elif new2 and new != new2:
        err = "Новий пароль і його повторення не збігаються."
    elif len(set(new)) < 4 or new.lower() in (u["email"] or "").lower():
        err = "Пароль надто простий. Додайте різні літери й цифри, не використовуйте email."
    if err:
        log_act(request, u, "невдала спроба змінити пароль", err)
        return _account_page(request, u, err, 400)
    c = get_con()
    with lock():
        c.execute("UPDATE users SET pw_hash=?, must_change=0 WHERE id=?", (hash_password(new), u["id"]))
        if others:                                   # sign out every other device, keep this one
            c.execute("UPDATE users SET sess_ver=sess_ver+1 WHERE id=?", (u["id"],))
            request.session["ver"] = c.execute("SELECT sess_ver FROM users WHERE id=?", (u["id"],)).fetchone()[0]
        c.commit()
    log_act(request, u, "змінено власний пароль", "інші пристрої вимкнено" if others else "")
    flash(request, "Готово: пароль змінено. Його можна змінити знову будь-коли." + (" На інших пристроях потрібно буде увійти заново." if others else ""))
    return RedirectResponse("/" if u["must_change"] else "/account", status_code=303)


# ---------- activity log (owner) ----------
def _tx_diff(before: dict, after: dict, accn: dict, catn: dict) -> str:
    names = {"amount": "сума", "occurred_at": "дата", "description": "опис", "counterparty": "контрагент", "category_id": "категорія",
             "account_id": "рахунок", "to_account_id": "на рахунок", "kind": "тип", "deleted_at": "видалено"}
    out = []
    for k, label in names.items():
        b, a = before.get(k), after.get(k)
        if b == a:
            continue
        f = (lambda v: money(v) if v is not None else "—") if k == "amount" else \
            (lambda v: catn.get(v, "—")) if k == "category_id" else \
            (lambda v: accn.get(v, "—")) if k in ("account_id", "to_account_id") else \
            (lambda v: KINDS.get(v, v)) if k == "kind" else (lambda v: (str(v)[:40] if v else "—"))
        out.append(f"{label}: {f(b)} → {f(a)}")
    return "; ".join(out)


@app.get("/activity", response_class=HTMLResponse)
def activity_page(request: Request, u=Depends(owner_only)):
    import json as _json
    c = get_con()
    q = request.query_params
    today = datetime.now(config.KYIV).date()
    d_from = q.get("date_from") or (today - timedelta(days=7)).isoformat()
    d_to = q.get("date_to") or today.isoformat()
    who = int(q["user"]) if (q.get("user") or "").isdigit() else None
    kind = q.get("kind") or ""
    accn = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM accounts")}
    catn = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM categories")}
    lo, hi = d_from + "T00:00:00", d_to + "T23:59:59"
    events = []
    if kind in ("", "tx"):
        sql = ("SELECT a.*, COALESCE(u.name,'система') uname, t.description tdesc, t.amount tamount, t.account_id tacc, t.kind tkind "
               "FROM audit a LEFT JOIN users u ON u.id=a.user_id LEFT JOIN transactions t ON t.id=a.tx_id WHERE a.at BETWEEN ? AND ?")
        args = [lo, hi]
        if who:
            sql += " AND a.user_id=?"; args.append(who)
        else:
            sql += " AND a.user_id IS NOT NULL"      # imports by the system (bank/Alteg) are not user actions
        for r in c.execute(sql + " ORDER BY a.id DESC LIMIT 2000", args):
            ac = {"create": "додав операцію", "update": "змінив операцію", "delete": "видалив операцію", "restore": "відновив операцію"}.get(r["action"], r["action"])
            det = f"{KINDS.get(r['tkind'], '')} {money(r['tamount'])} · {accn.get(r['tacc'], '')} · {(r['tdesc'] or '')[:50]}"
            if r["action"] == "update":
                try:
                    det += " | " + _tx_diff(_json.loads(r["before_json"] or "{}"), _json.loads(r["after_json"] or "{}"), accn, catn)
                except ValueError:
                    pass
            if r["note"]:
                det += " | " + r["note"]
            events.append(dict(at=r["at"], who=r["uname"], action=ac, details=det, ip="", kind="tx", link=f"/transactions/{r['tx_id']}"))
    if kind in ("", "settings", "login"):
        sql = "SELECT * FROM activity WHERE at BETWEEN ? AND ?"
        args = [lo, hi]
        if who:
            sql += " AND user_id=?"; args.append(who)
        if kind == "login":
            sql += " AND (action LIKE 'вхід%' OR action='вихід')"
        elif kind == "settings":
            sql += " AND action NOT LIKE 'вхід%' AND action!='вихід'"
        for r in c.execute(sql + " ORDER BY id DESC LIMIT 2000", args):
            events.append(dict(at=r["at"], who=r["user_name"] or "—", action=r["action"], details=r["details"], ip=r["ip"],
                               kind="login" if r["action"].startswith("вхід") or r["action"] == "вихід" else "settings", link=""))
    events.sort(key=lambda e: e["at"], reverse=True)
    users = c.execute("SELECT id,name FROM users ORDER BY name").fetchall()
    return render(request, "activity.html", u, events=events[:500], users=users, d_from=d_from, d_to=d_to, who=who, kind=kind, total=len(events))


# ---------- JSON API (session or X-API-Token) ----------
@app.get("/api/balances")
def api_balances(_=Depends(api_user)):
    return {**reports.balances(get_con()), **sync.credit_summary(get_con())}


@app.get("/api/cash")
def api_cash(request: Request, _=Depends(api_user)):
    a, b, _p = _cash_period(request)
    r = reports.daily_cash(get_con(), a, b)
    return JSONResponse({**r, "days": [{k: (v / 100 if k != "date" else v) for k, v in d.items()} for d in r["days"]],
                         "totals": {k: v / 100 for k, v in r["totals"].items()}})


@app.get("/api/report")
def api_report(request: Request, _=Depends(api_user)):
    a, b, _p = _period(request)
    acc = int(request.query_params.get("account") or 0) or None
    r = reports.build(get_con(), a, b, acc)
    r["transactions"] = [dict(kind=t["kind"], at=t["occurred_at"], account=t["acc"], to=t["acc2"],
                              category=t["cat"], amount=t["amount"] / 100, counterparty=t["counterparty"],
                              description=t["description"], source=t["source"])
                         for t in r["transactions"]] if request.query_params.get("details") else []
    return JSONResponse(r)


# ---------- control centre ----------
@app.get("/control", response_class=HTMLResponse)
def control_page(request: Request, u=Depends(need_analytics)):
    c = get_con()
    st = request.query_params.get("status", "open")
    kind = request.query_params.get("kind", "")
    if st not in ("open", "ignored", "resolved", "fixed"):
        st = "open"
    with lock():
        control.run(c)
    rows = c.execute("SELECT * FROM findings WHERE status=?" + (" AND kind=?" if kind in control.KINDS else "") +
                     " ORDER BY CASE sev WHEN 'high' THEN 0 WHEN 'mid' THEN 1 ELSE 2 END, last_seen DESC, id DESC",
                     (st, kind) if kind in control.KINDS else (st,)).fetchall()
    counts = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) n FROM findings GROUP BY status")}
    kinds = {r["kind"]: r["n"] for r in c.execute("SELECT kind, COUNT(*) n FROM findings WHERE status='open' GROUP BY kind")}
    return render(request, "control.html", u, rows=rows, st=st, kind=kind, counts=counts, kinds=kinds, mon=monitor.last(c),
                  KINDS_C=control.KINDS, SEV=control.SEV)


@app.post("/control/{fid}")
def control_decide(request: Request, fid: int, action: str = Form(...), note: str = Form(""), u=Depends(need_analytics)):
    c = get_con()
    f = c.execute("SELECT * FROM findings WHERE id=?", (fid,)).fetchone()
    if not f or action not in ("ignored", "resolved", "open"):
        raise HTTPException(404)
    with lock():
        if action == "open":
            c.execute("UPDATE findings SET status='open', decided_at=NULL, decided_by='', note='' WHERE id=?", (fid,))
        else:
            c.execute("UPDATE findings SET status=?, decided_at=?, decided_by=?, note=? WHERE id=?",
                      (action, now_local(), u["name"], note.strip()[:300], fid))
        c.commit()
    log_act(request, u, "Контроль: " + {"ignored": "дозволено", "resolved": "вирішено", "open": "повернуто"}[action], f["title"])
    return RedirectResponse(request.headers.get("referer") or "/control", status_code=303)


# ---------- payroll accrual run ("Нарахування ЗП") ----------
def pay_edit(u=Depends(current_user)):
    if u["role"] not in ("owner", "accountant", "director"):
        raise HTTPException(403, "Нарахування ЗП доступне власнику, директору та бухгалтеру")
    return u


def _pay_month(request) -> str:
    q = request.query_params.get("month") or ""
    return q if re.fullmatch(r"\d{4}-\d{2}", q) else payrun.default_month()


@app.get("/payrun", response_class=HTMLResponse)
def payrun_page(request: Request, u=Depends(need_analytics)):
    c = get_con()
    ym = _pay_month(request)
    people = payrun.roster(c)
    inputs = payrun.load_inputs(c, ym)
    alteg = payrun.alteg_month(c, ym)
    adv = payrun.cash_advances(c, ym, people)
    marks = payrun.visit_effects(c, ym, people)
    sellers = payrun.seller_sales(c, ym, people)
    preview = []
    for p in people:
        st = [v for v in alteg["staff"].values() if payrun.match_name(v["name"], [p])]
        preview.append(dict(p=p, key=f"{p['name']}|{p['section']}", cash=sum(v["svc"] for v in st) / 100 + marks["per"].get(p["name"], 0), goods=(sellers.get(p["name"], 0.0) if sellers is not None else sum(v["goods"] for v in st) / 100),
                            adv=adv["per"].get(p["name"], 0) / 100 if p["section"] == payrun._primary_section(people, p["name"]) else 0,
                            adj=(inputs["adj"].get(f"{p['name']}|{p['section']}", {}) if inputs else {})))
    today = datetime.now(config.KYIV).date()
    months = []
    m = today.replace(day=1)
    for _ in range(5):
        m = (m - timedelta(days=1)).replace(day=1)
        months.append(m.strftime("%Y-%m"))
    return render(request, "payrun.html", u, ym=ym, ym_label=payrun.month_label(ym), months=months, labels={x: payrun.month_label(x) for x in months},
                  inputs=inputs, preview=preview, runs=payrun.list_runs(c), link=get_setting(c, "payrun_f1_url", ""),
                  can_edit=u["role"] in ("owner", "accountant", "director"), sheet_has=bool(c.execute("SELECT 1 FROM payroll WHERE month=?", (ym,)).fetchone()),
                  adv=adv, marks=marks, visits_at=(c.execute("SELECT MAX(fetched_at) FROM alteg_visits WHERE day LIKE ?", (ym + "%",)).fetchone()[0]),
                  alteg_days=len(alteg["days"]), unmatched=[s_ for k, s_ in alteg["staff"].items() if k != "none" and not payrun.match_name(s_["name"], people)
                                                                    and not payrun.norm(s_["role"]).startswith("корпоративна") and (s_["svc"] or s_["goods"])],
                  SECTIONS=payrun.SECTIONS, KIND_LABEL=payrun.KIND_LABEL, labelf=payrun.month_label)


def _f1_summary(rows):
    return dict(n=len(rows), adv=sum(r.get("adv_card", 0) for r in rows), sal=sum(r.get("sal_card", 0) for r in rows),
                vac=sum(r.get("vacation", 0) for r in rows), sick=sum(r.get("sick", 0) for r in rows))


@app.post("/payrun/upload")
async def payrun_upload(request: Request, month: str = Form(...), file: UploadFile = File(...), u=Depends(pay_edit)):
    data = await file.read()
    if len(data) > 12_000_000 or data[:2] != b"PK":
        flash(request, "Потрібен файл Excel (.xlsx) розміром до 12 МБ")
        return RedirectResponse(f"/payrun?month={month}", status_code=303)
    try:
        rows, info = payrun.parse_f1_ex(data, month)
    except Exception:
        log.exception("f1 parse failed")
        rows, info = [], {}
    if not rows:
        flash(request, "У файлі не знайдено таблицю виплат: потрібні колонка з прізвищем та колонки «Аванс», «ЗП Ф-1», «Відпускні», «Лікарняні»")
        return RedirectResponse(f"/payrun?month={month}", status_code=303)
    with lock():
        payrun.save_f1(get_con(), month, rows, "file", file.filename or "файл", u["name"])
        get_con().execute("INSERT INTO pay_files(ym,name,data,at) VALUES(?,?,?,?) ON CONFLICT(ym) DO UPDATE SET name=excluded.name, data=excluded.data, at=excluded.at",
                          (month, file.filename or "", data, now_local()))
        get_con().commit()
    log_act(request, u, "нарахування ЗП: завантажено файл Ф-1", f"{month}: {file.filename}, {len(rows)} рядків")
    sm = _f1_summary(rows)
    warn = f" Увага: у файлі не знайдено колонки: {', '.join(info['missing'])} (аркуш «{info['sheet']}»). Перевірте файл, при потребі завантажте інший." if info.get("missing") else ""
    flash(request, f"Файл прийнято: {sm['n']} працівників, аванс {money(round(sm['adv'] * 100))}, ЗП Ф-1 {money(round(sm['sal'] * 100))}." + warn)
    return RedirectResponse(f"/payrun?month={month}", status_code=303)


def _link_import(request, c, month, url, u):
    try:
        rows = payrun.parse_f1(payrun.fetch_link(url), month)
    except payrun.PayrunError as e:
        flash(request, str(e))
        return False
    except Exception:
        log.exception("f1 link failed")
        flash(request, "Не вдалось прочитати таблицю за посиланням")
        return False
    if not rows:
        flash(request, f"У таблиці не знайдено виплат за {payrun.month_label(month)}: потрібен аркуш цього місяця з колонками «Аванс», «ЗП Ф-1», «Відпускні», «Лікарняні»")
        return False
    with lock():
        payrun.save_f1(c, month, rows, "link", "Google Диск", u["name"])
    sm = _f1_summary(rows)
    flash(request, f"Таблицю з Google Диска прочитано: {sm['n']} працівників, аванс {money(round(sm['adv'] * 100))}, ЗП Ф-1 {money(round(sm['sal'] * 100))}.")
    return True


@app.post("/payrun/link")
def payrun_link(request: Request, month: str = Form(...), url: str = Form(...), u=Depends(pay_edit)):
    c = get_con()
    set_setting(c, "payrun_f1_url", url.strip())
    c.commit()
    log_act(request, u, "нарахування ЗП: збережено посилання на Google Диск", url.strip()[:120])
    _link_import(request, c, month, url, u)
    return RedirectResponse(f"/payrun?month={month}", status_code=303)


@app.post("/payrun/refresh")
def payrun_refresh(request: Request, month: str = Form(...), u=Depends(pay_edit)):
    c = get_con()
    url = get_setting(c, "payrun_f1_url", "")
    if not url:
        flash(request, "Посилання ще не збережено")
    else:
        _link_import(request, c, month, url, u)
    return RedirectResponse(f"/payrun?month={month}", status_code=303)


@app.post("/payrun/visits")
def payrun_visits(request: Request, month: str = Form(...), u=Depends(pay_edit)):
    """Comments, loyalty and goods sales of the month; the goods part walks through all storage movements, so it runs in the background."""
    import threading

    def job():
        try:
            with lock():
                payrun.sync_visits(get_con(), month)
                payrun.sync_goods(get_con(), month)
        except Exception:
            log.exception("payrun visits refresh failed")
    threading.Thread(target=job, daemon=True).start()
    log_act(request, u, "нарахування ЗП: оновлення коментарів і продажів з Alteg", month)
    flash(request, "Оновлення з Alteg запущено (коментарі, лояльність, продажі товару). Оновіть сторінку приблизно за 1–2 хвилини.")
    return RedirectResponse(f"/payrun?month={month}", status_code=303)


@app.post("/payrun/import-sheet")
def payrun_import_sheet(request: Request, month: str = Form(...), u=Depends(pay_edit)):
    try:
        with lock():
            n = payrun.import_from_sheet_table(get_con(), month, u["name"])
        flash(request, f"Дані взято із зарплатної таблиці Google: {n} рядків")
        log_act(request, u, "нарахування ЗП: дані з зарплатної таблиці", month)
    except payrun.PayrunError as e:
        flash(request, str(e))
    return RedirectResponse(f"/payrun?month={month}", status_code=303)


@app.post("/payrun/admins")
async def payrun_admins(request: Request, u=Depends(pay_edit)):
    """Hours, shifts and personal retail of the administrators: a small form of their own, the other extra data stays untouched."""
    form = await request.form()
    month = form.get("month", "")
    c = get_con()
    inp = payrun.load_inputs(c, month)
    if not inp:
        flash(request, "Спочатку завантажте дані від бухгалтера")
        return RedirectResponse(f"/payrun?month={month}", status_code=303)
    adj = inp["adj"]
    for p in payrun.roster(c):
        if p["kind"] != "admin":
            continue
        key = f"{p['name']}|{p['section']}"
        d = dict(adj.get(key) or {})
        for fld in ("hours", "shifts", "retail"):
            v = str(form.get(f"{p['id']}_{fld}", "")).strip()
            if v == "":
                d.pop(fld, None)
                continue
            try:
                d[fld] = float(v.replace(" ", "").replace(",", "."))
            except ValueError:
                flash(request, f"Некоректне число для {p['name']}")
                return RedirectResponse(f"/payrun?month={month}", status_code=303)
        if d:
            adj[key] = d
        else:
            adj.pop(key, None)
    with lock():
        payrun.save_adj(c, month, adj)
    log_act(request, u, "нарахування ЗП: години адміністраторів", month)
    flash(request, "Години й зміни адміністраторів збережено")
    return RedirectResponse(f"/payrun?month={month}#stepa", status_code=303)


@app.post("/payrun/adjust")
async def payrun_adjust(request: Request, u=Depends(pay_edit)):
    form = await request.form()
    month = form.get("month", "")
    c = get_con()
    old_inp = payrun.load_inputs(c, month)
    old_adj = old_inp["adj"] if old_inp else {}
    adj = {}
    for p in payrun.roster(c):
        d = {}
        for fld in ("hours", "shifts", "retail", "fines", "deduct", "extra", "cash_adj", "inj_cost", "adv_cash", "vacation", "sick"):
            v = str(form.get(f"{p['id']}_{fld}", "")).strip()
            if v != "":
                try:
                    d[fld] = float(v.replace(" ", "").replace(",", "."))
                except ValueError:
                    flash(request, f"Некоректне число у полі «{fld}» для {p['name']}")
                    return RedirectResponse(f"/payrun?month={month}", status_code=303)
        note = str(form.get(f"{p['id']}_fines_note", "")).strip()
        if note:
            d["fines_note"] = note[:200]
        dn = str(form.get(f"{p['id']}_deduct_note", "")).strip()
        if dn:
            d["deduct_note"] = dn[:200]
        cn = str(form.get(f"{p['id']}_cash_adj_note", "")).strip()
        if cn:
            d["cash_adj_note"] = cn[:200]
        if p["kind"] == "admin":                  # entered in the administrators' own form
            for fld in ("hours", "shifts", "retail"):
                if fld in (old_adj.get(f"{p['name']}|{p['section']}") or {}):
                    d[fld] = old_adj[f"{p['name']}|{p['section']}"][fld]
        if d:
            adj[f"{p['name']}|{p['section']}"] = d
    try:
        with lock():
            payrun.save_adj(c, month, adj)
    except payrun.PayrunError as e:
        flash(request, str(e))
        return RedirectResponse(f"/payrun?month={month}", status_code=303)
    log_act(request, u, "нарахування ЗП: збережено додаткові дані", month)
    flash(request, "Додаткові дані збережено")
    return RedirectResponse(f"/payrun?month={month}#step3", status_code=303)


@app.post("/payrun/run")
def payrun_run(request: Request, month: str = Form(...), u=Depends(pay_edit)):
    try:
        with lock():
            rid = payrun.create_run(get_con(), month, u["name"])
    except payrun.PayrunError as e:
        flash(request, str(e))
        return RedirectResponse(f"/payrun?month={month}", status_code=303)
    log_act(request, u, "нарахування ЗП: сформовано звіт", f"{month}, №{rid}")
    return RedirectResponse(f"/payrun/{rid}", status_code=303)


@app.get("/payrun/people", response_class=HTMLResponse)
def payrun_people(request: Request, u=Depends(need_analytics)):
    return render(request, "payrun_people.html", u, people=payrun.roster(get_con(), False), SECTIONS=payrun.SECTIONS, KIND_LABEL=payrun.KIND_LABEL,
                  can_edit=u["role"] in ("owner", "accountant"))


@app.post("/payrun/people")
def payrun_people_save(request: Request, pid: str = Form(""), name: str = Form(...), section: str = Form(...), kind: str = Form(...), pct: str = Form(""),
                       fixed: str = Form("0"), extra: str = Form("0"), rate: str = Form("0"), alias: str = Form(""), note: str = Form(""), active: str = Form("1"),
                       u=Depends(staff_only)):
    def kop(v):
        try:
            return round(float(v.replace(" ", "").replace(",", ".") or 0) * 100)
        except ValueError:
            raise HTTPException(400, "Некоректне число")
    if section not in payrun.SECTIONS or kind not in payrun.KIND_LABEL:
        raise HTTPException(400)
    pc = float(pct.replace(",", ".")) / 100 if pct.strip() else None
    c = get_con()
    with lock():
        if _oi(pid):
            c.execute("UPDATE pay_people SET name=?,section=?,kind=?,pct=?,fixed=?,extra=?,rate=?,alias=?,note=?,active=? WHERE id=?",
                      (name.strip(), section, kind, pc, kop(fixed), kop(extra), kop(rate), alias.strip().lower(), note.strip(), 0 if active == "0" else 1, _oi(pid)))
        else:
            c.execute("INSERT OR IGNORE INTO pay_people(name,section,kind,pct,fixed,extra,rate,alias,note,active) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (name.strip(), section, kind, pc, kop(fixed), kop(extra), kop(rate), alias.strip().lower(), note.strip(), 0 if active == "0" else 1))
        c.commit()
    log_act(request, u, "нарахування ЗП: змінено список співробітників", name.strip())
    flash(request, "Збережено")
    return RedirectResponse("/payrun/people", status_code=303)


@app.get("/payrun/{rid}", response_class=HTMLResponse)
def payrun_view(request: Request, rid: int, u=Depends(need_analytics)):
    run = payrun.get_run(get_con(), rid)
    if not run:
        raise HTTPException(404)
    return render(request, "payrun_view.html", u, run=run, ym_label=payrun.month_label(run["ym"]), SECTIONS=payrun.SECTIONS,
                  can_edit=u["role"] in ("owner", "accountant", "director"), can_approve=u["role"] == "owner", KIND_LABEL=payrun.KIND_LABEL)


@app.post("/payrun/{rid}/delete")
def payrun_delete(request: Request, rid: int, u=Depends(owner_only)):
    """Owner only. An old (not the newest) version can always be deleted, even approved; the newest approved version stays
    (it is the payment basis; withdraw the approval first). Every deletion is logged."""
    c = get_con()
    run = payrun.get_run(c, rid)
    if not run:
        raise HTTPException(404)
    latest = c.execute("SELECT MAX(version) FROM pay_runs WHERE ym=?", (run["ym"],)).fetchone()[0]
    if run["approved_by"] and run["version"] == latest:
        flash(request, "Це остання затверджена версія: спершу зніміть затвердження (у самому звіті), потім видаляйте.")
        return RedirectResponse(f"/payrun?month={run['ym']}", status_code=303)
    with lock():
        c.execute("DELETE FROM pay_runs WHERE id=?", (rid,))
        c.commit()
    log_act(request, u, "нарахування ЗП: видалено звіт", f"{run['ym']}, версія {run['version']}, витрата {run['total_cost'] / 100:,.2f} ₴, сформував {run['created_by']}" + (f", було затверджено: {run['approved_by']}" if run["approved_by"] else ""))
    flash(request, f"Видалено: {payrun.month_label(run['ym'])}, версія {run['version']}")
    return RedirectResponse(f"/payrun?month={run['ym']}", status_code=303)


@app.post("/payrun/cleanup")
def payrun_cleanup(request: Request, month: str = Form(...), u=Depends(owner_only)):
    """Deletes every old version of the month (approved or not); only the newest one stays."""
    c = get_con()
    latest = c.execute("SELECT MAX(version) FROM pay_runs WHERE ym=?", (month,)).fetchone()[0]
    rows = c.execute("SELECT id, version FROM pay_runs WHERE ym=? AND version<?", (month, latest or 0)).fetchall()
    with lock():
        for r in rows:
            c.execute("DELETE FROM pay_runs WHERE id=?", (r["id"],))
        c.commit()
    if rows:
        log_act(request, u, "нарахування ЗП: очищено старі звіти", f"{month}: видалено версій {len(rows)} ({', '.join('v' + str(r['version']) for r in rows)})")
    flash(request, f"Видалено старих версій: {len(rows)}. Лишилась остання версія." if rows else "Старих версій немає.")
    return RedirectResponse(f"/payrun?month={month}", status_code=303)


@app.post("/payrun/{rid}/unapprove")
def payrun_unapprove(request: Request, rid: int, u=Depends(owner_only)):
    c = get_con()
    run = payrun.get_run(c, rid)
    if not run:
        raise HTTPException(404)
    c.execute("UPDATE pay_runs SET approved_by='', approved_at='' WHERE id=?", (rid,))
    c.commit()
    log_act(request, u, "нарахування ЗП: знято затвердження", f"{run['ym']}, версія {run['version']} (було: {run['approved_by']}, {run['approved_at']})")
    flash(request, "Затвердження знято. Тепер цей звіт можна видалити або замінити новою версією.")
    return RedirectResponse(f"/payrun/{rid}", status_code=303)


@app.post("/payrun/{rid}/approve")
def payrun_approve(request: Request, rid: int, u=Depends(owner_only)):
    c = get_con()
    run = payrun.get_run(c, rid)
    if not run:
        raise HTTPException(404)
    latest = c.execute("SELECT MAX(version) FROM pay_runs WHERE ym=?", (run["ym"],)).fetchone()[0]
    if run["version"] != latest:
        flash(request, "Це не остання версія нарахування. Затверджувати можна лише останню.")
        return RedirectResponse(f"/payrun/{rid}", status_code=303)
    c.execute("UPDATE pay_runs SET approved_by=?, approved_at=? WHERE id=?", (u["name"], now_local(), rid))
    c.commit()
    log_act(request, u, "нарахування ЗП: затверджено до виплати", f"{run['ym']}, версія {run['version']}")
    flash(request, f"Нарахування за {payrun.month_label(run['ym'])} затверджено до виплати")
    return RedirectResponse(f"/payrun/{rid}", status_code=303)


@app.get("/payrun/{rid}/xlsx")
def payrun_xlsx(request: Request, rid: int, u=Depends(need_analytics)):
    run = payrun.get_run(get_con(), rid)
    if not run:
        raise HTTPException(404)
    log_act(request, u, "нарахування ЗП: експорт Excel", f"{run['ym']}, версія {run['version']}")
    return Response(payrun.export_xlsx(run), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="zarplata-{run["ym"]}-v{run["version"]}.xlsx"'})
