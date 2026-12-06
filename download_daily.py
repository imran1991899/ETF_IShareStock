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

DOWNLOAD_URL = (
    "https://www.ishares.com/uk/individual/en/products/251394/"
    "ishares-msci-world-islamic-ucits-etf/1506575576011.ajax"
    "?fileType=csv&fileName=ISWD_holdings&dataType=fund"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,text/plain,application/octet-stream,*/*;q=0.8",
    "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
    "Referer": PRODUCT_PAGE_URL,
}

DATA_DIR = "data"
DAILY_DIR = os.path.join(DATA_DIR, "daily")
LATEST_FILE = os.path.join(DATA_DIR, "latest.csv")


def extract_holdings_date(lines: list[str], fallback_date: str | None = None) -> str:
    default_dt = fallback_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for line in lines[:15]:
        if "Fund Holdings as of" in line or "Holdings as of" in line:
            match = re.search(r"([0-9]{1,2}[/-][A-Za-z]{3,4}[/-][0-9]{4})", line)
            if match:
                date_str = match.group(1).replace("-", "/").replace("Sept", "Sep")
                for fmt in ("%d/%b/%Y", "%d/%B/%Y"):
                    try:
                        return datetime.strptime(date_str, fmt).strftime("%Y-%m-%d")
                    except ValueError:
                        continue
            iso_match = re.search(r"([0-9]{4}-[0-9]{2}-[0-9]{2})", line)
            if iso_match:
                return iso_match.group(1)
    return default_dt


def is_html_response(text: str) -> bool:
    sample = text.lstrip("\ufeff \r\n\t")[:250].lower()
    return sample.startswith("<!doctype html") or sample.startswith("<html")


def parse_ishares_csv_bytes(raw_bytes: bytes, fallback_date: str | None = None) -> tuple[pd.DataFrame, str]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    if is_html_response(text):
        raise ValueError(
            "iShares returned an HTML page instead of CSV (likely bot/WAF block on automated IP). "
            "Upload the downloaded CSV in the Streamlit dashboard sidebar."
        )

    lines = text.splitlines()
    holdings_date = extract_holdings_date(lines, fallback_date=fallback_date)

    header_idx = None
    for idx, line in enumerate(lines):
        cleaned = line.replace('"', "").replace("'", "").strip()
        if cleaned.startswith("Ticker,Name,") or ("Ticker" in cleaned.split(",") and "Name" in cleaned.split(",")):
            header_idx = idx
            break

    if header_idx is None:
        preview = " | ".join(lines[:5])[:250]
        raise ValueError(f"Could not find 'Ticker,Name' header in downloaded file. Preview: {preview}")

    table_text = "\n".join(lines[header_idx:])
    df = pd.read_csv(io.StringIO(table_text))
    df.columns = [str(c).strip() for c in df.columns]

    df = df.dropna(subset=["Ticker", "Name"]).copy()
    df = df[~df["Ticker"].astype(str).str.strip().isin(["", "-", "nan", "NaN", "None"])].copy()

    numeric_cols = ["Market Value", "Weight (%)", "Notional Value", "Shares", "Price"]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = (
                df[col]
                .astype(str)
                .str.replace(",", "", regex=False)
                .str.replace("%", "", regex=False)
                .str.strip()
            )
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)

    df["Holdings_Date"] = holdings_date
    return df, holdings_date


def download_daily_file() -> tuple[str | None, int]:
    os.makedirs(DAILY_DIR, exist_ok=True)

    session = requests.Session()
    session.headers.update(HEADERS)
    try:
        session.get(PRODUCT_PAGE_URL, timeout=30)
    except Exception as exc:
        print(f"Session warm-up warning: {exc}")

    try:
        resp = session.get(DOWNLOAD_URL, timeout=30)
        resp.raise_for_status()
        df, holdings_date = parse_ishares_csv_bytes(resp.content)
    except Exception as exc:
        print(f"Skipping automated download: {exc}")
        return None, 0

    daily_path = os.path.join(DAILY_DIR, f"{holdings_date}.csv")
    with open(daily_path, "wb") as f:
        f.write(resp.content)

    with open(LATEST_FILE, "wb") as f:
        f.write(resp.content)

    print(f"Saved {len(df)} stocks for {holdings_date} -> {daily_path}")
    return holdings_date, len(df)


if __name__ == "__main__":
    download_daily_file()
