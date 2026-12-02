"""Джерела новин про гостинність. Усі — публічні RSS-стрічки."""

FEEDS = [
    # Галузеві видання
    "https://www.hospitalitynet.org/news/global.xml",
    "https://www.hotelmanagement.net/rss.xml",
    "https://hoteltechnologynews.com/feed/",
    "https://skift.com/feed/",
    "https://www.hoteldive.com/feeds/news/",
    # Google News: тематичні запити з акцентом на AI та автоматизацію
    "https://news.google.com/rss/search?q=hotel+artificial+intelligence+when:7d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+robot+OR+%22AI+concierge%22+when:7d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hospitality+automation+guest+experience+when:7d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=hotel+personalization+guests+when:7d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=%D0%B3%D0%BE%D1%82%D0%B5%D0%BB%D1%8C+%D1%88%D1%82%D1%83%D1%87%D0%BD%D0%B8%D0%B9+%D1%96%D0%BD%D1%82%D0%B5%D0%BB%D0%B5%D0%BA%D1%82+when:14d&hl=uk&gl=UA&ceid=UA:uk",
]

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
}
