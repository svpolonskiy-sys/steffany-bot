"""Джерела новин про гостинність. Усі — публічні RSS-стрічки."""

FEEDS = [
    # Галузеві видання
    "https://www.hospitalitynet.org/news/global.xml",
    "https://www.hotelmanagement.net/rss.xml",
    "https://hoteltechnologynews.com/feed/",
    "https://skift.com/feed/",
    "https://www.hoteldive.com/feeds/news/",
    # Hotel tech та AI: найвища частка історій про AI і кейсів із цифрами
    "https://www.hotelspeak.com/feed/",
    "https://en.10minhotel.com/feed/",
    "https://www.travolution.com/rss",
    "https://www.revfine.com/feed/",
    # Регіони: Близький Схід, Азія, Німеччина/Австрія/Швейцарія, Україна
    "https://www.hoteliermiddleeast.com/feed",
    "https://www.ttgasia.com/feed/",
    "https://www.tophotel.de/feed/",
    "https://horeca-ukraine.com/feed/",
    # Сильні тех-медіа, що блокують RSS для ботів, — беремо через Google News
    "https://news.google.com/rss/search?q=site:phocuswire.com+hotel+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=site:hospitalitytech.com+hotel+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Google News: тематичні запити під аудиторію каналу — керівники, менеджери, маркетологи готелів
    # AI і нові технології для гостя
    "https://news.google.com/rss/search?q=hotel+artificial+intelligence+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+(%22AI+agent%22+OR+%22voice+AI%22+OR+%22generative+AI%22)+guests+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+robot+OR+%22AI+concierge%22+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+(IoT+OR+sensors+OR+%22smart+room%22+OR+%22digital+key%22+OR+%22guest+app%22)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Інженерні мережі сучасних готелів: енергія, клімат, вода, «розумна» будівля
    "https://news.google.com/rss/search?q=hotel+(HVAC+OR+%22energy+management%22+OR+%22smart+building%22+OR+%22heat+pump%22+OR+%22building+management%22)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Залучення й утримання гостей, маркетинг
    "https://news.google.com/rss/search?q=hotel+(%22loyalty+program%22+OR+%22direct+bookings%22+OR+%22guest+retention%22+OR+%22repeat+guests%22)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+marketing+(campaign+OR+personalization+OR+CRM)+guests+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Першокласний сервіс і досвід гостя
    "https://news.google.com/rss/search?q=hospitality+automation+guest+experience+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+personalization+guests+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Курйози, смішні й вірусні історії з готелів — рубрика «для настрою», періодично
    "https://news.google.com/rss/search?q=hotel+guest+(funny+OR+bizarre+OR+weird+OR+viral)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=%22strangest+hotel%22+OR+%22unusual+hotel+request%22+OR+%22hotel+staff+went+viral%22+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+robot+(funny+OR+fail+OR+viral)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=%22front+desk%22+hotel+guest+(TikTok+OR+Reddit)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+site:soranews24.com+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+go%C5%9B%C4%87+(dziwne+OR+zabawne+OR+nietypowe)+when:{window}&hl=pl&gl=PL&ceid=PL:pl",
    # Європа: AI і роботи в польських і німецьких готелях
    "https://news.google.com/rss/search?q=hotel+sztuczna+inteligencja+when:{window}&hl=pl&gl=PL&ceid=PL:pl",
    "https://news.google.com/rss/search?q=hotel+KI+Roboter+when:{window}&hl=de&gl=DE&ceid=DE:de",
    # Україна: AI в готелях
    "https://news.google.com/rss/search?q=%D0%B3%D0%BE%D1%82%D0%B5%D0%BB%D1%8C+%D1%88%D1%82%D1%83%D1%87%D0%BD%D0%B8%D0%B9+%D1%96%D0%BD%D1%82%D0%B5%D0%BB%D0%B5%D0%BA%D1%82+when:{window}&hl=uk&gl=UA&ceid=UA:uk",
]

# Вікна пошуку: спершу тиждень; якщо свіжого замало — розширюємо, але не далі 360 днів
SEARCH_WINDOWS_DAYS = [7, 30, 90, 180, 360]
MIN_CANDIDATES = 15  # скільки нових кандидатів достатньо, щоб не розширювати вікно

# Слова, що піднімають новину в рейтингу, згруповані за темами каналу.
# Редактору показуємо найкращі новини з КОЖНОЇ теми, щоб AI не витісняв інженерію чи маркетинг.
TOPIC_KEYWORDS = {
    "ai": {
        "ai": 3, "artificial intelligence": 3, "genai": 3, "generative": 3, "chatgpt": 3,
        "agentic": 3, "ai agent": 3, "llm": 3, "machine learning": 3, "robot": 3,
        "automation": 3, "automated": 2, "chatbot": 3, "concierge": 2, "voice assistant": 3,
        "voice ai": 3, "штучн": 3, "автоматиз": 3, "робот": 3,
        "sztuczn": 3, "automatyzac": 3, "künstlich": 3, "automatisier": 3, "humanoid": 3,
    },
    "tech": {
        "contactless": 2, "keyless": 2, "digital key": 3, "mobile key": 3, "check-in": 2,
        "self-service": 2, "kiosk": 2, "smart room": 3, "iot": 3, "sensor": 2, "guest app": 2,
        "innovation": 2, "technology": 1, "tech": 1, "pilot": 2, "launch": 1, "first": 1,
    },
    "engineering": {
        "hvac": 3, "energy": 2, "smart building": 3, "building management": 3, "heat pump": 3,
        "solar": 2, "water": 1, "emission": 2, "decarboni": 2, "electrific": 2, "wi-fi": 2,
        "wifi": 2, "network": 1, "predictive maintenance": 3, "maintenance": 1, "engineer": 2,
        "енерг": 2, "інженер": 2,
    },
    "marketing": {
        "loyalty": 2, "retention": 3, "repeat guest": 3, "direct booking": 3, "crm": 3,
        "personaliz": 3, "personalis": 3, "campaign": 2, "marketing": 2, "upsell": 2,
        "conversion": 2, "review": 1, "social media": 1, "influencer": 1, "маркетинг": 2,
        "лояльн": 2,
    },
    "fun": {
        "funny": 3, "hilarious": 3, "bizarre": 3, "weird": 3, "viral": 3, "strange": 2,
        "quirky": 2, "unusual": 2, "odd": 2, "prank": 2, "tiktok": 2, "left behind": 2,
        "lost and found": 2, "смішн": 3, "дивн": 3, "курйоз": 3, "вірусн": 3,
        "zabawn": 3, "dziwn": 3, "nietypow": 2, "śmieszn": 3, "kurios": 3, "skurril": 3,
        "lustig": 2,
    },
    "service": {
        "guest experience": 3, "guest satisfaction": 3, "service": 1, "hospitality culture": 2,
        "staff": 1, "training": 1, "сервіс": 2, "обслуговуван": 2,
    },
}

# Не тема каналу: призначення, угоди, відкриття, фінзвітність — опускаємо нижче
NEGATIVE_KEYWORDS = {
    "appoint": -4, "names": -2, "promoted": -3, "general manager": -3, "joins as": -3,
    "acquires": -3, "acquisition": -2, "earnings": -4, "quarter": -2,
    "financing": -3, "refinanc": -3, "loan": -3, "transaction": -2, "portfolio": -2,
    "groundbreaking": -3, "breaks ground": -3, "signs": -2, "management agreement": -3,
    "призначен": -4, "nominacj": -3, "ernannt": -3,
}

# Новина без жодного з цих слів, найімовірніше, не про готелі — сильно опускаємо
HOTEL_WORDS = ["hotel", "hospitality", "resort", "guest", "lodging", "hotelier", "готел",
               "гост", "hotelarz", "gość", "gości", "gastgeber"]
NOT_HOTEL_PENALTY = -15
PER_TOPIC = 8  # скільки найкращих новин кожної теми показати редактору

PRIORITY_KEYWORDS = {k: w for topic in TOPIC_KEYWORDS.values() for k, w in topic.items()}
PRIORITY_KEYWORDS.update(NEGATIVE_KEYWORDS)
