import io
import os
import re
from datetime import datetime, timezone
import pandas as pd
import requests

PRODUCT_PAGE_URL = (
    "https://www.ishares.com/uk/individual/en/products/251394/"
    "ishares-msci-world-islamic-ucits-etf?switchLocale=y&siteEntryPassthrough=true"
)

BASE_ISHARES_AJAX_URL = (
    "https://www.ishares.com/uk/individual/en/products/251394/"
    "ishares-msci-world-islamic-ucits-etf/1506575576011.ajax"
)

# Fallback historical dates seen on the iShares "AS OF" dropdown (YYYYMMDD)
FALLBACK_HISTORICAL_DATES = [
    "20251231",
    "20260930",
    "20261130",
    "20261203",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,text/plain,application/vnd.ms-excel,text/html,*/*;q=0.8",
    "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
    "Referer": PRODUCT_PAGE_URL,
    "Connection": "keep-alive",
}

DATA_DIR = "data"
HISTORY_DIR = os.path.join(DATA_DIR, "history")


def create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    try:
        session.get(PRODUCT_PAGE_URL, timeout=30)
    except Exception as exc:
        print(f"Warm-up request note: {exc}")
    return session


def discover_dropdown_dates(session: requests.Session) -> list[str]:
    """Attempt to extract YYYYMMDD dates from the iShares product page HTML."""
    found_dates: set[str] = set(FALLBACK_HISTORICAL_DATES)
    try:
        resp = session.get(PRODUCT_PAGE_URL, timeout=30)
        if resp.status_code == 200:
            html = resp.text
            # Match 8-digit dates in option values or asOfDate params
            for m in re.findall(r"(?:asOfDate=|value=[\"']?)(202[4-9][01][0-9][0-3][0-9])", html):
                found_dates.add(m)
            # Match dates like 03/Dec/2026 or 30/Sept/2026
            for m in re.findall(r"\b([0-9]{1,2}/(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)/202[4-9])\b", html):
                cleaned = m.replace("Sept", "Sep")
                try:
                    dt = datetime.strptime(cleaned, "%d/%b/%Y")
                    found_dates.add(dt.strftime("%Y%m%d"))
                except ValueError:
                    pass
    except Exception as exc:
        print(f"Date discovery note: {exc}")
    return sorted(found_dates)


def _extract_as_of_date(lines: list[str], as_of_yyyymmdd: str | None) -> str:
    if as_of_yyyymmdd:
        default_date = datetime.strptime(as_of_yyyymmdd, "%Y%m%d").strftime("%Y-%m-%d")
    else:
        default_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for line in lines[:30]:
        if any(k in line for k in ("Fund Holdings as of", "Holdings as of", "As of")):
            match = re.search(r"([0-9]{1,2}[/-][A-Za-z]{3,4}[/-][0-9]{4})", line)
            if match:
                date_str = match.group(1).replace("-", "/").replace("Sept", "Sep")
                for fmt in ("%d/%b/%Y", "%d/%B/%Y"):
                    try:
                        return datetime.strptime(date_str, fmt).strftime("%Y-%m-%d")
                    except ValueError:
                        continue
            match_iso = re.search(r"([0-9]{4}-[0-9]{2}-[0-9]{2})", line)
            if match_iso:
                return match_iso.group(1)

    return default_date


def parse_raw_holdings(
    content: bytes,
    as_of_yyyymmdd: str | None = None,
    override_date: str | None = None,
) -> tuple[pd.DataFrame, str]:
    """Parse raw CSV, TSV, semicolon-delimited, HTML table, or Excel bytes from iShares."""
    raw_text = content.decode("utf-8-sig", errors="replace")
    lines = raw_text.splitlines()
    as_of_date = override_date or _extract_as_of_date(lines, as_of_yyyymmdd)

    # 1. Try delimited text formats first
    for idx, line in enumerate(lines):
        normalized = line.replace('"', "").replace("'", "")
        for sep in (",", "\t", ";"):
            cols = [c.strip() for c in normalized.split(sep)]
            if "Ticker" in cols and "Name" in cols:
                body = "\n".join(lines[idx:])
                df = pd.read_csv(io.StringIO(body), sep=sep)
                return _clean_holdings_df(df, as_of_date), as_of_date

    # 2. Try HTML table fallback
    snippet = raw_text[:4096].lower()
    if "<table" in snippet or "<html" in snippet:
        try:
            tables = pd.read_html(io.BytesIO(content))
            for tbl in tables:
                cols = [str(c).strip() for c in tbl.columns]
                if "Ticker" in cols and "Name" in cols:
                    return _clean_holdings_df(tbl, as_of_date), as_of_date
        except Exception:
            pass

    # 3. Try Excel fallback
    for engine in ("openpyxl", "xlrd"):
        try:
            xls_df = pd.read_excel(io.BytesIO(content), engine=engine)
            for r_idx, row in xls_df.iterrows():
                vals = [str(v).strip() for v in row.values]
                if "Ticker" in vals and "Name" in vals:
                    sub = xls_df.iloc[r_idx + 1 :].copy()
                    sub.columns = vals
                    return _clean_holdings_df(sub, as_of_date), as_of_date
        except Exception:
            continue

    preview = " | ".join(lines[:5])[:250]
    raise ValueError(f"Could not locate holdings table header (asOfDate={as_of_yyyymmdd}). Preview: {preview}")


def _clean_holdings_df(df: pd.DataFrame, as_of_date: str) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    if "Ticker" not in df.columns or "Name" not in df.columns:
        raise ValueError(f"Missing Ticker/Name columns. Found: {list(df.columns)}")

    df = df.dropna(subset=["Ticker", "Name"]).copy()
    invalid_tickers = {"", "-", "nan", "NaN", "None", "null"}
    df = df[~df["Ticker"].astype(str).str.strip().isin(invalid_tickers)].copy()

    numeric_cols = [
        "Weight (%)",
        "Price",
        "Shares",
        "Market Value",
        "Notional Value",
        "Nominal",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = (
                df[col]
                .astype(str)
                .str.replace(r"\b(USD|EUR|GBP|JPY|CHF)\b", "", regex=True)
                .str.replace(",", "", regex=False)
                .str.replace("%", "", regex=False)
                .str.strip()
            )
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    df["As_Of_Date"] = as_of_date
    return df


def fetch_and_parse(
    as_of_yyyymmdd: str | None = None,
    session: requests.Session | None = None,
) -> tuple[pd.DataFrame, str]:
    sess = session or create_session()
    last_error: Exception | None = None

    for file_type in ("csv", "xls"):
        params = {
            "fileType": file_type,
            "fileName": "ISWD_holdings",
            "dataType": "fund",
        }
        if as_of_yyyymmdd:
            params["asOfDate"] = as_of_yyyymmdd

        resp = sess.get(BASE_ISHARES_AJAX_URL, params=params, timeout=30)
        if resp.status_code != 200:
            last_error = ValueError(f"HTTP {resp.status_code} for asOfDate={as_of_yyyymmdd}, fileType={file_type}")
            continue

        try:
            df, as_of_date = parse_raw_holdings(resp.content, as_of_yyyymmdd=as_of_yyyymmdd)
            if not df.empty:
                return df, as_of_date
        except Exception as exc:
            last_error = exc

    raise ValueError(str(last_error) if last_error else f"Failed to fetch asOfDate={as_of_yyyymmdd}")


def save_snapshot(df: pd.DataFrame, date_str: str, update_latest: bool = False) -> str:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    snapshot_path = os.path.join(HISTORY_DIR, f"{date_str}.csv")
    df.to_csv(snapshot_path, index=False)
    if update_latest:
        latest_path = os.path.join(DATA_DIR, "latest_holdings.csv")
        df.to_csv(latest_path, index=False)
    return snapshot_path


def sync_all_holdings() -> list[str]:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    session = create_session()
    saved_dates: list[str] = []

    target_codes = discover_dropdown_dates(session)
    for code in target_codes:
        formatted = datetime.strptime(code, "%Y%m%d").strftime("%Y-%m-%d")
        snap_file = os.path.join(HISTORY_DIR, f"{formatted}.csv")
        if os.path.exists(snap_file):
            saved_dates.append(formatted)
            continue
        try:
            df_hist, parsed_date = fetch_and_parse(code, session=session)
            save_snapshot(df_hist, parsed_date, update_latest=False)
            saved_dates.append(parsed_date)
            print(f"Saved {len(df_hist)} holdings -> {parsed_date}")
        except Exception as exc:
            print(f"Warning: Could not fetch {code}: {exc}")

    # Attempt current/unfiltered latest holdings
    try:
        df_latest, latest_date = fetch_and_parse(None, session=session)
        save_snapshot(df_latest, latest_date, update_latest=True)
        if latest_date not in saved_dates:
            saved_dates.append(latest_date)
        print(f"Updated latest holdings ({len(df_latest)} rows) -> {latest_date}")
    except Exception as exc:
        print(f"Warning: Could not fetch unfiltered latest holdings: {exc}")
        if saved_dates:
            latest_known = sorted(saved_dates)[-1]
            latest_df = pd.read_csv(os.path.join(HISTORY_DIR, f"{latest_known}.csv"))
            latest_df.to_csv(os.path.join(DATA_DIR, "latest_holdings.csv"), index=False)

    if not saved_dates:
        raise RuntimeError(
            "Unable to download holdings from iShares automatically (likely blocked by iShares WAF on runner IP). "
            "Upload/commit CSV files manually via the Streamlit dashboard or run from a local network."
        )

    return sorted(saved_dates)


if __name__ == "__main__":
    sync_all_holdings()
