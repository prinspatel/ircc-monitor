
import os
import re
import json
import time
import hashlib
import requests
import xml.etree.ElementTree as ET

from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlsplit, urlunsplit
from bs4 import BeautifulSoup

# ============================================================
# CONFIGURATION
# ============================================================

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

STATE_FILE = Path("state.json")

NEWS_FEED_URL = (
    "https://api.io.canada.ca/io-server/gc/news/en/v2"
    "?dept=departmentofcitizenshipandimmigration"
    "&sort=publishedDate&orderBy=desc"
    "&publishedDate%3E=2021-07-23"
    "&pick=50&format=atom"
    "&atomtitle=Immigration,%20Refugees%20and%20Citizenship%20Canada"
)

DRAWS_JSON_URL = (
    "https://www.canada.ca/content/dam/ircc/"
    "documents/json/ee_rounds_123_en.json"
)

DRAW_DETAIL_URL = (
    "https://www.canada.ca/en/immigration-refugees-citizenship/"
    "corporate/mandate/policies-operational-instructions-agreements/"
    "ministerial-instructions/express-entry-rounds/invitations.html?q="
)

# Official government pages to monitor directly.
SEED_URLS = [
    # IRCC news and announcements
    "https://www.canada.ca/en/immigration-refugees-citizenship/news.html",
    "https://www.canada.ca/en/immigration-refugees-citizenship/news/notices.html",

    # Permanent residence and Express Entry
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada.html",
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada/express-entry.html",
    "https://www.canada.ca/en/immigration-refugees-citizenship/corporate/mandate/policies-operational-instructions-agreements/ministerial-instructions/express-entry-rounds/invitations.html",

    # Work and study permits
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/work-canada/work-permit.html",
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/study-canada/study-permit.html",

    # Other immigration programs
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/canadian-citizenship.html",
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada/sponsor-family-members.html",
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/application/check-processing-times.html",
    "https://www.canada.ca/en/immigration-refugees-citizenship/corporate/publications-manuals/operational-bulletins-manuals.html",

    # Ontario Immigrant Nominee Program
    "https://www.ontario.ca/page/ontario-immigrant-nominee-program-oinp",
    "https://www.ontario.ca/page/2026-ontario-immigrant-nominee-program-updates",
]

ALLOWED_HOSTS = {
    "canada.ca",
    "www.canada.ca",
    "ontario.ca",
    "www.ontario.ca",
}

RELEVANT_LINK_WORDS = (
    "immigration", "immigrate", "permanent-residence", "express-entry",
    "work-permit", "study-permit", "citizenship", "sponsor",
    "nominee", "oinp", "refugee", "asylum", "visa", "permit",
    "program", "policy", "ministerial", "operational",
    "processing-time", "special-measures", "international-mobility",
)

MAX_PAGES_PER_RUN = 45
MAX_STORED_PAGES = 800
REQUEST_TIMEOUT = 15
CRAWL_TIME_LIMIT_SECONDS = 100

HEADERS = {
    "User-Agent": "Official-Immigration-Monitor/4.0 (government webpage monitoring)"
}

session = requests.Session()
session.headers.update(HEADERS)


# ============================================================
# TELEGRAM
# ============================================================

def notify(message):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

    response = session.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message[:4000],
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    response.raise_for_status()

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")

    print("Telegram notification sent.")


# ============================================================
# STATE MANAGEMENT — VERSION 4
# ============================================================

def load_state():
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raise RuntimeError(
                "Could not read state.json safely. "
                "Monitoring history has not been reset."
            )
    else:
        state = {}

    # Preserve all existing Version 3 news and draw history.
    if not isinstance(state, dict):
        raise RuntimeError("state.json has an invalid format.")

    state.setdefault("news_initialized", False)
    state.setdefault("news_ids", [])
    state.setdefault("draws_initialized", False)
    state.setdefault("draw_ids", [])

    # New Version 4 webpage monitoring history.
    state.setdefault("pages_initialized", False)
    state.setdefault("page_hashes", {})
    state.setdefault("page_titles", {})

    state["schema_version"] = 4

    print("Monitoring history loaded. Schema version: 4")
    print(f"Saved news IDs: {len(state['news_ids'])}")
    print(f"Saved draw IDs: {len(state['draw_ids'])}")
    print(f"Saved webpage records: {len(state['page_hashes'])}")

    return state


def save_state(state):
    temp_file = Path("state.tmp")
    temp_file.write_text(
        json.dumps(state, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temp_file.replace(STATE_FILE)


# ============================================================
# URL HANDLING
# ============================================================

def canonical_url(url):
    """Remove fragments and query strings to avoid duplicate page records."""
    parts = urlsplit(url)

    scheme = "https"
    host = (parts.hostname or "").lower()

    if host not in ALLOWED_HOSTS:
        return None

    path = re.sub(r"/+", "/", parts.path or "/")

    if path != "/" and path.endswith("/"):
        path = path[:-1]

    return urlunsplit((scheme, host, path, "", ""))


def is_relevant_url(url):
    canonical = canonical_url(url)
    if not canonical:
        return False

    parts = urlsplit(canonical)
    path = parts.path.lower()

    if path.endswith((".pdf", ".jpg", ".jpeg", ".png", ".zip", ".doc", ".docx")):
        return False

    if any(word in path for word in RELEVANT_LINK_WORDS):
        return True

    return False


# ============================================================
# IRCC NEWS RSS
# ============================================================

def get_news():
    response = session.get(NEWS_FEED_URL, timeout=REQUEST_TIMEOUT)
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
                item["title"] = "".join(child.itertext()).strip()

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
        raise RuntimeError("IRCC RSS feed returned zero entries.")

    return entries


def monitor_news(state):
    entries = get_news()
    current_ids = [item["id"] for item in entries]
    old_ids = set(state["news_ids"])

    print(f"IRCC RSS entries retrieved: {len(entries)}")

    if not state["news_initialized"]:
        state["news_ids"] = current_ids[:200]
        state["news_initialized"] = True
        save_state(state)
        print("IRCC news baseline saved.")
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

    print(f"New IRCC RSS announcements: {len(new_entries)}")


# ============================================================
# EXPRESS ENTRY DRAWS
# ============================================================

def get_draws():
    response = session.get(DRAWS_JSON_URL, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    data = response.json()
    rounds = data.get("rounds")

    if not isinstance(rounds, list) or not rounds:
        raise RuntimeError("Official IRCC draw JSON returned no records.")

    return rounds


def monitor_draws(state):
    rounds = get_draws()

    print(f"Express Entry draw records retrieved: {len(rounds)}")

    current_ids = [
        str(draw["drawNumber"])
        for draw in rounds
        if draw.get("drawNumber")
    ]

    if not current_ids:
        raise RuntimeError("No valid Express Entry draw numbers found.")

    old_ids = set(state["draw_ids"])

    if not state["draws_initialized"]:
        state["draw_ids"] = current_ids[:500]
        state["draws_initialized"] = True
        save_state(state)
        print("Express Entry draw baseline saved.")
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

        message = (
            "📊 NEW EXPRESS ENTRY DRAW\n\n"
            f"Draw number: #{number}\n"
            f"Date: {date}\n"
            f"Category: {category}\n"
            f"Invitations issued: {invitations}\n"
            f"CRS cut-off: {crs}\n\n"
            "Official IRCC source:\n"
            f"{DRAW_DETAIL_URL}{number}"
        )

        notify(message)

        state["draw_ids"].append(number)
        state["draw_ids"] = state["draw_ids"][-500:]
        save_state(state)

    print(f"New Express Entry draws: {len(new_draws)}")


# ============================================================
# WEBPAGE CONTENT EXTRACTION
# ============================================================

def extract_page_data(html, url):
    soup = BeautifulSoup(html, "html.parser")

    title = ""
    if soup.title:
        title = soup.title.get_text(" ", strip=True)

    # Look for official publication or modification dates.
    published_date = ""

    date_selectors = [
        'meta[name="dcterms.modified"]',
        'meta[name="dateModified"]',
        'meta[property="article:modified_time"]',
        'meta[name="dcterms.issued"]',
        'meta[name="datePublished"]',
    ]

    for selector in date_selectors:
        tag = soup.select_one(selector)
        if tag and tag.get("content"):
            published_date = tag["content"].strip()
            break

    # Remove page elements that commonly change independently
    # of the actual government information.
    for element in soup.select(
        "script, style, noscript, nav, footer, header, "
        "form, aside, .wb-share, .pagedetails, "
        "#wb-info, #wb-srch, #wb-bnr, .gc-srvinfo"
    ):
        element.decompose()

    main = (
        soup.select_one("main")
        or soup.select_one("#wb-cont")
        or soup.select_one("#content")
        or soup.select_one("article")
        or soup.body
        or soup
    )

    text_content = main.get_text(" ", strip=True)
    text_content = re.sub(r"\s+", " ", text_content).strip()

    # Limit repeated whitespace and avoid hashing empty responses.
    if len(text_content) < 100:
        raise RuntimeError(f"Page content too short to monitor: {url}")

    return {
        "title": title or url,
        "date": published_date or "Not shown on page",
        "text": text_content,
    }


def get_page(url):
    response = session.get(
        url,
        timeout=REQUEST_TIMEOUT,
        allow_redirects=True,
    )
    response.raise_for_status()

    final_url = canonical_url(response.url)
    if not final_url:
        raise RuntimeError(
            f"Page redirected outside the approved government domains: {url}"
        )

    content_type = response.headers.get("Content-Type", "").lower()
    if "html" not in content_type:
        raise RuntimeError(f"Page is not HTML: {url}")

    page = extract_page_data(response.text, final_url)
    return final_url, page


# ============================================================
# DIRECT GOVERNMENT WEBSITE MONITOR
# ============================================================

def monitor_webpages(state):
    start_time = time.monotonic()

    page_hashes = state["page_hashes"]
    page_titles = state["page_titles"]

    queue = []
    queued = set()

    for url in SEED_URLS:
        clean_url = canonical_url(url)
        if clean_url and clean_url not in queued:
            queue.append(clean_url)
            queued.add(clean_url)

    visited = set()
    successful_pages = 0
    failed_pages = 0
    first_run = not state["pages_initialized"]

    print("Starting direct government webpage checks.")

    while queue:
        if successful_pages + failed_pages >= MAX_PAGES_PER_RUN:
            print("Page limit reached for this run.")
            break

        if time.monotonic() - start_time > CRAWL_TIME_LIMIT_SECONDS:
            print("Crawl time limit reached for this run.")
            break

        url = queue.pop(0)

        if url in visited:
            continue

        visited.add(url)

        try:
            final_url, page = get_page(url)

            if final_url in visited and final_url != url:
                continue

            visited.add(final_url)
            successful_pages += 1

            text_content = page["text"]
            content_hash = hashlib.sha256(
                text_content.encode("utf-8")
            ).hexdigest()

            old_hash = page_hashes.get(final_url)
            page_title = page["title"]

            if old_hash is None:
                if not first_run:
                    message = (
                        "🆕 NEW OFFICIAL IMMIGRATION WEBPAGE FOUND\n\n"
                        f"Page: {page_title}\n"
                        f"Publication/modified date: {page['date']}\n\n"
                        f"Preview:\n{text_content[:900]}\n\n"
                        "Official government source:\n"
                        f"{final_url}"
                    )
                    notify(message)

                page_hashes[final_url] = content_hash
                page_titles[final_url] = page_title
                save_state(state)

            elif old_hash != content_hash:
                message = (
                    "🔔 OFFICIAL IMMIGRATION WEBPAGE UPDATED\n\n"
                    f"Page: {page_title}\n"
                    f"Publication/modified date: {page['date']}\n"
                    f"Detected: {datetime.now(ZoneInfo('America/Toronto')).strftime('%Y-%m-%d %H:%M:%S %Z')}\n\n"
                    f"Updated page preview:\n{text_content[:1100]}\n\n"
                    "Official government source:\n"
                    f"{final_url}"
                )

                # Save the new hash only after Telegram confirms delivery.
                notify(message)

                page_hashes[final_url] = content_hash
                page_titles[final_url] = page_title
                save_state(state)

            else:
                print(f"No change: {page_title}")

            # Discover relevant links on this page.
            page_soup = BeautifulSoup(
                session.get(final_url, timeout=REQUEST_TIMEOUT).text,
                "html.parser",
            )

            for anchor in page_soup.find_all("a", href=True):
                candidate = canonical_url(
                    urljoin(final_url, anchor["href"])
                )

                if (
                    candidate
                    and candidate not in queued
                    and candidate not in visited
                    and is_relevant_url(candidate)
                ):
                    queue.append(candidate)
                    queued.add(candidate)

        except Exception as error:
            failed_pages += 1
            print(f"Webpage check failed: {url} | {error}")

    # A successful initial crawl establishes the first baseline.
    if first_run and successful_pages > 0:
        state["pages_initialized"] = True
        save_state(state)

    # Keep the state file manageable.
    if len(page_hashes) > MAX_STORED_PAGES:
        keep_urls = list(page_hashes.keys())[-MAX_STORED_PAGES:]
        state["page_hashes"] = {
            url: page_hashes[url] for url in keep_urls
        }
        state["page_titles"] = {
            url: page_titles.get(url, url) for url in keep_urls
        }
        save_state(state)

    print("Direct webpage monitoring completed.")
    print(f"Pages checked successfully: {successful_pages}")
    print(f"Pages failed: {failed_pages}")
    print(f"Pages currently stored: {len(state['page_hashes'])}")


# ============================================================
# MAIN
# ============================================================

def main():
    print("========================================")
    print("OFFICIAL IMMIGRATION MONITOR V4 STARTED")
    print("========================================")

    state = load_state()
    save_state(state)

    # Existing monitoring remains active.
    monitor_news(state)
    monitor_draws(state)

    # New direct webpage monitoring.
    monitor_webpages(state)

    save_state(state)

    print("========================================")
    print("MONITORING COMPLETED")
    print("News, draws and webpages checked.")
    print("Monitoring history saved.")
    print("========================================")


if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        print(f"MONITORING ERROR: {error}")

        try:
            notify(
                "⚠️ OFFICIAL IMMIGRATION MONITOR ERROR\n\n"
                f"{str(error)[:1500]}\n\n"
                "Please check the GitHub Actions logs."
            )
        except Exception as notification_error:
            print(f"Telegram error notification failed: {notification_error}")

        raise
