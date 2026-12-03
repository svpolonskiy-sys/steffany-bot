import requests
import sys
import os
from datetime import date

ALTEG_API_KEY = os.environ["ALTEG_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
ALTEG_COMPANY_ID = os.environ["ALTEG_COMPANY_ID"]

HEADERS = {
    "Authorization": f"Bearer {ALTEG_API_KEY}",
    "Accept": "application/json"
}

def get_today_records():
    today = date.today().strftime("%Y-%m-%d")
    url = "https://api.alteg.io/api/v1/records"
    params = {"company_id": ALTEG_COMPANY_ID, "start_date": today, "end_date": today, "count": 200}
    r = requests.get(url, headers=HEADERS, params=params)
    return r.json().get("data", [])

def get_staff():
    url = "https://api.alteg.io/api/v1/staff"
    params = {"company_id": ALTEG_COMPANY_ID, "count": 100}
    r = requests.get(url, headers=
