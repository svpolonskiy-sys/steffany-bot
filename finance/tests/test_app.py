import json
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from app import alteg, categorize as cat, config, main, privat, reports, sync
from app.db import account_balances, connect
from app.security import encrypt


@pytest.fixture()
def client():
    main.con = connect(":memory:")
    c = TestClient(main.app, base_url="http://testserver")
    with c:
        pass
    main.bootstrap(main.con)
    r = c.post("/login", data={"email": "owner@x.ua", "password": "ownerpass1"}, follow_redirects=False)
    assert r.status_code == 303
    return c


def accid(name):
    return main.con.execute("SELECT id FROM accounts WHERE name=?", (name,)).fetchone()["id"]


def test_login_required():
    c = TestClient(main.app)
    main.con = connect(":memory:")
    main.bootstrap(main.con)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_manual_tx_balance_and_transfer(client):
    cash, safe = accid("Каса салон"), accid("Сейф")
    client.post("/accounts", data={"id": cash, "name": "Каса салон", "kind": "cash", "source": "alteg",
                                   "opening": "1000", "active": "1"})
    client.post("/transactions/new", data={"kind": "income", "account_id": cash, "amount": "500,50",
                                           "occurred_at": "2026-10-19T10:00", "description": "Послуга"})
    client.post("/transactions/new", data={"kind": "expense", "account_id": cash, "amount": "100",
                                           "occurred_at": "2026-10-19T11:00", "description": "молоко"})
    client.post("/transactions/new", data={"kind": "transfer", "account_id": cash, "to_account_id": safe,
                                           "amount": "300", "occurred_at": "2026-10-19T19:00", "description": "інкасація"})
    b = account_balances(main.con)
    assert b[cash] == 100000 + 50050 - 10000 - 30000 and b[safe] == 30000
    r = client.get("/").text
    assert "1 100,50 ₴" in r or "1 100,50" in r
    exp = main.con.execute("SELECT c.name FROM transactions t JOIN categories c ON c.id=t.category_id WHERE t.description='молоко'").fetchone()
    assert exp["name"] == "Продукти для клієнтів"


def test_edit_delete_keeps_history(client):
    a = accid("Робочі гроші")
    client.post("/transactions/new", data={"kind": "expense", "account_id": a, "amount": "50",
                                           "occurred_at": "2026-10-19T10:00", "description": "кава"})
    tid = main.con.execute("SELECT id FROM transactions").fetchone()["id"]
    client.post(f"/transactions/{tid}", data={"kind": "expense", "account_id": a, "amount": "70",
                                              "occurred_at": "2026-10-19T10:00", "description": "кава", "reason": "виправлення суми"})
    client.post(f"/transactions/{tid}/delete", data={"reason": "внесено помилково"})
    assert account_balances(main.con)[a] == 0
    acts = [r["action"] for r in main.con.execute("SELECT action FROM audit WHERE tx_id=? ORDER BY id", (tid,))]
    assert acts == ["create", "update", "delete"]
    client.post(f"/transactions/{tid}/restore", data={"reason": "видалили помилково"})
    assert account_balances(main.con)[a] == -7000
    assert client.get(f"/transactions/{tid}").status_code == 200


def test_rule_applies_to_existing_auto(client):
    a = accid("ФОП 1")
    cid = cat.get_or_create_category(main.con, "Косметика ТОВ Ромашка", "expense", auto=True)
    from app.db import insert_tx
    insert_tx(main.con, account_id=a, kind="expense", amount=1000, occurred_at="2026-10-01T10:00:00",
              description="Оплата за товар", counterparty="ТОВ Ромашка", category_id=cid, source="privat",
              external_id="p1")
    main.con.commit()
    mat = cat.get_or_create_category(main.con, "Матеріал в роботу", "expense")
    client.post("/rules", data={"pattern": "ромашка", "category_id": mat, "direction": "expense", "apply": "1"})
    assert main.con.execute("SELECT category_id FROM transactions").fetchone()[0] == mat


def test_auto_category_creation():
    con = connect(":memory:")
    cat.seed(con)
    c1 = cat.categorize(con, "expense", "Оплата за послуги", "ТОВ \"Ромашка\"")
    assert con.execute("SELECT name,auto FROM categories WHERE id=?", (c1,)).fetchone()["name"] == "ТОВ Ромашка"
    c2 = cat.categorize(con, "income", "Зарахування торгової виручки по терміналу 123", "")
    assert con.execute("SELECT name FROM categories WHERE id=?", (c2,)).fetchone()["name"] == "Оплата послуг"
    c3 = cat.categorize(con, "income", "Переказ від Іванов", "Іванов Іван")
    assert con.execute("SELECT name FROM categories WHERE id=?", (c3,)).fetchone()["name"] == "Інші доходи"


PRIVAT_TX = [
    {"ID": "1", "TRANTYPE": "C", "SUM": "1500.50", "CCY": "UAH", "OSND": "Зарахування торгової виручки по терміналу 777",
     "AUT_CNTR_NAM": "АТ КБ ПРИВАТБАНК", "DATE_TIME_DAT_OD_TIM_P": "15.09.2026 13:05:00"},
    {"ID": "2", "TRANTYPE": "D", "SUM": "200.00", "CCY": "UAH", "OSND": "Комісія за переказ", "AUT_CNTR_NAM": "",
     "DAT_OD": "16.09.2026", "TIM_P": "10:00"},
    {"ID": "3", "TRANTYPE": "D", "SUM": "5.00", "CCY": "USD", "OSND": "x", "DAT_OD": "16.09.2026", "TIM_P": "10:00"},
]


class FakeResp:
    def __init__(self, data, code=200):
        self.content = json.dumps(data, ensure_ascii=False).encode()
        self.status_code = code


class FakePrivat:
    def get(self, url, **kw):
        if url.endswith("/balance"):
            return FakeResp({"status": "SUCCESS", "balances": [{"acc": "UA1", "balanceOut": "1300.50"}]})
        return FakeResp({"status": "SUCCESS", "transactions": PRIVAT_TX, "exist_next_page": False})


def test_privat_sync_idempotent_and_opening(client):
    a = main.con.execute("SELECT * FROM accounts WHERE name='ФОП 1'").fetchone()
    main.con.execute("UPDATE accounts SET iban='UA1', token_enc=? WHERE id=?", (encrypt("tok"), a["id"]))
    main.con.commit()
    a = main.con.execute("SELECT * FROM accounts WHERE id=?", (a["id"],)).fetchone()
    assert sync.sync_privat(main.con, a, session=FakePrivat()) == (2, 0)
    a = main.con.execute("SELECT * FROM accounts WHERE id=?", (a["id"],)).fetchone()
    assert account_balances(main.con)[a["id"]] == 130050  # equals bank balance
    main.con.execute("UPDATE accounts SET last_sync_at='2026-10-19T09:00:00', last_sync_status='ok' WHERE id=?", (a["id"],))
    a = main.con.execute("SELECT * FROM accounts WHERE id=?", (a["id"],)).fetchone()
    assert sync.sync_privat(main.con, a, session=FakePrivat()) == (0, 0)


ALTEG_ROWS = [
    {"id": 1, "date": "2026-10-19T15:30:00+0400", "amount": 600, "comment": "", "expense": {"title": "Services rendered"}},
    {"id": 2, "date": "2026-10-19T14:18:00+0400", "amount": 284, "comment": "Соловко", "expense": {"title": "Product sales"}},
    {"id": 3, "date": "2026-10-18T19:05:47+0400", "amount": -3360, "comment": "Зп прибиральниці", "expense": {"title": ""}},
    {"id": 4, "date": "2026-10-15T16:38:24+0400", "amount": -61000, "comment": "інкасація", "expense": {"title": ""}},
]


class FakeAlteg:
    def __init__(self, rows):
        self.rows = rows

    def cash_transactions(self, s, e, account_id=None):
        if account_id == config.ALTEG_CASHLESS_ACCOUNT:
            return [{"id": 900, "date": "2026-10-19T12:00:00+0400", "amount": 16250, "record_id": 70,
                     "sold_item_type": "service", "sold_item_id": 5, "expense": {"title": "Services rendered"}}]
        return self.rows

    def records(self, s, e):
        return [{"id": 70, "staff": {"id": 9, "name": "Майстер Тест", "specialization": "Перукар"},
                 "services": [{"id": 5, "title": "Стрижка"}]}]

    def record(self, rid):
        return None

    def services(self):
        return [{"id": 5, "title": "Стрижка", "category_id": 1}]

    def service_categories(self):
        return [{"id": 1, "title": "Перукарня"}]


def test_alteg_sync_mapping_and_removal(client):
    acc = main.con.execute("SELECT * FROM accounts WHERE name='Каса салон'").fetchone()
    assert sync.sync_alteg(main.con, acc, client=FakeAlteg(ALTEG_ROWS)) == (4, 0)
    safe = accid("Сейф")
    b = account_balances(main.con)
    assert b[acc["id"]] == 60000 + 28400 - 336000 - 6100000 and b[safe] == 6100000
    cats = {r["description"]: r["name"] for r in main.con.execute(
        "SELECT t.description, c.name FROM transactions t LEFT JOIN categories c ON c.id=t.category_id")}
    assert cats["Соловко"] == "Продаж товарів" and cats["Зп прибиральниці"] == "Витрати на персонал"
    acc = main.con.execute("SELECT * FROM accounts WHERE id=?", (acc["id"],)).fetchone()
    # second run: a row vanished in Alteg, one amount changed
    rows = [dict(ALTEG_ROWS[0], amount=650)] + ALTEG_ROWS[2:]
    main.con.execute("UPDATE accounts SET last_sync_at='2026-10-19T09:00:00', last_sync_status='ok'")
    acc = main.con.execute("SELECT * FROM accounts WHERE id=?", (acc["id"],)).fetchone()
    a, u = sync.sync_alteg(main.con, acc, client=FakeAlteg(rows))
    assert a == 0 and u == 2
    assert account_balances(main.con)[acc["id"]] == 65000 - 336000 - 6100000


def test_alteg_cashless_sales_feed_daily_takings(client):
    acc = main.con.execute("SELECT * FROM accounts WHERE name='Каса салон'").fetchone()
    sync.sync_alteg(main.con, acc, client=FakeAlteg(ALTEG_ROWS))
    d = {x["date"]: x for x in reports.daily_cash(main.con, "2026-10-19", "2026-10-19")["days"]}["2026-10-19"]
    assert d["cashless"] == 1625000 and d["cash"] == 88400 and d["total"] == 1713400
    assert main.con.execute("SELECT COUNT(*) FROM transactions WHERE amount=1625000").fetchone()[0] == 0  # not in ledger
    det = reports.takings_detail(main.con, "2026-10-19", "2026-10-19")
    m = {x["name"]: x for x in det["masters"]}
    assert m["Майстер Тест"]["total"] == 1625000 and det["categories"][0]["title"] in ("Перукарня", "Оплата послуг", "Без напрямку", "Інше")
    assert det["total"] == det["cash"] + det["cashless"] == 1713400
    assert client.get("/cash/detail").status_code == 200 and "Майстер Тест" in client.get("/cash/detail?date_from=2026-10-19&date_to=2026-10-19").text
    assert client.get("/cash/detail?preset=30").status_code == 200


def test_window_and_reports(client):
    assert sync.in_work_window(datetime(2026, 10, 19, 12, tzinfo=config.KYIV))
    assert not sync.in_work_window(datetime(2026, 10, 19, 21, 0, tzinfo=config.KYIV))
    assert not sync.in_work_window(datetime(2026, 10, 19, 7, 59, tzinfo=config.KYIV))
    cash = accid("Каса салон")
    client.post("/transactions/new", data={"kind": "income", "account_id": cash, "amount": "1000",
                                           "occurred_at": "2026-10-19T10:00", "description": "x"})
    for u in ("/reports?preset=month", "/reports?date_from=2026-10-01&date_to=2026-10-31", "/transactions",
              "/categories", "/accounts", "/users", "/transactions/new", "/transactions/export.csv"):
        assert client.get(u).status_code == 200, u
    x = client.get("/reports/export.xlsx?date_from=2026-10-01&date_to=2026-10-31")
    assert x.status_code == 200 and x.content[:2] == b"PK"
    r = client.get("/api/report?date_from=2026-10-19&date_to=2026-10-19").json()
    assert r["income"] == 100000
    anon = TestClient(main.app)
    assert anon.get("/api/balances", headers={"x-api-token": "tok123"}).status_code == 200
    assert anon.get("/api/balances", follow_redirects=False).status_code == 303


def _login(email, pw):
    c = TestClient(main.app, base_url="http://testserver")
    r = c.post("/login", data={"email": email, "password": pw}, follow_redirects=False)
    assert r.status_code == 303
    return c


def test_roles_permissions_and_audit(client):
    # owner creates an administrator with a temporary password
    r = client.post("/users", data={"email": "adm@x.ua", "name": "Адмін Оля", "role": "admin", "title": "Адміністратор", "password": "temp-pass-1"}, follow_redirects=True)
    assert r.status_code == 200 and "temp-pass-1" in r.text and "Доступ для" in r.text      # shown once
    assert "temp-pass-1" not in client.get("/users").text                                     # ...and only once
    adm = _login("adm@x.ua", "temp-pass-1")
    assert adm.get("/transactions", follow_redirects=False).headers["location"] == "/password"   # must choose own password first
    assert adm.post("/password", data={"old": "temp-pass-1", "new": "temp-pass-1"}, follow_redirects=False).status_code == 400  # same password refused
    assert adm.post("/password", data={"old": "temp-pass-1", "new": "my-own-pass-2"}, follow_redirects=False).headers["location"] == "/"
    assert adm.get("/transactions").status_code == 200
    # administrator: operational pages yes, owner/analytics pages no
    for u in ("/users", "/activity", "/pl", "/payroll", "/credits", "/pl/export.xlsx"):
        assert adm.get(u, follow_redirects=False).status_code == 403, u
    assert adm.post("/accounts", data={"name": "x", "kind": "cash", "source": "manual"}).status_code == 403
    assert adm.post("/categories", data={"name": "x", "kind": "expense"}).status_code == 403
    assert adm.get("/transactions/new").status_code == 200 and adm.get("/cash").status_code == 403       # no reports / cash pages for a plain administrator
    assert "P&amp;L" not in adm.get("/").text and "Користувачі" not in adm.get("/").text   # menu hides what is not allowed
    # what the administrator does is attributed to them
    cash = accid("Каса салон")
    adm.post("/transactions/new", data={"kind": "expense", "account_id": cash, "amount": "123", "occurred_at": "2026-10-19T10:00", "description": "кава"})
    tid = main.con.execute("SELECT id FROM transactions ORDER BY id DESC LIMIT 1").fetchone()["id"]
    adm.post(f"/transactions/{tid}", data={"kind": "expense", "account_id": cash, "amount": "150", "occurred_at": "2026-10-19T10:00", "description": "кава", "reason": "помилка в сумі"})
    adm.post(f"/transactions/{tid}/delete", data={"reason": "дубль операції"})
    act = client.get("/activity?date_from=2026-01-01&date_to=2099-01-01").text
    assert "Адмін Оля" in act and "додав операцію" in act and "змінив операцію" in act and "видалив операцію" in act
    assert "сума: 123,00 ₴ → 150,00 ₴" in act                                                  # before -> after
    assert "вхід" in client.get("/activity?kind=login&date_from=2026-01-01&date_to=2099-01-01").text
    # author is visible in the list and can be filtered
    assert "Адмін Оля" in client.get("/transactions?show=deleted").text
    uid = main.con.execute("SELECT id FROM users WHERE email='adm@x.ua'").fetchone()["id"]
    assert "Знайдено операцій" in client.get(f"/transactions?author={uid}&author=system").text
    # owner grants analytics -> rights apply at next login (old session is closed)
    client.post(f"/users/{uid}", data={"role": "admin", "active": "1", "title": "Керівник салону", "perm": "analytics"})
    assert adm.get("/pl", follow_redirects=False).headers["location"] == "/login"
    adm2 = _login("adm@x.ua", "my-own-pass-2")
    assert adm2.get("/pl").status_code == 200 and adm2.get("/payroll").status_code == 200 and adm2.get("/users", follow_redirects=False).status_code == 403
    assert adm2.post("/categories", data={"name": "x", "kind": "expense"}).status_code == 403   # no 'categories' right granted
    # 'log out everywhere' and password reset
    client.post(f"/users/{uid}/logout-all")
    assert adm2.get("/transactions", follow_redirects=False).headers["location"] == "/login"
    r = client.post(f"/users/{uid}/reset", follow_redirects=True)
    assert "Тимчасовий пароль" in r.text
    # a deactivated user cannot log in
    client.post(f"/users/{uid}", data={"role": "admin", "active": "0", "title": "", "perm": ""})
    assert TestClient(main.app).post("/login", data={"email": "adm@x.ua", "password": "my-own-pass-2"}, follow_redirects=False).headers["location"] == "/login"
    assert client.post("/logout", headers={"origin": "http://evil.example"}).status_code == 403



def test_short_patterns_are_whole_words():
    con = connect(":memory:")
    cat.seed(con)
    name = lambda i: con.execute("SELECT name FROM categories WHERE id=?", (i,)).fetchone()["name"]
    assert name(cat.categorize(con, "expense", "Оплата грошові кошти забезпечення зг рах", "")) == "Інші витрати"
    assert name(cat.categorize(con, "expense", "зп на карту Іванова", "")) == "Зарплата"
    assert name(cat.categorize(con, "expense", "Комiсiя по еквайрингу за вересень", "")) == "Комісія банку"


class FakeBank:
    def get(self, url, **kw):
        if url.endswith("/balance"):
            b = [{"acc": "UA1", "currency": "UAH", "atp": "T", "balanceOut": "1000.00"},
                 {"acc": "UA9", "currency": "UAH", "atp": "L", "balanceOut": "-5000.00"},
                 {"acc": "UA8", "currency": "UAH", "atp": "L", "balanceOut": "0.00"}]
            if kw.get("params", {}).get("acc"):
                b = [x for x in b if x["acc"] == kw["params"]["acc"]]
            return FakeResp({"status": "SUCCESS", "balances": b})
        acc = kw["params"]["acc"]
        tx = [{"ID": "k1", "TRANTYPE": "C", "SUM": "700.00", "CCY": "UAH", "OSND": "Погашення",
               "DATE_TIME_DAT_OD_TIM_P": "10.10.2026 10:00:00"}] if acc == "UA9" else []
        return FakeResp({"status": "SUCCESS", "transactions": tx})


def test_credit_lines_separate_from_cash(client):
    a = main.con.execute("SELECT * FROM accounts WHERE name='ФОП 1'").fetchone()
    main.con.execute("UPDATE accounts SET iban='UA1', token_enc=? WHERE id=?", (encrypt("tok"), a["id"]))
    main.con.commit()
    a = main.con.execute("SELECT * FROM accounts WHERE id=?", (a["id"],)).fetchone()
    assert sync.sync_account(main.con, a, session=FakeBank()) is not None
    cs = sync.credit_summary(main.con)
    assert cs["total_debt"] == 500000 and len(cs["credits"]) == 1  # UA8 has no debt/activity -> not created
    assert cs["credits"][0]["repaid"] == 70000
    assert reports.balances(main.con)["total"] == 100000  # credit not in cash total
    assert client.get("/credits").status_code == 200 and "5 000,00" in client.get("/credits").text
    assert "Кредити — контроль погашення" not in client.get("/").text


def test_transfer_between_own_fops_counted_once(client):
    ids = {}
    for name, iban in (("ФОП 1", "UAA"), ("ФОП 2", "UAB")):
        main.con.execute("UPDATE accounts SET iban=?, token_enc=? WHERE name=?", (iban, encrypt("t"), name))
    main.con.commit()

    class Bank:
        def get(self, url, **kw):
            acc = kw["params"].get("acc")
            if url.endswith("/balance"):
                return FakeResp({"status": "SUCCESS", "balances": [{"acc": acc, "balanceOut": "0.00"}] if acc else []})
            base = {"CCY": "UAH", "SUM": "100.00", "OSND": "Оплата за товар", "AUT_MY_NAM": "X",
                    "DATE_TIME_DAT_OD_TIM_P": "10.10.2026 10:00:00"}
            if acc == "UAA":
                return FakeResp({"status": "SUCCESS", "transactions": [dict(base, ID="1", TRANTYPE="D", AUT_CNTR_ACC="UAB")]})
            return FakeResp({"status": "SUCCESS", "transactions": [dict(base, ID="2", TRANTYPE="C", AUT_CNTR_ACC="UAA")]})

    for name in ("ФОП 1", "ФОП 2"):
        a = main.con.execute("SELECT * FROM accounts WHERE name=?", (name,)).fetchone()
        sync.sync_account(main.con, a, session=Bank())
    rows = main.con.execute("SELECT kind FROM transactions").fetchall()
    assert [r["kind"] for r in rows] == ["transfer"]
    assert reports.build(main.con, "2026-10-01", "2026-10-31")["income"] == 0


def test_set_current_balance(client):
    cash = accid("Каса салон")
    client.post("/transactions/new", data={"kind": "income", "account_id": cash, "amount": "266,27",
                                           "occurred_at": "2026-10-19T10:00", "description": "x"})
    client.post("/accounts", data={"id": cash, "name": "Каса салон", "kind": "cash", "source": "alteg",
                                   "current": "28 227,03", "active": "1"})
    assert account_balances(main.con)[cash] == 2822703
    client.post("/transactions/new", data={"kind": "expense", "account_id": cash, "amount": "27,03",
                                           "occurred_at": "2026-10-19T11:00", "description": "молоко"})
    assert account_balances(main.con)[cash] == 2820000


def test_excluded_categories_and_contract_summary(client):
    cash = accid("Каса салон")
    cid = cat.get_or_create_category(main.con, "Кредит", "income")
    client.post("/transactions/new", data={"kind": "income", "account_id": cash, "amount": "1000",
                                           "occurred_at": "2026-10-19T10:00", "category_id": cid})
    client.post("/transactions/new", data={"kind": "income", "account_id": cash, "amount": "500",
                                           "occurred_at": "2026-10-19T10:00", "description": "послуга"})
    r = reports.build(main.con, "2026-10-01", "2026-10-31")
    assert r["income"] == 50000 and r["excluded"][0]["sum"] == 100000
    assert account_balances(main.con)[cash] == 150000  # still in the cash balance
    # contract summary: principal acct + overdue acct + interest acct
    ids = {}
    for iban, bal in (("P", -10000), ("V", 0), ("I", -100)):
        ids[iban] = main.con.execute(
            "INSERT INTO accounts(name,kind,source,iban,bank_balance) VALUES(?,?,?,?,?)",
            (iban, "credit", "privat", iban, bal)).lastrowid
    ops = [("P", "D", 20000, "Перерахування коштiв згiдно з кредитним договором КД-2"),
           ("P", "C", 5000, "Винос кредита на прострочення по договору КД-2"),
           ("V", "D", 5000, "Винос кредита на прострочення по договору КД-2"),
           ("V", "C", 5000, "Погашення заборгованостi за кредитним договором КД-2"),
           ("P", "C", 5000, "Погашення заборгованостi за кред.договором КД-2"),
           ("I", "D", 300, "Нарахування вiдсоткiв згiдно кредитного договору КД-2"),
           ("I", "C", 200, "Погашення вiдсоткiв по кредитному договору КД-2")]
    for i, (a, d, amt, desc) in enumerate(ops):
        main.con.execute("INSERT INTO credit_ops(account_id,external_id,occurred_at,direction,amount,description) VALUES(?,?,?,?,?,?)",
                         (ids[a], f"e{i}", "2026-10-0%dT10:00:00" % (i + 1), d, amt, desc))
    main.con.commit()
    c = sync.credit_summary(main.con)["contracts"][0]
    assert (c["taken"], c["repaid"], c["principal_debt"]) == (20000, 10000, 10000)
    assert (c["interest_accrued"], c["interest_paid"], c["debt"]) == (300, 200, 10100)


def test_search_is_case_insensitive_for_cyrillic(client):
    a = accid("Робочі гроші")
    client.post("/transactions/new", data={"kind": "expense", "account_id": a, "amount": "50",
                                           "occurred_at": "2026-10-19T10:00", "description": "Зняття готівки в банкоматі"})
    assert "<mark>готівки</mark>" in client.get("/transactions?q=ГОТІВКИ").text


def test_inline_category_change_creates_rule_for_future(client):
    a = accid("Каса салон")
    for d in ("альфа смс поповнення", "альфа смс поповнення картки"):
        client.post("/transactions/new", data={"kind": "expense", "account_id": a, "amount": "100",
                                               "occurred_at": "2026-10-19T10:00", "description": d})
    ids = [r["id"] for r in main.con.execute("SELECT id FROM transactions ORDER BY id")]
    target = cat.get_or_create_category(main.con, "Інтернет", "expense")
    assert cat.suggest_pattern("альфа смс поповнення картки 123", "") == "альфа смс поповнення картки"
    r = client.post(f"/transactions/{ids[0]}/category", data={"category_id": target, "rule_text": "альфа смс"})
    assert r.json() == {"ok": True, "similar": 1}
    got = [r["category_id"] for r in main.con.execute("SELECT category_id FROM transactions ORDER BY id")]
    assert got == [target, target]
    # future import with the same words follows the user's choice
    assert cat.categorize(main.con, "expense", "Альфа СМС оплата", "") == target
    # wrong kind is rejected
    inc = cat.get_or_create_category(main.con, "Оплата послуг", "income")
    assert client.post(f"/transactions/{ids[0]}/category", data={"category_id": inc}).status_code == 400
    assert "catsel" in client.get("/transactions").text


def test_transfer_button_and_presets(client):
    assert "⇄ Переказ" in client.get("/").text
    page = client.get("/transactions/new?kind=transfer").text
    assert "Інкасація: каса → сейф" in page
    cash, safe = accid("Каса салон"), accid("Сейф")
    page = client.get(f"/transactions/new?kind=transfer&from_acc={cash}&to_acc={safe}&desc=Інкасація").text
    assert f'<option value="{cash}" selected>' in page and f'<option value="{safe}" selected>' in page


def test_cash_by_day(client):
    cash, safe, fop = accid("Каса салон"), accid("Сейф"), accid("ФОП 1")
    client.post("/accounts", data={"id": cash, "name": "Каса салон", "kind": "cash", "source": "alteg", "current": "1000", "active": "1"})
    post = lambda **kw: client.post("/transactions/new", data=kw)
    post(kind="income", account_id=cash, amount="500", occurred_at="2026-10-18T10:00", description="a")
    post(kind="income", account_id=fop, amount="700", occurred_at="2026-10-18T12:00", description="b")
    main.con.execute("INSERT INTO alteg_sales(external_id,occurred_at,amount,title) VALUES('s1','2026-10-18T13:00:00',30000,'x')")
    main.con.commit()
    post(kind="expense", account_id=cash, amount="100", occurred_at="2026-10-19T10:00", description="молоко")
    post(kind="transfer", account_id=cash, to_account_id=safe, amount="300", occurred_at="2026-10-19T19:00", description="Інкасація")
    r = reports.daily_cash(main.con, "2026-10-17", "2026-10-19")
    d = {x["date"]: x for x in r["days"]}
    assert d["2026-10-18"]["cash"] == 50000 and d["2026-10-18"]["cashless"] == 30000 and d["2026-10-18"]["total"] == 80000 and d["2026-10-18"]["bank"] == 70000
    assert d["2026-10-19"]["expense"] == 10000 and d["2026-10-19"]["incasso"] == 30000
    assert r["closing"] == 110000 and d["2026-10-18"]["closing"] == 110000 + 10000 + 30000
    assert d["2026-10-17"]["closing"] == d["2026-10-18"]["closing"] - 50000
    assert client.get("/cash").status_code == 200 and client.get("/cash?preset=7").status_code == 200
    t = client.get("/cash?preset=today").text
    assert "Сьогодні" in t and "Вчора" in t and client.get("/cash?preset=yesterday").status_code == 200
    assert client.get("/cash/export.xlsx?date_from=2026-10-01&date_to=2026-10-19").content[:2] == b"PK"
    assert client.get("/cash?date_from=2026-10-19&date_to=2026-10-01").status_code == 400


def test_alteg_client_retries_dropped_connections(monkeypatch):
    import requests as rq
    monkeypatch.setattr("app.alteg.time.sleep", lambda s: None)
    calls = {"n": 0}

    class Sess:
        def get(self, url, **kw):
            calls["n"] += 1
            if calls["n"] < 3:
                raise rq.ConnectionError("Connection aborted")
            class R:
                status_code = 200

                def json(self):
                    return {"success": True, "data": []}
            return R()

    c = alteg.AltegClient(session=Sess())
    c.user_token = "x"
    assert c.records("2026-10-01", "2026-10-02") == [] and calls["n"] == 3


def test_pl_formulas(client):
    from app import pl
    cash = accid("Каса салон")
    fop = accid("ФОП 1")
    cc = lambda n, k: cat.get_or_create_category(main.con, n, k)
    main.con.executemany("INSERT INTO alteg_pay(external_id,occurred_at,amount,method,service_title,category_title,item_type) VALUES(?,?,?,?,?,?,?)", [
        ("a1", "2026-10-05T10:00:00", 1000000, "cash", "Стрижка", "Перукарські послуги", "service"),
        ("a2", "2026-10-05T11:00:00", 500000, "cashless", "Манікюр", "Манікюр та педикюр", "service"),
        ("a3", "2026-10-06T11:00:00", 100000, "cash", "Товар", "Товари", "goods_transaction"),
        ("a4", "2026-10-06T12:00:00", 50000, "cash", "Сертифікат", "Сертифікати", "")])
    post = lambda **kw: client.post("/transactions/new", data=kw)
    post(kind="expense", account_id=cash, amount="2000", occurred_at="2026-10-07T10:00", category_id=cc("Матеріал в роботу", "expense"), description="гель")
    post(kind="expense", account_id=fop, amount="5000", occurred_at="2026-10-08T10:00", category_id=cc("Зарплата", "expense"), description="Заробітна плата за вересень 2026")
    post(kind="expense", account_id=fop, amount="1000", occurred_at="2026-10-08T10:00", category_id=cc("Податки", "expense"), description="101 ЄСВ / з/п за вересень")
    post(kind="expense", account_id=fop, amount="500", occurred_at="2026-10-09T10:00", category_id=cc("Податки", "expense"), description="Єдиний податок")
    post(kind="expense", account_id=fop, amount="3000", occurred_at="2026-10-09T10:00", category_id=cc("Оренда", "expense"), description="орендна плата за жовтень")
    post(kind="expense", account_id=fop, amount="400", occurred_at="2026-10-09T10:00", category_id=cc("Кредит", "expense"), description="Погашення")
    post(kind="income", account_id=fop, amount="999", occurred_at="2026-10-09T10:00", category_id=cc("Оплата послуг", "income"), description="термінал (вже в Alteg)")
    post(kind="income", account_id=fop, amount="300", occurred_at="2026-10-09T10:00", category_id=cc("Суборенда", "income"), description="суборенда")
    main.con.execute("INSERT INTO credit_ops(account_id,external_id,occurred_at,direction,amount,description) VALUES(?,?,?,?,?,?)",
                     (main.con.execute("INSERT INTO accounts(name,kind,source) VALUES('кр','credit','privat')").lastrowid, "i1", "2026-10-10T03:00:00", "D", 4000, "Нарахування відсотків КД-1"))
    main.con.commit()
    c = pl.compute(main.con, __import__("datetime").date(2026, 10, 1), __import__("datetime").date(2026, 10, 31))
    assert c["sales"] == 1600000 and c["goods"] == 100000 and c["gift"] == 50000        # gift card is not revenue
    assert c["oi"] == 30000 and c["revenue"] == 1630000                                    # bank terminal credit not double counted
    assert c["cogs"] == 200000 and c["gross"] == 1430000
    assert c["labour"] == 500000 + 100000 and c["contribution"] == 830000                  # ЄСВ counted as labour
    assert c["opex"] == 300000 and c["ebitda"] == 530000
    assert c["interest"] == 4000 and c["tax"] == 50000 and c["net"] == 530000 - 4000 - 50000
    assert ("expense", "Кредит") in c["nonpl"]
    # accrual: salary "за вересень" moves to September
    sep = pl.compute(main.con, __import__("datetime").date(2026, 9, 1), __import__("datetime").date(2026, 9, 30), accrual=True)
    assert sep["labour"] == 500000 + 100000
    rep = pl.build(main.con, "2026-10-01", "2026-10-31")
    net_i = next(i for i, l in enumerate(rep["lines"]) if l["label"] == "ЧИСТИЙ ПРИБУТОК")
    assert rep["lines"][net_i]["amount"] == c["net"]
    assert rep["lines"][net_i + 2]["label"].startswith("НЕРОЗПОДІЛЕНИЙ ПРИБУТОК") and rep["lines"][net_i + 2]["amount"] == c["net"]      # nothing withdrawn
    for u in ("/pl", "/pl?preset=prev_month&accrual=1", "/pl?date_from=2026-09-01&date_to=2026-10-31", "/categories"):
        assert client.get(u).status_code == 200, u
    assert client.get("/pl/export.xlsx").content[:2] == b"PK"
    assert client.get("/api/pl?date_from=2026-10-01&date_to=2026-10-31", headers={"x-api-token": "tok123"}).json()["lines"]


def _fake_sheet(path, rows_by_sheet):
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for title, secs in rows_by_sheet.items():
        ws = wb.create_sheet(title)
        ws.append(["Салон краси Steffany -"])
        ws.append(["Місяць:", None, title])
        for sec, hdr, people in secs:
            ws.append([sec])
            ws.append(["№", "Прізвище, ім'я"] + hdr)
            for i, (name, *vals) in enumerate(people, 1):
                ws.append([float(i), name] + list(vals))
            ws.append([None, "РАЗОМ"])
        ws.append(["ЗВЕДЕНІ ПОКАЗНИКИ"])
    wb.save(path)


def test_payroll_import_and_pl_uses_it(client, tmp_path):
    import datetime
    from app import payroll, pl
    f = tmp_path / "zp.xlsx"
    hdr = ["Відпрац.\nзмін", "Сума\nпродажів", "Каса\nза місяць", "Нарахув.\n%", "Зарплата", "Податки", "Відпускні", "Лікарняні", "Штраф/списання"]
    _fake_sheet(f, {"Вересень 2026": [
        ("ПЕРУКАРІ", hdr, [("Майстер А", 10, 0, 100000, 40000, 40000, 2000, 0, 0, 1000)]),
        ("ІНШІ ПРАЦІВНИКИ", ["ЗП", "Аванс", "До виплати"], [("Завгосп", 8000, 0, 8000)])],
        "жовтень2026": [("ІНШІ ПРАЦІВНИКИ", ["ЗП", "Аванс", "До виплати"], [("Завгосп", 8000, 8000, 0)])]})
    data = payroll.parse(f.read_bytes(), 2026)
    assert sorted(data) == ["2026-09", "2026-10"]
    p = data["2026-09"][0]
    assert (p["section"], p["gross"], p["fines"]) == ("Перукарі", 4000000, 100000)
    main.con.executemany("INSERT INTO payroll(month,section,name,gross,vacation,sick,fines,taxes,sales) VALUES(?,?,?,?,?,?,?,?,?)",
                         [("2026-09", r["section"], r["name"], r["gross"], r["vacation"], r["sick"], r["fines"], r["taxes"], r["sales"]) for r in data["2026-09"]] +
                         [("2026-10", r["section"], r["name"], r["gross"], r["vacation"], r["sick"], r["fines"], r["taxes"], r["sales"]) for r in data["2026-10"]])
    assert payroll.covered_months(main.con) == ["2026-09"]          # half-filled October is NOT a filled month
    d = datetime.date
    # ledger: salary payment (cash settlement), ЄСВ for September paid in October, ПДФО
    fop = accid("ФОП 1")
    cc = lambda n, k: cat.get_or_create_category(main.con, n, k)
    post = lambda **kw: client.post("/transactions/new", data=kw)
    post(kind="expense", account_id=fop, amount="30000", occurred_at="2026-10-03T10:00", category_id=cc("Зарплата", "expense"), description="Заробітна плата за вересень")
    post(kind="expense", account_id=fop, amount="2000", occurred_at="2026-10-03T10:00", category_id=cc("Податки", "expense"), description="101 ЄСВ / з/п за вересень")
    post(kind="expense", account_id=fop, amount="1000", occurred_at="2026-10-03T10:00", category_id=cc("Податки", "expense"), description="101 ПДФО/ з/п за вересень")
    c = pl.compute(main.con, d(2026, 9, 1), d(2026, 9, 30))
    assert c["pay_mode"] and c["pay"]["Перукарі"] == 3900000 and c["pay"]["Інші працівники"] == 800000
    assert c["esv"] == 200000 and c["pit"] == 100000 and c["paid_payroll"] == 0  # salary was paid on 3 Oct
    assert c["labour"] == 3900000 + 800000 + 200000                  # payroll + ЄСВ; salary payment and ПДФО not added again
    # October is estimated from Alteg takings (40%) + fixed part carried over from September
    main.con.execute("INSERT INTO alteg_pay(external_id,occurred_at,amount,method,staff_id,staff_name,staff_role,service_title,category_title,item_type) VALUES('p1','2026-10-05T10:00:00',1000000,'cash',1,'Майстер А','Перукар','Стрижка','Перукарські послуги','service')")
    main.con.commit()
    o = pl.compute(main.con, d(2026, 10, 1), d(2026, 10, 31))
    assert o["est_months"] == ["2026-10"] and o["pay"]["Перукарі"] == 400000 and o["pay"]["Інші працівники"] == 800000
    assert o["paid_payroll"] == 3000000 and o["esv"] == 51064   # ЄСВ accrued at last month rate (2000 / 47000)


def test_rent_is_accrued_for_running_month(client):
    from app import pl
    d = __import__("datetime").date
    fop = accid("ФОП 1")
    rent = cat.get_or_create_category(main.con, "Оренда", "expense")
    client.post("/transactions/new", data=dict(kind="expense", account_id=fop, amount="31000", occurred_at="2026-09-05T10:00",
                                               category_id=rent, description="орендна плата за вересень"))
    a = pl.compute(main.con, d(2026, 10, 1), d(2026, 10, 15), accrual=True)
    assert sum(a["exp"]["rent"].values()) == 3100000 * 15 // 30 or abs(sum(a["exp"]["rent"].values()) - 3100000 * 15 / 31) < 2
    b = pl.compute(main.con, d(2026, 10, 1), d(2026, 10, 15), accrual=False)
    assert "rent" not in b["exp"]                     # no estimate when costs are shown by payment date
    c = pl.compute(main.con, d(2026, 9, 1), d(2026, 9, 30), accrual=True)
    assert sum(c["exp"]["rent"].values()) == 3100000  # real payment, no estimate on top


def test_admin_and_manager_rules_estimate(client):
    from app import payroll
    d = __import__("datetime").date
    ins = lambda sec, name, **kw: main.con.execute(
        "INSERT INTO payroll(month,section,name,gross,hours,shifts,rate,retail,sales) VALUES('2026-09',?,?,?,?,?,?,?,?)",
        (sec, name, kw.get("gross", 0), kw.get("hours", 0), kw.get("shifts", 0), kw.get("rate", 0), kw.get("retail", 0), kw.get("sales", 0)))
    ins("Перукарі", "М1", gross=40000000, sales=100000000)              # needed so the month counts as filled
    ins("Адміністратори", "А1", gross=1, hours=300, shifts=30, rate=7000, retail=1000000)
    ins("Адміністратори", "А2", gross=1, hours=300, shifts=30, rate=7000)
    ins("Інші працівники", "Банцер Мирослава", gross=1500000)
    ins("Інші працівники", "Стельмах Юлія", gross=3300000)
    main.con.execute("INSERT INTO alteg_pay(external_id,occurred_at,amount,method,staff_id,staff_name,staff_role,category_title,item_type) "
                     "VALUES('x1','2026-10-05T10:00:00',100000000,'cash',1,'М1','Перукар','Перукарські послуги','service')")
    main.con.commit()
    e = payroll.estimate(main.con, d(2026, 10, 1), d(2026, 10, 31), "2026-09")
    assert e["Перукарі"] == 40000000                                      # 40% of the master's till
    assert e["Інші працівники"] == 1500000 + 3300000 * 31 // 31 or abs(e["Інші працівники"] - (1500000 + 3300000)) < 3   # 1.5% of services + fixed
    # admins: 7000 коп/год x (600h/30d) x 31d + 4% of services + 10% of retail ratio
    hourly = 7000 * (600 / 30) * 31
    pool = 0.04 * 100000000
    retail = (1000000 * 0.10 / 100000000) * 100000000
    assert abs(e["Адміністратори"] - (hourly + pool + retail)) < 5


def test_payroll_waves_tied_to_month_worked(client):
    from app import payroll
    ins = lambda sec, name, **kw: main.con.execute(
        "INSERT INTO payroll(month,section,name,gross,adv_card,sal_card,adv_cash,to_pay) VALUES('2026-09',?,?,?,?,?,?,?)",
        (sec, name, kw.get("gross", 0), kw.get("adv_card", 0), kw.get("sal_card", 0), kw.get("adv_cash", 0), kw.get("to_pay", 0)))
    ins("Перукарі", "М1", gross=10000000, adv_card=1000000, sal_card=2000000, adv_cash=500000, to_pay=6500000)
    main.con.commit()
    fop, cash, safe = accid("ФОП 1"), accid("Каса салон"), accid("Сейф")
    zp = cat.get_or_create_category(main.con, "Зарплата", "expense")
    post = lambda **kw: client.post("/transactions/new", data=dict(category_id=zp, **kw))
    post(kind="expense", account_id=fop, amount="5000", occurred_at="2026-09-01T10:00", description="Заробітна плата за серпень 2026")   # August: not September's
    post(kind="expense", account_id=fop, amount="10000", occurred_at="2026-09-16T10:00", description="Аванс заробітної плати за вересень 2026")
    post(kind="expense", account_id=fop, amount="20000", occurred_at="2026-10-01T10:00", description="Заробітна плата за вересень 2026")
    post(kind="expense", account_id=cash, amount="1000", occurred_at="2026-10-07T10:00", description="зп")
    plan, rec = payroll.payment_plan(main.con, "2026-09"), payroll.payments_recorded(main.con, "2026-09")
    assert (plan["adv_card"], plan["sal_card"], plan["cash"]) == (1000000, 2000000, 7000000)
    assert (rec["adv_card"], rec["sal_card"], rec["cash"]) == (1000000, 2000000, 100000)   # Sept 1 payment belongs to August
    assert client.get("/payroll?month=2026-09").status_code == 200
    # recording the cash payout keeps today's balances unchanged
    from app.db import account_balances
    before = account_balances(main.con)
    r = client.post("/payroll/record-cash", data={"month": "2026-09", "pay_date": "2026-10-07", f"amt_{safe}": "40000", f"amt_{cash}": "29000"}, follow_redirects=False)
    assert r.status_code == 303
    after = account_balances(main.con)
    assert after[safe] == before[safe] and after[cash] == before[cash]
    assert main.con.execute("SELECT COUNT(*) FROM transactions WHERE description LIKE 'Виплата ЗП за 2026-09%'").fetchone()[0] == 2
    client.post("/payroll/record-cash", data={"month": "2026-09", "pay_date": "2026-10-07", f"amt_{safe}": "40000"})
    assert main.con.execute("SELECT COUNT(*) FROM transactions WHERE description LIKE 'Виплата ЗП за 2026-09%'").fetchone()[0] == 2   # no double booking


def test_cleaners_stay_a_cost_when_payroll_comes_from_sheet(client):
    from app import pl
    d = __import__("datetime").date
    main.con.execute("INSERT INTO payroll(month,section,name,gross) VALUES('2026-09','Перукарі','М1',10000000)")
    main.con.commit()
    cash = accid("Каса салон")
    zp, staff = cat.get_or_create_category(main.con, "Зарплата", "expense"), cat.get_or_create_category(main.con, "Витрати на персонал", "expense")
    post = lambda **kw: client.post("/transactions/new", data=dict(kind="expense", account_id=cash, occurred_at="2026-09-10T10:00", **kw))
    post(amount="3000", category_id=zp, description="зп Лисюк")            # in the sheet -> not added twice
    post(amount="336", category_id=staff, description="Зп прибиральниці")  # not in the sheet -> still a cost
    c = pl.compute(main.con, d(2026, 9, 1), d(2026, 9, 30))
    assert c["pay_mode"] and c["labour"] == 10000000 + 33600 and c["paid_payroll"] == 300000


def test_transaction_filters(client):
    cash, safe, fop = accid("Каса салон"), accid("Сейф"), accid("ФОП 1")
    mat = cat.get_or_create_category(main.con, "Матеріал в роботу", "expense")
    zp = cat.get_or_create_category(main.con, "Зарплата", "expense")
    post = lambda **kw: client.post("/transactions/new", data=kw)
    post(kind="expense", account_id=cash, amount="100", occurred_at="2026-10-10T10:00", description="Гель лак Нейл", category_id=mat)
    post(kind="expense", account_id=fop, amount="200", occurred_at="2026-10-11T10:00", description="Заробітна плата", category_id=zp)
    post(kind="income", account_id=fop, amount="900", occurred_at="2026-10-12T10:00", description="Термінал")
    post(kind="transfer", account_id=cash, to_account_id=safe, amount="300", occurred_at="2026-10-13T10:00", description="Інкасація")
    main.con.execute("UPDATE transactions SET category_id=NULL WHERE description='Термінал'")
    main.con.commit()

    def n(qs):
        r = client.get("/transactions" + qs)
        assert r.status_code == 200
        return len(__import__("re").findall(r'<tr class=""><td class="num d"><a href="/transactions/\d+">', r.text))
    assert n("") == 4
    assert n("?kind=expense") == 2 and n("?kind=income") == 1 and n("?kind=transfer") == 1
    assert n("?kind=expense&kind=income") == 3                                   # several types together
    assert n(f"?account={safe}") == 1 and n(f"?account={cash}") == 2              # transfer matches either side
    assert n(f"?account={cash}&account={fop}") == 4
    assert n(f"?category={mat}") == 1 and n(f"?category={mat}&category={zp}") == 2
    assert n("?category=none") == 1                                               # uncategorised, transfers excluded
    assert n("?q=ГЕЛЬ") == 1 and n("?q=гель нейл") == 1 and n("?q=гель зарплата") == 0
    assert n("?amount_from=150&amount_to=500") == 2
    assert n("?date_from=2026-10-12&date_to=2026-10-13") == 2
    assert n("?sort=amount_desc") == 4
    html = client.get("/transactions?q=гель").text
    assert "<mark>Гель</mark>" in html and "Знайдено операцій" in html
    assert client.get("/transactions/export.csv?kind=expense").text.count("Витрата") == 2
    assert client.get("/transactions/export.xlsx?kind=income").content[:2] == b"PK"


def test_favicon_and_titles(client):
    page = client.get("/cash").text
    assert "favicon.svg" in page and "<title>₴ Каса · Steffany</title>" in page
    anon = TestClient(main.app)
    assert anon.get("/login").status_code == 200 and "favicon.svg" in anon.get("/login").text
    assert client.get("/favicon.ico").headers["content-type"] == "image/png"
    assert client.get("/static/favicon.svg").status_code == 200 and client.get("/static/manifest.webmanifest").status_code == 200


def test_empty_credit_accounts_are_hidden(client):
    mk = lambda name, bal: main.con.execute("INSERT INTO accounts(name,kind,source,iban,bank_balance) VALUES(?,?,?,?,?)", (name, "credit", "privat", name, bal)).lastrowid
    empty, debt, moved = mk("ПУСТИЙ", 0), mk("БОРГ", -100000), mk("РУХ", 0)
    old = "2026-01-01T10:00:00"
    now = datetime.now(config.KYIV).strftime("%Y-%m-%dT%H:%M:%S")
    for aid, at, ext in ((empty, old, "o1"), (moved, now, "n1")):
        main.con.execute("INSERT INTO credit_ops(account_id,external_id,occurred_at,direction,amount,description) VALUES(?,?,?,?,?,?)", (aid, ext, at, "C", 100, "КД-1"))
    main.con.commit()
    page = client.get("/accounts").text
    assert "БОРГ" in page and "РУХ" not in page and "ПУСТИЙ" not in page and "приховано: 2" in page   # zero balance = hidden, even with old operations
    assert "ПУСТИЙ" in client.get("/accounts?all=1").text
    cr = client.get("/credits").text
    assert "ПУСТИЙ" not in cr
    # the account comes back as soon as a debt appears
    main.con.execute("UPDATE accounts SET bank_balance=-500 WHERE id=?", (empty,))
    main.con.commit()
    assert "ПУСТИЙ" in client.get("/accounts").text


def test_forms_accept_empty_selects_like_a_browser(client):
    """Browsers send '' for unselected <select> fields (To-account, Auto category, merge target, account id)."""
    cash = accid("Каса салон")
    base = dict(kind="expense", account_id=cash, amount="10", occurred_at="2026-10-10T10:00", description="молоко", counterparty="")
    assert client.post("/transactions/new", data={**base, "to_account_id": "", "category_id": ""}, follow_redirects=False).status_code == 303
    tid = main.con.execute("SELECT id FROM transactions ORDER BY id DESC LIMIT 1").fetchone()["id"]
    assert client.post(f"/transactions/{tid}", data={**base, "amount": "12", "to_account_id": "", "category_id": "", "make_rule": "", "rule_text": ""}, follow_redirects=False).status_code == 303
    cid = main.con.execute("SELECT id FROM categories LIMIT 1").fetchone()["id"]
    assert client.post(f"/categories/{cid}", data={"name": "Переіменована", "merge_into": ""}, follow_redirects=False).status_code == 303
    assert client.post("/accounts", data={"id": "", "name": "Нова каса", "kind": "cash", "source": "manual", "active": "1", "current": ""}, follow_redirects=False).status_code == 303
    safe = accid("Сейф")
    assert client.post("/transactions/new", data={**base, "kind": "transfer", "account_id": cash, "to_account_id": safe, "category_id": ""}, follow_redirects=False).status_code == 303


def test_alteg_cash_for_payroll_is_an_expense_not_a_transfer():
    base = {"id": 1, "date": "2026-10-07T15:39:00+0400", "amount": -21400, "expense": {"title": ""}}
    assert alteg.map_tx(dict(base, comment="Інкасація на зп"))["kind"] == "expense"
    assert alteg.map_tx(dict(base, comment="інкасація на зарплату"))["kind"] == "expense"
    assert alteg.map_tx(dict(base, comment="Інкасація"))["kind"] == "transfer"
    assert alteg.map_tx(dict(base, comment="інкасація"))["kind"] == "transfer"


def test_payroll_control_flags_waves_that_do_not_match(client):
    import datetime
    from app import payroll
    main.con.execute("INSERT INTO payroll(month,section,name,gross,adv_card,sal_card) VALUES('2026-09','Перукарі','А',4000000,500000,600000)")
    main.con.commit()
    d = datetime.date
    assert payroll.control(main.con, d(2026, 9, 10)) == []           # nothing is due yet
    late = payroll.control(main.con, d(2026, 10, 9))
    assert {x["wave"] for x in late} == {"Аванс (Ф-1)", "ЗП безготівка (Ф-1)"}   # nothing was paid in the ledger
    assert all(x["diff"] > 0 for x in late)
    r = client.get("/")
    assert r.status_code == 200


def test_control_centre_detects_duplicates_and_lets_you_close_findings(client):
    from app import control
    fop = accid("ФОП 1")
    for t in ("2026-09-10T10:00", "2026-09-11T10:00"):
        client.post("/transactions/new", data=dict(kind="expense", account_id=fop, amount="12000", occurred_at=t,
                                                    counterparty="ТОВ Постачальник", description="Оплата за товар"))
    client.post("/transactions/new", data=dict(kind="expense", account_id=accid("Каса салон"), amount="9000",
                                                occurred_at="2026-09-12T10:00", description="Витрата з каси"))
    r = client.get("/control")
    assert r.status_code == 200 and "Можливий дубль" in r.text and "Готівка з каси без пояснення" in r.text
    row = main.con.execute("SELECT id FROM findings WHERE key LIKE 'dup:%'").fetchone()
    client.post(f"/control/{row['id']}", data=dict(action="ignored", note="так і треба"))
    assert "Можливий дубль" not in client.get("/control").text
    control.run(main.con)    # an ignored finding stays ignored
    assert main.con.execute("SELECT status FROM findings WHERE id=?", (row["id"],)).fetchone()[0] == "ignored"
    assert "Можливий дубль" in client.get("/control?status=ignored").text
    assert "Контроль" in client.get("/").text and "Контроль ЗП" not in client.get("/").text


def test_user_can_change_own_password_many_times(client):
    client.post("/users", data={"email": "kate@x.ua", "name": "Катя", "role": "admin", "title": "Адмін", "password": "temp-pass-9"}, follow_redirects=True)
    me = _login("kate@x.ua", "temp-pass-9")
    other = _login("kate@x.ua", "temp-pass-9")              # a second device
    me.post("/password", data={"old": "temp-pass-9", "new": "first-own-pass", "new2": "first-own-pass"})
    page = me.get("/account")
    assert page.status_code == 200 and "Змінити пароль" in page.text and "Катя" in page.text
    bad = me.post("/account/password", data={"old": "wrong", "new": "second-pass-22", "new2": "second-pass-22"})
    assert bad.status_code == 400 and "невірно" in bad.text
    assert "не збігаються" in me.post("/account/password", data={"old": "first-own-pass", "new": "second-pass-22", "new2": "other-22-pass"}).text
    assert "закороткий" in me.post("/account/password", data={"old": "first-own-pass", "new": "short", "new2": "short"}).text
    for old, new in (("first-own-pass", "second-pass-22"), ("second-pass-22", "third-pass-333")):   # as often as needed
        r = me.post("/account/password", data={"old": old, "new": new, "new2": new, "others": "1"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/account"
    assert me.get("/account", follow_redirects=False).status_code == 200            # this device stays signed in
    assert other.get("/account", follow_redirects=False).status_code == 303          # the other device is signed out
    assert _login("kate@x.ua", "third-pass-333").get("/account").status_code == 200


def test_dashboard_lists_only_todays_operations(client):
    from datetime import datetime
    today = datetime.now(main.config.KYIV).strftime("%Y-%m-%d")
    fop = accid("ФОП 1")
    client.post("/transactions/new", data=dict(kind="expense", account_id=fop, amount="111", occurred_at=f"{today}T09:00", description="сьогоднішня-витрата"))
    client.post("/transactions/new", data=dict(kind="expense", account_id=fop, amount="222", occurred_at="2026-09-02T09:00", description="давня-витрата"))
    page = client.get("/").text
    assert "сьогоднішня-витрата" in page and "давня-витрата" not in page and "Операції за сьогодні" in page
    assert 'href="/transactions"' in page


def test_transfer_form_defaults_to_cash_desk_and_confirms_balances(client):
    page = client.get("/transactions/new?kind=transfer").text
    import re
    sel = re.search(r'<select name="account_id".*?</select>', page, re.S).group(0)
    assert re.search(r'value="\d+" selected>Каса салон', sel)            # not the first bank account
    r = client.post("/transactions/new", data=dict(kind="transfer", account_id=accid("Каса салон"), to_account_id=accid("Сейф"),
                                                    amount="500", occurred_at="2026-10-22T10:00"), follow_redirects=True)
    assert "Переказ 500,00 ₴: Каса салон → Сейф" in r.text


def _mk(client, amount="1000", cat_kind="expense", **kw):
    a = accid("ФОП 1")
    client.post("/transactions/new", data=dict(kind="expense", account_id=a, amount=amount, occurred_at="2026-10-19T10:00",
                                                description="Оплата за товар", counterparty="ТОВ Постачальник", **kw))
    return main.con.execute("SELECT id FROM transactions ORDER BY id DESC").fetchone()["id"], a


def test_edit_requires_a_reason_and_logs_it(client):
    tid, a = _mk(client)
    data = dict(kind="expense", account_id=a, amount="1200", occurred_at="2026-10-19T10:00", description="Оплата за товар",
                counterparty="ТОВ Постачальник")
    client.post(f"/transactions/{tid}", data=data)                                     # no reason -> refused
    assert main.con.execute("SELECT amount FROM transactions WHERE id=?", (tid,)).fetchone()[0] == 100000
    client.post(f"/transactions/{tid}", data={**data, "reason": "ok"})                  # too short -> refused
    assert main.con.execute("SELECT amount FROM transactions WHERE id=?", (tid,)).fetchone()[0] == 100000
    client.post(f"/transactions/{tid}", data={**data, "reason": "помилково внесли іншу суму"})
    assert main.con.execute("SELECT amount FROM transactions WHERE id=?", (tid,)).fetchone()[0] == 120000
    note = main.con.execute("SELECT note FROM audit WHERE tx_id=? AND action='update'", (tid,)).fetchone()[0]
    assert "помилково внесли іншу суму" in note
    page = client.get("/edits").text
    assert "помилково внесли іншу суму" in page and "зміна суми" in page
    d2 = {**data, "amount": "1200", "description": "Новий опис платежу", "reason": "уточнили призначення"}   # description edit
    client.post(f"/transactions/{tid}", data=d2)
    assert main.con.execute("SELECT description FROM transactions WHERE id=?", (tid,)).fetchone()[0] == "Новий опис платежу"
    client.post(f"/transactions/{tid}/delete", data={})                                  # delete also needs a reason
    assert main.con.execute("SELECT deleted_at FROM transactions WHERE id=?", (tid,)).fetchone()[0] is None


def test_split_payment_between_categories(client):
    tid, a = _mk(client, amount="1000")
    vit = cat.get_or_create_category(main.con, "Товар на вітрину", "expense")
    work = cat.get_or_create_category(main.con, "Матеріал в роботу", "expense")
    before = account_balances(main.con)[a]
    bad = client.post(f"/transactions/{tid}/split", data={"category_id": [vit, work], "amount": ["300", "600"], "reason": "товари й матеріали"}, follow_redirects=True)
    assert "має дорівнювати" in bad.text and main.con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
    client.post(f"/transactions/{tid}/split", data={"category_id": [vit, work], "amount": ["300", "700"]})   # no reason
    assert main.con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
    client.post(f"/transactions/{tid}/split", data={"category_id": [vit, work], "amount": ["300", "700"], "reason": "у рахунку товари й матеріали"})
    rows = main.con.execute("SELECT id,amount,category_id,parent_id FROM transactions ORDER BY id").fetchall()
    assert [(r["amount"], r["category_id"]) for r in rows] == [(30000, vit), (70000, work)] and rows[1]["parent_id"] == tid
    assert account_balances(main.con)[a] == before                                       # total is untouched
    assert "Платіж розділено" in client.get(f"/transactions/{tid}").text
    assert "частина розділеного платежу" in client.get(f"/transactions/{rows[1]['id']}").text
    client.post(f"/transactions/{tid}/unsplit", data={"reason": "розділили помилково"})
    live = main.con.execute("SELECT amount FROM transactions WHERE deleted_at IS NULL").fetchall()
    assert [r[0] for r in live] == [100000] and account_balances(main.con)[a] == before


def test_split_pair_is_not_flagged_as_duplicate(client):
    from app import control
    tid, a = _mk(client, amount="1000")
    vit = cat.get_or_create_category(main.con, "Товар на вітрину", "expense")
    work = cat.get_or_create_category(main.con, "Матеріал в роботу", "expense")
    client.post(f"/transactions/{tid}/split", data={"category_id": [vit, work], "amount": ["500", "500"], "reason": "порівну між статтями"})
    assert not [f for f in control.detect(main.con) if f["kind"] == "dup"]


def test_counterparty_directory_and_category_delete(client):
    _mk(client)
    page = client.get("/counterparties").text
    assert "ТОВ Постачальник" in page                                                   # taken from existing payments
    client.post("/counterparties", data={"name": "Нова пошта", "note": "доставка"})
    cp = main.con.execute("SELECT id FROM counterparties WHERE name='Нова пошта'").fetchone()[0]
    client.post(f"/counterparties/{cp}", data={"name": "Нова пошта Київ", "note": "доставка", "active": "1"})
    assert main.con.execute("SELECT 1 FROM counterparties WHERE name='Нова пошта Київ'").fetchone()
    client.post(f"/counterparties/{cp}/delete")
    assert not main.con.execute("SELECT 1 FROM counterparties WHERE name='Нова пошта Київ'").fetchone()
    used = main.con.execute("SELECT id FROM counterparties WHERE name='ТОВ Постачальник'").fetchone()[0]
    client.post(f"/counterparties/{used}/delete")                                          # in use -> kept
    assert main.con.execute("SELECT 1 FROM counterparties WHERE id=?", (used,)).fetchone()
    new = client.post("/counterparties", data={"name": "ТОВ Ромашка"}) and main.con.execute("SELECT id FROM counterparties WHERE name='ТОВ Ромашка'").fetchone()[0]
    client.post(f"/counterparties/{used}", data={"merge_into": str(new)})
    assert main.con.execute("SELECT counterparty FROM transactions").fetchone()[0] == "ТОВ Ромашка"
    # default category of a counterparty is applied to new payments without a chosen category
    c1 = cat.get_or_create_category(main.con, "Госп товари", "expense")
    client.post(f"/counterparties/{new}", data={"name": "ТОВ Ромашка", "default_category_id": str(c1), "active": "1"})
    a = accid("ФОП 1")
    client.post("/transactions/new", data=dict(kind="expense", account_id=a, amount="10", occurred_at="2026-10-19T10:00", description="щось", counterparty="ТОВ Ромашка"))
    assert main.con.execute("SELECT category_id FROM transactions ORDER BY id DESC").fetchone()[0] == c1
    # categories: unused one is deleted outright, used one needs a target
    empty = cat.get_or_create_category(main.con, "Порожня", "expense")
    client.post(f"/categories/{empty}/delete", data={})
    assert not main.con.execute("SELECT 1 FROM categories WHERE id=?", (empty,)).fetchone()
    client.post(f"/categories/{c1}/delete", data={})
    assert main.con.execute("SELECT 1 FROM categories WHERE id=?", (c1,)).fetchone()
    other = cat.get_or_create_category(main.con, "Інша витрата", "expense")
    client.post(f"/categories/{c1}/delete", data={"move_to": str(other)})
    assert not main.con.execute("SELECT 1 FROM categories WHERE id=?", (c1,)).fetchone()
    assert main.con.execute("SELECT category_id FROM transactions ORDER BY id DESC").fetchone()[0] == other


def test_credit_block_lists_only_repayments_not_cash_withdrawals(client):
    a = accid("ФОП 1")
    kr = cat.get_or_create_category(main.con, "Кредит", "expense")
    for d, desc in (("2026-10-02T10:00", "Погашення заборгованості за кредитним договором 111-КД-1"),
                    ("2026-10-12T16:21", "4246 **** **** 9652 Зняття готівки: Зняття готівки в банкоматі")):
        client.post("/transactions/new", data=dict(kind="expense", account_id=a, amount="1000", occurred_at=d, description=desc, category_id=kr))
    page = client.get("/credits").text
    assert "Погашення заборгованості за кредитним договором" in page and "Зняття готівки" not in page


def test_tax_and_owner_breakdown_in_reports(client):
    fop = accid("ФОП 1")
    tax = cat.get_or_create_category(main.con, "Податки", "expense")
    own = cat.get_or_create_category(main.con, "Виведення грошей з бізнесу", "expense")
    for d, desc, amt in (("2026-10-01T10:00", "101 ЄСВ / з/п за вересень 2026", "5000"), ("2026-10-01T10:00", "101 ПДФО / з/п за вересень 2026", "3000"),
                         ("2026-10-01T10:00", "101 ВІЙСЬКОВИЙ ЗБІР з/п за вересень 2026", "700"), ("2026-10-16T10:00", "101 Єдиний податок за вересень 2026 року", "1500"),
                         ("2026-10-16T10:00", "ЄСВ для ФОП за вересень 2026 року", "1900")):
        client.post("/transactions/new", data=dict(kind="expense", account_id=fop, amount=amt, occurred_at=d, description=desc, category_id=tax))
    client.post("/transactions/new", data=dict(kind="expense", account_id=fop, amount="30000", occurred_at="2026-10-02T08:29", description="Переказ власних коштів", category_id=own))
    from app import drill
    t = drill.taxes(main.con, "2026-10-01", "2026-10-31")
    assert t["total"] == 1210000 and t["staff"] == 870000 and t["own"] == 340000
    assert [g["name"] for g in t["groups"]][:3] == ["ЄСВ за працівників (роботодавець)", "ПДФО з зарплат (утримується з працівників)", "Військовий збір з зарплат (утримується з працівників)"]
    assert t["groups"][0]["rows"][0]["period"] == "за вересень 2026"
    o = drill.owner_draws(main.con, "2026-10-01", "2026-10-31")
    assert o["total"] == 3000000 and len(o["rows"]) == 1
    for u in ("/pl?date_from=2026-10-01&date_to=2026-10-31&preset=", "/reports?date_from=2026-10-01&date_to=2026-10-31"):
        page = client.get(u).text
        assert "Усього перераховано до бюджету" in page and "ЄСВ за працівників" in page and "Виведення грошей з бізнесу" in page and "Усього виведено власником" in page


def test_half_filled_sheet_section_is_estimated_not_trusted(client):
    """A month whose sheet is only partly filled must not shrink the payroll: the section is estimated from Alteg sales."""
    import datetime
    from app import payroll, pl
    today = datetime.datetime.now(main.config.KYIV).date()
    ym = today.strftime("%Y-%m")
    prev = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")
    main.con.executemany("INSERT INTO payroll(month,section,name,gross,vacation,sick,fines,taxes,sales,adv_card,sal_card,adv_cash,to_pay) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(prev, "Перукарі", "А", 5000000, 100000, 0, 0, 300000, 12000000, 300000, 300000, 0, 4100000),
         (prev, "Майстри манікюру", "Б", 4000000, 0, 200000, 0, 200000, 10000000, 300000, 300000, 0, 3200000)])
    main.con.execute("INSERT INTO payroll(month,section,name,gross) VALUES(?,?,?,?)", (ym, "Перукарі", "А", 400000))   # only a fraction filled
    main.con.execute("INSERT INTO payroll(month,section,name,gross) VALUES(?,?,?,?)", (ym, "Майстри манікюру", "Б", 400000))
    for d_ in range(1, today.day + 1):
        main.con.execute("INSERT INTO alteg_pay(external_id,occurred_at,amount,method,category_title,item_type,staff_id,staff_name,staff_role) VALUES(?,?,?,?,?,?,?,?,?)",
                         (f"t{d_}", f"{ym}-{d_:02d}T12:00:00", 2000000, "cash", "Перукарські послуги", "service", 1, "А", "Перукар"))
    main.con.commit()
    ex = payroll.for_period_ex(main.con, today.replace(day=1), today)
    assert "Перукарі" in ex["partial"].get(ym, []) and ym in ex["est"]
    assert ex["total"]["Перукарі"] > 400000                       # estimate, not the half-filled 4 000 ₴ of the sheet
    assert payroll.fill_status(main.con, ym)["rows"] == 2 and not payroll.is_final(main.con, ym)


def test_transfer_breakdown_in_reports(client):
    from app import drill
    cash, safe, fop = accid("Каса салон"), accid("Сейф"), accid("ФОП 1")
    for d, a, b, amt in (("2026-10-05T11:00", cash, safe, "1000"), ("2026-10-12T11:00", cash, safe, "500"), ("2026-10-07T08:00", fop, safe, "2000")):
        client.post("/transactions/new", data=dict(kind="transfer", account_id=a, to_account_id=b, amount=amt, occurred_at=d, description="Інкасація"))
    t = drill.transfers(main.con, "2026-10-01", "2026-10-31")
    assert t["total"] == 350000 and t["count"] == 3 and [g["name"] for g in t["groups"]] == ["ФОП 1 → Сейф", "Каса салон → Сейф"]
    page = client.get("/reports?date_from=2026-10-01&date_to=2026-10-31").text
    assert 'id="transfers"' in page and "Каса салон → Сейф" in page and 'href="#transfers"' in page


def _payrun_setup(ym="2026-09"):
    """Roster of three people + Alteg sales for the month, no accountant data yet."""
    from app import payrun
    for name, section, kind, pct, extra in (("Іванов Іван", "Перукарі", "master", 0.4, 0), ("Нонік Анна", "Майстри манікюру", "master", 0.4, 500000),
                                             ("Петрова Ольга", "Адміністратори", "admin", None, 0)):
        main.con.execute("INSERT INTO pay_people(name,section,kind,pct,extra,rate) VALUES(?,?,?,?,?,?)", (name, section, kind, pct, extra, 7000 if kind == "admin" else 0))
    rows = (("Іванов Іван", "Перукар", 1, "Перукарські послуги", "service", 1000000), ("Іванов Іван", "Перукар", 1, "Товари", "goods", 100000),
            ("Анна Нонік", "Майстер нігтьового сервісу", 2, "Манікюр", "service", 500000))
    for i, (n, role, sid, cat_, typ, amt) in enumerate(rows):
        main.con.execute("INSERT INTO alteg_pay(external_id,occurred_at,amount,method,staff_id,staff_name,staff_role,category_title,item_type) VALUES(?,?,?,?,?,?,?,?,?)",
                         (f"p{i}", f"{ym}-{10 + i}T12:00:00", amt, "cash", sid, n, role, cat_, typ))
    main.con.commit()


def test_payrun_formulas_follow_the_sheet(client):
    from app import payrun
    assert payrun.rnd(2.5) == 3 and payrun.rnd(-2.5) == -3 and payrun.rnd(2.4999) == 2          # Excel ROUND
    _payrun_setup()
    f1 = [dict(name="Іванов Іван", adv_card=1000, sal_card=1000, taxes=300), dict(name="Нонік Анна", adv_card=1000, sal_card=1000, taxes=300),
          dict(name="Петрова Ольга", adv_card=3465, sal_card=3465, taxes=2070)]
    payrun.save_f1(main.con, "2026-09", f1, "file", "t.xlsx", "Бухгалтер")
    payrun.save_adj(main.con, "2026-09", {"Петрова Ольга|Адміністратори": dict(hours=100, shifts=10, retail=1000, fines=50, fines_note="запізнення")})
    rid = payrun.create_run(main.con, "2026-09", "Бухгалтер")
    run = payrun.get_run(main.con, rid)
    by = {r["name"]: r for r in run["result"]["rows"]}
    assert by["Іванов Іван"]["gross"] == 4000 + 100                      # 40% of 10 000 till + 10% of 1 000 retail
    assert by["Нонік Анна"]["gross"] == 2000 + 5000                      # 40% of 5 000 + the monthly extra of the nail head
    assert by["Петрова Ольга"]["gross"] == 7000 + 600 + 100              # 70 x 100 h + 4% of 15 000 (all shifts) + 10% of 1 000 retail
    assert by["Петрова Ольга"]["to_pay"] == 7700 - 2070 - 3465 - 3465 - 50 == -1350 + 0 and run["status"] in ("warn", "error")   # overpaid -> flagged
    assert any(c["code"] == "C5" and c["status"] == "warn" for c in run["checks"])
    assert any(c["code"] == "C1" and c["status"] == "ok" for c in run["checks"])                  # second method agrees
    t = run["result"]["totals"]
    assert t["gross"] == sum(r["gross"] for r in run["result"]["rows"])


def test_payrun_needs_accountants_data_first(client):
    from app import payrun
    _payrun_setup()
    import pytest
    with pytest.raises(payrun.PayrunError):
        payrun.create_run(main.con, "2026-09", "x")
    r = client.post("/payrun/run", data={"month": "2026-09"}, follow_redirects=True)
    assert "спочатку завантажте дані" in r.text.lower()
    assert main.con.execute("SELECT COUNT(*) FROM pay_runs").fetchone()[0] == 0
    with pytest.raises(payrun.PayrunError):                              # the running month cannot be accrued
        payrun.save_f1(main.con, "2099-01", [dict(name="Іванов Іван", adv_card=1)], "file", "x", "x")
        payrun.create_run(main.con, "2099-01", "x")


def test_payrun_checks_catch_unknown_people_and_missing_hours(client):
    from app import payrun
    _payrun_setup()
    payrun.save_f1(main.con, "2026-09", [dict(name="Невідомий Хтось", adv_card=100, sal_card=100), dict(name="Іванов Іван", adv_card=10, sal_card=10)], "file", "t.xlsx", "x")
    run = payrun.get_run(main.con, payrun.create_run(main.con, "2026-09", "x"))
    st = {c["code"]: c["status"] for c in run["checks"]}
    assert run["status"] == "error" and st["B1"] == "error" and st["B4"] == "error"       # unknown person; administrator without hours
    assert "Невідомий Хтось" in next(c for c in run["checks"] if c["code"] == "B1")["detail"]


def test_payrun_reads_accountants_excel_and_exports(client):
    from openpyxl import Workbook
    import io
    from app import payrun
    wb = Workbook()
    ws = wb.active
    ws.title = "Вересень 2026"
    ws.append(["Прізвище, ім'я", "Аванс Ф-1", "ЗП 1-форма", "Відпускні", "Лікарняні"])
    ws.append(["Іванов Іван", 3000, 3500, 1200, 0])
    ws.append(["Разом", 3000, 3500, 1200, 0])
    buf = io.BytesIO()
    wb.save(buf)
    rows = payrun.parse_f1(buf.getvalue(), "2026-09")
    assert rows == [dict(name="Іванов Іван", adv_card=3000.0, sal_card=3500.0, vacation=1200.0, sick=0.0, taxes=0.0, maternity=0.0)]
    r = client.post("/payrun/upload", data={"month": "2026-09"}, files={"file": ("f1.xlsx", buf.getvalue(), "application/octet-stream")}, follow_redirects=True)
    assert "Файл прийнято" in r.text and payrun.load_inputs(main.con, "2026-09")["f1"][0]["vacation"] == 1200.0
    _payrun_setup()
    rid = payrun.create_run(main.con, "2026-09", "x")
    x = client.get(f"/payrun/{rid}/xlsx")
    assert x.status_code == 200 and x.content[:2] == b"PK"
    assert "Нарахування ЗП за вересень 2026" in client.get(f"/payrun/{rid}").text and "Самоперевірка" in client.get(f"/payrun/{rid}").text


def test_payrun_visit_marks_move_money_between_masters(client):
    from app import payrun
    _payrun_setup()
    people = payrun.roster(main.con)
    assert payrun.parse_mark("#сертифікат 880", people)["kind"] == "cert" and payrun.parse_mark("#сертифікат 880", people)["amount"] == 880
    assert payrun.parse_mark("#бали", people)["amount"] is None
    assert payrun.parse_mark("#подарунок", people)["kind"] == "gift"
    assert payrun.parse_mark("клієнт чекав 2:30", people) is None
    m = payrun.parse_mark("900грн переробка після Іванова", people)
    assert m["kind"] == "rework" and m["amount"] == 900 and m["other"]["name"] == "Іванов Іван"
    m = payrun.parse_mark("#переробка Іванов 700", people)
    assert m["amount"] == 700 and m["other"]["name"] == "Іванов Іван"
    visits = [(1, "2026-09-10", "Нонік Анна", 1, "#переробка Іванов 700", 80000, 0), (2, "2026-09-11", "Іванов Іван", 1, "#сертифікат", 50000, 20000),
              (3, "2026-09-12", "Іванов Іван", 1, "", 90000, 0), (4, "2026-09-13", "Іванов Іван", 0, "", 90000, 0)]
    for rid, day, who, att, com, first, paid in visits:
        main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(?,?,?,?,?,?,?,0,'x')",
                         (rid, day, who, att, com, first, paid))
    ef = payrun.visit_effects(main.con, "2026-09", people)
    assert ef["per"] == {"Нонік Анна": 700, "Іванов Іван": -700 + 300}                  # rework moves 700; the certificate adds the unpaid 300
    assert len(ef["pending"]) == 1 and ef["pending"][0]["day"] == "2026-09-12"           # unmarked free visit is flagged; the no-show is not
    assert ef["unresolved"] == []
    payrun.save_f1(main.con, "2026-09", [dict(name="Іванов Іван", adv_card=0, sal_card=0, taxes=0, vacation=0, sick=0, maternity=0)], "file", "t.xlsx", "Бухгалтер")
    page = client.get("/payrun?month=2026-09")
    assert page.status_code == 200 and "Потрібен коментар" in page.text and "переробка" in page.text

    d = payrun.parse_mark("Рикова25, постійна клієнтка", people)
    assert d["kind"] == "discount" and d["pct"] == 25 and payrun.parse_mark("Рикова", people) is None
    main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(9,'2026-09-14','Іванов Іван',1,'Рикова25',100000,75000,0,'x')")
    assert payrun.visit_effects(main.con, "2026-09", people)["per"]["Іванов Іван"] == -700 + 300 + 250          # 750 paid -> counted as 1000

    assert payrun.parse_mark("#бонуси 120", people)["kind"] == "points"
    from app import control
    from datetime import date
    keys = [f["key"] for f in control.check_visits(main.con, date(2026, 10, 5))]
    assert "visit:3" in keys and "visit:4" not in keys and "visit:1" not in keys          # unmarked free visit flagged, no-show and marked visits not

    assert payrun.parse_mark("сертифікат є, зняття зв лак", people)["kind"] == "cert"
    r = payrun.parse_mark("переробка Іванов", people)
    assert r["kind"] == "rework" and r["other"]["name"] == "Іванов Іван"
    assert payrun.parse_mark("переробка", people)["other"] == "self"                     # nobody named: redone after herself
    assert payrun.parse_mark("переробка після Ксенії", people)["other"] is None         # a name that is not found -> shown in Control
    assert payrun.parse_mark("блогер (по бартеру)", people)["kind"] == "barter" and payrun.parse_mark("відмовився оплачувати", people)["kind"] == "refuse"
    for rid, who, com, first, paid in ((20, "Нонік Анна", "блогер (по бартеру )", 180000, 0), (21, "Нонік Анна", "відмовився оплачувати", 50000, 0)):
        main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(?,?,?,1,?,?,?,0,'x')", (rid, "2026-09-15", who, com, first, paid))
    ef = payrun.visit_effects(main.con, "2026-09", people)
    assert ef["per"]["Нонік Анна"] == 700 + 1800 and not [x for x in ef["pending"] if x["rid"] in (20, 21)]       # barter pays the percentage, a refusal does not

    main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(30,'2026-10-03','Іванов Іван',1,'клієнт скаржиться, відмовився оплачувати',50000,0,0,'Стрижка 500→0')")
    fs = {f["key"]: f for f in control.check_visits(main.con, date(2026, 10, 5))}
    assert fs["conflict:30"]["sev"] == "high" and "відсоток не нараховується" in fs["conflict:30"]["detail"]
    assert all(len(f["detail"].split()) <= 51 and "Допишіть" not in f["detail"] for f in fs.values())
    main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(40,'2026-09-16','Нонік Анна',1,'',100000,0,0,'Манікюр 1000→0')")
    main.con.execute("INSERT INTO alteg_loyalty(id,created,visit_id,record_id,type_id,type_title,amount) VALUES(1,'2026-09-16T10:00:00',1,40,8,'Debit from gift card',1000)")
    main.con.execute("INSERT INTO alteg_loyalty(id,created,visit_id,record_id,type_id,type_title,amount) VALUES(2,'2026-09-16T10:00:00',1,9999,8,'Debit from gift card',777)")   # other salon of the chain
    ef = payrun.visit_effects(main.con, "2026-09", people)
    assert ef["per"]["Нонік Анна"] == 700 + 1800 + 1000 and not [x for x in ef["pending"] if x["rid"] == 40]       # certificate from the loyalty block, no comment needed

    main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(50,'2026-09-17','Нонік Анна',1,'переробка',100000,0,0,'Манікюр 1000→0')")
    ef = payrun.visit_effects(main.con, "2026-09", people)
    assert ef["per"]["Нонік Анна"] == 700 + 1800 + 1000 and not [x for x in ef["pending"] + ef["unresolved"] if x["rid"] == 50]   # self-rework: nothing moves, nothing flagged


def test_admin_self_registration_by_link_needs_owner_approval(client):
    r = client.post("/users/join/new", follow_redirects=True)
    token = main.get_setting(main.con, "join_token")
    assert token and f"/join/{token}" in client.get("/users").text
    anon = TestClient(main.app, base_url="http://testserver")
    assert "недійсне" in anon.get("/join/wrong").text                                         # wrong link
    ok = dict(name="Олена Петренко", phone="0671234567", login="Olena.P", email="Olena@Mail.ua", password="Secret123x", password2="Secret123x")
    bad = anon.post(f"/join/{token}", data=dict(ok, password2="other"))
    assert "не збігаються" in bad.text and main.con.execute("SELECT COUNT(*) FROM reg_requests").fetchone()[0] == 0
    sent = anon.post(f"/join/{token}", data=ok)
    assert "Запит надіслано" in sent.text
    row = main.con.execute("SELECT * FROM reg_requests").fetchone()
    assert row["status"] == "pending" and row["phone"] == "+380671234567" and row["login"] == "olena.p" and "Secret123x" not in row["pw_hash"]
    assert main.con.execute("SELECT COUNT(*) FROM users WHERE login='olena.p'").fetchone()[0] == 0     # no access yet
    wait = anon.post("/login", data={"email": "olena.p", "password": "Secret123x"}, follow_redirects=True)
    assert "очікує підтвердження" in wait.text
    dup = anon.post(f"/join/{token}", data=dict(ok, email="x@y.ua"))
    assert "зайняті" in dup.text                                                                  # login taken by the pending request
    client.post(f"/users/requests/{row['id']}/approve")
    u = main.con.execute("SELECT * FROM users WHERE login='olena.p'").fetchone()
    assert u["role"] == "admin" and u["perms"] == "" and u["must_change"] == 0 and u["phone"] == "+380671234567"
    for who in ("olena.p", "olena@mail.ua"):                                                      # login by login or by email
        a2 = TestClient(main.app, base_url="http://testserver")
        assert a2.post("/login", data={"email": who, "password": "Secret123x"}, follow_redirects=False).status_code == 303
        assert a2.get("/users", follow_redirects=False).status_code == 403                           # admin cannot manage users
    client.post("/users/join/off")
    assert "недійсне" in anon.get(f"/join/{token}").text


def test_administrator_is_limited_and_deletions_reach_control(client):
    c0 = main.con
    till, safe = accid("Каса салон"), accid("Сейф")
    client.post("/users", data={"name": "Адмін Тест", "email": "adm@x.ua", "role": "admin", "password": "Admin1234x"})
    c0.execute("UPDATE users SET must_change=0 WHERE email='adm@x.ua'"); c0.commit()
    a = TestClient(main.app, base_url="http://testserver")
    assert a.post("/login", data={"email": "adm@x.ua", "password": "Admin1234x"}, follow_redirects=False).status_code == 303
    home = a.get("/").text
    assert "Каса салон" in home and "Всього грошей" not in home and "Сейф" not in home
    for path in ("/api/balances", "/api/cash", "/api/report", "/reports", "/cash", "/categories", "/counterparties", "/accounts", "/control", "/payrun", "/pl", "/users", "/transactions/export.csv"):
        assert a.get(path, follow_redirects=False).status_code == 403, path
    a.post("/transactions/new", data={"kind": "expense", "account_id": till, "amount": "100", "occurred_at": "2026-11-01T10:00", "description": "Мої витрати тест"})
    mine = c0.execute("SELECT id FROM transactions WHERE description='Мої витрати тест'").fetchone()["id"]
    a.post("/transactions/new", data={"kind": "expense", "account_id": accid("ФОП 1"), "amount": "5", "occurred_at": "2026-11-01T10:00", "description": "x"})
    assert c0.execute("SELECT COUNT(*) FROM transactions WHERE description='x'").fetchone()[0] == 0          # not from a bank account
    client.post("/transactions/new", data={"kind": "expense", "account_id": till, "amount": "50", "occurred_at": "2026-11-01T11:00", "description": "Чужа операція"})
    other = c0.execute("SELECT id FROM transactions WHERE description='Чужа операція'").fetchone()["id"]
    assert a.post(f"/transactions/{other}/delete", data={"reason": "не моє, але видалю"}).status_code == 403
    assert a.get(f"/transactions/{other}").status_code == 403
    a.post(f"/transactions/{mine}/delete", data={"reason": "помилково внесла"})
    assert c0.execute("SELECT deleted_at FROM transactions WHERE id=?", (mine,)).fetchone()["deleted_at"]
    from app import control
    fs = [f for f in control.check_admin_deletes(c0)]
    assert fs and fs[0]["sev"] == "high" and "помилково внесла" in fs[0]["detail"]
    assert a.post(f"/transactions/{mine}/restore", data={"reason": "повернути назад"}).status_code == 403    # only the owner restores
    from datetime import timedelta
    for days, text in ((30, "Давня операція 30"), (70, "Давня операція 70")):
        client.post("/transactions/new", data={"kind": "expense", "account_id": till, "amount": "20", "occurred_at": (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT10:00"), "description": text})
    lst = a.get("/transactions").text
    assert "Давня операція 30" in lst and "Давня операція 70" not in lst                              # 60 days of history
    old = c0.execute("SELECT id FROM transactions WHERE description='Давня операція 30'").fetchone()["id"]
    assert a.post(f"/transactions/{old}/delete", data={"reason": "спроба видалити"}).status_code == 403
    a.post("/transactions/new", data={"kind": "transfer", "account_id": safe, "to_account_id": till, "amount": "300", "occurred_at": "2026-11-01T12:00", "description": "Поповнення каси"})
    assert c0.execute("SELECT COUNT(*) FROM transactions WHERE description='Поповнення каси' AND to_account_id=?", (till,)).fetchone()[0] == 1   # money into the till is allowed


def test_payrun_page_survives_file_without_some_columns(client):
    from app import payrun
    _payrun_setup()
    payrun.save_f1(main.con, "2026-10", [dict(name="Іванов Іван", taxes=810.0)], "file", "x.xlsx", "Бухгалтер")        # a file that has only a taxes column
    page = client.get("/payrun?month=2026-10")
    assert page.status_code == 200 and "Іванов" not in "" and payrun.load_inputs(main.con, "2026-10")["f1"][0]["adv_card"] == 0


def test_admin_hours_form_keeps_other_extra_data(client):
    from app import payrun
    _payrun_setup()
    payrun.save_f1(main.con, "2026-09", [dict(name="Іванов Іван", adv_card=0, sal_card=0, taxes=0, vacation=0, sick=0, maternity=0)], "file", "t.xlsx", "Бухгалтер")
    pid = main.con.execute("SELECT id FROM pay_people WHERE name='Петрова Ольга'").fetchone()["id"]
    iid = main.con.execute("SELECT id FROM pay_people WHERE name='Іванов Іван'").fetchone()["id"]
    client.post("/payrun/adjust", data={"month": "2026-09", f"{iid}_fines": "50", f"{iid}_fines_note": "запізнення"})
    page = client.get("/payrun?month=2026-09")
    assert "Години й зміни адміністраторів" in page.text and "потрібно заповнити" in page.text
    client.post("/payrun/admins", data={"month": "2026-09", f"{pid}_hours": "136", f"{pid}_shifts": "14"})
    adj = payrun.load_inputs(main.con, "2026-09")["adj"]
    assert adj["Петрова Ольга|Адміністратори"] == {"hours": 136.0, "shifts": 14.0} and adj["Іванов Іван|Перукарі"]["fines"] == 50.0
    client.post("/payrun/adjust", data={"month": "2026-09", f"{iid}_fines": "70"})                       # the big form must not wipe the hours
    adj = payrun.load_inputs(main.con, "2026-09")["adj"]
    assert adj["Петрова Ольга|Адміністратори"]["hours"] == 136.0 and adj["Іванов Іван|Перукарі"]["fines"] == 70.0
    assert "заповнено" in client.get("/payrun?month=2026-09").text


def test_goods_sales_by_seller_exclude_certificates_and_feed_retail(client):
    from app import payrun
    _payrun_setup()
    main.con.execute("INSERT INTO pay_people(name,section,kind,alias) VALUES('Банцер Мирослава','Адміністратори','admin','мирослава')")
    for i, (who, title, cost, cert) in enumerate((("Іванов Іван", "Шампунь", 100000, 0), ("Мирослава", "Спрей", 50000, 0), ("Мирослава", "СЕРТИФИКАТ на 1000 грн", 100000, 1), ("Напомнить", "Крем", 30000, 0))):
        main.con.execute("INSERT INTO alteg_goods(id,day,master_name,title,qty,cost,certificate) VALUES(?,?,?,?,1,?,?)", (i + 1, "2026-09-10", who, title, cost, cert))
    people = payrun.roster(main.con)
    s = payrun.seller_sales(main.con, "2026-09", people)
    assert s["Іванов Іван"] == 1000 and s["Банцер Мирослава"] == 500 and s["__unknown__"] == {"Напомнить": 300}      # certificate not counted
    assert payrun.seller_sales(main.con, "2026-08", people) is None                                                  # month not loaded: old behaviour


def test_director_role_works_but_cannot_manage(client):
    from app import payrun, control
    c0 = main.con
    till = accid("Каса салон")
    client.post("/users", data={"name": "Директор Тест", "email": "dir@x.ua", "role": "director", "password": "Direct1234x"})
    c0.execute("UPDATE users SET must_change=0 WHERE email='dir@x.ua'"); c0.commit()
    d = TestClient(main.app, base_url="http://testserver")
    assert d.post("/login", data={"email": "dir@x.ua", "password": "Direct1234x"}, follow_redirects=False).status_code == 303
    for path in ("/", "/reports", "/cash", "/pl", "/payroll", "/credits", "/control", "/payrun", "/accounts", "/categories"):
        assert d.get(path, follow_redirects=False).status_code == 200, path          # sees everything, balances of every account included
    assert "Сейф" in d.get("/").text
    for path in ("/users", "/activity", "/edits"):
        assert d.get(path, follow_redirects=False).status_code == 403, path          # but cannot manage
    assert d.post("/accounts", data={"name": "x", "kind": "cash", "source": "manual"}).status_code == 403
    assert d.post("/categories", data={"name": "x", "kind": "expense"}).status_code == 403
    assert d.post("/users/join/new").status_code == 403
    d.post("/transactions/new", data={"kind": "expense", "account_id": till, "amount": "10", "occurred_at": "2026-11-01T10:00", "description": "Директорська витрата"})
    mine = c0.execute("SELECT id FROM transactions WHERE description='Директорська витрата'").fetchone()["id"]
    client.post("/transactions/new", data={"kind": "expense", "account_id": till, "amount": "20", "occurred_at": "2026-11-01T11:00", "description": "Чужа"})
    other = c0.execute("SELECT id FROM transactions WHERE description='Чужа'").fetchone()["id"]
    assert d.get(f"/transactions/{other}").status_code == 200                                        # the director edits any operation
    d.post(f"/transactions/{other}", data={"kind": "expense", "account_id": till, "amount": "25", "occurred_at": "2026-11-01T11:00", "description": "Чужа", "reason": "уточнила суму"})
    assert c0.execute("SELECT amount FROM transactions WHERE id=?", (other,)).fetchone()["amount"] == 2500
    assert "Директор Тест" in client.get(f"/transactions/{other}").text                              # and the change is attributed to her
    d.post(f"/transactions/{other}/delete", data={"reason": "не моя операція"})                        # deleting is still only a request to the owner
    assert c0.execute("SELECT deleted_at FROM transactions WHERE id=?", (other,)).fetchone()["deleted_at"] is None
    c0.execute("UPDATE del_requests SET status='done' WHERE tx_id=?", (other,)); c0.commit()
    d.post(f"/transactions/{mine}/delete", data={"reason": "внесла помилково"})
    assert c0.execute("SELECT deleted_at FROM transactions WHERE id=?", (mine,)).fetchone()["deleted_at"] is None          # not deleted: only a request
    assert c0.execute("SELECT COUNT(*) FROM del_requests WHERE tx_id=? AND status='pending'", (mine,)).fetchone()[0] == 1
    fs = {f["key"]: f for f in control.check_director(c0)}
    assert any(k.startswith("delreq:") for k in fs)
    client.post(f"/transactions/{mine}/delete", data={"reason": "підтверджую запит"})                                         # the owner deletes
    assert not list(control.check_director(c0))
    _payrun_setup()
    payrun.save_f1(c0, "2026-09", [dict(name="Іванов Іван", adv_card=0, sal_card=0, taxes=0, vacation=0, sick=0, maternity=0)], "file", "t.xlsx", "Директор")
    rid = payrun.create_run(c0, "2026-09", "Директор Тест")
    assert any(k.startswith("runok:") for k in (f["key"] for f in control.check_director(c0)))        # waits for the owner's approval
    assert d.post(f"/payrun/{rid}/approve").status_code == 403
    client.post(f"/payrun/{rid}/approve")
    assert c0.execute("SELECT approved_by FROM pay_runs WHERE id=?", (rid,)).fetchone()["approved_by"] == "Власник"
    assert d.post("/payrun/people", data={"name": "Х", "section": "Перукарі", "kind": "master"}).status_code == 403


def test_payrun_deduction_for_purchases_and_cosmetologist_certificate(client):
    from app import payrun
    _payrun_setup()
    main.con.execute("INSERT INTO pay_people(name,section,kind) VALUES('Косметолог Тест','Косметолог','cosm')")
    main.con.execute("INSERT INTO alteg_pay(external_id,occurred_at,amount,method,staff_id,staff_name,staff_role,category_title,item_type) VALUES('c1','2026-09-12T12:00:00',100000,'cash',9,'Косметолог Тест','Косметолог','Косметологія','service')")
    main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(77,'2026-09-13','Косметолог Тест',1,'',100000,0,0,'x')")
    main.con.execute("INSERT INTO alteg_loyalty(id,created,visit_id,record_id,type_id,type_title,amount) VALUES(5,'2026-09-13T10:00:00',1,77,8,'Debit from gift card',1000)")
    payrun.save_f1(main.con, "2026-09", [dict(name="Іванов Іван", adv_card=0, sal_card=0, taxes=0, vacation=0, sick=0, maternity=0)], "file", "t.xlsx", "Бухгалтер")
    iid = main.con.execute("SELECT id FROM pay_people WHERE name='Іванов Іван'").fetchone()["id"]
    client.post("/payrun/adjust", data={"month": "2026-09", f"{iid}_deduct": "450", f"{iid}_deduct_note": "футболка"})
    rid = payrun.create_run(main.con, "2026-09", "Бухгалтер")
    by = {r["name"]: r for r in payrun.get_run(main.con, rid)["result"]["rows"]}
    assert by["Іванов Іван"]["deduct"] == 450 and by["Іванов Іван"]["to_pay"] == by["Іванов Іван"]["gross"] - 450 and by["Іванов Іван"]["cost"] == by["Іванов Іван"]["gross"]
    assert by["Косметолог Тест"]["cash"] == 2000 and by["Косметолог Тест"]["gross"] == 700            # 1000 + 1000 certificate, 35% of cosmetology
    assert client.get(f"/payrun/{rid}").status_code == 200


def test_owner_can_delete_unapproved_payroll_runs(client):
    from app import payrun
    _payrun_setup()
    payrun.save_f1(main.con, "2026-09", [dict(name="Іванов Іван", adv_card=0, sal_card=0, taxes=0, vacation=0, sick=0, maternity=0)], "file", "t.xlsx", "Бухгалтер")
    ids = [payrun.create_run(main.con, "2026-09", "Бухгалтер") for _ in range(4)]
    client.post(f"/payrun/{ids[3]}/approve")
    client.post(f"/payrun/{ids[0]}/delete")
    assert main.con.execute("SELECT COUNT(*) FROM pay_runs WHERE id=?", (ids[0],)).fetchone()[0] == 0
    client.post(f"/payrun/{ids[3]}/delete")                                                           # approved: stays
    assert main.con.execute("SELECT COUNT(*) FROM pay_runs WHERE id=?", (ids[3],)).fetchone()[0] == 1
    client.post("/payrun/cleanup", data={"month": "2026-09"})                                           # ids[1], ids[2] are old and not approved
    left = {r[0] for r in main.con.execute("SELECT id FROM pay_runs")}
    assert left == {ids[3]}
    adm = TestClient(main.app, base_url="http://testserver")
    main.con.execute("INSERT INTO users(email,name,role,pw_hash) VALUES('acc@x.ua','Бух','accountant',?)", (main.hash_password("Accountant12x"),)); main.con.commit()
    adm.post("/login", data={"email": "acc@x.ua", "password": "Accountant12x"})
    assert adm.post(f"/payrun/{ids[3]}/delete").status_code == 403 and adm.post("/payrun/cleanup", data={"month": "2026-09"}).status_code == 403

    client.post(f"/payrun/{ids[3]}/unapprove")                                                         # the owner can withdraw an approval, then delete
    assert main.con.execute("SELECT approved_by FROM pay_runs WHERE id=?", (ids[3],)).fetchone()["approved_by"] == ""
    client.post(f"/payrun/{ids[3]}/delete")
    assert main.con.execute("SELECT COUNT(*) FROM pay_runs").fetchone()[0] == 0


def test_transaction_shows_who_made_it(client):
    c0 = main.con
    till = accid("Каса салон")
    client.post("/users", data={"name": "Адмін Олена", "email": "ol@x.ua", "role": "admin", "title": "Старший адміністратор", "password": "Admin1234x"})
    c0.execute("UPDATE users SET must_change=0 WHERE email='ol@x.ua'"); c0.commit()
    a = TestClient(main.app, base_url="http://testserver")
    a.post("/login", data={"email": "ol@x.ua", "password": "Admin1234x"})
    a.post("/transactions/new", data={"kind": "expense", "account_id": till, "amount": "77", "occurred_at": datetime.now(config.KYIV).strftime("%Y-%m-%dT10:00"), "description": "Витрата для атрибуції"})
    tid = c0.execute("SELECT id FROM transactions WHERE description='Витрата для атрибуції'").fetchone()["id"]
    page = client.get(f"/transactions/{tid}").text
    assert "Хто провів цю операцію" in page and "Адмін Олена" in page and "Старший адміністратор" in page and "Адміністратор" in page
    assert "Адмін Олена" in client.get("/").text                                     # the author is visible on the dashboard row too
    a.post(f"/transactions/{tid}", data={"kind": "expense", "account_id": till, "amount": "80", "occurred_at": datetime.now(config.KYIV).strftime("%Y-%m-%dT10:00"), "description": "Витрата для атрибуції", "reason": "поправила суму"})
    assert "остання дія: змінено" in client.get(f"/transactions/{tid}").text


def test_director_changes_category_of_any_operation_inline(client):
    c0 = main.con
    till = accid("Каса салон")
    client.post("/users", data={"name": "Директор Кат", "email": "dk@x.ua", "role": "director", "password": "Direct1234x"})
    c0.execute("UPDATE users SET must_change=0 WHERE email='dk@x.ua'"); c0.commit()
    d = TestClient(main.app, base_url="http://testserver")
    d.post("/login", data={"email": "dk@x.ua", "password": "Direct1234x"})
    tid = main.insert_tx(c0, account_id=till, kind="expense", amount=153600, occurred_at="2026-11-05T17:17:00", description="товар в роботу", source="alteg", external_id="alteg:1")
    c0.commit()                                                                                       # arrives from Alteg: nobody "owns" it
    k = c0.execute("SELECT id FROM categories WHERE kind='expense' AND name='Матеріал в роботу'").fetchone() or c0.execute("SELECT id FROM categories WHERE kind='expense' LIMIT 1").fetchone()
    r = d.post(f"/transactions/{tid}/category", data={"category_id": k["id"]})
    assert r.status_code == 200 and c0.execute("SELECT category_id FROM transactions WHERE id=?", (tid,)).fetchone()["category_id"] == k["id"]
    who = c0.execute("SELECT u.name FROM audit a JOIN users u ON u.id=a.user_id WHERE a.tx_id=? AND a.action='update'", (tid,)).fetchone()
    assert who["name"] == "Директор Кат"                                                               # logged with her name


def test_daily_monitor_records_errors_and_reports_status(client):
    from app import monitor, control
    c0 = main.con
    assert monitor.run(c0)["ok"] is True
    anon = TestClient(main.app, base_url="http://testserver")
    assert anon.get("/status").json() == {"ok": True, "checked_at": monitor.last(c0)["at"], "problems": []}
    client.post("/users", data={"name": "Директор М", "email": "dm@x.ua", "role": "director", "password": "Direct1234x"})
    c0.execute("UPDATE users SET must_change=0 WHERE email='dm@x.ua'"); c0.commit()
    d = TestClient(main.app, base_url="http://testserver")
    d.post("/login", data={"email": "dm@x.ua", "password": "Direct1234x"})
    assert d.get("/users").status_code == 403                                   # a refusal for a director is recorded...
    c0.execute("INSERT INTO app_errors(at,status,method,path,user_name,role) VALUES(?,?,?,?,?,?)", (main.now_local(), 500, "GET", "/reports", "", ""))
    c0.commit()
    res = monitor.run(c0)
    codes = {p["code"] for p in res["problems"]}
    assert res["ok"] is False and {"denied", "err5xx"} <= codes                 # ...and flagged, with the server error too
    assert anon.get("/status").json()["ok"] is False
    assert any(f["key"].startswith("sys:") for f in control.check_system(c0))
    c0.execute("DELETE FROM app_errors"); c0.commit()
    assert monitor.run(c0)["ok"] is True


def test_cash_advances_window_ends_on_the_6th_and_counts_early_salary(client):
    from app import payrun
    _payrun_setup()
    main.con.execute("INSERT INTO pay_people(name,section,kind,fixed) VALUES('Фіксов Федір','Інші працівники','fixed',800000)")
    till = accid("Каса салон")
    cat_id = main.con.execute("SELECT id FROM categories WHERE name='Зарплата'").fetchone()["id"]
    for day, amt, txt in (("2026-09-05", 100, "аванс Іванов"),                       # before the 8th: belongs to August
                          ("2026-09-20", 1000, "аванс Іванов"),                      # counted
                          ("2026-10-05", 5000, "зарплата за вересень Іванов"),       # paid before the 7th: an advance
                          ("2026-09-10", 700, "зарплата за серпень Іванов"),         # another month
                          ("2026-10-06", 2000, "Нонік Анна"),                        # last day of the window, no word «аванс»
                          ("2026-10-07", 9000, "Іванов"),                            # the payout day itself
                          ("2026-09-15", 3360, "зп прибиральниці"),                  # no person
                          ("2026-09-16", 8000, "Фіксов Федір"),                      # fixed staff
                          ("2026-09-18", 400, "Петрова Ольга аванс")):               # administrator
        main.con.execute("INSERT INTO transactions(account_id,kind,amount,occurred_at,description,category_id,source,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (till, "expense", amt * 100, day + "T12:00:00", txt, cat_id, "alteg", "2026-11-01T00:00:00", "2026-11-01T00:00:00"))
    main.con.commit()
    people = payrun.roster(main.con)
    adv = payrun.cash_advances(main.con, "2026-09", people)
    assert adv["per"] == {"Іванов Іван": 600000, "Нонік Анна": 200000, "Петрова Ольга": 40000} and adv["total"] == 840000 and adv["unmatched"] == []


def test_runs_list_shows_approve_button_to_owner_for_latest_version(client):
    from app import payrun
    _payrun_setup()
    payrun.save_f1(main.con, "2026-09", [dict(name="Іванов Іван", adv_card=0, sal_card=0, taxes=0, vacation=0, sick=0, maternity=0)], "file", "t.xlsx", "Бухгалтер")
    r1 = payrun.create_run(main.con, "2026-09", "Бухгалтер")
    r2 = payrun.create_run(main.con, "2026-09", "Бухгалтер")
    page = client.get("/payrun?month=2026-09").text
    assert f'/payrun/{r2}/approve' in page and f'/payrun/{r1}/approve' not in page          # only the newest version can be approved
    client.post(f"/payrun/{r2}/approve")
    assert f'/payrun/{r2}/approve' not in client.get("/payrun?month=2026-09").text


def test_old_approved_versions_can_be_deleted_latest_approved_stays(client):
    from app import payrun
    _payrun_setup()
    payrun.save_f1(main.con, "2026-09", [dict(name="Іванов Іван", adv_card=0, sal_card=0, taxes=0, vacation=0, sick=0, maternity=0)], "file", "t.xlsx", "Бухгалтер")
    old, new = payrun.create_run(main.con, "2026-09", "Б"), payrun.create_run(main.con, "2026-09", "Б")
    client.post(f"/payrun/{old}/approve")                                                         # approved version v1 (will be refused: it is not the latest)
    main.con.execute("UPDATE pay_runs SET approved_by='Власник' WHERE id=?", (old,)); main.con.commit()
    page = client.get("/payrun?month=2026-09").text
    assert f"/payrun/{old}/delete" in page and f"/payrun/{new}/delete" in page                  # the old approved one can be deleted
    client.post(f"/payrun/{new}/approve")
    assert f"/payrun/{new}/delete" not in client.get("/payrun?month=2026-09").text               # the newest approved one is protected
    client.post(f"/payrun/{old}/delete")
    assert main.con.execute("SELECT COUNT(*) FROM pay_runs WHERE id=?", (old,)).fetchone()[0] == 0
    client.post(f"/payrun/{new}/delete")
    assert main.con.execute("SELECT COUNT(*) FROM pay_runs WHERE id=?", (new,)).fetchone()[0] == 1


def test_filter_panels_are_not_hidden_by_the_navigation_dropdown_style():
    css = open(f"{main.BASE_DIR}/static/style.css").read()
    assert "details.dd[open]>.ddp{opacity:1;visibility:visible" in css       # the nav's .ddp{opacity:0;visibility:hidden} once hid the filters


def test_transactions_page_has_custom_period_button(client):
    page = client.get("/transactions").text
    assert 'id="cr_btn"' in page and "Свій період" in page and 'id="cr_from"' in page
    custom = client.get("/transactions?date_from=2026-10-12&date_to=2026-11-05").text
    assert 'class="on"' in custom and "12.10.26 – 05.11.26" in custom                      # a range that is not a preset is shown on the button


# ---------- evening audit -> Telegram (20:30) ----------
def _audit_quiet(monkeypatch):
    from app import audit_bot
    monkeypatch.setattr(audit_bot, "fetch_storage", lambda cl, s, e: [])
    monkeypatch.setattr(audit_bot, "fetch_records", lambda cl, d: {})
    set_s = main.set_setting
    set_s(main.con, "audit_backfill", "done")
    main.con.execute("UPDATE accounts SET opening_balance=100000000")      # no negative balances in the fixtures
    main.con.commit()
    return audit_bot


def test_audit_flags_duplicates_missing_category_and_new_payee(client, monkeypatch):
    ab = _audit_quiet(monkeypatch)
    c0, till = main.con, accid("Каса салон")
    mat = c0.execute("SELECT id FROM categories WHERE kind='expense' AND name='Матеріал в роботу'").fetchone()["id"]
    for t in ("10:00:00", "10:05:00"):
        main.insert_tx(c0, account_id=till, kind="expense", amount=320000, occurred_at=f"2026-12-05T{t}", description="закупівля фарби", category_id=mat)
    main.insert_tx(c0, account_id=till, kind="expense", amount=45000, occurred_at="2026-12-05T12:10:00", description="щось купили")      # no category
    main.insert_tx(c0, account_id=till, kind="expense", amount=500000, occurred_at="2026-12-05T13:00:00", description="нова компанія", counterparty="ТОВ Невідомий", category_id=mat)
    c0.commit()
    text = ab.build(c0, "2026-12-05", client=object())
    assert "🔁 Дубль ×2" in text and "❓ Без категорії" in text and "🆕 Новий отримувач" in text and "ТОВ Невідомий" in text
    assert text.startswith("🔎 Аудит 05.12.2026: зауважень")


def test_audit_clean_day_says_no_remarks(client, monkeypatch):
    ab = _audit_quiet(monkeypatch)
    c0, till = main.con, accid("Каса салон")
    mat = c0.execute("SELECT id FROM categories WHERE kind='expense' AND name='Матеріал в роботу'").fetchone()["id"]
    main.insert_tx(c0, account_id=till, kind="expense", amount=120000, occurred_at="2026-12-05T11:00:00", description="матеріали для майстрів", category_id=mat)
    c0.commit()
    assert ab.build(c0, "2026-12-05", client=object()) == "сьогодні без зауважень"


def test_audit_flags_abnormal_procedure_cost(client, monkeypatch):
    ab = _audit_quiet(monkeypatch)
    c0 = main.con
    for i in range(8):                                                       # history: this service normally costs ≈470
        c0.execute("INSERT INTO audit_cost(row_id,day,record_id,service_id,service,good,cost) VALUES(?,?,?,?,?,?,?)",
                   (100 + i, f"2026-11-{10 + i}", 500 + i, 7, "Фарбування мелір", "шампунь", 470 + i))
    c0.commit()
    row = {"id": 900, "type_id": 2, "create_date": "2026-12-05T14:30:00+0400", "record_id": 77, "cost": 13500, "amount": -1,
           "service": {"id": 7, "title": "Фарбування мелір"}, "good": {"title": "шампунь матрікс 1л"}}
    monkeypatch.setattr(ab, "fetch_storage", lambda cl, s, e: [row])
    monkeypatch.setattr(ab, "fetch_records", lambda cl, d: {77: {"id": 77, "date": "2026-12-05T14:30:00", "staff": "Овечкіна Ольга", "sv": {7: ("Фарбування мелір", 1950)}}})
    text = ab.build(c0, "2026-12-05", client=object())
    assert "🔴 Собівартість: 05.12 14:30 · Овечкіна Ольга · Фарбування мелір · 13 500 ₴ при ціні 1 950 ₴" in text and "шампунь матрікс" in text


def test_audit_scheduled_send_marks_day_and_token_is_encrypted(client, monkeypatch):
    from app import sync
    ab = _audit_quiet(monkeypatch)
    c0 = main.con
    assert not ab.configured(c0)
    ab.configure(c0, "123:SECRET", "555")
    assert ab.configured(c0) and "SECRET" not in main.get_setting(c0, "audit_tg_token")           # stored encrypted
    sent = []
    monkeypatch.setattr(ab, "send", lambda t, c, text, session=None: sent.append((t, c, text)))
    monkeypatch.setattr(sync, "sync_all", lambda con: None)
    when = datetime(2026, 12, 5, 20, 31, tzinfo=config.KYIV)
    assert ab.run_scheduled(c0, when) is True
    assert sent == [("123:SECRET", "555", "сьогодні без зауважень")] and main.get_setting(c0, "audit_day") == "2026-12-05"


def test_audit_telegram_send_splits_long_text():
    from app import audit_bot as ab
    calls = []

    class S:
        def post(self, url, json=None, timeout=0):
            calls.append(json["text"])
            return type("R", (), {"json": lambda self: {"ok": True}})()
    ab.send("t", "1", "\n".join(f"рядок {i} " + "x" * 80 for i in range(120)), session=S())
    assert len(calls) >= 3 and all(len(x) <= 4096 for x in calls)


def test_audit_zero_cost_write_offs_do_not_break_the_check(client, monkeypatch):
    ab = _audit_quiet(monkeypatch)
    row = {"id": 901, "type_id": 2, "create_date": "2026-12-05T14:30:00+0400", "record_id": 78, "cost": 0, "amount": -1,
           "service": {"id": 8, "title": "Пахви (жіночі)"}, "good": {"title": "серветка"}}
    monkeypatch.setattr(ab, "fetch_storage", lambda cl, s, e: [row])
    assert ab.build(main.con, "2026-12-05", client=object()) == "сьогодні без зауважень"


def test_audit_stays_silent_about_explained_cases(client, monkeypatch):
    """A split payment and a known payee written differently are investigated and not reported; real oddities still are."""
    ab = _audit_quiet(monkeypatch)
    c0, till = main.con, accid("Каса салон")
    mat = c0.execute("SELECT id FROM categories WHERE kind='expense' AND name='Матеріал в роботу'").fetchone()["id"]
    ids = [main.insert_tx(c0, account_id=till, kind="expense", amount=320000, occurred_at=f"2026-12-05T10:0{i}:00", description="закупівля фарби", category_id=mat) for i in (0, 5)]
    for i in ids:
        c0.execute("INSERT INTO audit(tx_id,action,at,note) VALUES(?,?,?,?)", (i, "edit", "2026-12-05T10:10:00", "Розділено на 2 частини"))
    main.insert_tx(c0, account_id=till, kind="expense", amount=500000, occurred_at="2026-12-01T09:00:00", description="Альтеджіо підписка", counterparty="Альтеджіо", category_id=mat)
    main.insert_tx(c0, account_id=till, kind="expense", amount=500000, occurred_at="2026-12-05T13:00:00", description="оплата", counterparty="ТОВ АЛТЕДЖІО ЮКРЕЙН", category_id=mat)
    c0.commit()
    assert ab.build(c0, "2026-12-05", client=object()) == "сьогодні без зауважень"
    main.insert_tx(c0, account_id=till, kind="expense", amount=90000, occurred_at="2026-12-05T23:30:00", description="щось", category_id=mat)
    c0.commit()
    assert "🌙 Нічна касова витрата" in ab.build(c0, "2026-12-05", client=object())


def test_audit_forward_button(client, monkeypatch):
    """Each finding is sent with «Переслати»; a click forwards the text to the administrators' chat (only from the owner)."""
    ab = _audit_quiet(monkeypatch)
    c0 = main.con
    ab.configure(c0, "123:SECRET", "555")
    calls = []
    updates = []

    class S:
        def post(self, url, json=None, timeout=0):
            m = url.rsplit("/", 1)[1]
            calls.append((m, json))
            res = updates if m == "getUpdates" else {}
            return type("R", (), {"json": lambda self: {"ok": True, "result": res if m == "getUpdates" else None}})()
    ab.send_item(c0, "123:SECRET", "555", "2026-12-05", "🔁 Дубль ×2: тест", session=S())
    sm = calls[-1][1]
    assert sm["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "fwd:1"
    updates[:] = [{"update_id": 1, "my_chat_member": {"chat": {"id": -100777, "type": "supergroup", "title": "Адміни"}, "from": {"id": 555},
                                                       "new_chat_member": {"status": "member"}}},
                  {"update_id": 2, "callback_query": {"id": "q", "from": {"id": 999}, "data": "fwd:1", "message": {"chat": {"id": 555}, "message_id": 5}}},
                  {"update_id": 3, "callback_query": {"id": "q2", "from": {"id": 555}, "data": "fwd:1", "message": {"chat": {"id": 555}, "message_id": 5}}}]
    assert ab.poll_buttons(c0, session=S()) == 1
    fwd = [j for m, j in calls if m == "sendMessage" and j["chat_id"] == "-100777"]
    assert len(fwd) == 1 and "Дубль ×2: тест" in fwd[0]["text"]
    assert main.get_setting(c0, "audit_tg_offset") == "4"

    ab.send_item(c0, "123:SECRET", "555", "2026-12-05", "Інша тестова знахідка", session=S())
    updates[:] = [
        {"update_id": update_id, "callback_query": {"id": query_id, "from": {"id": 555},
                                                   "data": data, "message": {"chat": {"id": 555}, "message_id": 6}}}
        for update_id, query_id, data in [
            (4, "done", "fwd:done"),
            (5, "bad", "fwd:invalid"),
            (6, "overflow", "fwd:9223372036854775808"),
            (7, "old", "fwd:1"),
            (8, "next", "fwd:2"),
        ]
    ]
    assert ab.poll_buttons(c0, session=S()) == 1
    fwd = [j for m, j in calls if m == "sendMessage" and j["chat_id"] == "-100777"]
    assert len(fwd) == 2
    assert "Інша тестова знахідка" in fwd[-1]["text"]
    answers = {j["callback_query_id"]: j["text"] for m, j in calls if m == "answerCallbackQuery"}
    assert answers["done"] == answers["old"] == "Вже переслано"
    assert answers["bad"] == answers["overflow"] == "Повідомлення не знайдено"
    assert answers["next"] == "Переслано ✅"
    assert main.get_setting(c0, "audit_tg_offset") == "9"


def test_audit_reports_client_conflicts_with_master_and_reason(client, monkeypatch):
    ab = _audit_quiet(monkeypatch)
    main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(77,'2026-12-05','Іванов Іван',1,'Стрижка не сподобалася, тому переробляла Анастасія',55000,0,0,'Стрижка чоловіча 550→0')")
    main.con.execute("INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services) VALUES(78,'2026-12-04','Іванов Іван',1,'скарга',55000,0,0,'x')")
    main.con.commit()
    text = ab.build(main.con, "2026-12-05", client=object())
    assert "Скарга/конфлікт із клієнтом" in text and "Іванов" in text and "не сподобалася" in text and text.count("майстер") == 1


def test_audit_scheduled_send_never_caps_conflicts(client, monkeypatch):
    from app import sync
    ab = _audit_quiet(monkeypatch)
    c0 = main.con
    count = ab.MAX_LINES + 2
    for n in range(count):
        c0.execute(
            "INSERT INTO alteg_visits(record_id,day,staff_name,attendance,comment,first_cost,paid,zero_cost,services)"
            " VALUES(?, '2026-12-05', 'Тестовий майстер', 1, ?, 55000, 0, 0, 'Тестова послуга')",
            (1000 + n, f"скарга: тестова причина {n}"),
        )
    monkeypatch.setattr(ab, "tx_findings", lambda con, day: [f"фінанси {n}" for n in range(count)])
    monkeypatch.setattr(ab, "credentials", lambda con: ("fake-test-token", "owner"))
    monkeypatch.setattr(sync, "sync_all", lambda con: None)
    sent, items = [], []
    monkeypatch.setattr(ab, "send", lambda token, chat, text: sent.append((chat, text)))
    monkeypatch.setattr(ab, "send_item", lambda con, token, chat, day, text: items.append((chat, text)))
    assert ab.run_scheduled(c0, datetime(2026, 12, 5, 20, 31, tzinfo=config.KYIV))
    assert sent == [("owner", f"🔎 Аудит 05.12.2026: зауважень {2 * count}"),
                    ("owner", "…і ще 2 фінансових зауважень")]
    assert len(items) == count + ab.MAX_LINES
    assert all(chat == "owner" and f"тестова причина {n}»" in text
               for n, (chat, text) in enumerate(items[:count]))


def test_owner_withdrawal_button_and_category_is_not_a_business_expense(client):
    page = client.get("/transactions").text
    assert "↗ Виведення" in page and "/transactions/new?withdraw=1" in page
    form = client.get("/transactions/new?withdraw=1").text
    assert "Виведення з бізнесу" in form and "не витрата бізнесу" in form
    assert form.count('<option value="income"') == 0 and form.count('<option value="transfer"') == 0      # one type only
    assert 'option value="expense" selected>Виведення грошей з бізнесу</option>' in form and "Автоматично" not in form
    assert "(витрата)" not in form and "підберу автоматично" not in form                                  # no "expense" wording in the withdrawal form
    cat_ = main.con.execute("SELECT id, exclude FROM categories WHERE name='Виведення грошей з бізнесу' AND kind='expense'").fetchone()
    assert cat_ and cat_["exclude"] == 1                                   # reports show it separately, never as a cost
    assert f'value="{cat_["id"]}" data-k="expense" selected' in form        # the category is preselected
    till = accid("Каса салон")
    before = main.pl.group_of("Виведення грошей з бізнесу", "expense", 1, "")
    assert before == "nonpl"                                                # not an operating cost in the P&L
    r = client.post("/transactions/new", data=dict(kind="expense", account_id=till, amount="1000", occurred_at="2026-12-07T12:00", description="виведення", category_id=cat_["id"]), follow_redirects=False)
    assert r.status_code in (302, 303)


def test_withdrawals_are_paid_from_net_profit_not_a_cost(client):
    from datetime import date
    c0, till = main.con, accid("Каса салон")
    cat_ = c0.execute("SELECT id FROM categories WHERE name='Виведення грошей з бізнесу' AND kind='expense'").fetchone()["id"]
    main.insert_tx(c0, account_id=till, kind="expense", amount=700000, occurred_at="2026-10-10T12:00:00", description="виведення", category_id=cat_)
    c0.commit()
    c = main.pl.compute(c0, date(2026, 10, 1), date(2026, 10, 31))
    assert c["draws"] == 700000 and c["opex"] == 0 and c["net"] == 0 + (c["revenue"] - c["cogs"] - c["labour"] - c["opex"] - c["interest"] - c["tax"])   # not a cost
    rep = main.pl.build(c0, "2026-10-01", "2026-10-31")
    lines = {l["label"].split(" (")[0]: l["amount"] for l in rep["lines"]}
    assert lines["Виведення власника"] == 700000 and lines["НЕРОЗПОДІЛЕНИЙ ПРИБУТОК"] == c["net"] - 700000
    found = list(main.control.check_withdrawals(c0, date(2026, 10, 31)))
    assert found and found[0]["key"] == "draws:over" and found[0]["amount"] == 700000 - c["net"]      # withdrawn more than the profit -> warning
