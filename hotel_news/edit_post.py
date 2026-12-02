"""
Редагує вже опублікований ботом пост у каналі.

  python hotel_news/edit_post.py <файл.html> [message_id]

Якщо message_id не вказано — бот перебирає останні пости каналу й редагує свій
(Telegram дозволяє боту змінювати лише власні повідомлення, тож чужі не зачепить).
"""
import os
import sys

import requests

TOKEN = os.environ["HOTEL_NEWS_BOT_TOKEN"]
CHAT = os.environ.get("HOTEL_NEWS_CHAT_ID", "@Sinaptic_Hotel_News")


def edit(message_id: int, text: str) -> dict:
    return requests.post(f"https://api.telegram.org/bot{TOKEN}/editMessageText", json={
        "chat_id": CHAT, "message_id": message_id, "text": text, "parse_mode": "HTML",
        "link_preview_options": {"prefer_large_media": True, "show_above_text": True},
    }, timeout=30).json()


def main() -> int:
    text = open(sys.argv[1], encoding="utf-8").read().strip()
    ids = [int(sys.argv[2])] if len(sys.argv) > 2 and sys.argv[2] else range(1, 201)
    for mid in ids:
        r = edit(mid, text)
        if r.get("ok"):
            print(f"Відредаговано пост #{mid}")
            return 0
        if len(ids) == 1:
            print(f"Помилка: {r}")
    print("Пост бота не знайдено")
    return 1


if __name__ == "__main__":
    sys.exit(main())
