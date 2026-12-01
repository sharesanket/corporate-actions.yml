#!/usr/bin/env python3
"""
Share Sanket - ACE Investor Scanner

Sources:
- NSE official equity list
- NSE corporate shareholding API
- BSE corporate shareholding API

Important:
- A missing investor in a filing is NOT treated as an exit.
- An exit is recorded only when an explicit zero holding is found.
- First observation is not automatically treated as a fresh purchase.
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
from urllib.parse import urljoin

import requests
import yaml

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ============================================================
# PATHS AND SETTINGS
# ============================================================

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = Path(__file__).resolve().parent

CONFIG_FILE = SCRIPT_DIR / "ace_investors.config"
DATA_DIR = ROOT / "data" / "ace-investors"

HOLDINGS_FILE = DATA_DIR / "holdings.json"
EVENTS_FILE = DATA_DIR / "events.json"
FILINGS_FILE = DATA_DIR / "filings.json"
STATE_FILE = DATA_DIR / "state.json"
STATUS_FILE = DATA_DIR / "source-status.json"
UNIVERSE_FILE = DATA_DIR / "company-universe.json"

NSE_EQUITY_LIST = (
    "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
)

DEFAULT_NSE_API = (
    "https://www.nseindia.com/api/corporate-share-holdings-master"
)

DEFAULT_BSE_API = (
    "https://api.bseindia.com/BseIndiaAPI/api/Corp_Shareholding_ng/w"
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
)

IST = timezone.utc

DATA_DIR.mkdir(parents=True, exist_ok=True)


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

log = logging.getLogger("ACE-SCANNER")


# ============================================================
# JSON HELPERS
# ============================================================

def load_json(path, default):
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as file:
                data = json.load(file)

            if isinstance(data, type(default)):
                return data

    except Exception as exc:
        log.warning("Could not read %s: %s", path.name, exc)

    return default


def atomic_json_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, temporary = tempfile.mkstemp(
        prefix=path.stem,
        suffix=".tmp",
        dir=str(path.parent),
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(
                data,
                file,
                ensure_ascii=False,
                indent=2,
            )

        os.replace(temporary, path)

    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass

        raise


def load_config():
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(
            f"Configuration not found: {CONFIG_FILE}"
        )

    with CONFIG_FILE.open("r", encoding="utf-8") as file:
        config = yaml.safe_load(file)

    if not isinstance(config, dict):
        raise ValueError("Invalid configuration file.")

    if not config.get("investors"):
        raise ValueError("No ACE investors configured.")

    return config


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
        status_forcelist=[429, 500, 502, 503, 504],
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
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "keep-alive",
    })

    return session


SESSION = create_session()


def request_json(url, params=None, referer=None, timeout=30):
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
# TEXT AND NUMBER NORMALIZATION
# ============================================================

def normalize_text(value):
    if value is None:
        return ""

    value = str(value).strip().lower()

    value = re.sub(r"[^a-z0-9]+", " ", value)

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

    text_value = str(value).strip()

    if not text_value:
        return None

    text_value = (
        text_value
        .replace(",", "")
        .replace("%", "")
        .replace("₹", "")
        .strip()
    )

    if text_value in {"-", "--", "NA", "N/A", "null"}:
        return None

    try:
        return float(text_value)

    except (ValueError, TypeError):
        return None


def find_value(record, possible_names):
    if not isinstance(record, dict):
        return None

    normalized = {
        normalize_key(key): value
        for key, value in record.items()
    }

    for name in possible_names:
        key = normalize_key(name)

        if key in normalized:
            return normalized[key]

    return None


# ============================================================
# INVESTOR IDENTITY
# ============================================================

def build_investor_lookup(config):
    lookup = {}

    for investor in config.get("investors", []):
        investor_id = investor.get("id")

        if not investor_id:
            continue

        names = [investor.get("name", "")]

        names.extend(investor.get("aliases", []) or [])

        for name in names:
            normalized = normalize_text(name)

            if normalized:
                lookup[normalized] = {
                    "investor_id": investor_id,
                    "investor_name": investor.get("name", name),
                    "matched_name": name,
                }

    return lookup


def identify_investor(name, lookup):
    normalized = normalize_text(name)

    if not normalized:
        return None

    # Exact identity matching only.
    return lookup.get(normalized)


# ============================================================
# NSE COMPANY DISCOVERY
# ============================================================

def discover_nse_companies():
    log.info("Downloading official NSE equity list.")

    response = SESSION.get(
        NSE_EQUITY_LIST,
        timeout=40,
        headers={
            "Referer": "https://www.nseindia.com/",
        },
    )

    response.raise_for_status()

    content = response.content.decode(
        "utf-8-sig",
        errors="replace",
    )

    reader = csv.DictReader(io.StringIO(content))

    companies = []

    for row in reader:
        symbol = (
            row.get("SYMBOL")
            or row.get("Symbol")
            or ""
        ).strip()

        name = (
            row.get("NAME OF COMPANY")
            or row.get("NAME_OF_COMPANY")
            or row.get("Company Name")
            or ""
        ).strip()

        isin = (
            row.get(" ISIN NUMBER")
            or row.get("ISIN NUMBER")
            or row.get("ISIN")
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
            "NSE equity list downloaded but no companies were found."
        )

    log.info(
        "NSE company discovery completed: %s companies.",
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
        ).upper().strip()

        symbol = str(
            company.get("symbol", "")
        ).strip()

        scrip_code = str(
            company.get("scrip_code", "")
        ).strip()

        isin = str(
            company.get("isin", "")
        ).strip()

        name = str(
            company.get("name", "")
        ).strip()

        if exchange == "NSE" and not symbol:
            return

        if exchange == "BSE" and not scrip_code:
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

    # Manually configured companies.
    for company in config.get("companies", []) or []:
        add_company(company)

    exchanges = config.get("sources", {}).get(
        "exchanges", []
    )

    exchanges = [
        str(exchange).upper()
        for exchange in exchanges
    ]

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

    # BSE scrip codes must come from configuration.
    # We do not guess BSE codes from NSE symbols.

    if not companies:
        raise RuntimeError(
            "No companies available for scanning."
        )

    atomic_json_write(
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
# GENERIC RESPONSE EXTRACTION
# ============================================================

def extract_records(payload):
    """
    Extract dictionary records from common API response formats.
    """

    records = []

    def walk(value):
        if isinstance(value, list):
            for item in value:
                walk(item)

        elif isinstance(value, dict):
            # A dictionary containing holding-related fields
            # is treated as a possible holding record.
            keys = {
                normalize_key(key)
                for key in value.keys()
            }

            relevant = {
                "shareholdername",
                "nameofshareholder",
                "shareholder",
                "investorname",
                "nameofinvestor",
                "noofshares",
                "numberofshares",
                "sharesheld",
                "shareholding",
                "shareholdingpercentage",
                "percentage",
                "holdingpercentage",
            }

            if keys.intersection(relevant):
                records.append(value)

            for child in value.values():
                if isinstance(child, (dict, list)):
                    walk(child)

    walk(payload)

    return records


# ============================================================
# HOLDING FIELD EXTRACTION
# ============================================================

SHAREHOLDER_FIELDS = [
    "shareholderName",
    "nameOfShareholder",
    "shareholder",
    "investorName",
    "nameOfInvestor",
    "name",
    "holderName",
    "promoterName",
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
    "shareholding",
    "holdingPercent",
]

QUARTER_FIELDS = [
    "quarter",
    "quarterEnded",
    "period",
    "periodEnded",
    "date",
    "filingDate",
]

FILING_DATE_FIELDS = [
    "filingDate",
    "submissionDate",
    "dateOfFiling",
    "date",
]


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

    # Only exact verified investor identity matches.
    if not identity:
        return None

    shares = parse_number(
        find_value(raw, SHARE_FIELDS)
    )

    percentage = parse_number(
        find_value(raw, PERCENTAGE_FIELDS)
    )

    quarter = find_value(
        raw,
        QUARTER_FIELDS,
    )

    filing_date = find_value(
        raw,
        FILING_DATE_FIELDS,
    )

    if quarter is not None:
        quarter = str(quarter).strip()

    if filing_date is not None:
        filing_date = str(filing_date).strip()

    return {
        "exchange": company.get("exchange"),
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
        "source_url": source_url,
        "source": company.get("exchange"),
        "observed_at": datetime.now(
            timezone.utc
        ).isoformat(),
    }


# ============================================================
# NSE SCANNER
# ============================================================

def scan_nse_company(company, config, investor_lookup):
    nse_config = (
        config.get("sources", {})
        .get("nse", {})
    )

    if not nse_config.get("enabled", True):
        return [], {
            "status": "disabled",
        }

    api_url = nse_config.get(
        "shareholding_url",
        DEFAULT_NSE_API,
    )

    symbol = company.get("symbol")

    if not symbol:
        return [], {
            "status": "skipped",
            "reason": "Missing NSE symbol",
        }

    params = {
        "index": "equities",
        "symbol": symbol,
    }

    try:
        payload = request_json(
            api_url,
            params=params,
            referer=(
                "https://www.nseindia.com/"
                "companies-listing/"
                "corporate-filings-shareholding-pattern"
            ),
        )

        raw_records = extract_records(payload)

        holdings = []

        for raw in raw_records:
            record = extract_holding(
                raw,
                company,
                investor_lookup,
                api_url,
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
        return [], {
            "status": "error",
            "symbol": symbol,
            "error": str(exc),
        }


# ============================================================
# BSE SCANNER
# ============================================================

def scan_bse_company(company