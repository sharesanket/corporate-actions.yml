#!/usr/bin/env python3
"""
Share Sanket - ACE Investor Intelligence Scanner

Sources:
  - NSE corporate shareholding master
  - NSE corporate announcements (discovery/fallback)
  - BSE quarterly shareholding filings and XBRL attachments

Tracks:
  - First appearance in available public disclosures
  - Increased shareholding
  - Decreased shareholding
  - Confirmed exits only when supported by explicit zero/exit evidence
  - Multi-ACE investor ownership
  - Small-cap classification when official market-cap data is available

Important:
  Public quarterly shareholding data is not live trading data.
  A missing investor may have fallen below the disclosure threshold.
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
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
import yaml

from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ---------------------------------------------------------
# PATHS AND SETTINGS
# ---------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent
ACE_DIR = Path(__file__).resolve().parent

CONFIG_FILE = ACE_DIR / "ace_investors.yml"

DATA_DIR = BASE_DIR / "data" / "ace-investors"

FILINGS_FILE = DATA_DIR / "filings.json"
HOLDINGS_FILE = DATA_DIR / "holdings.json"
EVENTS_FILE = DATA_DIR / "events.json"
STATE_FILE = DATA_DIR / "state.json"
STATUS_FILE = DATA_DIR / "source-status.json"

IST = ZoneInfo("Asia/Kolkata")

LOG = logging.getLogger("ace_investor_scanner")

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


# ---------------------------------------------------------
# GENERAL HELPERS
# ---------------------------------------------------------

def now_ist() -> datetime:
    return datetime.now(IST)


def iso_now() -> str:
    return now_ist().isoformat(timespec="seconds")


def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value)
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def normalise_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", clean_text(value).lower())


def normalise_name(value: Any) -> str:
    value = clean_text(value).upper()

    value = value.replace("&", " AND ")

    value = re.sub(
        r"\b(MR|MRS|MS|SHRI|SMT|DR)\b",
        " ",
        value,
    )

    value = re.sub(
        r"[^A-Z0-9 ]",
        " ",
        value,
    )

    value = re.sub(r"\s+", " ", value)

    return value.strip()


def to_number(value: Any) -> float | None:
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


def safe_float(value: Any) -> float | None:
    return to_number(value)


def stable_hash(*parts: Any) -> str:
    value = "|".join(
        "" if part is None else str(part)
        for part in parts
    )

    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()


def read_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as file:
                return json.load(file)
    except Exception:
        LOG.exception("Could not read %s", path)

    return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, temporary_name = tempfile.mkstemp(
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

        os.replace(temporary_name, path)

    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass

        raise


def append_unique(items: list, item: dict, key: str) -> bool:
    existing = {
        row.get(key)
        for row in items
        if isinstance(row, dict)
    }

    if item.get(key) in existing:
        return False

    items.append(item)

    return True


# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

def load_config() -> dict:
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(
            f"ACE configuration not found: {CONFIG_FILE}"
        )

    with CONFIG_FILE.open("r", encoding="utf-8") as file:
        config = yaml.safe_load(file) or {}

    if not isinstance(config, dict):
        raise ValueError("ACE YAML must contain a mapping.")

    return config


def get_investors(config: dict) -> list[dict]:
    investors = config.get("investors", [])

    if isinstance(investors, dict):
        output = []

        for investor_id, details in investors.items():
            details = details or {}

            if not isinstance(details, dict):
                continue

            row = dict(details)
            row.setdefault("id", investor_id)

            output.append(row)

        investors = output

    if not isinstance(investors, list):
        raise ValueError(
            "The YAML investors section must be a list or mapping."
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
            "aliases": sorted(set(aliases)),
        })

    return result


# ---------------------------------------------------------
# HTTP CLIENT
# ---------------------------------------------------------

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
                504,
            ],
            allowed_methods=frozenset(["GET"]),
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
            "Connection": "keep-alive",
        })

    def warm_nse(self) -> None:
        for url in (
            NSE_HOME,
            "https://www.nseindia.com/market-data/"
            "corporate-filings-equity",
        ):
            try:
                self.session.get(
                    url,
                    timeout=20,
                )
            except Exception as exc:
                LOG.warning(
                    "NSE warm-up failed: %s",
                    exc,
                )

    def get(
        self,
        url: str,
        params: dict | None = None,
        referer: str | None = None,
        timeout: int = 30,
    ) -> requests.Response:

        headers = {}

        if referer:
            headers["Referer"] = referer

        response = self.session.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout,
        )

        response.raise_for_status()

        return response

    def get_json(
        self,
        url: str,
        params: dict | None = None,
        referer: str | None = None,
    ) -> Any:

        response = self.get(
            url,
            params=params,
            referer=referer,
        )

        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError(
                "Exchange returned non-JSON response: "
                + response.text[:250]
            ) from exc


# ---------------------------------------------------------
# INVESTOR IDENTITY MATCHING
# ---------------------------------------------------------

class InvestorMatcher:

    def __init__(self, investors: list[dict]):
        self.investors = investors

        self.alias_map = defaultdict(set)

        for investor in investors:
            investor_id = investor["id"]

            for alias in investor.get("aliases", []):
                alias = normalise_name(alias)

                if alias:
                    self.alias_map[alias].add(investor_id)

    def match(self, shareholder_name: Any) -> list[str]:
        name = normalise_name(shareholder_name)

        if not name:
            return []

        # Exact alias matching only.
        # Avoid unsafe fuzzy matches between unrelated entities.
        matches = self.alias_map.get(name, set())

        return sorted(matches)


# ---------------------------------------------------------
# NSE DATA
# ---------------------------------------------------------

def unwrap_rows(payload: Any) -> list[dict]:
    """
    NSE response formats can change.

    Return dictionaries from common list containers.
    """

    if isinstance(payload, list):
        return [
            item for item in payload
            if isinstance(item, dict)
        ]

    if not isinstance(payload, dict):
        return []

    preferred_keys = (
        "data",
        "records",
        "shareholding",
        "shareHolding",
        "shareholdingData",
        "table",
        "Table",
    )

    for key in preferred_keys:
        value = payload.get(key)

        if isinstance(value, list):
            return [
                item for item in value
                if isinstance(item, dict)
            ]

        if isinstance(value, dict):
            nested = unwrap_rows(value)

            if nested:
                return nested

    for value in payload.values():
        if isinstance(value, list):
            rows = [
                item for item in value
                if isinstance(item, dict)
            ]

            if rows:
                return rows

    return []


def find_value(row: dict, names: tuple[str, ...]) -> Any:
    indexed = {
        normalise_key(key): value
        for key, value in row.items()
    }

    for name in names:
        value = indexed.get(normalise_key(name))

        if value not in (None, ""):
            return value

    return None


def normalise_holding_row(
    row: dict,
    exchange: str,
    company_symbol: str | None = None,
    company_name: str | None = None,
    isin: str | None = None,
) -> dict | None:

    holder = find_value(
        row,
        (
            "nameOfShareholder",
            "shareholderName",
            "name",
            "investorName",
            "holderName",
            "shareholder",
            "categoryName",
            "Name of Shareholder",
        ),
    )

    shares = to_number(
        find_value(
            row,
            (
                "noOfShares",
                "numberOfShares",
                "shares",
                "shareholding",
                "totalShares",
                "equityShares",
                "quantity",
                "No. of Shares",
            ),
        )
    )

    percentage = to_number(
        find_value(
            row,
            (
                "percentage",
                "percentageOfShareholding",
                "shareholdingPercentage",
                "holdingPercentage",
                "perc",
                "shareholding",
                "Percentage of Shareholding",
            ),
        )
    )

    if not holder:
        return None

    if shares is None and percentage is None:
        return None

    return {
        "exchange": exchange,
        "symbol": company_symbol,
        "company": company_name,
        "isin": isin,
        "shareholder": clean_text(holder),
        "shares": shares,
        "percentage": percentage,
        "raw": row,
    }


def extract_company_metadata(payload: Any) -> dict:
    if not isinstance(payload, dict):
        return {}

    return {
        "symbol": (
            payload.get("symbol")
            or payload.get("Symbol")
        ),
        "company": (
            payload.get("companyName")
            or payload.get("company")
            or payload.get("name")
        ),
        "isin": (
            payload.get("isin")
            or payload.get("ISIN")
        ),
    }


def fetch_nse_shareholding(
    client: ExchangeClient,
    symbol: str,
) -> tuple[list[dict], dict]:

    payload = client.get_json(
        NSE_SHAREHOLDING_URL,
        params={
            "index": "equities",
            "symbol": symbol,
        },
        referer=NSE_HOME,
    )

    metadata = extract_company_metadata(payload)

    rows = unwrap_rows(payload)

    holdings = []

    for row in rows:
        holding = normalise_holding_row(
            row,
            exchange="NSE",
            company_symbol=symbol,
            company_name=metadata.get("company"),
            isin=metadata.get("isin"),
        )

        if holding:
            holdings.append(holding)

    return holdings, metadata


def fetch_nse_announcements(
    client: ExchangeClient,
    symbol: str | None = None,
) -> list[dict]:

    params = {
        "index": "equities",
    }

    if symbol:
        params["symbol"] = symbol

    payload = client.get_json(
        NSE_ANNOUNCEMENTS_URL,
        params=params,
        referer=NSE_HOME,
    )

    return unwrap_rows(payload)


# ---------------------------------------------------------
# BSE FILINGS
# ---------------------------------------------------------

def bse_scrip_code(company: dict) -> str | None:
    value = (
        company.get("bse_code")
        or company.get("scrip_code")
        or company.get("bse_scrip_code")
    )

    if value is None:
        return None

    return str(value).strip()


def fetch_bse_filing_index(
    client: ExchangeClient,
    scrip_code: str,
) -> list[dict]:

    payload = client.get_json(
        BSE_SHAREHOLDING_URL,
        params={
            "scripcode": scrip_code,
            "flag": "0",
            "indtype": "",
        },
        referer=BSE_HOME,
    )

    if isinstance(payload, dict):
        rows = payload.get("Table")

        if isinstance(rows, list):
            return [
                row for row in rows
                if isinstance(row, dict)
            ]

    return unwrap_rows(payload)


def find_filing_value(
    filing: dict,
    names: tuple[str, ...],
) -> Any:

    return find_value(filing, names)


def bse_attachment_url(filing: dict) -> str | None:
    attachment = find_filing_value(
        filing,
        (
            "XBRLAttachment",
            "xbrlAttachment",
            "attachment",
            "Attachment",
        ),
    )

    if not attachment:
        return None

    attachment = clean_text(attachment)

    if attachment.startswith("http://") or attachment.startswith("https://"):
        return attachment

    return urljoin(BSE_FILE_BASE, attachment.lstrip("/"))


def bse_filing_date(filing: dict) -> str | None:
    value = find_filing_value(
        filing,
        (
            "broadcastTime",
            "BroadcastTime",
            "filingDate",
            "date",
        ),
    )

    return clean_text(value) or None


def bse_quarter(filing: dict) -> str | None:
    value = find_filing_value(
        filing,
        (
            "sQtrName",
            "quarter",
            "quarterName",
            "EndDate",
        ),
    )

    return clean_text(value) or None


def parse_bse_xbrl_html(
    html: str,
    company: dict,
) -> list[dict]:
    """
    Parse shareholder rows from BSE XBRL HTML tables.

    The XBRL document layout can change. This parser:
      - Reads HTML tables.
      - Identifies shareholder/name columns.
      - Looks for share count and percentage columns.
      - Keeps the original row text as evidence.

    It does not invent missing values.
    """

    soup = BeautifulSoup(html, "html.parser")

    symbol = company.get("symbol")
    company_name = company.get("name")
    isin = company.get("isin")

    output = []

    for table in soup.find_all("table"):

        rows = table.find_all("tr")

        if len(rows) < 2:
            continue

        header = []

        for cell in rows[0].find_all(["th", "td"]):
            header.append(
                normalise_key(cell.get_text(" ", strip=True))
            )

        if not header:
            continue

        name_index = None
        shares_index = None
        percentage_index = None

        for index, heading in enumerate(header):

            if any(
                term in heading
                for term in (
                    "nameofshareholder",
                    "shareholdername",
                    "nameofholder",
                    "nameofpromoter",
                )
            ):
                name_index = index

            if any(
                term in heading
                for term in (
                    "noofshares",
                    "numberofshares",
                    "totalshares",
                    "equityshares",
                )
            ):
                shares_index = index

            if any(
                term in heading
                for term in (
                    "percentage",
                    "shareholding",
                    "percentofholding",
                )
            ):
                percentage_index = index

        if name_index is None:
            continue

        for row in rows[1:]:

            cells = row.find_all(["td", "th"])

            if len(cells) <= name_index:
                continue

            values = [
                clean_text(cell.get_text(" ", strip=True))
                for cell in cells
            ]

            holder = values[name_index]

            if not holder:
                continue

            shares = None
            percentage = None

            if (
                shares_index is not None
                and shares_index < len(values)
            ):
                shares = to_number(values[shares_index])

            if (
                percentage_index is not None
                and percentage_index < len(values)
            ):
                percentage = to_number(
                    values[percentage_index]
                )

            # Do not treat arbitrary company/category rows as investor holdings.
            if shares is None and percentage is None:
                continue

            output.append({
                "exchange": "BSE",
                "symbol": symbol,
                "company": company_name,
                "isin": isin,
                "shareholder": holder,
                "shares": shares,
                "percentage": percentage,
                "raw": {
                    "headers": header,
                    "values": values,
                },
            })

    return output


def fetch_bse_xbrl(
    client: ExchangeClient,
    filing: dict,
    company: dict,
) -> tuple[list[dict], str | None]:

    url = bse_attachment_url(filing)

    if not url:
        return [], None

    response = client.get(
        url,
        referer=BSE_HOME,
        timeout=40,
    )

    content_type = response.headers.get(
        "Content-Type",
        "",
    ).lower()

    if "pdf" in content_type or url.lower().endswith(".pdf"):
        LOG.info(
            "BSE filing is PDF; PDF parser is not enabled: %s",
            url,
        )

        return [], url

    holdings = parse_bse_xbrl_html(
        response.text,
        company,
    )

    return holdings, url


# ---------------------------------------------------------
# COMPANY UNIVERSE
# ---------------------------------------------------------

def get_company_universe(config: dict) -> list[dict]:
    """
    Companies may be supplied in the YAML.

    NSE symbol and BSE scrip code are both supported.
    """

    companies = config.get("companies", [])

    if isinstance(companies, dict):
        output = []

        for symbol, details in companies.items():
            details = details or {}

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
            "isin": clean_text(company.get("isin")) or None,
        })

    return result


# ---------------------------------------------------------
# HOLDING NORMALISATION
# ---------------------------------------------------------

def attach_investor_identity(
    holding: dict,
    matcher: InvestorMatcher,
) -> dict | None:

    shareholder = holding.get("shareholder")

    matches = matcher.match(shareholder)

    if not matches:
        return None

    # Multiple investor IDs matching the same exact alias is ambiguous.
    if len(matches) > 1:
        holding["identity_status"] = "ambiguous"
        holding["matched_investors"] = matches

        LOG.warning(
            "Ambiguous investor identity: %s -> %s",
            shareholder,
            matches,
        )

        return None

    investor_id = matches[0]

    holding["investor_id"] = investor_id
    holding["identity_status"] = "verified_alias"

    return holding


def holding_key(holding: dict) -> str:
    identity = (
        holding.get("isin")
        or holding.get("symbol")
        or holding.get("company")
        or "UNKNOWN"
    )

    return stable_hash(
        identity,
        holding.get("investor_id"),
        holding.get("quarter"),
    )


def make_holding_record(
    holding: dict,
    company: dict,
    quarter: str,
    filing_date: str | None,
    source_url: str | None,
) -> dict:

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
        "source_evidence": holding.get("raw"),
        "observed_at": iso_now(),
    }

    record["id"] = holding_key(record)

    return record


# ---------------------------------------------------------
# EVENT DETECTION
# ---------------------------------------------------------

def quarter_sort_value(value: Any) -> str:
    return clean_text(value).upper()


def group_holdings(holdings: list[dict]) -> dict:
    grouped = defaultdict(list)

    for holding in holdings:
        if not isinstance(holding, dict):
            continue

        key = (
            holding.get("isin")
            or holding.get("symbol")
            or holding.get("company")
        )

        investor_id = holding.get("investor_id")
        quarter = holding.get("quarter")

        if not key or not investor_id or not quarter:
            continue

        grouped[(key, investor_id, quarter)].append(holding)

    return grouped


def combine_duplicate_exchange_rows(rows: list[dict]) -> dict:
    """
    Avoid double counting the same company reported by NSE and BSE.

    Prefer a row with ISIN and then the latest filing date.
    Do not add NSE and BSE quantities together.
    """

    rows = sorted(
        rows,
        key=lambda row: (
            bool(row.get("isin")),
            clean_text(row.get("filing_date")),
            bool(row.get("source_url")),
        ),
        reverse=True,
    )

    return rows[0]


def make_event(
    event_type: str,
    current: dict,
    previous: dict | None,
    explanation: str,
) -> dict:

    event = {
        "id": stable_hash(
            event_type,
            current.get("isin") or current.get("symbol"),
            current.get("investor_id"),
            current.get("quarter"),
            previous.get("quarter") if previous else None,
        ),
        "event": event_type,
        "investor_id": current.get("investor_id"),
        "company": current.get("company"),
        "symbol": current.get("symbol"),
        "isin": current.get("isin"),
        "quarter": current.get("quarter"),
        "filing_date": current.get("filing_date"),
        "current_shares": current.get("shares"),
        "previous_shares": (
            previous.get("shares")
            if previous else None
        ),
        "current_percentage": current.get("percentage"),
        "previous_percentage": (
            previous.get("percentage")
            if previous else None
        ),
        "explanation": explanation,
        "source_exchange": current.get("exchange"),
        "source_url": current.get("source_url"),
        "created_at": iso_now(),
    }

    if (
        current.get("shares") is not None
        and previous
        and previous.get("shares") is not None
    ):
        event["share_change"] = (
            current["shares"] - previous["shares"]
        )

    if (
        current.get("percentage") is not None
        and previous
        and previous.get("percentage") is not None
    ):
        event["percentage_change"] = (
            current["percentage"] - previous["percentage"]
        )

    return event


def compare_holdings(
    all_holdings: list[dict],
    config: dict,
) -> list[dict]:

    grouped = group_holdings(all_holdings)

    consolidated = {}

    for key, rows in grouped.items():
        consolidated[key] = combine_duplicate_exchange_rows(rows)

    by_company_investor = defaultdict(list)

    for (company_key, investor_id, quarter), holding in consolidated.items():
        by_company_investor[
            (company_key, investor_id)
        ].append(holding)

    events = []

    for identity, rows in by_company_investor.items():

        rows.sort(
            key=lambda row: quarter_sort_value(
                row.get("quarter")
            )
        )

        if not rows:
            continue

        # First observed public disclosure.
        first = rows[0]

        if len(rows) == 1:
            events.append(
                make_event(
                    "fresh_entry",
                    first,
                    None,
                    "First appearance in the available public "
                    "shareholding records. This does not prove "
                    "the investor bought shares in this quarter.",
                )
            )

            continue

        for index in range(1, len(rows)):

            previous = rows[index - 1]
            current = rows[index]

            old_shares = previous.get("shares")
            new_shares = current.get("shares")

            old_pct = previous.get("percentage")
            new_pct = current.get("percentage")

            if old_shares is None or new_shares is None:
                continue

            change = new_shares - old_shares

            # Percentage and quantity are both retained.
            # A corporate action can alter quantities.
            if change > 0:
                events.append(
                    make_event(
                        "increased_holding",
                        current,
                        previous,
                        "Reported share count increased "
                        "compared with the previous available quarter.",
                    )
                )

            elif change < 0:
                events.append(
                    make_event(
                        "decreased_holding",
                        current,
                        previous,
                        "Reported share count decreased "
                        "compared with the previous available quarter.",
                    )
                )

            # A confirmed exit requires explicit zero evidence.
            elif new_shares == 0:
                events.append(
                    make_event(
                        "confirmed_exit",
                        current,
                        previous,
                        "The current filing explicitly reports "
                        "zero shares.",
                    )
                )

            # If percentage changed but share count did not,
            # retain a separate percentage movement.
            if (
                old_pct is not None
                and new_pct is not None
                and old_pct != new_pct
                and change == 0
            ):
                events.append(
                    make_event(
                        "percentage_changed",
                        current,
                        previous,
                        "Reported holding percentage changed "
                        "while share count remained unchanged.",
                    )
                )

    return events


# ---------------------------------------------------------
# MULTI-ACE INVESTOR DETECTION
# ---------------------------------------------------------

def detect_multi_ace(
    holdings: list[dict],
) -> list[dict]:

    company_groups = defaultdict(list)

    for holding in holdings:
        key = (
            holding.get("isin")
            or holding.get("symbol")
        )

        if not key:
            continue

        company_groups[
            (key, holding.get("quarter"))
        ].append(holding)

    events = []

    for (company_key, quarter), rows in company_groups.items():

        investors = sorted({
            row.get("investor_id")
            for row in rows
            if row.get("investor_id")
        })

        if len(investors) < 2:
            continue

        first = rows[0]

        events.append({
            "id": stable_hash(
                "multi_ace",
                company_key,
                quarter,
                *investors,
            ),
            "event": "multi_ace_convergence",
            "company": first.get("company"),
            "symbol": first.get("symbol"),
            "isin": first.get("isin"),
            "quarter": quarter,
            "investors": investors,
            "investor_count": len(investors),
            "explanation": (
                "At least two distinct verified ACE investor "
                "identities appear in the same quarter's "
                "available shareholding records."
            ),
            "created_at": iso_now(),
        })

    return events


# ---------------------------------------------------------
# SMALL-CAP CLASSIFICATION
# ---------------------------------------------------------

def classify_small_cap(
    company: dict,
    config: dict,
) -> str | None:

    """
    Never guess small-cap status.

    Classification is only possible when an official ranking
    or market-cap value is supplied in the company record.
    """

    ranking = to_number(
        company.get("official_market_cap_rank")
    )

    configured_limit = (
        config.get("classification", {})
        .get("small_cap_max_rank")
    )

    configured_limit = to_number(configured_limit)

    if (
        ranking is not None
        and configured_limit is not None
    ):
        if ranking > configured_limit:
            return "small_cap"

        return "not_small_cap"

    market_cap = to_number(
        company.get("market_cap")
    )

    threshold = to_number(
        config.get("classification", {})
        .get("small_cap_max_market_cap")
    )

    if (
        market_cap is not None
        and threshold is not None
    ):
        if market_cap <= threshold:
            return "small_cap"

        return "not_small_cap"

    return None


def add_small_cap_events(
    events: list[dict],
    holdings: list[dict],
    companies: list[dict],
    config: dict,
) -> None:

    company_map = {}

    for company in companies:
        for key in (
            company.get("isin"),
            company.get("symbol"),
        ):
            if key:
                company_map[key] = company

    for event in events:

        if event.get("event") != "fresh_entry":
            continue

        company = (
            company_map.get(event.get("isin"))
            or company_map.get(event.get("symbol"))
        )

        if not company:
            continue

        classification = classify_small_cap(
            company,
            config,
        )

        event["market_cap_classification"] = classification

        if classification == "small_cap":
            event["event"] = "small_cap_entry"


# ---------------------------------------------------------
# ANNOUNCEMENT AND FILING COLLECTION
# ---------------------------------------------------------

def build_filing_record(
    exchange: str,
    company: dict,
    filing: dict,
    attachment_url: str | None = None,
) -> dict:

    quarter = (
        bse_quarter(filing)
        or clean_text(filing.get("quarter"))
        or "UNKNOWN"
    )

    filing_date = (
        bse_filing_date(filing)
        or clean_text(filing.get("filing_date"))
        or None
    )

    record = {
        "exchange": exchange,
        "symbol": company.get("symbol"),
        "company": company.get("name"),
        "isin": company.get("isin"),
        "bse_code": company.get("bse_code"),
        "quarter": quarter,
        "filing_date": filing_date,
        "source_url": attachment_url,
        "raw": filing,
        "observed_at": iso_now(),
    }

    record["id"] = stable_hash(
        exchange,
        record["isin"],
        record["symbol"],
        quarter,
        filing_date,
        attachment_url,
    )

    return record


# ---------------------------------------------------------
# MAIN SCAN
# ---------------------------------------------------------

def run_scan(args: argparse.Namespace) -> int:

    DATA_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    config = load_config()

    investors = get_investors(config)
    companies = get_company_universe(config)

    matcher = InvestorMatcher(investors)

    existing_filings = read_json(
        FILINGS_FILE,
        [],
    )

    existing_holdings = read_json(
        HOLDINGS_FILE,
        [],
    )

    existing_events = read_json(
        EVENTS_FILE,
        [],
    )

    state = read_json(
        STATE_FILE,
        {},
    )

    if not isinstance(existing_filings, list):
        existing_filings = []

    if not isinstance(existing_holdings, list):
        existing_holdings = []

    if not isinstance(existing_events, list):
        existing_events = []

    if not isinstance(state, dict):
        state = {}

    client = ExchangeClient()

    nse_success = 0
    nse_failures = 0

    bse_success = 0
    bse_failures = 0

    new_filings = 0
    new_holdings = 0

    # -----------------------------------------------------
    # NSE
    # -----------------------------------------------------

    LOG.info("Starting NSE ACE shareholding scan.")

    client.warm_nse()

    for company in companies:

        symbol = company.get("symbol")

        if not symbol:
            continue

        try:
            rows, metadata = fetch_nse_shareholding(
                client,
                symbol,
            )

            nse_success += 1

            if metadata.get("isin") and not company.get("isin"):
                company["isin"] = metadata["isin"]

            if metadata.get("company") and not company.get("name"):
                company["name"] = metadata["company"]

            for row in rows:

                matched = attach_investor_identity(
                    row,
                    matcher,
                )

                if not matched:
                    continue

                quarter = (
                    row.get("quarter")
                    or company.get("quarter")
                    or config.get("current_quarter")
                    or "LATEST_AVAILABLE"
                )

                record = make_holding_record(
                    matched,
                    company,
                    clean_text(quarter),
                    row.get("filing_date"),
                    row.get("source_url"),
                )

                if append_unique(
                    existing_holdings,
                    record,
                    "id",
                ):
                    new_holdings += 1

            LOG.info(
                "NSE %s: %d rows, %d total holdings added so far",
                symbol,
                len(rows),
                new_holdings,
            )

        except Exception as exc:
            nse_failures += 1

            LOG.exception(
                "NSE shareholding failed for %s: %s",
                symbol,
                exc,
            )

        # Conservative request pacing.
        time.sleep(1.0 + random.random() * 0.5)

    # -----------------------------------------------------
    # BSE
    # -----------------------------------------------------

    LOG.info("Starting BSE ACE shareholding scan.")

    for company in companies:

        code = bse_scrip_code(company)

        if not code:
            continue

        try:
            filings = fetch_bse_filing_index(
                client,
                code,
            )

            bse_success += 1

            for filing in filings:

                quarter = bse_quarter(filing)

                attachment_url = bse_attachment_url(
                    filing
                )

                filing_record = build_filing_record(
                    "BSE",
                    company,
                    filing,
                    attachment_url,
                )

                if append_unique(
                    existing_filings,
                    filing_record,
                    "id",
                ):
                    new_filings += 1

                # PDF-only filings are retained as filing records.
                # This initial version parses HTML/XBRL attachments.
                if not attachment_url:
                    continue

                try:
                    rows, source_url = fetch_bse_xbrl(
                        client,
                        filing,
                        company,
                    )

                    for row in rows:

                        matched = attach_investor_identity(
                            row,
                            matcher,
                        )

                        if not matched:
                            continue

                        record = make_holding_record(
                            matched,
                            company,
                            quarter or "UNKNOWN",
                            bse_filing_date(filing),
                            source_url,
                        )

                        if append_unique(
                            existing_holdings,
                            record,
                            "id",
                        ):
                            new_holdings += 1

                except Exception as exc:
                    LOG.warning(
                        "BSE XBRL parsing failed for %s %s: %s",
                        code,
                        quarter,
                        exc,
                    )

                time.sleep(1.0 + random.random() * 0.5)

            LOG.info(
                "BSE %s: %d filing records",
                code,
                len(filings),
            )

        except Exception as exc:
            bse_failures += 1

            LOG.exception(
                "BSE filing scan failed for %s: %s",
                code,
                exc,
            )

        time.sleep(1.0 + random.random() * 0.5)

    # -----------------------------------------------------
    # EVENTS
    # -----------------------------------------------------

    generated_events = compare_holdings(
        existing_holdings,
        config,
    )

    multi_events = detect_multi_ace(
        existing_holdings,
    )

    generated_events.extend(multi_events)

    add_small_cap_events(
        generated_events,
        existing_holdings,
        companies,
        config,
    )

    for event in generated_events:
        append_unique(
            existing_events,
            event,
            "id",
        )

    # -----------------------------------------------------
    # SAVE
    # -----------------------------------------------------

    write_json(
        FILINGS_FILE,
        existing_filings,
    )

    write_json(
        HOLDINGS_FILE,
        existing_holdings,
    )

    write_json(
        EVENTS_FILE,
        existing_events,
    )

    state.update({
        "last_scan": iso_now(),
        "investor_count": len(investors),
        "company_count": len(companies),
        "filing_count": len(existing_filings),
        "holding_count": len(existing_holdings),
        "event_count": len(existing_events),
    })

    write_json(
        STATE_FILE,
        state,
    )

    status = {
        "last_scan": iso_now(),
        "nse": {
            "successful_companies": nse_success,
            "failed_companies": nse_failures,
        },
        "bse": {
            "successful_companies": bse_success,
            "failed_companies": bse_failures,
        },
        "new_filings": new_filings,
        "new_holdings": new_holdings,
        "total_filings": len(existing_filings),
        "total_holdings": len(existing_holdings),
        "total_events": len(existing_events),
        "investor_count": len(investors),
        "company_count": len(companies),
    }

    write_json(
        STATUS_FILE,
        status,
    )

    LOG.info("ACE scan completed.")
    LOG.info(
        "NSE success=%d failures=%d",
        nse_success,
        nse_failures,
    )
    LOG.info(
        "BSE success=%d failures=%d",
        bse_success,
        bse_failures,
    )
    LOG.info(
        "New filings=%d new holdings=%d",
        new_filings,
        new_holdings,
    )

    print(
        json.dumps(
            status,
            indent=2,
            ensure_ascii=False,
        )
    )

    # Return failure only if both exchange sources failed.
    if nse_success == 0 and bse_success == 0:
        LOG.error(
            "Both NSE and BSE scans failed. "
            "Check exchange access and response formats."
        )

        return 1

    return 0


# ---------------------------------------------------------
# COMMAND LINE
# ---------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:

    parser = argparse.ArgumentParser(
        description="Share Sanket ACE Investor Scanner"
    )

    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=[
            "DEBUG",
            "INFO",
            "WARNING",
            "ERROR",
        ],
    )

    return parser


def main() -> int:

    args = build_parser().parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format=(
            "%(asctime)s "
            "%(levelname)s "
            "%(name)s: "
            "%(message)s"
        ),
    )

    try:
        return run_scan(args)

    except KeyboardInterrupt:
        LOG.warning("ACE scan interrupted.")

        return 130

    except Exception:
        LOG.exception("ACE scanner failed.")

        return 1


if __name__ == "__main__":
    sys.exit(main())