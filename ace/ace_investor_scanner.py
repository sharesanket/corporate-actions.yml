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
import calendar
import xml.etree.ElementTree as ET

from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup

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

BSE_SCRIP_LIST_API = (
    "https://api.bseindia.com/BseIndiaAPI/api/ListofScripData/w"
)

BSE_SCRIP_LIST_NEW_API = (
    "https://api.bseindia.com/BseIndiaAPI/api/ListofScripData_new/w"
)

BSE_FILING_BASE = "https://www.bseindia.com"

BSE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 11.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/155.0.0.0 Safari/537.36"
)

BSE_API_HEADERS = {
    "User-Agent": BSE_USER_AGENT,
    "Referer": "https://www.bseindia.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

BSE_DISCOVERY_HEADERS = {
    **BSE_API_HEADERS,
    "Origin": "https://www.bseindia.com",
}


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
    headers=None,
):

    request_headers = dict(headers or {})

    if referer:
        request_headers["Referer"] = referer

    response = SESSION.get(
        url,
        params=params,
        headers=request_headers or None,
        timeout=timeout,
    )

    response.raise_for_status()

    return response.json()


def request_bytes(
    url,
    referer=None,
    timeout=60,
    headers=None,
):

    request_headers = dict(headers or {})

    if referer:
        request_headers["Referer"] = referer

    response = SESSION.get(
        url,
        headers=request_headers or None,
        timeout=timeout,
    )

    response.raise_for_status()

    if not response.content:
        raise ValueError("Exchange filing download was empty.")

    return response.content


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


def _rows_from_exchange_payload(payload):

    if isinstance(payload, list):
        return payload

    if not isinstance(payload, dict):
        return []

    for key in ("Table", "table", "data", "Data", "scrips", "Scrips"):

        value = payload.get(key)

        if isinstance(value, list):
            return value

    return []


def discover_bse_companies():

    params = {
        "Group": "",
        "Scripcode": "",
        "industry": "",
        "segment": "Equity",
        "status": "Active",
        "scripName": "",
    }

    errors = []

    for url in (
        BSE_SCRIP_LIST_NEW_API,
        BSE_SCRIP_LIST_API,
    ):

        try:

            payload = request_json(
                url,
                params=params,
                referer="https://www.bseindia.com/",
                headers=BSE_DISCOVERY_HEADERS,
                timeout=40,
            )

            rows = _rows_from_exchange_payload(payload)
            companies = []

            for row in rows:

                if not isinstance(row, dict):
                    continue

                normalized = {
                    normalize_key(key): value
                    for key, value in row.items()
                    if key
                }

                status = str(
                    normalized.get("status") or "active"
                ).strip().lower()

                segment = str(
                    normalized.get("segment") or "equity"
                ).strip().lower()

                if status not in {"active", "a"}:
                    continue

                if segment not in {"equity", "eq"}:
                    continue

                scrip_code = str(
                    normalized.get("scripcd")
                    or normalized.get("scripcode")
                    or normalized.get("fldscripcode")
                    or ""
                ).strip()

                if not scrip_code.isdigit():
                    continue

                symbol = str(
                    normalized.get("scripid")
                    or normalized.get("symbol")
                    or ""
                ).strip()

                isin = str(
                    normalized.get("isinnumber")
                    or normalized.get("isin")
                    or ""
                ).strip()

                name = str(
                    normalized.get("issuername")
                    or normalized.get("scripname")
                    or normalized.get("companyname")
                    or ""
                ).strip()

                companies.append({
                    "exchange": "BSE",
                    "symbol": symbol,
                    "scrip_code": scrip_code,
                    "isin": isin,
                    "name": name,
                })

            if not companies:
                raise RuntimeError(
                    "BSE equity list contained no valid active equity scrips."
                )

            log.info(
                "BSE active equity companies discovered: %s",
                len(companies),
            )

            return companies

        except Exception as exc:
            errors.append(f"{url}: {exc}")

    raise RuntimeError(
        "BSE company discovery failed. "
        + " | ".join(errors)
    )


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

    previous = load_json(
        UNIVERSE_FILE,
        {},
    )

    previous_companies = (
        previous.get("companies", [])
        if isinstance(previous, dict)
        else []
    )

    # Discover both exchange universes independently. A failure on one
    # exchange must not discard configured or cached companies from the other.

    for exchange, discover in (
        ("NSE", discover_nse_companies),
        ("BSE", discover_bse_companies),
    ):

        if exchange not in exchanges:
            continue

        try:

            for company in discover():
                add_company(company)

        except Exception as exc:

            log.error(
                "%s company discovery failed: %s",
                exchange,
                exc,
            )

            for company in previous_companies:

                if (
                    isinstance(company, dict)
                    and str(company.get("exchange", "")).upper() == exchange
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
    "NameOfTheShareholder",
    "NameOfShareholder",
    "shareholderName",
    "nameOfShareholder",
    "shareholder",
    "investorName",
    "nameOfInvestor",
    "holderName",
    "name",
]

SHARE_FIELDS = [
    "NumberOfShares",
    "noOfShares",
    "numberOfShares",
    "sharesHeld",
    "shares",
    "totalShares",
    "quantity",
    "holding",
]

PERCENTAGE_FIELDS = [
    "ShareholdingAsAPercentageOfTotalNumberOfShares",
    "ShareholdingPercentage",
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


def _local_name(tag):

    return str(tag).rsplit("}", 1)[-1].split(":")[-1]


def _context_key(value):

    value = str(value or "").strip()

    if value.startswith("D_"):
        value = value[2:]

    return value


def _is_pac_context(value):

    return bool(
        re.search(
            r"(?:^|_)PAC(?:_|$)",
            str(value or ""),
            re.IGNORECASE,
        )
    )


def _parse_date_value(value):

    if value is None:
        return None

    text = str(value).strip()

    if not text:
        return None

    text = re.sub(
        r"[T ]\d{1,2}:\d{2}(?::\d{2})?.*$",
        "",
        text,
    ).strip()

    for pattern in (
        "%Y-%m-%d",
        "%d-%b-%Y",
        "%d-%B-%Y",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d %b %Y",
        "%d %B %Y",
    ):

        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            pass

    for pattern in ("%B %Y", "%b %Y"):

        try:
            parsed = datetime.strptime(text, pattern).date()
            last_day = calendar.monthrange(
                parsed.year,
                parsed.month,
            )[1]
            return date(
                parsed.year,
                parsed.month,
                last_day,
            )
        except ValueError:
            pass

    return None


def _period_text(value):

    parsed = _parse_date_value(value)

    if parsed is not None:
        return parsed.isoformat()

    return str(value or "").strip()


def _taxonomy_date(taxonomy):

    match = re.search(
        r"(20\d{2}-\d{2}-\d{2})",
        str(taxonomy or ""),
    )

    if not match:
        return None

    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _percentage_scale(category_facts, taxonomy):

    promoter = category_facts.get("promoter")
    public = category_facts.get("public")

    values = [
        value
        for value in (promoter, public)
        if value is not None
    ]

    if values:
        total = sum(values)
    else:
        total = None

    if total is not None and total > 1000:
        return 0.01

    if total is not None and 0 < total < 2:
        return 100.0

    if total is None:
        version = _taxonomy_date(taxonomy)

        if version is not None and version >= date(2025, 10, 31):
            return 100.0

    return 1.0


def extract_xbrl_records(document, exchange):

    exchange = str(exchange or "").upper()
    fact_names = {
        normalize_key(name)
        for name in (
            ["NameOfTheShareholder", "NameOfShareholder"]
            + SHARE_FIELDS
            + PERCENTAGE_FIELDS
        )
    }

    contexts = {}
    facts = []
    taxonomy = ""

    if exchange == "NSE":

        try:
            root = ET.fromstring(document)
        except ET.ParseError as exc:
            raise ValueError(
                f"NSE detail was not valid XBRL/XML: {exc}"
            ) from exc

        text = (
            document.decode("utf-8", errors="replace")
            if isinstance(document, bytes)
            else str(document)
        )
        taxonomy_match = re.search(
            r"xmlns:in-bse-shp\s*=\s*[\"']([^\"']+)",
            text,
            re.IGNORECASE,
        )

        if taxonomy_match:
            taxonomy = taxonomy_match.group(1)

        for node in root.iter():

            local = _local_name(node.tag)

            if local == "context":

                context_id = node.attrib.get("id")

                if context_id:
                    contexts[_context_key(context_id)] = [
                        _local_name(member.text or "")
                        for member in node.iter()
                        if _local_name(member.tag) == "explicitMember"
                    ]

                continue

            if normalize_key(local) not in fact_names:
                continue

            context_ref = (
                node.attrib.get("contextRef")
                or node.attrib.get("contextref")
            )

            if not context_ref:
                continue

            value = "".join(node.itertext()).strip()

            if value:
                facts.append({
                    "concept": local,
                    "context": _context_key(context_ref),
                    "raw_context": context_ref,
                    "value": value,
                })

    elif exchange == "BSE":

        soup = BeautifulSoup(
            document,
            "html.parser",
        )

        root = soup.find("html")

        if root is not None:
            taxonomy = root.get("xmlns:in-bse-shp", "")

        for context in soup.find_all(
            lambda tag: tag.name
            and tag.name.lower().endswith(":context")
        ):

            context_id = context.get("id")

            if not context_id:
                continue

            contexts[_context_key(context_id)] = [
                _local_name(member.get_text(strip=True))
                for member in context.find_all(
                    lambda tag: tag.name
                    and tag.name.lower().endswith(":explicitmember")
                )
            ]

        for node in soup.find_all(
            lambda tag: tag.has_attr("name")
            and str(tag.get("name", "")).lower().startswith("in-bse-shp:")
        ):

            concept = str(node.get("name", "")).split(":")[-1]

            if normalize_key(concept) not in fact_names:
                continue

            context_ref = (
                node.get("contextref")
                or node.get("contextRef")
            )

            if not context_ref:
                continue

            value = node.get_text(
                separator="",
                strip=True,
            )

            if value:
                facts.append({
                    "concept": concept,
                    "context": _context_key(context_ref),
                    "raw_context": context_ref,
                    "value": value,
                })

    else:
        raise ValueError(f"Unsupported XBRL exchange: {exchange}")

    percent_concepts = {
        normalize_key(name)
        for name in PERCENTAGE_FIELDS
    }

    category_facts = {}

    for fact in facts:

        if normalize_key(fact["concept"]) not in percent_concepts:
            continue

        try:
            value = float(
                str(fact["value"])
                .replace(",", "")
                .replace("%", "")
            )
        except ValueError:
            continue

        members = contexts.get(fact["context"], [])

        if len(members) > 2:
            continue

        for member in members:

            member_key = normalize_key(member)

            if (
                "shareholdingofpromoterandpromotergroupmember"
                in member_key
                or member_key == "promoterandpromotergroupmember"
            ):
                category_facts.setdefault("promoter", value)

            elif (
                member_key in {
                    "publicshareholdingmember",
                    "publicshareholdermember",
                    "publicshareholdersmember",
                }
                or member_key.startswith("publicshareholding")
            ):
                category_facts.setdefault("public", value)

    scale = _percentage_scale(
        category_facts,
        taxonomy,
    )

    facts_by_context = {}

    for fact in facts:
        facts_by_context.setdefault(
            fact["context"],
            {},
        ).setdefault(
            normalize_key(fact["concept"]),
            fact["value"],
        )

    rows = []
    name_concepts = {
        normalize_key("NameOfTheShareholder"),
        normalize_key("NameOfShareholder"),
    }

    for fact in facts:

        if normalize_key(fact["concept"]) not in name_concepts:
            continue

        # The exchange repeats NameOfTheShareholder in its persons-acting-in-
        # concert table. Those names and share counts are not direct holdings.
        if _is_pac_context(fact.get("raw_context")):
            continue

        context_facts = facts_by_context.get(
            fact["context"],
            {},
        )

        shareholder = str(fact["value"]).strip()

        shares = None

        for field in SHARE_FIELDS:
            shares = parse_number(
                context_facts.get(normalize_key(field))
            )

            if shares is not None:
                break

        percentage = None

        for field in PERCENTAGE_FIELDS:

            raw_percentage = parse_number(
                context_facts.get(normalize_key(field))
            )

            if raw_percentage is not None:
                percentage = raw_percentage * scale
                break

        if not shareholder or shares is None:
            continue

        rows.append({
            "shareholderName": shareholder,
            "noOfShares": shares,
            "percentage": percentage,
        })

    if not any(
        normalize_key(fact["concept"]) in name_concepts
        for fact in facts
    ):
        raise ValueError(
            f"{exchange} XBRL had no recognized named-shareholder facts."
        )

    if not rows:
        raise ValueError(
            f"{exchange} XBRL named-shareholder facts had no share counts."
        )

    return rows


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

NSE_SHAREHOLDING_PAGE = (
    "https://www.nseindia.com/companies-listing/"
    "corporate-filings-shareholding-pattern"
)


def _filing_period(entry, exchange):

    if exchange == "NSE":
        value = entry.get("date")
    else:
        value = (
            entry.get("EndDate")
            or entry.get("DisplayDT")
            or entry.get("sQtrName")
        )

    return _period_text(value)


def _timestamp_rank(value):

    text = str(value or "").strip()

    if not text:
        return datetime.min

    for pattern in (
        "%Y-%m-%dT%H:%M:%S",
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %I:%M%p",
        "%d-%b-%Y %I:%M %p",
    ):

        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            pass

    parsed = _parse_date_value(text)

    if parsed is not None:
        return datetime.combine(parsed, datetime.min.time())

    return datetime.min


def _filing_sort_key(entry, exchange):

    period = _parse_date_value(
        _filing_period(entry, exchange)
    ) or date.min

    broadcast = (
        entry.get("broadcastDate")
        or entry.get("D")
        or entry.get("broadcastTime")
    )

    return (
        period,
        _timestamp_rank(broadcast),
        str(entry.get("recordId") or entry.get("nqtrid") or ""),
    )


def _resolve_filing_url(value, exchange):

    value = str(value or "").strip()

    if not value:
        raise ValueError("Exchange filing index did not include a detail URL.")

    if exchange == "NSE":

        url = urljoin(
            "https://nsearchives.nseindia.in/",
            value,
        )
        host = urlparse(url).hostname or ""

        if (
            urlparse(url).scheme != "https"
            or not (
                host.endswith("nseindia.in")
                or host.endswith("nseindia.com")
            )
        ):
            raise ValueError("NSE filing URL did not use an NSE host.")

        return url

    url = urljoin(
        BSE_FILING_BASE,
        value,
    )
    host = urlparse(url).hostname or ""

    if (
        urlparse(url).scheme != "https"
        or not host.endswith("bseindia.com")
    ):
        raise ValueError("BSE filing URL did not use a BSE host.")

    return url


def _latest_nse_filing(payload):

    if not isinstance(payload, list):
        raise ValueError(
            "NSE shareholding index response was not a filing list."
        )

    filings = [
        entry
        for entry in payload
        if isinstance(entry, dict) and entry.get("xbrl")
    ]

    if not filings:
        return None, len(payload)

    return max(
        filings,
        key=lambda entry: _filing_sort_key(entry, "NSE"),
    ), len(payload)


def _latest_bse_filing(payload):

    rows = _rows_from_exchange_payload(payload)

    has_filing_list = isinstance(payload, list) or (
        isinstance(payload, dict)
        and any(
            isinstance(payload.get(key), list)
            for key in ("Table", "table", "data", "Data")
        )
    )

    if not rows and isinstance(payload, dict) and not has_filing_list:
        raise ValueError(
            "BSE shareholding index response had no Table filing list."
        )

    filings = []

    for entry in rows:

        if not isinstance(entry, dict):
            continue

        is_xbrl = str(
            entry.get("IsXBRL", "")
        ).strip().lower() in {"1", "true", "yes"}

        if (
            is_xbrl
            and entry.get("XBRLAttachment")
        ):
            filings.append(entry)

    if not filings:
        return None, len(rows)

    return max(
        filings,
        key=lambda entry: _filing_sort_key(entry, "BSE"),
    ), len(rows)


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
            referer=NSE_SHAREHOLDING_PAGE,
        )

        filing, index_records = _latest_nse_filing(payload)

        if filing is None:
            return [], {
                "status": "no_xbrl_filing",
                "symbol": symbol,
                "index_records": index_records,
            }

        source_url = _resolve_filing_url(
            filing.get("xbrl"),
            "NSE",
        )

        document = request_bytes(
            source_url,
            referer=NSE_SHAREHOLDING_PAGE,
            timeout=60,
        )

        raw_records = extract_xbrl_records(
            document,
            "NSE",
        )

        quarter = _filing_period(filing, "NSE")
        filing_date = (
            filing.get("broadcastDate")
            or filing.get("broadcastDateTime")
        )

        holdings = []

        for raw in raw_records:

            raw.update({
                "quarter": quarter,
                "filingDate": filing_date,
            })

            record = extract_holding(
                raw,
                company,
                investor_lookup,
                source_url,
            )

            if record:
                holdings.append(record)

        return holdings, {
            "status": "success",
            "symbol": symbol,
            "index_records": index_records,
            "filing_period": quarter,
            "filing_date": filing_date,
            "records_received": len(raw_records),
            "ace_records": len(holdings),
            "detail_bytes": len(document),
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
                "flag": "0",
                "indtype": "",
            },
            referer="https://www.bseindia.com/",
            headers=BSE_API_HEADERS,
            timeout=40,
        )

        filing, index_records = _latest_bse_filing(payload)

        if filing is None:
            return [], {
                "status": "no_xbrl_filing",
                "scrip_code": scrip_code,
                "index_records": index_records,
            }

        source_url = _resolve_filing_url(
            filing.get("XBRLAttachment"),
            "BSE",
        )

        document = request_bytes(
            source_url,
            referer="https://www.bseindia.com/",
            headers=BSE_API_HEADERS,
            timeout=60,
        )

        raw_records = extract_xbrl_records(
            document,
            "BSE",
        )

        quarter = _filing_period(filing, "BSE")
        filing_date = (
            filing.get("D")
            or filing.get("broadcastTime")
        )

        holdings = []

        for raw in raw_records:

            raw.update({
                "quarter": quarter,
                "filingDate": filing_date,
            })

            record = extract_holding(
                raw,
                company,
                investor_lookup,
                source_url,
            )

            if record:
                holdings.append(record)

        return holdings, {
            "status": "success",
            "scrip_code": scrip_code,
            "index_records": index_records,
            "filing_period": quarter,
            "filing_date": filing_date,
            "records_received": len(raw_records),
            "ace_records": len(holdings),
            "detail_bytes": len(document),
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

    for value in (
        record.get("quarter"),
        record.get("filing_date"),
    ):

        parsed = _parse_date_value(value)

        if parsed is not None:
            return (
                parsed.year * 10000
                + parsed.month * 100
                + parsed.day
            )

    return 0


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

        if (
            previous is not None
            and period_rank(current) < period_rank(previous)
        ):
            # A delayed older filing must not be compared with, or replace,
            # the latest known quarter for the same company and investor.
            continue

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

        else:

            for index, existing in enumerate(events):

                if (
                    isinstance(existing, dict)
                    and existing.get("event_id") == event["event_id"]
                ):
                    events[index] = event
                    break

    return sorted(
        events,
        key=lambda event: (
            period_rank(event),
            str(event.get("detected_at") or ""),
        ),
        reverse=True,
    )


# ============================================================
# MULTIPLE ACE INVESTORS
# ============================================================

def build_multiple_investor_report(records):

    company_latest = {}

    for record in records:

        if not isinstance(record, dict):
            continue

        company_key = (
            str(record.get("isin") or "").upper()
            or record.get("symbol")
            or record.get("scrip_code")
        )

        if not company_key:
            continue

        rank = period_rank(record)
        existing_rank = company_latest.get(company_key, {}).get("rank", -1)

        if rank > existing_rank:
            company_latest[company_key] = {
                "rank": rank,
                "quarter": record.get("quarter"),
                "company": record.get("company"),
                "isin": record.get("isin"),
                "symbol": record.get("symbol"),
                "scrip_code": record.get("scrip_code"),
                "investors": {},
                "source_urls": set(),
            }

    for record in records:

        if not isinstance(record, dict):
            continue

        company_key = (
            str(record.get("isin") or "").upper()
            or record.get("symbol")
            or record.get("scrip_code")
        )

        latest = company_latest.get(company_key)
        investor_id = record.get("investor_id")

        if (
            latest is None
            or period_rank(record) != latest["rank"]
            or not investor_id
        ):
            continue

        latest["investors"][investor_id] = {
            "investor_id": investor_id,
            "investor": record.get("shareholder"),
            "shares": record.get("shares"),
            "percentage": record.get("percentage"),
            "quarter": record.get("quarter"),
            "exchange": record.get("exchange"),
            "source_url": record.get("source_url"),
        }

        if record.get("source_url"):
            latest["source_urls"].add(record["source_url"])

    results = []

    for company in company_latest.values():

        investors = company["investors"]

        if len(investors) >= 2:

            company["investor_count"] = len(investors)
            company["source_urls"] = sorted(
                company["source_urls"]
            )

            company["investors"] = list(
                investors.values()
            )

            results.append(company)

    return sorted(
        results,
        key=lambda company: (
            period_rank({"quarter": company.get("quarter")}),
            str(company.get("company") or ""),
        ),
        reverse=True,
    )


def refresh_multiple_investor_events(events, multiple_companies):

    retained = [
        event
        for event in events
        if not (
            isinstance(event, dict)
            and event.get("event_type") == "multiple_ace_investors"
        )
    ]

    for company in multiple_companies:

        investor_rows = company.get("investors", [])

        if len(investor_rows) < 2:
            continue

        company_key = (
            company.get("isin")
            or company.get("symbol")
            or company.get("scrip_code")
            or ""
        )

        retained.append({
            "event_id": "|".join([
                "multiple_ace_investors",
                str(company_key),
                str(company.get("quarter") or ""),
            ]),
            "event_type": "multiple_ace_investors",
            "exchange": "NSE/BSE",
            "symbol": company.get("symbol"),
            "company": company.get("company"),
            "isin": company.get("isin"),
            "quarter": company.get("quarter"),
            "investor_count": len(investor_rows),
            "investors": [
                investor.get("investor")
                for investor in investor_rows
            ],
            "investor_holdings": investor_rows,
            "description": (
                "Multiple configured ACE investors are named "
                "in the same reporting quarter."
            ),
            "source_urls": company.get("source_urls", []),
            "detected_at": datetime.now(
                timezone.utc
            ).isoformat(),
        })

    return sorted(
        retained,
        key=lambda event: (
            period_rank(event),
            str(event.get("detected_at") or ""),
        ),
        reverse=True,
    )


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
                "no_filings": 0,
                "ace_records": 0,
            },
            "BSE": {
                "scanned": 0,
                "success": 0,
                "errors": 0,
                "no_filings": 0,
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

        elif result.get("status") == "no_xbrl_filing":

            counters["no_filings"] += 1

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

    events = refresh_multiple_investor_events(
        events,
        multiple,
    )

    finished = datetime.now(timezone.utc)

    status.update({
        "finished_at": finished.isoformat(),
        "last_checked": finished.isoformat(),
        "updated_at": finished.isoformat(),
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

    total_no_filings = sum(
        item["no_filings"]
        for item in status["sources"].values()
    )

    if (
        total_scanned > 0
        and total_success == 0
        and total_no_filings == 0
    ):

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
