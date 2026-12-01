#!/usr/bin/env python3
"""Collect NSE Bulk Deals and Block Deals into a persistent JSONL history.

Modes:
  once      Fetch the current NSE live snapshot once.
  loop      Poll the live snapshot during NSE market hours (default: every 5 min).
  reconcile Fetch NSE historical archive records for a date or date range.

The script deliberately does not invent a current market price. NSE deal rows
normally contain the deal price, not a live quote; quote enrichment can be added
as a separately validated source later.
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
import time
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:  # Optional, but usually handles NSE's browser checks better.
    from curl_cffi import requests as curl_requests  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    curl_requests = None

IST = ZoneInfo("Asia/Kolkata")
NSE_HOME = "https://www.nseindia.com/"
NSE_OPTION_CHAIN = "https://www.nseindia.com/option-chain"
LIVE_URL = "https://www.nseindia.com/api/snapshot-capital-market-largedeal"
HISTORICAL_URL = "https://www.nseindia.com/api/historicalOR/bulk-block-short-deals"

DEFAULT_DATA_DIR = Path(os.environ.get("MARKET_ACTIVITY_DATA_DIR", "data/market-activity"))
LOG = logging.getLogger("market_activity")

# NSE has changed field labels over time. Match case-insensitively after
# removing punctuation, and retain the original NSE object in `raw`.
ALIASES = {
    "symbol": ("symbol", "ticker", "security", "securitysymbol"),
    "company": ("name", "company", "companyname", "securityname"),
    "client": ("clientname", "client", "clientname1", "client_name"),
    "side": ("buysell", "buyorsell", "buy_sell", "transactiontype", "dealtype", "type"),
    "quantity": ("quantity", "qty", "tradedquantity", "noofshares", "shares"),
    "deal_price": ("watp", "weightedaveragetradedprice", "tradeprice", "dealprice", "price", "weightedaverageprice", "wap"),
    "deal_date": ("date", "tradedate", "dealdate", "businessdate"),
    "remarks": ("remarks", "remark", "description"),
    "exchange": ("exchange",),
}


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _first(row: dict[str, Any], names: Iterable[str]) -> Any:
    indexed = {_key(k): v for k, v in row.items()}
    for name in names:
        value = indexed.get(_key(name))
        if value not in (None, "", "-", "NA", "N/A"):
            return value
    return None


def _number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("₹", "")
    text = re.sub(r"[^0-9.\-]", "", text)
    if not text or text in {".", "-"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _date_text(value: Any, fallback: date) -> str:
    if value is None:
        return fallback.isoformat()
    text = str(value).strip()
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return text


def _stable_id(deal_type: str, normalized: dict[str, Any]) -> str:
    # Identity uses the deal's stable business fields, not JSON key ordering.
    parts = [
        deal_type,
        normalized.get("deal_date"),
        normalized.get("symbol"),
        normalized.get("client"),
        normalized.get("side"),
        normalized.get("quantity"),
        normalized.get("deal_price"),
    ]
    canonical = "|".join("" if p is None else str(p).strip().upper() for p in parts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_record(row: Any, deal_type: str, observed_at: str) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    fallback_date = datetime.now(IST).date()
    quantity = _number(_first(row, ALIASES["quantity"]))
    price = _number(_first(row, ALIASES["deal_price"]))
    normalized: dict[str, Any] = {
        "deal_type": deal_type,
        "deal_date": _date_text(_first(row, ALIASES["deal_date"]), fallback_date),
        "symbol": str(_first(row, ALIASES["symbol"]) or "").strip().upper() or None,
        "company": _first(row, ALIASES["company"]),
        "client": _first(row, ALIASES["client"]),
        "side": str(_first(row, ALIASES["side"]) or "").strip().upper() or None,
        "quantity": quantity,
        "deal_price": price,
        "deal_value": round(quantity * price, 2) if quantity is not None and price is not None else None,
        "current_price": None,
        "price_difference_percent": None,
        "activity_label": None,
        "remarks": _first(row, ALIASES["remarks"]),
        "exchange": _first(row, ALIASES["exchange"]) or "NSE",
        "first_seen_at": observed_at,
        "last_seen_at": observed_at,
        "sources": [],
        "raw": row,
    }
    side = (normalized["side"] or "").replace(" ", "")
    if side in {"BUY", "B", "PURCHASE"} or "BUY" in side:
        normalized["activity_label"] = "BUY-SIDE"
    elif side in {"SELL", "S", "SALE"} or "SELL" in side:
        normalized["activity_label"] = "SELL-SIDE"
    normalized["id"] = _stable_id(deal_type, normalized)
    # A record without any usable identifying business fields is likely an
    # unexpected response shape; do not save it as a bogus blank deal.
    if not normalized["symbol"] and not normalized["client"]:
        return None
    return normalized


class NSEClient:
    def __init__(self, timeout: int = 25, max_attempts: int = 5):
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.session: Any = None
        self._new_session()

    def _new_session(self) -> None:
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0.0.0 Safari/537.36"),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": NSE_HOME,
            "Connection": "keep-alive",
        }
        if curl_requests is not None:
            self.session = curl_requests.Session(impersonate="chrome124")
            self.session.headers.update(headers)
        else:
            self.session = requests.Session()
            self.session.headers.update(headers)
            retry = Retry(total=2, connect=2, read=2, backoff_factor=0.5,
                          status_forcelist=(429, 500, 502, 503, 504),
                          allowed_methods=frozenset(["GET"]))
            self.session.mount("https://", HTTPAdapter(max_retries=retry))
        # Warm NSE cookies before calling its JSON endpoints.
        for url in (NSE_HOME, NSE_OPTION_CHAIN):
            try:
                self.session.get(url, timeout=self.timeout)
            except Exception as exc:
                LOG.warning("NSE warm-up request failed for %s: %s", url, exc)

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout)
                if response.status_code in (401, 403, 404, 429, 500, 502, 503, 504):
                    raise requests.HTTPError(
                        f"HTTP {response.status_code} from {response.url}: {response.text[:250]}",
                        response=response,
                    )
                response.raise_for_status()
                try:
                    return response.json()
                except ValueError as exc:
                    raise RuntimeError(f"NSE returned non-JSON content: {response.text[:250]}") from exc
            except Exception as exc:
                last_error = exc
                LOG.warning("NSE request attempt %s/%s failed: %s", attempt, self.max_attempts, exc)
                if attempt < self.max_attempts:
                    if getattr(exc, "response", None) is not None and exc.response.status_code in (401, 403, 429, 503):
                        self._new_session()
                    time.sleep(min(30, (2 ** (attempt - 1)) + random.random()))
        raise RuntimeError(f"NSE request failed after {self.max_attempts} attempts: {last_error}")

    def live_snapshot(self) -> dict[str, Any]:
        result = self.get_json(LIVE_URL)
        if not isinstance(result, dict):
            raise RuntimeError(f"Unexpected live response type: {type(result).__name__}")
        return result

    def historical(self, mode: str, start: date, end: date) -> list[dict[str, Any]]:
        params = {
            "optionType": mode,
            "from": start.strftime("%d-%m-%Y"),
            "to": end.strftime("%d-%m-%Y"),
        }
        result = self.get_json(HISTORICAL_URL, params=params)
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            return [r for r in result["data"] if isinstance(r, dict)]
        if isinstance(result, list):
            return [r for r in result if isinstance(r, dict)]
        raise RuntimeError(f"Unexpected historical response shape for {mode}: {str(result)[:300]}")


class DealStore:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.bulk_path = self.data_dir / "bulk-deals.jsonl"
        self.block_path = self.data_dir / "block-deals.jsonl"
        self.status_path = self.data_dir / "source-status.json"
        self._ids: dict[str, set[str]] = {"bulk": set(), "block": set()}
        self._load_ids()

    def _load_ids(self) -> None:
        for kind, path in (("bulk", self.bulk_path), ("block", self.block_path)):
            if not path.exists():
                continue
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                        if record.get("id"):
                            self._ids[kind].add(record["id"])
                    except (json.JSONDecodeError, AttributeError):
                        LOG.warning("Skipping malformed history line in %s", path)

    def save_records(self, kind: str, records: list[dict[str, Any]], source: str) -> tuple[int, int]:
        path = self.bulk_path if kind == "bulk" else self.block_path
        new_records: list[dict[str, Any]] = []
        seen = self._ids[kind]
        for record in records:
            record.setdefault("sources", [])
            if source not in record["sources"]:
                record["sources"].append(source)
            if record["id"] in seen:
                continue
            seen.add(record["id"])
            new_records.append(record)
        if new_records:
            with path.open("a", encoding="utf-8") as handle:
                for record in new_records:
                    handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        return len(new_records), len(records)

    def write_status(self, status: dict[str, Any]) -> None:
        existing: dict[str, Any] = {}
        if self.status_path.exists():
            try:
                existing = json.loads(self.status_path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}
        existing.update(status)
        temp = self.status_path.with_suffix(".tmp")
        temp.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.status_path)


def _extract_list(snapshot: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = snapshot.get(key)
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    # Case-insensitive fallback for small response schema variations.
    for actual_key, actual_value in snapshot.items():
        if _key(actual_key) == _key(key) and isinstance(actual_value, list):
            return [item for item in actual_value if isinstance(item, dict)]
    raise RuntimeError(f"NSE live response is missing expected list '{key}'. Keys: {list(snapshot)[:30]}")


def collect_live(client: NSEClient, store: DealStore) -> dict[str, Any]:
    observed = datetime.now(IST).isoformat(timespec="seconds")
    snapshot = client.live_snapshot()
    mapping = (("BULK_DEALS_DATA", "bulk", "bulk_deals"),
               ("BLOCK_DEALS_DATA", "block", "block_deals"))
    summary: dict[str, Any] = {"observed_at": observed, "live_ok": True}
    for response_key, kind, label in mapping:
        raw_rows = _extract_list(snapshot, response_key)
        normalized = [r for row in raw_rows if (r := normalize_record(row, kind, observed))]
        added, received = store.save_records(kind, normalized, "live_snapshot")
        summary[f"{kind}_received"] = received
        summary[f"{kind}_new"] = added
        LOG.info("Live %s: received %d, added %d new records", label, received, added)
    store.write_status({"last_live_check": observed, "last_live_status": "success", **summary})
    return summary


def collect_historical(client: NSEClient, store: DealStore, start: date, end: date) -> dict[str, Any]:
    observed = datetime.now(IST).isoformat(timespec="seconds")
    summary: dict[str, Any] = {"historical_checked_at": observed, "historical_from": start.isoformat(),
                               "historical_to": end.isoformat()}
    for mode, kind in (("bulk_deals", "bulk"), ("block_deals", "block")):
        rows = client.historical(mode, start, end)
        normalized = [r for row in rows if (r := normalize_record(row, kind, observed))]
        added, received = store.save_records(kind, normalized, "historical_archive")
        summary[f"{kind}_historical_received"] = received
        summary[f"{kind}_historical_new"] = added
        LOG.info("Historical %s: received %d, added %d new records", mode, received, added)
    store.write_status({"last_historical_status": "success", **summary})
    return summary


def is_market_day(now: datetime) -> bool:
    return now.weekday() < 5


def in_market_hours(now: datetime) -> bool:
    current = now.timetz().replace(tzinfo=None)
    return dt_time(9, 15) <= current <= dt_time(15, 30)


def run_loop(client: NSEClient, store: DealStore, interval: int, once_outside: bool) -> None:
    LOG.info("Starting market-hours polling every %s seconds (Asia/Kolkata)", interval)
    while True:
        now = datetime.now(IST)
        if is_market_day(now) and in_market_hours(now):
            try:
                collect_live(client, store)
            except Exception as exc:
                LOG.exception("Live collection failed: %s", exc)
                store.write_status({"last_live_check": now.isoformat(timespec="seconds"),
                                    "last_live_status": "failed", "last_live_error": str(exc)})
            time.sleep(interval)
            continue
        if once_outside:
            LOG.info("Outside NSE market hours; taking one live snapshot as requested")
            collect_live(client, store)
            return
        # Sleep until next likely market open; re-check every 5 minutes.
        LOG.info("Outside market hours (%s); waiting", now.isoformat(timespec="minutes"))
        time.sleep(300)


def parse_date(value: str) -> date:
    return date.fromisoformat(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NSE Bulk & Block Deals collector")
    parser.add_argument("--mode", choices=("once", "loop", "reconcile"), default="once",
                        help="once=one live check; loop=poll during market hours; reconcile=historical archive")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR,
                        help="Persistent output directory (default: data/market-activity)")
    parser.add_argument("--interval", type=int, default=300,
                        help="Polling interval in seconds for --mode loop (default: 300)")
    parser.add_argument("--from-date", type=parse_date, default=None,
                        help="Historical start date YYYY-MM-DD (default: today)")
    parser.add_argument("--to-date", type=parse_date, default=None,
                        help="Historical end date YYYY-MM-DD (default: today)")
    parser.add_argument("--also-reconcile", action="store_true",
                        help="After a live check, also fetch today's historical archive")
    parser.add_argument("--once-outside-market", action="store_true",
                        help="With --mode loop, take one snapshot and exit if outside market hours")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level),
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    if args.interval < 30:
        LOG.error("Polling interval must be at least 30 seconds to avoid excessive NSE requests")
        return 2
    store = DealStore(args.data_dir)
    client = NSEClient()
    try:
        if args.mode == "once":
            collect_live(client, store)
            if args.also_reconcile:
                today = datetime.now(IST).date()
                collect_historical(client, store, today, today)
        elif args.mode == "loop":
            run_loop(client, store, args.interval, args.once_outside_market)
        else:
            start = args.from_date or datetime.now(IST).date()
            end = args.to_date or start
            if end < start:
                raise ValueError("--to-date cannot be earlier than --from-date")
            collect_historical(client, store, start, end)
        return 0
    except KeyboardInterrupt:
        LOG.info("Stopped by user")
        return 130
    except Exception as exc:
        LOG.exception("Market Activity run failed: %s", exc)
        store.write_status({"last_run_status": "failed", "last_run_error": str(exc),
                            "last_run_at": datetime.now(IST).isoformat(timespec="seconds")})
        return 1


if __name__ == "__main__":
    sys.exit(main())


