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
    # Google News: тематичні запити з акцентом на AI та автоматизацію
    "https://news.google.com/rss/search?q=hotel+artificial+intelligence+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+robot+OR+%22AI+concierge%22+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hospitality+automation+guest+experience+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+personalization+guests+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Смішні, дивні та вірусні історії з готелів — тримають увагу на каналі
    "https://news.google.com/rss/search?q=hotel+guest+(funny+OR+bizarre+OR+weird+OR+viral)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=%22strangest+hotel%22+OR+%22unusual+hotel+request%22+OR+%22hotel+staff+went+viral%22+when:{window}&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+robot+(funny+OR+fail+OR+viral)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Історії гостей із TikTok/Reddit, переказані медіа (сам Reddit блокує ботів)
    "https://news.google.com/rss/search?q=%22front+desk%22+hotel+guest+(TikTok+OR+Reddit)+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Японія: дивні готелі та унікальний сервіс
    "https://news.google.com/rss/search?q=hotel+site:soranews24.com+when:{window}&hl=en-US&gl=US&ceid=US:en",
    # Польща: AI в готелях і курйози
    "https://news.google.com/rss/search?q=hotel+sztuczna+inteligencja+when:{window}&hl=pl&gl=PL&ceid=PL:pl",
    "https://news.google.com/rss/search?q=hotel+go%C5%9B%C4%87+(dziwne+OR+zabawne+OR+nietypowe)+when:{window}&hl=pl&gl=PL&ceid=PL:pl",
    # Німеччина: KI і роботи в готелях
    "https://news.google.com/rss/search?q=hotel+KI+Roboter+when:{window}&hl=de&gl=DE&ceid=DE:de",
    "https://news.google.com/rss/search?q=%D0%B3%D0%BE%D1%82%D0%B5%D0%BB%D1%8C+%D1%88%D1%82%D1%83%D1%87%D0%BD%D0%B8%D0%B9+%D1%96%D0%BD%D1%82%D0%B5%D0%BB%D0%B5%D0%BA%D1%82+when:{window}&hl=uk&gl=UA&ceid=UA:uk",
]

# Вікна пошуку: спершу тиждень; якщо свіжого замало — розширюємо, але не далі 360 днів
SEARCH_WINDOWS_DAYS = [7, 30, 90, 180, 360]
MIN_CANDIDATES = 15  # скільки нових кандидатів достатньо, щоб не розширювати вікно

# Слова, що піднімають новину в рейтингу кандидатів (теми каналу)
PRIORITY_KEYWORDS = {
    # AI / автоматизація — найвища вага
    "ai": 3, "artificial intelligence": 3, "genai": 3, "generative": 3, "chatgpt": 3,
    "agentic": 3, "ai agent": 3, "llm": 3, "machine learning": 3, "robot": 3,
    "automation": 3, "automated": 2, "chatbot": 3, "concierge": 2, "voice assistant": 3,
    "штучн": 3, "автоматиз": 3, "робот": 3,
    # Сервіс і досвід гостя
    "guest experience": 2, "personaliz": 2, "personalis": 2, "loyalty": 1,
    "contactless": 2, "keyless": 2, "check-in": 2, "self-service": 2, "kiosk": 2,
    "smart room": 2, "iot": 2, "revenue management": 1, "upsell": 1, "review": 1,
    "guest": 1, "service": 1, "innovation": 1, "technology": 1, "tech": 1,
    "unique": 1, "first": 1, "world's": 1,
    # Гумор і дивовижі — те, що пересилають друзям
    "funny": 3, "hilarious": 3, "bizarre": 3, "weird": 3, "viral": 3, "strange": 2,
    "quirky": 2, "unusual": 2, "odd": 2, "prank": 2, "tiktok": 2, "left behind": 2,
    "lost and found": 2, "pet": 1, "dog": 1, "cat": 1, "request": 1,
    "смішн": 3, "дивн": 3, "курйоз": 3, "вірусн": 3,
    # Польська та німецька — для нових регіональних джерел
    "sztuczn": 3, "automatyzac": 3, "künstlich": 3, "automatisier": 3, "humanoid": 3,
    "zabawn": 3, "dziwn": 3, "nietypow": 2, "śmieszn": 3, "kurios": 3, "skurril": 3, "lustig": 2,
}
