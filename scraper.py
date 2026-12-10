import asyncio
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse
import pandas as pd
import requests
from playwright.async_api import async_playwright

# ==========================================
# 1. CONFIGURE YOUR SEARCHES & NTFY TOPIC
# ==========================================
BASE_URL = "https://alt.xyz"

YEARS_2006_AND_EARLIER = [
    "1996", "1997", "1998", "1999", "2000",
    "2001", "2002", "2003", "2004", "2005", "2006"
]

SEARCHES = [
    {
        "name": "Holo 2006 & Earlier",
        "filters": {
            "category": "POKEMON_CARDS",
            "gradeKey": ["PSA-8"],
            "query": "holo",
            "sortBy": "newest_first",
            "year": YEARS_2006_AND_EARLIER,
        },
        "csv_output": "alt_holo_results.csv",
        "raw_json_output": "alt_holo_raw_api.json",
        "seen_file": "seen_holo_listings.json",
    },
    {
        "name": "Double Swirl 2006 & Earlier",
        "filters": {
            "category": "POKEMON_CARDS",
            "gradeKey": ["PSA-8"],
            "query": "double swirl",
            "sortBy": "newest_first",
            "year": YEARS_2006_AND_EARLIER,
        },
        "csv_output": "alt_double_swirl_results.csv",
        "raw_json_output": "alt_double_swirl_raw_api.json",
        "seen_file": "seen_double_swirl_listings.json",
    },
]

NTFY_TOPIC = "Dre-alt-alerts-88215"
MAX_SCROLLS = 10


def build_url(base_url: str, params: dict) -> str:
    query_string = urlencode(params, doseq=True)
    return f"{base_url}?{query_string}"


def normalize_alt_url(raw_url: str) -> str | None:
    """Keep only clean canonical alt.xyz/itm/<id> links (skips eBay dupes & ?action= links)."""
    parsed = urlparse(raw_url)
    if "alt.xyz" not in parsed.netloc:
        return None
    clean_path = parsed.path.rstrip("/")
    if clean_path.endswith("/external"):
        clean_path = clean_path[: -len("/external")]
    if "/itm/" not in clean_path:
        return None
    return f"https://alt.xyz{clean_path}"


def is_2006_or_earlier(card_text: str) -> bool:
    """Returns False if the card text contains a 4-digit year greater than 2006."""
    years = [int(y) for y in re.findall(r"\b(19\d{2}|20\d{2})\b", card_text)]
    if not years:
        return True
    return all(y <= 2006 for y in years)


def load_seen_urls(seen_file: str) -> set:
    if os.path.exists(seen_file):
        try:
            with open(seen_file, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def save_seen_urls(seen_file: str, seen_urls: set):
    with open(seen_file, "w", encoding="utf-8") as f:
        json.dump(sorted(list(seen_urls)), f, indent=2)


def send_ntfy_alert(card: dict, search_name: str):
    """Sends a rich push notification with a clickable link and thumbnail to ntfy.sh."""
    lines = card.get("lines", [])
    card_title = lines[0] if lines else "New Alt.xyz Pokemon Listing"
    title = f"[{search_name}] {card_title}"
    body = "\n".join(lines[1:]) if len(lines) > 1 else card.get("full_card_text", "New card matched your filters.")

    headers = {
        "Title": title[:250],
        "Click": card["url"],
        "Tags": "flower_playing_cards,moneybag",
    }

    if card.get("image_url") and card["image_url"].startswith("https://"):
        headers["Attach"] = card["image_url"]

    try:
        resp = requests.post(
            "https://ntfy.sh",
            data=body.encode("utf-8"),
            headers=headers,
            timeout=15,
        )
        resp.raise_for_status()
        print(f"Sent ntfy alert for: {title}")
    except Exception as e:
        print(f"Failed to send ntfy notification: {e}")


def flatten_dict(d: dict, parent_key: str = "", sep: str = "_") -> dict:
    items = []
    for k, v in d.items():
        new_key = f"{parent_key}{sep}{k}" if parent_key else k
        if isinstance(v, dict):
            items.extend(flatten_dict(v, new_key, sep=sep).items())
        elif isinstance(v, list):
            items.append((new_key, json.dumps(v)))
        else:
            items.append((new_key, v))
    return dict(items)


def extract_records_from_json(payloads: list) -> list:
    records = []

    def walk(node):
        if isinstance(node, list):
            if len(node) > 0 and all(isinstance(i, dict) for i in node):
                sample_keys = set().union(*(i.keys() for i in node[:3]))
                if any(k in sample_keys for k in ("id", "certNumber", "altValue", "title", "name", "currentBid", "price")):
                    for item in node:
                        records.append(flatten_dict(item))
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for val in node.values():
                walk(val)

    walk(payloads)
    return records


async def run_search(context, search_cfg: dict):
    search_name = search_cfg["name"]
    target_url = build_url(BASE_URL, search_cfg["filters"])
    intercepted_payloads = []
    dom_cards = []

    page = await context.new_page()

    async def handle_response(response):
        content_type = response.headers.get("content-type", "")
        if response.status == 200 and "application/json" in content_type:
            try:
                data = await response.json()
                intercepted_payloads.append({
                    "endpoint": response.url,
                    "data": data,
                })
            except Exception:
                pass

    page.on("response", handle_response)

    print(f"\n--- Running Search: {search_name} ---")
    print(f"Loading filtered page: {target_url}")
    await page.goto(target_url, wait_until="networkidle", timeout=60000)
    await asyncio.sleep(3)

    previous_height = 0
    for i in range(MAX_SCROLLS):
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(2.5)
        new_height = await page.evaluate("document.body.scrollHeight")
        if new_height == previous_height:
            break
        previous_height = new_height

    card_links = await page.query_selector_all("a[href*='/itm/']")
    scraped_at = datetime.now(timezone.utc).isoformat()

    for card in card_links:
        href = await card.get_attribute("href")
        if not href:
            continue
        raw_full_url = f"https://alt.xyz{href}" if href.startswith("/") else href
        clean_url = normalize_alt_url(raw_full_url)
        if not clean_url:
            continue

        raw_text = await card.inner_text()
        lines = [line.strip() for line in raw_text.split("\n") if line.strip()]
        if not lines:
            continue

        # Strict Pokémon-only check (skips sports cards and other TCGs)
        if "pokemon" not in raw_text.lower() and "pokémon" not in raw_text.lower():
            continue

        # Strict 2006 & earlier year check
        if not is_2006_or_earlier(raw_text):
            continue

        img_el = await card.query_selector("img")
        img_src = await img_el.get_attribute("src") if img_el else None

        row = {
            "scraped_at_utc": scraped_at,
            "search_name": search_name,
            "url": clean_url,
            "image_url": img_src,
            "full_card_text": " | ".join(lines),
            "lines": lines,
        }
        for idx, line in enumerate(lines, start=1):
            row[f"field_{idx}"] = line

        dom_cards.append(row)

    await page.close()

    with open(search_cfg["raw_json_output"], "w", encoding="utf-8") as f:
        json.dump(intercepted_payloads, f, indent=2)

    api_records = extract_records_from_json(intercepted_payloads)
    if api_records:
        df_api = pd.DataFrame(api_records).drop_duplicates()
        api_csv = search_cfg["csv_output"].replace(".csv", "_api.csv")
        df_api.to_csv(api_csv, index=False)

    seen_urls = load_seen_urls(search_cfg["seen_file"])
    unique_cards = {c["url"]: c for c in dom_cards}.values()
    new_cards = [c for c in unique_cards if c["url"] not in seen_urls]

    print(f"[{search_name}] Found {len(unique_cards)} Pokémon cards (<=2006, PSA 8); {len(new_cards)} are brand new.")

    for card in new_cards[:15]:
        send_ntfy_alert(card, search_name)
        await asyncio.sleep(0.5)

    for card in new_cards:
        seen_urls.add(card["url"])

    save_seen_urls(search_cfg["seen_file"], seen_urls)

    if unique_cards:
        clean_rows = [{k: v for k, v in c.items() if k != "lines"} for c in unique_cards]
        pd.DataFrame(clean_rows).to_csv(search_cfg["csv_output"], index=False)


async def scrape_all():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
        )

        for search_cfg in SEARCHES:
            await run_search(context, search_cfg)

        await browser.close()


if __name__ == "__main__":
    asyncio.run(scrape_all())
