"""
Sinaptic Hotel News — щоденний автопостинг у Telegram-канал.

Що робить один запуск:
  1. Збирає свіжі новини з RSS-стрічок про гостинність (feeds.py).
  2. Відкидає вже опубліковані (state/posted.json) і ранжує решту за темами каналу.
  3. Claude обирає ОДНУ найцікавішу історію (акцент: AI, автоматизація, сервіс для гостя).
  4. Бот читає першоджерело (або Claude досліджує тему через веб-пошук, якщо сторінка закрита).
  5. Claude пише пост українською за редакційними правилами (див. WRITER_SYSTEM).
  6. Пост з фото (якщо є) публікується в канал, історія записується в state/posted.json.

Запуск:
  python hotel_news/bot.py            # згенерувати й опублікувати
  python hotel_news/bot.py --dry-run  # лише згенерувати й показати в консолі

Змінні середовища:
  ANTHROPIC_API_KEY      — ключ Claude API
  HOTEL_NEWS_BOT_TOKEN   — токен Telegram-бота (бот має бути адміном каналу)
  HOTEL_NEWS_CHAT_ID     — канал, за замовчуванням @Sinaptic_Hotel_News
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anthropic
import feedparser
import requests
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).parent))
from feeds import FEEDS, MIN_CANDIDATES, PRIORITY_KEYWORDS, SEARCH_WINDOWS_DAYS  # noqa: E402

WRITER_MODEL = "claude-opus-5-5"     # пише пост — найкраща якість тексту
SEARCH_MODEL = "claude-sonnet-5-5"   # обирає історію і шукає факти — удвічі дешевше
STATE_FILE = Path(__file__).parent / "state" / "posted.json"
MAX_CANDIDATES = 40
CAPTION_LIMIT = 1024  # ліміт Telegram для підпису до фото
UA = "Mozilla/5.0 (compatible; SinapticHotelNewsBot/1.0)"

client = anthropic.Anthropic()

# Облік витрат: ціни за 1 млн токенів (вхід, вихід, читання кешу, запис кешу) і за веб-пошук
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
}
PRICE_PER_SEARCH = 0.01
USAGE: dict[str, dict] = {}


def track(resp, model: str) -> None:
    u = resp.usage
    m = USAGE.setdefault(model, {"calls": 0, "input": 0, "output": 0, "cache_read": 0,
                                 "cache_write": 0, "searches": 0})
    m["calls"] += 1
    m["input"] += u.input_tokens or 0
    m["output"] += u.output_tokens or 0
    m["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
    m["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
    stu = getattr(u, "server_tool_use", None)
    m["searches"] += (getattr(stu, "web_search_requests", 0) or 0) if stu else 0


def cost_report() -> str:
    lines, total = [], 0.0
    for model, m in USAGE.items():
        pi, po, pcr, pcw = PRICES[model]
        usd = (m["input"] * pi + m["output"] * po + m["cache_read"] * pcr
               + m["cache_write"] * pcw) / 1e6 + m["searches"] * PRICE_PER_SEARCH
        total += usd
        lines.append(f"[cost] {model}: викликів {m['calls']}, вхід {m['input']:,}, "
                     f"вихід {m['output']:,} ток., веб-пошуків {m['searches']} → ${usd:.3f}")
    lines.append(f"[cost] РАЗОМ за запуск ≈ ${total:.3f}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Стан: що вже публікували
# ---------------------------------------------------------------------------

def load_state() -> list[dict]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return []


def save_state(state: list[dict]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state[-500:], ensure_ascii=False, indent=2), encoding="utf-8")


def norm_title(t: str) -> str:
    t = re.sub(r"\s+-\s+[^-]+$", "", t)  # прибрати " - Publisher" з Google News
    return re.sub(r"[^a-zа-яіїєґ0-9]+", " ", t.lower()).strip()


# ---------------------------------------------------------------------------
# 1. Збір кандидатів
# ---------------------------------------------------------------------------

def strip_html(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def score(title: str, summary: str) -> int:
    text = f" {title} {summary} ".lower()
    s = 0
    for kw, w in PRIORITY_KEYWORDS.items():
        pattern = rf"\b{re.escape(kw)}" if kw.isascii() else re.escape(kw)
        if re.search(pattern, text):
            s += w * (2 if re.search(pattern, title.lower()) else 1)
    return s


def fetch_feed(url: str, cache: dict) -> list:
    if url not in cache:
        try:
            resp = requests.get(url, headers={"User-Agent": UA}, timeout=20)
            cache[url] = feedparser.parse(resp.content)
        except Exception as e:  # одна мертва стрічка не повинна валити запуск
            print(f"[feed] {url}: {e}")
            cache[url] = None
    return cache[url]


def freshness_bonus(age_days: int | None) -> int:
    """Чим свіжіша історія, тим вище вона в рейтингу."""
    if age_days is None or age_days <= 7:
        return 6
    for limit, bonus in ((30, 4), (90, 2), (180, 1)):
        if age_days <= limit:
            return bonus
    return 0


def collect_candidates(state: list[dict]) -> list[dict]:
    """Шукає спершу за 7 днів; якщо нового замало — розширює вікно, максимум до 360 днів."""
    seen_urls = {p["url"] for p in state}
    seen_titles = {norm_title(p["title"]) for p in state}
    now = datetime.now(timezone.utc)
    cache: dict = {}
    items: dict[str, dict] = {}

    for window in SEARCH_WINDOWS_DAYS:
        cutoff = now - timedelta(days=window)
        for feed_url in FEEDS:
            parsed = fetch_feed(feed_url.replace("{window}", f"{window}d"), cache)
            if not parsed:
                continue
            for e in parsed.entries:
                title = strip_html(e.get("title", ""))
                link = e.get("link", "")
                if not title or not link:
                    continue
                ts = e.get("published_parsed") or e.get("updated_parsed")
                published = datetime(*ts[:6], tzinfo=timezone.utc) if ts else None
                if published and published < cutoff:
                    continue
                key = norm_title(title)
                if link in seen_urls or key in seen_titles or key in items:
                    continue
                summary = strip_html(e.get("summary", ""))[:600]
                age = (now - published).days if published else None
                items[key] = {
                    "title": title,
                    "url": link,
                    "summary": summary,
                    "source": (e.get("source") or {}).get("title") or parsed.feed.get("title", ""),
                    "published": published.date().isoformat() if published else "",
                    "age_days": age,
                    "score": score(title, summary) + freshness_bonus(age),
                }
        print(f"[feed] вікно {window} дн.: кандидатів {len(items)}")
        if len(items) >= MIN_CANDIDATES:
            break

    ranked = sorted(items.values(), key=lambda x: x["score"], reverse=True)
    return ranked[:MAX_CANDIDATES]


# ---------------------------------------------------------------------------
# 2. Вибір історії
# ---------------------------------------------------------------------------

class Selection(BaseModel):
    ranking: list[int] = Field(description="Номери 5 найкращих кандидатів, від найкращого")
    reason: str = Field(description="Одне речення: чому перший варіант найкращий")


SELECTOR_SYSTEM = """Ти — шеф-редактор Telegram-каналу Sinaptic Hotel News для власників, \
менеджерів і працівників готелів в Україні.

Тема каналу: найцікавіше у світі гостинності з акцентом на автоматизацію, штучний інтелект \
і технології, які допомагають догодити гостю, — а також незвичайні, курйозні й смішні історії \
з готелів і клієнтського сервісу.

Головна мета — тримати увагу: читач має щодня чекати наступний пост. Тому чергуй жанри: \
корисний кейс, вражаюча технологія, смішна чи дивна історія. Не став підряд кілька постів \
одного жанру чи однієї теми (див. уже опубліковане).

Обери історію, яку читач захоче переслати колезі чи другу. Пріоритети:
1. Конкретний кейс: реальний готель або мережа щось впровадили, є цифри чи результат.
2. AI, роботи, автоматизація, персоналізація, нестандартний сервіс — понад звичайні угоди, \
призначення топів, відкриття готелів і фінансову звітність.
3. Ідею можна застосувати або обговорити навіть у невеликому українському готелі.
4. Ефект «ого, не знав» або «ха, це треба показати»: несподівано, смішно, не банально.
5. Свіжість: серед рівноцінних обирай новішу (вік у днях указано біля кожного кандидата). \
Старіша історія варта вибору, лише якщо вона помітно цікавіша.

Уникай: пресрелізів без суті, реклами одного вендора без результату, тем, повторюваних \
з уже опублікованими."""


def select_story(candidates: list[dict], recent_titles: list[str]) -> list[dict]:
    listing = "\n\n".join(
        f"[{i}] {c['title']}\nДжерело: {c['source']} · вік: "
        f"{c['age_days'] if c['age_days'] is not None else '?'} дн.\n{c['summary'][:300]}"
        for i, c in enumerate(candidates)
    )
    recent = "\n".join(f"- {t}" for t in recent_titles[-20:]) or "(ще нічого)"
    resp = client.messages.parse(
        model=SEARCH_MODEL,
        max_tokens=4000,
        output_config={"effort": "medium"},
        system=SELECTOR_SYSTEM,
        messages=[{
            "role": "user",
            "content": f"Уже опубліковано (не повторюй теми):\n{recent}\n\nКандидати:\n\n{listing}",
        }],
        output_format=Selection,
    )
    track(resp, SEARCH_MODEL)
    if resp.stop_reason == "refusal" or resp.parsed_output is None:
        print("[select] модель не повернула вибір, беру топ за ключовими словами")
        return candidates[:5]
    sel = resp.parsed_output
    print(f"[select] {sel.ranking} — {sel.reason}")
    picked = [candidates[i] for i in sel.ranking if 0 <= i < len(candidates)]
    return picked or candidates[:5]


# ---------------------------------------------------------------------------
# 3. Першоджерело
# ---------------------------------------------------------------------------

def fetch_article(url: str) -> tuple[str, str | None, str]:
    """Повертає (текст статті, og:image, кінцевий URL). Порожній текст — якщо не вдалось."""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=20, allow_redirects=True)
        if r.status_code != 200 or "news.google.com" in r.url:
            return "", None, url
        page = r.text
    except Exception as e:
        print(f"[fetch] {url}: {e}")
        return "", None, url

    img = None
    m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)', page, re.I) \
        or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)', page, re.I)
    if m:
        img = html.unescape(m.group(1))

    body = re.search(r"<article[^>]*>(.*?)</article>", page, re.S | re.I)
    chunk = body.group(1) if body else page
    paragraphs = [strip_html(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", chunk, re.S | re.I)]
    text = "\n".join(p for p in paragraphs if len(p) > 40)
    clean_url = re.sub(r"[?&]utm_[^#]*$", "", r.url)
    return text[:12000], img, clean_url


def research_with_web(story: dict) -> str:
    """Якщо сторінку не вдалось прочитати — Claude сам знаходить першоджерело."""
    messages = [{
        "role": "user",
        "content": (
            "Знайди першоджерело цієї новини і стисло випиши факти англійською: хто, що, де, "
            "коли, цифри, результати, цитати. Лише перевірені факти з джерел, без домислів. "
            "Останнім рядком напиши: SOURCE_URL: <пряме посилання на найкраще джерело>.\n\n"
            f"Новина: {story['title']}\nДжерело: {story['source']}\nАнонс: {story['summary']}\n"
            f"Посилання: {story['url']}"
        ),
    }]
    tools = [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 3},
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 2},
    ]
    for _ in range(4):  # продовження після pause_turn
        resp = client.messages.create(
            model=SEARCH_MODEL, max_tokens=16000, output_config={"effort": "medium"},
            tools=tools, messages=messages,
        )
        track(resp, SEARCH_MODEL)
        if resp.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp.content})
    if resp.stop_reason == "refusal":
        return ""
    return "\n".join(b.text for b in resp.content if b.type == "text").strip()


# ---------------------------------------------------------------------------
# 4. Написання поста
# ---------------------------------------------------------------------------

class Post(BaseModel):
    enough_facts: bool = Field(description="true, якщо в матеріалі є конкретика (хто, що, де, "
                               "деталі чи цифри) для повноцінного поста; false — якщо лише заголовок "
                               "і загальні слова")
    emoji: str = Field(description="Одне доречне емодзі для заголовка")
    headline: str = Field(description="Заголовок-гачок, до 70 символів, без емодзі")
    lead: str = Field(description="Лід: 1-2 речення-гачок під заголовком, без емодзі")
    paragraphs: list[str] = Field(description="2-3 смислові блоки. Кожен починається з одного "
                                  "тематичного емодзі, далі **короткий підзаголовок** жирним, "
                                  "тире і 1-2 речення. Ключові цифри й назви — **жирним**")
    takeaway: str = Field(description="Одне речення: що з цього взяти готельєру")
    hashtags: list[str] = Field(description="2-3 хештеги українською або латиницею, без #")
    source_name: str = Field(description="Назва видання-першоджерела")
    source_url: str = Field(description="Пряме посилання на першоджерело")


WRITER_SYSTEM = """Ти пишеш пости для Telegram-каналу Sinaptic Hotel News — про готелі, \
сервіс і технології (AI, автоматизацію) для готельєрів в Україні. Пиши живою, природною \
українською (не калька з англійської), звертайся до читача на «ви».

Мета — щоб читач дочитав, усміхнувся або здивувався і чекав завтрашнього поста. \
Тон підлаштовуй під історію: кейс і технологія — жваво й по суті; смішна чи курйозна історія — \
легко, з добрим гумором та іронією (але без глузування з гостей чи персоналу).

Формат — одна історія, яку дочитують до кінця за 30–40 секунд:
• ЗАГОЛОВОК — гачок до 70 символів: несподіваний факт, цифра або інтрига. Не «Готель X \
впровадив AI», а «Робот приносить рушники швидше, ніж адміністратор бере слухавку».
• ЛІД — 1-2 речення під заголовком: найсильніший факт і чому це цікаво (виводиться курсивом).
• 2-3 СМИСЛОВІ БЛОКИ у журнальному стилі. Кожен блок — окремий абзац у форматі:
  «<емодзі> **Підзаголовок** — 1-2 речення.»
  Приклади підзаголовків: **Що сталося**, **Як це працює**, **Результат**, **Реакція гостей**, \
**Несподівана деталь**, **Цифри**. Підзаголовки добирай під історію, не шаблонно.
• Виділення: **жирним** — підзаголовки та 2-4 ключові цифри, назви чи факти в тексті. \
Не виділяй цілі речення. Інших видів розмітки не використовуй.
• Емодзі — помірно: одне в заголовку і по одному на початку кожного блоку, тематичні \
(📍 місце, ⚙️ технологія, 📈 результат, 💬 реакція, 😄 курйоз, 🤖 AI, 🛎 сервіс тощо). \
Усередині речень емодзі не став.
• ВИСНОВОК — одне речення, практична думка для готельєра (можна питанням до читача).
• Обсяг усього тексту (заголовок + лід + блоки + висновок) — 550–800 символів. Це жорстка \
межа: пост іде підписом під фото з лімітом 1024 символи разом із посиланням і хештегами.

Правила:
• Якщо історії більше двох тижнів, не подавай її як сьогоднішню новину: природно вкажи час \
(«цієї весни», «торік у грудні») або подай як історію чи кейс.
• Якщо матеріалу замало для цікавого поста з конкретикою, постав enough_facts=false. \
Ніколи не пиши в пості, що «подробиць обмаль» чи «деталей немає».
• Посилання на джерело — лише пряме на статтю видання, не на news.google.com.
• Лише факти з наданого матеріалу. Нічого не вигадуй: ні цифр, ні цитат, ні назв.
• Терміни пояснюй людською мовою в 2-3 словах (напр. «чат-бот, що відповідає гостям 24/7»).
• Короткі речення. Без канцеляриту, кліше («у сучасному світі», «не секрет, що»), \
без води і без надмірних знаків оклику. Без емодзі в тексті абзаців.
• Числа — цифрами, суми — у валюті оригіналу.
• Назви брендів і готелів — в оригінальному написанні латиницею."""


def write_post(story: dict, facts: str, recent_titles: list[str]) -> Post | None:
    recent = "\n".join(f"- {t}" for t in recent_titles[-10:]) or "(ще нічого)"
    resp = client.messages.parse(
        model=WRITER_MODEL,
        max_tokens=8000,
        output_config={"effort": "high"},
        system=WRITER_SYSTEM,
        messages=[{
            "role": "user",
            "content": (
                f"Останні пости каналу (не повторюй заголовки і кути подачі):\n{recent}\n\n"
                f"Новина: {story['title']}\nВидання: {story['source']}\nПосилання: {story['url']}\n"
                f"Дата публікації: {story.get('published') or 'невідома'} (сьогодні {datetime.now(timezone.utc).date()})\n\n"
                f"Матеріал:\n{facts}"
            ),
        }],
        output_format=Post,
    )
    track(resp, WRITER_MODEL)
    if resp.stop_reason == "refusal":
        return None
    return resp.parsed_output


def render(post: Post) -> str:
    e = html.escape
    tags = " ".join("#" + re.sub(r"[^\wА-Яа-яІіЇїЄєҐґ]", "", t.lstrip("#")) for t in post.hashtags)
    def md(t: str) -> str:  # **жирний** -> <b>, решта екранується
        return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", e(t.strip())).replace("**", "")
    parts = [f"{post.emoji} <b>{e(post.headline)}</b>", f"<i>{md(post.lead)}</i>"]
    parts += [md(p) for p in post.paragraphs]
    parts.append(f"💡 <i>{e(post.takeaway)}</i>")
    parts.append(f'🔗 <a href="{e(post.source_url, quote=True)}">{e(post.source_name)}</a>\n{tags}')
    return "\n\n".join(parts)


def visible_len(html_text: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", html_text)))


# ---------------------------------------------------------------------------
# 5. Публікація
# ---------------------------------------------------------------------------

def tg(method: str, **payload) -> dict:
    token = os.environ["HOTEL_NEWS_BOT_TOKEN"]
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=30)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data}")
    return data


def publish(text: str, image: str | None) -> None:
    chat_id = os.environ.get("HOTEL_NEWS_CHAT_ID", "@Sinaptic_Hotel_News")
    if image and visible_len(text) <= CAPTION_LIMIT:
        try:
            tg("sendPhoto", chat_id=chat_id, photo=image, caption=text, parse_mode="HTML")
            return
        except RuntimeError as err:
            print(f"[tg] фото не пройшло, публікую текстом: {err}")
    tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
       link_preview_options={"prefer_large_media": True, "show_above_text": True})


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="не публікувати, лише показати")
    args = ap.parse_args()

    state = load_state()
    recent_titles = [p.get("headline") or p["title"] for p in state if not p.get("skipped")]

    def remember_skip(story: dict) -> None:
        """Відкинуту історію не досліджуємо вдруге (і не платимо за це)."""
        state.append({"date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "title": story["title"], "url": story["url"], "skipped": True})

    candidates = collect_candidates(state)
    if not candidates:
        print("Немає нових кандидатів.")
        return 1

    # Економія: спершу (безкоштовно) пробуємо прочитати сторінки всіх обраних історій.
    # Ті, що читаються напряму, йдуть першими; платний веб-пошук — лише якщо таких немає.
    picked = select_story(candidates, recent_titles)
    for story in picked:
        story["_fetched"] = fetch_article(story["url"])
    readable = [s for s in picked if len(s["_fetched"][0]) >= 1500]
    queue = readable + [s for s in picked if s not in readable]
    print(f"[story] читаються напряму: {len(readable)} з {len(picked)}")

    for story in queue:
        print(f"[story] {story['title']}  {story['url']}")
        text, image, final_url = story.pop("_fetched")
        if len(text) < 1500:
            print("[story] сторінка недоступна або коротка — досліджую через веб-пошук")
            researched = research_with_web(story)
            text = f"{text}\n\n{researched}".strip()
            m = re.search(r"SOURCE_URL:\s*(https?://\S+)", researched)
            if m and "news.google.com" not in m.group(1):
                final_url = m.group(1).rstrip(").,>")
                if not image:
                    _, image, final_url = fetch_article(final_url)
        facts = text or story["summary"]
        if len(facts) < 300:
            print("[story] замало фактів, беру наступну історію")
            remember_skip(story)
            continue
        story["url"] = final_url

        post = write_post(story, facts, recent_titles)
        if post is None or not post.enough_facts:
            print("[story] замало конкретики для поста, беру наступну історію")
            remember_skip(story)
            continue
        if "news.google.com" in post.source_url:
            post.source_url = final_url
        if not image and post.source_url and post.source_url != final_url:
            _, image, _ = fetch_article(post.source_url)

        message = render(post)
        print("\n" + "=" * 60 + f"\n{message}\n" + "=" * 60)
        print(f"Символів: {visible_len(message)}, фото: {image or 'немає'}")

        if args.dry_run:
            if os.environ.get("HOTEL_NEWS_BOT_TOKEN"):
                me = tg("getMe")["result"]["username"]
                print(f"[tg] токен бота дійсний: @{me} (пробний запуск, нічого не публікую)")
            return 0
        publish(message, image)
        state.append({
            "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "title": story["title"],
            "headline": post.headline,
            "url": story["url"],
        })
        save_state(state)
        print("Опубліковано.")
        return 0

    if not args.dry_run:
        save_state(state)
    print("Жодна історія не пройшла.")
    return 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        print(cost_report())
    sys.exit(code)
