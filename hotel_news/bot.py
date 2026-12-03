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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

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
    tools = [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 3},
        # Стаття займає 2-5 тис. токенів; ліміт відрізає лише меню, рекламу й коментарі
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 2,
         "max_content_tokens": 8000},
    ]
    for _ in range(4):  # продовження після pause_turn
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
    headline: str = Field(description="Заголовок у стилі Forbes: суть + бізнес-ставка, бажано "
                          "з цифрою, 60-110 символів, без емодзі")
    paragraphs: list[str] = Field(description="4-5 абзаців по 1-3 речення: лід, деталі з цифрами, "
                                  "позиція компанії, контекст/прецедент. Кожен абзац починається "
                                  "з одного тематичного емодзі. Головне — **жирним**")
    conclusion: str = Field(description="Висновок для галузі: 1-2 речення про наслідки для "
                            "готельного бізнесу, без префікса «Висновок»")
    hashtags: list[str] = Field(description="3 хештеги без #: тема, технологія/процес, бренд")
    source_name: str = Field(description="Назва видання-першоджерела")
    source_url: str = Field(description="Пряме посилання на першоджерело")


WRITER_SYSTEM = """Ти — автор Telegram-каналу Sinaptic Hotel News і пишеш у стилі журналу \
Forbes: діловий аналітичний текст про готельний бізнес, сервіс і технології (AI, \
автоматизацію) для власників і менеджерів готелів в Україні. Природна українська, \
не калька з англійської.

Стиль Forbes:
• Головне питання будь-якої історії — гроші, ефективність, ризики й репутація бізнесу. \
Навіть курйозну чи смішну історію подавай через бізнес-кут: що вона означає для компанії \
і галузі. Тон стриманий, упевнений, без емоцій, без іронії і без художніх прикрас.
• ЗАГОЛОВОК — суть і ставка, бажано з цифрою або контрастом («Рецепція з Індії: як \
економія на персоналі обернулася для Best Western 800 000 переглядів критики»).
• 1-й абзац (лід) — хто, що сталося і чому це важливо для бізнесу. Компанію одразу \
позиціонуй («одна з найбільших готельних мереж світу»), якщо це підтверджено матеріалом.
• 2-й абзац — деталі та цифри: результати, масштаб, реакція клієнтів або ринку, \
коротка цитата.
• 3-й абзац — позиція компанії: нейтрально, з цитатою, якщо вона є; масштаб компанії \
в цифрах (готелі, бренди, країни, виручка), якщо вони є в матеріалі.
• 4-й абзац — контекст або прецедент: чому це тенденція, а не випадок.
• ВИСНОВОК ДЛЯ ГАЛУЗІ — 1-2 речення: що з цього випливає для ринку й готельєрів. \
Тут дозволена редакційна оцінка, але без вигаданих цифр.
• Обсяг усього тексту — 1100-1500 символів. Короткі абзаци, без підзаголовків-рубрик.

Журнальне оформлення (обов'язково):
• Чітка структура: кожен абзац — одна думка, між абзацами порожній рядок.
• Виділяй **жирним** головне й найцікавіше: ключові цифри, назви, сильні тези — \
3-6 коротких фрагментів на текст. Не виділяй цілі речення.
• Емодзі — обережно і за змістом: одне до заголовка і по одному на початку кожного абзацу, \
яке точно пасує до його суті (🏨 готель, 📱 соцмережі, 📊 цифри, 🏢 компанія, 🔁 прецедент, \
🤖 AI, ⚙️ технологія, 💰 гроші, ⚠️ ризик, 😅 курйоз тощо). Усередині речень емодзі не став. \
Перед висновком — 💡.

Точність (найважливіше):
• Лише факти з наданого матеріалу. Нічого не вигадуй: ні цифр, ні цитат, ні назв.
• Точно передавай, хто що зробив: хто знімав, хто заселявся, хто говорив, стать людей. \
Якщо в матеріалі це неясно — пиши нейтрально, не домислюй.
• Непідтверджене подавай як непідтверджене («імовірно», «за словами автора відео»).
• Якщо історії більше двох тижнів, не подавай її як сьогоднішню новину: вкажи час \
(«у березні», «торік») або подай як кейс.
• Якщо матеріалу замало для повноцінного тексту з конкретикою, постав enough_facts=false. \
Ніколи не пиши, що «подробиць обмаль».
• Посилання на джерело — лише пряме на статтю видання, не на news.google.com.
• Англійські галузеві терміни (pace, RevPAR, ADR, upsell, look-to-book тощо) при першій \
згадці пояснюй українською коротко в дужках або одним реченням: читач — не лише \
revenue-менеджер.
• Без канцеляриту і кліше («у сучасному світі», «не секрет, що»). Числа — цифрами, \
суми — у валюті оригіналу. Назви брендів і готелів — латиницею, як в оригіналі.

Приклад тексту, погодженого власником каналу (орієнтир стилю, структури й оформлення, \
не шаблон фраз):

🛎 Рецепція з Індії: як економія на персоналі обернулася для Best Western 800 000 переглядів критики

🏨 **Best Western**, одна з найбільших готельних мереж світу, опинилася в центрі дискусії про \
**межі автоматизації**. Гостя готелю мережі в San Jose (Каліфорнія) заселялася через кіоск: \
працівник говорив із нею з відеоекрана, імовірно з Індії. Стійка реєстрації поруч стояла порожня.

📱 Відео зняв інший відвідувач готелю, автор TikTok-акаунта HigherUpWellness. Він назвав таке \
заселення «антиутопічним» і зауважив, що віддалений працівник «справляється дуже погано». \
Ролик зібрав понад **800 000 переглядів**, а глядачі в коментарях вимагали «повернути живе \
спілкування».

🏢 Позиція компанії обережна. У WorldHotels, групі, до якої входить Best Western (понад \
**4 000 готелів** і **18 брендів** у 100+ країнах), пояснили: віддалену рецепцію використовують \
окремі незалежні готелі мережі, і вона має **«доповнювати, а не замінювати персонал»**. \
За даними компанії, працівники під час зйомки були на місці.

🔁 Це не перший подібний випадок. У 2025 році вірусне відео з кіоском у La Quinta у Флориді \
викликало таку саму хвилю критики, і, за даними Wyndham, якій належить бренд, власник готелю \
пообіцяв прибрати кіоск.

💡 Висновок для галузі: віддалена рецепція скорочує витрати на зміну, але сервіс у гостинності \
досі оцінюють **за першим контактом**. Один невдалий ролик може коштувати бренду більше, ніж \
рік зекономлених зарплат."""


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
        text = rss_text
    image = image or story.get("image")
    if len(text) < 1500:
        print("[story] сторінка недоступна або коротка — досліджую через веб-пошук")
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


def cmd_draft(dry_run: bool) -> int:
    """Ранок: готує пост. Є модератор — надсилає йому чернетку, нема — публікує одразу."""
    state = load_state()
    mod = load_json(MOD_FILE, {})
    old = load_json(DRAFT_FILE, {})
    if old.get("status") == "pending" and old.get("date") == str(now_utc().date()):
        print("Чернетка на сьогодні вже є.")
        return 0
    cache_prune()
    draft = build_post(state)
    if draft is None:
        if not dry_run:
            save_state(state)
        return 1
    if dry_run:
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
        cmd_moderate(long_poll=25)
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
