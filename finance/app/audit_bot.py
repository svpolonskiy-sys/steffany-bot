"""Evening audit (20:30 Kyiv) -> Telegram bot.

Looks at everything that happened in the salon during the day and sends a short message with what needs a human look:
duplicated payments, unusual payments (new payee, amount far above the category's norm), payments without a category or
purpose, and procedures whose material cost (write-offs in Alteg) is abnormally high. A clean day gives one line.

The bot token and chat id live in `settings` (token encrypted), so nothing secret is in code or git."""
import difflib
import logging
import re
import statistics
from collections import defaultdict
from datetime import datetime, timedelta

import requests

from . import alteg, config
from .db import account_balances, get_setting, lock, now_local, set_setting
from .security import decrypt, encrypt

log = logging.getLogger("audit")
TG_API = "https://api.telegram.org"
CLEAN = "сьогодні без зауважень"
MAX_LINES = 30
BIG = 300_000                     # kopecks: payments from 3 000 грн are checked for "new payee" / "far above the norm"
SKIP_CATEGORIES = ("Зарплата", "Податки", "Виведення грошей з бізнесу", "Відпускні")
HISTORY_DAYS = 60                 # window of the cost baseline
MIN_SERVICE_SAMPLES = 6
MIN_GOOD_SAMPLES = 8


def uah(kop) -> str:
    return f"{round(kop / 100):,}".replace(",", " ") + " ₴"


def money(v) -> str:
    return f"{round(float(v)):,}".replace(",", " ") + " ₴"


def _norm(s: str) -> str:
    return re.sub(r"\W+", " ", (s or "").lower()).strip()


# ---------------------------------------------------------------- settings
def configure(con, token: str, chat_id: str):
    set_setting(con, "audit_tg_token", encrypt(token.strip()))
    set_setting(con, "audit_tg_chat", str(chat_id).strip())


def credentials(con):
    return decrypt(get_setting(con, "audit_tg_token", "")), get_setting(con, "audit_tg_chat", "")


def configured(con) -> bool:
    t, c = credentials(con)
    return bool(t and c)


# ---------------------------------------------------------------- telegram
def send(token: str, chat_id: str, text: str, session=requests):
    """Plain text, split below Telegram's 4096 limit on line boundaries."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800 and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    for ch in chunks:
        r = session.post(f"{TG_API}/bot{token}/sendMessage", json={"chat_id": chat_id, "text": ch.rstrip(), "disable_web_page_preview": True}, timeout=30)
        d = r.json()
        if not d.get("ok"):
            raise RuntimeError(f"Telegram: {d.get('description')}")


# ---------------------------------------------------------------- payments
# ---------------------------------------------------------------- self-investigation: explain a case before reporting it
def _notes(con, tx_id) -> str:
    return " ".join((r["note"] or "") for r in con.execute("SELECT note FROM audit WHERE tx_id=?", (tx_id,)))


def _split_part(con, ids) -> bool:
    """A payment that was split in two («Розділено на … / Частина платежу №…») is not a duplicate."""
    return any(re.search(r"Частина платежу|Розділено", _notes(con, i)) for i in ids)


def _known_payee(con, cp: str, category_id, day: str) -> bool:
    """A payee with a new spelling is not new when the same name already appears in this category's history."""
    if any(k in _norm(cp) for k in KNOWN_PAYEES):
        return True
    words = [w for w in _norm(cp).split() if len(w) >= 5]
    if not words:
        return False
    hist = " ".join(_norm((r["counterparty"] or "") + " " + (r["description"] or "")) for r in con.execute(
        "SELECT counterparty, description FROM transactions WHERE deleted_at IS NULL AND category_id=? AND substr(occurred_at,1,10)<? ORDER BY id DESC LIMIT 400", (category_id, day))).split()
    return any(difflib.SequenceMatcher(None, w, h).ratio() >= 0.8 for w in words for h in set(hist) if len(h) >= 5)


KNOWN_PAYEES = ("алтедж", "alteg")        # the salon CRM supplier: its payments are expected
EXPECT = (("орендн", "Оренда"), ("комунальн", "Комунальні"), ("єдиний податок", "Податки"), ("єсв", "Податки"), ("пдфо", "Податки"), ("військовий збір", "Податки"))

def tx_findings(con, day: str) -> list[str]:
    rows = con.execute(
        "SELECT t.*, a.name an, c.name cn, COALESCE(c.exclude,0) cex FROM transactions t JOIN accounts a ON a.id=t.account_id "
        "LEFT JOIN categories c ON c.id=t.category_id WHERE t.deleted_at IS NULL AND substr(t.occurred_at,1,10)=? ORDER BY t.occurred_at", (day,)).fetchall()
    out = []
    # 1) duplicates: same account, kind, amount, payee and text (today or in the previous two days)
    since = (datetime.fromisoformat(day) - timedelta(days=2)).strftime("%Y-%m-%d")
    seen = defaultdict(list)
    for t in con.execute(
            "SELECT id, account_id, kind, amount, occurred_at, counterparty, description FROM transactions WHERE deleted_at IS NULL "
            "AND kind='expense' AND substr(occurred_at,1,10) BETWEEN ? AND ? AND amount>=5000", (since, day)):
        if "еквайринг" in (t["counterparty"] or "").lower():
            continue
        seen[(t["account_id"], t["kind"], t["amount"], _norm(t["counterparty"]), _norm(t["description"])[:40])].append(t)
    names = {r["id"]: r["name"] for r in con.execute("SELECT id,name FROM accounts")}
    for k, lst in seen.items():
        if len(lst) >= 2 and any(x["occurred_at"][:10] == day for x in lst):
            if _split_part(con, [x["id"] for x in lst]):             # explained: one payment split into parts
                continue
            when = " і ".join(x["occurred_at"][5:16].replace("T", " ") for x in lst[:3])
            out.append(f"🔁 Дубль ×{len(lst)}: {when} · {names.get(k[0], '?')} · {uah(k[2])} · «{(lst[0]['description'] or lst[0]['counterparty'] or '—')[:50]}»")
    for t in rows:
        if t["kind"] == "transfer" or t["cex"]:
            continue
        if t["kind"] == "income" and (t["source"] == "alteg" or "еквайринг" in (t["counterparty"] or "").lower()):
            continue                                              # daily takings are checked by Alteg itself
        time = t["occurred_at"][11:16]
        what = (t["description"] or "").strip() or (t["counterparty"] or "").strip()
        sign = "−" if t["kind"] == "expense" else "+"
        # 2) no category / no purpose
        if t["category_id"] is None:
            out.append(f"❓ Без категорії: {time} · {t['an']} · {sign}{uah(t['amount'])} · «{what[:60] or '—'}»")
            continue
        if len((t["description"] or "").strip()) < 4 and not (t["counterparty"] or "").strip() and t["amount"] >= 10_000:
            out.append(f"❓ Без призначення: {time} · {t['an']} · {sign}{uah(t['amount'])} · {t['cn']}")
            continue
        if t["cn"] == "Інші витрати" and len((t["description"] or "").strip()) < 10 and t["amount"] >= 50_000:
            out.append(f"❓ Нечітке призначення: {time} · {t['an']} · −{uah(t['amount'])} · «{what[:40] or '—'}»")
            continue
        # 2a) «вітрина» together with «в роботу»: one payment for two purposes - must be split by the manager/administrator
        dlow = (t["description"] or "").lower()
        if t["kind"] == "expense" and "вітрин" in dlow and re.search(r"в\s?роботу|матеріал|матерал", dlow):
            out.append(f"✂️ Треба розділити витрату (вітрина + матеріал в роботу): {time} · {t['an']} · −{uah(t['amount'])} · «{what[:60]}» · розділити на «Товар на вітрину» і «Матеріал в роботу»")
        # 2b) illogical: category contradicts the purpose text
        low = ((t["description"] or "") + " " + (t["counterparty"] or "")).lower()
        if t["kind"] == "expense" and t["amount"] >= 100_000:
            for word, cat in EXPECT:
                if word in low and t["cn"] != cat:
                    out.append(f"🤔 Категорія не збігається з призначенням: {time} · {t['an']} · −{uah(t['amount'])} · {t['cn']} замість «{cat}» · «{what[:50]}»")
                    break
        # 2c) night cash expense entered by hand
        if t["kind"] == "expense" and t["amount"] >= 50_000 and t["source"] == "manual" and t["an"] and not (7 <= int(time[:2]) < 22) \
                and con.execute("SELECT kind FROM accounts WHERE id=?", (t["account_id"],)).fetchone()["kind"] == "cash":
            out.append(f"🌙 Нічна касова витрата: {time} · {t['an']} · −{uah(t['amount'])} · «{what[:50] or '—'}»")
        # 3) unusual: only for expenses from 3 000 грн, not for payroll/taxes/draws
        if t["kind"] != "expense" or t["amount"] < BIG or t["cn"] in SKIP_CATEGORIES:
            continue
        cp = (t["counterparty"] or "").strip()
        if cp and not con.execute("SELECT 1 FROM transactions WHERE deleted_at IS NULL AND counterparty=? AND substr(occurred_at,1,10)<? LIMIT 1", (cp, day)).fetchone():
            if _known_payee(con, cp, t["category_id"], day):              # explained: same payee, different spelling
                continue
            out.append(f"🆕 Новий отримувач: {time} · {t['an']} · −{uah(t['amount'])} · {cp[:35]} · {t['cn']}")
            continue
        prev = [r["amount"] for r in con.execute(
            "SELECT amount FROM transactions WHERE deleted_at IS NULL AND kind='expense' AND category_id=? AND substr(occurred_at,1,10)<?", (t["category_id"], day))]
        if len(prev) >= 5 and t["amount"] > 3 * max(prev):
            out.append(f"📈 Незвично велика сума: {time} · {t['an']} · −{uah(t['amount'])} · {t['cn']} (раніше макс. {uah(max(prev))})")
    out += _logic_findings(con, day, names)
    return out


def _logic_findings(con, day: str, names: dict) -> list[str]:
    """Illogical records: future dates, transfers to the same account, negative balances on non-credit accounts."""
    out = []
    end = (datetime.fromisoformat(day) + timedelta(days=1)).strftime("%Y-%m-%d")
    for t in con.execute("SELECT * FROM transactions WHERE deleted_at IS NULL AND created_at>=? AND substr(created_at,1,10)<? AND substr(occurred_at,1,10)>?",
                         (day, end, day)):
        out.append(f"🕒 Операція з майбутньою датою {t['occurred_at'][:10]}: {names.get(t['account_id'], '?')} · {uah(t['amount'])} · «{(t['description'] or t['counterparty'] or '—')[:40]}»")
    for t in con.execute("SELECT * FROM transactions WHERE deleted_at IS NULL AND kind='transfer' AND substr(occurred_at,1,10)=? "
                         "AND (to_account_id IS NULL OR to_account_id=account_id)", (day,)):
        out.append(f"🔀 Некоректний переказ: {t['occurred_at'][11:16]} · {names.get(t['account_id'], '?')} · {uah(t['amount'])} (без/той самий рахунок призначення)")
    bal = account_balances(con)
    for a in con.execute("SELECT id, name, kind FROM accounts WHERE active=1 AND kind!='credit'"):
        if bal.get(a["id"], 0) < 0:
            out.append(f"➖ Від'ємний залишок: {a['name']} · {uah(bal[a['id']])}")
    return out


# ---------------------------------------------------------------- procedure costs (Alteg write-offs)
def _login(client):
    if not client.user_token:
        client.login()


def fetch_storage(client, start: str, end: str) -> list[dict]:
    _login(client)
    out, page = [], 1
    while True:
        d = client._call(client.s.get, f"{alteg.API}/storages/transactions/{config.ALTEG_LOCATION}", headers=client._h(), timeout=60,
                         params={"start_date": start, "end_date": end, "count": 200, "page": page}).json()
        if not d.get("success"):
            raise alteg.AltegError(f"Alteg (склад): {d.get('meta', {}).get('message')}")
        rows = d.get("data") or []
        out += [t for t in rows if t.get("type_id") in (2, 4)]
        if len(rows) < 200 or page > 300:
            return out
        page += 1


def fetch_records(client, day: str) -> dict:
    _login(client)
    def slim(r):
        st = r.get("staff") or {}
        return {"id": r.get("id"), "date": r.get("date") or "", "deleted": r.get("deleted"), "staff": st.get("name") or "",
                "sv": {x.get("id"): (x.get("title") or "", x.get("first_cost") or x.get("cost_to_pay") or 0) for x in r.get("services") or []}}
    rows = alteg._paged(client, f"/records/{config.ALTEG_LOCATION}", slim=slim, start_date=day, end_date=day)
    return {r["id"]: r for r in rows if not r["deleted"] and r["date"][:10] == day}


def _store(con, rows: list[dict]):
    """Remember each write-off row (type 2) so the baseline grows by itself."""
    with lock():
        for t in rows:
            if t.get("type_id") != 2:
                continue
            sv = t.get("service") or {}
            con.execute("INSERT OR REPLACE INTO audit_cost(row_id,day,record_id,service_id,service,good,cost) VALUES(?,?,?,?,?,?,?)",
                        (t["id"], (t.get("create_date") or "")[:10], t.get("record_id") or 0, sv.get("id") or 0, sv.get("title") or "?",
                         (t.get("good") or {}).get("title") or "?", float(t.get("cost") or 0)))
        con.commit()


def _ensure_history(con, day: str, client):
    """First run: pull the last weeks of write-offs once so the baseline exists from day one."""
    have = con.execute("SELECT COUNT(DISTINCT day) n FROM audit_cost WHERE day<?", (day,)).fetchone()["n"]
    if have >= 14 or get_setting(con, "audit_backfill") == "done":
        return
    end = datetime.fromisoformat(day) - timedelta(days=1)
    cur = end - timedelta(days=HISTORY_DAYS - 1)
    while cur <= end:
        chunk_end = min(cur + timedelta(days=4), end)
        _store(con, fetch_storage(client, cur.strftime("%Y-%m-%d"), chunk_end.strftime("%Y-%m-%d")))
        cur = chunk_end + timedelta(days=1)
    set_setting(con, "audit_backfill", "done")


def cost_findings(con, day: str, client) -> list[str]:
    _ensure_history(con, day, client)
    today = fetch_storage(client, day, day)
    _store(con, today)
    recs = fetch_records(client, day)
    lo = (datetime.fromisoformat(day) - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    per_proc = defaultdict(lambda: defaultdict(float))          # service -> record -> total cost (history)
    per_good = defaultdict(list)
    for r in con.execute("SELECT record_id, service, good, cost FROM audit_cost WHERE day>=? AND day<?", (lo, day)):
        per_proc[r["service"]][r["record_id"]] += r["cost"]
        per_good[r["good"]].append(r["cost"])
    tot, top = defaultdict(float), {}
    for t in today:
        if t.get("type_id") != 2:
            continue
        key = (t.get("record_id"), (t.get("service") or {}).get("id"), (t.get("service") or {}).get("title") or "?")
        c = float(t.get("cost") or 0)
        tot[key] += c
        g = (t.get("good") or {}).get("title") or "?"
        if key not in top or c > top[key][1]:
            top[key] = (g, c)
    out = []
    for key, c in sorted(tot.items(), key=lambda x: -x[1]):
        rid, sid, title = key
        rec = recs.get(rid) or {}
        price = float((rec.get("sv", {}).get(sid) or ("", 0))[1] or 0)
        hist = list(per_proc.get(title, {}).values())
        m = statistics.median(hist) if len(hist) >= MIN_SERVICE_SAMPLES else None
        g, gc = top[key]
        gh = per_good.get(g, [])
        gm = statistics.median(gh) if len(gh) >= MIN_GOOD_SAMPLES else None
        if "корпоратив" in title.lower() and c < 1500:               # sold at cost by design
            continue
        reasons = []
        if m is not None and c >= 150 and c >= max(3 * m, m + 250):
            reasons.append(f"звично ≈{money(m)}")
        elif m is None and c >= 500 and price and c / price >= 0.5:
            reasons.append("нова послуга, собівартість ≥50% ціни")
        if price and c >= 300 and c / price >= 0.7 and not reasons:
            reasons.append("собівартість майже дорівнює ціні")
        if gm is not None and gc >= 500 and gc >= 5 * gm:
            reasons.append(f"позиція у {round(gc / max(gm, 0.01))}× більша за звичну")
        if not reasons:
            continue
        when = (rec.get("date") or "")[11:16] or "—"
        out.append(f"🔴 Собівартість: {day[8:10]}.{day[5:7]} {when} · {rec.get('staff') or '—'} · {title[:45]} · {money(c)}"
                   + (f" при ціні {money(price)}" if price else "") + f" ({'; '.join(reasons)}) · {g[:35]} {money(gc)}")
    for t in today:                                             # manual write-offs of goods without a reason
        if t.get("type_id") == 4 and float(t.get("cost") or 0) >= 300 and not (t.get("comment") or "").strip():
            out.append(f"📦 Списання товару без пояснення: {(t.get('create_date') or '')[11:16]} · {(t.get('good') or {}).get('title', '?')[:40]} · "
                       f"{abs(float(t.get('amount') or 0)):g} шт · {money(t.get('cost') or 0)}")
    return out


# ---------------------------------------------------------------- run
def conflict_findings(con, day: str) -> list[str]:
    """Complaints / conflicts with clients noted in the day's visit comments: master, service, reason (the comment)."""
    from . import payrun
    out = []
    for c in payrun.visit_conflicts(con, day[:7], payrun.roster(con)):
        if c["day"] != day:
            continue
        com = " ".join(c["comment"].split())
        pay = f"оплачено {money(c['paid'])} із {money(c['first'])}"
        if c["refused"]:
            out.append(f"🙅 Клієнт відмовився платити: майстер {c['staff']} · {c['services'][:50]} · {pay} · причина: «{com[:160]}»")
        else:
            out.append(f"⚠️ Скарга/конфлікт із клієнтом: майстер {c['staff']} · {c['services'][:50]} · {pay} · причина: «{com[:160]}»")
    return out


def findings(con, day: str, client=None, *, include_conflicts=True) -> tuple[list[str], list[str]]:
    lines, warn = tx_findings(con, day), []
    if include_conflicts:
        lines += conflict_findings(con, day)
    try:
        lines += cost_findings(con, day, client or alteg.AltegClient())
    except Exception as e:                                       # payments are still reported when Alteg is down
        log.exception("audit: cost check failed")
        warn.append(f"⚠️ Собівартості не перевірено: {str(e)[:80]}")
    return lines, warn


def delivery_findings(con, day: str, client=None) -> tuple[list[str], list[str], int, int]:
    financial, warn = findings(con, day, client, include_conflicts=False)
    conflicts = conflict_findings(con, day)
    return conflicts + financial[:MAX_LINES], warn, len(financial) + len(conflicts), max(0, len(financial) - MAX_LINES)


def build(con, day: str, client=None) -> str:
    lines, warn, total, omitted = delivery_findings(con, day, client)
    d = f"{day[8:10]}.{day[5:7]}.{day[:4]}"
    if not lines and not warn:
        return CLEAN
    body = lines + ([f"…і ще {omitted} фінансових зауважень"] if omitted else []) + warn
    return f"🔎 Аудит {d}: зауважень {total}\n" + "\n".join(body)


def run_scheduled(con, now: datetime | None = None) -> bool:
    """Called by the scheduler from 20:30. Marks the day done only after a successful send; gives up after 3 failures."""
    now = now or datetime.now(config.KYIV)
    day = now.strftime("%Y-%m-%d")
    token, chat = credentials(con)
    tries = int(get_setting(con, f"audit_tries_{day}", "0") or 0)
    if tries >= 3:
        set_setting(con, "audit_day", day)
        return False
    set_setting(con, f"audit_tries_{day}", str(tries + 1))
    try:
        from . import sync
        if sync.in_work_window(now):
            sync.sync_all(con)                                   # fresh bank / Alteg data before looking
    except Exception:
        log.exception("audit: pre-sync failed")
    lines, warn, total, omitted = delivery_findings(con, day)
    if not lines and not warn:
        send(token, chat, CLEAN)
    else:
        d = f"{day[8:10]}.{day[5:7]}.{day[:4]}"
        send(token, chat, f"🔎 Аудит {d}: зауважень {total}")
        for ln in lines + warn:
            send_item(con, token, chat, day, ln)
        if omitted:
            send(token, chat, f"…і ще {omitted} фінансових зауважень")
    set_setting(con, "audit_day", day)
    return True


# ---------------------------------------------------------------- «Переслати» button -> administrators' chat
def _api(token: str, method: str, session=requests, **payload) -> dict:
    return session.post(f"{TG_API}/bot{token}/{method}", json=payload, timeout=30).json()


def send_item(con, token, chat, day, text, session=requests):
    """One suspicious case = one message with an inline «Переслати» button."""
    with lock():
        mid = con.execute("INSERT INTO audit_msg(day,text) VALUES(?,?)", (day, text)).lastrowid
        con.commit()
    d = _api(token, "sendMessage", session, chat_id=chat, text=text[:4000], disable_web_page_preview=True,
             reply_markup={"inline_keyboard": [[{"text": "↪️ Переслати", "callback_data": f"fwd:{mid}"}]]})
    if not d.get("ok"):
        raise RuntimeError(f"Telegram: {d.get('description')}")


def poll_buttons(con, session=requests) -> int:
    """Called by the scheduler every minute: handles «Переслати» clicks and detects the administrators' chat when the owner adds the bot to it."""
    token, owner = credentials(con)
    if not token:
        return 0
    off = int(get_setting(con, "audit_tg_offset", "0") or 0)
    d = _api(token, "getUpdates", session, offset=off, timeout=0, allowed_updates=["callback_query", "my_chat_member"])
    n = 0
    for u in d.get("result") or []:
        off = max(off, u["update_id"] + 1)
        mc = u.get("my_chat_member")
        if mc and mc["chat"].get("type") in ("group", "supergroup") and mc["new_chat_member"].get("status") in ("member", "administrator") \
                and str(mc["from"]["id"]) == str(owner):
            set_setting(con, "audit_fwd_chat", str(mc["chat"]["id"]))
            _api(token, "sendMessage", session, chat_id=owner, text=f"✅ Чат адміністраторів «{mc['chat'].get('title', '')}» підключено: кнопка «Переслати» працює.")
        cb = u.get("callback_query")
        if not cb or str(cb["from"]["id"]) != str(owner) or not str(cb.get("data", "")).startswith("fwd:"):
            continue
        suffix = cb["data"][4:]
        if suffix == "done":
            _api(token, "answerCallbackQuery", session, callback_query_id=cb["id"], text="Вже переслано")
            continue
        if not (suffix.isascii() and suffix.isdecimal() and len(suffix) <= 19):
            _api(token, "answerCallbackQuery", session, callback_query_id=cb["id"], text="Повідомлення не знайдено")
            continue
        message_id = int(suffix)
        if not 0 < message_id <= 2**63 - 1:
            _api(token, "answerCallbackQuery", session, callback_query_id=cb["id"], text="Повідомлення не знайдено")
            continue
        row = con.execute("SELECT * FROM audit_msg WHERE id=?", (message_id,)).fetchone()
        target = get_setting(con, "audit_fwd_chat", "")
        if not row:
            note = "Повідомлення не знайдено"
        elif not target:
            note = "Чат адміністраторів не підключено: додайте бота в чат"
        elif row["fwd_at"]:
            note = "Вже переслано"
        else:
            r = _api(token, "sendMessage", session, chat_id=target, text=f"🔎 З вечірнього аудиту {row['day'][8:10]}.{row['day'][5:7]}:\n{row['text']}")
            if r.get("ok"):
                with lock():
                    con.execute("UPDATE audit_msg SET fwd_at=? WHERE id=?", (now_local(), row["id"]))
                    con.commit()
                note = "Переслано ✅"
                m = cb.get("message") or {}
                _api(token, "editMessageReplyMarkup", session, chat_id=m.get("chat", {}).get("id"), message_id=m.get("message_id"),
                     reply_markup={"inline_keyboard": [[{"text": "✅ Переслано", "callback_data": "fwd:done"}]]})
                n += 1
            else:
                note = "Не вдалося переслати: " + str(r.get("description"))[:80]
        _api(token, "answerCallbackQuery", session, callback_query_id=cb["id"], text=note)
    set_setting(con, "audit_tg_offset", str(off))
    return n
