"""
France Travail (formerly Pole emploi) - Public Employment Service locations scraper
=====================================================================================

Pipeline
---------------
1. Downloads the national agency-finder page (annuaire), which embeds a JS call
   `mappyContainer({...})` containing every agency's name, detail-page URL, an
   internal id and a rough lat/lon pair (used only as a fallback/cross-check -
   NOT as the primary source of the address, per your request for precision).
2. Visits each agency's own detail page (e.g. .../vitry-le-francois-51300) and
   parses the actual structured address block (#agence-detail), which contains:
     - the official location address (street, postal code, city, GPS line)
     - the postal/mailing address (can differ from the physical location)
     - phone numbers, opening hours, agency type (generaliste / relais / specialise)
     - the list of towns ("villes rattachees") covered by that agency
   This is far more precise than scraping map marker coordinates.
3. Exports everything to a CSV, resumable via a local JSON cache so that if the
   run is interrupted (or you re-run it later), already-scraped agencies are
   not re-downloaded.

Output
------
<BASE_DIR>/pes-location-raw/FRA/fra_pes.csv          <- final table
<BASE_DIR>/pes-location-raw/FRA/_fra_pes_cache.json  <- resumable raw cache (one record per agency)
<BASE_DIR>/pes-location-raw/FRA/_fra_pes_failed.csv  <- agencies that could not be scraped, with the error
"""

from __future__ import annotations

import argparse
import html
import json
import logging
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

# Local root folder (placeholder - point this at your own machine/OneDrive path)
BASE_DIR = r"C:\Users\Alvarezmejia_J\Downloads\Access_services"

COUNTRY_NAME = "France"
COUNTRY_ISO3 = "FRA"

SITE_ROOT = "https://www.francetravail.fr"
LIST_PAGE_URL = f"{SITE_ROOT}/annuaire/votre-agence-francetravail.html"

OUTPUT_DIR = os.path.join(BASE_DIR, "pes-location-raw", COUNTRY_ISO3)
OUTPUT_CSV = os.path.join(OUTPUT_DIR, "fra_pes.csv")
CACHE_JSON = os.path.join(OUTPUT_DIR, "_fra_pes_cache.json")
FAILED_CSV = os.path.join(OUTPUT_DIR, "_fra_pes_failed.csv")

MAX_WORKERS = 6          # concurrent threads hitting the detail pages
REQUEST_DELAY = 0.2      # base seconds each worker waits before firing a request (+ small random jitter)
REQUEST_TIMEOUT = 20     # seconds
MAX_RETRIES = 4          # a couple of the ~900 requests occasionally come back malformed under load; retries fix this
SAVE_EVERY = 25          # checkpoint the cache to disk every N newly-scraped agencies

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "OECD-PES-location-research/1.0 (+research use; contact: juanandres.alvarezmejia@oecd.org"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}

COLUMNS = [
    "country",
    "country_iso3",
    "agency_id",
    "agency_name",
    "agency_type",
    "address_line1",
    "postal_code",
    "city",
    "department_code",
    "latitude",
    "longitude",
    "postal_address_line1",
    "postal_code_mail",
    "city_mail",
    "phone_candidat",
    "phone_employeur",
    "opening_hours",
    "coverage_cities",
    "source_url",
    "list_page_lat",
    "list_page_lon",
    "scraped_at",
    "parse_warning",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("fr_pes_scraper")


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def fetch(session: requests.Session, url: str, max_retries: int = MAX_RETRIES,
          timeout: int = REQUEST_TIMEOUT) -> requests.Response:
    """GET a URL with simple retry/backoff. Raises on final failure."""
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
# Step 1: list of all agencies (name + detail-page URL + id + rough coords)
# --------------------------------------------------------------------------- #

def get_agency_list(session: requests.Session) -> list[dict]:
    """
    Parses the JS call:
        $('#map-agenda').mappyContainer({"items":[{...}, {...}, ...]}, false, "...", "5");
    embedded in the annuaire page. We locate the JSON object programmatically
    (json.JSONDecoder.raw_decode) rather than with a brittle regex, since the
    object itself contains nested braces/brackets.
    """
    log.info("Fetching agency list page: %s", LIST_PAGE_URL)
    resp = fetch(session, LIST_PAGE_URL)

    # The JSON literal is HTML-entity-escaped inside the <script> block
    # (e.g. "CLERMONT L&#039;HERAULT") even though that's technically not
    # necessary inside <script> - we just need to undo it before json.loads.
    text = html.unescape(resp.text)

    marker = "mappyContainer("
    idx = text.find(marker)
    if idx == -1:
        raise RuntimeError(
            "Could not find 'mappyContainer(' in the annuaire page - "
            "the site structure may have changed."
        )
    idx += len(marker)

    decoder = json.JSONDecoder()
    data, _end = decoder.raw_decode(text, idx)
    items = data.get("items", [])
    log.info("Found %d agencies in the list page", len(items))

    agencies = []
    for it in items:
        events = it.get("events") or [{}]
        agency_id = events[0].get("id")
        url_path = it.get("url")
        coords = it.get("coordonnees") or [None, None]
        agencies.append(
            {
                "id": agency_id,
                "name": it.get("address"),
                "url_path": url_path,
                "full_url": urljoin(SITE_ROOT, url_path) if url_path else None,
                "list_page_lat": coords[0] if len(coords) > 0 else None,
                "list_page_lon": coords[1] if len(coords) > 1 else None,
            }
        )

    # de-duplicate on id (defensive - the list should already be unique)
    seen = set()
    deduped = []
    for a in agencies:
        key = a["id"] or a["full_url"]
        if key in seen:
            continue
        seen.add(key)
        deduped.append(a)
    if len(deduped) != len(agencies):
        log.info("Removed %d duplicate entries", len(agencies) - len(deduped))
    return deduped


# --------------------------------------------------------------------------- #
# Step 2: parse a single agency's detail page
# --------------------------------------------------------------------------- #

class PageStructureError(RuntimeError):
    """Raised when a detail page doesn't have the expected #agence-detail
    structure at all - almost always a transient/bad response rather than a
    genuinely different template, so callers should retry rather than cache
    this as a valid (empty) record."""


DEPT_3DIGIT_PREFIXES = ("971", "972", "973", "974", "975", "976", "977", "978", "984", "986", "987", "988")


def extract_department(postal_code: str | None) -> str | None:
    if not postal_code or len(postal_code) < 5:
        return None
    if postal_code.startswith(DEPT_3DIGIT_PREFIXES):
        return postal_code[:3]
    return postal_code[:2]


def _split_postcode_city(line: str) -> tuple[str | None, str | None]:
    m = re.match(r"^\s*(\d{5})\s+(.+?)\s*$", line)
    if m:
        return m.group(1), m.group(2)
    return None, line or None


def parse_detail_page(detail_html: str, item: dict) -> tuple[dict, str | None]:
    """
    Returns (record, warning). `record` always has every key in COLUMNS
    (minus country/scraped_at, added by the caller) so the CSV stays tidy
    even when a field could not be found; `warning` is a short human string
    describing anything unexpected, or None.
    """
    record = {
        "agency_id": item.get("id"),
        "agency_name": item.get("name"),
        "agency_type": None,
        "address_line1": None,
        "postal_code": None,
        "city": None,
        "department_code": None,
        "latitude": None,
        "longitude": None,
        "postal_address_line1": None,
        "postal_code_mail": None,
        "city_mail": None,
        "phone_candidat": None,
        "phone_employeur": None,
        "opening_hours": None,
        "coverage_cities": None,
        "source_url": item.get("full_url"),
        "list_page_lat": item.get("list_page_lat"),
        "list_page_lon": item.get("list_page_lon"),
    }

    soup = BeautifulSoup(detail_html, "html.parser")
    section = soup.find("section", id="agence-detail")
    if section is None:
        # This almost always means we got a malformed/partial response for this
        # particular request (rate-limiting, transient network hiccup, etc.)
        # rather than a genuinely different page template - raise so the caller
        # treats it as a retryable failure instead of silently caching an
        # empty record.
        raise PageStructureError(
            f"agence-detail section not found for {item.get('name')} ({item.get('full_url')})"
        )

    title_attr = section.get("agence-title")
    if title_attr:
        record["agency_name"] = title_attr.strip()

    cols_xs6 = section.select(".col-sm-8 .col-xs-6")
    if not cols_xs6:
        raise PageStructureError(
            f"address/hours columns not found for {item.get('name')} ({item.get('full_url')})"
        )

    address_col = cols_xs6[0]

    heading = address_col.select_one(".heading")
    if heading:
        h3 = heading.select_one("h3")
        if h3 and h3.get_text(strip=True):
            record["agency_name"] = h3.get_text(strip=True)
        type_p = heading.select_one("p.text-center.t5")
        if type_p:
            record["agency_type"] = type_p.get_text(strip=True)

    warnings = []

    medias = address_col.find_all("div", class_="media", recursive=False)
    for media in medias:
        icon = media.select_one(".media-left span")
        icon_classes = icon.get("class", []) if icon else []
        dds = [dd.get_text(" ", strip=True) for dd in media.select(".media-body dl dd")]
        dds = [d for d in dds if d]  # drop empty <dd></dd>

        if "icon-pinmap-location" in icon_classes:
            gps = None
            addr_lines = []
            for d in dds:
                gps_match = re.search(r"GPS\s*:?\s*(-?[0-9.]+)\s*,\s*(-?[0-9.]+)", d)
                if gps_match:
                    gps = gps_match.groups()
                else:
                    addr_lines.append(d)
            if gps:
                record["latitude"], record["longitude"] = gps
            if addr_lines:
                record["address_line1"] = addr_lines[0]
                if len(addr_lines) > 1:
                    pc, city = _split_postcode_city(addr_lines[-1])
                    record["postal_code"], record["city"] = pc, city
                elif len(addr_lines) == 1:
                    # sometimes street + postcode/city are on a single dd
                    pc, city = _split_postcode_city(addr_lines[0])
                    if pc:
                        record["postal_code"], record["city"] = pc, city

        elif "icon-mail" in icon_classes:
            if dds:
                record["postal_address_line1"] = dds[0]
                if len(dds) > 1:
                    pc, city = _split_postcode_city(dds[-1])
                    record["postal_code_mail"], record["city_mail"] = pc, city

        elif "icon-phone" in icon_classes:
            for d in dds:
                low = d.lower()
                num_match = re.search(r"(\d{4,})", d)
                if low.startswith("candidat") and num_match:
                    record["phone_candidat"] = num_match.group(1)
                elif low.startswith("employeur") and num_match:
                    record["phone_employeur"] = num_match.group(1)

    if record["address_line1"] is None and record["postal_code"] is None:
        warnings.append("no street address found")

    # Opening hours (second col-xs-6, "Acces a l'agence")
    if len(cols_xs6) > 1:
        hours_col = cols_xs6[1]
        rows = hours_col.select("table.table tbody tr")
        parts = []
        for row in rows:
            day_el = row.select_one("th span")
            day_txt = day_el.get_text(strip=True) if day_el else ""
            tds = row.select("td")
            libre = tds[0].get_text(" ", strip=True) if len(tds) > 0 else ""
            rdv = tds[1].get_text(" ", strip=True) if len(tds) > 1 else ""
            bits = []
            if libre:
                bits.append(f"accès libre {libre}")
            if rdv:
                bits.append(f"sur RDV {rdv}")
            if day_txt:
                parts.append(f"{day_txt}: {'; '.join(bits) if bits else 'fermé'}")
        if parts:
            record["opening_hours"] = " | ".join(parts)

    # Towns covered by this agency ("villes rattachees a cette agence")
    cities = []
    for li in section.select("#competence-agence li.media"):
        spans = li.select(".media-body span")
        if spans:
            city_name = spans[-1].get_text(strip=True)
            if city_name:
                cities.append(city_name)
    if cities:
        record["coverage_cities"] = "; ".join(cities)

    dept_source = record["postal_code"] or record["postal_code_mail"]
    record["department_code"] = extract_department(dept_source)

    warning = "; ".join(warnings) if warnings else None
    return record, warning


# --------------------------------------------------------------------------- #
# Step 3: cache (resume support)
# --------------------------------------------------------------------------- #

# Markers that identify records from older versions of this script that were
# (incorrectly) cached as "done" despite being empty/malformed. Any cached
# record carrying one of these gets discarded so it's retried automatically.
STALE_RECORD_MARKERS = ("section not found", "columns not found")


def load_cache(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Could not read existing cache (%s) - starting fresh", exc)
        return {}

    log.info("Loaded existing cache with %d already-scraped agencies from %s", len(cache), path)

    stale_ids = [
        agency_id
        for agency_id, record in cache.items()
        if any(marker in str(record.get("parse_warning") or "") for marker in STALE_RECORD_MARKERS)
    ]
    if stale_ids:
        for agency_id in stale_ids:
            del cache[agency_id]
        log.warning(
            "Discarded %d stale cache entries left over from an older run "
            "(they had no usable data cached under a soft 'warning' instead of "
            "being retried) - these will be re-scraped now: %s",
            len(stale_ids), stale_ids,
        )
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
    """Returns (record, warning, error). record is None if error is set."""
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
    except Exception as exc:  # noqa: BLE001 - we want to log & continue, not crash the whole run
        return None, None, str(exc)


def run(base_dir: str, limit: int | None, workers: int, force_refresh: bool) -> None:
    output_dir = os.path.join(base_dir, "pes-location-raw", COUNTRY_ISO3)
    output_csv = os.path.join(output_dir, "fra_pes.csv")
    cache_path = os.path.join(output_dir, "_fra_pes_cache.json")
    failed_path = os.path.join(output_dir, "_fra_pes_failed.csv")
    os.makedirs(output_dir, exist_ok=True)

    session = make_session()
    agencies = get_agency_list(session)
    if limit:
        agencies = agencies[:limit]
        log.info("Limiting to first %d agencies for this run", limit)

    cache = {} if force_refresh else load_cache(cache_path)

    todo = [a for a in agencies if a["id"] not in cache]
    log.info("%d agencies total, %d already cached, %d to scrape now",
              len(agencies), len(agencies) - len(todo), len(todo))

    failed_rows = []
    scraped_since_save = 0

    def flush():
        save_cache(cache_path, cache)
        log.info("Checkpoint saved: %d agencies in cache", len(cache))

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
                        {"agency_id": item.get("id"), "agency_name": item.get("name"),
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

    # -------- build final table from the full cache (covers this run + any --------
    # -------- previously cached agencies, so re-running with --limit still --------
    # -------- produces a complete CSV of everything scraped so far)         --------
    records = list(cache.values())
    df = pd.DataFrame(records)
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = None
    df = df[COLUMNS]
    df = df.sort_values(["department_code", "city", "agency_name"], na_position="last")

    df.to_csv(output_csv, index=False, encoding="utf-8-sig")
    log.info("Wrote %d rows to %s", len(df), output_csv)

    if failed_rows:
        pd.DataFrame(failed_rows).to_csv(failed_path, index=False, encoding="utf-8-sig")
        log.warning("Wrote %d failed agencies to %s - re-run the script to retry them "
                    "(they are not cached, so they'll be picked up automatically)", len(failed_rows), failed_path)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Scrape France Travail (PES) agency addresses.")
    p.add_argument("--base-dir", default=BASE_DIR, help="Root output folder (default: %(default)s)")
    p.add_argument("--limit", type=int, default=None, help="Only scrape the first N agencies (for a quick test run)")
    p.add_argument("--workers", type=int, default=MAX_WORKERS, help="Concurrent threads (default: %(default)s)")
    p.add_argument("--force-refresh", action="store_true",
                    help="Ignore the existing cache and re-scrape every agency from scratch")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    run(base_dir=args.base_dir, limit=args.limit, workers=args.workers, force_refresh=args.force_refresh)