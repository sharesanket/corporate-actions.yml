#!/usr/bin/env python3

"""
SHARE SANKET - ACE INVESTOR SCANNER

Exchange sources:
1. NSE official equity list
2. NSE corporate shareholding API
3. BSE corporate shareholding API

Features:
- Automatic NSE company discovery
- Rotating company batches
- Exact ACE investor identity matching
- Holding history
- New-entry and holding-change events
- Explicit-zero exit detection
- Multiple ACE investor detection
- JSON output
- Request retries
- Atomic file writes

Important:
A missing investor in a filing is NOT an exit.
An exit requires an explicit zero-share disclosure.
"""

import csv
import io
import json
import logging
import os
import re
import sys
import tempfile
import time

from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ============================================================
# PATHS
# ============================================================

ROOT = Path(__file__).resolve().parent.parent
BASE_DIR = Path(__file__).resolve().parent

CONFIG_FILE = BASE_DIR / "ace_investors.config"

DATA_DIR = ROOT / "data" / "ace-investors"

HOLDINGS_FILE = DATA_DIR / "holdings.json"
EVENTS_FILE = DATA_DIR / "events.json"
FILINGS_FILE = DATA_DIR / "filings.json"
STATE_FILE = DATA_DIR / "state.json"
STATUS_FILE = DATA_DIR / "source-status.json"
UNIVERSE_FILE = DATA_DIR / "company-universe.json"

DATA_DIR.mkdir(parents=True, exist_ok=True)


# ============================================================
# EXCHANGE URLS
# ============================================================

NSE_HOME = "https://www.nseindia.com/"

NSE_EQUITY_LIST = (
    "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
)

NSE_SHAREHOLDING_API = (
    "https://www.nseindia.com/api/corporate-share-holdings-master"
)

BSE_SHAREHOLDING_API = (
    "https://api.bseindia.com/BseIndiaAPI/api/Corp_Shareholding_ng/w"
)


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

log = logging.getLogger("SHARE-SANKET-ACE")


# ============================================================
# HTTP SESSION
# ============================================================

def create_session():

    session = requests.Session()

    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1,
        status_forcelist=[
            429,
            500,
            502,
            503,
            504,
        ],
        allowed_methods=["GET"],
    )

    adapter = HTTPAdapter(
        max_retries=retry,
        pool_connections=10,
        pool_maxsize=10,
    )

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/131.0.0.0 "
            "Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "keep-alive",
    })

    return session


SESSION = create_session()


def initialize_nse_session():

    try:
        SESSION.get(
            NSE_HOME,
            timeout=20,
        )

        log.info("NSE session initialized.")

    except requests.RequestException as exc:
        log.warning(
            "NSE homepage initialization failed: %s",
            exc,
        )


# ============================================================
# JSON HELPERS
# ============================================================

def load_json(path, default):

    try:

        if path.exists():

            with path.open(
                "r",
                encoding="utf-8",
            ) as file:

                result = json.load(file)

                if isinstance(result, type(default)):
                    return result

    except Exception as exc:

        log.warning(
            "Could not read %s: %s",
            path.name,
            exc,
        )

    return default


def save_json(path, data):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    fd, temporary = tempfile.mkstemp(
        prefix=path.stem,
        suffix=".tmp",
        dir=str(path.parent),
    )

    try:

        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
        ) as file:

            json.dump(
                data,
                file,
                ensure_ascii=False,
                indent=2,
            )

        os.replace(
            temporary,
            path,
        )

    except Exception:

        try:
            os.unlink(temporary)
        except OSError:
            pass

        raise


# ============================================================
# CONFIGURATION
# ============================================================

def load_config():

    if not CONFIG_FILE.exists():

        raise FileNotFoundError(
            f"Configuration missing: {CONFIG_FILE}"
        )

    with CONFIG_FILE.open(
        "r",
        encoding="utf-8",
    ) as file:

        config = yaml.safe_load(file)

    if not isinstance(config, dict):

        raise ValueError(
            "Invalid ACE configuration."
        )

    investors = config.get("investors", [])

    if not investors:

        raise ValueError(
            "No ACE investors configured."
        )

    return config


# ============================================================
# NORMALIZATION
# ============================================================

def normalize_text(value):

    if value is None:
        return ""

    value = str(value).strip().lower()

    value = re.sub(
        r"[^a-z0-9]+",
        " ",
        value,
    )

    return " ".join(value.split())


def normalize_key(value):

    return re.sub(
        r"[^a-z0-9]",
        "",
        str(value).lower(),
    )


def parse_number(value):

    if value is None:
        return None

    if isinstance(value, (int, float)):
        return float(value)

    value = str(value).strip()

    if not value:
        return None

    value = (
        value
        .replace(",", "")
        .replace("%", "")
        .replace("₹", "")
        .strip()
    )

    if value.upper() in {
        "-",
        "--",
        "NA",
        "N/A",
        "NULL",
        "NONE",
    }:
        return None

    try:

        return float(value)

    except (ValueError, TypeError):

        return None


def find_value(record, names):

    if not isinstance(record, dict):
        return None

    normalized = {
        normalize_key(key): value
        for key, value in record.items()
    }

    for name in names:

        key = normalize_key(name)

        if key in normalized:

            return normalized[key]

    return None


# ============================================================
# INVESTOR IDENTIFICATION
# ============================================================

def build_investor_lookup(config):

    lookup = {}

    for investor in config.get("investors", []):

        investor_id = investor.get("id")

        investor_name = investor.get("name")

        if not investor_id or not investor_name:
            continue

        names = [investor_name]

        names.extend(
            investor.get("aliases", []) or []
        )

        for name in names:

            normalized = normalize_text(name)

            if not normalized:
                continue

            lookup[normalized] = {
                "investor_id": investor_id,
                "investor_name": investor_name,
                "matched_name": name,
            }

    return lookup


def identify_investor(name, lookup):

    normalized = normalize_text(name)

    if not normalized:
        return None

    # Exact matching only.
    # No fuzzy matching or guessed identities.

    return lookup.get(normalized)


# ============================================================
# HTTP REQUESTS
# ============================================================

def request_json(
    url,
    params=None,
    referer=None,
    timeout=30,
):

    headers = {}

    if referer:
        headers["Referer"] = referer

    response = SESSION.get(
        url,
        params=params,
        headers=headers,
        timeout=timeout,
    )

    response.raise_for_status()

    return response.json()


# ============================================================
# NSE COMPANY DISCOVERY
# ============================================================

def discover_nse_companies():

    log.info(
        "Downloading NSE official equity list."
    )

    response = SESSION.get(
        NSE_EQUITY_LIST,
        headers={
            "Referer": NSE_HOME,
        },
        timeout=40,
    )

    response.raise_for_status()

    content = response.content.decode(
        "utf-8-sig",
        errors="replace",
    )

    reader = csv.DictReader(
        io.StringIO(content)
    )

    companies = []

    for row in reader:

        normalized = {
            normalize_key(key): value
            for key, value in row.items()
            if key
        }

        symbol = (
            normalized.get("symbol")
            or ""
        ).strip()

        name = (
            normalized.get("nameofcompany")
            or normalized.get("companyname")
            or ""
        ).strip()

        isin = (
            normalized.get("isinnumber")
            or normalized.get("isin")
            or ""
        ).strip()

        if not symbol:
            continue

        companies.append({
            "exchange": "NSE",
            "symbol": symbol,
            "name": name,
            "isin": isin,
            "scrip_code": "",
        })

    if not companies:

        raise RuntimeError(
            "NSE equity list returned zero companies."
        )

    log.info(
        "NSE companies discovered: %s",
        len(companies),
    )

    return companies


# ============================================================
# COMPANY UNIVERSE
# ============================================================

def get_company_universe(config):

    companies = []
    seen = set()

    def add_company(company):

        if not isinstance(company, dict):
            return

        exchange = str(
            company.get("exchange", "")
        ).strip().upper()

        symbol = str(
            company.get("symbol", "")
        ).strip()

        isin = str(
            company.get("isin", "")
        ).strip()

        scrip_code = str(
            company.get("scrip_code", "")
        ).strip()

        name = str(
            company.get("name", "")
        ).strip()

        if exchange == "NSE" and not symbol:
            return

        if exchange == "BSE" and not scrip_code:
            return

        if exchange not in {"NSE", "BSE"}:
            return

        key = (
            exchange,
            symbol,
            scrip_code,
            isin,
        )

        if key in seen:
            return

        seen.add(key)

        companies.append({
            "exchange": exchange,
            "symbol": symbol,
            "scrip_code": scrip_code,
            "isin": isin,
            "name": name,
        })

    # Configured companies.

    for company in config.get("companies", []) or []:
        add_company(company)

    exchanges = config.get(
        "sources", {}
    ).get(
        "exchanges", []
    )

    exchanges = [
        str(item).upper()
        for item in exchanges
    ]

    # Discover NSE companies.

    if "NSE" in exchanges:

        try:

            discovered = discover_nse_companies()

            for company in discovered:
                add_company(company)

        except Exception as exc:

            log.error(
                "NSE company discovery failed: %s",
                exc,
            )

            # Use previous saved universe if available.

            previous = load_json(
                UNIVERSE_FILE,
                {},
            )

            if isinstance(previous, dict):

                for company in previous.get(
                    "companies",
                    [],
                ):

                    add_company(company)

    if not companies:

        raise RuntimeError(
            "No companies available for scanning."
        )

    save_json(
        UNIVERSE_FILE,
        {
            "updated_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "total_companies": len(companies),
            "companies": companies,
        },
    )

    log.info(
        "Total company universe: %s",
        len(companies),
    )

    return companies


# ============================================================
# API RESPONSE EXTRACTION
# ============================================================

SHAREHOLDER_FIELDS = [
    "shareholderName",
    "nameOfShareholder",
    "shareholder",
    "investorName",
    "nameOfInvestor",
    "holderName",
    "name",
]

SHARE_FIELDS = [
    "noOfShares",
    "numberOfShares",
    "sharesHeld",
    "shares",
    "totalShares",
    "quantity",
    "holding",
]

PERCENTAGE_FIELDS = [
    "shareholdingPercentage",
    "holdingPercentage",
    "percentage",
    "percent",
    "holdingPercent",
]

QUARTER_FIELDS = [
    "quarter",
    "quarterEnded",
    "period",
    "periodEnded",
    "reportingPeriod",
]

DATE_FIELDS = [
    "filingDate",
    "submissionDate",
    "dateOfFiling",
    "date",
]


def extract_records(payload):

    records = []

    relevant = {
        normalize_key(item)
        for item in (
            SHAREHOLDER_FIELDS
            + SHARE_FIELDS
            + PERCENTAGE_FIELDS
        )
    }

    def walk(value):

        if isinstance(value, list):

            for item in value:
                walk(item)

        elif isinstance(value, dict):

            keys = {
                normalize_key(key)
                for key in value.keys()
            }

            if keys.intersection(relevant):
                records.append(value)

            for child in value.values():

                if isinstance(child, (dict, list)):
                    walk(child)

    walk(payload)

    return records


# ============================================================
# HOLDING EXTRACTION
# ============================================================

def extract_holding(
    raw,
    company,
    investor_lookup,
    source_url,
):

    shareholder = find_value(
        raw,
        SHAREHOLDER_FIELDS,
    )

    if shareholder is None:
        return None

    identity = identify_investor(
        shareholder,
        investor_lookup,
    )

    if identity is None:
        return None

    shares = parse_number(
        find_value(
            raw,
            SHARE_FIELDS,
        )
    )

    percentage = parse_number(
        find_value(
            raw,
            PERCENTAGE_FIELDS,
        )
    )

    quarter = find_value(
        raw,
        QUARTER_FIELDS,
    )

    filing_date = find_value(
        raw,
        DATE_FIELDS,
    )

    if quarter is not None:
        quarter = str(quarter).strip()

    if filing_date is not None:
        filing_date = str(filing_date).strip()

    return {
        "exchange": company["exchange"],
        "symbol": company.get("symbol"),
        "company": company.get("name"),
        "isin": company.get("isin"),
        "scrip_code": company.get("scrip_code"),
        "investor_id": identity["investor_id"],
        "shareholder": identity["investor_name"],
        "matched_name": identity["matched_name"],
        "identity_status": "verified_exact_match",
        "quarter": quarter or filing_date or "unknown",
        "filing_date": filing_date,
        "shares": shares,
        "percentage": percentage,
        "source": company["exchange"],
        "source_url": source_url,
        "observed_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }


# ============================================================
# NSE SCANNER
# ============================================================

def scan_nse_company(
    company,
    config,
    investor_lookup,
):

    settings = config.get(
        "sources", {}
    ).get(
        "nse", {}
    )

    if not settings.get("enabled", True):

        return [], {
            "status": "disabled",
        }

    url = settings.get(
        "shareholding_url",
        NSE_SHAREHOLDING_API,
    )

    symbol = company.get("symbol")

    if not symbol:

        return [], {
            "status": "skipped",
            "reason": "Missing NSE symbol",
        }

    try:

        payload = request_json(
            url,
            params={
                "index": "equities",
                "symbol": symbol,
            },
            referer=NSE_HOME,
        )

        raw_records = extract_records(payload)

        holdings = []

        for raw in raw_records:

            record = extract_holding(
                raw,
                company,
                investor_lookup,
                url,
            )

            if record:
                holdings.append(record)

        return holdings, {
            "status": "success",
            "symbol": symbol,
            "records_received": len(raw_records),
            "ace_records": len(holdings),
        }

    except Exception as exc:

        log.warning(
            "NSE error for %s: %s",
            symbol,
            exc,
        )

        return [], {
            "status": "error",
            "symbol": symbol,
            "error": str(exc),
        }


# ============================================================
# BSE SCANNER
# ============================================================

def scan_bse_company(
    company,
    config,
    investor_lookup,
):

    settings = config.get(
        "sources", {}
    ).get(
        "bse", {}
    )

    if not settings.get("enabled", True):

        return [], {
            "status": "disabled",
        }

    url = settings.get(
        "shareholding_url",
        BSE_SHAREHOLDING_API,
    )

    scrip_code = company.get("scrip_code")

    if not scrip_code:

        return [], {
            "status": "skipped",
            "reason": "BSE scrip code not configured",
        }

    try:

        payload = request_json(
            url,
            params={
                "scripcode": scrip_code,
                "flag": "1",
            },
            referer="https://www.bseindia.com/",
        )

        raw_records = extract_records(payload)

        holdings = []

        for raw in raw_records:

            record = extract_holding(
                raw,
                company,
                investor_lookup,
                url,
            )

            if record:
                holdings.append(record)

        return holdings, {
            "status": "success",
            "scrip_code": scrip_code,
            "records_received": len(raw_records),
            "ace_records": len(holdings),
        }

    except Exception as exc:

        log.warning(
            "BSE error for %s: %s",
            scrip_code,
            exc,
        )

        return [], {
            "status": "error",
            "scrip_code": scrip_code,
            "error": str(exc),
        }


# ============================================================
# RECORD KEYS
# ============================================================

def holding_key(record):

    return "|".join([
        str(record.get("exchange") or ""),
        str(record.get("symbol") or ""),
        str(record.get("scrip_code") or ""),
        str(record.get("isin") or ""),
        str(record.get("investor_id") or ""),
        str(record.get("quarter") or ""),
    ])


def company_investor_key(record):

    return "|".join([
        str(record.get("isin") or ""),
        str(record.get("symbol") or ""),
        str(record.get("scrip_code") or ""),
        str(record.get("investor_id") or ""),
    ])


def merge_holdings(old_records, new_records):

    merged = {}

    for record in old_records:

        if isinstance(record, dict):

            merged[holding_key(record)] = record

    for record in new_records:

        if isinstance(record, dict):

            merged[holding_key(record)] = record

    return list(merged.values())


# ============================================================
# PERIOD ORDERING
# ============================================================

def period_rank(record):

    value = str(
        record.get("filing_date")
        or record.get("quarter")
        or ""
    )

    numbers = re.findall(
        r"\d+",
        value,
    )

    if len(numbers) >= 3:

        try:

            year = int(numbers[0])
            month = int(numbers[1])
            day = int(numbers[2])

            if year < 100:
                year += 2000

            return year * 10000 + month * 100 + day

        except ValueError:
            pass

    if len(numbers) >= 2:

        try:

            year = int(numbers[0])
            month = int(numbers[1])

            if year < 100:
                year += 2000

            return year * 100 + month

        except ValueError:
            pass

    return value


# ============================================================
# EVENT CREATION
# ============================================================

def create_event(
    event_type,
    current,
    previous=None,
    description="",
):

    return {
        "event_id": (
            event_type
            + "|"
            + holding_key(current)
        ),
        "event_type": event_type,
        "exchange": current.get("exchange"),
        "symbol": current.get("symbol"),
        "company": current.get("company"),
        "isin": current.get("isin"),
        "investor_id": current.get("investor_id"),
        "investor": current.get("shareholder"),
        "quarter": current.get("quarter"),
        "filing_date": current.get("filing_date"),
        "previous_shares": (
            previous.get("shares")
            if previous else None
        ),
        "current_shares": current.get("shares"),
        "previous_percentage": (
            previous.get("percentage")
            if previous else None
        ),
        "current_percentage": current.get("percentage"),
        "description": description,
        "source_url": current.get("source_url"),
        "detected_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }


# ============================================================
# EVENT DETECTION
# ============================================================

def detect_events(
    new_records,
    old_records,
    config,
):

    settings = config.get(
        "settings", {}
    )

    events = load_json(
        EVENTS_FILE,
        [],
    )

    if not isinstance(events, list):
        events = []

    known_ids = {
        event.get("event_id")
        for event in events
        if isinstance(event, dict)
    }

    old_by_key = {}

    latest = {}

    for record in old_records:

        if not isinstance(record, dict):
            continue

        old_by_key[holding_key(record)] = record

        key = company_investor_key(record)

        existing = latest.get(key)

        if (
            existing is None
            or period_rank(record) > period_rank(existing)
        ):

            latest[key] = record

    for current in new_records:

        if not isinstance(current, dict):
            continue

        key = holding_key(current)

        previous_same = old_by_key.get(key)

        previous = latest.get(
            company_investor_key(current)
        )

        current_shares = current.get("shares")

        if current_shares is None:
            continue

        current_shares = float(current_shares)

        if previous_same:

            old_shares = previous_same.get("shares")

            if old_shares is None:
                continue

            old_shares = float(old_shares)

            if old_shares == current_shares:
                continue

            if (
                current_shares == 0
                and old_shares > 0
                and settings.get("track_confirmed_exits", True)
            ):

                event_type = "confirmed_exit"

                description = (
                    "Filing explicitly reports zero shares."
                )

            elif (
                current_shares > old_shares
                and settings.get("track_increases", True)
            ):

                event_type = "holding_increased"

                description = "Reported holding increased."

            elif (
                current_shares < old_shares
                and settings.get("track_decreases", True)
            ):

                event_type = "holding_decreased"

                description = "Reported holding decreased."

            else:
                continue

        elif previous is None:

            event_type = "first_observed"

            description = (
                "First observed holding. "
                "This does not establish a fresh purchase."
            )

        else:

            old_shares = previous.get("shares")

            if old_shares is None:
                continue

            old_shares = float(old_shares)

            if (
                old_shares == 0
                and current_shares > 0
                and settings.get("track_new_entries", True)
            ):

                event_type = "new_entry"

                description = (
                    "Holding increased from an explicitly "
                    "reported zero."
                )

            elif (
                old_shares > 0
                and current_shares == 0
                and settings.get("track_confirmed_exits", True)
            ):

                event_type = "confirmed_exit"

                description = (
                    "Filing explicitly reports zero shares."
                )

            elif (
                current_shares > old_shares
                and settings.get("track_increases", True)
            ):

                event_type = "holding_increased"

                description = "Reported holding increased."

            elif (
                current_shares < old_shares
                and settings.get("track_decreases", True)
            ):

                event_type = "holding_decreased"

                description = "Reported holding decreased."

            else:
                continue

        event = create_event(
            event_type,
            current,
            previous_same or previous,
            description,
        )

        if event["event_id"] not in known_ids:

            events.append(event)

            known_ids.add(
                event["event_id"]
            )

    return events


# ============================================================
# MULTIPLE ACE INVESTORS
# ============================================================

def build_multiple_investor_report(records):

    grouped = {}

    for record in records:

        company_key = (
            record.get("isin")
            or record.get("symbol")
            or record.get("scrip_code")
        )

        if not company_key:
            continue

        if company_key not in grouped:

            grouped[company_key] = {
                "isin": record.get("isin"),
                "symbol": record.get("symbol"),
                "company": record.get("company"),
                "investors": {},
            }

        investor_id = record.get("investor_id")

        if investor_id:

            grouped[company_key]["investors"][investor_id] = {
                "investor": record.get("shareholder"),
                "shares": record.get("shares"),
                "percentage": record.get("percentage"),
                "quarter": record.get("quarter"),
            }

    results = []

    for company in grouped.values():

        investors = company["investors"]

        if len(investors) >= 2:

            company["investor_count"] = len(investors)

            company["investors"] = list(
                investors.values()
            )

            results.append(company)

    return results


# ============================================================
# BATCH ROTATION
# ============================================================

def get_scan_batch(
    companies,
    config,
    state,
):

    batch_size = int(
        config.get(
            "settings", {}
        ).get(
            "batch_size",
            80,
        )
    )

    batch_size = max(
        1,
        min(batch_size, 500),
    )

    if len(companies) <= batch_size:

        return companies, 0

    cursor = int(
        state.get("cursor", 0)
    )

    if cursor < 0 or cursor >= len(companies):
        cursor = 0

    batch = companies[
        cursor:cursor + batch_size
    ]

    next_cursor = cursor + batch_size

    if next_cursor >= len(companies):
        next_cursor = 0

    return batch, next_cursor


# ============================================================
# MAIN SCANNER
# ============================================================

def main():

    started = datetime.now(timezone.utc)

    log.info("=" * 60)
    log.info("SHARE SANKET ACE INVESTOR SCANNER")
    log.info("=" * 60)

    config = load_config()

    investor_lookup = build_investor_lookup(
        config
    )

    log.info(
        "Investor identities loaded: %s",
        len(investor_lookup),
    )

    initialize_nse_session()

    old_holdings = load_json(
        HOLDINGS_FILE,
        [],
    )

    old_events = load_json(
        EVENTS_FILE,
        [],
    )

    state = load_json(
        STATE_FILE,
        {},
    )

    if not isinstance(old_holdings, list):
        old_holdings = []

    if not isinstance(old_events, list):
        old_events = []

    if not isinstance(state, dict):
        state = {}

    companies = get_company_universe(
        config
    )

    batch, next_cursor = get_scan_batch(
        companies,
        config,
        state,
    )

    log.info(
        "Scanning %s companies from universe of %s.",
        len(batch),
        len(companies),
    )

    new_records = []

    status = {
        "started_at": started.isoformat(),
        "universe_size": len(companies),
        "batch_size": len(batch),
        "sources": {
            "NSE": {
                "scanned": 0,
                "success": 0,
                "errors": 0,
                "ace_records": 0,
            },
            "BSE": {
                "scanned": 0,
                "success": 0,
                "errors": 0,
                "ace_records": 0,
            },
        },
        "company_results": [],
    }

    delay = float(
        config.get(
            "settings", {}
        ).get(
            "request_delay_seconds",
            1,
        )
    )

    delay = max(0, delay)

    for index, company in enumerate(
        batch,
        start=1,
    ):

        exchange = company["exchange"]

        log.info(
            "[%s/%s] %s %s",
            index,
            len(batch),
            exchange,
            company.get("symbol")
            or company.get("scrip_code"),
        )

        if exchange == "NSE":

            records, result = scan_nse_company(
                company,
                config,
                investor_lookup,
            )

        elif exchange == "BSE":

            records, result = scan_bse_company(
                company,
                config,
                investor_lookup,
            )

        else:
            continue

        counters = status["sources"][exchange]

        counters["scanned"] += 1

        if result.get("status") == "success":

            counters["success"] += 1

        elif result.get("status") == "error":

            counters["errors"] += 1

        counters["ace_records"] += len(records)

        status["company_results"].append({
            "exchange": exchange,
            "symbol": company.get("symbol"),
            "scrip_code": company.get("scrip_code"),
            "company": company.get("name"),
            **result,
        })

        new_records.extend(records)

        if delay:
            time.sleep(delay)

    # Merge old and new holdings.

    merged_holdings = merge_holdings(
        old_holdings,
        new_records,
    )

    # Detect events.

    events = detect_events(
        new_records,
        old_holdings,
        config,
    )

    # Multiple ACE investor companies.

    multiple = build_multiple_investor_report(
        merged_holdings
    )

    finished = datetime.now(timezone.utc)

    status.update({
        "finished_at": finished.isoformat(),
        "duration_seconds": round(
            (finished - started).total_seconds(),
            2,
        ),
        "new_records_this_run": len(new_records),
        "total_stored_records": len(merged_holdings),
        "total_events": len(events),
        "multiple_ace_investor_companies": len(multiple),
    })

    # Save holdings.

    save_json(
        HOLDINGS_FILE,
        merged_holdings,
    )

    # Save events.

    save_json(
        EVENTS_FILE,
        events,
    )

    # Save filings report.

    save_json(
        FILINGS_FILE,
        {
            "updated_at": finished.isoformat(),
            "total_records": len(merged_holdings),
            "records": merged_holdings,
            "multiple_ace_investor_companies": multiple,
        },
    )

    # Save scanner state.

    state.update({
        "last_run": finished.isoformat(),
        "cursor": next_cursor,
        "universe_size": len(companies),
        "batch_size": len(batch),
        "total_holdings": len(merged_holdings),
        "total_events": len(events),
    })

    save_json(
        STATE_FILE,
        state,
    )

    # Save source status.

    save_json(
        STATUS_FILE,
        status,
    )

    # Summary.

    log.info("=" * 60)
    log.info("ACE SCAN FINISHED")
    log.info("Companies in universe: %s", len(companies))
    log.info("Companies scanned: %s", len(batch))
    log.info("New ACE records: %s", len(new_records))
    log.info("Total holdings: %s", len(merged_holdings))
    log.info("Total events: %s", len(events))
    log.info("Multiple ACE companies: %s", len(multiple))
    log.info("Next cursor: %s", next_cursor)
    log.info("=" * 60)

    total_scanned = sum(
        item["scanned"]
        for item in status["sources"].values()
    )

    total_success = sum(
        item["success"]
        for item in status["sources"].values()
    )

    if total_scanned > 0 and total_success == 0:

        raise RuntimeError(
            "All exchange API requests failed. "
            "Check source-status.json."
        )

    return 0


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":

    try:

        sys.exit(main())

    except KeyboardInterrupt:

        log.warning("Scanner interrupted.")

        sys.exit(130)

    except Exception:

        log.exception(
            "ACE INVESTOR SCANNER FAILED"
        )

        sys.exit(1)