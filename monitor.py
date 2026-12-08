
import os
import json
import time
import difflib
import requests
import xml.etree.ElementTree as ET

from pathlib import Path
from bs4 import BeautifulSoup
from urllib.parse import urljoin

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

NEWS_URL = (
    "https://www.canada.ca/en/immigration-refugees-citizenship/news.html"
)

DRAWS_URL = (
    "https://www.canada.ca/en/immigration-refugees-citizenship/"
    "services/immigrate-canada/express-entry/rounds-invitations.html"
)

STATE_FILE = Path("state.json")

HEADERS = {
    "User-Agent": "IRCC-Website-Monitor/1.0 contact: website-monitor"
}

session = requests.Session()
session.headers.update(HEADERS)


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
        raise RuntimeError("Telegram notification failed")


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


def newsroom_feeds(html):
    soup = BeautifulSoup(html, "html.parser")
    feeds = {}

    for link in soup.select("a[href]"):
        href = urljoin(NEWS_URL, link["href"])

        if (
            "api.io.canada.ca/io-server/gc/news/" in href
            and "format=atom" in href
        ):
            feeds[href] = link.get_text(" ", strip=True) or "IRCC News"

    return feeds


def parse_feed(url, category):
    xml = get_page(url)
    root = ET.fromstring(xml)

    entries = []

    for entry in root.iter():
        if entry.tag.split("}")[-1] not in ("entry", "item"):
            continue

        item = {}

        for child in entry:
            name = child.tag.split("}")[-1]

            if name == "link":
                item["link"] = (
                    child.attrib.get("href")
                    or child.text
                    or ""
                )
            elif name in ("id", "guid"):
                item["id"] = child.text or ""
            elif name == "title":
                item["title"] = "".join(child.itertext()).strip()
            elif name in ("published", "updated", "pubDate"):
                item["date"] = child.text or ""
            elif name in ("summary", "description"):
                item["summary"] = "".join(child.itertext()).strip()

        identity = item.get("id") or item.get("link")

        if identity and item.get("title"):
            entries.append({
                "id": identity,
                "title": item["title"],
                "link": item.get("link", ""),
                "date": item.get("date", ""),
                "summary": item.get("summary", ""),
                "category": category
            })

    return entries


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))

    return {"pages": {}, "feeds": {}}


def page_changes(state, name, url, new_text):
    old_text = state["pages"].get(name)

    state["pages"][name] = new_text

    if old_text is None:
        return False

    if old_text == new_text:
        return False

    diff = list(difflib.unified_diff(
        old_text.splitlines(),
        new_text.splitlines(),
        fromfile="Previous",
        tofile="Current",
        lineterm=""
    ))

    useful = [
        line for line in diff
        if line.startswith("+") or line.startswith("-")
    ]

    details = "\n".join(useful[:25]) or "Page content changed."

    notify(
        f"🔔 IRCC WEBSITE CHANGE\n\n"
        f"Source: {name}\n\n"
        f"Changes detected:\n{details[:2500]}\n\n"
        f"Official page:\n{url}"
    )

    return True


def main():
    state = load_state()

    # 1. Monitor IRCC newsroom and its official Atom feeds.
    news_html = get_page(NEWS_URL)
    news_text = clean_text(news_html)

    page_changes(
        state,
        "IRCC Newsroom",
        NEWS_URL,
        news_text
    )

    feeds = newsroom_feeds(news_html)
    total_new = 0

    for feed_url, category in feeds.items():
        entries = parse_feed(feed_url, category)

        old_ids = set(
            state["feeds"].get(feed_url, [])
        )

        current_ids = [item["id"] for item in entries]

        if feed_url not in state["feeds"]:
            new_entries = []
        else:
            new_entries = [
                item for item in entries
                if item["id"] not in old_ids
            ]

        for item in reversed(new_entries):
            notify(
                f"🆕 NEW OFFICIAL IRCC ANNOUNCEMENT\n\n"
                f"Category: {category}\n"
                f"Title: {item['title']}\n"
                f"Date: {item['date']}\n\n"
                f"{item['summary'][:1000]}\n\n"
                f"Official link:\n{item['link'] or feed_url}"
            )
            total_new += 1
            time.sleep(1)

        state["feeds"][feed_url] = current_ids[:100]

    # 2. Monitor Express Entry rounds page.
    draws_html = get_page(DRAWS_URL)
    draws_text = clean_text(draws_html)

    page_changes(
        state,
        "Express Entry Rounds of Invitations",
        DRAWS_URL,
        draws_text
    )

    STATE_FILE.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    print(f"Newsroom feeds discovered: {len(feeds)}")
    print(f"New announcements: {total_new}")
    print("Monitoring completed successfully.")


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
            print(f"Telegram error: {notification_error}")

        raise
