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
import hashlib
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import anthropic
import feedparser
import requests
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).parent))
from feeds import (FEEDS, HOTEL_WORDS, MIN_CANDIDATES, NOT_HOTEL_PENALTY, PER_TOPIC,  # noqa: E402
                   PRIORITY_KEYWORDS, SEARCH_WINDOWS_DAYS, TOPIC_KEYWORDS)

WRITER_MODEL = "claude-opus-5-5"     # пише пост — найкраща якість тексту
SEARCH_MODEL = "claude-sonnet-5-5"   # обирає історію і шукає факти — удвічі дешевше
STATE_FILE = Path(__file__).parent / "state" / "posted.json"
MAX_CANDIDATES = 40
CAPTION_LIMIT = 1024  # ліміт Telegram для підпису до фото
CHANNEL_HANDLE = os.environ.get("HOTEL_NEWS_CHAT_ID", "@Sinaptic_Hotel_News").lstrip("@")
KYIV = ZoneInfo("Europe/Kyiv")
UA = "Mozilla/5.0 (compatible; SinapticHotelNewsBot/1.0)"

client = anthropic.Anthropic()

# Облік витрат: ціни за 1 млн токенів (вхід, вихід, читання кешу, запис кешу) і за веб-пошук
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
}
PRICE_PER_SEARCH = 0.01
USAGE: dict[str, dict] = {}
LAST_RUN: dict = {}  # що бачив і обрав редактор — для файлу попереднього перегляду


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
# Кеш статей: прочитане й досліджене зберігається в репозиторії, щоб не платити двічі
# ---------------------------------------------------------------------------

CACHE_DIR = Path(__file__).parent / "state" / "cache"
CACHE_TTL = timedelta(days=30)


def _cache_path(url: str) -> Path:
    return CACHE_DIR / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".json")


def cache_get(url: str) -> dict | None:
    path = _cache_path(url)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    print(f"[cache] беру з кешу, без повторної оплати: {url[:90]}")
    return data


def cache_put(url: str, text: str, image: str | None, final_url: str) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cache_path(url).write_text(json.dumps(
        {"url": url, "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"),
         "text": text, "image": image, "final_url": final_url},
        ensure_ascii=False, indent=1), encoding="utf-8")


def cache_prune() -> None:
    """Видаляє записи, старші за 30 днів, щоб папка не росла безкінечно."""
    if not CACHE_DIR.exists():
        return
    cutoff = datetime.now(timezone.utc) - CACHE_TTL
    for path in CACHE_DIR.glob("*.json"):
        try:
            saved = datetime.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["saved"])
        except Exception:
            saved = cutoff - timedelta(days=1)
        if saved < cutoff:
            path.unlink()


# ---------------------------------------------------------------------------
# 1. Збір кандидатів
# ---------------------------------------------------------------------------

def strip_html(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _kw_pattern(kw: str) -> str:
    if kw.isascii():  # короткі слова (ai, iot) — лише цілим словом, щоб не ловити «airline»
        return rf"\b{re.escape(kw)}" + (r"\b" if len(kw) <= 3 else "")
    return re.escape(kw)


def score(title: str, summary: str) -> int:
    text = f" {title} {summary} ".lower()
    s = 0
    for kw, w in PRIORITY_KEYWORDS.items():
        pattern = _kw_pattern(kw)
        if re.search(pattern, text):
            s += w * (2 if re.search(pattern, title.lower()) else 1)
    if not any(w in text for w in HOTEL_WORDS):
        s += NOT_HOTEL_PENALTY
    return s


def topic_of(title: str, summary: str) -> str:
    """Тема каналу, до якої новина найближча (за ключовими словами)."""
    text = f" {title} {summary} ".lower()
    best, best_s = "other", 0
    for topic, kws in TOPIC_KEYWORDS.items():
        t = sum(w for kw, w in kws.items() if re.search(_kw_pattern(kw), text))
        if t > best_s:
            best, best_s = topic, t
    return best


def diverse_top(items: list[dict], limit: int) -> list[dict]:
    """Найкращі новини кожної теми + решта за балами: редактор бачить усі теми каналу."""
    ranked = sorted(items, key=lambda x: x["score"], reverse=True)
    picked, per_topic = [], {}
    for it in ranked:
        t = topic_of(it["title"], it["summary"])
        if t != "other" and per_topic.get(t, 0) < PER_TOPIC and it["score"] > 0:
            per_topic[t] = per_topic.get(t, 0) + 1
            picked.append(it)
    for it in ranked:
        if len(picked) >= limit:
            break
        if it not in picked:
            picked.append(it)
    return sorted(picked[:limit], key=lambda x: x["score"], reverse=True)


def fetch_feed(url: str, cache: dict) -> list:
    if url not in cache:
        try:
            resp = requests.get(url, headers={"User-Agent": UA}, timeout=20)
            cache[url] = feedparser.parse(resp.content)
        except Exception as e:  # одна мертва стрічка не повинна валити запуск
            print(f"[feed] {url}: {e}")
            cache[url] = None
    return cache[url]


def rss_full_text(entry) -> tuple[str, str | None]:
    """Повний текст статті й фото, якщо видання кладе їх у RSS (безкоштовно, без запитів)."""
    raw = max((c.get("value", "") for c in entry.get("content") or []), key=len, default="")
    image = None
    for m in (entry.get("media_content") or []) + (entry.get("media_thumbnail") or []):
        if m.get("url"):
            image = m["url"]
            break
    if not image:
        for enc in entry.get("enclosures") or []:
            if (enc.get("type") or "").startswith("image") and enc.get("href"):
                image = enc["href"]
                break
    if not image:
        m = re.search(r'<img[^>]+src=["\']([^"\']+)', raw, re.I)
        image = html.unescape(m.group(1)) if m else None
    paragraphs = [strip_html(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", raw, re.S | re.I)]
    text = "\n".join(p for p in paragraphs if len(p) > 40) or strip_html(raw)
    return text[:12000], image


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
                fulltext, rss_image = rss_full_text(e)
                age = (now - published).days if published else None
                items[key] = {
                    "title": title,
                    "url": link,
                    "summary": summary,
                    "source": (e.get("source") or {}).get("title") or parsed.feed.get("title", ""),
                    "published": published.date().isoformat() if published else "",
                    "age_days": age,
                    "score": score(title, summary) + freshness_bonus(age),
                    "fulltext": fulltext,
                    "image": rss_image,
                }
        print(f"[feed] вікно {window} дн.: кандидатів {len(items)}")
        if len(items) >= MIN_CANDIDATES:
            break

    top = diverse_top(list(items.values()), MAX_CANDIDATES)
    LAST_RUN["candidates"] = top
    return top


# ---------------------------------------------------------------------------
# 2. Вибір історії
# ---------------------------------------------------------------------------

class Selection(BaseModel):
    ranking: list[int] = Field(description="Номери 5 найкращих кандидатів, від найкращого")
    reason: str = Field(description="Одне речення: чому перший варіант найкращий")


SELECTOR_SYSTEM = """Ти — шеф-редактор Telegram-каналу Sinaptic Hotel News. Читачі — \
власники, топ-менеджери, менеджери й маркетологи готелів в Україні. Вони шукають ідеї, \
які можна обговорити на нараді або втілити у своєму готелі.

Теми каналу (чергуй їх, не став підряд дві історії однієї теми — див. уже опубліковане):
1. Технологічні новинки й інновації в готелях: AI, голосові асистенти, роботи, цифровий \
ключ, «розумний» номер, нові сервіси для гостя.
2. Інженерні мережі сучасних готелів: енергоменеджмент, клімат і вентиляція, теплові \
насоси, вода, сонячна енергія, «розумна» будівля, мережі й Wi-Fi, прогнозне обслуговування.
3. Залучення гостей: маркетинг, прямі бронювання, персоналізація, кампанії, що спрацювали.
4. Утримання гостей: програми лояльності, повторні візити, робота з відгуками.
5. Першокласний клієнтський сервіс: фішки, ритуали й стандарти, які гості запам'ятовують.
6. Курйози: смішні, дивні чи вірусні історії з готелів, з яких випливає урок для бізнесу \
(сервіс, репутація, технології). Це рубрика «для настрою»: обирай її періодично — приблизно \
раз на 5-7 постів, коли серед уже опублікованого давно не було курйозу.

Обери історію, яку керівник готелю перешле своїй команді. Пріоритети:
1. Конкретний кейс: реальний готель або мережа щось впровадили, є цифри або результат.
2. Новизна: «такого я ще не бачив» — нова технологія, нестандартний підхід, свіжа ідея.
3. Користь: ідею можна застосувати або адаптувати навіть у невеликому українському готелі.
4. Свіжість: серед рівноцінних обирай новішу (вік у днях указано біля кожного кандидата). \
Старіша історія варта вибору, лише якщо вона помітно цікавіша.

Не обирай: кадрові призначення, угоди купівлі-продажу, фінансування, відкриття готелів без \
інновацій, фінансову звітність, огляди бонусних програм для туристів, курйози не про готелі, \
пресрелізи без суті, рекламу одного вендора без результату, теми, повторювані з уже \
опублікованими."""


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
    LAST_RUN["reason"] = sel.reason
    LAST_RUN["ranking"] = [candidates[i]["title"] for i in sel.ranking if 0 <= i < len(candidates)]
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


def log_research_volume(resp) -> None:
    """Скільки тексту принесли пошук і читання сторінок — щоб бачити, куди йдуть токени."""
    searches = fetches = 0
    search_chars = fetch_chars = 0
    for b in resp.content:
        if b.type == "web_search_tool_result":
            searches += 1
            if isinstance(b.content, list):
                search_chars += sum(len(getattr(r, "encrypted_content", "") or "") for r in b.content)
        elif b.type == "web_fetch_tool_result":
            fetches += 1
            doc = getattr(getattr(b.content, "content", None), "source", None)
            fetch_chars += len(getattr(doc, "data", "") or "")
    u = resp.usage
    print(f"[research] пошуків {searches} (≈{search_chars:,} симв.), відкрито сторінок {fetches} "
          f"(≈{fetch_chars:,} симв.); вхід {u.input_tokens:,} ток., вихід {u.output_tokens:,} ток.")


def research_with_web(story: dict) -> str:
    """Якщо сторінку не вдалось прочитати — Claude сам знаходить першоджерело."""
    if "news.google.com" in story["url"]:
        order = ("Посилання веде на Google News, відкрити його не вийде: одразу знайди "
                 "статтю пошуком і відкрий її через web_fetch.")
    else:
        order = ("Спершу відкрий саме це посилання через web_fetch. Шукай у вебі лише тоді, "
                 "коли сторінка не відкрилась або фактів у ній замало для поста.")
    messages = [{
        "role": "user",
        "content": (
            "Знайди першоджерело цієї новини і стисло випиши факти англійською: хто, що, де, "
            "коли, цифри, результати, цитати. Лише перевірені факти з джерел, без домислів. "
            "Останнім рядком напиши: SOURCE_URL: <пряме посилання на найкраще джерело>. "
            "Якщо конкретних фактів (хто, що, де, деталі чи цифри) знайти не вдалося, "
            f"відповідай лише одним словом: NO_FACTS.\n\n{order}\n\n"
            f"Новина: {story['title']}\nДжерело: {story['source']}\nАнонс: {story['summary']}\n"
            f"Посилання: {story['url']}"
        ),
    }]
    # Прості версії пошуку й читання: без багатокрокового «фільтрування», яке перечитує
    # усе по кілька разів (було до 130 тис. токенів за одне дослідження).
    # Стаття займає 2-5 тис. токенів; ліміт відрізає лише меню, рекламу й коментарі.
    tools = [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 3},
        {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 2,
         "max_content_tokens": 8000},
    ]
    fallback_tools = [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 3},
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 2,
         "max_content_tokens": 8000},
    ]
    for _ in range(4):  # продовження після pause_turn
        try:
            resp = client.messages.create(
                model=SEARCH_MODEL, max_tokens=16000, output_config={"effort": "medium"},
                tools=tools, messages=messages,
            )
        except anthropic.BadRequestError as err:
            if tools is fallback_tools:
                raise
            print(f"[research] прості інструменти недоступні ({err.message}), беру новіші")
            tools = fallback_tools
            resp = client.messages.create(
                model=SEARCH_MODEL, max_tokens=16000, output_config={"effort": "medium"},
                tools=tools, messages=messages,
            )
        track(resp, SEARCH_MODEL)
        log_research_volume(resp)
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
    emoji: str = Field(description="Одне емодзі до заголовка, що пасує до суті історії")
    headline: str = Field(description="Заголовок: коротка інтрига або суть, бажано з цифрою, "
                          "40-80 символів, без емодзі")
    paragraphs: list[str] = Field(description="Рівно 3 короткі абзаци по 1-2 речення: сцена й суть; "
                                  "як це працює і головна цифра; чому це важливо. Кожен абзац "
                                  "починається з одного тематичного емодзі. Головне — **жирним**")
    conclusion: str = Field(description="Висновок для галузі: одне речення, практична думка для "
                            "керівника чи маркетолога готелю, без префікса «Висновок» і без емодзі")
    hashtags: list[str] = Field(description="3 хештеги без #: тема, технологія/процес, бренд")
    source_name: str = Field(description="Назва видання-першоджерела")
    source_url: str = Field(description="Пряме посилання на першоджерело")


WRITER_SYSTEM = """Ти — автор Telegram-каналу Sinaptic Hotel News. Читачі — власники, \
топ-менеджери, менеджери й маркетологи готелів в Україні. Пиши природною українською, \
не калькою з англійської.

Стиль — проста жива проза, як у хорошому оповіданні, а оформлення — як у красивій \
журнальній статті:
• Починай зі сцени або яскравої деталі, щоб читач «побачив» історію: момент із життя \
гостя чи персоналу, несподіваний факт, цифра-гачок. Далі — суть.
• Прості слова, короткі речення, жива інтонація. Без канцеляриту, кліше («у сучасному \
світі», «не секрет, що») і зайвих прикметників. Тон доброзичливий і впевнений.
• Кожна історія має відповідати на питання керівника: що це дає готелю — гроші, гостей, \
лояльність, економію, швидкість сервісу.
• Курйозну чи смішну історію розповідай легко, з добрим гумором, але без глузування \
з людей — і так само завершуй уроком для готелю.

Структура (обов'язково):
• ЗАГОЛОВОК — коротка інтрига або суть, 40-80 символів, бажано з цифрою.
• 3 короткі абзаци по 1-2 речення: 1) сцена й суть; 2) як це працює і головна цифра \
чи результат; 3) чому це важливо або що відповіла компанія.
• ВИСНОВОК ДЛЯ ГАЛУЗІ — одне речення: практична думка для керівника чи маркетолога. \
Без префікса «Висновок» і без емодзі на початку — їх додасть бот.
• ОБСЯГ усього тексту — 600-850 символів. Це жорстка межа: краще одна сильна деталь, \
ніж п'ять слабких. Ніхто не любить довгих постів.

Журнальне оформлення:
• Між абзацами порожній рядок, кожен абзац — одна думка.
• Виділяй **жирним** 2-4 найцікавіші фрагменти: ключові цифри, назви, сильну тезу. \
Не виділяй цілі речення.
• Одне емодзі до заголовка і по одному на початку кожного абзацу, точно за змістом \
(🏨 готель, 🤖 AI, ⚙️ технологія, 🔌 інженерія, ⚡ енергія, 📊 цифри, 💰 гроші, 🎯 маркетинг, \
🤝 лояльність, ✨ сервіс тощо). Усередині речень емодзі не став.
• Англійські галузеві терміни (pace, RevPAR, ADR, upsell, HVAC, CRM тощо) при першій \
згадці пояснюй українською коротко в дужках — або заміни українським словом.

Точність (найважливіше):
• Лише факти з наданого матеріалу. Нічого не вигадуй: ні цифр, ні цитат, ні назв. \
Сцена на початку — це образна подача реального факту з матеріалу, а не вигадка.
• Точно передавай, хто що зробив. Якщо в матеріалі це неясно — пиши нейтрально.
• Непідтверджене подавай як непідтверджене («за словами компанії»).
• Якщо історії більше двох тижнів, не подавай її як сьогоднішню новину: вкажи час \
(«у березні», «торік») або подай як кейс.
• Якщо матеріалу замало для поста з конкретикою, постав enough_facts=false. \
Ніколи не пиши, що «подробиць обмаль».
• Посилання на джерело — лише пряме на статтю видання, не на news.google.com.
• Числа — цифрами, суми — у валюті оригіналу. Назви брендів і готелів — латиницею.

Приклад потрібного формату (орієнтир стилю, структури й обсягу, не шаблон фраз):

🤖 Роботи за лаштунками: Resorts World Sentosa вкладає $3,9 млн у тихий сервіс

🌙 Ніч у сінгапурському Equarius Hotel. Гості сплять, а службовим поверхом їде робот \
зі смарт-шафою — везе **аменіті (засоби для гостей)** для ранкової зміни покоївок.

⚙️ Це частина дворічної програми **SYMBIOSIS** вартістю близько **$3,9 млн**. Безпілотний \
візок возить випічку з кухні, а персонал тренується на AI-симуляціях складних гостей.

🎯 Курорт ставить техніку не перед гостем, а в бек-офіс: **щоб у людей лишалось більше \
часу на живий сервіс**.

💡 Висновок для галузі: роботи окупаються там, де гість їх не бачить, але відчуває \
швидкість сервісу."""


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

    parts = [f"{post.emoji} <b>{e(post.headline)}</b>"]
    parts += [md(p) for p in post.paragraphs]
    conclusion = re.sub(r"^\s*(💡\s*)?(Висновок для галузі:?\s*)?(💡\s*)?", "", post.conclusion)
    parts.append(f"💡 <b>Висновок для галузі:</b> {md(conclusion)}")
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


def publish(text: str, image: str | None) -> int:
    chat_id = os.environ.get("HOTEL_NEWS_CHAT_ID", "@Sinaptic_Hotel_News")
    if image and visible_len(text) <= CAPTION_LIMIT:
        try:
            r = tg("sendPhoto", chat_id=chat_id, photo=image, caption=text, parse_mode="HTML")
            return r["result"]["message_id"]
        except RuntimeError as err:
            print(f"[tg] фото не пройшло, публікую текстом: {err}")
    r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
           link_preview_options={"prefer_large_media": True, "show_above_text": True})
    return r["result"]["message_id"]


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 6. Модерація в Telegram: чернетка -> кнопки -> публікація
# ---------------------------------------------------------------------------

DRAFT_FILE = Path(__file__).parent / "state" / "draft.json"
MOD_FILE = Path(__file__).parent / "state" / "moderation.json"
REACTIONS_FILE = Path(__file__).parent / "state" / "reactions.json"
AUTO_PUBLISH_AFTER = timedelta(hours=3)   # чернетка о 8:00 -> автопублікація об 11:00
MIN_REVIEW_TIME = timedelta(minutes=30)   # нова версія чернетки — щонайменше 30 хв на перегляд

REVISE_SYSTEM = WRITER_SYSTEM + """

Зараз ти редагуєш уже написаний пост за коментарем власника каналу. Виконай коментар \
точно і мінімально, решту залиш як є. Не додавай фактів, яких немає в пості."""


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_material(story: dict) -> tuple[str, str | None, str]:
    """Факти для поста: кеш -> повний текст із RSS -> сторінка -> (лише якщо мало) веб-пошук."""
    cached = cache_get(story["url"])
    if cached:
        return cached["text"], cached.get("image"), cached.get("final_url") or story["url"]

    text, image, final_url = fetch_article(story["url"])
    rss_text = story.get("fulltext") or ""
    if len(rss_text) > len(text):
        print(f"[story] беру повний текст із RSS ({len(rss_text)} симв.) — безкоштовно")
        LAST_RUN["material"] = "повний текст із RSS (безкоштовно)"
        text = rss_text
    image = image or story.get("image")
    if len(text) < 1500:
        print("[story] сторінка недоступна або коротка — досліджую через веб-пошук")
        LAST_RUN["material"] = "платне дослідження через веб-пошук"
        researched = research_with_web(story)
        if researched.strip() == "NO_FACTS" or researched.strip().endswith("NO_FACTS"):
            print("[story] пошук не знайшов конкретики — Opus не викликаю")
            researched = ""
        text = f"{text}\n\n{researched}".strip()
        m = re.search(r"SOURCE_URL:\s*(https?://\S+)", researched)
        if m and "news.google.com" not in m.group(1):
            final_url = m.group(1).rstrip(").,>")
            if not image:
                _, image, final_url = fetch_article(final_url)
    cache_put(story["url"], text, image, final_url)
    return text, image, final_url


def build_post(state: list[dict], exclude_titles: set[str] = frozenset(),
               queue: list[dict] | None = None) -> dict | None:
    """Знаходить історію і пише пост. Повертає чернетку (dict) або None.

    queue — історії, які редактор уже відібрав зранку (у порядку якості). Кнопка
    «Інша новина» бере наступну з цього списку, а не платить за вибір удруге.
    """
    recent_titles = [p.get("headline") or p["title"] for p in state if not p.get("skipped")]
    skipped_urls = {p["url"] for p in state if p.get("skipped")}

    def remember_skip(story: dict) -> None:
        """Відкинуту історію не досліджуємо вдруге (і не платимо за це)."""
        state.append({"date": now_utc().isoformat(timespec="seconds"),
                      "title": story["title"], "url": story["url"], "skipped": True})

    stories = [s for s in (queue or []) if norm_title(s["title"]) not in exclude_titles
               and s["url"] not in skipped_urls]
    if stories:
        print(f"[select] беру з ранкового відбору редактора, лишилось {len(stories)}")
    else:
        candidates = [c for c in collect_candidates(state)
                      if norm_title(c["title"]) not in exclude_titles]
        if not candidates:
            print("Немає нових кандидатів.")
            return None
        # Порядок історій — лише за якістю (вибір редактора), без компромісів заради економії.
        stories = select_story(candidates, recent_titles)

    for i, story in enumerate(stories):
        print(f"[story] {story['title']}  {story['url']}")
        text, image, final_url = get_material(story)
        facts = text or story["summary"]
        if len(facts) < 300:
            print("[story] замало фактів, беру наступну історію")
            remember_skip(story)
            continue
        original_url = story["url"]
        story = {**story, "url": final_url}

        post = write_post(story, facts, recent_titles)
        if post is None or not post.enough_facts:
            print("[story] замало конкретики для поста, беру наступну історію")
            remember_skip({**story, "url": original_url})
            continue
        if "news.google.com" in post.source_url:
            post.source_url = final_url
        if not image and post.source_url and post.source_url != final_url:
            _, image, _ = fetch_article(post.source_url)

        message = render(post)
        print("\n" + "=" * 60 + f"\n{message}\n" + "=" * 60)
        print(f"Символів: {visible_len(message)}, фото: {image or 'немає'}")
        return {"post": post.model_dump(), "image": image, "title": story["title"],
                "url": final_url, "original_url": original_url,
                "queue": stories[i + 1:]}
    print("Жодна історія не пройшла.")
    return None


def revise_post(post: Post, instruction: str) -> Post | None:
    resp = client.messages.parse(
        model=WRITER_MODEL, max_tokens=8000, output_config={"effort": "medium"},
        system=REVISE_SYSTEM,
        messages=[{"role": "user", "content": (
            f"Поточний пост (JSON):\n{post.model_dump_json(indent=1)}\n\n"
            f"Коментар власника каналу:\n{instruction}")}],
        output_format=Post,
    )
    track(resp, WRITER_MODEL)
    return None if resp.stop_reason == "refusal" else resp.parsed_output


def record_published(state: list[dict], draft: dict, message_id: int) -> None:
    state.append({
        "message_id": message_id,
        "date": now_utc().isoformat(timespec="seconds"),
        "title": draft["title"],
        "headline": draft["post"]["headline"],
        "url": draft["url"],
    })


KEYBOARD = {"inline_keyboard": [
    [{"text": "✅ Опублікувати", "callback_data": "approve"}],
    [{"text": "🔄 Інша новина", "callback_data": "another"},
     {"text": "❌ Сьогодні не публікувати", "callback_data": "skip"}],
]}


def send_draft(admin_id: int, draft: dict, note: str) -> None:
    deadline_kyiv = datetime.fromisoformat(draft["deadline"]).astimezone(KYIV)
    header = (f"📝 <b>{note}</b>\nЯкщо нічого не натиснете — опублікую о "
              f"{deadline_kyiv:%H:%M}. Щоб змінити текст, дайте відповідь (Reply) на цю "
              f"чернетку і напишіть, що виправити.\n\n")
    r = tg("sendMessage", chat_id=admin_id, text=header + render(Post(**draft["post"])),
           parse_mode="HTML", reply_markup=KEYBOARD,
           link_preview_options={"prefer_large_media": True, "show_above_text": True})
    draft["draft_message_id"] = r["result"]["message_id"]


def close_draft_buttons(admin_id: int, draft: dict, status: str) -> None:
    mid = draft.get("draft_message_id")
    if not mid:
        return
    try:
        tg("editMessageReplyMarkup", chat_id=admin_id, message_id=mid,
           reply_markup={"inline_keyboard": []})
    except RuntimeError:
        pass
    tg("sendMessage", chat_id=admin_id, text=status, reply_parameters={"message_id": mid},
       link_preview_options={"is_disabled": True})


def publish_draft(state: list[dict], draft: dict, admin_id: int | None, how: str) -> None:
    message_id = publish(render(Post(**draft["post"])), draft.get("image"))
    record_published(state, draft, message_id)
    draft["status"] = "published"
    print(f"Опубліковано ({how}), пост #{message_id}")
    if admin_id:
        close_draft_buttons(admin_id, draft,
                            f"✅ Опубліковано ({how}): https://t.me/{CHANNEL_HANDLE}/{message_id}")


def save_preview(draft: dict, folder: Path) -> None:
    """Пробна стаття у файл (Markdown) — щоб переглянути її на GitHub, нічого не публікуючи."""
    post = Post(**draft["post"])
    message = render(post)
    md = re.sub(r"<a href=\"([^\"]+)\">(.*?)</a>", r"[\2](\1)", message)
    md = html.unescape(re.sub(r"</?b>", "**", md))
    stamp = datetime.now(KYIV)
    slug = re.sub(r"[^a-z0-9]+", "-", draft["title"].lower())[:50].strip("-") or "post"
    path = folder / f"{stamp:%Y-%m-%d-%H%M}-{slug}.md"
    picked = LAST_RUN.get("ranking", [])
    lines = [
        f"# Пробна стаття — {stamp:%d.%m.%Y %H:%M} (Київ)",
        "",
        "> Нічого не опубліковано: це лише попередній перегляд.",
        "",
        "## Пост, як його побачать у каналі",
        "",
        *([f"![фото до поста]({draft['image']})", ""] if draft.get("image") else []),
        md,
        "",
        "## Як бот обрав і написав статтю",
        "",
        f"- **Обрана історія:** [{draft['title']}]({draft['original_url']})",
        f"- **Чому редактор її обрав:** {LAST_RUN.get('reason', '—')}",
        f"- **Звідки взято факти:** {LAST_RUN.get('material', 'сторінка статті (безкоштовно)')}",
        f"- **Довжина поста:** {visible_len(message)} символів"
        f" ({'влазить' if visible_len(message) <= CAPTION_LIMIT else 'не влазить'} у підпис під фото)",
        f"- **Фото:** {draft.get('image') or 'немає'}",
        "",
        "**П'ятірка редактора** (від найкращої):",
        "",
        *[f"{i}. {t}" for i, t in enumerate(picked, 1)],
        "",
        "## Вартість",
        "",
        "```",
        cost_report(),
        "```",
        "",
        "## Усі кандидати, яких бачив редактор",
        "",
        "| Бали | Тема | Новина | Вік, дн. |",
        "|---|---|---|---|",
        *[f"| {c['score']} | {topic_of(c['title'], c['summary'])} | "
          f"[{c['title'].replace('|', '/')[:110]}]({c['url']}) | {c['age_days'] if c['age_days'] is not None else '?'} |"
          for c in LAST_RUN.get("candidates", [])],
        "",
    ]
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"[preview] збережено: {path}")


def cmd_draft(dry_run: bool) -> int:
    """Ранок: готує пост. Є модератор — надсилає йому чернетку, нема — публікує одразу."""
    state = load_state()
    mod = load_json(MOD_FILE, {})
    old = load_json(DRAFT_FILE, {})
    if not dry_run and old.get("status") == "pending" and old.get("date") == str(now_utc().date()):
        print("Чернетка на сьогодні вже є.")
        return 0
    cache_prune()
    exclude: set[str] = set()
    if dry_run and os.environ.get("PREVIEW_DIR"):
        # Попередні пробні статті рахуємо як уже опубліковані: нова стаття — інша історія,
        # а теми чергуються так само, як у справжньому каналі
        for f in sorted(Path(os.environ["PREVIEW_DIR"]).glob("*.md")):
            text = f.read_text(encoding="utf-8")
            title = re.search(r"\*\*Обрана історія:\*\* \[(.+?)\]\(", text)
            headline = re.search(r"^\S+ \*\*(.+?)\*\*$", text, re.M)
            if title:
                exclude.add(norm_title(title.group(1)))
                state.append({"title": title.group(1), "url": "",
                              "headline": headline.group(1) if headline else title.group(1)})
        print(f"[preview] враховано пробних статей: {len(exclude)}")
    draft = build_post(state, exclude_titles=exclude)
    if draft is None:
        if not dry_run:
            save_state(state)
        return 1
    if dry_run:
        if os.environ.get("PREVIEW_DIR"):
            save_preview(draft, Path(os.environ["PREVIEW_DIR"]))
        if os.environ.get("HOTEL_NEWS_BOT_TOKEN"):
            print(f"[tg] токен бота дійсний: @{tg('getMe')['result']['username']} (пробний запуск)")
        return 0
    admin_id = mod.get("admin_id")
    if not admin_id:
        publish_draft(state, draft, None, "автоматично, модератора не підключено")
        save_state(state)
        return 0
    draft.update(status="pending", date=str(now_utc().date()),
                 deadline=(now_utc() + AUTO_PUBLISH_AFTER).isoformat(timespec="seconds"),
                 rejected=[])
    send_draft(admin_id, draft, "Чернетка на сьогодні")
    save_json(DRAFT_FILE, draft)
    save_state(state)
    return 0


def extend_deadline(draft: dict) -> None:
    min_deadline = now_utc() + MIN_REVIEW_TIME
    if datetime.fromisoformat(draft["deadline"]) < min_deadline:
        draft["deadline"] = min_deadline.isoformat(timespec="seconds")


def cmd_moderate(long_poll: int = 0) -> int:
    """Кожні ~10 хв: читає натискання кнопок і відповіді модератора, діє за ними."""
    state = load_state()
    mod = load_json(MOD_FILE, {})
    draft = load_json(DRAFT_FILE, {})
    admin_id = mod.get("admin_id")

    updates = tg("getUpdates", offset=mod.get("offset", 0), timeout=long_poll,
                 allowed_updates=["message", "callback_query", "message_reaction_count"])["result"]
    reactions = load_json(REACTIONS_FILE, {})
    for upd in updates:
        mod["offset"] = upd["update_id"] + 1
        rc = upd.get("message_reaction_count")
        if rc:  # лічильник реакцій під постом каналу (Telegram надсилає повний поточний стан)
            if (rc["chat"].get("username") or "").lower() == CHANNEL_HANDLE.lower():
                counts = {}
                for r in rc.get("reactions", []):
                    t = r["type"]
                    key = t.get("emoji") or ("⭐" if t.get("type") == "paid" else "custom")
                    counts[key] = counts.get(key, 0) + r["total_count"]
                reactions[str(rc["message_id"])] = {
                    "total": sum(counts.values()), "by_emoji": counts,
                    "updated": now_utc().isoformat(timespec="seconds")}
                print(f"[reactions] пост #{rc['message_id']}: {counts}")
            continue
        msg, cb = upd.get("message"), upd.get("callback_query")
        sender = (msg or cb or {}).get("from", {})
        chat = (msg or {}).get("chat", {})

        # Підключення модератора: перша людина, що написала /start у приватний чат
        if msg and chat.get("type") == "private" and msg.get("text", "").startswith("/start"):
            if not admin_id:
                admin_id = mod["admin_id"] = chat["id"]
                mod["admin_name"] = f"{sender.get('first_name', '')} @{sender.get('username', '')}"
                print(f"[mod] модератор підключений: {mod['admin_name']}")
                tg("sendMessage", chat_id=admin_id, text=(
                    "✅ Ви підключені як модератор Sinaptic Hotel News.\n\n"
                    "Щоранку о 8:00 я надсилатиму вам чернетку поста з кнопками. "
                    "Якщо нічого не натиснете, пост вийде автоматично об 11:00."))
            elif chat["id"] != admin_id:
                tg("sendMessage", chat_id=chat["id"], text="Це службовий бот каналу Sinaptic Hotel News.")
            continue
        if sender.get("id") != admin_id:
            continue  # команди приймаємо лише від модератора

        if cb:
            tg("answerCallbackQuery", callback_query_id=cb["id"])
            if draft.get("status") != "pending" or cb["message"]["message_id"] != draft.get("draft_message_id"):
                tg("sendMessage", chat_id=admin_id, text="Ця чернетка вже неактуальна.")
                continue
            action = cb["data"]
            if action == "approve":
                publish_draft(state, draft, admin_id, "схвалено вами")
            elif action == "skip":
                draft["status"] = "skipped"
                close_draft_buttons(admin_id, draft, "❌ Добре, сьогодні без публікації.")
            elif action == "another":
                close_draft_buttons(admin_id, draft, "🔄 Шукаю іншу новину, це займе кілька хвилин…")
                draft["rejected"].append(norm_title(draft["title"]))
                new = build_post(state, exclude_titles=set(draft["rejected"]),
                                 queue=draft.get("queue"))
                if new is None:
                    tg("sendMessage", chat_id=admin_id,
                       text="Іншої гідної новини не знайшов. Поточна чернетка лишається.")
                    send_draft(admin_id, draft, "Чернетка (без змін)")
                else:
                    new.update(status="pending", date=draft["date"], deadline=draft["deadline"],
                               rejected=draft["rejected"])
                    draft = new
                    extend_deadline(draft)
                    send_draft(admin_id, draft, "Нова чернетка")
        elif msg and msg.get("text") and draft.get("status") == "pending":
            reply_to = (msg.get("reply_to_message") or {}).get("message_id")
            if reply_to != draft.get("draft_message_id"):
                tg("sendMessage", chat_id=admin_id, text=(
                    "Щоб виправити чернетку, натисніть на неї → «Відповісти» і напишіть, що змінити."))
                continue
            tg("sendMessage", chat_id=admin_id, text="✏️ Виправляю…")
            revised = revise_post(Post(**draft["post"]), msg["text"])
            if revised is None:
                tg("sendMessage", chat_id=admin_id, text="Не вдалося виправити, спробуйте сформулювати інакше.")
                continue
            close_draft_buttons(admin_id, draft, "✏️ Виправлена версія нижче.")
            draft["post"] = revised.model_dump()
            extend_deadline(draft)
            send_draft(admin_id, draft, "Виправлена чернетка")

    # Ніхто не відповів до дедлайну — публікуємо, щоб канал не пропускав день
    if draft.get("status") == "pending" and now_utc() >= datetime.fromisoformat(draft["deadline"]):
        publish_draft(state, draft, admin_id, "автоматично, відповіді не було")

    save_json(MOD_FILE, mod)
    if reactions:
        save_json(REACTIONS_FILE, reactions)
    if draft:
        save_json(DRAFT_FILE, draft)
    save_state(state)
    return 0


WATCH_LIMIT = timedelta(hours=4)  # страховка: довше чернетку не чекаємо


def cmd_watch() -> int:
    """Чекає на рішення модератора і реагує за секунди (long polling), поки чернетка не закрита."""
    started = now_utc()
    while now_utc() - started < WATCH_LIMIT:
        try:
            cmd_moderate(long_poll=25)
        except requests.RequestException as err:  # короткий обрив зв'язку з Telegram — не падаємо
            print(f"[watch] зв'язок із Telegram обірвався ({err}), повторюю за 10 с")
            time.sleep(10)
            continue
        if load_json(DRAFT_FILE, {}).get("status") != "pending":
            print("[watch] чернетку закрито, завершую")
            return 0
    print("[watch] вичерпано час очікування")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", nargs="?", default="draft", choices=["draft", "moderate", "watch"])
    ap.add_argument("--dry-run", action="store_true", help="не публікувати, лише показати")
    args = ap.parse_args()
    if args.mode == "moderate":
        return cmd_moderate()
    if args.mode == "watch":
        return cmd_watch()
    code = cmd_draft(args.dry_run)
    if code == 0 and not args.dry_run and load_json(DRAFT_FILE, {}).get("status") == "pending":
        return cmd_watch()  # одразу чекаємо на кнопки, не покладаючись на розклад
    return code


if __name__ == "__main__":
    try:
        code = main()
    finally:
        print(cost_report())
    sys.exit(code)
