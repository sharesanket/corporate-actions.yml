#!/usr/bin/env python3
"""
Share Sanket - ACE Investor Intelligence Scanner

Data sources: NSE and BSE only.

Tracks:
- First appearance in available public disclosures
- Increased and decreased holdings
- Explicitly confirmed exits
- Multiple ACE investors in the same company
- Small-cap classification where verified data exists

Public quarterly disclosures do not reveal actual live trades.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import sys
import tempfile
import time

from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
import yaml

from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# =========================================================
# PATHS
# =========================================================

BASE_DIR = Path(__file__).resolve().parent.parent

CONFIG_FILE = (
    BASE_DIR
    / "ace"
    / "ace_investors.config"
)

DATA_DIR = BASE_DIR / "data" / "ace-investors"

FILINGS_FILE = DATA_DIR / "filings.json"
HOLDINGS_FILE = DATA_DIR / "holdings.json"
EVENTS_FILE = DATA_DIR / "events.json"
STATE_FILE = DATA_DIR / "state.json"
STATUS_FILE = DATA_DIR / "source-status.json"

IST = ZoneInfo("Asia/Kolkata")

LOG = logging.getLogger("ace_investor_scanner")


# =========================================================
# EXCHANGE URLS
# =========================================================

NSE_HOME = "https://www.nseindia.com/"

NSE_SHAREHOLDING_URL = (
    "https://www.nseindia.com/api/"
    "corporate-share-holdings-master"
)

NSE_ANNOUNCEMENTS_URL = (
    "https://www.nseindia.com/api/corporate-announcements"
)

BSE_HOME = "https://www.bseindia.com/"

BSE_SHAREHOLDING_URL = (
    "https://api.bseindia.com/BseIndiaAPI/api/"
    "Corp_Shareholding_ng/w"
)

BSE_FILE_BASE = "https://www.bseindia.com/"


# =========================================================
# GENERAL HELPERS
# =========================================================

def now_ist():
    return datetime.now(IST)


def iso_now():
    return now_ist().isoformat(timespec="seconds")


def clean_text(value):
    if value is None:
        return ""

    value = str(value).replace("\xa0", " ")
    value = re.sub(r"\s+", " ", value)

    return value.strip()


def normalise_key(value):
    return re.sub(
        r"[^a-z0-9]",
        "",
        clean_text(value).lower()
    )


def normalise_name(value):
    value = clean_text(value).upper()
    value = value.replace("&", " AND ")

    value = re.sub(
        r"\b(MR|MRS|MS|SHRI|SMT|DR)\b",
        " ",
        value
    )

    value = re.sub(r"[^A-Z0-9 ]", " ", value)
    value = re.sub(r"\s+", " ", value)

    return value.strip()


def to_number(value):
    if value is None:
        return None

    if isinstance(value, (int, float)):
        return float(value)

    value = clean_text(value)
    value = value.replace(",", "")
    value = value.replace("%", "")
    value = value.replace("₹", "")

    value = re.sub(r"[^0-9.\-]", "", value)

    if not value or value in {"-", ".", "-."}:
        return None

    try:
        return float(value)
    except ValueError:
        return None


def stable_hash(*parts):
    value = "|".join(
        "" if part is None else str(part)
        for part in parts
    )

    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()


def read_json(path, default):
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as file:
                return json.load(file)
    except Exception:
        LOG.exception("Could not read %s", path)

    return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, temporary_name = tempfile.mkstemp(
        prefix=path.stem,
        suffix=".tmp",
        dir=str(path.parent)
    )

    try:
        with os.fdopen(
            fd,
            "w",
            encoding="utf-8"
        ) as file:

            json.dump(
                data,
                file,
                ensure_ascii=False,
                indent=2
            )

        os.replace(temporary_name, path)

    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass

        raise


def append_unique(items, item, key):
    existing = {
        row.get(key)
        for row in items
        if isinstance(row, dict)
    }

    if item.get(key) in existing:
        return False

    items.append(item)

    return True


# =========================================================
# CONFIGURATION
# =========================================================

def load_config():

    if not CONFIG_FILE.exists():
        raise FileNotFoundError(
            "ACE configuration not found: "
            + str(CONFIG_FILE)
        )

    with CONFIG_FILE.open(
        "r",
        encoding="utf-8"
    ) as file:

        raw = file.read()

    cleaned_lines = []

    for line in raw.splitlines():

        stripped = line.strip()

        if not stripped:
            cleaned_lines.append(line)
            continue

        if re.fullmatch(r"=+", stripped):
            continue

        if (
            stripped.isupper()
            and ":" not in stripped
            and not stripped.startswith("-")
            and len(stripped) > 3
        ):
            continue

        cleaned_lines.append(line)

    cleaned_yaml = "\n".join(cleaned_lines)

    try:
        config = yaml.safe_load(cleaned_yaml) or {}

    except yaml.YAMLError as exc:
        raise ValueError(
            "ACE configuration is not valid YAML. "
            f"Details: {exc}"
        ) from exc

    if not isinstance(config, dict):
        raise ValueError(
            "ACE configuration must contain a mapping."
        )

    return config


def get_investors(config):

    investors = config.get("investors", [])

    if isinstance(investors, dict):

        output = []

        for investor_id, details in investors.items():

            if not isinstance(details, dict):
                continue

            row = dict(details)
            row.setdefault("id", investor_id)

            output.append(row)

        investors = output

    if not isinstance(investors, list):
        raise ValueError(
            "The investors section must be a YAML list."
        )

    result = []

    for investor in investors:

        if not isinstance(investor, dict):
            continue

        investor_id = (
            investor.get("id")
            or investor.get("slug")
            or investor.get("name")
        )

        name = investor.get("name") or investor_id

        if not investor_id or not name:
            continue

        aliases = investor.get("aliases", [])

        if isinstance(aliases, str):
            aliases = [aliases]

        aliases = [
            normalise_name(alias)
            for alias in aliases
            if clean_text(alias)
        ]

        aliases.append(normalise_name(name))

        result.append({
            **investor,
            "id": str(investor_id),
            "name": clean_text(name),
            "aliases": sorted(set(aliases))
        })

    return result


# =========================================================
# COMPANY UNIVERSE
# =========================================================

def bse_scrip_code(company):

    value = (
        company.get("bse_code")
        or company.get("scrip_code")
        or company.get("bse_scrip_code")
    )

    if value is None:
        return None

    return str(value).strip()


def get_company_universe(config):

    companies = config.get("companies", [])

    if isinstance(companies, dict):

        output = []

        for symbol, details in companies.items():

            if not isinstance(details, dict):
                details = {}

            row = dict(details)
            row.setdefault("symbol", symbol)

            output.append(row)

        companies = output

    if not isinstance(companies, list):
        return []

    result = []

    for company in companies:

        if not isinstance(company, dict):
            continue

        symbol = (
            company.get("symbol")
            or company.get("nse_symbol")
        )

        code = bse_scrip_code(company)

        if not symbol and not code:
            continue

        result.append({
            **company,
            "symbol": clean_text(symbol).upper() or None,
            "bse_code": code,
            "name": clean_text(
                company.get("name")
                or company.get("company")
            ) or None,
            "isin": clean_text(
                company.get("isin")
            ) or None
        })

    return result


# =========================================================
# HTTP CLIENT
# =========================================================

class ExchangeClient:

    def __init__(self):

        self.session = requests.Session()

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
                504
            ],
            allowed_methods=frozenset(["GET"])
        )

        adapter = HTTPAdapter(max_retries=retry)

        self.session.mount("https://", adapter)

        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "application/json, text/plain, "
                "text/html, */*"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Connection": "keep-alive"
        })

    def warm_nse(self):

        urls = [
            NSE_HOME,
            (
                "https://www.nseindia.com/market-data/"
                "corporate-filings-equity"
            )
        ]

        for url in urls:

            try:
                self.session.get(
                    url,
                    timeout=20
                )

            except Exception as exc:
                LOG.warning(
                    "NSE warm-up failed: %s",
                    exc
                )

    def get(
        self,
        url,
        params=None,
        referer=None,
        timeout=30
    ):

        headers = {}

        if referer:
            headers["Referer"] = referer

        response = self.session.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout
        )

        response.raise_for_status()

        return response

    def get_json(
        self,
        url,
        params=None,
        referer=None
    ):

        response = self.get(
            url,
            params=params,
            referer=referer
        )

        try:
            return response.json()

        except ValueError as exc:
            raise RuntimeError(
                "Exchange returned non-JSON response: "
                + response.text[:250]
            ) from exc


# =========================================================
# INVESTOR MATCHING
# =========================================================

class InvestorMatcher:

    def __init__(self, investors):

        self.alias_map = defaultdict(set)

        for investor in investors:

            investor_id = investor["id"]

            for alias in investor.get("aliases", []):

                alias = normalise_name(alias)

                if alias:
                    self.alias_map[alias].add(investor_id)

    def match(self, shareholder_name):

        name = normalise_name(shareholder_name)

        if not name:
            return []

        return sorted(
            self.alias_map.get(name, set())
        )


def attach_investor_identity(holding, matcher):

    shareholder = holding.get("shareholder")

    matches = matcher.match(shareholder)

    if len(matches) != 1:
        return None

    holding["investor_id"] = matches[0]
    holding["identity_status"] = "verified_alias"

    return holding


# =========================================================
# DATA EXTRACTION
# =========================================================

def unwrap_rows(payload):

    if isinstance(payload, list):
        return [
            row for row in payload
            if isinstance(row, dict)
        ]

    if not isinstance(payload, dict):
        return []

    preferred = [
        "data",
        "records",
        "shareholding",
        "shareHolding",
        "shareholdingData",
        "table",
        "Table"
    ]

    for key in preferred:

        value = payload.get(key)

        if isinstance(value, list):
            return [
                row for row in value
                if isinstance(row, dict)
            ]

        if isinstance(value, dict):
            rows = unwrap_rows(value)

            if rows:
                return rows

    return []


def find_value(row, names):

    indexed = {
        normalise_key(key): value
        for key, value in row.items()
    }

    for name in names:

        value = indexed.get(
            normalise_key(name)
        )

        if value not in (None, ""):
            return value

    return None


def normalise_holding_row(
    row,
    exchange,
    company
):

    holder = find_value(
        row,
        (
            "nameOfShareholder",
            "shareholderName",
            "name",
            "investorName",
            "holderName",
            "shareholder",
            "Name of Shareholder"
        )
    )

    shares = to_number(
        find_value(
            row,
            (
                "noOfShares",
                "numberOfShares",
                "shares",
                "totalShares",
                "equityShares",
                "quantity",
                "No. of Shares"
            )
        )
    )

    percentage = to_number(
        find_value(
            row,
            (
                "percentageOfShareholding",
                "shareholdingPercentage",
                "holdingPercentage",
                "percentage",
                "perc",
                "Percentage of Shareholding"
            )
        )
    )

    if not holder:
        return None

    if shares is None and percentage is None:
        return None

    return {
        "exchange": exchange,
        "symbol": company.get("symbol"),
        "company": company.get("name"),
        "isin": company.get("isin"),
        "shareholder": clean_text(holder),
        "shares": shares,
        "percentage": percentage,
        "raw": row
    }


# =========================================================
# NSE
# =========================================================

def fetch_nse_shareholding(client, company):

    symbol = company.get("symbol")

    payload = client.get_json(
        NSE_SHAREHOLDING_URL,
        params={
            "index": "equities",
            "symbol": symbol
        },
        referer=NSE_HOME
    )

    metadata = {}

    if isinstance(payload, dict):

        metadata = {
            "company": (
                payload.get("companyName")
                or payload.get("company")
                or payload.get("name")
            ),
            "isin": (
                payload.get("isin")
                or payload.get("ISIN")
            )
        }

    rows = unwrap_rows(payload)

    holdings = []

    for row in rows:

        holding = normalise_holding_row(
            row,
            "NSE",
            company
        )

        if holding:
            holdings.append(holding)

    return holdings, metadata


# =========================================================
# BSE
# =========================================================

def fetch_bse_filing_index(client, code):

    payload = client.get_json(
        BSE_SHAREHOLDING_URL,
        params={
            "scripcode": code,
            "flag": "0",
            "indtype": ""
        },
        referer=BSE_HOME
    )

    if isinstance(payload, dict):

        rows = payload.get("Table")

        if isinstance(rows, list):
            return [
                row for row in rows
                if isinstance(row, dict)
            ]

    return unwrap_rows(payload)


def filing_value(filing, names):
    return find_value(filing, names)


def bse_attachment_url(filing):

    attachment = filing_value(
        filing,
        (
            "XBRLAttachment",
            "xbrlAttachment",
            "attachment",
            "Attachment"
        )
    )

    if not attachment:
        return None

    attachment = clean_text(attachment)

    if attachment.startswith(("http://", "https://")):
        return attachment

    return urljoin(
        BSE_FILE_BASE,
        attachment.lstrip("/")
    )


def bse_filing_date(filing):

    value = filing_value(
        filing,
        (
            "broadcastTime",
            "BroadcastTime",
            "filingDate",
            "date"
        )
    )

    return clean_text(value) or None


def bse_quarter(filing):

    value = filing_value(
        filing,
        (
            "sQtrName",
            "quarter",
            "quarterName",
            "EndDate"
        )
    )

    return clean_text(value) or "UNKNOWN"


def parse_bse_xbrl_html(html, company):

    soup = BeautifulSoup(
        html,
        "html.parser"
    )

    output = []

    for table in soup.find_all("table"):

        rows = table.find_all("tr")

        if len(rows) < 2:
            continue

        header = [
            normalise_key(
                cell.get_text(" ", strip=True)
            )
            for cell in rows[0].find_all(["th", "td"])
        ]

        name_index = None
        shares_index = None
        percentage_index = None

        for index, heading in enumerate(header):

            if any(
                term in heading
                for term in (
                    "nameofshareholder",
                    "shareholdername",
                    "nameofholder"
                )
            ):
                name_index = index

            if any(
                term in heading
                for term in (
                    "noofshares",
                    "numberofshares",
                    "totalshares",
                    "equityshares"
                )
            ):
                shares_index = index

            if any(
                term in heading
                for term in (
                    "percentage",
                    "shareholding",
                    "percentofholding"
                )
            ):
                percentage_index = index

        if name_index is None:
            continue

        for row in rows[1:]:

            cells = row.find_all(["td", "th"])

            values = [
                clean_text(
                    cell.get_text(" ", strip=True)
                )
                for cell in cells
            ]

            if len(values) <= name_index:
                continue

            holder = values[name_index]

            if not holder:
                continue

            shares = None
            percentage = None

            if (
                shares_index is not None
                and shares_index < len(values)
            ):
                shares = to_number(
                    values[shares_index]
                )

            if (
                percentage_index is not None
                and percentage_index < len(values)
            ):
                percentage = to_number(
                    values[percentage_index]
                )

            if shares is None and percentage is None:
                continue

            output.append({
                "exchange": "BSE",
                "symbol": company.get("symbol"),
                "company": company.get("name"),
                "isin": company.get("isin"),
                "shareholder": holder,
                "shares": shares,
                "percentage": percentage,
                "raw": {
                    "headers": header,
                    "values": values
                }
            })

    return output


def fetch_bse_xbrl(client, filing, company):

    url = bse_attachment_url(filing)

    if not url:
        return [], None

    response = client.get(
        url,
        referer=BSE_HOME,
        timeout=40
    )

    content_type = response.headers.get(
        "Content-Type",
        ""
    ).lower()

    if (
        "pdf" in content_type
        or url.lower().endswith(".pdf")
    ):
        LOG.warning(
            "PDF filing retained but not parsed: %s",
            url
        )

        return [], url

    return (
        parse_bse_xbrl_html(
            response.text,
            company
        ),
        url
    )


# =========================================================
# HOLDING STORAGE
# =========================================================

def make_holding_record(
    holding,
    company,
    quarter,
    filing_date,
    source_url
):

    record = {
        "exchange": holding.get("exchange"),
        "symbol": (
            holding.get("symbol")
            or company.get("symbol")
        ),
        "company": (
            holding.get("company")
            or company.get("name")
        ),
        "isin": (
            holding.get("isin")
            or company.get("isin")
        ),
        "investor_id": holding.get("investor_id"),
        "shareholder": holding.get("shareholder"),
        "identity_status": holding.get("identity_status"),
        "quarter": quarter,
        "filing_date": filing_date,
        "shares": holding.get("shares"),
        "percentage": holding.get("percentage"),
        "source_url": source_url,
        "source
        "source": holding.get("source") or "unknown",
    }

    return record
