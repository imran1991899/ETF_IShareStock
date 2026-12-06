import io
import os
import re
from datetime import datetime, timezone
import pandas as pd
import requests

BASE_ISHARES_URL = (
    "https://www.ishares.com/uk/individual/en/products/251394/"
    "ishares-msci-world-islamic-ucits-etf/1506575576011.ajax"
    "?fileType=csv&fileName=ISWD_holdings&dataType=fund"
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
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

DATA_DIR = "data"
HISTORY_DIR = os.path.join(DATA_DIR, "history")


def fetch_and_parse(as_of_yyyymmdd: str | None = None) -> tuple[pd.DataFrame, str]:
    url = BASE_ISHARES_URL
    if as_of_yyyymmdd:
        url = f"{BASE_ISHARES_URL}&asOfDate={as_of_yyyymmdd}"

    response = requests.get(url, headers=HEADERS, timeout=30)
    response.raise_for_status()

    raw_text = response.content.decode("utf-8-sig", errors="replace")
    lines = raw_text.splitlines()

    # Default date from parameter or today's UTC date
    if as_of_yyyymmdd:
        as_of_date = datetime.strptime(as_of_yyyymmdd, "%Y%m%d").strftime("%Y-%m-%d")
    else:
        as_of_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Parse exact "Fund Holdings as of" date from file metadata header
    for line in lines[:15]:
        if "Fund Holdings as of" in line:
            match = re.search(r'"?([0-9]{1,2}[/-][A-Za-z]{3,4}[/-][0-9]{4})"?', line)
            if match:
                date_str = match.group(1).replace("-", "/").replace("Sept", "Sep")
                try:
                    parsed_dt = datetime.strptime(date_str, "%d/%b/%Y")
                    as_of_date = parsed_dt.strftime("%Y-%m-%d")
                except ValueError:
                    pass

    # Locate the header row of the holdings table
    header_idx = None
    for i, line in enumerate(lines[:30]):
        if line.startswith("Ticker,Name,") or '"Ticker","Name"' in line:
            header_idx = i
            break

    if header_idx is None:
        raise ValueError(f"Could not locate holdings table header (asOfDate={as_of_yyyymmdd}).")

    csv_body = "\n".join(lines[header_idx:])
    df = pd.read_csv(io.StringIO(csv_body))

    # Remove disclaimer rows and invalid tickers
    df = df.dropna(subset=["Ticker", "Name"]).copy()
    df = df[df["Ticker"].astype(str).str.strip() != "-"]

    # Clean numeric columns
    numeric_cols = ["Weight (%)", "Price", "Shares", "Market Value", "Notional Value", "Nominal"]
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

    df["As_Of_Date"] = as_of_date
    return df, as_of_date


def main():
    os.makedirs(HISTORY_DIR, exist_ok=True)

    # 1. Backfill any missing dropdown dates from your screenshot
    for hist_code in HISTORICAL_AS_OF_DATES:
        formatted_date = datetime.strptime(hist_code, "%Y%m%d").strftime("%Y-%m-%d")
        snapshot_path = os.path.join(HISTORY_DIR, f"{formatted_date}.csv")
        if not os.path.exists(snapshot_path):
            try:
                df_hist, parsed_date = fetch_and_parse(hist_code)
                out_path = os.path.join(HISTORY_DIR, f"{parsed_date}.csv")
                df_hist.to_csv(out_path, index=False)
                print(f"Backfilled {len(df_hist)} holdings -> {out_path}")
            except Exception as e:
                print(f"Warning: Could not backfill {hist_code}: {e}")

    # 2. Fetch the latest/current date available on iShares
    df_latest, latest_date = fetch_and_parse(None)
    latest_path = os.path.join(DATA_DIR, "latest_holdings.csv")
    latest_snapshot_path = os.path.join(HISTORY_DIR, f"{latest_date}.csv")

    df_latest.to_csv(latest_path, index=False)
    df_latest.to_csv(latest_snapshot_path, index=False)
    print(f"Updated latest holdings ({len(df_latest)} rows) for {latest_date} -> {latest_snapshot_path}")


if __name__ == "__main__":
    main()
