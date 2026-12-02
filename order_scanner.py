import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests

from categories import category_enabled

try:
    import yfinance as yf
except Exception:
    yf = None

try:
    from pypdf import PdfReader
except Exception:
    PdfReader = None


BASE_DIR = Path(__file__).resolve().parent
ALERTS_FILE = BASE_DIR / "alerts.json"
STATE_FILE = BASE_DIR / "order_state.json"

IST = ZoneInfo("Asia/Kolkata")
CATEGORY = "order_wins"
LOOKBACK_DAYS = 2
MAX_STATE = 5000
MAX_PDF_BYTES = 12 * 1024 * 1024
MAX_PDF_PAGES = 30
NSE_BASE_URL = "https://www.nseindia.com"

BOT_TOKEN = os.getenv("RESULTS_TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("RESULTS_TELEGRAM_CHAT_ID", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "application/json, text/plain, */*",
}

# NSE order announcement wording.
# The text is normalised before matching, so literal "(s)" variations
# such as order(s)/contract(s) are recognised.
EXACT_ORDER_ANNOUNCEMENT = re.compile(
    r"\bbagging\s*/\s*receiving\s+of\s+orders?\s*/\s*contracts?\b",
    re.I,
)

# Strong order-win and contract-win announcement patterns.
ORDER_WIN_PATTERNS = [
    # NSE categories
    re.compile(
        r"\bawarding\s+of\s+orders?\s*/\s*contracts?\b",
        re.I,
    ),
    re.compile(
        r"\baward\s+of\s+orders?\s*/\s*contracts?\b",
        re.I,
    ),
    re.compile(
        r"\bawarding\s+orders?\s*/\s*contracts?\b",
        re.I,
    ),

    # Contract wins
    re.compile(r"\bcontract\s+won\b", re.I),
    re.compile(r"\bcontract\s+awarded\b", re.I),
    re.compile(r"\bawarded\s+(?:a\s+|an\s+)?contract\b", re.I),
    re.compile(r"\baward(?:ed)?\s+(?:a\s+|an\s+)?project\b", re.I),

    # Securing orders and contracts
    re.compile(
        r"\bsecures?\s+(?:a\s+|an\s+|the\s+)?"
        r"(?:new\s+)?(?:multi[\s-]?year\s+)?"
        r"(?:multi[\s-]?million[\s-]?\w*\s+)?"
        r"(?:order|contract|project|work)\b",
        re.I,
    ),
    re.compile(
        r"\bsecured?\s+new\s+business\b",
        re.I,
    ),

    # Receiving orders
    re.compile(
        r"\b(?:receives?|received)\s+"
        r"(?:a\s+|an\s+|the\s+)?"
        r"(?:new\s+)?(?:purchase\s+|work\s+)?"
        r"(?:order|contract|work\s+order)\b",
        re.I,
    ),
    re.compile(
        r"\breceives?\s+(?:a\s+)?work\s+order\b",
        re.I,
    ),
    re.compile(
        r"\breceives?\s+(?:a\s+)?purchase\s+order\b",
        re.I,
    ),

    # New orders and contracts
    re.compile(
        r"\bnew\s+(?:purchase\s+|work\s+)?"
        r"(?:order|contract)\b",
        re.I,
    ),
    re.compile(r"\bwork\s+order\b", re.I),
    re.compile(r"\bpurchase\s+order\b", re.I),

    # LOA and LOI
    re.compile(r"\bletter\s+of\s+award\b|\bLOA\b", re.I),
    re.compile(r"\bletter\s+of\s+intent\b|\bLOI\b", re.I),

    # Project awards
    re.compile(r"\bproject\s+awarded\b", re.I),
    re.compile(r"\bproject\s+award\b", re.I),

    # Fortune 500 contract wins
    re.compile(
        r"\bFortune\s*500\b.{0,150}\bcontract\b|"
        r"\bcontract\b.{0,150}\bFortune\s*500\b",
        re.I,
    ),

    # Bags order / bags contract
    re.compile(
        r"\bbags?\s+(?:a\s+|an\s+|new\s+)?"
        r"(?:order|contract)\b",
        re.I,
    ),

    # Order wins
    re.compile(r"\border\s+win\b", re.I),
    re.compile(r"\border\s+booked\b", re.I),

    # Contract execution and signing
    re.compile(
        r"\bexecutes?\s+(?:a\s+|an\s+)?contract\b",
        re.I,
    ),
    re.compile(
        r"\bsigns?\s+(?:a\s+|an\s+)?contract\b",
        re.I,
    ),

    # Multi-year contracts
    re.compile(
        r"\bmulti[\s-]?year\b.{0,120}\bcontract\b",
        re.I,
    ),

    # Export orders
    re.compile(r"\bexport\s+order\b", re.I),
]

# Generic agreement terms require a new-business action nearby.
GENERIC_ORDER_TERMS = re.compile(
    r"\b(?:"
    r"supply\s+agreement|"
    r"EPC\s+contract|"
    r"annual\s+maintenance\s+contract|"
    r"AMC|"
    r"manufacturing\s+contract|"
    r"long[\s-]?term\s+agreement|"
    r"contract\s+value"
    r")\b",
    re.I,
)

NEW_BUSINESS_ACTION = re.compile(
    r"\b(?:"
    r"awarded|award|"
    r"secured|secures|"
    r"received|receives|"
    r"bagged|bags|"
    r"won|wins|"
    r"selected|"
    r"appointed|"
    r"engaged|"
    r"entered\s+into|"
    r"signs?|signed|"
    r"executes?|executed|"
    r"placed|"
    r"granted|"
    r"acquired"
    r")\b",
    re.I,
)

MONEY = re.compile(
    r"(?:₹|\bRs\.?|\bINR)\s*([0-9][0-9,]*(?:\.\d+)?)\s*"
    r"(crores?|crs?|lakhs?|lacs?|millions?|mn)?",
    re.I,
)

ORDER_FOLDER_ID = "orders"

SUBFOLDERS = [
    {"id": "very-big", "name": "Very big orders"},
    {"id": "big", "name": "Big orders"},
    {"id": "medium", "name": "Medium orders"},
    {"id": "small", "name": "Small orders"},
]

_fundamentals_cache = {}
_pdf_session = None


def now_ist():
    return datetime.now(IST).isoformat(timespec="seconds")


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as temp:
            json.dump(
                data,
                temp,
                indent=1,
                ensure_ascii=False,
                allow_nan=False,
            )
            temp.write("\n")
            temp_path = temp.name

        os.replace(temp_path, path)

    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def load_alerts():
    """Load alerts.json without overwriting an unreadable file."""
    try:
        data = json.loads(ALERTS_FILE.read_text(encoding="utf-8"))

    except FileNotFoundError:
        data = {}

    except (json.JSONDecodeError, OSError) as error:
        raise SystemExit(
            f"alerts.json unreadable, not touching it: {error}"
        )

    if isinstance(data, list):
        data = {"alerts": data}

    if not isinstance(data, dict):
        raise SystemExit(
            "alerts.json has an unexpected format, not touching it."
        )

    if not isinstance(data.get("alerts"), list):
        data["alerts"] = []

    return data


def ensure_order_folders(data):
    """Ensure the app's Orders folder has all four size subfolders."""
    folders = data.get("folders")

    if not isinstance(folders, list):
        folders = []
        data["folders"] = folders

    for folder in folders:
        if not isinstance(folder, dict):
            continue

        if folder.get("id") != ORDER_FOLDER_ID:
            continue

        existing = folder.setdefault("subfolders", [])

        if not isinstance(existing, list):
            existing = []
            folder["subfolders"] = existing

        known = {
            sub.get("id")
            for sub in existing
            if isinstance(sub, dict)
        }

        for sub in SUBFOLDERS:
            if sub["id"] not in known:
                existing.append(dict(sub))

        return

    folders.append({
        "id": ORDER_FOLDER_ID,
        "name": "Orders",
        "subfolders": [dict(sub) for sub in SUBFOLDERS],
    })


def load_state():
    try:
        value = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

        return value if isinstance(value, list) else None

    except FileNotFoundError:
        return None

    except (json.JSONDecodeError, OSError) as error:
        print(
            "Order state could not be read; "
            f"treating as empty state: {error}"
        )
        return []


def _amount_to_crore(number_text, unit_text=""):
    try:
        number = float(str(number_text).replace(",", ""))

    except (TypeError, ValueError):
        return None

    unit = (unit_text or "").lower().strip()

    if unit.startswith("cr"):
        return number

    if unit.startswith(("lak", "lac")):
        return number / 100

    if unit.startswith(("mn", "million")):
        return number / 10

    if unit in ("bn", "billion"):
        return number * 100

    return None


ORDER_AMOUNT = re.compile(
    r"(?:(?:₹|\bRs\.?|\bINR)\s*)?"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
    r"(crores?|crs?|cr|lakhs?|lacs?|millions?|mn|billions?|bn)\b",
    re.I,
)

INR_AMOUNT = re.compile(
    r"(?:₹|\bRs\.?|\bINR)\s*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
    r"(crores?|crs?|cr|lakhs?|lacs?|millions?|mn|billions?|bn)?\b",
    re.I,
)

ORDER_CONTEXT = re.compile(
    r"\b(order\s+(?:value|worth|size|valued|amounting|of|for)|"
    r"value\s+of\s+(?:the\s+)?order|"
    r"contract\s+(?:value|worth|valued|amounting)|"
    r"aggregat(?:e|ing|es|ed)\s+(?:to|of)|"
    r"purchase\s+order|work\s+order|letter\s+of\s+award|LOA|"
    r"broad\s+consideration|consideration\s+or\s+size|"
    r"size\s+of\s+(?:the\s+)?order|order\s*/\s*contract)\b",
    re.I,
)

AGGREGATE_ORDER_AMOUNT = re.compile(
    r"\b(?:orders?|contracts?)\s+(?:total(?:l?ing|s)?|aggregat(?:ing|ed|es?)|worth|amounting|valued)\s*(?:to|at|of)?\s*"
    r"(?:approximately\s+|approx\.?\s+)?"
    r"(?:₹|\bRs\.?|\bINR)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*"
    r"(crores?|crs?|cr|lakhs?|lacs?|millions?|mn|billions?|bn)\b",
    re.I,
)

ORDER_SIZE_ROW = re.compile(
    r"(?:broad\s+consideration|consideration\s+or\s+size|"
    r"broad\s+consideration\s+or\s+size|"
    r"size\s+of\s+(?:the\s+)?order(?:\s*/\s*contract)?|"
    r"order\s*/\s*contract\s+value)",
    re.I,
)


def _inr_amount_to_crore(number_text, unit_text=""):
    """Convert an explicitly INR-denominated amount to crore."""
    try:
        number = float(str(number_text).replace(",", ""))

    except (TypeError, ValueError):
        return None

    unit = (unit_text or "").lower().strip()

    if unit.startswith("cr"):
        value = number

    elif unit.startswith(("lak", "lac")):
        value = number / 100

    elif unit.startswith(("mn", "million")):
        value = number / 10

    elif unit.startswith(("bn", "billion")):
        value = number * 100

    else:
        value = number / 10_000_000

    return round(value, 2) if value > 0 else None


def _first_inr_amount(text):
    """Return the first explicit INR amount in a short order-value passage."""
    for match in INR_AMOUNT.finditer(text or ""):
        value = _inr_amount_to_crore(
            match.group(1),
            match.group(2) or "",
        )

        if value is not None:
            return value

    return None


def order_value_crore(text):
    """Extract an order value from announcement text or NSE Annexure tables."""
    if not text:
        return None

    raw = str(text).replace("\u00a0", " ")
    flat = re.sub(r"\s+", " ", raw).strip()

    if not flat:
        return None

    # Prefer an explicitly stated aggregate over individual contract amounts.
    aggregates = {
        _inr_amount_to_crore(match.group(1), match.group(2))
        for match in AGGREGATE_ORDER_AMOUNT.finditer(flat)
    }
    aggregates.discard(None)
    if len(aggregates) == 1:
        return aggregates.pop()
    if len(aggregates) > 1:
        return None

    for label in ORDER_SIZE_ROW.finditer(flat):
        window = flat[label.end():label.end() + 900]
        value = _first_inr_amount(window)

        if value is not None:
            return value

    for context in ORDER_CONTEXT.finditer(flat):
        before = flat[
            max(0, context.start() - 180):context.start()
        ]

        after = flat[
            context.end():context.end() + 700
        ]

        value = (
            _first_inr_amount(after)
            or _first_inr_amount(before)
        )

        if value is not None:
            return value

    for match in INR_AMOUNT.finditer(flat):
        following = flat[match.end():match.end() + 180]

        if ORDER_CONTEXT.search(following):
            value = _inr_amount_to_crore(
                match.group(1),
                match.group(2) or "",
            )

            if value is not None:
                return value

    return None


def normalize_nse_pdf_url(raw_url):
    """Convert NSE attachment paths into a directly usable HTTPS URL."""
    raw_url = str(raw_url or "").strip()

    if not raw_url:
        return ""

    url = urljoin(NSE_BASE_URL + "/", raw_url)
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""

    host = (parsed.hostname or "").lower()

    if host == "nseindia.com" or host.endswith(".nseindia.com"):
        url = parsed._replace(scheme="https").geturl()

    return url


def _get_pdf_session():
    """NSE session with cookies, so PDF downloads look like browser requests."""
    global _pdf_session

    if _pdf_session is None:
        session = requests.Session()
        session.headers.update(HEADERS)

        try:
            session.get(NSE_BASE_URL, timeout=20)
        except Exception:
            pass

        _pdf_session = session

    return _pdf_session


def extract_pdf_text(pdf_url):
    """
    Download and extract text from an NSE PDF.

    Returns (text, status). Never raises, so one bad PDF cannot stop the scan.
    The status explains what happened and is saved on the alert.
    """
    if not pdf_url:
        return "", "PDF not read: this announcement has no exchange PDF link."

    if PdfReader is None:
        return "", (
            "PDF not read: pypdf is not installed. "
            "Add pypdf to requirements-orders.txt."
        )

    try:
        response = _get_pdf_session().get(
            pdf_url,
            headers={
                "Referer": NSE_BASE_URL + "/",
                "Accept": "application/pdf,*/*;q=0.8",
            },
            timeout=(10, 35),
            stream=True,
        )

        if response.status_code in (401, 403):
            return "", (
                f"Exchange refused the PDF download "
                f"(HTTP {response.status_code}). Open the filing from the link."
            )

        response.raise_for_status()

        chunks = []
        total = 0

        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue

            total += len(chunk)

            if total > MAX_PDF_BYTES:
                return "", (
                    "PDF is larger than the size limit. "
                    "Open the filing from the link."
                )

            chunks.append(chunk)

        content = b"".join(chunks)

        if not content.startswith(b"%PDF"):
            return "", (
                "The exchange returned a web page instead of a PDF. "
                "Open the filing from the link."
            )

        reader = PdfReader(BytesIO(content), strict=False)
        total_pages = len(reader.pages)

        pages = []

        for page in reader.pages[:MAX_PDF_PAGES]:
            try:
                pages.append(page.extract_text() or "")

            except Exception:
                continue

        text = "\n".join(pages).strip()

        if text:
            return text, (
                f"Extracted text from {min(total_pages, MAX_PDF_PAGES)} "
                "PDF page(s). Check the filing for tables or scanned pages."
            )

        return "", (
            f"PDF has {total_pages} page(s) with no selectable text. "
            "Open the filing."
        )

    except Exception as error:
        return "", (
            f"PDF download failed ({error.__class__.__name__}). "
            "Open the filing from the link."
        )


def attach_pdf(item):
    """
    Read the NSE PDF once per filing and store the text and status on the item.
    Safe to call more than once.
    """
    if "_pdf_status" in item:
        return

    link = normalize_nse_pdf_url(item.get("link"))
    text, status = extract_pdf_text(link)

    item["_pdf_text"] = text
    item["_pdf_status"] = status


def company_fundamentals(symbol):
    """Return Yahoo Finance NSE metrics; unavailable values remain None."""
    if yf is None or not symbol:
        return {}

    symbol = str(symbol).strip()

    if symbol in _fundamentals_cache:
        return dict(_fundamentals_cache[symbol])

    ticker = f"{symbol}.NS"
    result = {}

    try:
        info = yf.Ticker(ticker).info or {}

        def number(*keys, divisor=1):
            """Return the first valid numeric value among the given keys."""
            for key in keys:
                raw = info.get(key)

                try:
                    value = float(raw)

                    if value != value or value in (
                        float("inf"),
                        float("-inf"),
                    ):
                        continue

                    return round(value / divisor, 2)

                except (TypeError, ValueError, OverflowError):
                    continue

            return None

        result = {
            "current_price": number(
                "currentPrice",
                "regularMarketPrice",
            ),
            "market_cap_crore": number(
                "marketCap",
                divisor=10_000_000,
            ),
            "trailing_pe": number("trailingPE"),
            "price_to_book": number("priceToBook"),
            "fifty_two_week_high": number(
                "fiftyTwoWeekHigh"
            ),
            "fifty_two_week_low": number(
                "fiftyTwoWeekLow"
            ),
        }

    except Exception as error:
        print(
            f"Company fundamentals lookup failed for {ticker}: {error}"
        )

    _fundamentals_cache[symbol] = result

    return dict(result)


def market_cap_crore(symbol):
    """Return market capitalisation in crore, or None."""
    return company_fundamentals(symbol).get(
        "market_cap_crore"
    )


def size_folder(order_crore, mcap_crore):
    """Return (size folder, order value as percentage of market cap)."""
    if (
        order_crore is None
        or not mcap_crore
        or mcap_crore <= 0
    ):
        return "undisclosed", None

    percent = order_crore / mcap_crore * 100

    if percent > 50:
        folder = "very-big"

    elif percent >= 25:
        folder = "big"

    elif percent >= 15:
        folder = "medium"

    else:
        folder = "small"

    return folder, round(percent, 2)


def fetch_nse(start, end):
    session = requests.Session()

    session.headers.update({
        **HEADERS,
        "Referer": (
            "https://www.nseindia.com/"
            "companies-listing/corporate-filings-announcements"
        ),
    })

    session.get(
        "https://www.nseindia.com",
        timeout=20,
    )

    response = session.get(
        "https://www.nseindia.com/api/corporate-announcements",
        params={
            "index": "equities",
            "from_date": start.strftime("%d-%m-%Y"),
            "to_date": end.strftime("%d-%m-%Y"),
        },
        timeout=20,
    )

    response.raise_for_status()
    rows = response.json()

    if not isinstance(rows, list):
        raise ValueError(
            "NSE returned an unexpected announcements response"
        )

    out = []

    for row in rows:
        key = (
            row.get("seq_id")
            or f"{row.get('symbol')}|{row.get('an_dt')}"
        )

        out.append({
            "id": f"NSE:{key}",
            "exchange": "NSE",
            "company": row.get("sm_name") or "",
            "symbol": row.get("symbol") or "",
            "title": row.get("desc") or "",
            "category": (
                row.get("category")
                or row.get("smIndustry")
                or ""
            ),
            "details": row.get("attchmntText") or "",
            "time": row.get("an_dt") or "",
            "link": row.get("attchmntFile") or "",
        })

    return out


def normalize_announcement_text(text):
    """
    Normalise NSE wording.

    Examples:
    order(s) becomes orders
    contract(s) becomes contracts
    order / contract becomes order/contract
    """
    text = str(text or "")

    text = re.sub(
        r"\(\s*s\s*\)",
        "s",
        text,
        flags=re.I,
    )

    text = re.sub(
        r"\s*/\s*",
        "/",
        text,
    )

    text = re.sub(
        r"\s+",
        " ",
        text,
    )

    return text.strip()


def _contains_order_win(text):
    """Check whether text contains a credible new-order announcement."""
    if not text:
        return False

    text = normalize_announcement_text(text)

    if EXACT_ORDER_ANNOUNCEMENT.search(text):
        return True

    for pattern in ORDER_WIN_PATTERNS:
        if pattern.search(text):
            return True

    # Generic agreement terms require a new-business action nearby.
    for match in GENERIC_ORDER_TERMS.finditer(text):
        start = max(0, match.start() - 180)
        end = min(len(text), match.end() + 180)

        context = text[start:end]

        if NEW_BUSINESS_ACTION.search(context):
            return True

    return False


def is_bagging(item):
    """
    Detect order wins from NSE title, category, details and PDF text.
    The PDF is read for every filing that could be an order, so the
    alert always records whether the PDF was read.
    """
    text = " ".join(
        str(item.get(key) or "")
        for key in (
            "title",
            "category",
            "details",
        )
    )

    if _contains_order_win(text):
        attach_pdf(item)
        return True

    # Only inspect PDFs for potentially relevant announcements.
    possible_order = re.search(
        r"\b(?:"
        r"order|contract|project|purchase|work|agreement|"
        r"Fortune\s*500|EPC|AMC"
        r")\b",
        text,
        re.I,
    )

    if not possible_order:
        return False

    attach_pdf(item)

    pdf_text = item.get("_pdf_text") or ""

    if pdf_text:
        combined = text + "\n" + pdf_text

        if _contains_order_win(combined):
            return True

    return False


def build_alert(item):
    attach_pdf(item)

    source_link = normalize_nse_pdf_url(
        item.get("link")
    )

    announcement_text = (
        f"{item.get('title', '')}\n"
        f"{item.get('details', '')}"
    )

    pdf_text = item.get("_pdf_text") or ""
    pdf_status = item.get("_pdf_status") or ""

    order_crore = order_value_crore(
        announcement_text
    )

    if order_crore is None and pdf_text:
        order_crore = order_value_crore(pdf_text)

    fundamentals = company_fundamentals(
        item.get("symbol")
    )

    mcap_crore = fundamentals.get(
        "market_cap_crore"
    )

    folder, percent = size_folder(
        order_crore,
        mcap_crore,
    )

    size_names = {
        "very-big": "VERY BIG ORDER",
        "big": "BIG ORDER",
        "medium": "MEDIUM ORDER",
        "small": "SMALL ORDER",
        "undisclosed": "UNDISCLOSED",
    }

    return {
        "id": "order-" + item["id"],
        "source_id": item["id"],
        "category": CATEGORY,
        "folder": ORDER_FOLDER_ID,
        "subfolder": folder,
        "order_size": size_names[folder],
        "announcement_category": (
            item.get("category") or ""
        ),
        "exchange": item["exchange"],
        "company": item["company"],
        "symbol": item["symbol"],
        "title": item["title"],
        "details": item["details"],
        "order_value_crore": (
            round(order_crore, 2)
            if order_crore is not None
            else None
        ),
        "current_price": fundamentals.get("current_price"),
        "market_cap_crore": (
            round(mcap_crore, 2)
            if mcap_crore is not None
            else None
        ),
        "order_percent_of_mcap": percent,
        "trailing_pe": fundamentals.get("trailing_pe"),
        "price_to_book": fundamentals.get("price_to_book"),
        "fifty_two_week_high": fundamentals.get(
            "fifty_two_week_high"
        ),
        "fifty_two_week_low": fundamentals.get(
            "fifty_two_week_low"
        ),
        "time": item["time"],
        "link": source_link,
        "pdf_text_extracted": bool(pdf_text),
        "pdf_text_status": pdf_status,
        "detected_at": now_ist(),
        "telegram_notified": False,
    }


def send_telegram(alert):
    if not BOT_TOKEN or not CHAT_ID:
        print(
            "Telegram secrets not configured. Notification skipped."
        )
        return False

    value = alert.get("order_value_crore")

    value_text = (
        f"₹{value:,.2f} crore"
        if value is not None
        else "Not disclosed"
    )

    price = alert.get("current_price")

    price_text = (
        f"₹{price:,.2f}"
        if price is not None
        else "Not available"
    )

    percent = alert.get(
        "order_percent_of_mcap"
    )

    percent_text = (
        f"{percent:.2f}% of market cap"
        if percent is not None
        else "Not available"
    )

    message = (
        "SHARE SANKET - ORDER WIN\n\n"
        f"Company: {alert['company']} ({alert['symbol']})\n"
        f"Exchange: {alert['exchange']}\n"
        f"Current price: {price_text}\n"
        f"Announcement: {alert['title']}\n"
        f"Order value: {value_text}\n"
        f"Size: {alert.get('order_size') or 'UNDISCLOSED'} "
        f"({percent_text})\n"
        f"Filed: {alert['time'] or 'Not Available'}\n\n"
        f"{alert['link']}\n\n"
        "For information only. Not investment advice."
    )

    try:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": CHAT_ID,
                "text": message,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )

        response.raise_for_status()

        return bool(
            response.json().get("ok")
        )

    except requests.RequestException as error:
        print(
            f"Telegram notification failed: {error}"
        )
        return False


def is_order_alert(alert):
    return (
        isinstance(alert, dict)
        and (
            alert.get("category") == CATEGORY
            or alert.get("folder") == ORDER_FOLDER_ID
        )
    )


def main():
    today = datetime.now(IST).date()
    start = today - timedelta(days=LOOKBACK_DAYS)

    data = load_alerts()
    ensure_order_folders(data)

    old_alerts = data["alerts"]

    # Remove obsolete fundamentals from legacy order records.
    obsolete_fields = (
        "forward_pe",
        "trailing_eps",
        "enterprise_value",
        "sector",
        "industry",
    )

    for old_alert in old_alerts:
        if is_order_alert(old_alert):
            for field in obsolete_fields:
                old_alert.pop(field, None)

    state = load_state()
    first_run = state is None

    # Existing app IDs are authoritative.
    seen = set(state or [])
    old_orders_by_source = {}

    for alert in old_alerts:
        if (
            is_order_alert(alert)
            and alert.get("source_id")
        ):
            old_orders_by_source[
                str(alert["source_id"])
            ] = alert

            seen.add(str(alert["source_id"]))

    try:
        fetched = fetch_nse(
            start,
            today,
        )

        if not isinstance(fetched, list):
            raise ValueError(
                "NSE returned an invalid response"
            )

        print(
            f"NSE: {len(fetched)} announcements"
        )

    except Exception as error:
        print(
            "NSE scan failed; previous NSE orders "
            f"will be retained: {error}"
        )

        fetched = []

    # Preserve every existing alert.
    retained_alerts = list(old_alerts)

    new_order_alerts = []
    newly_seen_ids = set()

    recovered_orders = 0
    matched_orders = 0

    for item in fetched:
        source_id = item.get("id")

        if not source_id:
            continue

        if not is_bagging(item):
            continue

        source_id = str(source_id)

        if source_id in newly_seen_ids:
            continue

        newly_seen_ids.add(source_id)
        matched_orders += 1

        existing = old_orders_by_source.get(
            source_id
        )

        if existing is not None:
            refreshed = build_alert(item)

            for key, value in refreshed.items():
                if key in (
                    "telegram_notified",
                    "telegram_notified_at",
                    "detected_at",
                ):
                    continue

                if value not in (None, "", []):
                    existing[key] = value

            continue

        # Restore an alert missing from alerts.json
        # without sending another Telegram notification.
        if source_id in seen:
            recovered = build_alert(item)

            recovered["telegram_notified"] = True
            recovered["recovered_from_state"] = True

            new_order_alerts.append(recovered)
            recovered_orders += 1

            continue

        # First run establishes a baseline.
        if first_run:
            continue

        new_order_alerts.append(
            build_alert(item)
        )

    # Notify only genuinely new alerts.
    sent = 0

    if category_enabled(CATEGORY):
        for alert in new_order_alerts:
            if alert.get("recovered_from_state"):
                continue

            if send_telegram(alert):
                alert["telegram_notified"] = True
                alert["telegram_notified_at"] = now_ist()
                sent += 1

    else:
        print(
            "order_wins is off in preferences.json: "
            "saved, not sent."
        )

    # New/recovered orders appear first.
    data["alerts"] = (
        new_order_alerts + retained_alerts
    )

    data["updated"] = now_ist()

    # Save app feed before advancing scanner state.
    save_json(
        ALERTS_FILE,
        data,
    )

    seen.update(newly_seen_ids)

    save_json(
        STATE_FILE,
        sorted(seen)[-MAX_STATE:],
    )

    print("--------------------------------")
    print("SHARE SANKET ORDER SCANNER")
    print("--------------------------------")

    print(
        f"Matching order announcements: {matched_orders}"
    )

    print(
        "New order alerts: "
        f"{len(new_order_alerts) - recovered_orders}"
    )

    print(
        f"Recovered missing orders: {recovered_orders}"
    )

    print(
        f"Telegram messages sent: {sent}"
    )

    displayed_orders = sum(
        1
        for alert in data["alerts"]
        if is_order_alert(alert)
    )

    print(
        f"Orders currently displayed: {displayed_orders}"
    )

    if first_run:
        print(
            "Initial baseline completed; existing "
            "announcements were not notified."
        )

    print("Order scanner completed.")


if __name__ == "__main__":
    main()