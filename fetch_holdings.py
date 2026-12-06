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

# Historical dates visible in the iShares "AS OF" dropdown (YYYYMMDD format)
HISTORICAL_AS_OF_DATES = [
    "20251231",  # 31/Dec/2025
    "20260930",  # 30/Sept/2026
    "20261130",  # 30/Nov/2026
    "20261203",  # 03/Dec/2026
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/vnd.ms-excel,text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Referer": PRODUCT_PAGE_URL,
}

DATA_DIR = "data"
HISTORY_DIR = os.path.join(DATA_DIR, "history")


def create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    try:
        session.get(PRODUCT_PAGE_URL, timeout=30)
    except Exception as e:
        print(f"Note: Initial product page warm-up request had issue: {e}")
    return session


def _extract_as_of_date(lines: list[str], as_of_yyyymmdd: str | None) -> str:
    if as_of_yyyymmdd:
        default_date = datetime.strptime(as_of_yyyymmdd, "%Y%m%d").strftime("%Y-%m-%d")
    else:
        default_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for line in lines[:25]:
        if "Fund Holdings as of" in line or "Holdings as of" in line or "As of" in line:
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


def _parse_delimited_text(raw_text: str, as_of_yyyymmdd: str | None) -> tuple[pd.DataFrame, str] | None:
    lines = raw_text.splitlines()
    as_of_date = _extract_as_of_date(lines, as_of_yyyymmdd)

    header_idx = None
    detected_sep = ","
    for i, line in enumerate(lines):
        normalized = line.replace('"', "").replace("'", "")
        parts_comma = [p.strip() for p in normalized.split(",")]
        parts_tab = [p.strip() for p in normalized.split("\t")]
        parts_semi = [p.strip() for p in normalized.split(";")]

        if "Ticker" in parts_comma and "Name" in parts_comma:
            header_idx = i
            detected_sep = ","
            break
        if "Ticker" in parts_tab and "Name" in parts_tab:
            header_idx = i
            detected_sep = "\t"
            break
        if "Ticker" in parts_semi and "Name" in parts_semi:
            header_idx = i
            detected_sep = ";"
            break

    if header_idx is None:
        return None

    body = "\n".join(lines[header_idx:])
    df = pd.read_csv(io.StringIO(body), sep=detected_sep)
    return df, as_of_date


def _parse_html_or_excel(content: bytes, as_of_yyyymmdd: str | None) -> tuple[pd.DataFrame, str] | None:
    default_date = (
        datetime.strptime(as_of_yyyymmdd, "%Y%m%d").strftime("%Y-%m-%d")
        if as_of_yyyymmdd
        else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    )

    # Try HTML tables first (sometimes .ajax or .xls returns an HTML table)
    text_sample = content[:4096].decode("utf-8", errors="ignore").lower()
    if "<table" in text_sample or "<html" in text_sample:
        try:
            tables = pd.read_html(io.BytesIO(content))
            for tbl in tables:
                cols = [str(c).strip() for c in tbl.columns]
                if "Ticker" in cols and "Name" in cols:
                    return tbl, default_date
        except Exception:
            pass

    # Try Excel formats if openpyxl/xlrd are installed
    for engine in ("openpyxl", "xlrd"):
        try:
            xls_df = pd.read_excel(io.BytesIO(content), engine=engine)
            # Find row containing 'Ticker' and 'Name'
            for idx, row in xls_df.iterrows():
                vals = [str(v).strip() for v in row.values]
                if "Ticker" in vals and "Name" in vals:
                    new_df = xls_df.iloc[idx + 1 :].copy()
                    new_df.columns = vals
                    return new_df, default_date
        except Exception:
            continue

    return None


def _clean_holdings_df(df: pd.DataFrame, as_of_date: str) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    if "Ticker" not in df.columns or "Name" not in df.columns:
        raise ValueError(f"Missing Ticker/Name columns. Found: {list(df.columns)}")

    df = df.dropna(subset=["Ticker", "Name"]).copy()
    df = df[df["Ticker"].astype(str).str.strip().isin(["", "-", "nan", "NaN", "None"]) == False]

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
                .str.replace("USD", "", regex=False)
                .str.replace("EUR", "", regex=False)
                .str.replace("GBP", "", regex=False)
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

    attempts = [
        {"fileType": "csv", "fileName": "ISWD_holdings", "dataType": "fund"},
        {"fileType": "xls", "fileName": "ISWD_holdings", "dataType": "fund"},
    ]

    last_preview = ""
    last_status = None
    last_ctype = ""

    for params in attempts:
        if as_of_yyyymmdd:
            params["asOfDate"] = as_of_yyyymmdd

        resp = sess.get(BASE_ISHARES_AJAX_URL, params=params, timeout=30)
        last_status = resp.status_code
        last_ctype = resp.headers.get("Content-Type", "")
        raw_text = resp.content.decode("utf-8-sig", errors="replace")
        last_preview = " | ".join(raw_text.splitlines()[:5])[:300]

        if resp.status_code != 200:
            continue

        parsed = _parse_delimited_text(raw_text, as_of_yyyymmdd)
        if parsed is None:
            parsed = _parse_html_or_excel(resp.content, as_of_yyyymmdd)

        if parsed is not None:
            raw_df, as_of_date = parsed
            clean_df = _clean_holdings_df(raw_df, as_of_date)
            if not clean_df.empty:
                return clean_df, as_of_date

    raise ValueError(
        f"Could not locate holdings table header (asOfDate={as_of_yyyymmdd}, "
        f"status={last_status}, content_type={last_ctype}). Preview: {last_preview}"
    )


def sync_all_holdings() -> str:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    session = create_session()

    # 1. Backfill dropdown dates if not yet saved
    for hist_code in HISTORICAL_AS_OF_DATES:
        formatted_date = datetime.strptime(hist_code, "%Y%m%d").strftime("%Y-%m-%d")
        snapshot_path = os.path.join(HISTORY_DIR, f"{formatted_date}.csv")
        if not os.path.exists(snapshot_path):
            try:
                df_hist, parsed_date = fetch_and_parse(hist_code, session=session)
                out_path = os.path.join(HISTORY_DIR, f"{parsed_date}.csv")
                df_hist.to_csv(out_path, index=False)
                print(f"Backfilled {len(df_hist)} holdings -> {out_path}")
            except Exception as e:
                print(f"Warning: Could not backfill {hist_code}: {e}")

    # 2. Fetch the latest/current date available on iShares
    df_latest, latest_date = fetch_and_parse(None, session=session)
    latest_path = os.path.join(DATA_DIR, "latest_holdings.csv")
    latest_snapshot_path = os.path.join(HISTORY_DIR, f"{latest_date}.csv")

    df_latest.to_csv(latest_path, index=False)
    df_latest.to_csv(latest_snapshot_path, index=False)
    print(f"Updated latest holdings ({len(df_latest)} rows) for {latest_date} -> {latest_snapshot_path}")
    return latest_date


if __name__ == "__main__":
    sync_all_holdings()
