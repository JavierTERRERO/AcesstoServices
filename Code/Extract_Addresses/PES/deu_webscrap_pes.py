r"""
Germany - public employment service (PES) office locations
==========================================================

One file, three cells (run them in order, or run the whole file):
  Configuration   folders, file names and run options
  Block 1         offices listed by the Bundesagentur fuer Arbeit (automatic)
  Block 2         branches of municipal Jobcenter (hand-collected search CSV),
                  then the final Excel file

FOLDERS
-------
Everything is read from and written to WORK_DIR, except the final file:
  WORK_DIR   C:\SmartData\repos\AcesstoServices\Addresses\PES\raw_data\DEU
  FINAL      C:\SmartData\repos\AcesstoServices\Addresses\PES\deu_pes.xlsx

Files expected in WORK_DIR
  deu_pes_zkt_branches_search.csv   hand search of municipal Jobcenter branches (block 2)
  deu_pes_zkt_search_log.csv        research log, one row per municipal Jobcenter (block 2)
  OECD Territorial correspondence - TL2024.xlsx   Kreis names to query (block 1)
  LAU_2025.xlsx                                   municipality names to query (block 1)
If a file has a different name on your disk, change the name in the
Configuration cell. The script stops with a clear message if one is missing.

Files written to WORK_DIR
  deu_pes_ba_api.csv         output of block 1 (Agenturen + Jobcenter from the API)
  deu_pes_zkt_coverage.csv   per municipal Jobcenter: branches added, left out, open points
  deu_pes_zkt_url_check.csv  only if CHECK_URLS is True
  _deu_pes_cache.json            raw API results (all office types)
  _deu_pes_query_progress.json   which queries are already done (for resuming)
  _deu_pes_scrape_complete.json  written once every query has been answered
  _deu_pes_unmatched_kreise.csv  Kreis names that returned nothing

FINAL FILE deu_pes.xlsx
-----------------------
  sheet "deu_pes"       one row per office: Agenturen fuer Arbeit, Jobcenter from the
                        API, and verified municipal Jobcenter branches
  sheet "zkt_coverage"  the coverage table for the 104 municipal Jobcenter
  sheet "notes"         counts, method and limitations

RUN OPTIONS (Configuration cell)
--------------------------------
  RESCRAPE    False (default) = scrape only what is missing: a first run scrapes
                      everything; an interrupted run resumes where it stopped;
                      a completed scrape is reused without any API call
              True  = delete the cache and scrape everything again from zero
  LAU_PASS    "full" / "fallback" / "none": municipality-level pass when scraping
  CHECK_URLS  True = re-open every source_url of the search CSV and report

THE SCRAPE (block 1) - WHAT TO EXPECT
-------------------------------------
A scrape from zero sends about 400 Kreis queries and about 10,700 municipality
queries, two at a time with a short pause after each. Expect roughly 2 to 4
hours. Progress is saved every 40 queries, so you can interrupt the cell and
run it again later: finished queries are skipped. If the server starts
refusing requests (HTTP 403), the script pauses 90 seconds and carries on;
queries that still failed are retried automatically in up to two further
rounds. If some remain unanswered, block 1 says how many and still writes its
CSV from what it has; run the cell again to finish them.

Block-specific documentation is at the top of each block below.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import openpyxl
import pandas as pd
import requests
from bs4 import BeautifulSoup
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

# %% Configuration
# --------------------------------------------------------------------------- #
# CONFIGURATION
# --------------------------------------------------------------------------- #

WORK_DIR = r"C:\SmartData\repos\AcesstoServices\Addresses\PES\raw_data\DEU"   # inputs + intermediate files
FINAL_DIR = r"C:\SmartData\repos\AcesstoServices\Addresses\PES"               # final file only
FINAL_XLSX = os.path.join(FINAL_DIR, "deu_pes.xlsx")

# --- run options ---
RESCRAPE = False        # False: scrape only what is missing (first run = everything; later = resume or reuse).
                        # True: delete the cache and scrape everything again from zero.
LAU_PASS = "full"       # only when scraping: "full", "fallback" (only Kreise with 0 results) or "none"
ENRICH = False          # only when scraping: also fetch phone / opening hours of each office
LIMIT = None            # only when scraping: query only the first N Kreise (quick test)
CHECK_URLS = False      # block 2: re-open every source_url of the verified rows and report

# --- input files (all in WORK_DIR) ---
TL3_XLSX_PATH = os.path.join(WORK_DIR, "OECD Territorial correspondence - TL2024.xlsx")
TL3_SHEET_NAME = "Regions TL2024"
TL3_HEADER_ROW = 3  # 1-indexed; column names live on this row
LAU_XLSX_PATH = os.path.join(WORK_DIR, "LAU_2025.xlsx")
LAU_SHEET_NAME = "DE"
LAU_HEADER_ROW = 1

# Column names differ between versions of these two files. For each column the code needs,
# list the header spellings to accept (compared ignoring case, spaces and punctuation).
TL3_COLUMN_ALIASES = {
    "ISO3": ["ISO3"],
    "TL": ["TL"],
    "REG_ID": ["REG_ID"],
    "Regional name (orig)": ["Regional name (orig)", "Name (orig)"],
}
LAU_COLUMN_ALIASES = {
    "NUTS3": ["NUTS3", "NUTS 3 CODE", "NUTS 3", "NUTS3 CODE"],
    "LAU NAME NATIONAL": ["LAU NAME NATIONAL"],
}
SEARCH_CSV = os.path.join(WORK_DIR, "deu_pes_zkt_branches_search.csv")    # the hand search
SEARCH_LOG = os.path.join(WORK_DIR, "deu_pes_zkt_search_log.csv")         # one row per zkT

# --- intermediate files (all in WORK_DIR) ---
CACHE_JSON = os.path.join(WORK_DIR, "_deu_pes_cache.json")
PROGRESS_JSON = os.path.join(WORK_DIR, "_deu_pes_query_progress.json")
SCRAPE_DONE_JSON = os.path.join(WORK_DIR, "_deu_pes_scrape_complete.json")
MAX_SCRAPE_ROUNDS = 3   # the first round plus up to two retries of queries that failed
UNMATCHED_CSV = os.path.join(WORK_DIR, "_deu_pes_unmatched_kreise.csv")
BLOCK1_CSV = os.path.join(WORK_DIR, "deu_pes_ba_api.csv")
COVERAGE_CSV = os.path.join(WORK_DIR, "deu_pes_zkt_coverage.csv")
URL_CHECK_CSV = os.path.join(WORK_DIR, "deu_pes_zkt_url_check.csv")

COUNTRY_NAME = "Germany"
COUNTRY_ISO3 = "DEU"

API_URL = "https://rest.arbeitsagentur.de/portal/dvosuche/pc/v1/dvosearch"
API_KEY = "portal_dvosuche"  # public frontend key

MAX_WORKERS = 2          # deliberately low: a burst of ~20-30 req/s triggered a server-side 403 block
REQUEST_DELAY = 0.7
REQUEST_TIMEOUT = 20
MAX_RETRIES = 4
SAVE_EVERY = 40                          # queries between checkpoint saves
CONSECUTIVE_FAILURES_FOR_COOLDOWN = 6    # circuit breaker: this many failures in a row...
COOLDOWN_SECONDS = 90                    # ...triggers a pause before continuing

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "X-API-Key": API_KEY,
    "Origin": "https://web.arbeitsagentur.de",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "OECD-PES-location-research/1.0 (+research use; contact: juanandres.alvarezmejia@oecd.org)"
    ),
}

# Office types exported. Everything else the API returns (Familienkassen, BIZ)
# stays in the cache but is not written to the output files.
KEEP_TYPES = {
    "Arbeitsagenturen": {"label": "Agentur fuer Arbeit", "slug": "arbeitsagenturen"},
    "Jobcenter": {"label": "Jobcenter", "slug": "jobcenter"},
}
# Labels for the types we collect but drop (used only for the cache/log).
DROPPED_TYPE_LABELS = {
    "Familienkassen": "Familienkasse",
    "BIZ": "Berufsinformationszentrum (BIZ)",
}

COLUMNS = [
    "country",
    "country_iso3",
    "identifier",
    "dienststellen_type",
    "office_category",
    "office_role",          # Hauptagentur / Geschaeftsstelle / Hauptsitz / Aussenstelle
    "jobcenter_form",       # gE / zkT (Jobcenter only)
    "site_type",            # raw API value, kept for audit (unreliable for Agenturen)
    "title",
    "street",
    "zip_code",
    "city",
    "site_id",              # same value = same physical address
    "n_offices_at_site",
    "data_source",          # "BA dvosearch API" (block 2 adds "municipal Jobcenter website")
    "source_url",
    "source_note",
    "phone",
    "opening_hours",
    "external_website",
    "matched_via_kreise",   # audit only - not a reliable Kreis assignment
    "matched_via_lau",      # audit only
    "scraped_at",
    "enrich_warning",
]

# --------------------------------------------------------------------------- #
# The 104 municipal Jobcenter (zugelassene kommunale Traeger, zkT)
# --------------------------------------------------------------------------- #
# Source: Anlage zu § 1 Kommunaltraeger-Zulassungsverordnung (KomtrZV); the BA
# statistics service reports 104 zkT and 300 gE as of July 2026.
# Key   = BA `identifier` of the zkT headquarters row (stable across scrapes;
#         matched once by hand against the August 2026 scrape).
# Value = (Land, kommunaler Traeger as named in the KomtrZV).
ZKT_JOBCENTER = {
    "68410": ("BW", "Landkreis Biberach"),
    "63404": ("BW", "Bodenseekreis"),
    "64712": ("BW", "Enzkreis"),
    "64148": ("BW", "Landkreis Ludwigsburg"),
    "65106": ("BW", "Ortenaukreis"),
    "61146": ("BW", "Ostalbkreis"),
    "64710": ("BW", "Stadt Pforzheim"),
    "63408": ("BW", "Landkreis Ravensburg"),
    "67748": ("BW", "Landeshauptstadt Stuttgart"),
    "68706": ("BW", "Landkreis Tuttlingen"),
    "63704": ("BW", "Landkreis Waldshut"),
    "71146": ("BY", "Landkreis Ansbach"),
    "72906": ("BY", "Stadt Erlangen"),
    "81910": ("BY", "Landkreis Günzburg"),
    "82746": ("BY", "Stadt Ingolstadt"),
    "83148": ("BY", "Stadt Kaufbeuren"),
    "85504": ("BY", "Landkreis Miesbach"),
    "84358": ("BY", "Landkreis München"),
    "83142": ("BY", "Landkreis Oberallgäu"),
    "74708": ("BY", "Stadt Schweinfurt"),
    "75908": ("BY", "Landkreis Würzburg"),
    "03846": ("BB", "Landkreis Havelland"),
    "03806": ("BB", "Landkreis Oberhavel"),
    "03706": ("BB", "Landkreis Oder-Spree"),
    "03802": ("BB", "Landkreis Ostprignitz-Ruppin"),
    "03942": ("BB", "Landkreis Potsdam-Mittelmark"),
    "03538": ("BB", "Landkreis Spree-Neiße"),
    "03604": ("BB", "Landkreis Uckermark"),
    "41502": ("HE", "Kreis Bergstraße"),
    "41506": ("HE", "Landkreis Darmstadt-Dieburg"),
    "41110": ("HE", "Landkreis Fulda"),
    "43306": ("HE", "Kreis Groß-Gerau"),
    "41102": ("HE", "Landkreis Hersfeld-Rotenburg"),
    "43302": ("HE", "Hochtaunuskreis"),
    "44304": ("HE", "Lahn-Dill-Kreis"),
    "43102": ("HE", "Main-Kinzig-Kreis"),
    "43304": ("HE", "Main-Taunus-Kreis"),
    "44702": ("HE", "Landkreis Marburg-Biedenkopf"),
    "41508": ("HE", "Odenwaldkreis"),
    "45108": ("HE", "Kreis Offenbach"),
    "45148": ("HE", "Stadt Offenbach am Main"),
    "45904": ("HE", "Rheingau-Taunus-Kreis"),
    "42704": ("HE", "Vogelsbergkreis"),
    "45902": ("HE", "Landeshauptstadt Wiesbaden"),
    "03444": ("MV", "Landkreis Vorpommern-Rügen"),
    "26112": ("NI", "Landkreis Ammerland"),
    "22446": ("NI", "Landkreis Aurich"),
    "25706": ("NI", "Landkreis Emsland"),
    "26130": ("NI", "Landkreis Friesland"),
    "23102": ("NI", "Landkreis Göttingen"),
    "25704": ("NI", "Landkreis Grafschaft Bentheim"),
    "22410": ("NI", "Landkreis Leer"),
    "26118": ("NI", "Landkreis Oldenburg"),
    "26410": ("NI", "Landkreis Osnabrück"),
    "21416": ("NI", "Landkreis Osterholz"),
    "24404": ("NI", "Landkreis Peine"),
    "26706": ("NI", "Landkreis Rotenburg (Wümme)"),
    "23444": ("NI", "Landkreis Schaumburg"),
    "25116": ("NI", "Landkreis Heidekreis"),
    "27706": ("NI", "Landkreis Verden"),
    "22444": ("NI", "Landkreis Wittmund"),
    "32702": ("NW", "Kreis Borken"),
    "32704": ("NW", "Kreis Coesfeld"),
    "31118": ("NW", "Kreis Düren"),
    "34702": ("NW", "Ennepe-Ruhr-Kreis"),
    "34348": ("NW", "Stadt Essen"),
    "31778": ("NW", "Kreis Gütersloh"),
    "35102": ("NW", "Stadt Hamm"),
    "38340": ("NW", "Hochsauerlandkreis"),
    "38704": ("NW", "Kreis Kleve"),
    "37340": ("NW", "Kreis Lippe"),
    "35318": ("NW", "Kreis Minden-Lübbecke"),
    "37102": ("NW", "Stadt Mülheim a. d. Ruhr"),
    "36748": ("NW", "Stadt Münster"),
    "37548": ("NW", "Kreis Recklinghausen"),
    "37710": ("NW", "Kreis Steinfurt"),
    "39106": ("NW", "Stadt Solingen"),
    "36704": ("NW", "Kreis Warendorf"),
    "39148": ("NW", "Stadt Wuppertal"),
    "51542": ("RP", "Landkreis Kusel"),
    "52744": ("RP", "Landkreis Mainz-Bingen"),
    "51908": ("RP", "Landkreis Mayen-Koblenz"),
    "51520": ("RP", "Landkreis Südwestpfalz"),
    "56310": ("RP", "Landkreis Vulkaneifel"),
    "55522": ("SL", "Landkreis Saarlouis"),
    "55518": ("SL", "Saarpfalz-Kreis"),
    "55516": ("SL", "Landkreis St. Wendel"),
    "07202": ("SN", "Landkreis Bautzen"),
    "07146": ("SN", "Erzgebirgskreis"),
    "07208": ("SN", "Landkreis Görlitz"),
    "07610": ("SN", "Landkreis Leipzig"),
    "07904": ("SN", "Landkreis Meißen"),
    "04546": ("ST", "Altmarkkreis Salzwedel"),
    "04208": ("ST", "Landkreis Anhalt-Bitterfeld"),
    "04418": ("ST", "Burgenlandkreis"),
    "04306": ("ST", "Landkreis Harz"),
    "04412": ("ST", "Saalekreis"),
    "04308": ("ST", "Salzlandkreis"),
    "11916": ("SH", "Kreis Nordfriesland"),
    "11904": ("SH", "Kreis Schleswig-Flensburg"),
    "09446": ("TH", "Landkreis Greiz"),
    "09704": ("TH", "Landkreis Eichsfeld"),
    "09437": ("TH", "Stadt Jena"),
    "09840": ("TH", "Landkreis Schmalkalden-Meiningen"),
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("deu_pes")

SEARCH_COLUMNS = ["zkt_identifier", "title", "street", "zip_code", "city",
                  "source_url", "checked_on", "verified", "note"]


def require_files(*paths: str) -> None:
    """Stops with a readable message if an input file is not where the Configuration cell says."""
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        raise FileNotFoundError("Missing input file(s):\n  " + "\n  ".join(missing) +
                                "\nPut them in WORK_DIR or correct the names in the Configuration cell.")


# %% Block 1: offices listed by the Bundesagentur fuer Arbeit
r"""
BLOCK 1 - offices listed by the Bundesagentur fuer Arbeit (automatic)
=====================================================================

WHAT IS KEPT
------------
  KEPT     Agentur fuer Arbeit  (SGB III: unemployment insurance, registration,
                                 placement, counselling): main agencies and
                                 their local Geschaeftsstellen
  KEPT     Jobcenter            (SGB II: means-tested support plus placement
                                 and activation)
  DROPPED  Familienkasse        (child benefit, not an employment service)
  DROPPED  BiZ                  (career information centre inside an Agentur
                                 building; would double-count sites)
Dropped types stay in the cache but are not exported (see KEEP_TYPES).

SOURCE
------
BA "Dienststellensuche" API:
    POST https://rest.arbeitsagentur.de/portal/dvosuche/pc/v1/dvosearch
    Headers: Content-Type: application/json, X-API-Key: portal_dvosuche
    Body:    {"q": "<place name>", "startIndex": 0, "dienststellenTypes": []}
A place name returns every office responsible for that place, with its
visiting address. The script queries every Kreis (OECD TL3 file), then every
municipality (Eurostat LAU file), and deduplicates on the API `identifier`.

CORRECTIONS APPLIED
-------------------
1. office_role. The API `site_type` says "Hauptsitz" for every Agentur, so the
   role is taken from the URL: .../vor-ort/<agentur> = "Hauptagentur",
   .../vor-ort/<agentur>/<office> = "Geschaeftsstelle". For Jobcenter the API
   value is reliable ("Hauptsitz"; "Auslagerung" = "Aussenstelle").
2. jobcenter_form. "zkT" (municipal Jobcenter, run by the Kreis or city alone)
   if the identifier is in ZKT_JOBCENTER, otherwise "gE" (run jointly with the
   BA). This matters because the API lists branches only for gE Jobcenter;
   block 2 deals with the zkT branches.
3. site_id / n_offices_at_site. Offices sharing one street address get the same
   site_id (e.g. Agentur Kiel and Agentur Kieler Umland).
4. matched_via_kreise / matched_via_lau are audit columns (which query strings
   returned the office). They are NOT a reliable Kreis assignment; geocode the
   address instead.

OUTPUT
------
WORK_DIR\deu_pes_ba_api.csv   Agenturen + Jobcenter from the API

KNOWN LIMITATIONS OF THIS BLOCK
-------------------------------
- For the 104 zkT Jobcenter the API returns the headquarters only (block 2).
- 7 large Jobcenter appear only as branches, with no row typed "Hauptsitz"
  (Frankfurt a.M., Muenchen, Region Hannover, Rhein-Neckar-Kreis, Rhein-Sieg,
  Vorderpfalz-Ludwigshafen, team.arbeit.hamburg). Their sites are present.
- "Jobcenter Hanau" (43106) is treated as gE; check if it matters.
"""
ALL_TYPE_LABELS = {**{k: v["label"] for k, v in KEEP_TYPES.items()}, **DROPPED_TYPE_LABELS}


# --------------------------------------------------------------------------- #
# Step 1: load query terms (German Kreise) from the TL3 correspondence file
# --------------------------------------------------------------------------- #

SUFFIX_RE = re.compile(r",\s*(Stadtkreis|Landkreis|Kreisfreie Stadt|Regionalverband)\s*$", re.I)
PAREN_RE = re.compile(r"\s*\([^)]*\)\s*$")


def clean_lau_place_name(name: str) -> str:
    """LAU NAME NATIONAL entries follow '<place name>, <admin-type descriptor(s)>'
    where the descriptor can be almost anything - Stadt, Landeshauptstadt,
    Universitaetsstadt, Freie und Hansestadt, Lutherstadt, documenta-Stadt,
    Barbarossastadt/Kreisstadt (two descriptors), etc. Rather than whitelist every
    variant (which will always miss the next one), just take everything before the
    first comma - the actual place name is always there regardless of how many
    honorific/administrative descriptors follow."""
    return name.split(",")[0].strip()


def resolve_columns(idx: dict, aliases: dict[str, list[str]]) -> dict:
    """Maps each column the code needs to the header actually present in the file, using the
    alias lists from the Configuration cell. Returns idx with the canonical names added;
    a column with no match is simply left out, and the caller reports it."""
    norm = lambda h: re.sub(r"[^a-z0-9]", "", str(h).lower())
    by_norm = {norm(h): i for h, i in idx.items()}
    out = dict(idx)
    for canonical, options in aliases.items():
        for opt in options:
            if norm(opt) in by_norm:
                out[canonical] = by_norm[norm(opt)]
                break
    return out


def load_kreis_query_terms(xlsx_path: str, sheet: str, header_row: int) -> list[dict]:
    """Returns a list of {"reg_id": <NUTS3/REG_ID code>, "name": <cleaned Kreis name>}.
    The reg_id is kept (not just the name) so that any Kreis whose name-search comes up
    empty can be looked up directly in the LAU file by NUTS3 code for the fallback."""
    log.info("Reading TL3 Germany regions from %s [%s]", xlsx_path, sheet)
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    ws = wb[sheet]
    rows = list(ws.iter_rows(min_row=header_row, values_only=True))
    header = rows[0]
    idx = {h: i for i, h in enumerate(header) if h}
    data = rows[1:]
    idx = resolve_columns(idx, TL3_COLUMN_ALIASES)

    required = ["ISO3", "TL", "REG_ID", "Regional name (orig)"]
    missing = [c for c in required if c not in idx]
    if missing:
        raise RuntimeError(
            f"Expected columns {missing} not found in row {header_row} of sheet '{sheet}'. "
            f"Columns found: {list(idx.keys())}"
        )

    deu_tl3 = [r for r in data if str(r[idx["ISO3"]]).strip() == "DEU"
               and str(r[idx["TL"]]).strip().upper().replace("TL", "") in ("3", "3.0")]
    if not deu_tl3:
        raise RuntimeError(f"No rows with ISO3 = DEU and TL = 3 in sheet '{sheet}' of {xlsx_path}. "
                           f"Check TL3_SHEET_NAME and TL3_HEADER_ROW in the Configuration cell.")
    log.info("Found %d DEU TL3 (Kreis-level) rows", len(deu_tl3))

    seen_names = set()
    terms = []
    for r in deu_tl3:
        name = SUFFIX_RE.sub("", str(r[idx["Regional name (orig)"]])).strip()
        reg_id = r[idx["REG_ID"]]
        key = (reg_id, name)
        if key in seen_names:
            continue
        seen_names.add(key)
        terms.append({"reg_id": reg_id, "name": name})

    terms.sort(key=lambda t: t["name"])
    log.info("%d Kreis query terms (reg_id, name) to query", len(terms))
    return terms


# --------------------------------------------------------------------------- #
# Step 2: dvosearch API
# --------------------------------------------------------------------------- #

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def dvosearch_page(session: requests.Session, q: str, start_index: int = 0,
                    max_retries: int = MAX_RETRIES, timeout: int = REQUEST_TIMEOUT) -> dict:
    body = {"q": q, "startIndex": start_index, "dienststellenTypes": []}
    last_exc = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = session.post(API_URL, json=body, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            wait = min(2 ** attempt, 20)
            log.warning("  retry %d/%d for q=%r (%s) - waiting %ss", attempt, max_retries, q, exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"dvosearch failed for q={q!r} after {max_retries} attempts: {last_exc}")


def collect_all_for_query(session: requests.Session, q: str) -> tuple[list[dict], bool]:
    """Returns (entries, used_fallback_name). Paginates via startIndex/total."""
    collected: list[dict] = []
    start_index = 0
    while True:
        page = dvosearch_page(session, q, start_index)
        data = page.get("data") or []
        collected.extend(data)
        total = page.get("total", len(collected))
        start_index += len(data)
        if not data or start_index >= total:
            break
        time.sleep(REQUEST_DELAY)

    used_fallback = False
    if not collected:
        stripped = PAREN_RE.sub("", q).strip()
        if stripped and stripped != q:
            log.info("  q=%r returned 0 results, retrying without parenthetical as %r", q, stripped)
            collected, _ = collect_all_for_query(session, stripped)
            used_fallback = True

    return collected, used_fallback


# --------------------------------------------------------------------------- #
# Step 3: cache (resume support) + orchestration for the API collection phase
# --------------------------------------------------------------------------- #

def load_cache(path: str) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                cache = json.load(f)
            log.info("Loaded existing cache with %d offices from %s", len(cache), path)
            return cache
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Could not read existing cache (%s) - starting fresh", exc)
    return {}


def save_cache(path: str, cache: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, path)


def run_phase1(base_dir: str, tl3_path: str, tl3_sheet: str, tl3_header_row: int,
               limit: int | None, workers: int, force_refresh: bool) -> dict:
    output_dir = base_dir   # cache and progress files live directly in WORK_DIR
    cache_path = os.path.join(output_dir, "_deu_pes_cache.json")
    unmatched_path = os.path.join(output_dir, "_deu_pes_unmatched_kreise.csv")
    progress_path = os.path.join(output_dir, "_deu_pes_query_progress.json")
    os.makedirs(output_dir, exist_ok=True)

    kreis_terms = load_kreis_query_terms(tl3_path, tl3_sheet, tl3_header_row)
    if limit:
        kreis_terms = kreis_terms[:limit]
        log.info("Limiting to first %d Kreis queries for this run", limit)

    cache = {} if force_refresh else load_cache(cache_path)
    if force_refresh and os.path.exists(progress_path):
        os.remove(progress_path)  # a true restart-from-scratch should forget prior query progress too

    unmatched_rows = merge_dvosearch_queries(
        session=make_session(),
        queries=[(t["name"], t["reg_id"]) for t in kreis_terms],
        cache=cache,
        matched_field="matched_via_kreise",
        query_label="Kreis",
        workers=workers,
        cache_path=cache_path,
        progress_path=progress_path,
    )

    if unmatched_rows:
        pd.DataFrame(unmatched_rows).to_csv(unmatched_path, index=False, encoding="utf-8-sig")
        log.warning(
            "%d Kreis queries returned no results - see %s. Run with --lau-fallback to "
            "automatically retry these specific Kreise at LAU (municipality) level.",
            len(unmatched_rows), unmatched_path,
        )

    return cache, unmatched_rows


def load_query_progress(path: str) -> set[str]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Could not read query-progress file (%s) - starting without it", exc)
    return set()


def save_query_progress(path: str, done: set[str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(done), f)
    os.replace(tmp, path)


def merge_dvosearch_queries(session: requests.Session, queries: list[tuple[str, str | None]],
                             cache: dict, matched_field: str, query_label: str,
                             workers: int, cache_path: str, progress_path: str | None = None,
                             sleep_fn=time.sleep) -> list[dict]:
    """Runs dvosearch for every (query_text, reg_id) pair, merging results into `cache`
    (keyed by the API's own `identifier`, so re-finding the same office via a different
    query string is automatically a no-op merge, never a duplicate row).

    Two resilience features, both learned from a real run that hit a server-side 403
    block partway through a ~10,000-query full LAU pass:

    - Resumable per-query progress: successfully-completed queries (including genuine
      0-result ones) are recorded in `progress_path` and skipped on a future run, so an
      interrupted pass doesn't have to redo thousands of already-good queries.
    - Circuit breaker: if several queries in a row come back as errors (e.g. repeated
      403s), processing pauses for a real cooldown instead of continuing to hammer a
      server that's actively rejecting requests, which likely only prolongs any block.

    Returns a list of {"reg_id"/"query"/"reason"} dicts for queries that came back empty
    (not for ones that errored and will simply be retried on the next run).
    """
    matched_via: dict[str, set] = {
        ident: set(rec.get(matched_field, "").split("; "))
        for ident, rec in cache.items() if rec.get(matched_field)
    }
    unmatched_rows: list[dict] = []
    queries_done = 0

    def qkey(q: str) -> str:
        return f"{query_label}|||{q}"

    done_keys = load_query_progress(progress_path) if progress_path else set()
    todo = [(q, reg_id) for (q, reg_id) in queries if qkey(q) not in done_keys]
    skipped = len(queries) - len(todo)
    if skipped:
        log.info("Skipping %d already-completed %s queries from a previous run", skipped, query_label)
    total_q = len(todo)

    def flush():
        for ident, kset in matched_via.items():
            if ident in cache:
                cache[ident][matched_field] = "; ".join(sorted(k for k in kset if k))
        save_cache(cache_path, cache)
        if progress_path:
            save_query_progress(progress_path, done_keys)
        log.info("Checkpoint saved: %d unique offices in cache (%d/%d %s queries done)",
                  len(cache), len(done_keys & {qkey(q) for q, _ in queries}), len(queries), query_label)

    def process(term):
        q, reg_id = term
        entries, used_fallback = collect_all_for_query(session, q)
        time.sleep(REQUEST_DELAY + random.uniform(0, 0.2))   # pause after every query, per worker
        return q, reg_id, entries, used_fallback

    consecutive_failures = 0
    # keep batches small and close to the failure threshold so the breaker can actually
    # react mid-batch instead of only after a (possibly large) batch fully drains
    batch_size = max(workers * 2, CONSECUTIVE_FAILURES_FOR_COOLDOWN)

    try:
        for batch_start in range(0, len(todo), batch_size):
            batch = todo[batch_start:batch_start + batch_size]
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {executor.submit(process, t): t for t in batch}
                for fut in as_completed(futures):
                    q, reg_id = futures[fut]
                    queries_done += 1
                    try:
                        _, _, entries, used_fallback = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        consecutive_failures += 1
                        log.error("[%d/%d] FAILED %s query %r: %s", queries_done, total_q, query_label, q, exc)
                        unmatched_rows.append({"reg_id": reg_id, "query": q, "reason": str(exc)})
                        if consecutive_failures >= CONSECUTIVE_FAILURES_FOR_COOLDOWN:
                            log.warning(
                                "%d consecutive failures - this looks like a server-side rate "
                                "limit/block, not a transient blip. Cooling down for %ds before "
                                "continuing (progress so far is saved; safe to Ctrl+C and resume "
                                "later instead if you'd rather stop).",
                                consecutive_failures, COOLDOWN_SECONDS,
                            )
                            flush()
                            sleep_fn(COOLDOWN_SECONDS)
                            consecutive_failures = 0
                        continue

                    consecutive_failures = 0
                    done_keys.add(qkey(q))

                    if not entries:
                        log.warning("[%d/%d] 0 results for %s %r (tried fallback: %s)",
                                   queries_done, total_q, query_label, q, used_fallback)
                        unmatched_rows.append({"reg_id": reg_id, "query": q,
                                                "reason": "0 results even after fallback retry"})
                        continue

                    log.info("[%d/%d] %-35s -> %d entries", queries_done, total_q, q, len(entries))
                    for e in entries:
                        ident = e.get("identifier")
                        if not ident:
                            continue
                        addr = e.get("visitingAddress") or {}
                        dst = e.get("dienststellenType")
                        if ident not in cache:
                            cache[ident] = {
                                "country": COUNTRY_NAME,
                                "country_iso3": COUNTRY_ISO3,
                                "identifier": ident,
                                "dienststellen_type": dst,
                                "office_category": ALL_TYPE_LABELS.get(dst, dst),
                                "site_type": e.get("type"),
                                "title": e.get("title"),
                                "street": addr.get("street"),
                                "zip_code": addr.get("zipCode"),
                                "city": addr.get("city"),
                                "phone": None,
                                "opening_hours": None,
                                "external_website": None,
                                "source_url": e.get("url"),
                                "matched_via_kreise": None,
                                "matched_via_lau": None,
                                "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "enrich_warning": None,
                            }
                        # Same office found again (whether by another Kreis, or later by a LAU
                        # fallback query) -> just record the extra match, never a new row.
                        matched_via.setdefault(ident, set()).add(q)

                    if queries_done % SAVE_EVERY == 0:
                        flush()
    except KeyboardInterrupt:
        log.warning("Interrupted by user - saving progress before stopping. Run the cell again to resume.")
        raise
    finally:
        flush()

    return unmatched_rows


# --------------------------------------------------------------------------- #
# Step 3b (optional): LAU fallback for Kreise that came up empty by name
# --------------------------------------------------------------------------- #

def load_lau_names_for_kreise(lau_xlsx_path: str, sheet: str, header_row: int,
                               reg_ids: list[str]) -> dict[str, list[str]]:
    """Returns {reg_id: [municipality names in that Kreis]} for the given reg_ids only -
    we deliberately do NOT load the whole ~11,000-row LAU sheet as query terms, only the
    municipalities belonging to Kreise that the TL3 name-search failed to match."""
    log.info("Reading LAU municipalities for %d unmatched Kreise from %s [%s]",
              len(reg_ids), lau_xlsx_path, sheet)
    wb = openpyxl.load_workbook(lau_xlsx_path, read_only=True, data_only=True)
    ws = wb[sheet]
    rows = list(ws.iter_rows(min_row=header_row, values_only=True))
    header = rows[0]
    idx = {h: i for i, h in enumerate(header) if h}
    data = rows[1:]
    idx = resolve_columns(idx, LAU_COLUMN_ALIASES)

    required = ["NUTS3", "LAU NAME NATIONAL"]
    missing = [c for c in required if c not in idx]
    if missing:
        raise RuntimeError(
            f"Expected columns {missing} not found in row {header_row} of LAU sheet '{sheet}'. "
            f"Columns found: {list(idx.keys())}"
        )

    wanted = set(reg_ids)
    result: dict[str, list[str]] = {rid: [] for rid in reg_ids}
    for r in data:
        nuts3 = r[idx["NUTS3"]]
        if nuts3 in wanted:
            name = str(r[idx["LAU NAME NATIONAL"]]).strip()
            name = clean_lau_place_name(name)
            result[nuts3].append(name)

    for rid, names in result.items():
        log.info("  %s -> %d municipalities", rid, len(names))
    return result


def load_all_lau_terms(lau_xlsx_path: str, sheet: str, header_row: int) -> list[dict]:
    """Loads every DE municipality from the LAU file as a query term - used for --full-lau,
    as opposed to load_lau_names_for_kreise() which only looks up specific unmatched Kreise."""
    log.info("Reading ALL DE municipalities from %s [%s] for a full LAU-level pass", lau_xlsx_path, sheet)
    wb = openpyxl.load_workbook(lau_xlsx_path, read_only=True, data_only=True)
    ws = wb[sheet]
    rows = list(ws.iter_rows(min_row=header_row, values_only=True))
    header = rows[0]
    idx = {h: i for i, h in enumerate(header) if h}
    data = rows[1:]
    idx = resolve_columns(idx, LAU_COLUMN_ALIASES)

    required = ["NUTS3", "LAU NAME NATIONAL"]
    missing = [c for c in required if c not in idx]
    if missing:
        raise RuntimeError(
            f"Expected columns {missing} not found in row {header_row} of LAU sheet '{sheet}'. "
            f"Columns found: {list(idx.keys())}"
        )

    seen_names = set()
    terms = []
    for r in data:
        name = str(r[idx["LAU NAME NATIONAL"]]).strip()
        name = clean_lau_place_name(name)
        if not name or name == "None":
            continue
        if name in seen_names:
            continue  # same query text would just repeat the same API call - skip, harmless to coverage
        seen_names.add(name)
        terms.append({"reg_id": r[idx["NUTS3"]], "name": name})

    log.info("%d unique municipality names to query (from %d LAU rows)", len(terms), len(data))
    return terms


def run_full_lau_pass(cache: dict, cache_path: str, lau_path: str, lau_sheet: str,
                       lau_header_row: int, workers: int) -> None:
    lau_terms = load_all_lau_terms(lau_path, lau_sheet, lau_header_row)
    ids_before = set(cache.keys())
    kreis_only_ids = {ident for ident, rec in cache.items() if rec.get("matched_via_kreise")}
    progress_path = os.path.join(os.path.dirname(cache_path), "_deu_pes_query_progress.json")

    session = make_session()
    merge_dvosearch_queries(
        session=session,
        queries=[(t["name"], t["reg_id"]) for t in lau_terms],
        cache=cache, matched_field="matched_via_lau", query_label="LAU (full)",
        workers=workers, cache_path=cache_path, progress_path=progress_path,
    )

    ids_after = set(cache.keys())
    new_from_lau = ids_after - ids_before
    lau_only = {ident for ident in ids_after
                if cache[ident].get("matched_via_lau") and not cache[ident].get("matched_via_kreise")}
    # The question that actually determines whether the Kreis pass is safe to drop later:
    # did the LAU pass re-confirm every office the Kreis pass had already found, or does it
    # miss some? (new_from_lau/lau_only only tell you what LAU added, not what it might skip.)
    kreis_not_confirmed_by_lau = kreis_only_ids - {
        ident for ident in ids_after if cache[ident].get("matched_via_lau")
    }

    log.info("=" * 70)
    log.info("FULL LAU PASS COVERAGE REPORT")
    log.info("  Offices found by the Kreis-level pass:              %d", len(kreis_only_ids))
    log.info("  Brand-new offices only the LAU pass found:          %d", len(new_from_lau))
    log.info("  Offices with NO Kreis-level match at all:           %d", len(lau_only))
    log.info("  Kreis-found offices NOT re-confirmed by LAU pass:   %d", len(kreis_not_confirmed_by_lau))
    log.info("  Total unique offices now in cache:                  %d", len(ids_after))
    log.info("=" * 70)
    if new_from_lau:
        log.info("New identifiers found only via LAU pass: %s", sorted(new_from_lau)[:20])
    if kreis_not_confirmed_by_lau:
        log.warning(
            "%d office(s) found by the Kreis pass were NOT re-confirmed by any LAU query - "
            "the LAU pass is NOT a strict superset of the Kreis pass, so keep running both. "
            "Affected identifiers: %s",
            len(kreis_not_confirmed_by_lau), sorted(kreis_not_confirmed_by_lau)[:20],
        )
    else:
        log.info("Every Kreis-found office was also re-confirmed by the LAU pass - "
                 "LAU is a strict superset here, so --skip-kreis-pass + LAU-only would be safe.")


def run_lau_fallback(cache: dict, cache_path: str, lau_path: str, lau_sheet: str,
                      lau_header_row: int, unmatched_kreise: list[dict], workers: int) -> list[dict]:
    reg_ids = [u["reg_id"] for u in unmatched_kreise if u.get("reg_id")]
    if not reg_ids:
        log.info("No unmatched Kreise with a reg_id to run the LAU fallback on.")
        return []

    lau_by_kreis = load_lau_names_for_kreise(lau_path, lau_sheet, lau_header_row, reg_ids)

    still_unmatched_kreis = [rid for rid, names in lau_by_kreis.items() if not names]
    if still_unmatched_kreis:
        log.warning("%d reg_id(s) had no matching rows in the LAU file at all: %s",
                    len(still_unmatched_kreis), still_unmatched_kreis)

    lau_queries: list[tuple[str, str]] = [
        (name, rid) for rid, names in lau_by_kreis.items() for name in names
    ]
    log.info("Running LAU-level fallback: %d municipality queries across %d Kreise",
              len(lau_queries), len(reg_ids))

    session = make_session()
    progress_path = os.path.join(os.path.dirname(cache_path), "_deu_pes_query_progress.json")
    still_unmatched = merge_dvosearch_queries(
        session=session, queries=lau_queries, cache=cache,
        matched_field="matched_via_lau", query_label="LAU", workers=workers, cache_path=cache_path,
        progress_path=progress_path,
    )
    return still_unmatched


# --------------------------------------------------------------------------- #
# Step 4 (optional): enrichment - visit each unique office page for phone/hours
# --------------------------------------------------------------------------- #

FIELD_LABELS_DE = ["Rufen Sie an", "Rufen Sie uns an", "Kommen Sie vorbei", "Besucher Adresse",
                    "Öffnungszeiten", "Alle Öffnungszeiten anzeigen"]
DAY_NAMES = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def parse_detail_page_de(html_text: str) -> dict:
    soup = BeautifulSoup(html_text, "html.parser")
    main = soup.find("main") or soup
    text = main.get_text("\n", strip=True)

    result = {"phone": None, "opening_hours": None, "external_website": None}

    tel_as = [a for a in main.find_all("a", href=re.compile(r"^tel:"))]
    if tel_as:
        # prefer the first non-Servicetelefon number (Servicetelefon is for hearing-impaired users)
        phones = [a.get_text(strip=True) for a in tel_as]
        result["phone"] = "; ".join(dict.fromkeys(phones))  # dedupe, keep order

    day_re = re.compile(
        r"(" + "|".join(DAY_NAMES) + r")\s*:\s*(.+?)(?=\s*(?:" + "|".join(DAY_NAMES) + r")\s*:|\Z)",
        re.S,
    )
    parts = []
    for d, h in day_re.findall(text):
        h_line = h.strip().splitlines()[0].strip() if h.strip() else "geschlossen"
        parts.append(f"{d}: {h_line}")
    if parts:
        result["opening_hours"] = " | ".join(parts)

    ext_a = main.find("a", string=re.compile(r"Zur Webseite der Dienststelle", re.I))
    if ext_a and ext_a.get("href"):
        result["external_website"] = ext_a["href"]

    return result


def scrape_detail_de(session: requests.Session, ident: str, url: str) -> tuple[str, dict, str | None]:
    try:
        time.sleep(REQUEST_DELAY + random.uniform(0, 0.15))
        resp = session.get(url, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        fields = parse_detail_page_de(resp.text)
        return ident, fields, None
    except Exception as exc:  # noqa: BLE001
        return ident, {}, str(exc)


def run_phase2_enrich(cache: dict, cache_path: str, workers: int) -> None:
    session = make_session()
    session.headers.pop("Content-Type", None)  # plain GET for HTML pages, not the JSON API
    # only offices of the types we export - no point visiting Familienkasse/BiZ pages
    todo = [(ident, rec["source_url"]) for ident, rec in cache.items()
            if rec.get("dienststellen_type") in KEEP_TYPES
            and rec.get("source_url") and rec.get("phone") is None and rec.get("opening_hours") is None]
    log.info("Enrichment: %d/%d offices need a detail-page visit", len(todo), len(cache))

    done_count = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(scrape_detail_de, session, ident, url): ident for ident, url in todo}
        for fut in as_completed(futures):
            ident = futures[fut]
            done_count += 1
            _, fields, error = fut.result()
            if error:
                cache[ident]["enrich_warning"] = error
                log.warning("[%d/%d] enrich FAILED %s: %s", done_count, len(todo), ident, error)
                continue
            cache[ident].update({k: v for k, v in fields.items() if v is not None})
            log.info("[%d/%d] enriched %s", done_count, len(todo), cache[ident].get("title"))
            if done_count % SAVE_EVERY == 0:
                save_cache(cache_path, cache)

    save_cache(cache_path, cache)



# --------------------------------------------------------------------------- #
# Step 5: post-processing and export
# --------------------------------------------------------------------------- #

def normalise_address(street, zip_code) -> str:
    """Key for "same physical address": lower-case, 'straße'/'strasse'/'str.'
    unified, spaces and punctuation removed."""
    s = str(street or "").lower().replace("ß", "ss")
    s = re.sub(r"stra(ss)?e\b|str\.", "str", s)
    s = re.sub(r"[^0-9a-zäöü]", "", s)
    return f"{str(zip_code or '').strip()}|{s}"


def agentur_role_from_url(url) -> str:
    m = re.search(r"/vor-ort/(.+?)/?$", str(url or ""))
    if not m:
        return "unknown"
    return "Hauptagentur" if "/" not in m.group(1) else "Geschaeftsstelle"


def build_dataset(cache: dict) -> pd.DataFrame:
    raw = pd.DataFrame(list(cache.values()))
    log.info("Cache holds %d offices by type: %s", len(raw),
             raw["dienststellen_type"].value_counts(dropna=False).to_dict())
    df = raw[raw["dienststellen_type"].isin(KEEP_TYPES)].copy()
    log.info("Keeping %d offices; dropping %d of other types", len(df), len(raw) - len(df))

    df["identifier"] = df["identifier"].astype(str).str.zfill(5)
    df["zip_code"] = df["zip_code"].astype(str).str.zfill(5)
    is_aa = df["dienststellen_type"] == "Arbeitsagenturen"
    is_jc = df["dienststellen_type"] == "Jobcenter"

    df["office_role"] = None
    df.loc[is_aa, "office_role"] = df.loc[is_aa, "source_url"].map(agentur_role_from_url)
    df.loc[is_jc, "office_role"] = df.loc[is_jc, "site_type"].map(
        {"Hauptsitz": "Hauptsitz", "Auslagerung": "Aussenstelle"}).fillna("unknown")

    df["jobcenter_form"] = None
    df.loc[is_jc, "jobcenter_form"] = "gE"
    df.loc[is_jc & df["identifier"].isin(ZKT_JOBCENTER), "jobcenter_form"] = "zkT"
    missing = sorted(set(ZKT_JOBCENTER) - set(df.loc[is_jc, "identifier"]))
    if missing:
        log.warning("%d zkT identifiers from ZKT_JOBCENTER are not in the API data: %s", len(missing), missing)

    df["data_source"] = "BA dvosearch API"
    df["source_note"] = None
    key = df.apply(lambda r: normalise_address(r["street"], r["zip_code"]), axis=1)
    codes = {k: f"DEU-S{i:04d}" for i, k in enumerate(sorted(key.unique()), 1)}
    df["site_id"] = key.map(codes)
    df["n_offices_at_site"] = df.groupby("site_id")["identifier"].transform("count")

    for col in COLUMNS:
        if col not in df.columns:
            df[col] = None
    return df[COLUMNS].sort_values(["dienststellen_type", "zip_code", "title"]).reset_index(drop=True)


def export(cache: dict, out_path: str) -> pd.DataFrame:
    df = build_dataset(cache)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    df.to_csv(out_path, index=False, encoding="utf-8-sig")
    aa = df[df.dienststellen_type == "Arbeitsagenturen"]
    jc = df[df.dienststellen_type == "Jobcenter"]
    log.info("Wrote %d rows to %s", len(df), out_path)
    log.info("  Agenturen fuer Arbeit: %d  %s", len(aa), aa.office_role.value_counts().to_dict())
    log.info("  Jobcenter:             %d  %s", len(jc),
             jc.groupby(["jobcenter_form", "office_role"]).size().to_dict())
    return df



def pending_queries() -> set[str]:
    """Query keys that the chosen passes should have completed but have not (failed or not yet run)."""
    expected = {f"Kreis|||{t['name']}" for t in
                load_kreis_query_terms(TL3_XLSX_PATH, TL3_SHEET_NAME, TL3_HEADER_ROW)[:LIMIT]}
    if LAU_PASS == "full":
        expected |= {f"LAU (full)|||{t['name']}" for t in
                     load_all_lau_terms(LAU_XLSX_PATH, LAU_SHEET_NAME, LAU_HEADER_ROW)}
    return expected - load_query_progress(PROGRESS_JSON)


def scrape_round(first_round: bool) -> dict:
    """One pass over all queries not yet done: Kreis level, then municipality level."""
    cache, unmatched_rows = run_phase1(
        base_dir=WORK_DIR, tl3_path=TL3_XLSX_PATH, tl3_sheet=TL3_SHEET_NAME,
        tl3_header_row=TL3_HEADER_ROW, limit=LIMIT, workers=MAX_WORKERS, force_refresh=False)
    if LAU_PASS == "full":
        run_full_lau_pass(cache=cache, cache_path=CACHE_JSON, lau_path=LAU_XLSX_PATH,
                          lau_sheet=LAU_SHEET_NAME, lau_header_row=LAU_HEADER_ROW, workers=MAX_WORKERS)
    elif LAU_PASS == "fallback" and first_round:
        unmatched = [{"reg_id": u["reg_id"], "name": u["query"]} for u in unmatched_rows if u.get("reg_id")]
        run_lau_fallback(cache=cache, cache_path=CACHE_JSON, lau_path=LAU_XLSX_PATH, lau_sheet=LAU_SHEET_NAME,
                         lau_header_row=LAU_HEADER_ROW, unmatched_kreise=unmatched, workers=MAX_WORKERS)
    return cache


def run_block1() -> pd.DataFrame:
    """Scrapes whatever is still missing, then builds WORK_DIR\\deu_pes_ba_api.csv."""
    if LAU_PASS not in ("full", "fallback", "none"):
        raise ValueError('LAU_PASS must be "full", "fallback" or "none"')
    os.makedirs(WORK_DIR, exist_ok=True)

    if RESCRAPE:
        log.info("RESCRAPE = True: deleting the cache and starting from zero")
        for path in (CACHE_JSON, PROGRESS_JSON, SCRAPE_DONE_JSON, UNMATCHED_CSV):
            if os.path.exists(path):
                os.remove(path)

    if os.path.exists(SCRAPE_DONE_JSON) and os.path.exists(CACHE_JSON):
        log.info("Scrape already complete - reusing %s (set RESCRAPE = True to scrape again)", CACHE_JSON)
        return export(load_cache(CACHE_JSON), BLOCK1_CSV)

    require_files(TL3_XLSX_PATH)
    if LAU_PASS != "none":
        require_files(LAU_XLSX_PATH)
    # Pre-flight: read both input files completely BEFORE the first API call, so that a wrong
    # sheet name, header row or column name stops the run now and not hours into the scrape.
    n_kreis = len(load_kreis_query_terms(TL3_XLSX_PATH, TL3_SHEET_NAME, TL3_HEADER_ROW))
    n_lau = len(load_all_lau_terms(LAU_XLSX_PATH, LAU_SHEET_NAME, LAU_HEADER_ROW)) if LAU_PASS != "none" else 0
    log.info("Input files read: %d Kreis names, %d municipality names", n_kreis, n_lau)
    if not 350 <= n_kreis <= 450:
        log.warning("Expected about 400 German Kreise but found %d - check the TL3 file", n_kreis)
    if LAU_PASS != "none" and n_lau < 5000:
        raise RuntimeError(f"Only {n_lau} municipality names read from {LAU_XLSX_PATH} (expected about 10,000). "
                           f"Check LAU_SHEET_NAME and LAU_HEADER_ROW in the Configuration cell.")

    log.info("Scraping the BA API (%s). This can take hours; it is safe to interrupt and run again.",
             "resuming an earlier run" if os.path.exists(PROGRESS_JSON) else "starting from zero")

    started = time.time()
    for round_no in range(1, MAX_SCRAPE_ROUNDS + 1):
        cache = scrape_round(first_round=(round_no == 1))
        pending = pending_queries()
        if not pending:
            break
        log.warning("Round %d finished with %d queries unanswered", round_no, len(pending))
        if round_no < MAX_SCRAPE_ROUNDS:
            log.info("Waiting %ds, then retrying only those", COOLDOWN_SECONDS)
            time.sleep(COOLDOWN_SECONDS)

    log.info("Scraping took %.0f minutes", (time.time() - started) / 60)
    if pending:
        log.warning("=" * 70)
        log.warning("SCRAPE INCOMPLETE: %d queries still unanswered (e.g. %s).", len(pending), sorted(pending)[:5])
        log.warning("The CSV below is built from what was collected. Run this cell again to finish them.")
        log.warning("=" * 70)
    else:
        with open(SCRAPE_DONE_JSON, "w", encoding="utf-8") as f:
            json.dump({"completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "lau_pass": LAU_PASS, "limit": LIMIT}, f)
        log.info("Scrape complete: every query answered")

    if ENRICH:
        run_phase2_enrich(cache, CACHE_JSON, workers=MAX_WORKERS)
    return export(cache, BLOCK1_CSV)


block1 = run_block1()


# %% Block 2: municipal Jobcenter branches and final Excel file
r"""
BLOCK 2 - branches of municipal Jobcenter (hand-collected) and final Excel file
===============================================================================

Adds the branch offices of the 104 municipal Jobcenter (zugelassene kommunale
Traeger, zkT) to the output of block 1 and writes the final file deu_pes.xlsx.

WHY THIS BLOCK EXISTS
---------------------
The BA API used in block 1 lists branches only for Jobcenter run jointly with
the BA (gE). For the 104 zkT, which run their own IT, it returns the
headquarters only. Their branches had to be looked up on each Jobcenter's own
website.

INPUT FILES (all in WORK_DIR)
-----------------------------
SEARCH_CSV   C:\SmartData\repos\AcesstoServices\Addresses\PES\raw_data\DEU\deu_pes_zkt_branches_search.csv
             One row per branch found. Columns:
               zkt_identifier  BA identifier of the Jobcenter headquarters
               title           "<Jobcenter> - <branch>"
               street, zip_code, city
               source_url      the page or PDF the address was read from
               checked_on      date the page was read
               verified        "yes" = address read from the Jobcenter's, Kreis's
                               or city's own website or official PDF;
                               "no"  = from a directory or other secondary site
               note            caveats (e.g. town hall, second building, conflict)
SEARCH_LOG   C:\SmartData\repos\AcesstoServices\Addresses\PES\raw_data\DEU\deu_pes_zkt_search_log.csv
             One row per zkT: what was found, whether an official source shows
             a single site, and what is still open.
BLOCK1_CSV   C:\SmartData\repos\AcesstoServices\Addresses\PES\raw_data\DEU\deu_pes_ba_api.csv
             Output of block 1.

HOW THE SEARCH CSV WAS PRODUCED (not done by this code)
-------------------------------------------------------
The search was done on 17 November 2026 with an AI research assistant
(Claude), in two passes, for each of the 104 zkT in turn:
  1. Web search for the Jobcenter's locations page, with queries such as
     "<Jobcenter name> Standorte", "<Kreis> Jobcenter Aussenstellen Adresse",
     "<Kreis> Jobcenter Kontakt".
  2. Open the result that belongs to the Jobcenter, Kreis or city (a
     "Standorte" / "Kontakt" / "So erreichen Sie uns" page, or an official PDF
     such as a flyer, brochure or organisation chart).
  3. Copy the visiting address of every site other than the headquarters where
     SGB II clients are served in person. Postal-only addresses, training
     providers and Agentur fuer Arbeit offices were left out.
  4. Record the exact URL in `source_url`, the date in `checked_on`, and set
     `verified` to "yes" only if that URL is an official one.
  5. If no official page could be opened, a directory was used instead and the
     row marked `verified` = "no".
No address was guessed: a site known to exist but without a full address was
left out and noted in the search log.
The 104 websites all have different layouts, so this step is not scripted. It
is reproducible by hand: every row keeps its `source_url`. Running with
`--check-urls` re-opens each URL and reports whether the branch's postcode
still appears on the page.

WHAT THIS CODE DOES
-------------------
  1. Reads the search CSV and keeps ONLY rows with verified = "yes".
  2. Drops rows whose address is already among the Jobcenter rows of block 1.
  3. Appends the rest as Jobcenter branches (office_role "Aussenstelle",
     jobcenter_form "zkT", data_source "municipal Jobcenter website",
     source_url kept, identifier "M<headquarters id>-<nn>").
  4. Recomputes site_id / n_offices_at_site over the full table.
  5. Writes WORK_DIR\deu_pes_zkt_coverage.csv: one line per zkT with the number
     of verified branches added, the number of unverified candidates left out,
     and the open points from the search log.
  6. Writes the final file
     C:\SmartData\repos\AcesstoServices\Addresses\PES\deu_pes.xlsx
     (sheets "deu_pes", "zkt_coverage" and "notes").

WHAT IS MISSING (state of the search on 17 November 2026)
---------------------------------------------------------
Of the 104 zkT:
  52  have at least one verified branch in the final file (163 branches)
  10  were confirmed as single-site by an official source
  26  have branches found only on secondary sites; these are left out
  16  are unresolved: no branch found and no confirmation of a single site
Known gaps, by type:
  - Unverified candidates left out: 102 rows with verified = "no" in the search
    CSV, i.e. about 100 sites (a few are duplicates or outdated). They belong
    to the 26 zkT above and to 3 of the 52 that also have verified branches.
  - Sites known to exist but without an address: about 70-80. Mostly Kreise in
    Nordrhein-Westfalen where each town runs a local Jobcenter office:
    Borken (10 of 17 towns missing), Coesfeld (9 of 11), Kleve (13 of 16),
    Hochsauerlandkreis (9 of 12), Lippe (at least 4), Essen (about 3 of 11),
    Wuppertal (about 3 of 8); also Leer (about 6 town halls), Main-Kinzig
    (about 4), Saarpfalz (2), Hersfeld-Rotenburg (1), Mayen-Koblenz (1),
    Saalekreis (1), Ennepe-Ruhr (1), Recklinghausen (1).
  - Unresolved but probably single-site: 13 of the 16 unresolved zkT list only
    their headquarters on official pages, without saying it is the only site.
Estimated total: roughly 170-200 municipal Jobcenter sites are missing from
the final file, on top of the 163 included. Access to a Jobcenter is therefore
understated in the affected Kreise.
Other caveats on the 163 verified rows:
  - 16 are town halls that take SGB II applications, not Jobcenter buildings
    (Ammerland 6, Landkreis Oldenburg 8, Leer 2); see the source_note column.
  - Marburg-Biedenkopf has two official addresses for the Biedenkopf office;
    one is probably outdated.
  - Some official sources are older documents (e.g. Ennepe-Ruhr, 2020), so a
    few sites may have moved.
"""

def load_search(path: str) -> pd.DataFrame:
    df = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
    missing = [c for c in SEARCH_COLUMNS if c not in df.columns]
    if missing:
        raise RuntimeError(f"{path} is missing columns: {missing}")
    df["zkt_identifier"] = df["zkt_identifier"].str.strip().str.zfill(5)
    df["zip_code"] = df["zip_code"].str.strip().str.zfill(5)
    df["verified"] = df["verified"].str.strip().str.lower()
    return df


def check_urls(search: pd.DataFrame, out_path: str) -> None:
    """Re-opens every source_url of the verified rows and reports whether the page
    still loads and still shows the branch's postcode. A failed check means
    "look again by hand", not "address wrong": some sites block scripts, and
    text inside PDFs is not read here."""
    import requests
    rows, pages = [], {}
    ver = search[search["verified"] == "yes"]
    for url in ver["source_url"].unique():
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (research; OECD PES locations)"})
            is_pdf = "pdf" in r.headers.get("Content-Type", "").lower() or url.lower().endswith(".pdf")
            pages[url] = (r.status_code, "" if is_pdf else r.text, is_pdf)
        except Exception as exc:  # noqa: BLE001
            pages[url] = (f"error: {exc}", "", False)
        time.sleep(1)
    for _, m in ver.iterrows():
        status, text, is_pdf = pages[m["source_url"]]
        found = "not checked (PDF)" if is_pdf else ("yes" if m["zip_code"] in text else "no")
        rows.append({"zkt_identifier": m["zkt_identifier"], "title": m["title"], "zip_code": m["zip_code"],
                     "source_url": m["source_url"], "http_status": status, "postcode_on_page": found})
    pd.DataFrame(rows).to_csv(out_path, index=False, encoding="utf-8-sig")
    log.info("URL check written to %s", out_path)



NOTES_LIMITATIONS = [
    "LIMITATIONS",
    "The Bundesagentur lists only the headquarters of the 104 municipal Jobcenter (zugelassene kommunale "
    "Traeger). Their branches were hand-collected from official Jobcenter, Kreis and city websites on "
    "17 November 2026, and only addresses read from an official source are included.",
    "State of that search: verified branches for 52 municipal Jobcenter (163 branches); 10 confirmed as "
    "single-site; 26 with branches found only on secondary websites (left out); 16 unresolved.",
    "Estimated gap: roughly 170-200 municipal Jobcenter sites are missing from this file - about 100 found "
    "only on secondary websites and about 70-80 known to exist without a located address. Most are local "
    "offices in town halls in Nordrhein-Westfalen and Niedersachsen. Access to Jobcenter services is "
    "understated in the affected Kreise (see sheet zkt_coverage). Agenturen fuer Arbeit are not affected.",
    "16 of the verified branches are town halls that take SGB II applications rather than Jobcenter "
    "buildings (Ammerland, Landkreis Oldenburg, Leer); see source_note.",
    "Offices sharing a street address have the same site_id; deduplicate on it for travel-time work.",
    "matched_via_kreise / matched_via_lau are audit columns, not a Kreis assignment.",
]


def write_excel(df: pd.DataFrame, cov: pd.DataFrame, path: str) -> None:
    """Writes the final workbook: data, zkT coverage, and a notes sheet with counts and limitations."""
    aa = df[df["dienststellen_type"] == "Arbeitsagenturen"]
    jc = df[df["dienststellen_type"] == "Jobcenter"]
    manual = jc[jc["data_source"] != "BA dvosearch API"]
    notes = [
        ("Germany - PES office locations (deu_pes)", ""),
        ("Created", datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("", ""),
        ("COUNTS", ""),
        ("Rows in sheet deu_pes", len(df)),
        ("Agenturen fuer Arbeit", len(aa)),
        ("  of which main agencies (Hauptagentur)", int((aa["office_role"] == "Hauptagentur").sum())),
        ("  of which local branches (Geschaeftsstelle)", int((aa["office_role"] == "Geschaeftsstelle").sum())),
        ("Jobcenter sites", len(jc)),
        ("  from the BA API", len(jc) - len(manual)),
        ("  verified municipal branches (hand-collected)", len(manual)),
        ("Distinct street addresses (site_id)", int(df["site_id"].nunique())),
        ("", ""),
        ("COVERAGE OF THE 104 MUNICIPAL JOBCENTER", ""),
    ] + [("  " + k, int(v)) for k, v in cov["status"].value_counts().items()] + [
        ("", ""),
        ("SOURCES", ""),
        ("BA Dienststellensuche API", API_URL),
        ("Municipal branches", "source_url of each row (data_source = municipal Jobcenter website)"),
        ("", ""),
    ] + [(t, "") for t in NOTES_LIMITATIONS]

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        df.to_excel(xw, sheet_name="deu_pes", index=False)
        cov.to_excel(xw, sheet_name="zkt_coverage", index=False)
        pd.DataFrame(notes).to_excel(xw, sheet_name="notes", index=False, header=False)

        font, bold = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
        head_font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
        head_fill = PatternFill("solid", fgColor="1F3864")
        for name in ("deu_pes", "zkt_coverage"):
            ws = xw.sheets[name]
            for row in ws.iter_rows():
                for c in row:
                    c.font = font
            for c in ws[1]:
                c.font, c.fill = head_font, head_fill
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for i, col in enumerate(ws.iter_cols(min_row=1, max_row=min(ws.max_row, 200)), 1):
                width = max(len(str(c.value)) if c.value is not None else 0 for c in col)
                ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 60)
        ws = xw.sheets["notes"]
        ws.column_dimensions["A"].width = 110
        ws.column_dimensions["B"].width = 60
        for row in ws.iter_rows():
            for c in row:
                c.font = font
                c.alignment = Alignment(wrap_text=True, vertical="top")
            label = str(row[0].value or "")
            if row[0].row == 1 or (label.isupper() and len(label) > 3):
                row[0].font = bold
    log.info("Wrote %s", path)


def run_block2() -> pd.DataFrame:
    """Adds the verified municipal branches to block 1's table and writes deu_pes.xlsx."""
    require_files(BLOCK1_CSV, SEARCH_CSV, SEARCH_LOG)

    base = pd.read_csv(BLOCK1_CSV, dtype=str, encoding="utf-8-sig")
    search = load_search(SEARCH_CSV)
    log.info("Block 1 file: %d offices. Search CSV: %d rows (verified: %s)", len(base), len(search),
             search["verified"].value_counts().to_dict())

    # The zkT headquarters, as flagged by block 1
    hq = base[(base["jobcenter_form"] == "zkT") & (base["office_role"] == "Hauptsitz")].set_index("identifier")
    # Search rows whose headquarters is not in block 1 cannot be attached. This happens if the
    # scrape is incomplete or the BA changed an identifier. They are left out, loudly.
    unknown = sorted(set(search["zkt_identifier"]) - set(hq.index))
    if unknown:
        n_lost = int((search["zkt_identifier"].isin(unknown) & (search["verified"] == "yes")).sum())
        log.warning("=" * 70)
        log.warning("%d municipal Jobcenter in the search CSV have no headquarters row in block 1: %s",
                    len(unknown), unknown)
        log.warning("%d verified branches are therefore NOT added. Finish the scrape (re-run block 1), or "
                    "check whether these identifiers changed and update ZKT_JOBCENTER and the search CSV.", n_lost)
        log.warning("=" * 70)
        search = search[~search["zkt_identifier"].isin(unknown)]

    # 1. Only verified rows
    ver = search[search["verified"] == "yes"]
    log.info("Keeping %d verified rows; leaving out %d unverified", len(ver), len(search) - len(ver))

    # 2. Drop addresses already present among Jobcenter rows
    jc = base[base["dienststellen_type"] == "Jobcenter"]
    existing = set(jc.apply(lambda r: normalise_address(r["street"], r["zip_code"]), axis=1))
    new_rows, seq, skipped = [], {}, 0
    for _, m in ver.iterrows():
        key = normalise_address(m["street"], m["zip_code"])
        if key in existing:
            skipped += 1
            continue
        existing.add(key)
        zid = m["zkt_identifier"]
        seq[zid] = seq.get(zid, 0) + 1
        # 3. One new Jobcenter branch row; the source URL is kept
        new_rows.append({
            "country": hq.loc[zid, "country"], "country_iso3": hq.loc[zid, "country_iso3"],
            "identifier": f"M{zid}-{seq[zid]:02d}",
            "dienststellen_type": "Jobcenter", "office_category": "Jobcenter",
            "office_role": "Aussenstelle", "jobcenter_form": "zkT",
            "title": m["title"], "street": m["street"], "zip_code": m["zip_code"], "city": m["city"],
            "data_source": "municipal Jobcenter website",
            "source_url": m["source_url"],
            "source_note": f"hand-collected, checked {m['checked_on']}" + (f"; {m['note']}" if m["note"] else ""),
        })
    log.info("Adding %d branches (%d skipped: address already present)", len(new_rows), skipped)
    df = pd.concat([base, pd.DataFrame(new_rows)], ignore_index=True)[list(base.columns)]

    # 4. Recompute co-location over the full file and write
    key = df.apply(lambda r: normalise_address(r["street"], r["zip_code"]), axis=1)
    codes = {k: f"DEU-S{i:04d}" for i, k in enumerate(sorted(key.unique()), 1)}
    df["site_id"] = key.map(codes)
    df["n_offices_at_site"] = df.groupby("site_id")["identifier"].transform("count")
    df = df.sort_values(["dienststellen_type", "zip_code", "title"]).reset_index(drop=True)
    log.info("Final table: %d rows (%s)", len(df), df["dienststellen_type"].value_counts().to_dict())

    # 5. Coverage report: what is in, what was left out, what is open
    if os.path.exists(SEARCH_LOG):
        slog = pd.read_csv(SEARCH_LOG, dtype=str, encoding="utf-8-sig").fillna("")
    else:
        slog = pd.DataFrame(columns=["zkt_identifier", "single_site_confirmed", "comment"])
    slog["zkt_identifier"] = slog["zkt_identifier"].str.zfill(5)
    slog = slog.drop_duplicates("zkt_identifier").set_index("zkt_identifier")
    n_unv = search[search["verified"] != "yes"].groupby("zkt_identifier").size()
    cov = []
    for zid, r in hq.iterrows():
        v, u = int(seq.get(zid, 0)), int(n_unv.get(zid, 0))
        single = slog["single_site_confirmed"].get(zid, "") == "yes"
        status = ("verified branches added" if v else
                  "single site (official source)" if single else
                  "only unverified candidates - left out" if u else
                  "unresolved")
        cov.append({"zkt_identifier": zid, "title": r["title"], "hq_city": r["city"],
                    "verified_branches_added": v, "unverified_candidates_left_out": u,
                    "status": status, "open_points": slog["comment"].get(zid, "")})
    for zid in unknown:
        cov.append({"zkt_identifier": zid, "title": "", "hq_city": "", "verified_branches_added": 0,
                    "unverified_candidates_left_out": 0,
                    "status": "headquarters not found in block 1 - branches not added",
                    "open_points": slog["comment"].get(zid, "")})
    cov = pd.DataFrame(cov)
    cov.to_csv(COVERAGE_CSV, index=False, encoding="utf-8-sig")
    log.info("Coverage of the %d zkT: %s", len(cov), cov["status"].value_counts().to_dict())

    if CHECK_URLS:
        check_urls(search, URL_CHECK_CSV)


    write_excel(df, cov, FINAL_XLSX)
    return df


deu_pes = run_block2()