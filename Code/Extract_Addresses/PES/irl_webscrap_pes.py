"""
Ireland (gov.ie / Department of Social Protection) - Intreo Centres & Local
Branch Offices scraper
=============================================================================

Pipeline
---------------
1. Paginates through the results list at https://www.gov.ie/en/intreo-centres/
   (?page=1, ?page=2, ...) which is plain server-rendered HTML - no JS/
   Selenium needed, confirmed by the fact that a real "?page=2" link is
   already present in the page source. This step is only used to collect the
   ~100 detail-page URLs (name + link), the same way the France scraper uses
   its list page just to enumerate agencies.
2. Visits each office's own detail page (e.g. .../athlone-intreo-centre/)
   and parses the actual structured info block, which is consistently
   labelled across every office: Address, Website, Email, Telephone, Map
   (a Google Maps link with exact lat/lon in the query string),
   Opening Hours (day by day), and an "Areas covered" section listing the
   towns/townlands served - analogous to France's "villes rattachees".
3. Splits the output into Intreo Centres vs local Branch Offices (as
   requested), plus a combined file with everything.

Output
------
<BASE_DIR>/pes-location-raw/IRL/irl_pes_all.csv               <- everything
<BASE_DIR>/pes-location-raw/IRL/irl_pes_intreo_centres.csv    <- Intreo Centres only
<BASE_DIR>/pes-location-raw/IRL/irl_pes_branch_offices.csv    <- Branch Offices only
<BASE_DIR>/pes-location-raw/IRL/_irl_pes_cache.json           <- resumable cache
<BASE_DIR>/pes-location-raw/IRL/_irl_pes_failed.csv           <- failures, auto-retried on re-run
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup

# --------------------------------------------------------------------------- #
# CONFIGURATION - adjust as needed
# --------------------------------------------------------------------------- #

BASE_DIR = r"C:\Users\Alvarezmejia_J\Downloads\Access_services"

COUNTRY_NAME = "Ireland"
COUNTRY_ISO3 = "IRL"

SITE_ROOT = "https://www.gov.ie"
LIST_PAGE_URL = f"{SITE_ROOT}/en/intreo-centres/"
RESULTS_PER_PAGE = 10  # observed on the live site ("100 results", 10 pages)

# Only links matching this pattern are treated as office detail pages
# (excludes nav/breadcrumb/pagination/Gaeilge links etc.)
DETAIL_URL_PATTERN = re.compile(r"/department-of-social-protection/intreo-centres/[a-z0-9\-]+/?$")

OUTPUT_DIR = os.path.join(BASE_DIR, "pes-location-raw", COUNTRY_ISO3)
CACHE_JSON = os.path.join(OUTPUT_DIR, "_irl_pes_cache.json")
FAILED_CSV = os.path.join(OUTPUT_DIR, "_irl_pes_failed.csv")

MAX_WORKERS = 6
REQUEST_DELAY = 0.2
REQUEST_TIMEOUT = 20
MAX_RETRIES = 4
SAVE_EVERY = 20

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "OECD-PES-location-research/1.0 (+research use; contact: replace-with-your-email@oecd.org)"
    ),
    "Accept-Language": "en-IE,en;q=0.9",
}

COLUMNS = [
    "country",
    "country_iso3",
    "office_id",
    "office_name",
    "office_type",
    "address_line1",
    "county",
    "eircode",
    "website",
    "email",
    "telephone",
    "latitude",
    "longitude",
    "opening_hours",
    "areas_covered",
    "source_url",
    "scraped_at",
    "parse_warning",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("ie_pes_scraper")


class PageStructureError(RuntimeError):
    """Raised when a detail page doesn't have the expected content block at
    all - treat as a retryable failure, never cache an empty record for it."""


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def fetch(session: requests.Session, url: str, max_retries: int = MAX_RETRIES,
          timeout: int = REQUEST_TIMEOUT) -> requests.Response:
    last_exc = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = session.get(url, timeout=timeout)
            resp.raise_for_status()
            if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                resp.encoding = "utf-8"
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            wait = min(2 ** attempt, 20)
            log.warning("  retry %d/%d for %s (%s) - waiting %ss", attempt, max_retries, url, exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"Failed to fetch {url} after {max_retries} attempts: {last_exc}")


# --------------------------------------------------------------------------- #
# Step 1: enumerate all office detail-page URLs across the paginated list
# --------------------------------------------------------------------------- #

def classify_office_type(url_or_name: str) -> str:
    low = url_or_name.lower()
    if "intreo-centre" in low or "intreo centre" in low:
        return "Intreo Centre"
    if "branch-office" in low or "branch office" in low:
        return "Branch Office"
    return "Other"


def get_office_list(session: requests.Session) -> list[dict]:
    log.info("Fetching office list index: %s", LIST_PAGE_URL)
    resp = fetch(session, LIST_PAGE_URL)
    soup = BeautifulSoup(resp.text, "html.parser")
    page_text = soup.get_text(" ", strip=True)

    total_pages = None
    m = re.search(r"(\d+)\s+results", page_text)
    if m:
        total_results = int(m.group(1))
        total_pages = math.ceil(total_results / RESULTS_PER_PAGE)
        log.info("Found %d results across an estimated %d pages", total_results, total_pages)
    else:
        log.warning("Could not find a '<N> results' count on the index page - "
                    "will paginate until an empty page is hit (capped at 30 pages)")

    offices: dict[str, dict] = {}  # keyed by url to dedupe
    page = 1
    max_pages_cap = 30
    while True:
        if page == 1:
            page_soup = soup
        else:
            page_url = f"{LIST_PAGE_URL}?page={page}"
            resp = fetch(session, page_url)
            page_soup = BeautifulSoup(resp.text, "html.parser")

        anchors = [a for a in page_soup.find_all("a", href=True) if DETAIL_URL_PATTERN.search(a["href"])]
        new_count = 0
        for a in anchors:
            full_url = urljoin(SITE_ROOT, a["href"])
            if full_url not in offices:
                name = a.get_text(strip=True)
                slug = full_url.rstrip("/").rsplit("/", 1)[-1]
                offices[full_url] = {
                    "id": slug,  # stable & unique
                    "name": name,
                    "full_url": full_url,
                    # classify from the slug only, NOT the full URL - the URL's
                    # category path segment is "/intreo-centres/" (plural),
                    # which would falsely substring-match "intreo-centre" on
                    # every single office regardless of its real type.
                    "office_type_from_url": classify_office_type(slug),
                }
                new_count += 1

        log.info("Page %d: %d office links found (%d new)", page, len(anchors), new_count)

        if total_pages is not None:
            if page >= total_pages:
                break
        else:
            if new_count == 0:
                break
            if page >= max_pages_cap:
                log.warning("Hit the %d-page safety cap - stopping pagination", max_pages_cap)
                break

        page += 1
        time.sleep(REQUEST_DELAY)

    result = list(offices.values())
    log.info("Total unique offices found: %d", len(result))
    return result


# --------------------------------------------------------------------------- #
# Step 2: parse a single office's detail page
# --------------------------------------------------------------------------- #

FIELD_LABELS = ["Address", "Website", "Email", "Telephone", "Map", "Opening Hours"]
# Section headings that mark the end of the info block / of Opening Hours,
# so we don't accidentally swallow unrelated page content into a field value.
STOP_MARKERS = [
    r"Community Welfare Services",
    r"Public Service Card",
    r"Driving licence applications",
    r"Areas covered",
    r"Help us improve",
]

EIRCODE_RE = re.compile(r"\b([A-Z]\d{2}\s?[0-9AC-FHKNPRTV-Y]{4})\b")
COUNTY_RE = re.compile(r"\bCo\.?\s+([A-Za-z ]+?)(?:,|\s*\d|$)")


def _find_label_positions(text: str) -> list[tuple[int, int, str | None]]:
    positions = []
    for label in FIELD_LABELS:
        for m in re.finditer(rf"(?<!\w){re.escape(label)}\s*:", text):
            positions.append((m.start(), m.end(), label))
    for marker in STOP_MARKERS:
        for m in re.finditer(marker, text):
            positions.append((m.start(), m.end(), None))
    positions.sort(key=lambda x: x[0])
    return positions


def _extract_labelled_fields(text: str) -> dict:
    positions = _find_label_positions(text)
    values: dict[str, str] = {}
    for i, (_start, end, label) in enumerate(positions):
        if label is None or label in values:
            continue
        next_start = positions[i + 1][0] if i + 1 < len(positions) else len(text)
        value = text[end:next_start].strip(" \n\t:")
        values[label] = value
    return values


def _parse_opening_hours(raw: str | None) -> str | None:
    if not raw:
        return None
    # raw looks like: "Monday: 9:15am - 5pm Tuesday: 9:15am - 5pm ..."
    day_re = re.compile(
        r"(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s*:\s*"
        r"(.+?)(?=\s*(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s*:|\Z)",
        re.S,
    )
    # take only the first line of each captured hour range, in case the last
    # day's value bled into trailing unrelated text (no next-day boundary to stop at)
    parts = [f"{d}: {h.strip().splitlines()[0].strip()}" for d, h in day_re.findall(raw) if h.strip()]
    return " | ".join(parts) if parts else raw.strip() or None


def parse_detail_page(detail_html: str, item: dict) -> tuple[dict, str | None]:
    record = {
        "office_id": item.get("id"),
        "office_name": item.get("name"),
        "office_type": item.get("office_type_from_url"),
        "address_line1": None,
        "county": None,
        "eircode": None,
        "website": None,
        "email": None,
        "telephone": None,
        "latitude": None,
        "longitude": None,
        "opening_hours": None,
        "areas_covered": None,
        "source_url": item.get("full_url"),
    }

    soup = BeautifulSoup(detail_html, "html.parser")
    main = soup.find("main") or soup

    h1 = main.find("h1")
    if h1 and h1.get_text(strip=True):
        record["office_name"] = h1.get_text(strip=True)
        # the URL-based classification is generally more reliable, but cross
        # check against the title too and prefer URL if they disagree.
        title_type = classify_office_type(record["office_name"])
        if record["office_type"] == "Other" and title_type != "Other":
            record["office_type"] = title_type

    text = main.get_text("\n", strip=True)
    fields = _extract_labelled_fields(text)

    if not fields.get("Address"):
        raise PageStructureError(
            f"No labelled Address/Website/Email/... block found for "
            f"{item.get('name')} ({item.get('full_url')}) - page structure may differ"
        )

    record["address_line1"] = fields.get("Address")
    eir_m = EIRCODE_RE.search(record["address_line1"] or "")
    if eir_m:
        record["eircode"] = eir_m.group(1)
    county_m = COUNTY_RE.search(record["address_line1"] or "")
    if county_m:
        record["county"] = county_m.group(1).strip()

    record["website"] = fields.get("Website")
    record["email"] = fields.get("Email")
    record["telephone"] = fields.get("Telephone")
    record["opening_hours"] = _parse_opening_hours(fields.get("Opening Hours"))

    # Prefer authoritative href-based extraction where available (more exact
    # than the visible text) for phone, email, and especially coordinates.
    tel_a = main.find("a", href=re.compile(r"^tel:"))
    if tel_a:
        record["telephone"] = tel_a.get_text(strip=True) or record["telephone"]

    mail_a = main.find("a", href=re.compile(r"^mailto:"))
    if mail_a:
        record["email"] = mail_a["href"].split("mailto:", 1)[-1].strip() or record["email"]

    map_a = main.find("a", href=re.compile(r"maps\.google\.com"))
    if map_a:
        gps_m = re.search(r"q=(-?[0-9.]+),(-?[0-9.]+)", map_a["href"])
        if gps_m:
            record["latitude"], record["longitude"] = gps_m.groups()

    # "Areas covered" section: free text list of towns/townlands
    areas_m = re.search(
        r"Areas covered\s*\n*(?:The areas that this office provides services for are:?\s*)?(.+?)"
        r"(?:\nHelp us improve|\Z)",
        text, re.S,
    )
    if areas_m:
        areas_raw = areas_m.group(1).strip().rstrip(".")
        if areas_raw:
            towns = [t.strip() for t in re.split(r",\s*|\s+and\s+", areas_raw) if t.strip()]
            record["areas_covered"] = "; ".join(towns)

    return record, None


# --------------------------------------------------------------------------- #
# Step 3: cache (resume support)
# --------------------------------------------------------------------------- #

STALE_RECORD_MARKERS = ("structure may differ", "not found")


def load_cache(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Could not read existing cache (%s) - starting fresh", exc)
        return {}

    log.info("Loaded existing cache with %d already-scraped offices from %s", len(cache), path)

    stale_ids = [
        office_id
        for office_id, record in cache.items()
        if not record.get("address_line1")
        and any(marker in str(record.get("parse_warning") or "") for marker in STALE_RECORD_MARKERS)
    ]
    if stale_ids:
        for office_id in stale_ids:
            del cache[office_id]
        log.warning("Discarded %d stale/empty cache entries - will re-scrape: %s", len(stale_ids), stale_ids)
    return cache


def save_cache(path: str, cache: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, path)


# --------------------------------------------------------------------------- #
# Step 4: orchestration
# --------------------------------------------------------------------------- #

def scrape_one(session: requests.Session, item: dict) -> tuple[dict, str | None, str | None]:
    if not item.get("full_url"):
        return None, None, "missing detail-page URL in list entry"
    try:
        time.sleep(REQUEST_DELAY + random.uniform(0, 0.15))
        resp = fetch(session, item["full_url"])
        record, warning = parse_detail_page(resp.text, item)
        record["country"] = COUNTRY_NAME
        record["country_iso3"] = COUNTRY_ISO3
        record["scraped_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record["parse_warning"] = warning
        return record, warning, None
    except Exception as exc:  # noqa: BLE001
        return None, None, str(exc)


def run(base_dir: str, limit: int | None, workers: int, force_refresh: bool) -> None:
    output_dir = os.path.join(base_dir, "pes-location-raw", COUNTRY_ISO3)
    cache_path = os.path.join(output_dir, "_irl_pes_cache.json")
    failed_path = os.path.join(output_dir, "_irl_pes_failed.csv")
    os.makedirs(output_dir, exist_ok=True)

    session = make_session()
    offices = get_office_list(session)
    if limit:
        offices = offices[:limit]
        log.info("Limiting to first %d offices for this run", limit)

    cache = {} if force_refresh else load_cache(cache_path)
    todo = [o for o in offices if o["id"] not in cache]
    log.info("%d offices total, %d already cached, %d to scrape now",
              len(offices), len(offices) - len(todo), len(todo))

    failed_rows = []
    scraped_since_save = 0

    def flush():
        save_cache(cache_path, cache)
        log.info("Checkpoint saved: %d offices in cache", len(cache))

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(scrape_one, session, item): item for item in todo}
            done_count = 0
            total = len(futures)
            for fut in as_completed(futures):
                item = futures[fut]
                record, warning, error = fut.result()
                done_count += 1

                if error:
                    log.error("[%d/%d] FAILED  %-35s  %s", done_count, total, item.get("name"), error)
                    failed_rows.append(
                        {"office_id": item.get("id"), "office_name": item.get("name"),
                         "url": item.get("full_url"), "error": error}
                    )
                    continue

                if warning:
                    log.warning("[%d/%d] OK (warn)  %-35s  %s", done_count, total, item.get("name"), warning)
                else:
                    log.info("[%d/%d] OK  %s", done_count, total, item.get("name"))

                cache[item["id"]] = record
                scraped_since_save += 1
                if scraped_since_save >= SAVE_EVERY:
                    flush()
                    scraped_since_save = 0
    except KeyboardInterrupt:
        log.warning("Interrupted by user - saving progress before exiting")
    finally:
        flush()

    records = list(cache.values())
    df = pd.DataFrame(records)
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = None
    df = df[COLUMNS]
    df = df.sort_values(["office_type", "county", "office_name"], na_position="last")

    all_csv = os.path.join(output_dir, "irl_pes_all.csv")
    df.to_csv(all_csv, index=False, encoding="utf-8-sig")
    log.info("Wrote %d rows to %s", len(df), all_csv)

    intreo_csv = os.path.join(output_dir, "irl_pes_intreo_centres.csv")
    branch_csv = os.path.join(output_dir, "irl_pes_branch_offices.csv")
    df_intreo = df[df["office_type"] == "Intreo Centre"]
    df_branch = df[df["office_type"] == "Branch Office"]
    df_intreo.to_csv(intreo_csv, index=False, encoding="utf-8-sig")
    df_branch.to_csv(branch_csv, index=False, encoding="utf-8-sig")
    log.info("Wrote %d Intreo Centres to %s", len(df_intreo), intreo_csv)
    log.info("Wrote %d Branch Offices to %s", len(df_branch), branch_csv)

    other_count = len(df) - len(df_intreo) - len(df_branch)
    if other_count:
        log.warning("%d offices could not be classified as either type - check office_type column in %s",
                    other_count, all_csv)

    if failed_rows:
        pd.DataFrame(failed_rows).to_csv(failed_path, index=False, encoding="utf-8-sig")
        log.warning("Wrote %d failed offices to %s - just re-run the script to retry them automatically",
                    len(failed_rows), failed_path)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Scrape gov.ie Intreo Centre / Branch Office addresses.")
    p.add_argument("--base-dir", default=BASE_DIR, help="Root output folder (default: %(default)s)")
    p.add_argument("--limit", type=int, default=None, help="Only scrape the first N offices (quick test run)")
    p.add_argument("--workers", type=int, default=MAX_WORKERS, help="Concurrent threads (default: %(default)s)")
    p.add_argument("--force-refresh", action="store_true", help="Ignore the existing cache and re-scrape everything")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run(base_dir=args.base_dir, limit=args.limit, workers=args.workers, force_refresh=args.force_refresh)