
import os
import json
import requests
import xml.etree.ElementTree as ET

from pathlib import Path
from bs4 import BeautifulSoup

# ==================================================
# CONFIGURATION
# ==================================================

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

# Official IRCC RSS feed
NEWS_FEED_URL = (
    "https://api.io.canada.ca/io-server/gc/news/en/v2"
    "?dept=departmentofcitizenshipandimmigration"
    "&sort=publishedDate&orderBy=desc"
    "&publishedDate%3E=2021-07-23"
    "&pick=50&format=atom"
    "&atomtitle=Immigration,%20Refugees%20and%20Citizenship%20Canada"
)

# Official IRCC Express Entry draw data
DRAWS_JSON_URL = (
    "https://www.canada.ca/content/dam/ircc/"
    "documents/json/ee_rounds_123_en.json"
)

DRAW_DETAIL_URL = (
    "https://www.canada.ca/en/immigration-refugees-citizenship/"
    "corporate/mandate/policies-operational-instructions-agreements/"
    "ministerial-instructions/express-entry-rounds/invitations.html?q="
)

STATE_FILE = Path("state.json")

HEADERS = {
    "User-Agent": "IRCC-Official-Monitor/3.0"
}

session = requests.Session()
session.headers.update(HEADERS)


# ==================================================
# TELEGRAM
# ==================================================

def notify(message):
    url = (
        f"https://api.telegram.org/bot"
        f"{BOT_TOKEN}/sendMessage"
    )

    response = session.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message[:4000],
            "disable_web_page_preview": True
        },
        timeout=20
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram API error: {result}"
        )

    print("Telegram notification sent.")


# ==================================================
# STATE MANAGEMENT
# ==================================================

def load_state():
    if STATE_FILE.exists():
        try:
            state = json.loads(
                STATE_FILE.read_text(encoding="utf-8")
            )
        except (json.JSONDecodeError, OSError):
            state = {}
    else:
        state = {}

    # New monitoring version: establish a clean baseline
    if state.get("schema_version") != 3:
        print("New monitor version. Creating fresh baseline.")

        state = {
            "schema_version": 3,
            "news_initialized": False,
            "news_ids": [],
            "draws_initialized": False,
            "draw_ids": []
        }

    return state


def save_state(state):
    temp_file = Path("state.tmp")

    temp_file.write_text(
        json.dumps(
            state,
            indent=2,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )

    temp_file.replace(STATE_FILE)


# ==================================================
# IRCC NEWS RSS
# ==================================================

def get_news():
    response = session.get(
        NEWS_FEED_URL,
        timeout=30
    )

    response.raise_for_status()

    root = ET.fromstring(response.content)

    entries = []

    for entry in root.iter():

        if entry.tag.split("}")[-1] != "entry":
            continue

        item = {}

        for child in entry:

            name = child.tag.split("}")[-1]

            if name == "id":
                item["id"] = child.text or ""

            elif name == "title":
                item["title"] = "".join(
                    child.itertext()
                ).strip()

            elif name == "link":
                if child.attrib.get("rel", "alternate") == "alternate":
                    item["link"] = (
                        child.attrib.get("href")
                        or child.text
                        or ""
                    )

            elif name in ("published", "updated"):
                item["date"] = child.text or ""

            elif name in ("summary", "content"):
                raw = "".join(child.itertext())
                item["summary"] = BeautifulSoup(
                    raw, "html.parser"
                ).get_text(" ", strip=True)

        identity = item.get("id") or item.get("link")

        if identity and item.get("title"):
            item["id"] = identity
            entries.append(item)

    if not entries:
        raise RuntimeError(
            "IRCC RSS feed returned zero entries. "
            "Check the official feed response."
        )

    return entries


def monitor_news(state):

    entries = get_news()

    current_ids = [
        item["id"] for item in entries
    ]

    old_ids = set(state["news_ids"])

    print(f"IRCC news entries retrieved: {len(entries)}")

    # First run: save existing news without alerting
    if not state["news_initialized"]:

        state["news_ids"] = current_ids[:200]
        state["news_initialized"] = True

        save_state(state)

        print(
            f"News baseline saved: {len(current_ids)} entries."
        )

        return

    new_entries = [
        item for item in reversed(entries)
        if item["id"] not in old_ids
    ]

    for item in new_entries:

        message = (
            "🆕 NEW OFFICIAL IRCC ANNOUNCEMENT\n\n"
            f"Title: {item['title']}\n"
            f"Date: {item.get('date', 'Not provided')}\n\n"
            f"{item.get('summary', '')[:1200]}\n\n"
            "Official source:\n"
            f"{item.get('link', NEWS_FEED_URL)}"
        )

        notify(message)

        state["news_ids"].append(item["id"])
        state["news_ids"] = state["news_ids"][-200:]

        save_state(state)

    print(f"New IRCC announcements: {len(new_entries)}")


# ==================================================
# EXPRESS ENTRY DRAWS - OFFICIAL JSON
# ==================================================

def get_draws():

    response = session.get(
        DRAWS_JSON_URL,
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    rounds = data.get("rounds")

    if not isinstance(rounds, list) or not rounds:
        raise RuntimeError(
            "Official IRCC draw JSON returned no draw records."
        )

    return rounds


def monitor_draws(state):

    rounds = get_draws()

    print(
        f"Express Entry draw records discovered: {len(rounds)}"
    )

    current_ids = [
        str(draw["drawNumber"])
        for draw in rounds
        if draw.get("drawNumber")
    ]

    if not current_ids:
        raise RuntimeError(
            "No valid Express Entry draw numbers found."
        )

    old_ids = set(state["draw_ids"])

    # First run: save existing draws without alerting
    if not state["draws_initialized"]:

        state["draw_ids"] = current_ids[:500]
        state["draws_initialized"] = True

        save_state(state)

        print(
            f"Express Entry baseline saved: {len(current_ids)} draws."
        )

        return

    new_draws = [
        draw for draw in rounds
        if str(draw.get("drawNumber", "")) not in old_ids
    ]

    for draw in reversed(new_draws):

        number = str(draw.get("drawNumber", ""))
        date = draw.get("drawDateFull", "Not provided")
        category = draw.get("drawName", "Not provided")
        invitations = draw.get("drawSize", "Not provided")
        crs = draw.get("drawCRS", "Not provided")

        url = DRAW_DETAIL_URL + number

        message = (
            "📊 NEW EXPRESS ENTRY DRAW\n\n"
            f"Draw number: #{number}\n"
            f"Date: {date}\n"
            f"Category: {category}\n"
            f"Invitations issued: {invitations}\n"
            f"CRS cut-off: {crs}\n\n"
            "Official IRCC source:\n"
            f"{url}"
        )

        notify(message)

        state["draw_ids"].append(number)
        state["draw_ids"] = state["draw_ids"][-500:]

        save_state(state)

    print(f"New Express Entry draws: {len(new_draws)}")


# ==================================================
# MAIN
# ==================================================

def main():

    print("================================")
    print("IRCC MONITOR STARTED")
    print("================================")

    state = load_state()

    # Monitor both official sources
    monitor_news(state)
    monitor_draws(state)

    save_state(state)

    print("================================")
    print("MONITORING COMPLETED SUCCESSFULLY")
    print("Monitoring history saved.")
    print("================================")


if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        print(f"MONITORING ERROR: {error}")

        try:
            notify(
                "⚠️ IRCC MONITORING ERROR\n\n"
                f"{str(error)[:1500]}\n\n"
                "Please check GitHub Actions logs."
            )

        except Exception as notification_error:

            print(
                f"Telegram notification error: "
                f"{notification_error}"
            )

        raise
