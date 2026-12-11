import os
import re
import json
import time
import random
import hashlib
import requests
import xml.etree.ElementTree as ET

from pathlib import Path
from datetime import datetime, date
from zoneinfo import ZoneInfo
from urllib.parse import urljoin, urlsplit, urlunsplit
from bs4 import BeautifulSoup

# ============================================================
# SETTINGS
# ============================================================

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

STATE_FILE = Path("state.json")
TORONTO = ZoneInfo("America/Toronto")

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

IRCC = "https://www.canada.ca/en/immigration-refugees-citizenship"
SERVICES = IRCC + "/services"
MANUALS = IRCC + "/corporate/publications-manuals/operational-bulletins-manuals"

URGENT, PROGRAMS, POLICY = "🔴 URGENT", "🟡 PROGRAMS", "🔵 POLICY"

# Pages checked on every run, in order of importance.
PAGES = {
    URGENT: [
        IRCC + "/news/notices.html",
        IRCC + "/corporate/mandate/policies-operational-instructions-agreements/"
               "ministerial-instructions/express-entry-rounds/invitations.html",
        SERVICES + "/immigrate-canada/express-entry/rounds-invitations.html",
        "https://www.ontario.ca/page/ontario-immigrant-nominee-program-oinp",
    ],
    PROGRAMS: [
        SERVICES + "/immigrate-canada.html",
        SERVICES + "/immigrate-canada/express-entry.html",
        SERVICES + "/work-canada.html",
        SERVICES + "/work-canada/permit-inside.html",
        SERVICES + "/work-canada/permit-outside.html",
        SERVICES + "/work-canada/extend.html",
        SERVICES + "/work-canada/open-work-permit.html",
        SERVICES + "/work-canada/pr-work-permits.html",
        SERVICES + "/study-canada/study-permit.html",
        SERVICES + "/study-canada/work/after-graduation.html",
        SERVICES + "/immigrate-canada/family-sponsorship.html",
        SERVICES + "/canadian-citizenship.html",
    ],
    POLICY: [
        MANUALS + ".html",
        SERVICES + "/application/check-processing-times.html",
    ],
}

# New links are followed only if they start with one of these.
FOLLOW = {
    IRCC + "/news/notices/": URGENT,
    MANUALS + "/updates/": POLICY,
}

ALLOWED_HOSTS = {"canada.ca", "www.canada.ca", "ontario.ca", "www.ontario.ca"}

MAX_PAGES_PER_RUN = 80
CRAWL_TIME_LIMIT_SECONDS = 150
REQUEST_TIMEOUT = 15
NEW_PAGE_MAX_AGE_DAYS = 14     # older "new" pages are saved silently
WARN_AFTER_FAILURES = 3        # failures in a row before a warning
REPEAT_WARNING_EVERY = 96      # about once a day at 15-minute runs

session = requests.Session()
session.headers.update({"User-Agent": "Official-Immigration-Monitor/5.0"})


# ============================================================
# TELEGRAM
# ============================================================

class TelegramError(Exception):
    pass


def notify(message):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message[:4000],
        "disable_web_page_preview": True,
    }
    try:
        response = session.post(url, json=payload, timeout=20)
        if response.status_code == 429:  # too many messages: wait, retry once
            wait = response.json().get("parameters", {}).get("retry_after", 5)
            time.sleep(min(wait, 30))
            response = session.post(url, json=payload, timeout=20)
        ok = response.status_code == 200 and response.json().get("ok")
    except (requests.RequestException, ValueError):
        # The original error can contain the bot token, so it is not printed.
        raise TelegramError("Could not reach Telegram.")
    if not ok:
        raise TelegramError(f"Telegram refused the message ({response.status_code}).")
    print("Telegram notification sent.")


# ============================================================
# HISTORY (state.json)
# ============================================================

def load_state():
    state = {}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            raise RuntimeError("Could not read state.json. History was not reset.")
    if not isinstance(state, dict):
        raise RuntimeError("state.json has an invalid format.")

    defaults = {
        "news_initialized": False, "news_ids": [],
        "draws_initialized": False, "draw_ids": [],
        "pages_initialized": False, "page_hashes": {}, "page_titles": {},
        "failures": {},
    }
    for key, value in defaults.items():
        state.setdefault(key, value)
    return state


def save_state(state):
    temp_file = Path("state.tmp")
    temp_file.write_text(
        json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    temp_file.replace(STATE_FILE)


def record_failure(state, source, error):
    count = state["failures"].get(source, 0) + 1
    state["failures"][source] = count
    save_state(state)
    print(f"FAILED ({count} in a row): {source} | {error}")

    if count == WARN_AFTER_FAILURES or count % REPEAT_WARNING_EVERY == 0:
        notify(
            "⚠️ A SOURCE IS NOT LOADING\n\n"
            f"{source}\n\nFailed {count} times in a row.\n"
            f"Reason: {str(error)[:500]}"
        )


def record_success(state, source):
    if state["failures"].pop(source, None) is not None:
        save_state(state)


# ============================================================
# IRCC NEWS
# ============================================================

def monitor_news(state):
    response = session.get(NEWS_FEED_URL, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    entries = []
    for entry in ET.fromstring(response.content).iter():
        if entry.tag.split("}")[-1] != "entry":
            continue
        item = {}
        for child in entry:
            name = child.tag.split("}")[-1]
            if name == "id":
                item["id"] = child.text or ""
            elif name == "title":
                item["title"] = "".join(child.itertext()).strip()
            elif name == "link" and child.attrib.get("rel", "alternate") == "alternate":
                item["link"] = child.attrib.get("href") or child.text or ""
            elif name in ("published", "updated"):
                item["date"] = child.text or ""
            elif name in ("summary", "content"):
                item["summary"] = BeautifulSoup(
                    "".join(child.itertext()), "html.parser"
                ).get_text(" ", strip=True)
        item["id"] = item.get("id") or item.get("link")
        if item["id"] and item.get("title"):
            entries.append(item)

    if not entries:
        raise RuntimeError("IRCC news feed returned zero entries.")

    if not state["news_initialized"]:
        state["news_ids"] = [item["id"] for item in entries]
        state["news_initialized"] = True
        save_state(state)
        return

    seen = set(state["news_ids"])
    new_entries = [i for i in reversed(entries) if i["id"] not in seen]

    for item in new_entries:
        notify(
            f"{URGENT} | NEW IRCC ANNOUNCEMENT\n\n"
            f"Title: {item['title']}\n"
            f"Date: {item.get('date', 'Not provided')}\n\n"
            f"{item.get('summary', '')[:1200]}\n\n"
            f"Source:\n{item.get('link', NEWS_FEED_URL)}"
        )
        state["news_ids"] = (state["news_ids"] + [item["id"]])[-500:]
        save_state(state)

    print(f"News checked: {len(entries)}, new: {len(new_entries)}")


# ============================================================
# EXPRESS ENTRY DRAWS
# ============================================================

def monitor_draws(state):
    response = session.get(DRAWS_JSON_URL, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    rounds = [d for d in response.json().get("rounds", []) if d.get("drawNumber")]

    if not rounds:
        raise RuntimeError("Express Entry file returned no draws.")

    if not state["draws_initialized"]:
        state["draw_ids"] = [str(d["drawNumber"]) for d in rounds]
        state["draws_initialized"] = True
        save_state(state)
        return

    seen = set(state["draw_ids"])
    new_draws = [d for d in reversed(rounds) if str(d["drawNumber"]) not in seen]

    for draw in new_draws:
        number = str(draw["drawNumber"])
        notify(
            f"{URGENT} | NEW EXPRESS ENTRY DRAW\n\n"
            f"Draw number: #{number}\n"
            f"Date: {draw.get('drawDateFull', 'Not provided')}\n"
            f"Category: {draw.get('drawName', 'Not provided')}\n"
            f"Invitations: {draw.get('drawSize', 'Not provided')}\n"
            f"CRS cut-off: {draw.get('drawCRS', 'Not provided')}\n\n"
            f"Source:\n{DRAW_DETAIL_URL}{number}"
        )
        state["draw_ids"].append(number)  # no size limit: avoids repeat alerts
        save_state(state)

    print(f"Draws checked: {len(rounds)}, new: {len(new_draws)}")


# ============================================================
# WEBPAGES
# ============================================================

def canonical_url(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        return None
    path = re.sub(r"/+", "/", parts.path or "/")
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urlunsplit(("https", host, path, "", ""))


def get_page(url):
    """Download a page once and return its address, text, date and links."""
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    final_url = canonical_url(response.url)
    if not final_url:
        raise RuntimeError("Redirected outside government websites.")
    if "html" not in response.headers.get("Content-Type", "").lower():
        raise RuntimeError("Not a webpage.")

    soup = BeautifulSoup(response.text, "html.parser")
    links = {
        canonical_url(urljoin(final_url, a["href"]))
        for a in soup.find_all("a", href=True)
    }

    title = soup.title.get_text(" ", strip=True) if soup.title else final_url

    modified = ""
    for selector in (
        'meta[name="dcterms.modified"]', 'meta[name="dateModified"]',
        'meta[property="article:modified_time"]',
        'meta[name="dcterms.issued"]', 'meta[name="datePublished"]',
    ):
        tag = soup.select_one(selector)
        if tag and tag.get("content"):
            modified = tag["content"].strip()
            break

    # Same text cleaning as version 4, so saved history still matches.
    for element in soup.select(
        "script, style, noscript, nav, footer, header, "
        "form, aside, .wb-share, .pagedetails, "
        "#wb-info, #wb-srch, #wb-bnr, .gc-srvinfo"
    ):
        element.decompose()

    main = (
        soup.select_one("main") or soup.select_one("#wb-cont")
        or soup.select_one("#content") or soup.select_one("article")
        or soup.body or soup
    )
    text = re.sub(r"\s+", " ", main.get_text(" ", strip=True)).strip()
    if len(text) < 100:
        raise RuntimeError("Page content too short to monitor.")

    return final_url, title, modified, text, links


def is_recent(modified):
    try:
        age = (datetime.now(TORONTO).date() - date.fromisoformat(modified[:10])).days
    except ValueError:
        return True  # no readable date: better to tell you
    return age <= NEW_PAGE_MAX_AGE_DAYS


def check_page(state, url, group, alert_if_new):
    final_url, title, modified, text, links = get_page(url)
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    old_hash = state["page_hashes"].get(final_url)

    if old_hash != content_hash:
        heading = None
        if old_hash is not None:
            heading = "PAGE UPDATED"
        elif alert_if_new and state["pages_initialized"] and is_recent(modified):
            heading = "NEW PAGE"

        if heading:
            notify(
                f"{group} | {heading}\n\n"
                f"Page: {title}\n"
                f"Page date: {modified or 'Not shown'}\n"
                f"Detected: {datetime.now(TORONTO):%Y-%m-%d %H:%M %Z}\n\n"
                f"Preview:\n{text[:1000]}\n\n"
                f"Source:\n{final_url}"
            )

        # Saved only after Telegram accepts the message.
        state["page_hashes"][final_url] = content_hash
        state["page_titles"][final_url] = title
        save_state(state)

    return links


def monitor_webpages(state):
    started = time.monotonic()
    year = datetime.now(TORONTO).year

    # (url, group, alert_if_new, warn_if_failing)
    queue = [(u, group, False, True) for group, urls in PAGES.items() for u in urls]
    # Ontario's yearly update pages. Next year's may not exist yet.
    queue[4:4] = [
        (f"https://www.ontario.ca/page/{y}-ontario-immigrant-nominee-program-updates",
         URGENT, True, False)
        for y in (year, year + 1)
    ]

    queued = {item[0] for item in queue}
    unseen, known = [], []   # discovered notices and instruction updates
    checked = failed = 0

    while queue or unseen or known:
        if checked + failed >= MAX_PAGES_PER_RUN:
            print("Page limit reached.")
            break
        if time.monotonic() - started > CRAWL_TIME_LIMIT_SECONDS:
            print("Time limit reached.")
            break

        if queue:
            url, group, alert_if_new, warn = queue.pop(0)
        elif unseen:
            url, group, alert_if_new, warn = unseen.pop(0)
        else:
            url, group, alert_if_new, warn = known.pop(0)

        try:
            links = check_page(state, url, group, alert_if_new)
            checked += 1
            record_success(state, url)
        except TelegramError:
            raise
        except Exception as error:
            failed += 1
            if warn:
                record_failure(state, url, error)
            else:
                print(f"Skipped: {url} | {error}")
            continue

        for link in sorted(l for l in links if l and l not in queued):
            for prefix, link_group in FOLLOW.items():
                if link.startswith(prefix) and link.endswith(".html"):
                    queued.add(link)
                    target = known if link in state["page_hashes"] else unseen
                    target.append((link, link_group, True, False))
        random.shuffle(known)  # so every saved page gets its turn

    if checked:
        state["pages_initialized"] = True
        save_state(state)

    print(f"Pages checked: {checked}, failed: {failed}")


# ============================================================
# MAIN
# ============================================================

def main():
    state = load_state()
    state["schema_version"] = 5
    save_state(state)

    # One failing source does not stop the others.
    for name, check in (("IRCC news feed", monitor_news),
                        ("Express Entry draws", monitor_draws)):
        try:
            check(state)
            record_success(state, name)
        except TelegramError:
            raise
        except Exception as error:
            record_failure(state, name, error)

    monitor_webpages(state)
    print("Monitoring completed.")


if __name__ == "__main__":
    try:
        main()
    except TelegramError as error:
        print(f"TELEGRAM ERROR: {error}")
        raise SystemExit(1)
    except Exception as error:
        print(f"MONITORING ERROR: {error}")
        try:
            notify(f"⚠️ IMMIGRATION MONITOR ERROR\n\n{str(error)[:1500]}")
        except TelegramError as telegram_error:
            print(telegram_error)
        raise
