
import os
import json
import time
import requests
import xml.etree.ElementTree as ET

from pathlib import Path
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, parse_qs

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

NEWS_FEED_URL = (
    "https://api.io.canada.ca/io-server/gc/news/en/v2"
    "?dept=departmentofcitizenshipandimmigration"
    "&sort=publishedDate&orderBy=desc"
    "&publishedDate%3E=2021-07-23"
    "&pick=50&format=atom"
    "&atomtitle=Immigration%20Refugees%20and%20Citizenship%20Canada"
)

DRAWS_INDEX_URL = (
    "https://www.canada.ca/en/immigration-refugees-citizenship/"
    "corporate/mandate/policies-operational-instructions-agreements/"
    "ministerial-instructions/express-entry-rounds.html"
)

STATE_FILE = Path("state.json")

HEADERS = {
    "User-Agent": "IRCC-Official-Monitor/2.0"
}

session = requests.Session()
session.headers.update(HEADERS)


# --------------------------------------------------
# TELEGRAM
# --------------------------------------------------

def notify(message):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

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
        raise RuntimeError(f"Telegram error: {result}")

    print("Telegram notification sent.")


# --------------------------------------------------
# WEBSITE REQUESTS
# --------------------------------------------------

def get_page(url):
    response = session.get(url, timeout=30)
    response.raise_for_status()
    return response.text


def clean_text(html):
    soup = BeautifulSoup(html, "html.parser")

    main = (
        soup.select_one("#wb-cont")
        or soup.select_one("main")
        or soup.body
        or soup
    )

    for tag in main.select(
        "script, style, nav, footer, header, noscript"
    ):
        tag.decompose()

    return "\n".join(
        line.strip()
        for line in main.get_text("\n").splitlines()
        if line.strip()
    )


# --------------------------------------------------
# STATE MANAGEMENT
# --------------------------------------------------

def load_state():
    if STATE_FILE.exists():
        state = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )
    else:
        state = {}

    state.setdefault("news_initialized", False)
    state.setdefault("news_ids", [])

    state.setdefault("draws_initialized", False)
    state.setdefault("draw_ids", [])

    return state


def save_state(state):
    temporary_file = Path("state.tmp")

    temporary_file.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    temporary_file.replace(STATE_FILE)


# --------------------------------------------------
# IRCC NEWS MONITOR
# --------------------------------------------------

def get_news_entries():
    xml = get_page(NEWS_FEED_URL)
    root = ET.fromstring(xml)

    entries = []

    for entry in root.iter():
        if entry.tag.split("}")[-1] not in ("entry", "item"):
            continue

        item = {}

        for child in entry:
            name = child.tag.split("}")[-1]

            if name in ("id", "guid"):
                item["id"] = child.text or ""

            elif name == "title":
                item["title"] = "".join(
                    child.itertext()
                ).strip()

            elif name == "link":
                item["link"] = (
                    child.attrib.get("href")
                    or child.text
                    or ""
                )

            elif name in ("published", "updated", "pubDate"):
                item["date"] = child.text or ""

            elif name in ("summary", "description", "content"):
                item["summary"] = "".join(
                    child.itertext()
                ).strip()

        identity = item.get("id") or item.get("link")

        if identity and item.get("title"):
            item["id"] = identity
            entries.append(item)

    return entries


def monitor_news(state):
    entries = get_news_entries()

    current_ids = [
        item["id"] for item in entries
    ]

    old_ids = set(state["news_ids"])

    if not state["news_initialized"]:
        print(
            f"News baseline saved: {len(entries)} entries."
        )

    else:
        new_entries = [
            item for item in entries
            if item["id"] not in old_ids
        ]

        for item in reversed(new_entries):
            notify(
                "🆕 NEW OFFICIAL IRCC ANNOUNCEMENT\n\n"
                f"Title: {item['title']}\n"
                f"Date: {item.get('date', 'Not provided')}\n\n"
                f"{item.get('summary', '')[:1200]}\n\n"
                f"Official source:\n{item.get('link', NEWS_FEED_URL)}"
            )

            time.sleep(1)

        print(f"New IRCC announcements: {len(new_entries)}")

    state["news_ids"] = current_ids[:100]
    state["news_initialized"] = True


# --------------------------------------------------
# EXPRESS ENTRY DRAW MONITOR
# --------------------------------------------------

def get_draw_links():
    html = get_page(DRAWS_INDEX_URL)
    soup = BeautifulSoup(html, "html.parser")

    links = {}

    for anchor in soup.select("a[href]"):
        href = urljoin(
            DRAWS_INDEX_URL,
            anchor["href"]
        )

        if "express-entry-rounds/invitations.html" not in href:
            continue

        parsed = urlparse(href)
        params = parse_qs(parsed.query)

        draw_number = params.get("q", [""])[0]

        if not draw_number:
            continue

        links[draw_number] = href

    return links


def get_draw_details(url):
    html = get_page(url)
    text = clean_text(html)

    return text


def monitor_draws(state):
    draw_links = get_draw_links()

    print(
        f"Express Entry draw records discovered: {len(draw_links)}"
    )

    if not draw_links:
        print(
            "WARNING: No individual draw links found. "
            "The official page may have changed its structure."
        )
        return

    current_ids = list(draw_links.keys())
    old_ids = set(state["draw_ids"])

    if not state["draws_initialized"]:
        print(
            f"Express Entry baseline saved: {len(current_ids)} draws."
        )

    else:
        new_draws = [
            draw_id for draw_id in current_ids
            if draw_id not in old_ids
        ]

        for draw_id in new_draws:
            url = draw_links[draw_id]

            try:
                details = get_draw_details(url)

                notify(
                    "📊 NEW EXPRESS ENTRY DRAW DETECTED\n\n"
                    f"Draw number: #{draw_id}\n\n"
                    f"{details[:2300]}\n\n"
                    f"Official source:\n{url}"
                )

                time.sleep(1)

            except Exception as error:
                print(
                    f"Could not retrieve draw #{draw_id}: {error}"
                )
                raise

        print(f"New Express Entry draws: {len(new_draws)}")

    state["draw_ids"] = current_ids[:200]
    state["draws_initialized"] = True


# --------------------------------------------------
# MAIN MONITOR
# --------------------------------------------------

def main():
    print("Starting IRCC monitoring...")

    state = load_state()

    monitor_news(state)
    monitor_draws(state)

    save_state(state)

    print("IRCC monitoring completed.")
    print("Monitoring history saved.")


if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        print(f"MONITORING ERROR: {error}")

        try:
            notify(
                "⚠️ IRCC MONITORING ERROR\n\n"
                f"{str(error)[:1500]}\n\n"
                "Please check GitHub Actions."
            )

        except Exception as notification_error:
            print(
                f"Telegram error: {notification_error}"
            )

        raise
