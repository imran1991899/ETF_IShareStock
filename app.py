import base64
import glob
import hashlib
import io
import json
import os
import re
import threading
import time
from urllib.parse import quote, quote_plus
import pandas as pd
import plotly.express as px
import requests
import streamlit as st
import plotly.graph_objects as go

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

try:
    import yfinance as yf
except ImportError:
    yf = None

try:
    from streamlit_autorefresh import st_autorefresh
except ImportError:
    st_autorefresh = None

try:
    from download_daily import DAILY_DIR, DATES_LIST_FILE, parse_holdings_bytes, run_chromium_daily_download
except ImportError:
    DAILY_DIR = os.path.join("data", "daily")
    DATES_LIST_FILE = os.path.join("data", "available_as_of_dates.txt")
    parse_holdings_bytes = None
    run_chromium_daily_download = None

st.set_page_config(
    page_title="ISWD Daily Chromium Holdings Dashboard",
    page_icon="📊",
    layout="wide",
)

DEFAULT_OWNER = st.secrets.get("GITHUB_OWNER", "imran1991899")
DEFAULT_REPO = st.secrets.get("GITHUB_REPO", "ETF_IShareStock")
DEFAULT_WORKFLOW = st.secrets.get("GITHUB_WORKFLOW", "daily_download.yml")
DEFAULT_REF = st.secrets.get("GITHUB_REF", "main")

OPENINSIDER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "http://openinsider.com/",
}

_YAHOO_CRUMB_CACHE: dict[str, object] = {"crumb": None, "cookie": None, "ts": 0.0}


def _extract_num_field(obj) -> float | None:
    if obj is None:
        return None
    if isinstance(obj, dict):
        for k in ("raw", "fmt", "value"):
            if k in obj and obj[k] is not None:
                v = _safe_float(obj[k])
                if v is not None:
                    return v
        return None
    return _safe_float(obj)


def _parse_metric_number(raw_val) -> float | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        return _safe_float(raw_val)
    s = str(raw_val).strip()
    if not s or s in ("-", "N/A", "NA", "None", "null"):
        return None
    mult = 1.0
    if s.endswith("%"):
        s = s[:-1].strip()
    elif s.upper().endswith("T"):
        mult = 1e12
        s = s[:-1].strip()
    elif s.upper().endswith("B"):
        mult = 1e9
        s = s[:-1].strip()
    elif s.upper().endswith("M"):
        mult = 1e6
        s = s[:-1].strip()
    elif s.upper().endswith("K"):
        mult = 1e3
        s = s[:-1].strip()
    s = s.replace("$", "").replace(",", "").replace("+", "").strip()
    f_v = _safe_float(s)
    return (f_v * mult) if f_v is not None else None


def _fetch_nasdaq_finviz_fallback(ticker: str) -> dict:
    tk = ticker.strip().upper()
    out: dict[str, object] = {
        "price": None,
        "eps": None,
        "pe": None,
        "peg": None,
        "roe": None,
        "dte": None,
        "cr": None,
        "qr": None,
        "market_cap": None,
        "ev": None,
        "ebitda": None,
        "ebit": None,
        "total_debt": None,
        "total_cash": None,
        "sma20": None,
        "sma50": None,
        "sma200": None,
        "insider_trans": None,
    }
    if not tk:
        return out

    # 1. Nasdaq quote API fallback
    try:
        nq_url = f"https://api.nasdaq.com/api/quote/{quote_plus(tk)}/info?assetclass=stocks"
        nq_headers = {
            "User-Agent": OPENINSIDER_HEADERS["User-Agent"],
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.nasdaq.com",
            "Referer": "https://www.nasdaq.com/",
        }
        resp = requests.get(nq_url, headers=nq_headers, timeout=12)
        if resp.status_code == 200:
            data = ((resp.json() or {}).get("data") or {})
            primary = data.get("primaryData") or {}
            key_stats = data.get("keyStats") or {}
            out["price"] = out["price"] or _parse_metric_number(primary.get("lastSalePrice"))
            out["pe"] = out["pe"] or _parse_metric_number((key_stats.get("peRatio") or {}).get("value"))
            for k_s, v_s in key_stats.items():
                lbl = f"{k_s} {((v_s or {}).get('label') or '')}".lower()
                val_num = _parse_metric_number((v_s or {}).get("value"))
                if val_num is not None:
                    if "eps" in lbl and out["eps"] is None:
                        out["eps"] = val_num
                    elif ("p/e" in lbl or "pe" in lbl) and out["pe"] is None:
                        out["pe"] = val_num
                    elif "peg" in lbl and out["peg"] is None:
                        out["peg"] = val_num
                    elif "roe" in lbl and out["roe"] is None:
                        out["roe"] = val_num
                    elif ("debt" in lbl and "equity" in lbl) and out["dte"] is None:
                        out["dte"] = val_num
                    elif "current ratio" in lbl and out["cr"] is None:
                        out["cr"] = val_num
                    elif "quick ratio" in lbl and out["qr"] is None:
                        out["qr"] = val_num
    except Exception:
        pass

    # 2. Finviz quote table fallback (fundamentals, valuation, technical MAs, insider trans)
    try:
        fv_url = f"https://finviz.com/quote.ashx?t={quote_plus(tk)}&p=d"
        fv_headers = {
            "User-Agent": OPENINSIDER_HEADERS["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://finviz.com/",
        }
        resp = requests.get(fv_url, headers=fv_headers, timeout=12)
        if resp.status_code == 200 and resp.text and BeautifulSoup is not None:
            soup = BeautifulSoup(resp.text, "html.parser")
            pairs: dict[str, str] = {}
            for row in soup.find_all("tr"):
                cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)).strip() for td in row.find_all(["td", "th"])]
                for i in range(0, len(cells) - 1, 2):
                    k_cell = cells[i].strip().lower()
                    v_cell = cells[i + 1].strip()
                    if k_cell and k_cell not in pairs:
                        pairs[k_cell] = v_cell

            if out["price"] is None:
                out["price"] = _parse_metric_number(pairs.get("price"))
            if out["eps"] is None:
                out["eps"] = _parse_metric_number(pairs.get("eps (ttm)")) or _parse_metric_number(pairs.get("eps next y"))
            if out["pe"] is None:
                out["pe"] = _parse_metric_number(pairs.get("p/e")) or _parse_metric_number(pairs.get("forward p/e"))
            if out["peg"] is None:
                out["peg"] = _parse_metric_number(pairs.get("peg"))
            if out["roe"] is None:
                out["roe"] = _parse_metric_number(pairs.get("roe"))
            if out["dte"] is None:
                dte_raw = _parse_metric_number(pairs.get("debt/eq"))
                if dte_raw is not None:
                    out["dte"] = dte_raw * 100.0 if dte_raw <= 10.0 else dte_raw
            if out["cr"] is None:
                out["cr"] = _parse_metric_number(pairs.get("curr ratio"))
            if out["qr"] is None:
                out["qr"] = _parse_metric_number(pairs.get("quick ratio"))

            out["market_cap"] = _parse_metric_number(pairs.get("market cap"))
            out["ev"] = _parse_metric_number(pairs.get("ev"))
            out["ebitda"] = _parse_metric_number(pairs.get("ebitda"))
            out["sma20"] = _parse_metric_number(pairs.get("sma20"))
            out["sma50"] = _parse_metric_number(pairs.get("sma50"))
            out["sma200"] = _parse_metric_number(pairs.get("sma200"))
            out["insider_trans"] = pairs.get("insider trans")

            # Derive EBIT from operating margin & sales or EBITDA if available
            sales_val = _parse_metric_number(pairs.get("sales"))
            op_margin = _parse_metric_number(pairs.get("oper. margin"))
            if sales_val is not None and op_margin is not None:
                out["ebit"] = sales_val * (op_margin / 100.0)
            elif out["ebitda"] is not None:
                out["ebit"] = out["ebitda"]

            # Derive debt & cash from EV, Market Cap, and Debt/Eq if needed
            dte_ratio_fv = _parse_metric_number(pairs.get("debt/eq"))
            mcap_fv = out["market_cap"]
            if mcap_fv is not None and dte_ratio_fv is not None and dte_ratio_fv >= 0:
                est_equity = mcap_fv / (1.0 + dte_ratio_fv) if dte_ratio_fv > 0 else mcap_fv
                out["total_debt"] = est_equity * dte_ratio_fv
            if out["ev"] is not None and mcap_fv is not None and out["total_debt"] is not None:
                # EV ≈ MarketCap + TotalDebt - Cash => Cash ≈ MarketCap + TotalDebt - EV
                est_cash = mcap_fv + out["total_debt"] - out["ev"]
                if est_cash >= 0:
                    out["total_cash"] = est_cash
    except Exception:
        pass

    return out


def _get_yahoo_crumb_and_cookies() -> tuple[str | None, dict]:
    now = time.time()
    if _YAHOO_CRUMB_CACHE["crumb"] and (now - float(_YAHOO_CRUMB_CACHE["ts"] or 0.0)) < 1800:
        return str(_YAHOO_CRUMB_CACHE["crumb"]), dict(_YAHOO_CRUMB_CACHE["cookie"] or {})

    headers = {
        "User-Agent": OPENINSIDER_HEADERS["User-Agent"],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        s = requests.Session()
        s.get("https://fc.yahoo.com", headers=headers, timeout=12)
        cookies = s.cookies.get_dict()
        for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
            r = s.get(f"{host}/v1/test/getcrumb", headers=headers, timeout=12)
            if r.status_code == 200 and r.text and "Invalid Crumb" not in r.text and "<" not in r.text:
                crumb_val = r.text.strip()
                _YAHOO_CRUMB_CACHE["crumb"] = crumb_val
                _YAHOO_CRUMB_CACHE["cookie"] = cookies
                _YAHOO_CRUMB_CACHE["ts"] = now
                return crumb_val, cookies
    except Exception:
        pass
    return None, {}


def _fetch_yahoo_quote_fallback(ticker: str) -> dict:
    tk = ticker.strip().upper()
    if not tk:
        return {}
    crumb, cookies = _get_yahoo_crumb_and_cookies()
    headers = {
        "User-Agent": OPENINSIDER_HEADERS["User-Agent"],
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    merged: dict = {}

    for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            url = f"{host}/v7/finance/quote?symbols={quote_plus(tk)}"
            if crumb:
                url += f"&crumb={quote_plus(crumb)}"
            resp = requests.get(url, headers=headers, cookies=cookies, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                results = (((data or {}).get("quoteResponse") or {}).get("result")) or []
                if results and isinstance(results[0], dict):
                    merged.update(results[0])
                    break
        except Exception:
            continue

    for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            qs_url = (
                f"{host}/v10/finance/quoteSummary/{quote_plus(tk)}"
                f"?modules=defaultKeyStatistics,financialData,summaryDetail,price"
            )
            if crumb:
                qs_url += f"&crumb={quote_plus(crumb)}"
            resp = requests.get(qs_url, headers=headers, cookies=cookies, timeout=15)
            if resp.status_code == 200:
                q_res = (((resp.json() or {}).get("quoteSummary") or {}).get("result")) or []
                if q_res and isinstance(q_res[0], dict):
                    mod0 = q_res[0]
                    ks = mod0.get("defaultKeyStatistics") or {}
                    fd = mod0.get("financialData") or {}
                    sd = mod0.get("summaryDetail") or {}
                    pr = mod0.get("price") or {}
                    merged.setdefault("trailingPE", _extract_num_field(sd.get("trailingPE")))
                    merged.setdefault("forwardPE", _extract_num_field(sd.get("forwardPE")) or _extract_num_field(ks.get("forwardPE")))
                    merged.setdefault("epsTrailingTwelveMonths", _extract_num_field(ks.get("trailingEps")))
                    merged.setdefault("epsForward", _extract_num_field(ks.get("forwardEps")))
                    merged.setdefault("pegRatio", _extract_num_field(ks.get("pegRatio")))
                    merged.setdefault("returnOnEquity", _extract_num_field(fd.get("returnOnEquity")))
                    merged.setdefault("debtToEquity", _extract_num_field(fd.get("debtToEquity")))
                    merged.setdefault("currentRatio", _extract_num_field(fd.get("currentRatio")))
                    merged.setdefault("quickRatio", _extract_num_field(fd.get("quickRatio")))
                    merged.setdefault("totalDebt", _extract_num_field(fd.get("totalDebt")))
                    merged.setdefault("totalCash", _extract_num_field(fd.get("totalCash")))
                    merged.setdefault("operatingCashflow", _extract_num_field(fd.get("operatingCashflow")))
                    merged.setdefault("freeCashflow", _extract_num_field(fd.get("freeCashflow")))
                    merged.setdefault("ebitda", _extract_num_field(fd.get("ebitda")))
                    merged.setdefault("revenueGrowth", _extract_num_field(fd.get("revenueGrowth")))
                    merged.setdefault("earningsGrowth", _extract_num_field(fd.get("earningsGrowth")))
                    merged.setdefault("enterpriseValue", _extract_num_field(ks.get("enterpriseValue")))
                    merged.setdefault("marketCap", _extract_num_field(pr.get("marketCap")) or _extract_num_field(sd.get("marketCap")))
                    merged.setdefault("regularMarketPrice", _extract_num_field(pr.get("regularMarketPrice")) or _extract_num_field(fd.get("currentPrice")))
                    merged.setdefault("fiftyDayAverage", _extract_num_field(sd.get("fiftyDayAverage")))
                    merged.setdefault("twoHundredDayAverage", _extract_num_field(sd.get("twoHundredDayAverage")))
                    merged.setdefault("exchange", pr.get("exchangeName") or pr.get("exchange"))
                    break
        except Exception:
            continue

    return merged


def _fetch_stooq_quote_fallback(ticker: str) -> dict:
    tk = ticker.strip().upper()
    if not tk:
        return {}
    stooq_sym = f"{tk.lower()}.us" if "." not in tk else tk.lower()
    try:
        url = f"https://stooq.com/q/l/?s={quote_plus(stooq_sym)}&f=sd2t2ohlcvn&h&e=csv"
        resp = requests.get(url, headers={"User-Agent": OPENINSIDER_HEADERS["User-Agent"]}, timeout=12)
        if resp.status_code == 200 and resp.text:
            df_s = pd.read_csv(io.StringIO(resp.text))
            if not df_s.empty and "Close" in df_s.columns:
                c_val = _safe_float(df_s.iloc[0].get("Close"))
                if c_val and c_val > 0:
                    return {"price": c_val}
    except Exception:
        pass
    return {}


def _fetch_yahoo_chart_fallback(ticker: str) -> dict:
    res = {"price": None, "ma50": None, "ma200": None, "exchange": ""}
    tk = ticker.strip().upper()
    if not tk:
        return res
    for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            url = f"{host}/v8/finance/chart/{quote_plus(tk)}?range=1y&interval=1d"
            resp = requests.get(url, headers=OPENINSIDER_HEADERS, timeout=15)
            if resp.status_code != 200:
                continue
            payload = resp.json()
            chart_res = (payload.get("chart") or {}).get("result") or []
            if not chart_res:
                continue
            item = chart_res[0]
            meta = item.get("meta") or {}
            res["exchange"] = str(meta.get("exchangeName") or meta.get("fullExchangeName") or "")
            price_val = _safe_float(meta.get("regularMarketPrice"))
            closes_raw = (((item.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
            closes = [float(x) for x in closes_raw if _safe_float(x) is not None and float(x) > 0]
            if price_val is None and closes:
                price_val = closes[-1]
            res["price"] = price_val
            if len(closes) >= 50:
                res["ma50"] = sum(closes[-50:]) / 50.0
            if len(closes) >= 200:
                res["ma200"] = sum(closes[-200:]) / 200.0
            if res["price"] is not None:
                return res
        except Exception:
            continue
    if res["price"] is None:
        stq = _fetch_stooq_quote_fallback(tk)
        if stq.get("price") is not None:
            res["price"] = stq["price"]
    return res


def _fetch_chart_series_for_range(ticker: str, yf_obj, range_str: str, interval_str: str, max_points: int = 40) -> list[float]:
    closes: list[float] = []
    if yf_obj is not None:
        try:
            h_df = yf_obj.history(period=range_str, interval=interval_str)
            if h_df is not None and not h_df.empty and "Close" in h_df.columns:
                closes = [float(x) for x in h_df["Close"].dropna().tolist() if _safe_float(x) is not None and float(x) > 0]
        except Exception:
            closes = []

    if len(closes) < 2:
        tk = ticker.strip().upper()
        for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
            try:
                url = f"{host}/v8/finance/chart/{quote_plus(tk)}?range={range_str}&interval={interval_str}"
                resp = requests.get(url, headers=OPENINSIDER_HEADERS, timeout=12)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                chart_res = (payload.get("chart") or {}).get("result") or []
                if not chart_res:
                    continue
                closes_raw = (((chart_res[0].get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
                closes = [float(x) for x in closes_raw if _safe_float(x) is not None and float(x) > 0]
                if len(closes) >= 2:
                    break
            except Exception:
                continue

    if len(closes) > max_points:
        step = len(closes) / float(max_points)
        sampled = [closes[int(i * step)] for i in range(max_points - 1)] + [closes[-1]]
        return sampled
    return closes


def _build_sparkline_svg_uri(series: list[float], width: int = 110, height: int = 28) -> str:
    if not series or len(series) < 2:
        svg_empty = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
            f'<line x1="6" y1="{height // 2}" x2="{width - 6}" y2="{height // 2}" '
            f'stroke="#9aa0a6" stroke-width="1.6" stroke-dasharray="3,3" stroke-linecap="round"/>'
            f"</svg>"
        )
        return "data:image/svg+xml;utf8," + quote(svg_empty)

    min_v = min(series)
    max_v = max(series)
    span = (max_v - min_v) if max_v != min_v else 1.0
    pad_x = 4.0
    pad_y = 4.0
    usable_w = width - 2 * pad_x
    usable_h = height - 2 * pad_y
    n_pts = len(series)

    pts = []
    for idx, val in enumerate(series):
        x = pad_x + (idx / float(n_pts - 1)) * usable_w
        y = pad_y + usable_h - ((val - min_v) / span) * usable_h
        pts.append(f"{x:.1f},{y:.1f}")

    is_bullish = series[-1] >= series[0]
    stroke_color = "#16a34a" if is_bullish else "#dc2626"
    poly_points = " ".join(pts)

    svg_str = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<polyline fill="none" stroke="{stroke_color}" stroke-width="2.2" '
        f'stroke-linecap="round" stroke-linejoin="round" points="{poly_points}"/>'
        f"</svg>"
    )
    return "data:image/svg+xml;utf8," + quote(svg_str)


def build_openinsider_url(ticker: str, max_results: int = 100) -> str:
    clean_tk = quote_plus(ticker.strip().upper())
    return (
        f"http://openinsider.com/screener?s={clean_tk}&o=&pl=&ph=&ll=&lh=&fd=0&fdr=&td=0&tdr="
        f"&fdlyl=&fdlyh=&daysago=&xp=1&xs=1&vl=&vh=&ocl=&och=&sic1=-1&sicl=100&sich=9999"
        f"&grp=0&nfl=&nfh=&nil=&nih=&nol=&noh=&v2l=&v2h=&oc2l=&oc2h=&sortcol=0&cnt={max_results}&page=1"
    )


def _clean_cell_text(val: str) -> str:
    return re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()


def _parse_openinsider_html(html_text: str, ticker: str) -> pd.DataFrame:
    if not html_text or "<table" not in html_text.lower():
        return pd.DataFrame()

    rows_data: list[list[str]] = []
    headers: list[str] = []

    if BeautifulSoup is not None:
        soup = BeautifulSoup(html_text, "html.parser")
        target_table = None
        for tbl in soup.find_all("table"):
            header_cells = [_clean_cell_text(th.get_text(" ", strip=True)) for th in tbl.find_all("th")]
            joined_h = " ".join(header_cells).lower()
            if "trade type" in joined_h and ("insider name" in joined_h or "ticker" in joined_h):
                target_table = tbl
                break

        if target_table is None:
            return pd.DataFrame()

        headers = [_clean_cell_text(th.get_text(" ", strip=True)) for th in target_table.find_all("th")]
        for tr in target_table.find_all("tr"):
            tds = tr.find_all("td")
            if not tds:
                continue
            cells = [_clean_cell_text(td.get_text(" ", strip=True)) for td in tds]
            if len(cells) >= 6:
                rows_data.append(cells)
    else:
        try:
            tables = pd.read_html(io.StringIO(html_text))
        except Exception:
            return pd.DataFrame()
        for tbl in tables:
            cols = [_clean_cell_text(c) for c in tbl.columns]
            if any("trade type" in c.lower() for c in cols):
                headers = cols
                rows_data = [[_clean_cell_text(v) for v in r] for r in tbl.values.tolist()]
                break

    if not rows_data:
        return pd.DataFrame()

    max_len = max(len(r) for r in rows_data)
    if len(headers) < max_len:
        headers.extend([f"Col_{i}" for i in range(len(headers), max_len)])
    elif len(headers) > max_len:
        headers = headers[:max_len]

    df_oi = pd.DataFrame(rows_data, columns=headers)

    rename_map = {}
    for c in df_oi.columns:
        cl = c.lower()
        if "filing date" in cl:
            rename_map[c] = "Filing Date"
        elif "trade date" in cl:
            rename_map[c] = "Trade Date"
        elif cl == "ticker":
            rename_map[c] = "Ticker"
        elif "insider name" in cl:
            rename_map[c] = "Insider Name"
        elif cl == "title":
            rename_map[c] = "Title"
        elif "trade type" in cl:
            rename_map[c] = "Trade Type"
        elif cl == "price":
            rename_map[c] = "Price"
        elif cl == "qty":
            rename_map[c] = "Qty"
        elif cl == "owned":
            rename_map[c] = "Owned"
        elif "own" in cl and ("Δ" in c or "delta" in cl or "%" in c):
            rename_map[c] = "Delta Own"
        elif cl == "value":
            rename_map[c] = "Value"

    df_oi = df_oi.rename(columns=rename_map)

    if "Trade Type" not in df_oi.columns:
        return pd.DataFrame()

    df_oi["Ticker_Queried"] = ticker.strip().upper()
    if "Ticker" not in df_oi.columns:
        df_oi["Ticker"] = ticker.strip().upper()

    for dt_col in ["Trade Date", "Filing Date"]:
        if dt_col in df_oi.columns:
            date_part = df_oi[dt_col].astype(str).str.extract(r"(\d{4}-\d{2}-\d{2})")[0]
            df_oi[f"{dt_col}_dt"] = pd.to_datetime(date_part, errors="coerce")

    for num_col in ["Price", "Qty", "Owned", "Value"]:
        if num_col in df_oi.columns:
            df_oi[num_col] = (
                df_oi[num_col]
                .astype(str)
                .str.replace("$", "", regex=False)
                .str.replace("+", "", regex=False)
                .str.replace(",", "", regex=False)
                .str.strip()
            )
            df_oi[num_col] = pd.to_numeric(df_oi[num_col], errors="coerce").fillna(0.0)

    def _side(t_val: str) -> str:
        s = _clean_cell_text(t_val).upper()
        if s.startswith("P") or "PURCHASE" in s:
            return "Buy"
        if s.startswith("S") or "SALE" in s:
            return "Sell"
        return "Other"

    df_oi["Insider_Side"] = df_oi["Trade Type"].apply(_side)
    return df_oi


def _fetch_openinsider_via_chromium(ticker: str, max_results: int = 100) -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return ""

    url = build_openinsider_url(ticker, max_results=max_results)
    html_out = ""
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page(user_agent=OPENINSIDER_HEADERS["User-Agent"])
            page.set_default_timeout(20000)
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)

            ticker_input = page.locator("input[name='s'], input[placeholder*='Symbol' i], input[placeholder*='Ticker' i]").first
            if ticker_input.count() > 0:
                ticker_input.fill(ticker.strip().upper())
                search_btn = page.locator("input[type='submit'][value*='Search' i], button:has-text('Search')").first
                if search_btn.count() > 0:
                    search_btn.click(timeout=5000)
                    page.wait_for_timeout(1500)

            html_out = page.content()
            browser.close()
    except Exception:
        return ""
    return html_out


@st.cache_data(ttl=900)
def fetch_openinsider_ticker(ticker: str, use_chromium_fallback: bool = False, max_results: int = 100) -> pd.DataFrame:
    tk = ticker.strip().upper()
    if not tk:
        return pd.DataFrame()

    url = build_openinsider_url(tk, max_results=max_results)
    html_text = ""
    try:
        resp = requests.get(url, headers=OPENINSIDER_HEADERS, timeout=20)
        if resp.status_code == 200:
            html_text = resp.text
    except Exception:
        html_text = ""

    df_oi = _parse_openinsider_html(html_text, tk)
    if df_oi.empty and use_chromium_fallback:
        chromium_html = _fetch_openinsider_via_chromium(tk, max_results=max_results)
        df_oi = _parse_openinsider_html(chromium_html, tk)

    return df_oi


def _classify_oi_trade_type(t_val) -> str:
    """OpenInsider 'Trade Type' -> Buy / Sell / Change / Other.

    Buy = P (open-market purchase), Sell = S (open-market sale), Change = share changes that are not an open-market
    buy/sell (M option exercise, A grant, F tax withholding, G gift, X/C exercise or conversion, D return to issuer),
    Other = everything else.
    """
    code = _clean_cell_text(t_val).upper()[:1]
    if code == "P":
        return "Buy"
    if code == "S":
        return "Sell"
    if code in ("M", "A", "F", "G", "X", "C", "D"):
        return "Change"
    return "Other"


def summarize_insider_for_date(
    oi_df: pd.DataFrame,
    target_date_str: str,
    window_days: int = 0,
    date_basis: str = "Trade Date",
) -> tuple[int, int, int, pd.DataFrame]:
    if oi_df.empty:
        return 0, 0, 0, pd.DataFrame()

    col_dt = f"{date_basis}_dt"
    if col_dt not in oi_df.columns or oi_df[col_dt].isna().all():
        col_dt = "Trade Date_dt" if ("Trade Date_dt" in oi_df.columns and not oi_df["Trade Date_dt"].isna().all()) else "Filing Date_dt"

    if col_dt not in oi_df.columns:
        return 0, 0, 0, pd.DataFrame()

    target_ts = pd.to_datetime(target_date_str, errors="coerce")
    if pd.isna(target_ts):
        return 0, 0, 0, pd.DataFrame()

    valid = oi_df.dropna(subset=[col_dt]).copy()
    if window_days <= 0:
        matched = valid[valid[col_dt].dt.normalize() == target_ts.normalize()].copy()
    else:
        delta = pd.Timedelta(days=int(window_days))
        matched = valid[(valid[col_dt] >= target_ts - delta) & (valid[col_dt] <= target_ts + delta)].copy()

    if matched.empty:
        return 0, 0, 0, pd.DataFrame()

    buyers_df = matched[matched["Insider_Side"] == "Buy"]
    sellers_df = matched[matched["Insider_Side"] == "Sell"]

    name_col = "Insider Name" if "Insider Name" in matched.columns else matched.columns[0]
    num_buyers = int(buyers_df[name_col].nunique()) if not buyers_df.empty else 0
    num_sellers = int(sellers_df[name_col].nunique()) if not sellers_df.empty else 0
    net_insiders = num_buyers - num_sellers
    return num_buyers, num_sellers, net_insiders, matched


def _extract_stmt_value(stmt_df: pd.DataFrame, candidates: list[str], sum_ttm: bool = False) -> float:
    if stmt_df is None or stmt_df.empty:
        return 0.0
    for cand in candidates:
        for idx_label in stmt_df.index:
            if cand.lower() in str(idx_label).lower():
                row_vals = pd.to_numeric(stmt_df.loc[idx_label], errors="coerce").dropna()
                if not row_vals.empty:
                    if sum_ttm:
                        return float(row_vals.iloc[:4].sum())
                    return float(row_vals.iloc[0])
    return 0.0


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        f_val = float(val)
        if pd.isna(f_val) or f_val in (float("inf"), float("-inf")):
            return None
        return f_val
    except Exception:
        return None


@st.cache_data(ttl=3600)
def fetch_cashflow_debt_metrics(ticker: str) -> dict:
    tk = ticker.strip().upper()
    empty_res = {
        "Ticker": tk,
        "Operating Cash Flow": 0.00,
        "Free Cash Flow": 0.00,
        "Total Debt": 0.00,
        "Total Cash": 0.00,
        "Net Debt": 0.00,
        "Debt / Equity (%)": 0.00,
    }
    if yf is None or not tk:
        return empty_res

    try:
        t_obj = yf.Ticker(tk)
        info = {}
        try:
            info = t_obj.info or {}
        except Exception:
            info = {}

        if not info:
            q_fb = _fetch_yahoo_quote_fallback(tk)
            if q_fb:
                info = {
                    "operatingCashflow": q_fb.get("operatingCashflow"),
                    "freeCashflow": q_fb.get("freeCashflow"),
                    "totalDebt": q_fb.get("totalDebt"),
                    "totalCash": q_fb.get("totalCash"),
                    "debtToEquity": q_fb.get("debtToEquity"),
                }

        cf = None
        bs = None
        try:
            cf = t_obj.cashflow
        except Exception:
            cf = None
        try:
            bs = t_obj.balance_sheet
        except Exception:
            bs = None

        ocf = float(_safe_float(info.get("operatingCashflow")) or 0.0)
        if ocf == 0.0:
            ocf = _extract_stmt_value(cf, ["Operating Cash Flow", "Total Cash From Operating Activities"])

        fcf = float(_safe_float(info.get("freeCashflow")) or 0.0)
        if fcf == 0.0:
            capex = _extract_stmt_value(cf, ["Capital Expenditure", "Capital Expenditures"])
            if ocf != 0.0 or capex != 0.0:
                fcf = ocf + capex if capex < 0 else ocf - capex

        total_debt = float(_safe_float(info.get("totalDebt")) or 0.0)
        if total_debt == 0.0:
            total_debt = _extract_stmt_value(bs, ["Total Debt", "Long Term Debt And Capital Lease Obligation", "Current Debt And Capital Lease Obligation"])

        total_cash = float(_safe_float(info.get("totalCash")) or 0.0)
        if total_cash == 0.0:
            total_cash = _extract_stmt_value(
                bs,
                ["Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments", "Cash Financial"],
            )

        if total_debt == 0.0 or total_cash == 0.0:
            nf_cf = _fetch_nasdaq_finviz_fallback(tk)
            if total_debt == 0.0 and _safe_float(nf_cf.get("total_debt")) is not None:
                total_debt = float(nf_cf["total_debt"])
            if total_cash == 0.0 and _safe_float(nf_cf.get("total_cash")) is not None:
                total_cash = float(nf_cf["total_cash"])

        net_debt = total_debt - total_cash

        dte_raw = _safe_float(info.get("debtToEquity"))
        if dte_raw is not None:
            dte_pct = float(dte_raw)
        else:
            equity = _extract_stmt_value(bs, ["Stockholders Equity", "Total Equity Gross Minority Interest", "Common Stock Equity"])
            dte_pct = (total_debt / equity * 100.0) if equity and equity != 0 else 0.0

        return {
            "Ticker": tk,
            "Operating Cash Flow": round(ocf, 2),
            "Free Cash Flow": round(fcf, 2),
            "Total Debt": round(total_debt, 2),
            "Total Cash": round(total_cash, 2),
            "Net Debt": round(net_debt, 2),
            "Debt / Equity (%)": round(dte_pct, 2),
        }
    except Exception:
        return empty_res


def _fmt_short_money(val: float) -> str:
    if pd.isna(val) or val == 0:
        return "USD 0"
    sign = "-" if val < 0 else ""
    av = abs(float(val))
    if av >= 1e12:
        return f"{sign}USD {av / 1e12:.2f}T"
    if av >= 1e9:
        return f"{sign}USD {av / 1e9:.1f}B"
    if av >= 1e6:
        return f"{sign}USD {av / 1e6:.1f}M"
    return f"{sign}USD {av:,.0f}"


INVESTING_CHART_URL = "https://www.investing.com/charts/live-charts"


def _build_tradingview_url(ticker: str, exchange_hint: str = "") -> str:
    """Chart link for the 'Nama Syarikat' column (now Investing.com Live Charts instead of TradingView)."""
    return INVESTING_CHART_URL


TECH_SIGNAL_COLS = [
    "Average Volume",
    "Relative Volume (RVOL)",
    "ATR (14)",
    "Moving Averages (Trend & Crossover)",
    "RSI (14)",
    "MACD (12,26,9)",
    "Volume & VWAP (Institutional)",
]

# Priority of the scoring indicators (1st = highest score ... last = lowest score). Weights total 7.0.
TECH_SIGNAL_PRIORITY = [
    ("Moving Averages (Trend & Crossover)", 2.0),   # 1st - trend direction is the foundation
    ("Volume & VWAP (Institutional)", 1.5),         # 2nd - institutional / smart-money confirmation
    ("MACD (12,26,9)", 1.0),                        # 3rd - momentum & trend change
    ("RSI (14)", 0.75),                             # 4th - momentum / overbought-oversold
    ("Relative Volume (RVOL)", 0.75),               # 5th - current participation
    ("ATR (14)", 0.5),                              # 6th - volatility / risk
    ("Average Volume", 0.5),                        # 7th - liquidity
]
TECH_SIGNAL_WEIGHTS = dict(TECH_SIGNAL_PRIORITY)


def _fetch_ohlcv_history(ticker: str, yf_obj=None, range_str: str = "2y") -> pd.DataFrame:
    df = pd.DataFrame()
    if yf_obj is not None:
        try:
            h_df = yf_obj.history(period=range_str, interval="1d")
            if h_df is not None and not h_df.empty and all(c in h_df.columns for c in ("High", "Low", "Close", "Volume")):
                df = h_df[["High", "Low", "Close", "Volume"]].copy()
        except Exception:
            df = pd.DataFrame()

    if df.empty or len(df) < 40:
        tk = ticker.strip().upper()
        for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
            try:
                url = f"{host}/v8/finance/chart/{quote_plus(tk)}?range={range_str}&interval=1d"
                resp = requests.get(url, headers=OPENINSIDER_HEADERS, timeout=12)
                if resp.status_code != 200:
                    continue
                chart_res = ((resp.json() or {}).get("chart") or {}).get("result") or []
                if not chart_res:
                    continue
                quote_blk = (((chart_res[0].get("indicators") or {}).get("quote") or [{}])[0]) or {}
                df_fb = pd.DataFrame({
                    "High": quote_blk.get("high"),
                    "Low": quote_blk.get("low"),
                    "Close": quote_blk.get("close"),
                    "Volume": quote_blk.get("volume"),
                })
                df_fb = df_fb.apply(pd.to_numeric, errors="coerce").dropna(subset=["High", "Low", "Close"])
                df_fb["Volume"] = df_fb["Volume"].fillna(0.0)
                if len(df_fb) >= 40:
                    df = df_fb
                    break
            except Exception:
                continue
    return df


def _fmt_volume(val: float) -> str:
    av = abs(float(val))
    if av >= 1e9:
        return f"{av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{av / 1e6:.2f}M"
    if av >= 1e3:
        return f"{av / 1e3:.1f}K"
    return f"{av:,.0f}"


def _cross_event(fast: pd.Series, slow: pd.Series, lookback: int = 10) -> tuple[str | None, int]:
    """Return ('golden'|'death'|None, bars_ago) for a crossover inside the last `lookback` bars."""
    diff = (fast - slow).dropna()
    if len(diff) < 2:
        return None, 0
    tail = diff.iloc[-(lookback + 1):]
    vals = tail.values
    for i in range(len(vals) - 1, 0, -1):
        if vals[i - 1] <= 0 < vals[i]:
            return "golden", len(vals) - 1 - i
        if vals[i - 1] >= 0 > vals[i]:
            return "death", len(vals) - 1 - i
    return None, 0


def _suggest_buy_price(d: pd.DataFrame, checks: list[bool]) -> str:
    """Suggest a buy price from all indicators (trend, momentum, volume, volatility, supports)."""
    na_txt = "N/A"
    try:
        close, high, low, vol = d["Close"], d["High"], d["Low"], d["Volume"]
        last_c = float(close.iloc[-1])
        prev_c = close.shift(1)
        tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
        atr_v = float(tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1])
        if not (last_c > 0 and atr_v > 0):
            return na_txt

        s20 = _safe_float(close.rolling(20).mean().iloc[-1])
        s50 = _safe_float(close.rolling(50).mean().iloc[-1])
        s200 = _safe_float(close.rolling(200).mean().iloc[-1])

        v20 = float(vol.tail(20).sum())
        vwap_v = float(((high + low + close) / 3.0 * vol).tail(20).sum() / v20) if v20 > 0 else None

        swing20 = float(low.tail(20).min())
        swing60 = float(low.tail(60).min())
        low_1y = float(low.tail(250).min())

        delta = close.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / 14, adjust=False).mean()
        g_v, l_v = float(gain.iloc[-1]), float(loss.iloc[-1])
        rsi_v = (100.0 if g_v > 0 else 50.0) if l_v == 0.0 else 100.0 - 100.0 / (1.0 + g_v / l_v)

        pass_cnt = sum(1 for x in checks if x)
        trend_ok = bool(checks[3]) if len(checks) > 3 else False

        def _pick(cands, max_price):
            valid = [(n, v) for n, v in cands if v is not None and v > 0 and v <= max_price]
            return max(valid, key=lambda x: x[1]) if valid else None

        near_cands = [("MA20", s20), ("VWAP20", vwap_v), ("MA50", s50), ("Swing Low 20H", swing20)]
        deep_cands = [("MA200", s200), ("Swing Low 60H", swing60), ("Low 52 Minggu", low_1y)]
        extended = rsi_v > 70.0 or (s20 is not None and last_c > s20 + 1.5 * atr_v)

        buy = None
        reason = ""
        if pass_cnt >= 5 and trend_ok:
            if extended:
                pk = _pick(near_cands, last_c - 0.3 * atr_v)
                if pk:
                    buy, reason = pk[1], f"Tunggu Pullback ke {pk[0]}"
                else:
                    buy, reason = last_c - atr_v, "Tunggu Pullback 1x ATR"
            else:
                buy, reason = last_c, "Momentum Kuat - Beli Dekat Harga Semasa"
        elif trend_ok or (s200 is not None and last_c > s200):
            pk = _pick(near_cands, last_c - 0.3 * atr_v) or _pick(deep_cands, last_c - 0.3 * atr_v)
            if pk:
                buy, reason = pk[1], f"Beli di Support {pk[0]}"
        else:
            pk = _pick(deep_cands, last_c - atr_v) or _pick(near_cands, last_c - atr_v)
            if pk:
                buy, reason = pk[1], f"Tunggu Support Kukuh {pk[0]} (Trend Lemah)"

        if buy is None or buy <= 0:
            return "N/A (Tiada support di bawah harga)"

        if reason.startswith("Momentum Kuat"):
            zone_lo, zone_hi = last_c - 0.5 * atr_v, last_c
        else:
            zone_lo, zone_hi = buy - 0.5 * atr_v, min(buy + 0.25 * atr_v, last_c)
        zone_lo = max(zone_lo, 0.0)
        stop_loss = max(buy - 1.5 * atr_v, 0.0)
        return f"USD {buy:,.2f} ({reason}) | Zon {zone_lo:,.2f}–{zone_hi:,.2f} | SL {stop_loss:,.2f}"
    except Exception:
        return na_txt


def _compute_technical_signals_from_df(df: pd.DataFrame) -> dict:
    """Compute Avg Volume, RVOL, ATR, MA trend/crossover, RSI, MACD and VWAP confirmation.

    Returns {"cells": {column: "✅/❌: text"}, "checks": [bool x 7]} (same order as TECH_SIGNAL_COLS).
    """
    na_cell = "❌: N/A"
    cells = {c: na_cell for c in TECH_SIGNAL_COLS}
    checks = [False] * len(TECH_SIGNAL_COLS)
    result = {"cells": cells, "checks": checks, "buy_cell": "N/A"}

    if df is None or df.empty:
        return result

    d = df.copy()
    for c in ("High", "Low", "Close", "Volume"):
        if c not in d.columns:
            return result
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d.dropna(subset=["High", "Low", "Close"])
    d["Volume"] = d["Volume"].fillna(0.0)
    # Drop trailing zero-volume bars (holiday / pre-market placeholder rows)
    while len(d) > 1 and float(d["Volume"].iloc[-1]) <= 0:
        d = d.iloc[:-1]
    if len(d) < 40:
        return result

    close, high, low, vol = d["Close"], d["High"], d["Low"], d["Volume"]
    last_c = float(close.iloc[-1])
    prev_c = close.shift(1)

    # 1) Average Volume (50D, excluding latest bar) & 2) Relative Volume
    try:
        base_vol = vol.iloc[:-1].tail(50)
        avg_vol = float(base_vol.mean())
        last_vol = float(vol.iloc[-1])
        if avg_vol > 0:
            avg_ok = avg_vol >= 1_000_000
            cells[TECH_SIGNAL_COLS[0]] = f"{'✅' if avg_ok else '❌'}: {_fmt_volume(avg_vol)} (50D)"
            checks[0] = bool(avg_ok)

            rvol = last_vol / avg_vol
            if rvol >= 2.0:
                rv_lbl = "Lonjakan"
            elif rvol >= 1.5:
                rv_lbl = "Tinggi"
            elif rvol >= 1.0:
                rv_lbl = "Normal"
            else:
                rv_lbl = "Rendah"
            rv_ok = rvol >= 1.0
            cells[TECH_SIGNAL_COLS[1]] = f"{'✅' if rv_ok else '❌'}: {rvol:.2f}x ({rv_lbl})"
            checks[1] = bool(rv_ok)
    except Exception:
        pass

    # 3) ATR (14, Wilder)
    try:
        tr = pd.concat([(high - low), (high - prev_c).abs(), (low - prev_c).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
        atr_v = float(atr.iloc[-1])
        atr_pct = atr_v / last_c * 100.0 if last_c > 0 else None
        if atr_pct is not None:
            if atr_pct < 2.0:
                atr_lbl = "Volatiliti Rendah"
            elif atr_pct <= 5.0:
                atr_lbl = "Sederhana"
            else:
                atr_lbl = "Volatiliti Tinggi"
            atr_ok = atr_pct <= 5.0
            cells[TECH_SIGNAL_COLS[2]] = f"{'✅' if atr_ok else '❌'}: {atr_v:.2f} ({atr_pct:.1f}% harga) | {atr_lbl}"
            checks[2] = bool(atr_ok)
    except Exception:
        pass

    # 4) Moving Averages — trend direction & crossovers
    try:
        sma20 = close.rolling(20).mean()
        sma50 = close.rolling(50).mean()
        sma200 = close.rolling(200).mean()
        s20, s50, s200 = _safe_float(sma20.iloc[-1]), _safe_float(sma50.iloc[-1]), _safe_float(sma200.iloc[-1])
        if s50 is not None:
            if s200 is not None:
                if last_c > s50 > s200:
                    trend_lbl, trend_ok = "Uptrend (Harga>MA50>MA200)", True
                elif last_c > s200:
                    trend_lbl, trend_ok = "Pullback (Atas MA200)", False
                elif last_c < s50 < s200:
                    trend_lbl, trend_ok = "Downtrend (Harga<MA50<MA200)", False
                else:
                    trend_lbl, trend_ok = "Sideways / Konsolidasi", False
                ev_kind, ev_ago = _cross_event(sma50, sma200, lookback=10)
                cross_pair = "MA50/200"
                if ev_kind is None:
                    ev_kind, ev_ago = _cross_event(sma20, sma50, lookback=10)
                    cross_pair = "MA20/50"
            else:
                s20_ok = s20 is not None and s20 > s50
                if last_c > s50 and s20_ok:
                    trend_lbl, trend_ok = "Uptrend (Harga>MA50, MA20>MA50)", True
                elif last_c < s50:
                    trend_lbl, trend_ok = "Downtrend (Harga<MA50)", False
                else:
                    trend_lbl, trend_ok = "Sideways / Konsolidasi", False
                ev_kind, ev_ago = _cross_event(sma20, sma50, lookback=10)
                cross_pair = "MA20/50"

            if ev_kind == "golden":
                cross_txt = f"Golden Cross {cross_pair} ({ev_ago}h lalu)"
            elif ev_kind == "death":
                cross_txt = f"Death Cross {cross_pair} ({ev_ago}h lalu)"
                trend_ok = False
            else:
                cross_txt = "Tiada Crossover Baru"
            # Sideways + Golden Cross -> neutral "↔️" icon (shown in orange) instead of ❌
            is_sideways_golden = (not trend_ok) and trend_lbl.startswith("Sideways") and ev_kind == "golden"
            ma_icon = "✅" if trend_ok else ("↔️ " if is_sideways_golden else "❌")
            cells[TECH_SIGNAL_COLS[3]] = f"{ma_icon}: {trend_lbl} | {cross_txt}"
            checks[3] = bool(trend_ok)
    except Exception:
        pass

    # 5) RSI (14, Wilder)
    try:
        delta = close.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / 14, adjust=False).mean()
        g_v, l_v = float(gain.iloc[-1]), float(loss.iloc[-1])
        if l_v == 0.0:
            rsi_v = 100.0 if g_v > 0 else 50.0
        else:
            rsi_v = 100.0 - 100.0 / (1.0 + g_v / l_v)
        if rsi_v > 70.0:
            rsi_lbl = "Overbought"
        elif rsi_v < 30.0:
            rsi_lbl = "Oversold"
        elif rsi_v < 40.0:
            rsi_lbl = "Momentum Lemah"
        else:
            rsi_lbl = "Momentum Sihat"
        rsi_ok = 40.0 <= rsi_v <= 70.0
        cells[TECH_SIGNAL_COLS[4]] = f"{'✅' if rsi_ok else '❌'}: {rsi_v:.1f} ({rsi_lbl})"
        checks[4] = bool(rsi_ok)
    except Exception:
        pass

    # 6) MACD (12, 26, 9)
    try:
        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        macd_line = ema12 - ema26
        sig_line = macd_line.ewm(span=9, adjust=False).mean()
        hist = macd_line - sig_line
        m_v, s_v, h_v = float(macd_line.iloc[-1]), float(sig_line.iloc[-1]), float(hist.iloc[-1])
        ev_kind, ev_ago = _cross_event(macd_line, sig_line, lookback=5)
        if ev_kind == "golden":
            macd_lbl = f"Bullish Cross ({ev_ago}h lalu)"
        elif ev_kind == "death":
            macd_lbl = f"Bearish Cross ({ev_ago}h lalu)"
        elif h_v > 0:
            macd_lbl = "Bullish"
        else:
            macd_lbl = "Bearish"
        macd_ok = h_v > 0
        cells[TECH_SIGNAL_COLS[5]] = (
            f"{'✅' if macd_ok else '❌'}: MACD {m_v:.2f} | Signal {s_v:.2f} | Hist {h_v:+.2f} ({macd_lbl})"
        )
        checks[5] = bool(macd_ok)
    except Exception:
        pass

    # 7) Volume & VWAP (rolling 20D VWAP from daily bars + up/down volume = institutional confirmation)
    try:
        tp = (high + low + close) / 3.0
        pv20 = (tp * vol).tail(20).sum()
        v20 = vol.tail(20).sum()
        if v20 > 0:
            vwap_v = float(pv20 / v20)
            chg = close.diff().tail(20)
            vol20 = vol.tail(20)
            up_vol = float(vol20[chg > 0].sum())
            dn_vol = float(vol20[chg < 0].sum())
            if dn_vol > 0:
                ud_ratio = up_vol / dn_vol
                ud_txt = f"{ud_ratio:.2f}x"
            else:
                ud_ratio = 99.0 if up_vol > 0 else 1.0
                ud_txt = "N/A" if up_vol <= 0 else "Max"
            above = last_c > vwap_v
            vw_ok = above and ud_ratio >= 1.0
            rel = ">" if above else "<"
            cells[TECH_SIGNAL_COLS[6]] = (
                f"{'✅' if vw_ok else '❌'}: Harga {last_c:.2f} {rel} VWAP20 {vwap_v:.2f} | Vol Naik/Turun {ud_txt}"
            )
            checks[6] = bool(vw_ok)
    except Exception:
        pass

    result["buy_cell"] = _suggest_buy_price(d, checks)
    return result


def _compute_technical_signals(ticker: str, yf_obj=None) -> dict:
    try:
        return _compute_technical_signals_from_df(_fetch_ohlcv_history(ticker, yf_obj))
    except Exception:
        return _compute_technical_signals_from_df(pd.DataFrame())


REAL_UPDT_COL = "Real updt"
SUGGESTED_BUY_COL = "Cadangan Harga Beli (Suggested Buy)"
DE_ADJ_COL = "Debt/Equity & Adj. Debt/EBITDA"  # one column: D/E | Adjusted (net) Debt / EBITDA
DE_MAX_OK = 1.5       # D/E ratio (x) at or below this = OK (same rule as before: <= 150%)
ADJ_DEBT_EBITDA_MAX_OK = 3.0  # Adjusted Debt / EBITDA (x) at or below this = OK (net cash / negative also OK)

_SUGGESTED_BUY_RE = re.compile(
    r"USD\s*([\d,]+(?:\.\d+)?)\s*\((.*)\)\s*\|\s*Zon\s*([\d,]+(?:\.\d+)?)\s*[–-]\s*([\d,]+(?:\.\d+)?)\s*\|\s*SL\s*([\d,]+(?:\.\d+)?)"
)


@st.cache_data(ttl=60, show_spinner=False)
def fetch_live_price(ticker: str) -> float | None:
    """Latest real market price (short cache of 60s so the 'Real updt' column stays fresh)."""
    tk = str(ticker or "").strip().upper()
    if not tk:
        return None
    for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            url = f"{host}/v8/finance/chart/{quote_plus(tk)}?range=1d&interval=1m"
            resp = requests.get(url, headers=OPENINSIDER_HEADERS, timeout=10)
            if resp.status_code != 200:
                continue
            res = ((resp.json() or {}).get("chart") or {}).get("result") or []
            if not res:
                continue
            px_v = _safe_float((res[0].get("meta") or {}).get("regularMarketPrice"))
            if px_v and px_v > 0:
                return float(px_v)
            closes = ((((res[0].get("indicators") or {}).get("quote") or [{}])[0]) or {}).get("close") or []
            closes = [c for c in closes if c is not None]
            if closes and _safe_float(closes[-1]):
                return float(closes[-1])
        except Exception:
            continue
    if yf is not None:
        try:
            t_obj = yf.Ticker(tk)
            try:
                fp = _safe_float(t_obj.fast_info.get("lastPrice"))
                if fp and fp > 0:
                    return float(fp)
            except Exception:
                pass
            h_df = t_obj.history(period="5d")
            if h_df is not None and not h_df.empty and "Close" in h_df.columns:
                lc = _safe_float(h_df["Close"].dropna().iloc[-1])
                if lc and lc > 0:
                    return float(lc)
        except Exception:
            pass
    return None


def _build_real_update(suggested_cell, live_price, calc_price=None) -> str:
    """Compare the old 'Cadangan Harga Beli' with the real price now -> breakout / fall / maintain."""
    cell = str(suggested_cell or "").strip()
    m = _SUGGESTED_BUY_RE.search(cell)
    if not m:
        return "N/A (tiada cadangan harga beli)"
    try:
        buy = float(m.group(1).replace(",", ""))
        reason = m.group(2).strip()
        zone_lo = float(m.group(3).replace(",", ""))
        zone_hi = float(m.group(4).replace(",", ""))
        stop_loss = float(m.group(5).replace(",", ""))
    except Exception:
        return "N/A"

    head = f"cdngn bfore: USD {buy:,.2f}"
    if live_price is None or live_price <= 0:
        return f"{head} |  status : tiada harga live"

    atr_est = max((buy - stop_loss) / 1.5, 0.0)  # SL = buy - 1.5 x ATR
    is_momentum = reason.startswith("Momentum Kuat")

    if live_price <= stop_loss:
        status = "fall | exit plan"
    elif live_price < zone_lo:
        status = "fall | bawah zon beli, jangan kejar / tunggu stabil"
    elif live_price <= zone_hi:
        status = "maintain | dalam zon beli"
    elif is_momentum:
        if live_price >= buy + 0.5 * atr_est:
            status = "breakout | rugi tak beli"
        else:
            status = "maintain | masih dekat harga cadangan"
    else:
        # Support / pullback type: price was at or near support when suggested. If it has since jumped away
        # (rise of >= max(1.5 x ATR, 3%) from the price at suggestion time) the entry is gone -> missed.
        ref_p = calc_price if (calc_price and calc_price > 0) else buy
        jump_needed = max(1.5 * atr_est, 0.03 * ref_p)
        if live_price - ref_p >= jump_needed:
            status = "over support | rugi tak beli"
        else:
            status = "maintain | tunggu pullback ke zon beli"

    return f"{head} |  status : {status} | now USD {live_price:,.2f}"



PREMKT_COL = "Pre-mrkt"
PREMKT_REFRESH_SEC = 1800  # pre-market data refreshes every 30 minutes


def _premarket_slot() -> int:
    """30-minute slot id (aligned to :00 / :30) so pre-market data refreshes on every half hour."""
    return int(time.time() // PREMKT_REFRESH_SEC)


@st.cache_data(ttl=PREMKT_REFRESH_SEC, show_spinner=False)
def fetch_premarket_data(ticker: str, slot: int) -> dict | None:
    """Today's US pre-market price + previous close. Returns None until pre-market data is available.

    `slot` is only a cache key: a new value every 30 minutes forces a fresh fetch, and a 'no data yet'
    result is never kept longer than the current slot (so data shows up as soon as pre-market starts ~04:00 ET).
    """
    tk = str(ticker or "").strip().upper()
    if not tk:
        return None
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        et = ZoneInfo("America/New_York")
        today_et = datetime.now(et).date()
    except Exception:
        return None

    for host in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            url = f"{host}/v8/finance/chart/{quote_plus(tk)}?range=1d&interval=1m&includePrePost=true"
            resp = requests.get(url, headers=OPENINSIDER_HEADERS, timeout=10)
            if resp.status_code != 200:
                continue
            res = ((resp.json() or {}).get("chart") or {}).get("result") or []
            if not res:
                continue
            meta = res[0].get("meta") or {}
            pre_p = ((meta.get("currentTradingPeriod") or {}).get("pre")) or {}
            pre_start, pre_end = pre_p.get("start"), pre_p.get("end")
            if not pre_start or not pre_end:
                continue
            if datetime.fromtimestamp(int(pre_start), et).date() != today_et:
                return None  # latest session returned is not today's -> pre-market not started yet / holiday
            ts_list = res[0].get("timestamp") or []
            closes = ((((res[0].get("indicators") or {}).get("quote") or [{}])[0]) or {}).get("close") or []
            pre_px = None
            for t_i, c_i in zip(ts_list, closes):
                if c_i is not None and int(pre_start) <= int(t_i) < int(pre_end):
                    pre_px = float(c_i)
            if pre_px is None or pre_px <= 0:
                return None
            prev_close = _safe_float(meta.get("chartPreviousClose")) or _safe_float(meta.get("previousClose"))
            if not prev_close or prev_close <= 0:
                return None
            return {"pre": pre_px, "cp": float(prev_close)}
        except Exception:
            continue
    return None


def _build_premarket_cell(pm: dict | None) -> str:
    """Format like: -5.0%: CP $1.23 | PreM $1.07  (CP = current / last regular price, PreM = pre-market price)."""
    if not pm:
        return "N/A (belum ada data pre-market)"
    cp_v, pre_v = float(pm["cp"]), float(pm["pre"])
    pct = (pre_v - cp_v) / cp_v * 100.0
    return f"{pct:+.1f}%: CP ${cp_v:,.2f} | PreM ${pre_v:,.2f}"


@st.cache_data(ttl=1800)
def fetch_watchlist_row_data(
    ticker: str,
    name: str,
    sector: str,
    location: str,
    etf_price: float,
    etf_weight: float,
    shares_delta_pct: float | None,
    use_chromium_fallback: bool = False,
) -> dict:
    tk = ticker.strip().upper()

    # Small pacing pause to avoid Yahoo Finance burst throttling
    time.sleep(0.25)

    nf_fb = _fetch_nasdaq_finviz_fallback(tk)

    # 1. OpenInsider status (with Finviz Insider Trans cross-check when OpenInsider has no record)
    oi_df = fetch_openinsider_ticker(tk, use_chromium_fallback=use_chromium_fallback, max_results=100)
    insider_status = "⚠️ TIADA REKOD"
    top_holder_txt = f"ISWD Weight ({etf_weight:.2f}%)"
    if not oi_df.empty:
        recent_oi = oi_df.head(15)
        buys = recent_oi[recent_oi["Insider_Side"] == "Buy"]
        sells = recent_oi[recent_oi["Insider_Side"] == "Sell"]
        if len(sells) >= 4 and len(buys) == 0:
            insider_status = "🚨 JUALAN UTAMA"
        elif len(sells) > 0 and len(buys) == 0:
            insider_status = "⚠️ FAIL FORM 4"
        elif len(buys) > 0:
            insider_status = "✅ AKTIF (Belian Insider)"
        else:
            insider_status = "❌ TIADA JUALAN"
    else:
        fv_ins = str(nf_fb.get("insider_trans") or "").strip()
        fv_ins_num = _parse_metric_number(fv_ins)
        if fv_ins_num is not None:
            if fv_ins_num > 0:
                insider_status = f"✅ AKTIF (Belian {fv_ins})"
            elif fv_ins_num <= -5.0:
                insider_status = f"🚨 JUALAN UTAMA ({fv_ins})"
            elif fv_ins_num < 0:
                insider_status = f"⚠️ FAIL FORM 4 ({fv_ins})"
            else:
                insider_status = "❌ TIADA JUALAN"
        else:
            try:
                chk_resp = requests.get(build_openinsider_url(tk, max_results=10), headers=OPENINSIDER_HEADERS, timeout=10)
                if chk_resp.status_code == 200 and "unlock more content" in chk_resp.text.lower():
                    insider_status = "🔒 UNLOCK MORE CONTENT"
            except Exception:
                pass

    # OpenInsider totals for this stock (latest 100 filings): buy / sell / change / others
    oi_buy_n = oi_sell_n = oi_change_n = oi_other_n = 0
    if not oi_df.empty and "Trade Type" in oi_df.columns:
        for _oi_t in oi_df["Trade Type"]:
            _oi_k = _classify_oi_trade_type(_oi_t)
            if _oi_k == "Buy":
                oi_buy_n += 1
            elif _oi_k == "Sell":
                oi_sell_n += 1
            elif _oi_k == "Change":
                oi_change_n += 1
            else:
                oi_other_n += 1

    # 2. YFinance fundamentals, technicals, splits & news
    mcap_val = 0.0
    mcap_str = "N/A"
    split_status = "✅ BERSIH"
    price_indicator = f"USD {etf_price:,.2f}" if etf_price > 0 else "Tiada Maklumat"
    entry_zone = "Perlu Semakan"
    latest_news = "Tiada berita terkini"
    tech_forecast = "Neutral"
    action_note = "Pantau"
    debt_str = "N/A"
    cash_str = "N/A"
    de_ratio_str = "N/A"
    official_fig = "N/A"
    health_status = "⚠️ PERLU SEMAKAN"
    ev_ebit = 0.0
    net_debt_ebitda = 0.0
    adj_debt_ebitda_val = None
    de_ok_flag = None
    tier_score = 0

    roe_cell = "❌: N/A"
    pe_peg_cell = "❌: N/A"
    liquidity_cell = "❌: N/A"
    de_cell = "❌: N/A"
    tech_cells = {c: "❌: N/A" for c in TECH_SIGNAL_COLS}
    suggested_buy_cell = "N/A"
    daily_svg = _build_sparkline_svg_uri([])
    week_svg = _build_sparkline_svg_uri([])
    month_svg = _build_sparkline_svg_uri([])
    year_svg = _build_sparkline_svg_uri([])
    five_y_svg = _build_sparkline_svg_uri([])
    health_checks: list[bool] = []
    tv_url = _build_tradingview_url(tk)

    if yf is not None and tk:
        try:
            t_obj = yf.Ticker(tk)
            info = {}
            try:
                info = t_obj.info or {}
            except Exception:
                info = {}

            fast = {}
            try:
                fast = dict(t_obj.fast_info) if getattr(t_obj, "fast_info", None) is not None else {}
            except Exception:
                fast = {}

            q_fb = _fetch_yahoo_quote_fallback(tk) if (not info or _safe_float(info.get("trailingEps")) is None) else {}
            if q_fb:
                fb_map = {
                    "trailingPE": _safe_float(q_fb.get("trailingPE")),
                    "forwardPE": _safe_float(q_fb.get("forwardPE")),
                    "trailingEps": _safe_float(q_fb.get("epsTrailingTwelveMonths")),
                    "forwardEps": _safe_float(q_fb.get("epsForward")),
                    "pegRatio": _safe_float(q_fb.get("pegRatio")),
                    "returnOnEquity": _safe_float(q_fb.get("returnOnEquity")),
                    "debtToEquity": _safe_float(q_fb.get("debtToEquity")),
                    "currentRatio": _safe_float(q_fb.get("currentRatio")),
                    "quickRatio": _safe_float(q_fb.get("quickRatio")),
                    "totalDebt": _safe_float(q_fb.get("totalDebt")),
                    "totalCash": _safe_float(q_fb.get("totalCash")),
                    "ebitda": _safe_float(q_fb.get("ebitda")),
                    "revenueGrowth": _safe_float(q_fb.get("revenueGrowth")),
                    "earningsGrowth": _safe_float(q_fb.get("earningsGrowth")),
                    "enterpriseValue": _safe_float(q_fb.get("enterpriseValue")),
                    "marketCap": _safe_float(q_fb.get("marketCap")),
                    "regularMarketPrice": _safe_float(q_fb.get("regularMarketPrice")),
                    "fiftyDayAverage": _safe_float(q_fb.get("fiftyDayAverage")),
                    "twoHundredDayAverage": _safe_float(q_fb.get("twoHundredDayAverage")),
                    "exchange": q_fb.get("fullExchangeName") or q_fb.get("exchange"),
                }
                for k_f, v_f in fb_map.items():
                    if v_f is not None and _safe_float(info.get(k_f)) is None:
                        info[k_f] = v_f
                    elif k_f == "exchange" and v_f and not info.get("exchange"):
                        info["exchange"] = v_f

            bs = None
            inc = None
            q_inc = None
            try:
                bs = t_obj.balance_sheet
            except Exception:
                bs = None
            try:
                inc = t_obj.income_stmt
            except Exception:
                inc = None
            try:
                q_inc = t_obj.quarterly_income_stmt
            except Exception:
                q_inc = None

            chart_fb = _fetch_yahoo_chart_fallback(tk)
            ex_raw = str(info.get("exchange") or info.get("fullExchangeName") or fast.get("exchange") or chart_fb.get("exchange") or "")
            tv_url = _build_tradingview_url(tk, ex_raw)

            # Market Price Pattern Sparklines (daily, week, month, year, 5y)
            daily_pts = _fetch_chart_series_for_range(tk, t_obj, "1d", "15m", max_points=32)
            week_pts = _fetch_chart_series_for_range(tk, t_obj, "5d", "1h", max_points=35)
            month_pts = _fetch_chart_series_for_range(tk, t_obj, "1mo", "1d", max_points=30)
            year_pts = _fetch_chart_series_for_range(tk, t_obj, "1y", "1d", max_points=45)
            five_y_pts = _fetch_chart_series_for_range(tk, t_obj, "5y", "1wk", max_points=50)

            daily_svg = _build_sparkline_svg_uri(daily_pts)
            week_svg = _build_sparkline_svg_uri(week_pts)
            month_svg = _build_sparkline_svg_uri(month_pts)
            year_svg = _build_sparkline_svg_uri(year_pts)
            five_y_svg = _build_sparkline_svg_uri(five_y_pts)

            # Top Institutional / Major Holder
            try:
                inst_df = t_obj.institutional_holders
                if inst_df is not None and not inst_df.empty:
                    holder_col = "Holder" if "Holder" in inst_df.columns else inst_df.columns[0]
                    pct_col = next((c for c in inst_df.columns if "%" in str(c) or "pct" in str(c).lower()), None)
                    h_name = str(inst_df.iloc[0][holder_col])
                    if pct_col and pd.notna(inst_df.iloc[0][pct_col]):
                        p_val = float(inst_df.iloc[0][pct_col])
                        p_disp = p_val * 100.0 if p_val <= 1.0 else p_val
                        top_holder_txt = f"{h_name} ({p_disp:.1f}%)"
                    else:
                        top_holder_txt = h_name
            except Exception:
                pass

            # Market Cap (with Finviz fallback)
            mcap_val = float(
                _safe_float(info.get("marketCap"))
                or _safe_float(fast.get("marketCap"))
                or _safe_float(nf_fb.get("market_cap"))
                or 0.0
            )
            if mcap_val > 0:
                tier_tag = "Mega Cap" if mcap_val >= 200e9 else ("Large Cap" if mcap_val >= 10e9 else ("Mid Cap" if mcap_val >= 2e9 else "Small Cap"))
                mcap_str = f"{_fmt_short_money(mcap_val)} ({tier_tag})"

            # Stock Split check (last 365 days)
            try:
                splits = t_obj.splits
                if splits is not None and not splits.empty:
                    last_split_dt = pd.to_datetime(splits.index[-1]).tz_localize(None)
                    if (pd.Timestamp.now() - last_split_dt).days <= 365:
                        split_status = f"⚠️ SPLIT ({last_split_dt.strftime('%Y-%m-%d')})"
            except Exception:
                pass

            # Price & Moving Averages (with Finviz SMA50/SMA200 fallback)
            curr_p = float(
                _safe_float(info.get("currentPrice"))
                or _safe_float(info.get("regularMarketPrice"))
                or _safe_float(fast.get("lastPrice"))
                or _safe_float(chart_fb.get("price"))
                or _safe_float(nf_fb.get("price"))
                or etf_price
                or 0.0
            )
            if curr_p <= 0:
                try:
                    hist_5d = t_obj.history(period="5d")
                    if hist_5d is not None and not hist_5d.empty and "Close" in hist_5d.columns:
                        last_c = _safe_float(hist_5d["Close"].dropna().iloc[-1])
                        if last_c and last_c > 0:
                            curr_p = float(last_c)
                except Exception:
                    pass

            ma50 = float(
                _safe_float(info.get("fiftyDayAverage"))
                or _safe_float(fast.get("fiftyDayAverage"))
                or _safe_float(chart_fb.get("ma50"))
                or _safe_float(nf_fb.get("sma50"))
                or 0.0
            )
            ma200 = float(
                _safe_float(info.get("twoHundredDayAverage"))
                or _safe_float(fast.get("twoHundredDayAverage"))
                or _safe_float(chart_fb.get("ma200"))
                or _safe_float(nf_fb.get("sma200"))
                or 0.0
            )

            if curr_p > 0:
                if ma50 > 0 and ma200 > 0:
                    if curr_p > ma50 > ma200:
                        trend_txt = "Uptrend di atas MA50/200"
                        tech_forecast = "Bullish"
                        tier_score += 2
                    elif curr_p > ma200:
                        trend_txt = "Bertahan atas MA200"
                        tech_forecast = "Bullish / Pullback"
                        tier_score += 1
                    elif curr_p < ma50 < ma200:
                        trend_txt = "Downtrend bawah MA200"
                        tech_forecast = "Bearish"
                        tier_score -= 2
                    else:
                        trend_txt = "Sideways / Konsolidasi"
                        tech_forecast = "Neutral"
                else:
                    trend_txt = "Harga Semasa"
                price_indicator = f"USD {curr_p:,.2f} ({trend_txt})"

                z_low = round(ma200 if (ma200 > 0 and ma200 < curr_p) else curr_p * 0.92, 2)
                z_high = round(ma50 if (ma50 > 0 and ma50 <= curr_p * 1.02) else curr_p * 0.98, 2)
                if z_low > z_high:
                    z_low, z_high = z_high, z_low
                entry_zone = f"USD {z_low:,.2f} – USD {z_high:,.2f} (Zon Sokongan)"

            # Latest News
            try:
                news_list = t_obj.news or []
                if news_list:
                    first_n = news_list[0]
                    title_n = first_n.get("title") or first_n.get("content", {}).get("title") or ""
                    if title_n:
                        latest_news = title_n[:75] + ("..." if len(title_n) > 75 else "")
            except Exception:
                pass

            # Debt, Cash, FCF, Valuation Ratios
            cf_dict = fetch_cashflow_debt_metrics(tk)
            tot_debt = cf_dict["Total Debt"]
            tot_cash = cf_dict["Total Cash"]
            fcf_val = cf_dict["Free Cash Flow"]
            net_debt = cf_dict["Net Debt"]
            dte_pct = cf_dict["Debt / Equity (%)"]

            debt_str = _fmt_short_money(tot_debt)
            cash_str = _fmt_short_money(tot_cash)
            de_ratio_val = (dte_pct / 100.0) if dte_pct else 0.0
            de_ratio_str = f"{de_ratio_val:.2f}x" if dte_pct else "0.00x"
            de_ok = (dte_pct == 0.0 and tot_debt == 0.0) or (0 < dte_pct <= 150.0)
            de_cell = f"{'✅' if de_ok else '❌'}: {de_ratio_str}"
            de_ok_flag = bool(de_ok)
            health_checks.append(de_ok)

            # Return on Equity (ROE) — with statement & Finviz fallback
            roe_raw = _safe_float(info.get("returnOnEquity"))
            net_inc_stmt = _extract_stmt_value(inc, ["Net Income", "Net Income Common Stockholders"])
            if roe_raw is not None:
                roe_pct = float(roe_raw) * 100.0 if abs(float(roe_raw)) <= 2.5 else float(roe_raw)
            else:
                eq_stmt = _extract_stmt_value(bs, ["Stockholders Equity", "Total Equity Gross Minority Interest", "Common Stock Equity"])
                if net_inc_stmt != 0.0 and eq_stmt and eq_stmt != 0.0:
                    roe_pct = net_inc_stmt / eq_stmt * 100.0
                elif _safe_float(nf_fb.get("roe")) is not None:
                    roe_pct = float(nf_fb["roe"])
                else:
                    roe_pct = None

            if roe_pct is not None and _safe_float(roe_pct) is not None:
                roe_ok = roe_pct >= 12.0
                roe_cell = f"{'✅' if roe_ok else '❌'}: {roe_pct:.2f}%"
                health_checks.append(roe_ok)
            else:
                roe_cell = "❌: N/A"
                health_checks.append(False)

            # Price-to-Earnings (P/E) & PEG — with annual/quarterly income statement EPS & Nasdaq/Finviz fallback
            pe_val = _safe_float(info.get("trailingPE")) or _safe_float(info.get("forwardPE"))
            peg_val = _safe_float(info.get("pegRatio")) or _safe_float(info.get("trailingPegRatio"))
            eps_val = _safe_float(info.get("trailingEps")) or _safe_float(info.get("forwardEps"))

            if eps_val is None or eps_val == 0.0:
                q_eps = _extract_stmt_value(q_inc, ["Diluted EPS", "Basic EPS"], sum_ttm=True)
                if q_eps != 0.0:
                    eps_val = q_eps
                else:
                    stmt_eps = _extract_stmt_value(inc, ["Diluted EPS", "Basic EPS"])
                    if stmt_eps != 0.0:
                        eps_val = stmt_eps
                    else:
                        q_ni = _extract_stmt_value(q_inc, ["Net Income", "Net Income Common Stockholders"], sum_ttm=True)
                        q_sh = _extract_stmt_value(q_inc, ["Diluted Average Shares", "Basic Average Shares"])
                        if q_ni != 0.0 and q_sh and q_sh != 0.0:
                            eps_val = q_ni / q_sh
                        elif net_inc_stmt != 0.0:
                            sh_stmt = _extract_stmt_value(inc, ["Diluted Average Shares", "Basic Average Shares"])
                            if sh_stmt and sh_stmt != 0.0:
                                eps_val = net_inc_stmt / sh_stmt

            if (eps_val is None or eps_val == 0.0) and pe_val is not None and pe_val > 0 and curr_p > 0:
                eps_val = curr_p / pe_val

            if eps_val is None or eps_val == 0.0:
                if nf_fb.get("price") and curr_p <= 0:
                    curr_p = float(nf_fb["price"])
                if nf_fb.get("eps") is not None and float(nf_fb["eps"]) != 0.0:
                    eps_val = float(nf_fb["eps"])
                if pe_val is None and nf_fb.get("pe") is not None:
                    pe_val = float(nf_fb["pe"])
                if peg_val is None and nf_fb.get("peg") is not None:
                    peg_val = float(nf_fb["peg"])
                if (eps_val is None or eps_val == 0.0) and pe_val is not None and pe_val > 0 and curr_p > 0:
                    eps_val = curr_p / pe_val

            if pe_val is None and curr_p > 0 and eps_val is not None and eps_val != 0.0:
                pe_val = curr_p / eps_val

            rev_growth = _safe_float(info.get("revenueGrowth"))
            earn_growth = _safe_float(info.get("earningsGrowth"))
            if peg_val is None and pe_val is not None and pe_val > 0:
                g_src = earn_growth if (earn_growth is not None and earn_growth > 0.01) else rev_growth
                if g_src is not None and g_src > 0.01:
                    g_pct = g_src * 100.0 if abs(g_src) <= 2.5 else g_src
                    if g_pct > 0:
                        peg_val = pe_val / g_pct

            if pe_val is not None or peg_val is not None:
                pe_txt = f"P/E {pe_val:.2f}" if pe_val is not None else "P/E N/A"
                peg_txt = f"PEG {peg_val:.2f}" if peg_val is not None else "PEG N/A"
                pe_ok = (pe_val is not None and 0 < pe_val <= 35.0) and (peg_val is None or 0 < peg_val <= 2.0)
                pe_peg_cell = f"{'✅' if pe_ok else '❌'}: {pe_txt} | {peg_txt}"
                health_checks.append(pe_ok)
            else:
                if eps_val is None or eps_val == 0.0:
                    pe_peg_cell = "❌: N/A (No EPS)"
                else:
                    pe_peg_cell = "❌: P/E N/A | PEG N/A"
                health_checks.append(False)

            # Liquidity Ratios (Current Ratio & Quick Ratio) — with balance sheet & Finviz fallback
            cr_val = _safe_float(info.get("currentRatio")) or _safe_float(nf_fb.get("cr"))
            qr_val = _safe_float(info.get("quickRatio")) or _safe_float(nf_fb.get("qr"))
            curr_assets = _extract_stmt_value(bs, ["Current Assets", "Total Current Assets"])
            curr_liab = _extract_stmt_value(bs, ["Current Liabilities", "Total Current Liabilities"])
            if cr_val is None and curr_assets > 0 and curr_liab > 0:
                cr_val = curr_assets / curr_liab
            if qr_val is None and curr_liab > 0:
                inv_val = _extract_stmt_value(bs, ["Inventory", "Inventories"])
                if curr_assets > 0:
                    qr_val = (curr_assets - inv_val) / curr_liab

            if cr_val is not None or qr_val is not None:
                cr_txt = f"CR {cr_val:.2f}" if cr_val is not None else "CR N/A"
                qr_txt = f"QR {qr_val:.2f}" if qr_val is not None else "QR N/A"
                liq_ok = (cr_val is not None and cr_val >= 1.2) or (qr_val is not None and qr_val >= 1.0)
                liquidity_cell = f"{'✅' if liq_ok else '❌'}: {cr_txt} | {qr_txt}"
                health_checks.append(liq_ok)
            else:
                liquidity_cell = "❌: N/A"
                health_checks.append(False)

            # Technical confirmation: Avg Volume, RVOL, ATR, MA trend/crossover, RSI, MACD, Volume & VWAP
            tech_sig = _compute_technical_signals(tk, t_obj)
            tech_cells = tech_sig["cells"]
            suggested_buy_cell = tech_sig.get("buy_cell", "N/A")
            health_checks.extend(tech_sig["checks"])
            # Tier score (weighted by priority): pass +weight, fail -weight, no data (N/A) 0
            for _tc_name, _tc in tech_cells.items():
                _tc_w = TECH_SIGNAL_WEIGHTS.get(_tc_name, 1.0)
                _tc_s = str(_tc).strip()
                if _tc_s.startswith("✅"):
                    tier_score += _tc_w
                elif (_tc_s.startswith("❌") or _tc_s.startswith("↔️")) and "N/A" not in _tc_s:
                    tier_score -= _tc_w

            ev = float(_safe_float(info.get("enterpriseValue")) or _safe_float(nf_fb.get("ev")) or 0.0)
            if ev <= 0 and mcap_val > 0:
                ev = mcap_val + net_debt
            ebitda = float(
                _safe_float(info.get("ebitda"))
                or _extract_stmt_value(inc, ["EBITDA", "Normalized EBITDA"])
                or _safe_float(nf_fb.get("ebitda"))
                or 0.0
            )
            ebit = float(
                _safe_float(info.get("ebit"))
                or _extract_stmt_value(inc, ["EBIT", "Operating Income"])
                or _safe_float(nf_fb.get("ebit"))
                or ebitda
                or 0.0
            )
            if ev > 0 and ebit > 0:
                ev_ebit = round(ev / ebit, 1)
            if ebitda > 0:
                net_debt_ebitda = round(net_debt / ebitda, 1)
                adj_debt_ebitda_val = float(net_debt_ebitda)

            rev_txt = f"Rev {rev_growth * 100:+.1f}% YoY" if rev_growth is not None else "Laporan Kewangan"
            eps_txt = f" | EPS {eps_val:.2f}" if eps_val is not None else ""
            official_fig = f"Terkini ({rev_txt}{eps_txt})"

            # Financial Health & Tier Classification
            if fcf_val > 0 and net_debt <= 0:
                health_status = "✅ SANGAT SIHAT (Net Cash)"
                tier_score += 3
            elif fcf_val > 0 and (dte_pct < 120 or net_debt_ebitda < 2.5):
                health_status = "✅ SIHAT"
                tier_score += 2
            elif fcf_val < 0 and dte_pct > 200:
                health_status = "❌ BAHAYA (Hutang Tinggi)"
                tier_score -= 3
            else:
                health_status = "⚠️ BERISIKO"
                tier_score -= 1

            if shares_delta_pct is not None and shares_delta_pct > 0:
                tier_score += 1

        except Exception:
            pass

    if not health_checks:
        health_checks = [False, False, False, False]
    pass_cnt = sum(1 for ok in health_checks if ok)
    tot_checks = len(health_checks)
    if pass_cnt == tot_checks:
        stock_health_summary = f"✅ SIHAT ({pass_cnt}/{tot_checks})"
    elif pass_cnt >= 2:
        stock_health_summary = f"⚠️ SEDERHANA ({pass_cnt}/{tot_checks})"
    else:
        stock_health_summary = f"❌ LEMAH ({pass_cnt}/{tot_checks})"

    if tier_score >= 7 and "SIHAT" in health_status and "Bullish" in tech_forecast:
        tier_label = "Tier 1A (Premium / Buy)"
        action_note = "Hold / Accumulate"
    elif tier_score >= 5:
        tier_label = "Tier 1B (Pantau Rapat)"
        action_note = "Accumulate pada zon sokongan"
    elif tier_score >= 2:
        tier_label = "Tier 2 (Sederhana)"
        action_note = "Pantau / Tunggu Breakout"
    elif tier_score >= -7:
        tier_label = "Tier 3 (Pantau Jauh)"
        action_note = "Tunggu dasar / Elak kejar"
    else:
        tier_label = "❌ PANGKAH"
        action_note = "JANGAN BELI / JANGAN ENTRY"

    # Combined cell: "D/E | Adj. Debt/EBITDA" -> all OK = green, all failing = red, mixed = orange with per-value icons
    _de_txt = de_ratio_str if de_ok_flag is not None else "N/A"
    _adj_txt = f"{adj_debt_ebitda_val:.1f}x" if adj_debt_ebitda_val is not None else "N/A"
    _de_good = bool(de_ok_flag)
    _adj_good = adj_debt_ebitda_val is not None and adj_debt_ebitda_val <= ADJ_DEBT_EBITDA_MAX_OK
    if _de_good and _adj_good:
        de_adj_cell = f"✅: {_de_txt} | {_adj_txt}"
    elif (not _de_good) and (not _adj_good):
        de_adj_cell = f"❌: {_de_txt} | {_adj_txt}"
    else:
        de_adj_cell = (
            f"↔️ : {_de_txt} {'✅' if _de_good else '❌'} | {_adj_txt} {'✅' if _adj_good else '❌'}"
        )

    clean_name_label = re.sub(r"#.*$", "", str(name or tk)).strip() or tk
    _link_q = f"?iswd_tk={quote_plus(str(tk))}&iswd_nm={quote_plus(clean_name_label)}"
    _sb_m_link = _SUGGESTED_BUY_RE.search(str(suggested_buy_cell or ""))
    if _sb_m_link:
        _lk = lambda i: _sb_m_link.group(i).replace(",", "")
        _link_q += f"&iswd_buy={_lk(1)}&iswd_lo={_lk(3)}&iswd_hi={_lk(4)}&iswd_sl={_lk(5)}"
    clickable_name_url = f"{tv_url}{_link_q}#{quote_plus(clean_name_label)}"

    return {
        "Ticker": tk,
        "Nama Syarikat": clickable_name_url,
        "Sektor": sector,
        "Stock Health": stock_health_summary,
        "Tier Watchlist": tier_label,
        DE_ADJ_COL: de_adj_cell,
        "Return on Equity (ROE)": roe_cell,
        "Price-to-Earnings (P/E) & PEG": pe_peg_cell,
        "Liquidity Ratios": liquidity_cell,
        "Moving Averages (Trend & Crossover)": tech_cells["Moving Averages (Trend & Crossover)"],
        "Volume & VWAP (Institutional)": tech_cells["Volume & VWAP (Institutional)"],
        "MACD (12,26,9)": tech_cells["MACD (12,26,9)"],
        "RSI (14)": tech_cells["RSI (14)"],
        "Relative Volume (RVOL)": tech_cells["Relative Volume (RVOL)"],
        "ATR (14)": tech_cells["ATR (14)"],
        "Average Volume": tech_cells["Average Volume"],
        "Cadangan Harga Beli (Suggested Buy)": suggested_buy_cell,
        "_calc_price": float(locals().get("curr_p") or 0.0),
        "daily": daily_svg,
        "week": week_svg,
        "month": month_svg,
        "year": year_svg,
        "5y": five_y_svg,
        "Pemegang Saham Terbesar (% Pegangan)": top_holder_txt,
        "Status Fail Form 4 SEC (Jualan Insider)": insider_status,
        "OpenInsider Buy": int(oi_buy_n),
        "OpenInsider Sell": int(oi_sell_n),
        "OpenInsider Change": int(oi_change_n),
        "OpenInsider Others": int(oi_other_n),
        "OpenInsider Total": int(oi_buy_n + oi_sell_n + oi_change_n + oi_other_n),
        "Saiz Pasaran": mcap_str,
        "Status Split": split_status,
        "Harga Semasa / Indikator": price_indicator,
        "Zon Harga Beli (Entry)": entry_zone,
        "Berita Terbaru (News)": latest_news,
        "Ramalan Teknikal": tech_forecast,
        "Catatan Tindakan": action_note,
        "Jumlah Hutang": debt_str,
        "Kecairan Tunai (Cash)": cash_str,
        "Nisbah Hutang (D/E)": de_ratio_str,
        "Angka Rasmi": official_fig,
        "Status & Kesihatan": health_status,
        "EV/EBIT": round(float(ev_ebit), 2),
        "Net Debt/EBITDAX (Adjusted)": round(float(net_debt_ebitda), 2),
    }


def _norm_name_key(val) -> str:
    return re.sub(r"\s+", " ", str(val or "")).strip().upper()


def _compute_iswd_event_summary(snapshots_all: dict, upto_date: str, ticker_names: dict) -> dict:
    """For every ticker: dates of New Stock / Increase / Decrease / Full Sell between consecutive ISWD snapshots."""
    dates_sorted = sorted(d for d in snapshots_all.keys() if str(d) <= str(upto_date))
    index: dict = {}
    names_by_tk: dict = {}
    for d_s in dates_sorted:
        df_s = snapshots_all[d_s]
        per: dict = {}
        if df_s is not None and not df_s.empty and "Ticker" in df_s.columns:
            tks = df_s["Ticker"].astype(str).str.strip().str.upper().tolist()
            nms = df_s["Name"].astype(str).tolist() if "Name" in df_s.columns else [""] * len(df_s)
            shs = (
                pd.to_numeric(df_s["Shares"], errors="coerce").tolist()
                if "Shares" in df_s.columns
                else [float("nan")] * len(df_s)
            )
            for t_v, n_v, s_v in zip(tks, nms, shs):
                if not t_v:
                    continue
                nk = _norm_name_key(n_v)
                per.setdefault(t_v, []).append((nk, s_v))
                names_by_tk.setdefault(t_v, set()).add(nk)
        index[d_s] = per

    def _shares_for(d_s, tk_u, name_key, multi):
        entries = index.get(d_s, {}).get(tk_u)
        if not entries:
            return None
        if multi and name_key:
            entries = [e for e in entries if e[0] and (e[0] == name_key or e[0] in name_key or name_key in e[0])]
            if not entries:
                return None
        for _nk, s_v in entries:
            if s_v is not None and not pd.isna(s_v):
                return float(s_v)
        return None

    out: dict = {}
    for tk_raw, nm_raw in ticker_names.items():
        tk_u = str(tk_raw).strip().upper()
        name_key = _norm_name_key(nm_raw)
        multi = len(names_by_tk.get(tk_u, set())) > 1
        ev = {"new": [], "inc": [], "dec": [], "sell": []}
        for i_d in range(1, len(dates_sorted)):
            d_prev, d_curr = dates_sorted[i_d - 1], dates_sorted[i_d]
            p_sh = _shares_for(d_prev, tk_u, name_key, multi)
            c_sh = _shares_for(d_curr, tk_u, name_key, multi)
            if p_sh is None and c_sh is None:
                continue
            if p_sh is None:
                ev["new"].append(str(d_curr))
            elif c_sh is None:
                ev["sell"].append(str(d_curr))
            elif c_sh > p_sh:
                ev["inc"].append(str(d_curr))
            elif c_sh < p_sh:
                ev["dec"].append(str(d_curr))
        out[tk_u] = ev
    return out


def _fmt_iswd_events(dates_list: list) -> str:
    if not dates_list:
        return "0"
    return f"{len(dates_list)} — " + ", ".join(sorted(dates_list, reverse=True))


def _gh_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def trigger_and_wait_workflow(
    owner: str,
    repo: str,
    workflow_file: str,
    ref: str,
    token: str,
    status_placeholder,
    timeout_sec: int = 300,
) -> tuple[bool, str]:
    headers = _gh_headers(token)

    repo_resp = requests.get(f"https://api.github.com/repos/{owner}/{repo}", headers=headers, timeout=20)
    if repo_resp.status_code != 200:
        return False, f"Repo check failed ({repo_resp.status_code}) for `{owner}/{repo}`: {repo_resp.text}"

    repo_json = repo_resp.json()
    actual_repo = repo_json.get("name", repo)
    target_ref = ref or repo_json.get("default_branch", "main")
    start_ts = time.time()

    wf_list_resp = requests.get(
        f"https://api.github.com/repos/{owner}/{actual_repo}/actions/workflows",
        headers=headers,
        timeout=20,
    )
    target_workflow = workflow_file
    if wf_list_resp.status_code == 200:
        workflows = wf_list_resp.json().get("workflows", [])
        matched = None
        for wf in workflows:
            if os.path.basename(wf.get("path", "")) == workflow_file:
                matched = wf
                break
        if matched is None and workflows:
            matched = workflows[0]
        if matched is not None:
            target_workflow = matched.get("id") or os.path.basename(matched.get("path", workflow_file))

    dispatch_url = (
        f"https://api.github.com/repos/{owner}/{actual_repo}/actions/workflows/{target_workflow}/dispatches"
    )
    resp = requests.post(dispatch_url, headers=headers, json={"ref": target_ref}, timeout=20)
    if resp.status_code != 204:
        return False, f"GitHub API error ({resp.status_code}): {resp.text}"

    status_placeholder.info(f"Triggered workflow on `{owner}/{actual_repo}` ({target_ref}). Waiting for GitHub runner...")
    time.sleep(3)

    runs_url = f"https://api.github.com/repos/{owner}/{actual_repo}/actions/runs"
    while time.time() - start_ts < timeout_sec:
        runs_resp = requests.get(
            runs_url,
            headers=headers,
            params={"branch": target_ref, "per_page": 5},
            timeout=20,
        )
        if runs_resp.status_code == 200:
            runs = runs_resp.json().get("workflow_runs", [])
            recent_run = None
            for r in runs:
                created_at = r.get("created_at", "")
                if r.get("event") == "workflow_dispatch" and created_at >= "2020-01-01":
                    recent_run = r
                    break
            if recent_run is None and runs:
                recent_run = runs[0]

            if recent_run:
                run_status = recent_run.get("status", "queued")
                conclusion = recent_run.get("conclusion")
                run_url = recent_run.get("html_url", "")
                if run_status == "completed":
                    if conclusion == "success":
                        return True, f"Action finished (`success`). Updated data loaded! [View Run]({run_url})"
                    return False, f"Action finished with status `{conclusion or 'unknown'}`. [View Run]({run_url})"
                status_placeholder.info(f"Action status: `{run_status}`... [View Run]({run_url})")

        time.sleep(5)

    return False, "Timed out waiting for GitHub Action to complete. Check GitHub Actions tab and refresh."


@st.cache_data(ttl=60)
def load_daily_files() -> dict[str, pd.DataFrame]:
    os.makedirs(DAILY_DIR, exist_ok=True)
    files = sorted(glob.glob(os.path.join(DAILY_DIR, "*.csv")))
    snapshots: dict[str, pd.DataFrame] = {}
    for fp in files:
        dt_name = os.path.splitext(os.path.basename(fp))[0]
        with open(fp, "rb") as f:
            content = f.read()
        if parse_holdings_bytes is not None:
            df_d, parsed_dt = parse_holdings_bytes(content, fallback_date=dt_name)
            snapshots[parsed_dt or dt_name] = df_d
    return dict(sorted(snapshots.items(), reverse=True))

def _fetch_ohlc_for_chart(ticker: str, start_date: str, end_date: str, fallback_df: pd.DataFrame) -> pd.DataFrame:
    tk = str(ticker or "").strip().upper()
    ohlc = pd.DataFrame()

    if yf is not None and tk:
        try:
            start_dt = (pd.to_datetime(start_date) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
            end_dt = (pd.to_datetime(end_date) + pd.Timedelta(days=5)).strftime("%Y-%m-%d")
            hist = yf.Ticker(tk).history(start=start_dt, end=end_dt, interval="1d", auto_adjust=False)
            if hist is not None and not hist.empty and {"Open", "High", "Low", "Close"}.issubset(hist.columns):
                ohlc = hist.reset_index().copy()
                dt_col = "Date" if "Date" in ohlc.columns else ohlc.columns[0]
                ohlc["Date_str"] = pd.to_datetime(ohlc[dt_col]).dt.tz_localize(None).dt.strftime("%Y-%m-%d")
                for col in ["Open", "High", "Low", "Close", "Volume"]:
                    if col in ohlc.columns:
                        ohlc[col] = pd.to_numeric(ohlc[col], errors="coerce")
                ohlc = ohlc.dropna(subset=["Open", "High", "Low", "Close", "Date_str"])
        except Exception:
            ohlc = pd.DataFrame()

    # Fallback: synthesize candles from ISWD snapshot Price if Yahoo OHLC is unavailable
    if ohlc.empty and fallback_df is not None and not fallback_df.empty and "Price" in fallback_df.columns:
        fb = fallback_df.copy()
        fb["Date_str"] = pd.to_datetime(fb["Date"]).dt.strftime("%Y-%m-%d")
        fb["Close"] = pd.to_numeric(fb["Price"], errors="coerce")
        fb["Open"] = fb["Close"].shift(1).fillna(fb["Close"])
        fb["High"] = fb[["Open", "Close"]].max(axis=1)
        fb["Low"] = fb[["Open", "Close"]].min(axis=1)
        ohlc = fb.dropna(subset=["Open", "High", "Low", "Close", "Date_str"])

    return ohlc.sort_values("Date_str").reset_index(drop=True)


def _fetch_ohlc_for_chart(ticker: str, start_date: str, end_date: str, fallback_df: pd.DataFrame) -> pd.DataFrame:
    tk = str(ticker or "").strip().upper()
    ohlc = pd.DataFrame()

    if yf is not None and tk:
        try:
            start_dt = (pd.to_datetime(start_date) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
            end_dt = (pd.to_datetime(end_date) + pd.Timedelta(days=5)).strftime("%Y-%m-%d")
            hist = yf.Ticker(tk).history(start=start_dt, end=end_dt, interval="1d", auto_adjust=False)
            if hist is not None and not hist.empty and {"Open", "High", "Low", "Close"}.issubset(hist.columns):
                ohlc = hist.reset_index().copy()
                dt_col = "Date" if "Date" in ohlc.columns else ohlc.columns[0]
                ohlc["Date_str"] = pd.to_datetime(ohlc[dt_col]).dt.tz_localize(None).dt.strftime("%Y-%m-%d")
                for col in ["Open", "High", "Low", "Close", "Volume"]:
                    if col in ohlc.columns:
                        ohlc[col] = pd.to_numeric(ohlc[col], errors="coerce")
                ohlc = ohlc.dropna(subset=["Open", "High", "Low", "Close", "Date_str"])
        except Exception:
            ohlc = pd.DataFrame()

    if ohlc.empty and fallback_df is not None and not fallback_df.empty and "Price" in fallback_df.columns:
        fb = fallback_df.copy()
        fb["Date_str"] = pd.to_datetime(fb["Date"]).dt.strftime("%Y-%m-%d")
        fb["Close"] = pd.to_numeric(fb["Price"], errors="coerce")
        fb["Open"] = fb["Close"].shift(1).fillna(fb["Close"])
        fb["High"] = fb[["Open", "Close"]].max(axis=1)
        fb["Low"] = fb[["Open", "Close"]].min(axis=1)
        ohlc = fb.dropna(subset=["Open", "High", "Low", "Close", "Date_str"])

    return ohlc.sort_values("Date_str").reset_index(drop=True)


_YAHOO_EXCHANGE_SUFFIX = [
    ("PARIS", ".PA"), ("LONDON", ".L"), ("XETRA", ".DE"), ("FRANKFURT", ".DE"), ("DEUTSCHE", ".DE"),
    ("TOKYO", ".T"), ("HONG KONG", ".HK"), ("TORONTO", ".TO"), ("AUSTRALIA", ".AX"), ("SWISS", ".SW"),
    ("AMSTERDAM", ".AS"), ("MILAN", ".MI"), ("ITALIAN", ".MI"), ("MADRID", ".MC"), ("BOLSA", ".MC"),
    ("STOCKHOLM", ".ST"), ("COPENHAGEN", ".CO"), ("OSLO", ".OL"), ("HELSINKI", ".HE"), ("BRUSSELS", ".BR"),
    ("VIENNA", ".VI"), ("LISBON", ".LS"), ("DUBLIN", ".IR"), ("IRISH", ".IR"), ("KOREA", ".KS"),
    ("TAIWAN", ".TW"), ("SINGAPORE", ".SI"), ("TEL AVIV", ".TA"), ("NEW ZEALAND", ".NZ"),
    ("JOHANNESBURG", ".JO"), ("SAO PAULO", ".SA"), ("MEXICO", ".MX"),
]
_YAHOO_COUNTRY_SUFFIX = [
    ("FRANCE", ".PA"), ("UNITED KINGDOM", ".L"), ("GERMANY", ".DE"), ("JAPAN", ".T"), ("HONG KONG", ".HK"),
    ("CANADA", ".TO"), ("AUSTRALIA", ".AX"), ("SWITZERLAND", ".SW"), ("NETHERLANDS", ".AS"), ("ITALY", ".MI"),
    ("SPAIN", ".MC"), ("SWEDEN", ".ST"), ("DENMARK", ".CO"), ("NORWAY", ".OL"), ("FINLAND", ".HE"),
    ("BELGIUM", ".BR"), ("AUSTRIA", ".VI"), ("PORTUGAL", ".LS"), ("IRELAND", ".IR"), ("KOREA", ".KS"),
    ("TAIWAN", ".TW"), ("SINGAPORE", ".SI"), ("ISRAEL", ".TA"), ("NEW ZEALAND", ".NZ"),
    ("SOUTH AFRICA", ".JO"), ("BRAZIL", ".SA"), ("MEXICO", ".MX"), ("INDIA", ".NS"),
]
_YAHOO_CURRENCY_SUFFIX = {
    "EUR": [".PA", ".DE", ".AS", ".MI", ".MC", ".BR", ".HE", ".VI", ".LS", ".IR"], "GBP": [".L"], "CHF": [".SW"],
    "JPY": [".T"], "HKD": [".HK"], "CAD": [".TO", ".V"], "AUD": [".AX"], "SEK": [".ST"], "DKK": [".CO"],
    "NOK": [".OL"], "KRW": [".KS"], "TWD": [".TW"], "SGD": [".SI"], "ILS": [".TA"], "NZD": [".NZ"],
    "ZAR": [".JO"], "BRL": [".SA"], "MXN": [".MX"], "INR": [".NS"],
}


def _yahoo_suffix_hints(exchange: str, location: str, currency: str) -> list[str]:
    out: list[str] = []
    ex_u, lo_u, cu_u = str(exchange or "").upper(), str(location or "").upper(), str(currency or "").upper()
    for kw, suf in _YAHOO_EXCHANGE_SUFFIX:
        if kw in ex_u and suf not in out:
            out.append(suf)
    for kw, suf in _YAHOO_COUNTRY_SUFFIX:
        if kw in lo_u and suf not in out:
            out.append(suf)
    for suf in _YAHOO_CURRENCY_SUFFIX.get(cu_u.strip(), []):
        if suf not in out:
            out.append(suf)
    return out


@st.cache_data(ttl=3600, show_spinner=False)
def _resolve_yahoo_symbol(tk: str, ref_price: float, ref_date: str, hints: tuple, us_first: bool) -> tuple[str, float | None]:
    """Return (yahoo_symbol, relative price difference) for the candidate closest to the ISWD price on ref_date."""
    if yf is None or not tk or not ref_price or ref_price <= 0:
        return "", None
    bases = []
    for b in (tk, tk.replace(".", "-").replace(" ", "-")):
        if b and b not in bases:
            bases.append(b)
    suffixed = [b + s for s in hints for b in bases]
    plain = list(bases)
    generic = [b + s for s in (".PA", ".L", ".DE", ".T", ".TO", ".AX", ".SW", ".AS", ".MI", ".MC", ".ST", ".HK") for b in bases[:1]]
    cands: list[str] = []
    for sym in (plain + suffixed if us_first else suffixed + plain) + generic:
        if sym not in cands:
            cands.append(sym)

    ref_ts = pd.to_datetime(ref_date, errors="coerce")
    if pd.isna(ref_ts):
        return "", None
    best_sym, best_diff = "", None
    for sym in cands[:14]:
        try:
            h = yf.Ticker(sym).history(
                start=(ref_ts - pd.Timedelta(days=10)).strftime("%Y-%m-%d"),
                end=(ref_ts + pd.Timedelta(days=4)).strftime("%Y-%m-%d"),
                interval="1d",
                auto_adjust=False,
            )
            if h is None or h.empty or "Close" not in h.columns:
                continue
            idx = pd.DatetimeIndex(h.index)
            try:
                idx = idx.tz_localize(None)
            except TypeError:
                idx = idx.tz_convert(None)
            closes = pd.Series(pd.to_numeric(h["Close"], errors="coerce").values, index=idx).dropna()
            if closes.empty:
                continue
            upto = closes[closes.index <= ref_ts + pd.Timedelta(days=1)]
            close_v = float(upto.iloc[-1]) if not upto.empty else float(closes.iloc[0])
            diff = abs(close_v / float(ref_price) - 1.0)
            if best_diff is None or diff < best_diff:
                best_sym, best_diff = sym, diff
            if diff <= 0.06:
                break
        except Exception:
            continue
    return best_sym, best_diff


def _render_plotly_with_cursor_price(fig: go.Figure, height: int = 520) -> None:
    """Show a Plotly figure and print the price under the mouse on the right-hand y-axis."""
    try:
        import streamlit.components.v1 as components

        post_js = r"""
(function () {
  var gd = document.getElementById('{plot_id}');
  var tag = document.createElement('div');
  tag.style.cssText = 'position:fixed;display:none;pointer-events:none;z-index:9999;background:#f8fafc;color:#0f172a;font:600 12px Arial,sans-serif;padding:2px 7px;border-radius:3px;box-shadow:0 1px 4px rgba(0,0,0,.5);';
  var hl = document.createElement('div');
  hl.style.cssText = 'position:fixed;display:none;pointer-events:none;z-index:9998;height:0;border-top:1px dashed #94a3b8;';
  document.body.appendChild(hl);
  document.body.appendChild(tag);
  function hide() { tag.style.display = 'none'; hl.style.display = 'none'; }
  gd.addEventListener('mousemove', function (e) {
    var fl = gd._fullLayout;
    if (!fl || !fl.xaxis || !fl.yaxis) { return; }
    var xa = fl.xaxis, ya = fl.yaxis, r = gd.getBoundingClientRect();
    var px = e.clientX - r.left, py = e.clientY - r.top;
    var top = ya._offset, bottom = ya._offset + ya._length;
    var left = xa._offset, right = xa._offset + xa._length;
    if (px < left || px > right || py < top || py > bottom) { hide(); return; }
    var rg = ya.range;
    var val = rg[1] - ((py - top) / ya._length) * (rg[1] - rg[0]);
    tag.textContent = val.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
    tag.style.display = 'block';
    tag.style.left = (r.left + right + 2) + 'px';
    tag.style.top = (e.clientY - tag.offsetHeight / 2) + 'px';
    hl.style.display = 'block';
    hl.style.left = (r.left + left) + 'px';
    hl.style.width = (right - left) + 'px';
    hl.style.top = e.clientY + 'px';
  });
  gd.addEventListener('mouseleave', hide);

  // Keep every buy/sell vertical line reaching the bottom of the graph after pan / zoom out
  var shapes0 = (gd.layout && gd.layout.shapes) ? gd.layout.shapes : [];
  if (shapes0.length) {
    var baseLo = shapes0[0].y0;
    var busy = false;
    var syncLines = function () {
      if (busy) { return; }
      var ya = gd._fullLayout && gd._fullLayout.yaxis;
      if (!ya || !ya.range) { return; }
      var r0 = ya.range[0], r1 = ya.range[1];
      var y0 = ya.autorange ? baseLo : Math.min(baseLo, r0 - 2 * Math.abs(r1 - r0));
      var upd = {};
      for (var i = 0; i < shapes0.length; i++) { upd['shapes[' + i + '].y0'] = y0; }
      if (ya.autorange) { upd['yaxis.autorange'] = true; }
      busy = true;
      Promise.resolve(Plotly.relayout(gd, upd)).then(function () { busy = false; }, function () { busy = false; });
    };
    gd.on('plotly_relayout', function (ev) {
      var keys = Object.keys(ev || {});
      var hit = keys.some(function (k) { return k.indexOf('yaxis') === 0 || k === 'autosize'; });
      if (hit) { syncLines(); }
    });
    syncLines();
  }
})();
"""
        html_out = fig.to_html(
            include_plotlyjs="cdn",
            full_html=True,
            config={"displaylogo": False, "scrollZoom": True, "modeBarButtonsToRemove": ["select2d", "lasso2d"]},
            post_script=post_js,
            default_height=f"{height}px",
            default_width="100%",
        )
        html_out = html_out.replace("<head>", "<head><style>html,body{margin:0;padding:0;background:#111111;}</style>", 1)
        components.html(html_out, height=height + 6, scrolling=False)
    except Exception:
        st.plotly_chart(fig, use_container_width=True)


def build_investing_style_price_chart(
    ticker: str,
    snapshots_dict: dict[str, pd.DataFrame],
    selected_date: str,
    compare_date: str | None = None,
    lookback_days: int = 1826,
    chart_style: str = "Candlestick + Remarks",
    show_remarks: bool = True,
    only_filtered_comparison: bool = True,
    selected_actions: list[str] | None = None,
    name_filter: str | None = None,
    **kwargs,
) -> tuple[go.Figure, pd.DataFrame]:
    tk = str(ticker or "").strip().upper()
    snapshots_safe = snapshots_dict if isinstance(snapshots_dict, dict) else {}
    sorted_dates = sorted(snapshots_safe.keys())

    if not selected_date and sorted_dates:
        selected_date = sorted_dates[-1]

    if compare_date is None and selected_date:
        earlier_dates = [d for d in sorted_dates if d < selected_date]
        compare_date = earlier_dates[-1] if earlier_dates else None
    if compare_date is not None and str(compare_date) == str(selected_date):
        compare_date = None

    def _to_float_or_none(val) -> float | None:
        if val is None or pd.isna(val):
            return None
        try:
            f_val = float(val)
            return None if (pd.isna(f_val) or f_val in (float("inf"), float("-inf"))) else f_val
        except Exception:
            return None

    name_key = re.sub(r"\s+", " ", str(name_filter or "")).strip().upper()

    def _rows_for_stock(df_s: pd.DataFrame) -> pd.DataFrame:
        """Rows of this ticker; if several companies share the ticker, only the chosen company."""
        sub_t = df_s[df_s["Ticker"].astype(str).str.strip().str.upper() == tk]
        if sub_t.empty or not name_key or "Name" not in sub_t.columns:
            return sub_t
        nm = sub_t["Name"].astype(str).str.replace(r"\s+", " ", regex=True).str.strip().str.upper()
        keep = nm.apply(lambda s_n: bool(s_n) and (s_n == name_key or s_n in name_key or name_key in s_n))
        return sub_t[keep]

    def _get_stock_row(dt_str: str | None) -> tuple[float | None, float | None, float | None]:
        if not dt_str or dt_str not in snapshots_safe:
            return None, None, None
        df_s = snapshots_safe[dt_str]
        if df_s is None or df_s.empty or "Ticker" not in df_s.columns:
            return None, None, None
        sub = _rows_for_stock(df_s)
        if sub.empty:
            return None, None, None
        r0 = sub.iloc[0]
        sh = _to_float_or_none(r0.get("Shares"))
        pr = _to_float_or_none(r0.get("Price"))
        wt = _to_float_or_none(r0.get("Weight (%)"))
        return sh, pr, wt

    def _classify_change(p_sh: float | None, c_sh: float | None) -> tuple[str, float]:
        if p_sh is None and c_sh is None:
            return "⚪ Not Held in Both Dates", 0.0
        if p_sh is None:
            return "🟢 New Buy", float(c_sh)
        if c_sh is None:
            return "🔴 Full Sell (Removed)", -float(p_sh)
        d_sh = float(c_sh) - float(p_sh)
        if d_sh > 0:
            return "📈 Increase (Buy)", d_sh
        if d_sh < 0:
            return "📉 Decrease (Sell)", d_sh
        return "➖ Unchanged", 0.0

    prev_shares, prev_price, prev_weight = _get_stock_row(compare_date)
    curr_shares, curr_price, curr_weight = _get_stock_row(selected_date)

    if compare_date is None:
        status_label = "📌 Selected Date Snapshot"
        diff_shares = 0.0
    else:
        status_label, diff_shares = _classify_change(prev_shares, curr_shares)

    # ~6 month chart window (or the whole From -> To range when it is longer than 6 months)
    sel_dt = pd.to_datetime(selected_date, errors="coerce")
    base_dt = pd.to_datetime(compare_date, errors="coerce") if compare_date else sel_dt
    if pd.isna(base_dt):
        base_dt = sel_dt
    window_start_dt = None
    if pd.notna(sel_dt):
        window_start_dt = min(base_dt, sel_dt - pd.Timedelta(days=int(lookback_days or 183)))
    window_start_str = (
        window_start_dt.strftime("%Y-%m-%d") if window_start_dt is not None else str(compare_date or selected_date)
    )

    # The ISWD ticker alone is not enough for Yahoo (e.g. "SU" = Suncor on Yahoo but Schneider Electric = "SU.PA").
    # Pick the Yahoo symbol whose price matches the ISWD snapshot price of the chosen company.
    yahoo_sym = tk
    price_source_note = ""
    cur_txt = ""
    meta_row = None
    meta_date = None
    for d_m in [str(selected_date)] + [d_x for d_x in reversed(sorted_dates) if d_x != str(selected_date)]:
        df_m = snapshots_safe.get(d_m)
        if df_m is None or df_m.empty or "Ticker" not in df_m.columns:
            continue
        sub_m = _rows_for_stock(df_m)
        if not sub_m.empty:
            meta_row, meta_date = sub_m.iloc[0], d_m
            break
    if meta_row is not None:
        cur_txt = str(meta_row.get("Market Currency", meta_row.get("Currency", "")) or "").strip()
        if cur_txt.lower() == "nan":
            cur_txt = ""
        ref_price = _to_float_or_none(meta_row.get("Price"))
        if yf is not None and ref_price and ref_price > 0:
            ex_txt = str(meta_row.get("Exchange", "") or "")
            lo_txt = str(meta_row.get("Location", "") or "")
            hints = _yahoo_suffix_hints(ex_txt, lo_txt, cur_txt)
            us_first = lo_txt.strip().upper() in ("UNITED STATES", "USA", "US")
            sym_found, diff_found = _resolve_yahoo_symbol(tk, float(ref_price), str(meta_date), tuple(hints), us_first)
            if sym_found and diff_found is not None and diff_found <= 0.25:
                yahoo_sym = sym_found
            else:
                yahoo_sym = ""
                price_source_note = (
                    "No Yahoo symbol matched the ISWD price, so this line uses the ISWD snapshot prices only."
                )

    ohlc_df = pd.DataFrame()
    if yf is not None and yahoo_sym and window_start_dt is not None:
        try:
            start_str = (window_start_dt - pd.Timedelta(days=5)).strftime("%Y-%m-%d")
            end_str = (sel_dt + pd.Timedelta(days=3)).strftime("%Y-%m-%d")
            hist = yf.Ticker(yahoo_sym).history(start=start_str, end=end_str, interval="1d", auto_adjust=False)
            if hist is not None and not hist.empty and {"Open", "High", "Low", "Close"}.issubset(hist.columns):
                tmp = hist.reset_index().copy()
                dt_col = "Date" if "Date" in tmp.columns else tmp.columns[0]
                dt_series = pd.to_datetime(tmp[dt_col], errors="coerce")
                try:
                    dt_series = dt_series.dt.tz_localize(None)
                except TypeError:
                    try:
                        dt_series = dt_series.dt.tz_convert(None)
                    except Exception:
                        pass
                tmp["Date_str"] = dt_series.dt.strftime("%Y-%m-%d")
                for c in ["Open", "High", "Low", "Close"]:
                    tmp[c] = pd.to_numeric(tmp[c], errors="coerce")
                tmp = tmp.dropna(subset=["Open", "High", "Low", "Close", "Date_str"])
                tmp = tmp[tmp["Date_str"] <= str(selected_date)]
                if not tmp.empty:
                    ohlc_df = tmp
        except Exception:
            ohlc_df = pd.DataFrame()

    if ohlc_df.empty:
        # Fallback: build the price line from every ISWD snapshot date inside the chart window
        fb_rows = []
        for d_s in sorted_dates:
            if d_s < window_start_str or d_s > str(selected_date):
                continue
            _, pr_s, _ = _get_stock_row(d_s)
            if pr_s is not None:
                fb_rows.append({"Date_str": str(d_s), "Close": float(pr_s)})
        if fb_rows:
            fb = pd.DataFrame(fb_rows)
            fb["Close"] = pd.to_numeric(fb["Close"], errors="coerce")
            fb["Open"] = fb["Close"].shift(1).fillna(fb["Close"])
            fb["High"] = fb[["Open", "Close"]].max(axis=1)
            fb["Low"] = fb[["Open", "Close"]].min(axis=1)
            ohlc_df = fb.dropna(subset=["Open", "High", "Low", "Close", "Date_str"])[["Date_str", "Open", "High", "Low", "Close"]].copy()

    # Events: every snapshot date inside the range is compared with the snapshot before it
    sel_s = str(selected_date or "")
    base_s = str(compare_date) if compare_date else None
    scope_lo = base_s if (only_filtered_comparison and base_s) else window_start_str
    trade_actions = ["🟢 New Buy", "📈 Increase (Buy)", "📉 Decrease (Sell)", "🔴 Full Sell (Removed)"]
    actions_set = set(selected_actions) if selected_actions is not None else set(trade_actions)

    events: list[dict] = []
    for i_d in range(1, len(sorted_dates)):
        d_p, d_c = sorted_dates[i_d - 1], sorted_dates[i_d]
        if d_c <= scope_lo or d_c > sel_s:
            continue
        p_sh, p_pr, _p_wt = _get_stock_row(d_p)
        c_sh, c_pr, c_wt = _get_stock_row(d_c)
        lbl_e, diff_e = _classify_change(p_sh, c_sh)
        if lbl_e == "⚪ Not Held in Both Dates":
            continue
        if lbl_e in actions_set or d_c == sel_s:
            events.append({
                "date": d_c, "from": d_p, "label": lbl_e, "p_sh": p_sh, "c_sh": c_sh,
                "diff": diff_e, "p_pr": p_pr, "c_pr": c_pr, "c_wt": c_wt,
            })

    if not any(e["date"] == sel_s for e in events):
        events.append({
            "date": sel_s, "from": base_s or "-", "label": status_label, "p_sh": prev_shares, "c_sh": curr_shares,
            "diff": diff_shares, "p_pr": prev_price, "c_pr": curr_price, "c_wt": curr_weight,
        })
    events.sort(key=lambda e: e["date"])

    status_df = pd.DataFrame([{
        "Ticker": tk,
        "Event Date": e["date"],
        "From Snapshot": e["from"],
        "Event": e["label"],
        "Prev Shares": round(e["p_sh"], 2) if e["p_sh"] is not None else 0.0,
        "Current Shares": round(e["c_sh"], 2) if e["c_sh"] is not None else 0.0,
        "Shares Change": round(e["diff"], 2),
        "Prev Price": round(e["p_pr"], 4) if e["p_pr"] is not None else None,
        "Current Price": round(e["c_pr"], 4) if e["c_pr"] is not None else None,
        "Current Weight (%)": round(e["c_wt"], 2) if e["c_wt"] is not None else 0.0,
    } for e in events])

    fig = go.Figure()
    style_str = str(chart_style or "Candlestick + Remarks")
    price_label = yahoo_sym or f"{tk} (ISWD snapshots)"
    company_txt = f" ({name_filter})" if name_filter else ""

    # Colours / names used for every buy-sell event drawn on the graph
    style_map = {
        "🟢 New Buy": {"color": "#22c55e", "tag": "New stock"},
        "📈 Increase (Buy)": {"color": "#2f7bff", "tag": "Increase (buy)"},
        "📉 Decrease (Sell)": {"color": "#ef4444", "tag": "Decrease (sell)"},
        "🔴 Full Sell (Removed)": {"color": "#ef4444", "tag": "Full sell (remove)"},
    }
    plot_events = [e_p for e_p in events if e_p["label"] in style_map]

    y_lo = None
    y_hi = None
    if not ohlc_df.empty:
        if "Candlestick" in style_str:
            fig.add_trace(
                go.Candlestick(
                    x=ohlc_df["Date_str"],
                    open=ohlc_df["Open"],
                    high=ohlc_df["High"],
                    low=ohlc_df["Low"],
                    close=ohlc_df["Close"],
                    name=f"{price_label} Price",
                    increasing_line_color="#16a34a",
                    increasing_fillcolor="#16a34a",
                    decreasing_line_color="#ef4444",
                    decreasing_fillcolor="#ef4444",
                    whiskerwidth=0.35,
                )
            )
        if "Price Line" in style_str or "Close Line" in style_str:
            fig.add_trace(
                go.Scatter(
                    x=ohlc_df["Date_str"],
                    y=ohlc_df["Close"],
                    mode="lines+markers",
                    name=f"{price_label} Close Price",
                    line=dict(color="#3b82f6", width=2.2),
                    marker=dict(size=5, color="#3b82f6"),
                    hovertemplate="%{x}<br>Close: %{y:,.2f}<extra></extra>",
                )
            )

        candle_dates = ohlc_df["Date_str"].tolist()
        if "Candlestick" in style_str:
            p_lo, p_hi = float(ohlc_df["Low"].min()), float(ohlc_df["High"].max())
        else:
            p_lo, p_hi = float(ohlc_df["Close"].min()), float(ohlc_df["Close"].max())
        span = max(p_hi - p_lo, 0.05)
        # extra room above / below so the remark text of each event is not cut off
        y_lo = p_lo - (0.22 if plot_events else 0.08) * span
        y_hi = p_hi + (0.45 if plot_events else 0.08) * span

        def _resolve_candle_row(target_d: str | None) -> pd.Series:
            t_s = str(target_d)
            if t_s in candle_dates:
                return ohlc_df[ohlc_df["Date_str"] == t_s].iloc[0]
            earlier = [d for d in candle_dates if d <= t_s]
            pick_d = earlier[-1] if earlier else candle_dates[0]
            return ohlc_df[ohlc_df["Date_str"] == pick_d].iloc[0]

        # One diamond marker ON the price line + a coloured vertical line + a text remark for every event date
        by_label: dict[str, dict] = {}
        for k_e, ev in enumerate(plot_events):
            cfg_e = style_map[ev["label"]]
            row_c = _resolve_candle_row(ev["date"])
            x_m = str(row_c["Date_str"])
            y_m = float(row_c["Close"])
            is_sell_e = "Sell" in ev["label"]

            ev_price = ev["c_pr"] if ev["c_pr"] is not None else (ev["p_pr"] if ev["p_pr"] is not None else y_m)
            p_txt = f"{ev['p_sh']:,.0f}" if ev["p_sh"] is not None else "0"
            c_txt = f"{ev['c_sh']:,.0f}" if ev["c_sh"] is not None else "0"
            sign_e = "+" if ev["diff"] > 0 else ""
            traded_txt = f"{abs(ev['diff']):,.0f}"

            fig.add_shape(
                type="line",
                x0=x_m,
                x1=x_m,
                y0=y_lo,
                y1=y_m,
                line=dict(color=cfg_e["color"], width=2.4),
                layer="below",
            )

            if show_remarks:
                stagger_px = (k_e % 3) * 46
                fig.add_annotation(
                    x=x_m,
                    y=y_m,
                    text=(
                        f"{cfg_e['tag']}<br>"
                        f"total : {traded_txt} stock<br>"
                        f"price : {ev_price:,.2f}"
                    ),
                    showarrow=False,
                    xanchor="left",
                    yanchor="bottom" if is_sell_e else "top",
                    xshift=8,
                    yshift=(12 + stagger_px) if is_sell_e else -(12 + stagger_px),
                    align="left",
                    font=dict(size=11, color="#d1d5db"),
                )

            grp = by_label.setdefault(ev["label"], {"x": [], "y": [], "hover": []})
            grp["x"].append(x_m)
            grp["y"].append(y_m)
            grp["hover"].append(
                f"<b>{tk}</b> — {cfg_e['tag']}<br>"
                f"Date: {ev['date']}<br>"
                f"Compared With: {ev['from']}<br>"
                f"Shares: {p_txt} -> {c_txt} ({sign_e}{ev['diff']:,.2f})<br>"
                f"Traded: {traded_txt} stock<br>"
                f"Price: {ev_price:,.2f}"
            )

        for lbl_e, grp in by_label.items():
            cfg_e = style_map[lbl_e]
            fig.add_trace(
                go.Scatter(
                    x=grp["x"],
                    y=grp["y"],
                    mode="markers",
                    name=f"{cfg_e['tag']} ({len(grp['x'])})",
                    showlegend=False,
                    marker=dict(
                        symbol="diamond",
                        size=14,
                        color="#facc15",
                        line=dict(color="#f59e0b", width=1.5),
                    ),
                    hovertext=grp["hover"],
                    hoverinfo="text",
                )
            )
            fig.add_trace(
                go.Scatter(
                    x=grp["x"],
                    y=grp["y"],
                    mode="markers",
                    showlegend=False,
                    marker=dict(symbol="circle", size=5, color=cfg_e["color"]),
                    hoverinfo="skip",
                )
            )

    n_trade_events = sum(1 for e in events if e["label"] in trade_actions)
    fig.update_layout(
        title=f"{tk}{company_txt} — {n_trade_events} Buy/Sell event(s) | {base_s or sel_s} → {sel_s}",
        xaxis_title=None,
        yaxis_title=f"Price ({cur_txt})" if cur_txt else "Price",
        xaxis_rangeslider_visible=False,
        template="plotly_dark",
        hovermode="closest",
        dragmode="pan",
        height=520,
        margin=dict(t=60, b=65, l=30, r=80),
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0),
        xaxis=dict(
            showspikes=True,
            spikemode="across",
            spikesnap="cursor",
            spikedash="dash",
            spikecolor="#94a3b8",
            spikethickness=1,
            showline=True,
            linecolor="#475569",
            range=(
                [window_start_str, (sel_dt + pd.Timedelta(days=2)).strftime("%Y-%m-%d")]
                if window_start_dt is not None
                else None
            ),
        ),
        # Price axis on the RIGHT side; the live price under the mouse is drawn on it by
        # _render_plotly_with_cursor_price() below.
        yaxis=dict(
            side="right",
            tickformat=",.2f",
            showline=True,
            linecolor="#475569",
            range=[y_lo, y_hi] if y_lo is not None else None,
        ),
    )
    if price_source_note:
        fig.add_annotation(
            xref="paper", yref="paper", x=0.0, y=-0.12, showarrow=False, xanchor="left",
            text=price_source_note, font=dict(size=11, color="#fbbf24"),
        )
    return fig, status_df


def _classify_trade_action(row: pd.Series) -> str:
    prev_shares = row.get("Shares_prev")
    curr_shares = row.get("Shares_curr")
    if pd.isna(prev_shares) and pd.notna(curr_shares):
        return "🟢 New Buy"
    if pd.notna(prev_shares) and pd.isna(curr_shares):
        return "🔴 Full Sell (Removed)"
    diff = (curr_shares or 0.0) - (prev_shares or 0.0)
    if diff > 0:
        return "📈 Increase (Buy)"
    if diff < 0:
        return "📉 Decrease (Sell)"
    return "➖ Unchanged"


def _build_number_column_config(df: pd.DataFrame) -> dict:
    num_cols = df.select_dtypes(include=["number"]).columns
    return {col: st.column_config.NumberColumn(col, format="%,.2f") for col in num_cols}


def _apply_column_filters(df: pd.DataFrame, key_prefix: str, skip_cols=()) -> pd.DataFrame:
    """Per-column filters for a table: pick columns, then filter each one.

    Text columns: pick values (few unique values) or 'contains' search. Number columns: min / max.
    Boolean columns: True / False. Returns the filtered DataFrame.
    """
    if df is None or df.empty:
        return df
    filterable = [c for c in df.columns if c not in skip_cols]
    out = df
    with st.expander("🔎 Filter Setiap Kolum (Column Filters)"):
        chosen_cols = st.multiselect(
            "Pilih kolum untuk ditapis",
            filterable,
            default=[],
            key=f"{key_prefix}_filter_cols",
        )
        for col in chosen_cols:
            k_base = f"{key_prefix}_flt_{col}"
            ser_all = df[col]
            if pd.api.types.is_bool_dtype(ser_all):
                pick_b = st.selectbox(f"{col}", ["Semua", "True", "False"], key=k_base)
                if pick_b != "Semua":
                    out = out[out[col].astype(bool) == (pick_b == "True")]
            elif pd.api.types.is_numeric_dtype(ser_all):
                n_lo, n_hi = st.columns(2)
                with n_lo:
                    v_min = st.number_input(f"{col} — min", value=None, key=k_base + "_min")
                with n_hi:
                    v_max = st.number_input(f"{col} — max", value=None, key=k_base + "_max")
                num_ser = pd.to_numeric(out[col], errors="coerce")
                if v_min is not None:
                    out = out[num_ser >= float(v_min)]
                    num_ser = pd.to_numeric(out[col], errors="coerce")
                if v_max is not None:
                    out = out[num_ser <= float(v_max)]
            else:
                txt_all = ser_all.astype(str)
                uniq = sorted(txt_all.dropna().unique().tolist())
                if len(uniq) <= 25:
                    picked = st.multiselect(f"{col}", uniq, default=[], key=k_base + "_pick")
                    if picked:
                        out = out[out[col].astype(str).isin(picked)]
                else:
                    needle = st.text_input(f"{col} — mengandungi (contains)", "", key=k_base + "_txt")
                    if needle.strip():
                        out = out[out[col].astype(str).str.contains(needle.strip(), case=False, na=False, regex=False)]
        st.caption(f"Menunjukkan {len(out):,} / {len(df):,} baris")
    return out


# ---------------------------------------------------------------------------------------------
# GitHub auto-save: ticks / holdings / capital are copied to a separate branch of the repo, so they
# survive an app reboot or redeploy (the app server's own disk is wiped at that time).
# ---------------------------------------------------------------------------------------------
def _gh_data_cfg() -> dict | None:
    token = st.secrets.get("GITHUB_DATA_TOKEN", "") or st.secrets.get("GITHUB_TOKEN", "")
    if not token:
        return None
    owner = st.secrets.get("GITHUB_DATA_OWNER", DEFAULT_OWNER)
    repo = st.secrets.get("GITHUB_DATA_REPO", DEFAULT_REPO)
    return {
        "token": token,
        "api": f"https://api.github.com/repos/{owner}/{repo}",
        "branch": st.secrets.get("GITHUB_DATA_BRANCH", "user-data"),
    }


@st.cache_resource
def _gh_sync_state() -> dict:
    # shared by all sessions of this running app
    return {"lock": threading.RLock(), "synced": set(), "errors": {}, "retry_at": {}}


def _gh_get_file(cfg: dict, path: str):
    return requests.get(
        f"{cfg['api']}/contents/{path}", headers=_gh_headers(cfg["token"]),
        params={"ref": cfg["branch"]}, timeout=20,
    )


def _gh_ensure_branch(cfg: dict) -> None:
    hdr = _gh_headers(cfg["token"])
    if requests.get(f"{cfg['api']}/git/ref/heads/{cfg['branch']}", headers=hdr, timeout=20).status_code == 200:
        return
    info = requests.get(cfg["api"], headers=hdr, timeout=20)
    info.raise_for_status()
    base = requests.get(f"{cfg['api']}/git/ref/heads/{info.json()['default_branch']}", headers=hdr, timeout=20)
    base.raise_for_status()
    made = requests.post(
        f"{cfg['api']}/git/refs", headers=hdr, timeout=20,
        json={"ref": f"refs/heads/{cfg['branch']}", "sha": base.json()["object"]["sha"]},
    )
    if made.status_code not in (201, 422):   # 422 = branch already exists
        made.raise_for_status()


def _gh_upload(cfg: dict, local_path: str) -> None:
    path = local_path.replace(os.sep, "/")
    with open(local_path, "rb") as f_up:
        content = base64.b64encode(f_up.read()).decode("ascii")
    _gh_ensure_branch(cfg)
    body = {"message": f"Auto-save {path} [skip ci]", "content": content, "branch": cfg["branch"]}
    old = _gh_get_file(cfg, path)
    if old.status_code == 200:
        body["sha"] = old.json()["sha"]
    elif old.status_code != 404:
        old.raise_for_status()
    put = requests.put(f"{cfg['api']}/contents/{path}", headers=_gh_headers(cfg["token"]), json=body, timeout=20)
    put.raise_for_status()


def _gh_pull(local_path: str) -> bool:
    """Once per app start: bring the saved copy from GitHub. True = safe to use and overwrite."""
    cfg = _gh_data_cfg()
    if cfg is None:
        return True
    state = _gh_sync_state()
    with state["lock"]:
        if local_path in state["synced"]:
            return True
        if time.time() < state["retry_at"].get(local_path, 0.0):
            return False
        try:
            resp = _gh_get_file(cfg, local_path.replace(os.sep, "/"))
            if resp.status_code == 200:
                raw = base64.b64decode(resp.json()["content"])
                os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
                with open(local_path, "wb") as f_dl:
                    f_dl.write(raw)
            elif resp.status_code != 404:
                resp.raise_for_status()
        except Exception as exc:
            state["errors"][local_path] = f"Cannot read from GitHub: {exc}"
            state["retry_at"][local_path] = time.time() + 30
            return False
        state["synced"].add(local_path)
        state["errors"].pop(local_path, None)
        # nothing on GitHub yet but this server still has a file: upload it now
        if resp.status_code == 404 and os.path.exists(local_path):
            _gh_push(local_path)
        return True


def _gh_push(local_path: str) -> bool:
    cfg = _gh_data_cfg()
    if cfg is None:
        return False
    state = _gh_sync_state()
    with state["lock"]:
        # never overwrite the GitHub copy if it was not read first
        if local_path not in state["synced"]:
            _gh_pull(local_path)
            return False
        try:
            _gh_upload(cfg, local_path)
        except Exception as exc:
            state["errors"][local_path] = f"Cannot save to GitHub: {exc}"
            return False
        state["errors"].pop(local_path, None)
        return True


def _gh_show_status() -> None:
    if _gh_data_cfg() is None:
        st.warning("GitHub auto-save is OFF: add GITHUB_TOKEN to Streamlit Secrets.")
        return
    errors = _gh_sync_state()["errors"]
    if errors:
        st.error("GitHub auto-save problem. Download a backup now.\n\n" + "\n\n".join(errors.values()))
    else:
        st.caption(f"☁️ GitHub auto-save ON (branch `{_gh_data_cfg()['branch']}`)")


WATCHLIST_FILE = os.path.join("data", "watchlist_checked.json")
WATCH_COL = "⭐ Watch"


def _load_watchlist_checked() -> set[str]:
    _gh_pull(WATCHLIST_FILE)
    try:
        if os.path.exists(WATCHLIST_FILE):
            with open(WATCHLIST_FILE, "r", encoding="utf-8") as f_w:
                data_w = json.load(f_w)
            return {str(x).strip().upper() for x in data_w if str(x).strip()}
    except Exception:
        pass
    return set()


def _save_watchlist_checked(tickers: set[str]) -> None:
    try:
        os.makedirs(os.path.dirname(WATCHLIST_FILE), exist_ok=True)
        with open(WATCHLIST_FILE, "w", encoding="utf-8") as f_w:
            json.dump(sorted(tickers), f_w)
        _gh_push(WATCHLIST_FILE)
    except Exception:
        pass


# ---------------------------------------------------------------------------------------------
# My Holdings (positions you bought): saved in a small file so the chart window can read it too
# ---------------------------------------------------------------------------------------------
HOLDINGS_FILE = os.path.join("data", "holdings.json")


# ---------------------------------------------------------------------------------------------
# Quick Ranking across all ⭐ ticked charts (built only from each stock's own table cells)
# ---------------------------------------------------------------------------------------------
def _qr_num(pattern: str, text: str) -> float | None:
    m = re.search(pattern, str(text or ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except Exception:
        return None


def _qr_ok(cell) -> bool:
    return str(cell or "").strip().startswith("✅")


_QR_NEWS_RULES = [
    (("earnings", "eps", "revenue", "guidance", "outlook", "forecast", "beat", "miss", "profit", "quarter", "results"), "Earnings / guidance", 3),
    (("upgrade", "downgrade", "price target", "analyst", "rating", "initiate", "overweight", "underweight"), "Analyst rating", 3),
    (("fda", "approval", "trial", "recall", "lawsuit", "sues", "probe", "investigation", "settlement", "antitrust", "sec "), "Regulatory / legal", 3),
    (("acquire", "acquisition", "merger", "buyout", "takeover", "spin-off", "divest", "deal"), "M&A / deal", 3),
    (("tariff", "sanction", "export", "trade war", "ban "), "Trade / geopolitics", 2),
    (("layoff", "job cuts", "restructur", "ceo", "cfo", "resign", "steps down", "appoint"), "Management / restructuring", 2),
    (("buyback", "repurchase", "dividend", "stock split"), "Capital return", 2),
    (("contract", "partnership", "launch", "data center", "chip", "ai "), "Business / product", 1),
    (("oil", "crude", "gold", "copper", "fed ", "rate cut", "inflation"), "Macro / commodity", 1),
]


@st.cache_data(ttl=900, show_spinner=False)
def _qr_news_driver(tk: str) -> dict:
    """Latest price move (1D / 5D) + the most important recent Yahoo Finance headline for a ticker."""
    out: dict = {"chg1d": None, "chg5d": None, "title": "", "tag": "", "pub": "", "date": ""}
    t_obj = None
    try:
        t_obj = yf.Ticker(tk) if yf is not None else None
    except Exception:
        t_obj = None

    try:
        h = _fetch_ohlcv_history(tk, t_obj, "3mo")
        if h is not None and not h.empty and "Close" in h.columns:
            c = pd.to_numeric(h["Close"], errors="coerce").dropna()
            if len(c) >= 2:
                out["chg1d"] = float((c.iloc[-1] / c.iloc[-2] - 1.0) * 100.0)
            if len(c) >= 6:
                out["chg5d"] = float((c.iloc[-1] / c.iloc[-6] - 1.0) * 100.0)
    except Exception:
        pass

    try:
        items = (t_obj.news or []) if t_obj is not None else []
    except Exception:
        items = []
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    best = None
    for idx, it in enumerate(items[:12]):
        try:
            ct = it.get("content") if isinstance(it.get("content"), dict) else {}
            title = str(it.get("title") or ct.get("title") or "").strip()
            if not title:
                continue
            pub = str(
                it.get("publisher")
                or (ct.get("provider") or {}).get("displayName")
                or ""
            ).strip()
            dt = None
            raw_dt = ct.get("pubDate") or ct.get("displayTime")
            if raw_dt:
                dt = pd.to_datetime(raw_dt, errors="coerce", utc=True)
            elif it.get("providerPublishTime"):
                dt = pd.to_datetime(int(it["providerPublishTime"]), unit="s", utc=True)
            if dt is not None and pd.notna(dt):
                dt = dt.tz_localize(None)
                age_days = max((now - dt).total_seconds() / 86400.0, 0.0)
            else:
                age_days = 30.0
            low = " " + title.lower() + " "
            tag, pts = "General news", 0
            for kws, lbl, w in _QR_NEWS_RULES:
                if any(k in low for k in kws) and w > pts:
                    tag, pts = lbl, w
            fresh = 2 if age_days <= 2 else (1 if age_days <= 7 else 0)
            rank_val = pts * 2 + fresh - idx * 0.05
            if best is None or rank_val > best[0]:
                best = (rank_val, title, tag, pub, dt)
        except Exception:
            continue
    if best:
        _, title, tag, pub, dt = best
        out["title"] = title[:110] + ("..." if len(title) > 110 else "")
        out["tag"] = tag
        out["pub"] = pub
        out["date"] = dt.strftime("%d %b") if (dt is not None and pd.notna(dt)) else ""
    return out



def _build_watch_ranking(src: pd.DataFrame, tickers: set[str]) -> pd.DataFrame:
    """Rank ticked stocks. Every score point / reason comes from that stock's own indicator cells."""
    from urllib.parse import unquote_plus as _unq_qr

    rows: list[dict] = []
    if src is None or src.empty or "Ticker" not in src.columns:
        return pd.DataFrame()
    for _, r in src.iterrows():
        tk = str(r.get("Ticker", "")).strip().upper()
        if tk not in tickers:
            continue

        name_raw = str(r.get("Nama Syarikat", "") or "")
        name = _unq_qr(name_raw.split("#", 1)[1]) if "#" in name_raw else tk

        ma_c = str(r.get("Moving Averages (Trend & Crossover)", ""))
        de_c = str(r.get(DE_ADJ_COL, ""))
        roe_c = str(r.get("Return on Equity (ROE)", ""))
        pe_c = str(r.get("Price-to-Earnings (P/E) & PEG", ""))
        liq_c = str(r.get("Liquidity Ratios", ""))
        macd_c = str(r.get("MACD (12,26,9)", ""))
        rsi_c = str(r.get("RSI (14)", ""))
        rv_c = str(r.get("Relative Volume (RVOL)", ""))
        atr_c = str(r.get("ATR (14)", ""))
        vw_c = str(r.get("Volume & VWAP (Institutional)", ""))
        sb_c = str(r.get(SUGGESTED_BUY_COL, ""))
        tier = str(r.get("Tier Watchlist", ""))

        price = _safe_float(r.get("_calc_price")) or 0.0
        if price <= 0:
            price = _qr_num(r"USD\s*([\d,]+(?:\.\d+)?)", r.get("Harga Semasa / Indikator", "")) or 0.0

        atr_pct = _qr_num(r"\(([\d.]+)%\s*harga\)", atr_c)
        rvol = _qr_num(r"([\d.]+)x\s*\(", rv_c)
        rsi_v = _qr_num(r":\s*([\d.]+)\s*\(", rsi_c)
        hist_v = _qr_num(r"Hist\s*([+-]?[\d.]+)", macd_c)
        pe_v = _qr_num(r"P/E\s*([\d.]+)", pe_c)
        roe_v = _qr_num(r":\s*(-?[\d.]+)%", roe_c)
        _m_de = re.search(r":\s*(-?[\d.]+)x[^|]*\|\s*(-?[\d.]+)x", de_c)
        de_v = float(_m_de.group(1)) if _m_de else _qr_num(r":\s*(-?[\d.]+)x", de_c)
        adj_v = float(_m_de.group(2)) if _m_de else None
        cr_v = _qr_num(r"CR\s*([\d.]+)", liq_c)

        m_sb = _SUGGESTED_BUY_RE.search(sb_c)
        buy = zlo = zhi = sl = None
        if m_sb:
            buy = float(m_sb.group(1).replace(",", ""))
            zlo = float(m_sb.group(3).replace(",", ""))
            zhi = float(m_sb.group(4).replace(",", ""))
            sl = float(m_sb.group(5).replace(",", ""))
        gap_pct = ((price - buy) / price * 100.0) if (buy and price > 0) else None
        in_zone = bool(zlo is not None and zhi is not None and price > 0 and zlo <= price <= zhi * 1.005)

        # ---- trend (from the Moving Averages cell)
        if "Uptrend" in ma_c:
            trend, t_pts = "uptrend", 3
        elif "Pullback" in ma_c:
            trend, t_pts = "pullback", 2
        elif "Downtrend" in ma_c:
            trend, t_pts = "downtrend", -3
        else:
            trend, t_pts = "sideways", 0
        cross_pts = 1 if "Golden Cross" in ma_c else (-2 if "Death Cross" in ma_c else 0)

        score = float(t_pts + cross_pts)
        if "1A" in tier:
            score += 3
        elif "1B" in tier:
            score += 2
        elif "Tier 2" in tier:
            score += 1
        elif "PANGKAH" in tier:
            score -= 3

        # ---- distance to the suggested buy zone
        if buy is None:
            score -= 1
        elif in_zone or (gap_pct is not None and gap_pct <= 0):
            score += 3
        elif gap_pct <= 3:
            score += 2
        elif gap_pct <= 8:
            score += 1
        elif gap_pct > 15:
            score -= 2

        # ---- volatility
        if atr_pct is not None:
            if atr_pct < 3:
                score += 2
            elif atr_pct <= 5:
                score += 1
            elif atr_pct > 7:
                score -= 2

        # ---- momentum / volume confirmation
        if rsi_v is not None:
            if 40 <= rsi_v <= 65:
                score += 1
            elif rsi_v > 70:
                score -= 1
        score += 1 if (hist_v is not None and hist_v > 0) else -1
        if rvol is not None and rvol >= 1.0:
            score += 1
        if _qr_ok(vw_c):
            score += 1

        # ---- fundamentals
        _lev_ok = (de_v is not None and de_v <= DE_MAX_OK) and (adj_v is None or adj_v <= ADJ_DEBT_EBITDA_MAX_OK)
        fund_ok = [_lev_ok, _qr_ok(roe_c), _qr_ok(pe_c), _qr_ok(liq_c)]
        score += sum(1 for x in fund_ok if x) - sum(1 for x in fund_ok if not x) * 0.5
        if roe_v is not None and roe_v < 0:
            score -= 1.5

        # ---- preferred style
        fund_pts = sum(1 for x in fund_ok if x)
        long_ok = fund_pts >= 3 and trend in ("uptrend", "pullback") and (atr_pct is None or atr_pct <= 6.0)
        near_buy = in_zone or (gap_pct is not None and gap_pct <= 8)
        swing_ok = (atr_pct is not None and atr_pct >= 2.5) and near_buy and trend != "downtrend"
        if long_ok and swing_ok:
            style = "Short & Long"
        elif long_ok:
            style = "Long Trade"
        elif swing_ok:
            style = "Short Swing"
        elif fund_pts >= 2 and trend != "downtrend":
            style = "Long Trade"
        else:
            style = "Short Swing"

        # ---- reason text (each phrase is taken from that stock's own chart / table data)
        parts: list[str] = []
        if trend == "uptrend":
            parts.append("clean uptrend (price > MA50 > MA200)")
        elif trend == "pullback":
            parts.append("pullback still above SMA 200")
        elif trend == "downtrend":
            parts.append("still in a broader downtrend (below MA50/MA200)")
        else:
            parts.append("sideways / consolidating structure")
        if "Golden Cross" in ma_c:
            parts[-1] += " with a fresh Golden Cross"
        elif "Death Cross" in ma_c:
            parts[-1] += " but a recent Death Cross"

        if atr_pct is not None:
            if atr_pct < 3:
                parts.append(f"low volatility ({atr_pct:.1f}% ATR)")
            elif atr_pct <= 5:
                parts.append(f"moderate {atr_pct:.1f}% ATR")
            else:
                parts.append(f"{atr_pct:.1f}% ATR swings")

        if buy is not None:
            if in_zone or (gap_pct is not None and gap_pct <= 0):
                parts.append(f"already inside its ${buy:,.2f} buy zone")
            elif gap_pct is not None and gap_pct <= 8:
                parts.append(f"close to its ${buy:,.2f} buy zone ({gap_pct:.1f}% away)")
            else:
                parts.append(f"{gap_pct:.1f}% above its ${buy:,.2f} buy zone, so waiting is safer")

        val_bits = []
        if pe_v is not None:
            val_bits.append(f"P/E {pe_v:.2f}")
        if roe_v is not None:
            val_bits.append(f"ROE {roe_v:.2f}%")
        if val_bits:
            tag = "solid" if fund_pts >= 3 else ("mixed" if fund_pts == 2 else "weak")
            parts.append(f"{tag} fundamentals ({', '.join(val_bits)})")
        if roe_v is not None and roe_v < 0:
            parts.append("negative ROE")
        if adj_v is not None and adj_v > ADJ_DEBT_EBITDA_MAX_OK:
            parts.append(f"high leverage (Adj Debt/EBITDA {adj_v:.1f}x)")
        elif adj_v is not None and adj_v <= 0:
            parts.append("net cash balance sheet")
        if rvol is not None and rvol >= 1.0:
            parts.append(f"active volume ({rvol:.2f}x RVOL)")
        if rsi_v is not None and rsi_v > 70:
            parts.append(f"overbought RSI {rsi_v:.0f}")
        if hist_v is not None and hist_v <= 0 and trend in ("downtrend", "sideways"):
            parts.append("MACD still bearish")

        reason = ", ".join(parts[:6])
        reason = reason[0].upper() + reason[1:] + "."

        # chart link: same URL pattern as the 'Nama Syarikat' column (opens the full-window chart)
        _qs = f"?iswd_tk={quote_plus(tk)}&iswd_nm={quote_plus(name)}"
        if m_sb:
            _qs += (
                f"&iswd_buy={m_sb.group(1).replace(',', '')}&iswd_lo={m_sb.group(3).replace(',', '')}"
                f"&iswd_hi={m_sb.group(4).replace(',', '')}&iswd_sl={m_sb.group(5).replace(',', '')}"
            )
        company_link = f"{INVESTING_CHART_URL}{_qs}#{quote_plus(name)}"

        # ---- why the stock moved: price move + most important recent headline / catalyst
        why_txt = ""
        try:
            nd = _qr_news_driver(tk)
            mv = []
            if nd.get("chg1d") is not None:
                mv.append(f"{nd['chg1d']:+.1f}% 1D")
            if nd.get("chg5d") is not None:
                mv.append(f"{nd['chg5d']:+.1f}% 5D")
            ref = nd.get("chg5d") if nd.get("chg5d") is not None else nd.get("chg1d")
            arrow = "▲" if (ref is not None and ref > 0) else ("▼" if (ref is not None and ref < 0) else "•")
            lead = f"{arrow} {' / '.join(mv)}" if mv else "Move N/A"
            if nd.get("title"):
                src_bits = ", ".join(x for x in (nd.get("pub"), nd.get("date")) if x)
                why_txt = f"{lead} — [{nd['tag']}] {nd['title']}" + (f" ({src_bits})" if src_bits else "")
            else:
                tech_bits = []
                if "Golden Cross" in ma_c:
                    tech_bits.append("fresh Golden Cross")
                if "Death Cross" in ma_c:
                    tech_bits.append("recent Death Cross")
                if rvol is not None:
                    tech_bits.append(f"{rvol:.2f}x RVOL")
                if hist_v is not None:
                    tech_bits.append("MACD bullish" if hist_v > 0 else "MACD bearish")
                why_txt = f"{lead} — no fresh headline found; move looks technical ({', '.join(tech_bits) or 'no clear catalyst'})"
        except Exception:
            why_txt = "News / catalyst data unavailable"
        ins_c = str(r.get("Status Fail Form 4 SEC (Jualan Insider)", ""))
        if "JUALAN UTAMA" in ins_c:
            why_txt += " | Insider: heavy selling (Form 4)"
        elif "Belian" in ins_c:
            why_txt += " | Insider: buying (Form 4)"
        if "SPLIT" in str(r.get("Status Split", "")):
            why_txt += f" | {str(r.get('Status Split'))}"

        rows.append(
            {
                "Ticker": tk,
                "Company": company_link,
                "Score": round(score, 1),
                "Preferred": style,
                "Price": f"${price:,.2f}" if price > 0 else "N/A",
                "Buy Zone": f"${zlo:,.2f}–${zhi:,.2f} (SL ${sl:,.2f})" if buy is not None else "N/A",
                "Reason": reason,
                "Why Up / Down (News & Catalysts)": why_txt,
            }
        )

    if not rows:
        return pd.DataFrame()
    out = pd.DataFrame(rows).sort_values("Score", ascending=False).reset_index(drop=True)
    out.insert(0, "Rank", range(1, len(out) + 1))
    return out



def _load_holdings() -> list[dict]:
    """[{date, symbol, side BUY/SELL, shares, price, name}, ...] (one row per transaction)."""
    out: list[dict] = []
    _gh_pull(HOLDINGS_FILE)
    try:
        if os.path.exists(HOLDINGS_FILE):
            with open(HOLDINGS_FILE, "r", encoding="utf-8") as f_h:
                raw_h = json.load(f_h)
            for r_h in raw_h if isinstance(raw_h, list) else []:
                try:
                    sym_h = str(r_h.get("symbol", "")).strip().upper()
                    sh_h = float(r_h.get("shares"))
                    px_h = float(r_h.get("price"))
                    side_h = "SELL" if str(r_h.get("side", "BUY")).strip().upper() == "SELL" else "BUY"
                    if not sym_h or sh_h <= 0 or px_h <= 0:
                        continue
                    out.append({
                        "date": str(r_h.get("date") or "")[:10], "symbol": sym_h, "side": side_h,
                        "shares": sh_h, "price": px_h, "name": str(r_h.get("name") or "").strip(),
                    })
                except Exception:
                    continue
    except Exception:
        return []
    return out


def _save_holdings(txs: list[dict]) -> bool:
    try:
        os.makedirs(os.path.dirname(HOLDINGS_FILE), exist_ok=True)
        with open(HOLDINGS_FILE, "w", encoding="utf-8") as f_h:
            json.dump(txs, f_h, ensure_ascii=False, indent=1)
        _gh_push(HOLDINGS_FILE)
        return True
    except Exception:
        return False


def _hold_capital_file() -> str:
    return os.path.join(os.path.dirname(HOLDINGS_FILE) or ".", "holdings_capital.json")


def _load_hold_capital() -> float:
    _gh_pull(_hold_capital_file())
    try:
        fp_c = _hold_capital_file()
        if os.path.exists(fp_c):
            with open(fp_c, "r", encoding="utf-8") as f_c:
                return max(0.0, float((json.load(f_c) or {}).get("capital") or 0.0))
    except Exception:
        pass
    return 0.0


def _save_hold_capital(val: float) -> bool:
    try:
        fp_c = _hold_capital_file()
        os.makedirs(os.path.dirname(fp_c) or ".", exist_ok=True)
        with open(fp_c, "w", encoding="utf-8") as f_c:
            json.dump({"capital": float(val)}, f_c)
        _gh_push(fp_c)
        return True
    except Exception:
        return False


def _hold_metric_html(label: str, value: str, color: str, delta: str = "", delta_up: bool = True) -> str:
    """Looks like st.metric, but the big number can have its own colour."""
    d_html = ""
    if delta:
        d_col, d_bg, d_ar = ("#3dd56d", "rgba(61,213,109,0.16)", "↑") if delta_up else ("#ff6c6c", "rgba(255,108,108,0.16)", "↓")
        d_html = (
            f'<div style="display:inline-block;margin-top:2px;padding:0 8px;border-radius:16px;background:{d_bg};'
            f'color:{d_col};font-size:14px;line-height:1.6;">{d_ar} {delta}</div>'
        )
    return (
        '<div style="padding:0 0 4px 0;">'
        f'<div style="font-size:14px;opacity:0.6;line-height:1.5;">{label}</div>'
        f'<div style="font-size:2.25rem;line-height:1.25;font-weight:400;color:{color};">{value}</div>'
        f'{d_html}</div>'
    )


def _hold_replay(txs: list[dict]) -> tuple[dict, list[dict]]:
    """Average-cost method. Returns ({symbol: {shares, avg, cost, realized, name}}, transactions + running total)."""
    pos: dict = {}
    ann: list[dict] = []
    order = sorted(range(len(txs)), key=lambda i_t: (txs[i_t].get("date") or "9999-99-99", i_t))
    for i_t in order:
        t_h = txs[i_t]
        p_h = pos.setdefault(t_h["symbol"], {"shares": 0.0, "cost": 0.0, "realized": 0.0, "name": ""})
        if t_h.get("name"):
            p_h["name"] = t_h["name"]
        if t_h["side"] == "BUY":
            p_h["shares"] += t_h["shares"]
            p_h["cost"] += t_h["shares"] * t_h["price"]
        elif p_h["shares"] > 1e-9:
            q_h = min(t_h["shares"], p_h["shares"])
            avg_h = p_h["cost"] / p_h["shares"]
            p_h["cost"] -= avg_h * q_h
            p_h["shares"] -= q_h
            p_h["realized"] += (t_h["price"] - avg_h) * q_h
        if p_h["shares"] <= 1e-9:
            p_h["shares"], p_h["cost"] = 0.0, 0.0
        a_h = dict(t_h)
        a_h["total_after"] = p_h["shares"]
        a_h["avg_after"] = (p_h["cost"] / p_h["shares"]) if p_h["shares"] > 0 else None
        ann.append(a_h)
    for p_h in pos.values():
        p_h["avg"] = (p_h["cost"] / p_h["shares"]) if p_h["shares"] > 0 else 0.0
    return pos, ann


@st.cache_data(ttl=60, show_spinner=False)
def _hold_quote(ticker: str) -> dict:
    """Current price + previous close (for Daily P/L)."""
    out = {"price": None, "prev": None}
    tk_q = str(ticker or "").strip().upper()
    if not tk_q:
        return out
    for host_q in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            resp_q = requests.get(
                f"{host_q}/v8/finance/chart/{quote_plus(tk_q)}?range=1d&interval=1m",
                headers=OPENINSIDER_HEADERS, timeout=10,
            )
            if resp_q.status_code != 200:
                continue
            res_q = ((resp_q.json() or {}).get("chart") or {}).get("result") or []
            if not res_q:
                continue
            meta_q = res_q[0].get("meta") or {}
            px_q = meta_q.get("regularMarketPrice")
            pv_q = meta_q.get("chartPreviousClose") or meta_q.get("previousClose")
            if px_q and float(px_q) > 0:
                out["price"] = float(px_q)
                out["prev"] = float(pv_q) if pv_q and float(pv_q) > 0 else None
                return out
        except Exception:
            continue
    try:
        px_f = fetch_live_price(tk_q)
        if px_f:
            out["price"] = float(px_f)
    except Exception:
        pass
    return out


def _hold_rerun() -> None:
    (st.rerun if hasattr(st, "rerun") else st.experimental_rerun)()


def _hold_chart_link(sym: str, label: str, sb_cell: str = "") -> None:
    """Clickable name that opens the same full-window chart as the 'Nama Syarikat' column."""
    from html import escape as _h_esc
    import streamlit.components.v1 as _cmp_hl

    qs = f"?iswd_tk={quote_plus(str(sym))}&iswd_nm={quote_plus(str(label))}"
    m_hl = _SUGGESTED_BUY_RE.search(str(sb_cell or ""))
    if m_hl:
        _g = lambda i: m_hl.group(i).replace(",", "")
        qs += f"&iswd_buy={_g(1)}&iswd_lo={_g(3)}&iswd_hi={_g(4)}&iswd_sl={_g(5)}"
    url_hl = f"{INVESTING_CHART_URL}{qs}"
    _cmp_hl.html(
        f"""<a href="#" id="hl" style="color:#60a5fa;text-decoration:underline;font:600 14px Arial,sans-serif;cursor:pointer;">{_h_esc(str(label))}</a>
<script>
document.getElementById("hl").onclick = function (e) {{
  e.preventDefault();
  var u = {json.dumps(url_hl)};
  try {{ window.parent.open(u, "_blank"); }} catch (x) {{ window.open(u, "_blank"); }}
  return false;
}};
</script>""",
        height=34,
    )


@st.cache_data(ttl=24 * 3600, show_spinner=False)
def _load_us_stock_symbols() -> dict:
    """{symbol: company name} for every NASDAQ / NYSE / NYSE American / Cboe-listed US security
    (official NASDAQ Trader symbol directory). Raises if nothing could be downloaded, so a failure is not cached."""
    out_u: dict = {}
    for url_u in (
        "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
        "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
    ):
        try:
            txt_u = requests.get(url_u, headers={"User-Agent": "Mozilla/5.0"}, timeout=15).text
        except Exception:
            continue
        lines_u = [ln_u for ln_u in txt_u.splitlines() if ln_u.strip()]
        if not lines_u:
            continue
        hdr_u = lines_u[0].split("|")
        sym_i = 0
        nm_i = hdr_u.index("Security Name") if "Security Name" in hdr_u else 1
        test_i = hdr_u.index("Test Issue") if "Test Issue" in hdr_u else None
        for ln_u in lines_u[1:]:
            if ln_u.startswith("File Creation Time"):
                continue
            f_u = ln_u.split("|")
            if len(f_u) <= nm_i:
                continue
            if test_i is not None and len(f_u) > test_i and f_u[test_i].strip().upper() == "Y":
                continue
            sym_u = f_u[sym_i].strip().upper()
            if not sym_u or "$" in sym_u:
                continue
            out_u[sym_u.replace(".", "-")] = f_u[nm_i].strip()
    if not out_u:
        raise RuntimeError("US symbol list unavailable")
    return out_u


def _hold_clean_name(raw: str) -> str:
    """Same look as the watchlist names: UPPER CASE, no commas/dots, no 'Common Stock' style suffix, CORP / INC / LTD / CO."""
    n_c = str(raw or "").upper().replace(",", " ").replace(".", " ")
    n_c = re.sub(
        r"\s*[-–]\s*(CLASS [A-Z]\s+)?(COMMON STOCK|COMMON SHARES|ORDINARY SHARES|AMERICAN DEPOSITARY SHARES|ADS)\b.*$", "", n_c
    )
    n_c = re.sub(r"\s+(CLASS [A-Z]\s+)?(COMMON STOCK|COMMON SHARES|ORDINARY SHARES)\b.*$", "", n_c)
    n_c = re.sub(r"\s+", " ", n_c).strip()
    short_c = {"CORPORATION": "CORP", "INCORPORATED": "INC", "LIMITED": "LTD", "COMPANY": "CO"}
    parts_c = n_c.split(" ")
    if parts_c and parts_c[-1] in short_c:
        parts_c[-1] = short_c[parts_c[-1]]
    return " ".join(parts_c).strip() or str(raw or "")


def _render_holdings_dashboard(name_map: dict, watch_syms: list, sb_map: dict | None = None) -> None:
    """'My Watchlists / holding' style dashboard: summary, add position, Holdings + Transactions tabs."""
    msg_h = st.session_state.pop("_hold_msg", None)
    txs = _load_holdings()
    pos, _ann = _hold_replay(txs)
    rows_h: list[dict] = []
    first_buy_h: dict = {}
    for t_fb in txs:
        if t_fb.get("side") == "BUY" and t_fb.get("date"):
            if t_fb["symbol"] not in first_buy_h or str(t_fb["date"]) < first_buy_h[t_fb["symbol"]]:
                first_buy_h[t_fb["symbol"]] = str(t_fb["date"])
    mv_tot = cost_tot = day_tot = prev_tot = real_tot = 0.0
    for sym_h, p_h in sorted(pos.items()):
        real_tot += p_h["realized"]
        if p_h["shares"] <= 0:
            continue
        q_h = _hold_quote(sym_h)
        px_h = q_h.get("price")
        sh_h, cost_h = p_h["shares"], p_h["cost"]
        if not px_h:
            px_h = p_h["avg"]                      # price unavailable -> show at cost (P/L = 0)
        mv_h = px_h * sh_h
        prev_h = q_h.get("prev")
        day_h = (px_h - prev_h) * sh_h if prev_h else 0.0
        mv_tot += mv_h
        cost_tot += cost_h
        day_tot += day_h
        prev_tot += (prev_h * sh_h) if prev_h else mv_h
        rows_h.append({
            "Name": _hold_clean_name(name_map.get(sym_h) or p_h.get("name") or sym_h), "Symbol": sym_h, "Type": "BUY",
            "Entry Date": first_buy_h.get(sym_h, ""),
            "Amount": sh_h, "Avg Price": p_h["avg"], "Current Price": px_h, "Market Value": mv_h,
            "Daily P/L": day_h, "Net P/L %": (mv_h - cost_h) / cost_h * 100.0 if cost_h else 0.0,
            "Net P/L": mv_h - cost_h,
        })
    rows_h.sort(key=lambda r_s: (-r_s["Net P/L"], -r_s["Market Value"]))   # most profit / biggest value on top
    open_pl = mv_tot - cost_tot
    open_pct = (open_pl / cost_tot * 100.0) if cost_tot else 0.0
    day_pct = (day_tot / prev_tot * 100.0) if prev_tot else 0.0

    with st.expander("💼 My Holdings Dashboard", expanded=True):
        if msg_h:
            st.success(msg_h)
        if "hold_capital" not in st.session_state or not st.session_state.get("_cap_synced"):
            st.session_state["hold_capital"] = _load_hold_capital()
            st.session_state["_cap_synced"] = _gh_pull(_hold_capital_file())
            st.session_state.pop("hold_capital_txt", None)
        try:
            _cap_val = float(st.session_state.get("hold_capital") or 0.0)
        except Exception:
            _cap_val = 0.0
        _C_GREEN, _C_RED, _C_BLUE, _C_GREY = "#16a34a", "#dc2626", "#60a5fa", "#cbd5e1"
        _pl_col = lambda v_c: _C_GREEN if v_c > 0 else (_C_RED if v_c < 0 else _C_GREY)
        # Market value: green when it is above the capital invested at the beginning, otherwise light blue
        _mv_col = _C_GREEN if (_cap_val > 0 and mv_tot > _cap_val) else _C_BLUE
        m1, m2, m3, m4 = st.columns(4)
        with m1:
            st.markdown(_hold_metric_html("Market Value", f"${mv_tot:,.0f}", _mv_col), unsafe_allow_html=True)
            def _cap_on_change() -> None:
                raw_c = str(st.session_state.get("hold_capital_txt") or "").replace("$", "").replace(",", "").strip()
                try:
                    v_c = max(0.0, float(raw_c)) if raw_c else 0.0
                except Exception:
                    v_c = float(st.session_state.get("hold_capital") or 0.0)   # not a number -> keep the old value
                st.session_state["hold_capital"] = v_c
                st.session_state["hold_capital_txt"] = f"${v_c:,.2f}"
                _save_hold_capital(v_c)

            if "hold_capital_txt" not in st.session_state:
                st.session_state["hold_capital_txt"] = f"${_cap_val:,.2f}"
            st.text_input(
                "Capital (USD) — money invested at the beginning",
                key="hold_capital_txt",
                on_change=_cap_on_change,
                help="Type the amount (e.g. 19000) and press Enter. It is shown as $19,000.00.",
            )
            if _cap_val > 0:
                _diff_cap = mv_tot - _cap_val
                st.caption(f"Market Value − Capital = {'-' if _diff_cap < 0 else '+'}${abs(_diff_cap):,.0f}")
        with m2:
            st.markdown(
                _hold_metric_html("Open P/L", f"{'-' if open_pl < 0 else ''}${abs(open_pl):,.0f}", _pl_col(open_pl),
                                  f"{open_pct:+.2f}%", open_pct >= 0),
                unsafe_allow_html=True,
            )
        with m3:
            st.markdown(
                _hold_metric_html("Daily P/L", f"{'-' if day_tot < 0 else ''}${abs(day_tot):,.0f}", _pl_col(day_tot),
                                  f"{day_pct:+.2f}%", day_pct >= 0),
                unsafe_allow_html=True,
            )
        m4.metric("Realized P/L (sold)", f"{'-' if real_tot < 0 else ''}${abs(real_tot):,.0f}")

        st.markdown("**➕ Add Position**")
        with st.form("hold_add_form", clear_on_submit=True):
            a1, a2, a3 = st.columns([1.4, 1.4, 0.8])
            with a1:
                try:
                    _us_all = _load_us_stock_symbols()
                except Exception:
                    _us_all = {}
                _pick_opts = ["—"] + list(watch_syms) + [t_u for t_u in sorted(_us_all) if t_u not in set(watch_syms)]
                sym_pick = st.selectbox(
                    "Symbol (watchlist first, then all US stocks — type to search)",
                    _pick_opts,
                    key="hold_sym_pick",
                    format_func=lambda t_f: t_f if t_f == "—" else (
                        f"{t_f} — {name_map.get(t_f) or _us_all.get(t_f, '')}".rstrip(" —")
                    ),
                )
            with a2:
                sym_txt = st.text_input("…or type a symbol (e.g. AAPL)", key="hold_sym_txt")
            with a3:
                side_in = st.selectbox("Type", ["BUY", "SELL"], key="hold_side")
            b1, b2, b3, b4 = st.columns([1, 1, 1, 0.8])
            with b1:
                sh_in = st.number_input("Amount (shares)", min_value=0.0, value=0.0, step=1.0, format="%.4f", key="hold_sh")
            with b2:
                px_in = st.number_input("Price per share (USD)", min_value=0.0, value=0.0, step=0.01, format="%.4f", key="hold_px")
            with b3:
                dt_in = st.date_input("Date", value=pd.Timestamp.today().date(), max_value=pd.Timestamp.today().date(), key="hold_dt")
            with b4:
                st.write("")
                add_ok = st.form_submit_button("Add", use_container_width=True)
        if add_ok:
            sym_new = (sym_txt or "").strip().upper() or (sym_pick if sym_pick != "—" else "")
            if not sym_new:
                st.error("Please choose or type a symbol.")
            elif sh_in <= 0 or px_in <= 0:
                st.error("Amount and price must be bigger than 0.")
            else:
                txs.append({
                    "date": str(dt_in), "symbol": sym_new, "side": side_in, "shares": float(sh_in),
                    "price": float(px_in), "name": name_map.get(sym_new, "") or _hold_clean_name(_us_all.get(sym_new, "")),
                })
                if _save_holdings(txs):
                    st.session_state["_hold_msg"] = f"Saved: {side_in} {sh_in:,.4g} {sym_new} @ {px_in:,.2f}"
                    _hold_rerun()
                else:
                    st.error("Could not save the holdings file (data/holdings.json).")

        t_hold, t_tx = st.tabs(["Holdings", "Transactions"])
        with t_hold:
            if not rows_h:
                st.caption("No position yet — add your first BUY above. Charts show your buy remarks once a position exists.")
            else:
                st.caption("Click a column header to sort (like the other tables). Default order: highest Net P/L, then Market Value.")
                _hold_links: list[str] = []
                for row_x in rows_h:
                    _qs_h = f"?iswd_tk={quote_plus(row_x['Symbol'])}&iswd_nm={quote_plus(str(row_x['Name']))}"
                    _mm_h = _SUGGESTED_BUY_RE.search(str((sb_map or {}).get(row_x["Symbol"], "") or ""))
                    if _mm_h:
                        _qs_h += (
                            f"&iswd_buy={_mm_h.group(1).replace(',', '')}&iswd_lo={_mm_h.group(3).replace(',', '')}"
                            f"&iswd_hi={_mm_h.group(4).replace(',', '')}&iswd_sl={_mm_h.group(5).replace(',', '')}"
                        )
                    _hold_links.append(f"{INVESTING_CHART_URL}{_qs_h}#{quote(str(row_x['Name']), safe='')}")
                hold_df = pd.DataFrame(rows_h)
                hold_df["Name"] = _hold_links
                hold_df["Entry Date"] = pd.to_datetime(hold_df["Entry Date"], errors="coerce")
                hold_df = hold_df[["Name", "Symbol", "Type", "Entry Date", "Amount", "Avg Price", "Current Price",
                                   "Market Value", "Daily P/L", "Net P/L %", "Net P/L"]]

                def _pl_color(v_pl):
                    try:
                        v_f = float(v_pl)
                    except Exception:
                        return ""
                    col_pl = "#16a34a" if v_f > 0 else ("#dc2626" if v_f < 0 else "#cbd5e1")
                    return f"color: {col_pl}; font-weight: 700;"

                hold_sty = hold_df.style.format({
                    "Entry Date": lambda v_d: "" if pd.isna(v_d) else v_d.strftime("%Y-%m-%d"),
                    "Amount": lambda v_a: f"{v_a:,.0f}" if abs(v_a - round(v_a)) < 1e-9 else f"{v_a:,.4f}",
                    "Avg Price": "{:,.2f}",
                    "Current Price": "{:,.2f}",
                    "Market Value": "${:,.0f}",
                    "Daily P/L": "${:,.0f}",
                    "Net P/L %": "{:+.2f}%",
                    "Net P/L": "${:+,.0f}",
                })
                _sty_fn = hold_sty.map if hasattr(hold_sty, "map") else hold_sty.applymap
                hold_sty = _sty_fn(_pl_color, subset=["Daily P/L", "Net P/L %", "Net P/L"])
                hold_cfg = {"Name": st.column_config.LinkColumn("Name", display_text=r"#(.+)$")}
                _hold_h = min(620, 38 * (len(hold_df) + 1) + 3)
                try:
                    st.dataframe(hold_sty, use_container_width=True, hide_index=True, height=_hold_h, column_config=hold_cfg)
                except TypeError:
                    st.dataframe(hold_sty, width="stretch", hide_index=True, height=_hold_h, column_config=hold_cfg)

                d_c1, d_c2 = st.columns([3, 1])
                with d_c1:
                    sym_del = st.selectbox(
                        "Delete a holding (all its transactions)",
                        [r_d["Symbol"] for r_d in rows_h],
                        key="hold_del_sel",
                        format_func=lambda t_d: f"{t_d} — {next((r_n['Name'] for r_n in rows_h if r_n['Symbol'] == t_d), '')}",
                    )
                with d_c2:
                    st.write("")
                    if st.button("🗑️ Delete", key="hold_del_btn", use_container_width=True):
                        kept_txs = [t_d for t_d in txs if t_d["symbol"] != sym_del]
                        if _save_holdings(kept_txs):
                            st.session_state["_hold_msg"] = (
                                f"Deleted holding {sym_del} ({len(txs) - len(kept_txs)} transaction(s) removed)."
                            )
                            _hold_rerun()
                        else:
                            st.error("Could not save the holdings file (data/holdings.json).")
            if st.button("🔄 Refresh prices", key="hold_refresh"):
                _hold_quote.clear()
                _hold_rerun()
        with t_tx:
            st.caption("Edit or delete rows, then press Save. (Type: BUY / SELL)")
            tx_df = pd.DataFrame({
                "Date": pd.to_datetime(pd.Series([t["date"] for t in txs], dtype="object"), errors="coerce").dt.date,
                "Symbol": pd.Series([t["symbol"] for t in txs], dtype="object"),
                "Type": pd.Series([t["side"] for t in txs], dtype="object"),
                "Amount": pd.Series([t["shares"] for t in txs], dtype="float"),
                "Price": pd.Series([t["price"] for t in txs], dtype="float"),
                "Name": pd.Series([t["name"] for t in txs], dtype="object"),
            })
            tx_cfg = {
                "Date": st.column_config.DateColumn("Date"),
                "Type": st.column_config.SelectboxColumn("Type", options=["BUY", "SELL"], required=True),
                "Amount": st.column_config.NumberColumn("Amount", min_value=0.0, format="%.4f"),
                "Price": st.column_config.NumberColumn("Price", min_value=0.0, format="%.4f"),
            }
            try:
                tx_ed = st.data_editor(tx_df, num_rows="dynamic", use_container_width=True, hide_index=True,
                                       column_config=tx_cfg, key="hold_tx_editor")
            except TypeError:
                tx_ed = st.data_editor(tx_df, num_rows="dynamic", width="stretch", hide_index=True,
                                       column_config=tx_cfg, key="hold_tx_editor")
            if st.button("💾 Save transaction changes", key="hold_tx_save"):
                new_txs: list[dict] = []
                for _i, r_e in tx_ed.iterrows():
                    try:
                        s_e = str(r_e.get("Symbol") or "").strip().upper()
                        sh_e, px_e = float(r_e.get("Amount")), float(r_e.get("Price"))
                        if not s_e or not (sh_e > 0) or not (px_e > 0):
                            continue
                        d_e = pd.to_datetime(r_e.get("Date"), errors="coerce")
                        new_txs.append({
                            "date": "" if pd.isna(d_e) else str(d_e.date()), "symbol": s_e,
                            "side": "SELL" if str(r_e.get("Type") or "BUY").upper() == "SELL" else "BUY",
                            "shares": sh_e, "price": px_e,
                            "name": str(r_e.get("Name") or "").strip() if not pd.isna(r_e.get("Name")) else "",
                        })
                    except Exception:
                        continue
                if _save_holdings(new_txs):
                    st.session_state["_hold_msg"] = f"Transactions saved ({len(new_txs)} rows)."
                    _hold_rerun()
                else:
                    st.error("Could not save the holdings file (data/holdings.json).")



# ---------------------------------------------------------------------------------------------
# Full-screen chart page: opened in a new window when a 'Nama Syarikat' link is clicked.
# Shows the CORRECT stock (candlestick) with horizontal lines from 'Cadangan Harga Beli (Suggested Buy)'.
# ---------------------------------------------------------------------------------------------
@st.cache_data(ttl=300, show_spinner=False)
def _fetch_popup_ohlc(ticker: str) -> list[dict]:
    tk_p = str(ticker or "").strip().upper()
    rows: list[dict] = []
    if not tk_p:
        return rows
    if yf is not None:
        try:
            h_p = yf.Ticker(tk_p).history(period="1y", interval="1d")
            if h_p is not None and not h_p.empty and all(c in h_p.columns for c in ("Open", "High", "Low", "Close")):
                h_p = h_p.dropna(subset=["Open", "High", "Low", "Close"])
                for idx_p, r_p in h_p.iterrows():
                    rows.append({
                        "time": pd.Timestamp(idx_p).strftime("%Y-%m-%d"),
                        "open": float(r_p["Open"]), "high": float(r_p["High"]),
                        "low": float(r_p["Low"]), "close": float(r_p["Close"]),
                        "volume": float(r_p.get("Volume", 0) or 0),
                    })
        except Exception:
            rows = []
    if len(rows) < 5:
        rows = []
        for host_p in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
            try:
                resp_p = requests.get(
                    f"{host_p}/v8/finance/chart/{quote_plus(tk_p)}?range=1y&interval=1d",
                    headers=OPENINSIDER_HEADERS, timeout=12,
                )
                if resp_p.status_code != 200:
                    continue
                res_p = ((resp_p.json() or {}).get("chart") or {}).get("result") or []
                if not res_p:
                    continue
                ts_p = res_p[0].get("timestamp") or []
                q_p = (((res_p[0].get("indicators") or {}).get("quote") or [{}])[0]) or {}
                for i_p, t_p in enumerate(ts_p):
                    try:
                        o_p, h_v, l_p, c_p = q_p["open"][i_p], q_p["high"][i_p], q_p["low"][i_p], q_p["close"][i_p]
                        if None in (o_p, h_v, l_p, c_p):
                            continue
                        rows.append({
                            "time": pd.to_datetime(t_p, unit="s").strftime("%Y-%m-%d"),
                            "open": float(o_p), "high": float(h_v), "low": float(l_p), "close": float(c_p),
                            "volume": float((q_p.get("volume") or [0] * len(ts_p))[i_p] or 0),
                        })
                    except Exception:
                        continue
                if len(rows) >= 5:
                    break
            except Exception:
                continue
    # chart needs unique, ascending dates
    seen_d: dict[str, dict] = {}
    for r_d in rows:
        seen_d[r_d["time"]] = r_d
    return [seen_d[k] for k in sorted(seen_d)]


def _qp_float(name: str) -> float | None:
    try:
        raw_v = st.query_params.get(name)
        return float(str(raw_v).replace(",", "")) if raw_v not in (None, "") else None
    except Exception:
        return None


# ---------------------------------------------------------------------------------------------
# Popup chart extras: timeframe switch, crosshair, live market state, ISWD Increase/Decrease events
# ---------------------------------------------------------------------------------------------
# label -> candle interval, history to load, and the window that is shown first.
# History is loaded from 2019-01-01 (pan / zoom out, or use the "View" box, to see it).
# Yahoo only keeps ~730 days of hourly candles, so "1h" can not go back to 2019.
_POPUP_SINCE = pd.Timestamp("2019-01-01")
_POPUP_DAYS_2019 = int((pd.Timestamp.now().normalize() - _POPUP_SINCE).days) + 10
_POPUP_TF = {
    "1h": {"interval": "1h", "days": 720, "view_days": 548, "recent_days": 5, "intraday": True},
    "1d": {"interval": "1d", "days": _POPUP_DAYS_2019, "view_days": 548, "recent_days": 10, "intraday": False},   # DEFAULT view = 1.5y
    "1w": {"interval": "1wk", "days": _POPUP_DAYS_2019, "view_days": 1095, "recent_days": 21, "intraday": False},
    "1m": {"interval": "1mo", "days": _POPUP_DAYS_2019, "view_days": 0, "recent_days": 70, "intraday": False},    # 0 = everything
    "1y": {"interval": "1d", "days": _POPUP_DAYS_2019, "view_days": 365, "recent_days": 10, "intraday": False},
    "5y": {"interval": "1wk", "days": _POPUP_DAYS_2019, "view_days": 1826, "recent_days": 21, "intraday": False},
}
# "View" box: how much of the loaded history is shown (None = the timeframe's own default, 0 = everything)
_POPUP_VIEWS = {"Auto": None, "3M": 91, "6M": 183, "1Y": 365, "2Y": 730, "5Y": 1826, "All": 0}
_POPUP_LIVE_REFRESH_SEC = 15      # refresh speed while the market is open
_POPUP_IDLE_REFRESH_SEC = 60      # while closed: re-check every 60s so it goes live by itself at the open


@st.cache_data(ttl=300, show_spinner=False, max_entries=48)
def _fetch_popup_ohlc_tf(ticker: str, interval: str, days: int, slot: int = 0) -> list[dict]:
    """OHLCV for the popup chart. `slot` only changes the cache key (used to force fresh data while live)."""
    tk_p = str(ticker or "").strip().upper()
    rows: list[dict] = []
    if not tk_p:
        return rows
    intraday = interval in ("1h", "60m", "30m", "15m", "5m", "2m", "1m")
    t_fmt = "%Y-%m-%d %H:%M:%S" if intraday else "%Y-%m-%d"
    end_s = int(time.time()) + 86400
    start_s = end_s - int(days) * 86400
    if yf is not None:
        try:
            h_p = yf.Ticker(tk_p).history(
                start=pd.Timestamp(start_s, unit="s").strftime("%Y-%m-%d"),
                end=pd.Timestamp(end_s, unit="s").strftime("%Y-%m-%d"),
                interval=interval,
            )
            if h_p is not None and not h_p.empty and all(c in h_p.columns for c in ("Open", "High", "Low", "Close")):
                h_p = h_p.dropna(subset=["Open", "High", "Low", "Close"])
                for idx_p, r_p in h_p.iterrows():
                    ts_i = pd.Timestamp(idx_p)
                    if ts_i.tzinfo is not None:
                        ts_i = ts_i.tz_localize(None)      # keep the exchange wall-clock time
                    rows.append({
                        "time": ts_i.strftime(t_fmt),
                        "open": float(r_p["Open"]), "high": float(r_p["High"]),
                        "low": float(r_p["Low"]), "close": float(r_p["Close"]),
                        "volume": float(r_p.get("Volume", 0) or 0),
                    })
        except Exception:
            rows = []
    if len(rows) < 5:
        rows = []
        for host_p in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
            try:
                resp_p = requests.get(
                    f"{host_p}/v8/finance/chart/{quote_plus(tk_p)}?period1={start_s}&period2={end_s}&interval={interval}",
                    headers=OPENINSIDER_HEADERS, timeout=15,
                )
                if resp_p.status_code != 200:
                    continue
                res_p = ((resp_p.json() or {}).get("chart") or {}).get("result") or []
                if not res_p:
                    continue
                gmt_off = int((res_p[0].get("meta") or {}).get("gmtoffset") or 0)
                ts_p = res_p[0].get("timestamp") or []
                q_p = (((res_p[0].get("indicators") or {}).get("quote") or [{}])[0]) or {}
                for i_p, t_p in enumerate(ts_p):
                    try:
                        o_p, h_v, l_p, c_p = q_p["open"][i_p], q_p["high"][i_p], q_p["low"][i_p], q_p["close"][i_p]
                        if None in (o_p, h_v, l_p, c_p):
                            continue
                        rows.append({
                            "time": pd.to_datetime(int(t_p) + gmt_off, unit="s").strftime(t_fmt),
                            "open": float(o_p), "high": float(h_v), "low": float(l_p), "close": float(c_p),
                            "volume": float((q_p.get("volume") or [0] * len(ts_p))[i_p] or 0),
                        })
                    except Exception:
                        continue
                if len(rows) >= 5:
                    break
            except Exception:
                continue
    seen_d: dict[str, dict] = {}
    for r_d in rows:
        seen_d[r_d["time"]] = r_d
    return [seen_d[k] for k in sorted(seen_d)]


@st.cache_data(ttl=30, show_spinner=False)
def _popup_market_state(ticker: str) -> dict:
    """Is the regular session of this stock open right now? (Yahoo trading-period metadata)"""
    out = {"known": False, "open": False, "start": None, "end": None}
    tk_m = str(ticker or "").strip().upper()
    if not tk_m:
        return out
    for host_m in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            resp_m = requests.get(
                f"{host_m}/v8/finance/chart/{quote_plus(tk_m)}?range=1d&interval=1m",
                headers=OPENINSIDER_HEADERS, timeout=8,
            )
            if resp_m.status_code != 200:
                continue
            res_m = ((resp_m.json() or {}).get("chart") or {}).get("result") or []
            if not res_m:
                continue
            meta_m = res_m[0].get("meta") or {}
            reg_m = ((meta_m.get("currentTradingPeriod") or {}).get("regular")) or {}
            s_v, e_v = reg_m.get("start"), reg_m.get("end")
            if not (s_v and e_v):
                continue
            now_v = time.time()
            is_open = float(s_v) <= now_v < float(e_v)
            rmt = meta_m.get("regularMarketTime")
            if is_open and rmt and now_v - float(rmt) > 2700:   # no trade for 45 min -> holiday / halted
                is_open = False
            out.update(known=True, open=bool(is_open), start=int(s_v), end=int(e_v))
            return out
        except Exception:
            continue
    return out


@st.cache_data(ttl=10, show_spinner=False, max_entries=32)
def _fetch_popup_live_1m(ticker: str, slot: int = 0) -> dict:
    """Today's 1-minute bars + the real-time price straight from Yahoo (10s cache; `slot` only changes the cache key)."""
    out: dict = {"rows": [], "price": None, "reg_start": None}
    tk_l = str(ticker or "").strip().upper()
    if not tk_l:
        return out
    for host_l in ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"):
        try:
            resp_l = requests.get(
                f"{host_l}/v8/finance/chart/{quote_plus(tk_l)}?range=1d&interval=1m",
                headers=OPENINSIDER_HEADERS, timeout=8,
            )
            if resp_l.status_code != 200:
                continue
            res_l = ((resp_l.json() or {}).get("chart") or {}).get("result") or []
            if not res_l:
                continue
            meta_l = res_l[0].get("meta") or {}
            gmt_l = int(meta_l.get("gmtoffset") or 0)
            reg_l = ((meta_l.get("currentTradingPeriod") or {}).get("regular")) or {}
            ts_l = res_l[0].get("timestamp") or []
            q_l = (((res_l[0].get("indicators") or {}).get("quote") or [{}])[0]) or {}
            rows_l: list[dict] = []
            for i_l, t_l in enumerate(ts_l):
                try:
                    o_l, h_l, l_l, c_l = q_l["open"][i_l], q_l["high"][i_l], q_l["low"][i_l], q_l["close"][i_l]
                    if None in (o_l, h_l, l_l, c_l):
                        continue
                    rows_l.append({
                        "t": pd.to_datetime(int(t_l) + gmt_l, unit="s"),
                        "open": float(o_l), "high": float(h_l), "low": float(l_l), "close": float(c_l),
                        "volume": float((q_l.get("volume") or [0] * len(ts_l))[i_l] or 0),
                    })
                except Exception:
                    continue
            px_l = _safe_float(meta_l.get("regularMarketPrice"))
            if not (px_l and px_l > 0) and rows_l:
                px_l = rows_l[-1]["close"]
            out.update(
                rows=rows_l,
                price=float(px_l) if px_l and px_l > 0 else None,
                reg_start=(int(reg_l["start"]) + gmt_l) if reg_l.get("start") else None,
            )
            if rows_l or out["price"]:
                return out
        except Exception:
            continue
    return out


def _popup_apply_live_bars(pdf: "pd.DataFrame", live: dict, interval: str) -> "pd.DataFrame":
    """Fold today's 1-minute bars into the chart candles of the chosen timeframe (updates the forming candle,
    and adds the new one when a new hour / day / week / month has started)."""
    rows_a = (live or {}).get("rows") or []
    if not rows_a or pdf is None or pdf.empty:
        return pdf
    reg_start = (live or {}).get("reg_start")
    buckets: dict = {}
    for r_a in rows_a:
        t_a = pd.Timestamp(r_a["t"])
        if interval in ("1h", "60m"):
            if reg_start is not None:
                base_a = pd.Timestamp(int(reg_start), unit="s")
                b_a = base_a + ((t_a - base_a) // pd.Timedelta(hours=1)) * pd.Timedelta(hours=1)
            else:
                b_a = t_a.floor("h")
        elif interval == "1d":
            b_a = t_a.normalize()
        elif interval == "1wk":
            b_a = t_a.normalize() - pd.Timedelta(days=int(t_a.weekday()))
        elif interval == "1mo":
            b_a = t_a.normalize().replace(day=1)
        else:
            return pdf
        cur = buckets.get(b_a)
        if cur is None:
            buckets[b_a] = {"open": r_a["open"], "high": r_a["high"], "low": r_a["low"],
                            "close": r_a["close"], "volume": r_a["volume"]}
        else:
            cur["high"] = max(cur["high"], r_a["high"])
            cur["low"] = min(cur["low"], r_a["low"])
            cur["close"] = r_a["close"]
            cur["volume"] += r_a["volume"]
    df_a = pdf.copy()
    new_rows: list[dict] = []
    last_t_a = df_a["time"].iloc[-1]
    for b_a in sorted(buckets):
        v_a = buckets[b_a]
        hit_a = df_a.index[df_a["time"] == b_a]
        if len(hit_a):
            i_a = hit_a[0]
            df_a.loc[i_a, "high"] = max(float(df_a.loc[i_a, "high"]), v_a["high"])
            df_a.loc[i_a, "low"] = min(float(df_a.loc[i_a, "low"]), v_a["low"])
            df_a.loc[i_a, "close"] = v_a["close"]
            df_a.loc[i_a, "volume"] = max(float(df_a.loc[i_a, "volume"] or 0), v_a["volume"])
        elif b_a > last_t_a:
            new_rows.append({"time": b_a, **v_a})
    if new_rows:
        df_a = pd.concat([df_a, pd.DataFrame(new_rows)], ignore_index=True)
    return df_a.sort_values("time").reset_index(drop=True)


def _popup_norm(val) -> str:
    return re.sub(r"\s+", " ", str(val or "")).strip().upper()


_POPUP_EV_META = {
    # kind: (label, short symbol, colour, marker symbol)
    "new":  ("New Buy", "▲ New Buy", "#38bdf8", "star"),
    "inc":  ("Increase (Buy)", "▲ Increase", "#22c55e", "triangle-up"),
    "dec":  ("Decrease (Sell)", "▼ Decrease", "#f97316", "triangle-down"),
    "sell": ("Full Sell", "▼ Full Sell", "#ef4444", "x"),
}


def _popup_short_n(v: float) -> str:
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:+.2f}B"
    if a >= 1e6:
        return f"{v / 1e6:+.2f}M"
    if a >= 1e3:
        return f"{v / 1e3:+.1f}K"
    return f"{v:+,.0f}"


def _popup_iswd_events(snapshots: dict, ticker: str, name: str) -> list[dict]:
    """Between every two consecutive ISWD holdings snapshots: New Buy / Increase / Decrease / Full Sell of this stock."""
    tk_u = str(ticker or "").strip().upper()
    name_key = _popup_norm(name)
    if not isinstance(snapshots, dict) or not tk_u:
        return []
    dates_sorted = sorted(str(d) for d in snapshots.keys())
    per_date: dict = {}
    names_seen: set = set()
    for d_s in dates_sorted:
        df_s = snapshots.get(d_s)
        entries: list = []
        if df_s is not None and not df_s.empty and "Ticker" in df_s.columns:
            sub = df_s[df_s["Ticker"].astype(str).str.strip().str.upper() == tk_u]
            for _i, r_s in sub.iterrows():
                nk = _popup_norm(r_s.get("Name", ""))
                try:
                    sh = float(pd.to_numeric(r_s.get("Shares"), errors="coerce"))
                except Exception:
                    sh = float("nan")
                entries.append((nk, sh))
                names_seen.add(nk)
        per_date[d_s] = entries
    multi = len(names_seen) > 1

    def _shares(d_s: str):
        ents = per_date.get(d_s) or []
        if multi and name_key:
            ents = [e for e in ents if e[0] and (e[0] == name_key or e[0] in name_key or name_key in e[0])]
        for _nk, sh in ents:
            if sh is not None and not pd.isna(sh):
                return float(sh)
        return None

    events: list[dict] = []
    for i_d in range(1, len(dates_sorted)):
        d_prev, d_curr = dates_sorted[i_d - 1], dates_sorted[i_d]
        p_sh, c_sh = _shares(d_prev), _shares(d_curr)
        if p_sh is None and c_sh is None:
            continue
        if p_sh is None:
            kind, delta = "new", float(c_sh)
        elif c_sh is None:
            kind, delta = "sell", -float(p_sh)
        elif c_sh > p_sh:
            kind, delta = "inc", float(c_sh) - float(p_sh)
        elif c_sh < p_sh:
            kind, delta = "dec", float(c_sh) - float(p_sh)
        else:
            continue
        pct = (delta / p_sh * 100.0) if p_sh else None
        events.append({"date": d_curr, "prev_date": d_prev, "kind": kind,
                       "prev": p_sh, "curr": c_sh, "delta": delta, "pct": pct})
    return events


def _popup_add_events(fig: go.Figure, pdf: pd.DataFrame, events: list[dict], intraday: bool,
                      price_off: float) -> pd.DataFrame:
    """Draw a vertical line + marker + remark on the chart for every ISWD Increase/Decrease/New Buy/Full Sell."""
    cols = ["Snapshot date", "Chart candle", "Action", "Shares before", "Shares after", "Change", "Change %"]
    if not events or pdf is None or pdf.empty:
        return pd.DataFrame(columns=cols)
    times = pdf["time"].reset_index(drop=True)
    n_t = len(times)
    med = times.diff().dropna().median() if n_t > 2 else pd.Timedelta(days=1)
    guard = max(pd.Timedelta(days=5), med * 2)
    mapped: list[tuple[dict, int]] = []
    for ev in events:
        d_e = pd.Timestamp(ev["date"])
        if intraday:
            idx = int(times.searchsorted(d_e, side="left"))
            if idx >= n_t or (d_e < times.iloc[0] - pd.Timedelta(days=1)):
                continue
        else:
            idx = int(times.searchsorted(d_e, side="right")) - 1
            if idx < 0:
                continue
            if d_e - times.iloc[-1] > guard:
                continue
        mapped.append((ev, idx))
    if not mapped:
        return pd.DataFrame(columns=cols)

    # vertical lines (all) + remarks (latest 25 only, to keep the chart readable)
    text_from = max(0, len(mapped) - 25)
    for k_e, (ev, idx) in enumerate(mapped):
        lbl, sym, colr, _mk = _POPUP_EV_META[ev["kind"]]
        t_x = times.iloc[idx]
        fig.add_shape(
            type="line", x0=t_x, x1=t_x, y0=0, y1=1, xref="x", yref="y domain",
            line=dict(color=colr, width=1, dash="dot"), layer="below",
        )
        if k_e >= text_from:
            fig.add_annotation(
                x=t_x, y=1, xref="x", yref="y domain", showarrow=False,
                text=f"{sym} {_popup_short_n(ev['delta'])} · {str(ev['date'])[5:]}",
                textangle=-90, xanchor="right", yanchor="top", xshift=-1,
                font=dict(color=colr, size=11), bgcolor="rgba(15,23,42,0.55)", borderpad=1,
            )

    # markers (one legend entry per kind)
    for kind, (lbl, _sym, colr, mk_sym) in _POPUP_EV_META.items():
        pts = [(ev, idx) for ev, idx in mapped if ev["kind"] == kind]
        if not pts:
            continue
        is_buy = kind in ("new", "inc")
        xs, ys, tx = [], [], []
        for ev, idx in pts:
            row_c = pdf.iloc[idx]
            ys.append(float(row_c["low"]) - price_off if is_buy else float(row_c["high"]) + price_off)
            xs.append(times.iloc[idx])
            prev_t = "—" if ev["prev"] is None else f"{ev['prev']:,.0f}"
            curr_t = "—" if ev["curr"] is None else f"{ev['curr']:,.0f}"
            pct_t = "" if ev["pct"] is None else f" ({ev['pct']:+.2f}%)"
            tx.append(
                f"<b>{lbl}</b><br>ISWD as of {ev['date']} (vs {ev['prev_date']})<br>"
                f"Shares {prev_t} → {curr_t}<br>Change {ev['delta']:+,.0f}{pct_t}"
            )
        fig.add_trace(
            go.Scatter(
                x=xs, y=ys, mode="markers", name=lbl, text=tx, hovertemplate="%{text}<extra></extra>",
                marker=dict(symbol=mk_sym, size=12, color=colr, line=dict(color="#0f172a", width=1)),
            ),
            row=1, col=1,
        )

    tbl = []
    for ev, idx in reversed(mapped):
        tbl.append({
            "Snapshot date": ev["date"],
            "Chart candle": str(times.iloc[idx])[:16 if intraday else 10],
            "Action": _POPUP_EV_META[ev["kind"]][0],
            "Shares before": None if ev["prev"] is None else round(ev["prev"]),
            "Shares after": None if ev["curr"] is None else round(ev["curr"]),
            "Change": round(ev["delta"]),
            "Change %": None if ev["pct"] is None else round(ev["pct"], 2),
        })
    return pd.DataFrame(tbl, columns=cols)


_POPUP_CROSSHAIR_JS = r"""
<script>
(function () {
  var D, P;
  try { P = window.parent; D = P.document; } catch (e) { return; }
  var INTRA = __INTRADAY__;
  var ME = 'c' + Math.random().toString(36).slice(2);
  var BASE = 'position:fixed;display:none;pointer-events:none;';
  var TAG = BASE + 'z-index:9999;background:#f8fafc;color:#0f172a;font:600 12px Arial,sans-serif;padding:2px 7px;border-radius:3px;box-shadow:0 1px 4px rgba(0,0,0,.5);white-space:nowrap;';
  function mk(id, css) {
    var old = D.getElementById(id); if (old) { old.remove(); }
    var el = D.createElement('div'); el.id = id; el.style.cssText = css; D.body.appendChild(el); return el;
  }
  var vl = mk('iswd_cx_v', BASE + 'z-index:9998;width:0;border-left:1px dashed #94a3b8;');
  var hl = mk('iswd_cx_h', BASE + 'z-index:9998;height:0;border-top:1px dashed #94a3b8;');
  var yt = mk('iswd_cx_y', TAG);
  var xt = mk('iswd_cx_x', TAG);
  // measure tool (Shift + drag): box + info label
  var mbox = mk('iswd_ms_box', BASE + 'z-index:9997;box-sizing:border-box;border:1px solid #2962ff;background:rgba(41,98,255,0.18);');
  var minfo = mk('iswd_ms_info', BASE + 'z-index:9999;color:#fff;font:600 12px Arial,sans-serif;padding:5px 10px;border-radius:4px;text-align:center;line-height:1.4;box-shadow:0 2px 6px rgba(0,0,0,.5);white-space:nowrap;');

  function hideAll() { vl.style.display = 'none'; hl.style.display = 'none'; yt.style.display = 'none'; xt.style.display = 'none'; }
  function fmtY(v, big) {
    if (big) {
      var a = Math.abs(v);
      if (a >= 1e9) { return (v / 1e9).toFixed(2) + 'B'; }
      if (a >= 1e6) { return (v / 1e6).toFixed(2) + 'M'; }
      if (a >= 1e3) { return (v / 1e3).toFixed(1) + 'K'; }
      return v.toFixed(0);
    }
    return v.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  }
  function fmtVol(v) {
    var a = Math.abs(v);
    if (a >= 1e9) { return (v / 1e9).toFixed(2) + 'B'; }
    if (a >= 1e6) { return (v / 1e6).toFixed(2) + 'M'; }
    if (a >= 1e3) { return (v / 1e3).toFixed(1) + 'K'; }
    return String(Math.round(v));
  }
  function fmtDur(ms) {
    var a = Math.abs(ms);
    if (INTRA) {
      var h = a / 3600000;
      if (h < 24) { return (Math.round(h * 10) / 10) + 'h'; }
      var d = Math.floor(h / 24), rh = Math.round(h - d * 24);
      return d + 'd' + (rh ? ' ' + rh + 'h' : '');
    }
    var days = Math.round(a / 86400000);
    var s = days + (days === 1 ? ' day' : ' days');
    if (days >= 365) { s += ' (~' + (days / 365.25).toFixed(1) + ' years)'; }
    else if (days >= 60) { s += ' (~' + (days / 30.44).toFixed(1) + ' months)'; }
    return s;
  }
  function toMs(v) {
    if (typeof v === 'number') { return v; }
    var t = Date.parse(String(v).replace(' ', 'T'));
    return isNaN(t) ? NaN : t;
  }
  function candleMs(gd) {
    var cd = gd.data && gd.data[0];
    if (!cd || !cd.x) { return []; }
    if (gd.__iswdMsSrc === cd.x && gd.__iswdMs) { return gd.__iswdMs; }
    var out = new Array(cd.x.length);
    for (var i = 0; i < cd.x.length; i++) { out[i] = toMs(cd.x[i]); }
    gd.__iswdMsSrc = cd.x; gd.__iswdMs = out;
    return out;
  }
  function nearest(ms, t) {
    var lo = 0, hi = ms.length - 1;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (ms[mid] < t) { lo = mid + 1; } else { hi = mid; } }
    if (lo > 0 && Math.abs(ms[lo - 1] - t) <= Math.abs(ms[lo] - t)) { lo = lo - 1; }
    return lo;
  }

  // ---------------- measure state ----------------
  var M = {state: 'idle', a: null, b: null, moved: false, sx: 0, sy: 0};
  function hideMeasure() { mbox.style.display = 'none'; minfo.style.display = 'none'; }
  function clearMeasure() { M.state = 'idle'; M.a = null; M.b = null; hideMeasure(); }

  function pointFromEvent(gd, e) {
    var fl = gd._fullLayout; if (!fl || !fl.xaxis || !fl.yaxis || !fl.yaxis.range) { return null; }
    var xa = fl.xaxis, y1 = fl.yaxis, r = gd.getBoundingClientRect();
    var px = Math.min(Math.max(e.clientX - r.left, xa._offset), xa._offset + xa._length);
    var py = Math.min(Math.max(e.clientY - r.top, y1._offset), y1._offset + y1._length);
    var raw = null;
    try { raw = xa.p2d(px - xa._offset); } catch (err) { raw = null; }
    var t = toMs(raw);
    var ms = candleMs(gd);
    if (!ms.length || isNaN(t)) { return null; }
    var i = nearest(ms, t);
    var p = y1.range[1] - ((py - y1._offset) / y1._length) * (y1.range[1] - y1.range[0]);
    return {i: i, t: ms[i], s: gd.data[0].x[i], p: p};
  }

  function drawMeasure(gd) {
    if (M.state === 'idle' || !M.a || !M.b) { hideMeasure(); return; }
    var fl = gd._fullLayout; if (!fl || !fl.xaxis || !fl.yaxis || !fl.yaxis.range) { return; }
    var xa = fl.xaxis, y1 = fl.yaxis, r = gd.getBoundingClientRect();
    var span = y1.range[1] - y1.range[0];
    function X(pt) { return r.left + xa._offset + xa.d2p(pt.s); }
    function Y(pt) { return r.top + y1._offset + ((y1.range[1] - pt.p) / span) * y1._length; }
    var xa1 = X(M.a), xb1 = X(M.b), ya1 = Y(M.a), yb1 = Y(M.b);
    var left = Math.min(xa1, xb1), top = Math.min(ya1, yb1);
    var w = Math.abs(xb1 - xa1), h = Math.abs(yb1 - ya1);
    var up = M.b.p >= M.a.p;
    var col = up ? '#2962ff' : '#ef4444';
    mbox.style.display = 'block';
    mbox.style.left = left + 'px'; mbox.style.top = top + 'px';
    mbox.style.width = w + 'px'; mbox.style.height = h + 'px';
    mbox.style.borderColor = col;
    mbox.style.background = up ? 'rgba(41,98,255,0.18)' : 'rgba(239,68,68,0.18)';

    var delta = M.b.p - M.a.p;
    var pct = M.a.p ? (delta / M.a.p) * 100 : 0;
    var i0 = Math.min(M.a.i, M.b.i), i1 = Math.max(M.a.i, M.b.i);
    var bars = i1 - i0;
    var vol = 0, vd = gd.data[1];
    if (vd && vd.y) { for (var k = i0; k <= i1; k++) { vol += Number(vd.y[k]) || 0; } }
    var sg = delta >= 0 ? '+' : '';
    minfo.innerHTML = '<div style="font-size:13px">' + sg + delta.toFixed(2) + ' (' + sg + pct.toFixed(2) + '%)</div>' +
      '<div style="font-weight:400">' + bars + ' bars, ' + fmtDur(M.b.t - M.a.t) + '</div>' +
      '<div style="font-weight:400">Vol ' + fmtVol(vol) + '</div>';
    minfo.style.background = col;
    minfo.style.display = 'block';
    var iw = minfo.offsetWidth, ih = minfo.offsetHeight;
    var lx = left + w / 2 - iw / 2;
    var ly = up ? (top - ih - 8) : (top + h + 8);
    if (ly < r.top + 2) { ly = top + h + 8; }
    minfo.style.left = Math.max(r.left + 2, lx) + 'px';
    minfo.style.top = ly + 'px';
  }

  function ensurePlotly() {
    try {
      if (P.Plotly || P.__iswdPlotlyLoading) { return; }
      P.__iswdPlotlyLoading = true;
      var sc = D.createElement('script');
      sc.src = 'https://cdn.plot.ly/plotly-2.35.2.min.js';
      sc.async = true;
      D.head.appendChild(sc);
    } catch (e) {}
  }
  function attach(gd) {
    // ---- crosshair
    function move(e) {
      var fl = gd._fullLayout;
      if (!fl || !fl.xaxis || !fl.yaxis) { return; }
      var xa = fl.xaxis, y1 = fl.yaxis, y2 = fl.yaxis2;
      var yAxes = [];
      for (var kk in fl) { if (/^yaxis\d*$/.test(kk) && fl[kk] && fl[kk]._length) { yAxes.push(fl[kk]); } }
      var r = gd.getBoundingClientRect();
      var px = e.clientX - r.left, py = e.clientY - r.top;
      var left = xa._offset, right = xa._offset + xa._length;
      var top = y1._offset;
      var bottom = y1._offset + y1._length;
      for (var qq = 0; qq < yAxes.length; qq++) { bottom = Math.max(bottom, yAxes[qq]._offset + yAxes[qq]._length); }
      if (px < left || px > right || py < top || py > bottom) { hideAll(); return; }
      vl.style.display = 'block'; vl.style.left = e.clientX + 'px';
      vl.style.top = (r.top + top) + 'px'; vl.style.height = (bottom - top) + 'px';
      hl.style.display = 'block'; hl.style.top = e.clientY + 'px';
      hl.style.left = (r.left + left) + 'px'; hl.style.width = (right - left) + 'px';
      var ya = null, big = false;
      for (var q2 = 0; q2 < yAxes.length; q2++) {
        var a2 = yAxes[q2];
        if (py >= a2._offset && py <= a2._offset + a2._length) { ya = a2; big = (a2 === y2); break; }
      }
      if (ya && ya.range) {
        var val = ya.range[1] - ((py - ya._offset) / ya._length) * (ya.range[1] - ya.range[0]);
        yt.textContent = fmtY(val, big); yt.style.display = 'block';
        yt.style.left = (r.left + right + 2) + 'px';
        yt.style.top = (e.clientY - yt.offsetHeight / 2) + 'px';
      } else { yt.style.display = 'none'; }
      var raw = null;
      try { raw = xa.p2d(px - xa._offset); } catch (err) { raw = null; }
      var txt = '';
      if (typeof raw === 'string') { txt = raw.slice(0, INTRA ? 16 : 10); }
      else if (raw !== null && raw !== undefined) { txt = String(raw); }
      if (txt) {
        xt.textContent = txt; xt.style.display = 'block';
        xt.style.top = (r.top + bottom + 2) + 'px';
        xt.style.left = (e.clientX - xt.offsetWidth / 2) + 'px';
      } else { xt.style.display = 'none'; }
    }

    // ---- measure tool: Shift + drag (or Shift + click, move, click)
    function trackMove(e) {
      var pt = pointFromEvent(gd, e); if (!pt) { return; }
      M.b = pt;
      if (M.state === 'drag' && (Math.abs(e.clientX - M.sx) > 3 || Math.abs(e.clientY - M.sy) > 3)) { M.moved = true; }
      drawMeasure(gd);
    }
    function stopTrack() {
      D.removeEventListener('mousemove', trackMove, true);
      D.removeEventListener('mouseup', trackUp, true);
    }
    function trackUp() {
      if (M.state !== 'drag') { return; }
      if (M.moved) { M.state = 'done'; stopTrack(); }
      else { M.state = 'follow'; D.removeEventListener('mouseup', trackUp, true); }   // click mode: follow the mouse until the next click
    }
    function down(e) {
      if (e.button !== 0) { return; }
      var fl = gd._fullLayout; if (!fl || !fl.xaxis || !fl.yaxis) { return; }
      var xa = fl.xaxis, y1 = fl.yaxis, r = gd.getBoundingClientRect();
      var px = e.clientX - r.left, py = e.clientY - r.top;
      // ---- drag up / down on the price axis (right side) = SCALE the price range (not move the chart)
      var rEdge = xa._offset + xa._length;
      if (px > rEdge && px <= rEdge + 90 && py >= y1._offset && py <= y1._offset + y1._length && y1.range) {
        var lo0 = y1.range[0], hi0 = y1.range[1], y0 = e.clientY, busy = false, lastRg = null;
        var applyRg = function () {
          busy = false;
          if (!lastRg) { return; }
          var upd = {'yaxis.range': lastRg, 'yaxis.autorange': false};
          try {
            var PL = P.Plotly;
            var fn = PL && (PL._guiRelayout || PL.relayout);
            if (fn) { fn.call(PL, gd, upd); return; }
          } catch (err0) {}
          try { gd.layout.yaxis.range = lastRg; gd.layout.yaxis.autorange = false; P.dispatchEvent(new Event('resize')); } catch (err1) {}
        };
        var onMv = function (ev) {
          var k = Math.exp((ev.clientY - y0) * 0.006);
          var c0 = (lo0 + hi0) / 2, half = (hi0 - lo0) / 2 * k;
          lastRg = [c0 - half, c0 + half];
          if (!busy) { busy = true; P.requestAnimationFrame(applyRg); }
          ev.preventDefault();
        };
        var onUp = function () {
          D.removeEventListener('mousemove', onMv, true);
          D.removeEventListener('mouseup', onUp, true);
        };
        D.addEventListener('mousemove', onMv, true);
        D.addEventListener('mouseup', onUp, true);
        ensurePlotly();
        e.stopPropagation(); e.preventDefault();
        return;
      }
      var inPlot = px >= xa._offset && px <= xa._offset + xa._length && py >= y1._offset && py <= y1._offset + y1._length;
      if (M.state === 'follow') {
        var pt2 = pointFromEvent(gd, e); if (pt2) { M.b = pt2; }
        M.state = 'done'; stopTrack(); drawMeasure(gd);
        e.stopPropagation(); e.preventDefault(); return;
      }
      if (e.shiftKey && inPlot) {
        var p0 = pointFromEvent(gd, e); if (!p0) { return; }
        M.a = p0; M.b = p0; M.state = 'drag'; M.moved = false; M.sx = e.clientX; M.sy = e.clientY;
        e.stopPropagation(); e.preventDefault();
        D.addEventListener('mousemove', trackMove, true);
        D.addEventListener('mouseup', trackUp, true);
        drawMeasure(gd);
        return;
      }
      if (M.state === 'done') { clearMeasure(); }     // a normal click removes the measurement (pan still works)
    }
    function redraw() { drawMeasure(gd); }

    gd.__iswdMove = move; gd.__iswdLeave = hideAll; gd.__iswdDown = down; gd.__iswdRedraw = redraw; gd.__iswdOwner = ME;
    gd.addEventListener('mousemove', move);
    gd.addEventListener('mouseleave', hideAll);
    gd.addEventListener('mousedown', down, true);
    try { gd.on('plotly_afterplot', redraw); gd.on('plotly_relayouting', redraw); } catch (e) {}
  }
  function detach(gd) {
    try {
      gd.removeEventListener('mousemove', gd.__iswdMove);
      gd.removeEventListener('mouseleave', gd.__iswdLeave);
      gd.removeEventListener('mousedown', gd.__iswdDown, true);
      if (gd.removeListener) {
        gd.removeListener('plotly_afterplot', gd.__iswdRedraw);
        gd.removeListener('plotly_relayouting', gd.__iswdRedraw);
      }
    } catch (e) {}
  }
  function tick() {
    var gd = D.querySelector('.js-plotly-plot');
    if (!gd || !gd._fullLayout || gd.__iswdOwner === ME) { return; }
    if (gd.__iswdMove) { detach(gd); }
    attach(gd);
  }
  // Esc clears the measurement
  try { if (D.__iswdKey) { D.removeEventListener('keydown', D.__iswdKey); } } catch (e) {}
  D.__iswdKey = function (e) { if (e.key === 'Escape') { clearMeasure(); } };
  D.addEventListener('keydown', D.__iswdKey);
  ensurePlotly();
  setInterval(tick, 500); tick();
})();
</script>
"""


def _popup_crosshair_script(intraday: bool) -> str:
    return _POPUP_CROSSHAIR_JS.replace("__INTRADAY__", "true" if intraday else "false")


def _popup_add_my_trades(fig: go.Figure, pdf: pd.DataFrame, trades: list[dict], intraday: bool,
                         price_off: float, pl_box: dict | None = None) -> bool:
    """My own BUY / SELL transactions of this stock: marker + remark (amount, price, total shares after)."""
    if not trades or pdf is None or pdf.empty:
        return False
    times = pdf["time"].reset_index(drop=True)
    n_t = len(times)
    med = times.diff().dropna().median() if n_t > 2 else pd.Timedelta(days=1)
    guard = max(pd.Timedelta(days=5), med * 2)
    mapped: list[tuple[dict, int]] = []
    for t_m in trades:
        if not t_m.get("date"):
            continue
        d_m = pd.Timestamp(t_m["date"])
        if intraday:
            idx = int(times.searchsorted(d_m, side="left"))
            if idx >= n_t or d_m < times.iloc[0] - pd.Timedelta(days=1):
                continue
        else:
            idx = int(times.searchsorted(d_m, side="right")) - 1
            if idx < 0 or d_m - times.iloc[-1] > guard:
                continue
        mapped.append((t_m, idx))
    if not mapped:
        return False
    for side_m, symb, colr, lbl in (("BUY", "triangle-up", "#e879f9", "My BUY"), ("SELL", "triangle-down", "#fb7185", "My SELL")):
        pts = [(t_m, i_m) for t_m, i_m in mapped if t_m["side"] == side_m]
        if not pts:
            continue
        xs, ys, tx = [], [], []
        for t_m, i_m in pts:
            row_c = pdf.iloc[i_m]
            ys.append(float(row_c["low"]) - price_off if side_m == "BUY" else float(row_c["high"]) + price_off)
            xs.append(times.iloc[i_m])
            tx.append(
                f"<b>My {side_m}</b> {t_m['shares']:,.4g} @ {t_m['price']:,.2f}<br>{t_m['date']}"
                f"<br>Total after: {t_m['total_after']:,.4g} sh"
                + (f" · avg {t_m['avg_after']:,.2f}" if t_m.get("avg_after") else "")
            )
        fig.add_trace(
            go.Scatter(x=xs, y=ys, mode="markers", name=lbl, text=tx, hovertemplate="%{text}<extra></extra>",
                       marker=dict(symbol=symb, size=14, color=colr, line=dict(color="#ffffff", width=1.2))),
            row=1, col=1,
        )
    last_buy = None
    for t_m, i_m in mapped[-10:]:
        row_c = pdf.iloc[i_m]
        is_buy = t_m["side"] == "BUY"
        colr = "#e879f9" if is_buy else "#fb7185"
        fig.add_annotation(
            x=times.iloc[i_m], y=float(row_c["low"]) - price_off if is_buy else float(row_c["high"]) + price_off,
            xref="x", yref="y", ax=0, ay=44 if is_buy else -44, showarrow=True, arrowhead=2,
            arrowcolor="#f5d0fe" if is_buy else colr, arrowwidth=1.8 if is_buy else 1,
            text=f"<b>{t_m['side']}</b> {t_m['shares']:,.4g} @ {t_m['price']:,.2f}<br>Total {t_m['total_after']:,.4g} sh",
            font=dict(color="#ffffff", size=11), bgcolor=colr, bordercolor=colr, borderpad=3, opacity=0.95,
        )
        if is_buy:
            last_buy = (i_m, float(row_c["low"]) - price_off)

    # profit / loss box (red = loss, green = gain) right below the latest purple BUY box
    if pl_box and last_buy is not None:
        i_b, y_b = last_buy
        fig.add_annotation(
            x=times.iloc[i_b], y=y_b, xref="x", yref="y", showarrow=False, xanchor="center", yanchor="top",
            yshift=-66, text=pl_box["text"], align="center",
            font=dict(color="#ffffff", size=12), bgcolor=pl_box["color"], bordercolor=pl_box["color"],
            borderpad=3, opacity=0.95,
        )
        return True
    return False


# ---------------------------------------------------------------------------------------------
# Popup chart: the 11 watchlist-table elements + 10 extra indicators (every one has a show / hide button)
# ---------------------------------------------------------------------------------------------
_POPUP_TBL_MAP = [
    ("Moving Averages (Trend & Crossover)", "Moving Averages"),
    (DE_ADJ_COL, "D/E & Adj Debt/EBITDA"),
    ("Return on Equity (ROE)", "ROE"),
    ("Volume & VWAP (Institutional)", "Volume & VWAP"),
    ("Price-to-Earnings (P/E) & PEG", "P/E & PEG"),
    ("MACD (12,26,9)", "MACD"),
    ("Liquidity Ratios", "Liquidity"),
    ("RSI (14)", "RSI"),
    ("Relative Volume (RVOL)", "RVOL"),
    ("ATR (14)", "ATR"),
    ("Average Volume", "Avg Volume"),
]
_POPUP_EXT_OPTS = [
    "Bollinger Bands", "EMA 9 / 21", "52W High / Low", "Fibonacci", "Pivot Points",
    "Ichimoku Cloud", "Donchian Channel", "Parabolic SAR", "Supertrend", "Stochastic",
    "Movement Pattern",
]


@st.cache_resource(show_spinner=False)
def _popup_indicator_store() -> dict:
    # shared (all sessions) store: ticker -> {table column: cell text}; filled when the watchlist table is built
    return {}


def _popup_indicators(pdf: pd.DataFrame) -> dict:
    import numpy as np

    c = pd.to_numeric(pdf["close"], errors="coerce").astype(float)
    h = pd.to_numeric(pdf["high"], errors="coerce").astype(float)
    l = pd.to_numeric(pdf["low"], errors="coerce").astype(float)
    v = pd.to_numeric(pdf["volume"], errors="coerce").fillna(0.0).astype(float)
    out: dict = {}

    out["sma20"] = c.rolling(20).mean()
    out["sma50"] = c.rolling(50).mean()
    out["sma200"] = c.rolling(200).mean()
    out["ema9"] = c.ewm(span=9, adjust=False).mean()
    out["ema21"] = c.ewm(span=21, adjust=False).mean()

    tp = (h + l + c) / 3.0
    v20 = v.rolling(20).sum()
    out["vwap20"] = (tp * v).rolling(20).sum() / v20.where(v20 > 0)

    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    sig = macd.ewm(span=9, adjust=False).mean()
    out["macd"], out["macd_sig"], out["macd_hist"] = macd, sig, macd - sig

    delta = c.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100.0 - 100.0 / (1.0 + gain / loss.replace(0.0, np.nan))
    out["rsi"] = rsi.where(~((loss == 0.0) & (gain > 0.0)), 100.0)

    prev_c = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    out["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()

    out["avgvol50"] = v.rolling(50).mean()
    out["rvol"] = v / v.shift(1).rolling(50).mean().replace(0.0, np.nan)

    bb_mid = c.rolling(20).mean()
    bb_sd = c.rolling(20).std(ddof=0)
    out["bb_mid"], out["bb_up"], out["bb_lo"] = bb_mid, bb_mid + 2.0 * bb_sd, bb_mid - 2.0 * bb_sd

    out["dc_up"], out["dc_lo"] = h.rolling(20).max(), l.rolling(20).min()

    tenkan = (h.rolling(9).max() + l.rolling(9).min()) / 2.0
    kijun = (h.rolling(26).max() + l.rolling(26).min()) / 2.0
    out["ich_tenkan"], out["ich_kijun"] = tenkan, kijun
    out["ich_a"] = ((tenkan + kijun) / 2.0).shift(26)
    out["ich_b"] = ((h.rolling(52).max() + l.rolling(52).min()) / 2.0).shift(26)

    hh14, ll14 = h.rolling(14).max(), l.rolling(14).min()
    k_raw = 100.0 * (c - ll14) / (hh14 - ll14).replace(0.0, np.nan)
    out["stoch_k"] = k_raw.rolling(3).mean()
    out["stoch_d"] = out["stoch_k"].rolling(3).mean()

    n = len(c)
    hv, lv, cv = h.values, l.values, c.values

    # Parabolic SAR (0.02 / 0.02 / 0.20)
    psar = np.full(n, np.nan)
    p_bull = np.zeros(n, dtype=bool)
    if n >= 3:
        bull, af, ep, cur = True, 0.02, hv[0], lv[0]
        psar[0], p_bull[0] = cur, True
        for i in range(1, n):
            cur = cur + af * (ep - cur)
            if bull:
                cur = min(cur, lv[i - 1], lv[i - 2] if i >= 2 else lv[i - 1])
                if lv[i] < cur:
                    bull, cur, ep, af = False, ep, lv[i], 0.02
                elif hv[i] > ep:
                    ep, af = hv[i], min(af + 0.02, 0.2)
            else:
                cur = max(cur, hv[i - 1], hv[i - 2] if i >= 2 else hv[i - 1])
                if hv[i] > cur:
                    bull, cur, ep, af = True, ep, hv[i], 0.02
                elif lv[i] < ep:
                    ep, af = lv[i], min(af + 0.02, 0.2)
            psar[i], p_bull[i] = cur, bull
    out["psar_bull"] = pd.Series(np.where(p_bull, psar, np.nan), index=pdf.index)
    out["psar_bear"] = pd.Series(np.where(~p_bull, psar, np.nan), index=pdf.index)

    # Supertrend (ATR 10, multiplier 3)
    atr10 = tr.ewm(alpha=1 / 10, adjust=False).mean().values
    hl2 = (hv + lv) / 2.0
    ub, lb = hl2 + 3.0 * atr10, hl2 - 3.0 * atr10
    fub, flb = ub.copy(), lb.copy()
    st_v = np.full(n, np.nan)
    st_up = np.zeros(n, dtype=bool)
    if n >= 2:
        st_v[0] = fub[0]
        for i in range(1, n):
            fub[i] = ub[i] if (ub[i] < fub[i - 1] or cv[i - 1] > fub[i - 1]) else fub[i - 1]
            flb[i] = lb[i] if (lb[i] > flb[i - 1] or cv[i - 1] < flb[i - 1]) else flb[i - 1]
            if st_up[i - 1]:
                if cv[i] >= flb[i]:
                    st_up[i], st_v[i] = True, flb[i]
                else:
                    st_up[i], st_v[i] = False, fub[i]
            else:
                if cv[i] <= fub[i]:
                    st_up[i], st_v[i] = False, fub[i]
                else:
                    st_up[i], st_v[i] = True, flb[i]
    out["st_bull"] = pd.Series(np.where(st_up, st_v, np.nan), index=pdf.index)
    out["st_bear"] = pd.Series(np.where(~st_up, st_v, np.nan), index=pdf.index)
    return out


# ---------------------------------------------------------------------------------------------
# Popup chart: "Movement Pattern" button
#   Inverted Head & Shoulders + Bullish Pennant (clickable, Target labels, style panel)
#   + Fibonacci 61.8% line + Supply zones + Support / Shelf / Base-floor zones
# ---------------------------------------------------------------------------------------------
def _mp_zigzag(hv, lv, dev: float) -> list:
    """Swing pivots [(bar index, price, 'H' | 'L'), ...]; the last one is the still-forming swing."""
    n = len(hv)
    piv: list = []
    if n < 3:
        return piv
    hi_i, hi_p = 0, float(hv[0])
    lo_i, lo_p = 0, float(lv[0])
    direction = 0
    for i in range(1, n):
        h_i, l_i = float(hv[i]), float(lv[i])
        if direction == 0:
            if h_i > hi_p:
                hi_i, hi_p = i, h_i
            if l_i < lo_p:
                lo_i, lo_p = i, l_i
            if hi_p > 0 and (hi_p - l_i) >= dev * hi_p and hi_i < i:
                piv.append((hi_i, hi_p, "H"))
                direction = -1
                lo_i, lo_p = i, l_i
            elif lo_p > 0 and (h_i - lo_p) >= dev * lo_p and lo_i < i:
                piv.append((lo_i, lo_p, "L"))
                direction = 1
                hi_i, hi_p = i, h_i
        elif direction == 1:
            if h_i > hi_p:
                hi_i, hi_p = i, h_i
            elif (hi_p - l_i) >= dev * hi_p:
                piv.append((hi_i, hi_p, "H"))
                direction = -1
                lo_i, lo_p = i, l_i
        else:
            if l_i < lo_p:
                lo_i, lo_p = i, l_i
            elif (h_i - lo_p) >= dev * lo_p:
                piv.append((lo_i, lo_p, "L"))
                direction = 1
                hi_i, hi_p = i, h_i
    if direction == 1:
        piv.append((hi_i, hi_p, "H"))
    elif direction == -1:
        piv.append((lo_i, lo_p, "L"))
    return piv


def _popup_movement_patterns(pdf: pd.DataFrame, ind: dict, intraday: bool) -> dict:
    """Detect the Movement-Pattern group on the loaded candles. Returns a JSON-friendly dict for the chart overlay."""
    import numpy as np

    out: dict = {"ihs": None, "pen": None, "fib": None, "supply": [], "support": [], "note": ""}
    n_all = len(pdf)
    if n_all < 30:
        out["note"] = "Movement Pattern: not enough candles"
        return out
    m = min(n_all, 260)
    off = n_all - m
    cl_s = pd.to_numeric(pdf["close"], errors="coerce").astype(float).iloc[off:].ffill().bfill()
    hv = pd.to_numeric(pdf["high"], errors="coerce").astype(float).iloc[off:].fillna(cl_s).values
    lv = pd.to_numeric(pdf["low"], errors="coerce").astype(float).iloc[off:].fillna(cl_s).values
    cv = cl_s.values
    tms = pd.to_datetime(pdf["time"]).iloc[off:].reset_index(drop=True)
    t_fmt = "%Y-%m-%d %H:%M:%S" if intraday else "%Y-%m-%d"

    def ts(i) -> str:
        return tms.iloc[int(i)].strftime(t_fmt)

    def fl(v) -> float:
        return float(round(float(v), 4))

    def zf(v: float) -> str:
        return f"{v:,.0f}" if abs(v) >= 100 else f"{v:,.2f}"

    last_c = float(cv[-1])
    try:
        atr_v = pd.to_numeric(ind["atr"], errors="coerce").iloc[off:].values
        atr_pct = float(np.nanmedian((atr_v / cv)[-120:]))
    except Exception:
        atr_pct = float("nan")
    if not np.isfinite(atr_pct):
        atr_pct = 0.02
    dev = min(0.15, max(0.01 if intraday else 0.04, 2.6 * atr_pct))
    piv = _mp_zigzag(hv, lv, dev)
    ihs_found = None
    pen_found = None

    # ---------------- Inverted Head & Shoulders ----------------
    for k in range(len(piv) - 1, 3, -1):
        rs, h2, hd, h1, ls = piv[k], piv[k - 1], piv[k - 2], piv[k - 3], piv[k - 4]
        if not (rs[2] == "L" and h2[2] == "H" and hd[2] == "L" and h1[2] == "H" and ls[2] == "L"):
            continue
        if not (hd[1] < ls[1] * 0.99 and hd[1] < rs[1] * 0.99):
            continue
        if abs(ls[1] - rs[1]) / ((ls[1] + rs[1]) / 2.0) > 0.22:
            continue
        if h1[1] <= 0 or abs(h2[1] - h1[1]) / h1[1] > 0.15:
            continue
        neck_avg = (h1[1] + h2[1]) / 2.0
        if (neck_avg - hd[1]) / neck_avg < max(0.06, dev * 1.2):
            continue
        if rs[0] < m * 0.35:
            continue
        if float(np.min(lv[ls[0]: rs[0] + 1])) < hd[1] * 0.995:
            continue
        if float(np.min(lv[rs[0]:])) < hd[1]:
            continue
        slope = (h2[1] - h1[1]) / max(1, h2[0] - h1[0])
        n_end = h1[1] + slope * ((m - 1) - h1[0])
        if n_end <= 0 or abs(n_end / neck_avg - 1.0) > 0.2:
            continue
        ihs_found = dict(rs=rs, h2=h2, hd=hd, h1=h1, ls=ls,
                         p0=(piv[k - 5] if k >= 5 else None), slope=slope, n_end=n_end)
        break

    if ihs_found:
        f_ = ihs_found
        rs, h2, hd, h1, ls, p0 = f_["rs"], f_["h2"], f_["hd"], f_["h1"], f_["ls"], f_["p0"]
        neck_at = lambda i: h1[1] + f_["slope"] * (i - h1[0])
        n_end = f_["n_end"]
        depth = neck_at(hd[0]) - hd[1]
        target = n_end + depth
        path = ([[ts(p0[0]), fl(p0[1])]] if p0 else []) + [
            [ts(ls[0]), fl(ls[1])], [ts(h1[0]), fl(h1[1])], [ts(hd[0]), fl(hd[1])]]
        tail = [[ts(h2[0]), fl(h2[1])], [ts(rs[0]), fl(rs[1])]]
        fill = list(path) + tail + [[ts(m - 1), fl(n_end)], [ts(ls[0]), fl(neck_at(ls[0]))]]
        if last_c > n_end:
            status = f"Broke above the neckline ({n_end:,.2f})"
        else:
            status = f"Below the neckline by {(n_end / last_c - 1) * 100:.1f}% (neckline {n_end:,.2f})"
        out["ihs"] = {
            "path": path, "tail": tail, "dots": path + tail, "fill": fill,
            "neck": [[ts(ls[0]), fl(neck_at(ls[0]))], [ts(m - 1), fl(n_end)]],
            "labels": [
                {"t": ts(ls[0]), "y": fl(ls[1]), "text": "Left Shoulder"},
                {"t": ts(hd[0]), "y": fl(hd[1]), "text": "Head"},
                {"t": ts(rs[0]), "y": fl(rs[1]), "text": "Right Shoulder"},
            ],
            "target": fl(target), "xe": ts(m - 1), "yb": fl(n_end), "status": status,
        }

    # ---------------- Bullish Pennant (flag-pole + converging consolidation) ----------------
    cands = []
    for k in range(len(piv) - 2, 0, -1):
        H, Lp = piv[k], piv[k - 1]
        if H[2] != "H" or Lp[2] != "L" or Lp[1] <= 0:
            continue
        pole = H[1] - Lp[1]
        if pole / Lp[1] < max(dev * 1.8, 0.03):
            continue
        cons = (m - 1) - H[0]
        if cons < 5 or cons > 60:
            continue
        ch, cl2 = hv[H[0] + 1:], lv[H[0] + 1:]
        if float(np.max(ch)) > H[1] * 1.005 or float(np.min(cl2)) < H[1] - 0.7 * pole:
            continue
        half = max(2, len(ch) // 2)
        r1 = float(np.max(ch[:half]) - np.min(cl2[:half]))
        r2 = float(np.max(ch[half:]) - np.min(cl2[half:])) if len(ch) > half else r1
        if r1 <= 0 or r2 > 0.9 * r1:
            continue
        after = piv[k + 1:]
        a_h = [p for p in after if p[2] == "H"]
        a_l = [p for p in after if p[2] == "L"]
        comp_h = [p for p in a_h if p[0] < m - 3 and p[0] > H[0]]
        u2 = comp_h[-1] if comp_h else None
        if u2 is None or not a_l:
            continue
        up_slope = (u2[1] - H[1]) / (u2[0] - H[0])
        if up_slope > 0.002 * H[1]:
            continue
        u_end = H[1] + up_slope * ((m - 1) - H[0])
        l1 = a_l[0]
        comp_l = [p for p in a_l if p[0] < m - 1]
        l2 = comp_l[-1] if comp_l else l1
        low_slope = (l2[1] - l1[1]) / (l2[0] - l1[0]) if l2[0] > l1[0] else 0.0
        if low_slope < -0.003 * l1[1]:
            continue
        l_end = l1[1] + low_slope * ((m - 1) - l1[0])
        l_at_h = l1[1] + low_slope * (H[0] - l1[0])
        w_start, w_end = H[1] - l_at_h, u_end - l_end
        if w_start <= 0 or w_end <= 0 or w_end > 0.85 * w_start:
            continue
        if last_c < l_end * 0.98:
            continue
        cands.append(dict(H=H, Lp=Lp, pole=pole, after=after, l1=l1, u_end=u_end, l_end=l_end))
    if cands:
        pen_found = max(cands, key=lambda c_: (c_["pole"] / c_["Lp"][1], c_["H"][0]))

    if pen_found:
        H, Lp, pole, after, l1 = pen_found["H"], pen_found["Lp"], pen_found["pole"], pen_found["after"], pen_found["l1"]
        u_end, l_end = pen_found["u_end"], pen_found["l_end"]
        path = [[ts(Lp[0]), fl(Lp[1])], [ts(H[0]), fl(H[1])]] + [[ts(p[0]), fl(p[1])] for p in after]
        if after and after[-1][0] < m - 1:
            path.append([ts(m - 1), fl(last_c)])
        if last_c > u_end:
            status = f"Broke above the upper trend-line ({u_end:,.2f})"
        elif last_c < l_end:
            status = f"Broke below the lower trend-line ({l_end:,.2f})"
        else:
            status = f"Inside the pennant - upper line {u_end:,.2f} / lower line {l_end:,.2f}"
        out["pen"] = {
            "path": path, "dots": path,
            "upper": [[ts(H[0]), fl(H[1])], [ts(m - 1), fl(u_end)]],
            "lower": [[ts(l1[0]), fl(l1[1])], [ts(m - 1), fl(l_end)]],
            "fill": [[ts(H[0]), fl(H[1])], [ts(m - 1), fl(u_end)], [ts(m - 1), fl(l_end)], [ts(l1[0]), fl(l1[1])]],
            "labels": [{"t": ts(H[0]), "y": fl(H[1]), "text": "Bullish Pennant"}],
            "target": fl(u_end + pole), "xe": ts(m - 1), "yb": fl(u_end), "status": status,
        }

    # ---------------- Fibonacci 61.8% of the main swing ----------------
    hi_i, lo_i = int(np.argmax(hv)), int(np.argmin(lv))
    sw_hi, sw_lo = float(hv[hi_i]), float(lv[lo_i])
    if sw_hi > sw_lo > 0 and abs(hi_i - lo_i) >= 5:
        lvl = (sw_hi - 0.618 * (sw_hi - sw_lo)) if lo_i < hi_i else (sw_lo + 0.618 * (sw_hi - sw_lo))
        out["fib"] = {"y": fl(lvl), "label": f"61.8% Fib {zf(lvl)}"}

    # ---------------- Supply zones (overhead swing highs) ----------------
    zones: list = []
    for p in sorted([p_ for p_ in piv if p_[2] == "H" and p_[1] > last_c * 1.02], key=lambda p_: p_[1]):
        if zones and p[1] <= zones[-1]["hi"] * 1.04:
            zones[-1]["hi"] = max(zones[-1]["hi"], p[1])
            continue
        zones.append({"lo": p[1] * 0.95, "hi": p[1]})
    out["supply"] = [{"lo": fl(z["lo"]), "hi": fl(z["hi"])} for z in zones[:2]]

    # ---------------- Support: Shelf / month lows / Base floor ----------------
    lows = sorted([p for p in piv if p[2] == "L" and p[1] < last_c * 0.995], key=lambda p_: p_[1])
    groups: list = []
    for p in lows:
        if groups and p[1] <= groups[-1]["hi"] * 1.03:
            groups[-1]["hi"] = max(groups[-1]["hi"], p[1])
            groups[-1]["idx"] = max(groups[-1]["idx"], p[0])
            groups[-1]["n"] += 1
            continue
        groups.append({"lo": p[1], "hi": p[1], "idx": p[0], "n": 1})
    if groups:
        g_base = groups[0]
        g_shelf = max(groups, key=lambda g_: g_["idx"])
        picks = []
        for g_ in groups:
            if g_ is g_base:
                nm_s, lo_z, hi_z = "Base floor", g_["lo"] * 0.97, g_["lo"] * 0.995
            elif g_ is g_shelf:
                nm_s, lo_z = "Shelf", g_["lo"]
                hi_z = g_["hi"] * (1.004 if g_["n"] > 1 else 1.014)
            else:
                nm_s = tms.iloc[g_["idx"]].strftime("%d %b" if intraday else "%b") + " lows"
                lo_z, hi_z = g_["lo"] * 0.996, g_["hi"] * 1.004
            picks.append((nm_s, lo_z, hi_z))
        for nm_s, lo_z, hi_z in picks[:4]:
            out["support"].append({
                "y": fl((lo_z + hi_z) / 2.0), "lo": fl(lo_z), "hi": fl(hi_z),
                "label": f"{nm_s} {zf(lo_z)}\u2013{zf(hi_z)}",
            })

    if not out["ihs"] and not out["pen"]:
        out["note"] = f"Movement Pattern: no Inverted Head & Shoulders / Bullish Pennant found in the last {m} candles"
    return out


_POPUP_PATTERN_JS = r"""
<script>
(function () {
  var D, P;
  try { P = window.parent; D = P.document; } catch (e) { return; }
  var ME = 'mp' + Math.random().toString(36).slice(2);
  P.__iswdMPOwner = ME;
  var NS = 'http://www.w3.org/2000/svg';
  var KEY = 'iswd_mp_style_v1';
  var WIDTHS = [1, 2, 3, 4.5];
  var DASHES = ['', '8 5', '2 4'];
  var TITLE = {ihs: 'Inverted Head and Shoulders', pen: 'Bullish Pennant'};
  var ST = {
    ihs: {color: '#4caf50', width: 1, dash: 0, fill: 16, labels: true, price: false},
    pen: {color: '#00897b', width: 1, dash: 0, fill: 16, labels: true, price: false}
  };
  try {
    var sv = JSON.parse(P.localStorage.getItem(KEY) || 'null');
    if (sv) { ['ihs', 'pen'].forEach(function (k) { if (sv[k]) { for (var f in sv[k]) { ST[k][f] = sv[k][f]; } } }); }
  } catch (e) {}
  function save() { try { P.localStorage.setItem(KEY, JSON.stringify(ST)); } catch (e) {} }

  var SEL = null, panel = null, panelKey = null, svg = null, gdCur = null, lastSig = '', dx0 = 0, dy0 = 0, iv = null;
  var c2d = null;
  try { c2d = D.createElement('canvas').getContext('2d'); } catch (e) { c2d = null; }
  function tw(t) {
    if (c2d) { c2d.font = '600 11px Arial'; return c2d.measureText(t).width; }
    return String(t).length * 6.4;
  }
  function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;'); }
  function fmtP(v) { return Number(v).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}); }

  function getMeta(gd) {
    var m = gd.layout && gd.layout.meta;
    if (!m && gd._fullLayout) { m = gd._fullLayout.meta; }
    return (m && m.iswd_mp) ? m.iswd_mp : null;
  }

  // ---------------------------------------------------------------- overlay svg (lives inside the plotly container)
  function ensureSvg(gd) {
    var host = gd.querySelector('.svg-container') || gd;
    if (svg && svg.parentNode === host) { return svg; }
    if (svg && svg.parentNode) { svg.parentNode.removeChild(svg); }
    svg = D.createElementNS(NS, 'svg');
    svg.setAttribute('data-iswd-mp', '1');
    svg.style.cssText = 'position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none;overflow:hidden;z-index:5;';
    svg.addEventListener('click', function (e) {
      var t = e.target;
      while (t && t !== svg) {
        var k = t.getAttribute && t.getAttribute('data-sel');
        if (k) { e.stopPropagation(); selectPattern(k, e.clientX, e.clientY); return; }
        t = t.parentNode;
      }
    });
    host.appendChild(svg);
    lastSig = '';
    return svg;
  }

  function render(gd, force) {
    gd = gd || gdCur; if (!gd) { return; }
    var fl = gd._fullLayout, meta = getMeta(gd);
    if (!meta || !fl || !fl.xaxis || !fl.yaxis || !fl.yaxis.range) {
      if (svg && svg.parentNode) { svg.parentNode.removeChild(svg); }
      svg = null; lastSig = '';
      if (panel) { closePanel(); }
      SEL = null;
      return;
    }
    var xa = fl.xaxis, ya = fl.yaxis;
    var sig = [xa._offset, xa._length, ya._offset, ya._length, String(xa.range), String(ya.range), SEL, JSON.stringify(ST), JSON.stringify(meta)].join('|');
    var s = ensureSvg(gd);
    if (!force && sig === lastSig && s.firstChild) { return; }
    lastSig = sig;

    var rg = ya.range, span = rg[1] - rg[0];
    var L = xa._offset, R = xa._offset + xa._length, T = ya._offset, B = ya._offset + ya._length;
    function X(t) { try { return xa._offset + xa.d2p(t); } catch (e) { return NaN; } }
    function Y(v) { return T + ((rg[1] - v) / span) * ya._length; }
    function XY(arr) {
      var r = [];
      (arr || []).forEach(function (p) { var x = X(p[0]), y = Y(p[1]); if (isFinite(x) && isFinite(y)) { r.push([x, y]); } });
      return r;
    }
    function pstr(a) { return a.map(function (q) { return q[0].toFixed(1) + ',' + q[1].toFixed(1); }).join(' '); }
    function pill(txt, x, y, col, key, anchor, glow) {
      var w = tw(txt) + 14, h = 18;
      var x0 = anchor === 'left' ? x : (anchor === 'right' ? x - w : x - w / 2);
      return '<g data-sel="' + key + '" style="pointer-events:all;cursor:pointer">' +
        '<rect data-sel="' + key + '" x="' + x0.toFixed(1) + '" y="' + (y - h / 2).toFixed(1) + '" width="' + w.toFixed(1) + '" height="' + h + '" rx="3" fill="' + col +
        '" stroke="' + (glow ? '#ffffff' : 'rgba(255,255,255,0.22)') + '" stroke-width="' + (glow ? 1.4 : 1) + '"' + (glow ? ' filter="url(#iswd_mp_glow)"' : '') + '/>' +
        '<text data-sel="' + key + '" x="' + (x0 + w / 2).toFixed(1) + '" y="' + (y + 0.5).toFixed(1) + '" text-anchor="middle" dominant-baseline="central" fill="#ffffff" font-size="11" font-weight="600" font-family="Arial,sans-serif" style="pointer-events:none">' + esc(txt) + '</text></g>';
    }
    function ltext(txt, x, y, col, anchor) {
      return '<text x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" text-anchor="' + (anchor || 'end') + '" fill="' + col + '" font-size="11" font-family="Arial,sans-serif" paint-order="stroke" stroke="#0f172a" stroke-width="3" stroke-linejoin="round" style="pointer-events:none">' + esc(txt) + '</text>';
    }
    function lineAttr(k, sel) {
      var st = ST[k];
      return 'fill="none" stroke="' + st.color + '" stroke-width="' + WIDTHS[st.width] + '" stroke-linejoin="round" stroke-linecap="round"' +
        (DASHES[st.dash] ? ' stroke-dasharray="' + DASHES[st.dash] + '"' : '') + (sel ? ' filter="url(#iswd_mp_glow)"' : '');
    }
    function hitLine(k, a) {
      return '<polyline data-sel="' + k + '" points="' + pstr(a) + '" fill="none" stroke="rgba(0,0,0,0)" stroke-width="12" style="pointer-events:stroke;cursor:pointer"/>';
    }

    var zones = [], fills = [], lines = [], tops = [];

    // ---- supply zones (red), support / shelf / base floor (green), Fibonacci 61.8% (red)
    (meta.supply || []).forEach(function (z) {
      var y1 = Y(z.hi), y2 = Y(z.lo);
      zones.push('<rect x="' + L + '" y="' + y1.toFixed(1) + '" width="' + (R - L) + '" height="' + Math.max(1, y2 - y1).toFixed(1) +
        '" fill="rgba(239,68,68,0.13)" stroke="rgba(239,68,68,0.35)" stroke-width="1" stroke-dasharray="1 3" style="pointer-events:none"/>');
    });
    (meta.support || []).forEach(function (z) {
      var y1 = Y(z.hi), y2 = Y(z.lo), ym = Y(z.y);
      zones.push('<rect x="' + L + '" y="' + y1.toFixed(1) + '" width="' + (R - L) + '" height="' + Math.max(1, y2 - y1).toFixed(1) + '" fill="rgba(34,197,94,0.10)" style="pointer-events:none"/>');
      zones.push('<line x1="' + L + '" y1="' + ym.toFixed(1) + '" x2="' + R + '" y2="' + ym.toFixed(1) + '" stroke="#22c55e" stroke-width="1" stroke-dasharray="6 4" opacity="0.85" style="pointer-events:none"/>');
      zones.push(ltext(z.label, R - 8, ym - 4, '#22c55e'));
    });
    if (meta.fib) {
      var yf = Y(meta.fib.y);
      zones.push('<line x1="' + L + '" y1="' + yf.toFixed(1) + '" x2="' + R + '" y2="' + yf.toFixed(1) + '" stroke="#ef4444" stroke-width="1" stroke-dasharray="5 4" opacity="0.9" style="pointer-events:none"/>');
      zones.push(ltext(meta.fib.label, R - 8, yf - 4, '#ef4444'));
    }
    if (meta.note) { zones.push(ltext(meta.note, L + 10, T + 16, '#94a3b8', 'start')); }

    // ---- one pattern (Inverted Head & Shoulders / Bullish Pennant)
    function drawPattern(k, o, hasPen) {
      var st = ST[k], sel = SEL === k, col = st.color;
      var poly = XY(o.fill);
      if (poly.length > 2 && st.fill > 0) {
        fills.push('<polygon points="' + pstr(poly) + '" fill="' + col + '" fill-opacity="' + (st.fill / 100) + '" stroke="none" style="pointer-events:none"/>');
      }
      if (o.neck) {
        var nk = XY(o.neck);
        if (nk.length === 2) {
          lines.push('<polyline points="' + pstr(nk) + '" fill="none" stroke="' + col + '" stroke-width="1.6" stroke-dasharray="2 4" stroke-linecap="round" opacity="0.9" style="pointer-events:none"/>');
        }
      }
      var main = XY(k === 'ihs' && !hasPen ? (o.path || []).concat(o.tail || []) : o.path);
      if (main.length > 1) { lines.push('<polyline points="' + pstr(main) + '" ' + lineAttr(k, sel) + ' style="pointer-events:none"/>' + hitLine(k, main)); }
      if (k === 'pen') {
        ['upper', 'lower'].forEach(function (nm) {
          var a = XY(o[nm]);
          if (a.length === 2) { lines.push('<polyline points="' + pstr(a) + '" ' + lineAttr(k, sel) + ' style="pointer-events:none"/>' + hitLine(k, a)); }
        });
      }
      // measured-move target: dotted vertical from the breakout level + dotted stub + "Target" label
      var xe = X(o.xe), yb = Y(o.yb), yt = Y(o.target);
      if (isFinite(xe) && isFinite(yb) && isFinite(yt)) {
        lines.push('<polyline points="' + xe.toFixed(1) + ',' + yb.toFixed(1) + ' ' + xe.toFixed(1) + ',' + yt.toFixed(1) + ' ' + (xe + 26).toFixed(1) + ',' + yt.toFixed(1) +
          '" fill="none" stroke="' + col + '" stroke-width="1.8" stroke-dasharray="2 4" stroke-linecap="round" style="pointer-events:none"/>');
        if (st.labels) { tops.push(pill('Target' + (st.price ? ' ' + fmtP(o.target) : ''), xe + 26, yt, col, k, 'left', sel)); }
      }
      if (st.labels) {
        (o.labels || []).forEach(function (lb) {
          var x = X(lb.t), y = Y(lb.y);
          if (!isFinite(x) || !isFinite(y)) { return; }
          tops.push(pill(lb.text, x, k === 'pen' ? y - 17 : y + 17, col, k, 'center', sel));
        });
      }
      if (sel) {
        XY(o.dots || []).forEach(function (q) {
          tops.push('<circle cx="' + q[0].toFixed(1) + '" cy="' + q[1].toFixed(1) + '" r="3.6" fill="#ffffff" stroke="' + col + '" stroke-width="1.5" style="pointer-events:none"/>');
        });
      }
    }
    if (meta.ihs) { drawPattern('ihs', meta.ihs, !!meta.pen); }
    if (meta.pen) { drawPattern('pen', meta.pen, true); }

    var defs = '<defs><filter id="iswd_mp_glow" filterUnits="userSpaceOnUse" x="' + L + '" y="' + T + '" width="' + (R - L) + '" height="' + (B - T) + '">' +
      '<feGaussianBlur stdDeviation="3" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>' +
      '<clipPath id="iswd_mp_clip"><rect x="' + L + '" y="' + T + '" width="' + (R - L) + '" height="' + (B - T) + '"/></clipPath></defs>';
    s.innerHTML = defs + '<g clip-path="url(#iswd_mp_clip)">' + zones.join('') + fills.join('') + lines.join('') + tops.join('') + '</g>';
  }

  // ---------------------------------------------------------------- style panel (click a pattern or its Target)
  function closePanel() { if (panel && panel.parentNode) { panel.parentNode.removeChild(panel); } panel = null; panelKey = null; }
  function upd(k, patch) { for (var f in patch) { ST[k][f] = patch[f]; } save(); render(gdCur, true); }
  function selectPattern(k, cx, cy) { SEL = k; render(gdCur, true); openPanel(k, cx, cy); }

  function openPanel(k, cx, cy) {
    closePanel();
    var st = ST[k];
    var el = D.createElement('div');
    el.id = 'iswd_mp_panel';
    el.style.cssText = 'position:fixed;z-index:10001;width:236px;box-sizing:border-box;background:#1c1c1e;border:1px solid #3a3a3c;border-radius:10px;box-shadow:0 8px 28px rgba(0,0,0,.65);padding:12px 14px 10px 14px;color:#e5e7eb;font:13px/1.25 Arial,sans-serif;user-select:none;';
    var row = 'display:flex;align-items:center;justify-content:space-between;margin-top:12px;';
    var btn = 'width:31px;height:26px;display:flex;align-items:center;justify-content:center;cursor:pointer;padding:0;margin:0;color:#cbd5e1;';
    var wb = '', db = '';
    for (var i = 0; i < 4; i++) {
      wb += '<button type="button" data-i="' + i + '" style="' + btn + '"><span style="display:block;width:18px;height:' + WIDTHS[i] + 'px;background:#cbd5e1;border-radius:1px"></span></button>';
    }
    ['solid', 'dashed', 'dotted'].forEach(function (nm, j) {
      db += '<button type="button" data-i="' + j + '" style="' + btn + '"><span style="display:block;width:18px;height:0;border-top:2px ' + nm + ' #cbd5e1"></span></button>';
    });
    el.innerHTML =
      '<div style="display:flex;align-items:center;gap:8px">' +
        '<span id="mp_dot" style="width:9px;height:9px;border-radius:50%;background:' + st.color + ';flex:none"></span>' +
        '<b style="flex:1;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="' + TITLE[k] + '">' + TITLE[k] + '</b>' +
        '<span id="mp_x" style="cursor:pointer;color:#9ca3af;font-size:15px;line-height:1;padding:0 2px">&#x2715;</span></div>' +
      '<div style="' + row + '"><span>Color</span><label id="mp_sw" style="position:relative;display:block;width:22px;height:22px;border-radius:5px;background:' + st.color + ';cursor:pointer">' +
        '<input id="mp_col" type="color" value="' + st.color + '" style="position:absolute;left:0;top:0;width:100%;height:100%;opacity:0;cursor:pointer;border:0;padding:0"></label></div>' +
      '<div style="' + row + '"><span>Width</span><div id="mp_w" style="display:flex;gap:0">' + wb + '</div></div>' +
      '<div style="' + row + '"><span>Line style</span><div id="mp_d" style="display:flex;gap:0">' + db + '</div></div>' +
      '<div style="' + row + '"><span style="flex:none">Fill opacity</span><input id="mp_f" type="range" min="0" max="100" value="' + st.fill + '" style="flex:1;margin:0 8px;accent-color:#2962ff;min-width:0">' +
        '<span id="mp_fv" style="width:34px;text-align:right;color:#9ca3af;font-size:12px">' + st.fill + '%</span></div>' +
      '<label style="' + row + 'justify-content:flex-start;gap:8px;cursor:pointer"><input id="mp_lb" type="checkbox" style="accent-color:#2962ff;margin:0;width:15px;height:15px">Labels</label>' +
      '<label id="mp_pl" style="display:flex;align-items:center;gap:8px;margin:10px 0 0 22px;cursor:pointer"><input id="mp_pr" type="checkbox" style="accent-color:#2962ff;margin:0;width:15px;height:15px">Price on target labels</label>' +
      '<div style="margin-top:12px;color:#6b7280;font-size:11px">Applies to every pattern of this type</div>';
    D.body.appendChild(el);
    panel = el; panelKey = k;

    var vw = P.innerWidth || 1200, vh = P.innerHeight || 800, pw = el.offsetWidth, ph = el.offsetHeight;
    var left = cx + 24; if (left + pw > vw - 8) { left = cx - pw - 24; } if (left < 8) { left = 8; }
    var top = Math.min(Math.max(8, cy - 40), Math.max(8, vh - ph - 8));
    el.style.left = left + 'px'; el.style.top = top + 'px';

    function paint() {
      var cur = ST[k];
      [['#mp_w', cur.width], ['#mp_d', cur.dash]].forEach(function (g) {
        el.querySelectorAll(g[0] + ' button').forEach(function (b, idx, all) {
          var on = (+b.getAttribute('data-i')) === g[1];
          b.style.background = on ? '#1e3a6e' : '#2a2a2d';
          b.style.border = '1px solid ' + (on ? '#2962ff' : '#3a3a3c');
          b.style.borderRadius = idx === 0 ? '5px 0 0 5px' : (idx === all.length - 1 ? '0 5px 5px 0' : '0');
          b.style.marginLeft = idx === 0 ? '0' : '-1px';
          b.style.position = on ? 'relative' : 'static';
        });
      });
      el.querySelector('#mp_lb').checked = !!cur.labels;
      el.querySelector('#mp_pr').checked = !!cur.price;
      el.querySelector('#mp_pr').disabled = !cur.labels;
      el.querySelector('#mp_pl').style.opacity = cur.labels ? '1' : '0.45';
    }
    paint();
    el.querySelector('#mp_x').onclick = function () { SEL = null; closePanel(); render(gdCur, true); };
    el.querySelector('#mp_col').addEventListener('input', function (e) {
      var c = e.target.value;
      el.querySelector('#mp_sw').style.background = c; el.querySelector('#mp_dot').style.background = c;
      upd(k, {color: c});
    });
    el.querySelectorAll('#mp_w button').forEach(function (b) { b.onclick = function () { upd(k, {width: +b.getAttribute('data-i')}); paint(); }; });
    el.querySelectorAll('#mp_d button').forEach(function (b) { b.onclick = function () { upd(k, {dash: +b.getAttribute('data-i')}); paint(); }; });
    el.querySelector('#mp_f').addEventListener('input', function (e) {
      el.querySelector('#mp_fv').textContent = e.target.value + '%';
      upd(k, {fill: +e.target.value});
    });
    el.querySelector('#mp_lb').onchange = function (e) { upd(k, {labels: e.target.checked}); paint(); };
    el.querySelector('#mp_pr').onchange = function (e) { upd(k, {price: e.target.checked}); paint(); };
  }

  // ---------------------------------------------------------------- hooks
  function hook(gd) {
    gdCur = gd; gd.__iswdMPHook = ME; lastSig = ''; svg = null;
    function again() { render(gd); }
    try { gd.on('plotly_afterplot', again); gd.on('plotly_relayouting', again); gd.on('plotly_relayout', again); } catch (e) {}
    gd.addEventListener('mousedown', function (e) { dx0 = e.clientX; dy0 = e.clientY; }, true);
    gd.addEventListener('click', function (e) {
      if (Math.abs(e.clientX - dx0) > 4 || Math.abs(e.clientY - dy0) > 4) { return; }
      if (svg && svg.contains(e.target)) { return; }
      if (SEL) { SEL = null; closePanel(); render(gd, true); }
    });
  }
  function tick() {
    if (P.__iswdMPOwner !== ME) {
      if (iv) { clearInterval(iv); iv = null; }
      return;
    }
    var gd = D.querySelector('.js-plotly-plot');
    if (!gd || !gd._fullLayout) { return; }
    if (gd.__iswdMPHook !== ME) { hook(gd); }
    render(gd);
  }
  try { if (D.__iswdMPKey) { D.removeEventListener('keydown', D.__iswdMPKey); } } catch (e) {}
  D.__iswdMPKey = function (e) { if (e.key === 'Escape' && SEL) { SEL = null; closePanel(); render(gdCur, true); } };
  D.addEventListener('keydown', D.__iswdMPKey);
  iv = setInterval(tick, 400); tick();
})();
</script>
"""


@st.cache_data(ttl=7 * 24 * 3600, show_spinner=False)
def _investing_chart_url_for(ticker: str) -> str:
    """Investing.com chart page of the SAME stock as the popup chart (looked up by ticker).
    Falls back to the Investing.com search page for that ticker if the exact page can't be resolved."""
    tk_i = str(ticker or "").strip().upper()
    fallback = f"https://www.investing.com/search/?q={quote_plus(tk_i)}"
    if not tk_i:
        return INVESTING_CHART_URL
    try:
        r_i = requests.get(
            "https://api.investing.com/api/search/v2/search",
            params={"q": tk_i},
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json", "domain-id": "www"},
            timeout=8,
        )
        quotes_i = (r_i.json() or {}).get("quotes") or []
        norm_i = lambda v_i: re.sub(r"[^A-Z0-9]", "", str(v_i or "").upper())
        best_i = None
        for q_i in quotes_i:
            u_i = str(q_i.get("url") or "")
            if not u_i.startswith(("/equities/", "/etfs/")):
                continue
            if norm_i(q_i.get("symbol")) == norm_i(tk_i):
                best_i = u_i
                break
        if best_i:
            return "https://www.investing.com" + best_i.split("?")[0].rstrip("/") + "-chart"
    except Exception:
        pass
    return fallback


_popup_tk = st.query_params.get("iswd_chart")
if _popup_tk:
    import streamlit.components.v1 as _cmp_popup
    from plotly.subplots import make_subplots

    _popup_tk = str(_popup_tk).strip().upper()
    _popup_nm = str(st.query_params.get("iswd_nm") or _popup_tk)
    _lv = {k: _qp_float(f"iswd_{k}") for k in ("buy", "lo", "hi", "sl")}
    _hdr_l, _hdr_m, _hdr_r = st.columns([4.0, 3.4, 2.6])
    _tf_keys = list(_POPUP_TF.keys())
    with _hdr_m:
        _tf_sel = st.radio(
            "Timeframe", _tf_keys, index=_tf_keys.index("1d"), horizontal=True,
            key="iswd_popup_tf", label_visibility="collapsed",
        )
        _c_live, _c_view = st.columns([1.5, 1])
        with _c_live:
            _live_on = st.checkbox("🔴 Live (auto-refresh)", value=True, key="iswd_popup_live")
        with _c_view:
            _view_sel = st.selectbox(
                "View", list(_POPUP_VIEWS.keys()), index=0, key="iswd_popup_view",
                label_visibility="collapsed", format_func=lambda v_k: f"View: {v_k}",
            )
    _tf_cfg = _POPUP_TF.get(_tf_sel, _POPUP_TF["1d"])
    _mkt = _popup_market_state(_popup_tk) if _live_on else {"known": False, "open": False}
    _mkt_open = bool(_live_on and _mkt.get("open"))
    _slot = int(time.time() // _POPUP_LIVE_REFRESH_SEC) if _mkt_open else 0
    _popup_data = _fetch_popup_ohlc_tf(_popup_tk, _tf_cfg["interval"], _tf_cfg["days"], 0)
    if _popup_data and _mkt_open:
        _rec_rows = _fetch_popup_ohlc_tf(_popup_tk, _tf_cfg["interval"], _tf_cfg["recent_days"], _slot)
        if _rec_rows:
            _last_t_s = _popup_data[-1]["time"]
            _by_t = {r_x["time"]: r_x for r_x in _popup_data}
            for r_x in _rec_rows:
                if r_x["time"] >= _last_t_s:
                    _by_t[r_x["time"]] = r_x
            _popup_data = [_by_t[k_x] for k_x in sorted(_by_t)]
    if not _popup_data:
        _popup_data = _fetch_popup_ohlc(_popup_tk)
    # my own position in this stock (from the My Holdings Dashboard); nothing is drawn if I never bought it
    _hold_pos_all, _hold_ann_all = _hold_replay(_load_holdings())
    _my_pos = _hold_pos_all.get(_popup_tk)
    if _my_pos and _my_pos.get("shares", 0) <= 0:
        _my_pos = None
    _my_trades = [t_x for t_x in _hold_ann_all if t_x["symbol"] == _popup_tk] if _my_pos else []

    st.markdown(
        "<style>"
        "header,[data-testid='stToolbar'],[data-testid='stSidebar'],[data-testid='stHeader'],footer"
        "{display:none !important;}"
        ".block-container{padding:0.5rem 0.9rem 0 0.9rem !important;max-width:100% !important;}"
        ".stApp,[data-testid='stAppViewContainer']{background:#0f172a !important;}"
        ".stApp p,.stApp span,.stApp strong{color:#e2e8f0;}"
        "[data-testid='stPlotlyChart'],[data-testid='stPlotlyChart'] > div,"
        "[data-testid='stPlotlyChart'] .js-plotly-plot,[data-testid='stPlotlyChart'] .plot-container,"
        "[data-testid='stPlotlyChart'] .svg-container{height:calc(100vh - 250px) !important;}"
        "</style>",
        unsafe_allow_html=True,
    )
    if not _popup_data:
        st.error(f"Tiada data harga untuk {_popup_tk}.")
        st.stop()

    _pdf = pd.DataFrame(_popup_data)
    _pdf["time"] = pd.to_datetime(_pdf["time"])
    _live_px = None
    if _mkt_open:
        # real-time 1-minute bars -> update the forming candle / add the new candle (every refresh)
        try:
            _live_1m = _fetch_popup_live_1m(_popup_tk, _slot)
            _pdf = _popup_apply_live_bars(_pdf, _live_1m, _tf_cfg["interval"])
            _live_px = _live_1m.get("price")
        except Exception:
            _live_px = None
        if not (_live_px and _live_px > 0):
            try:
                _live_px = fetch_live_price(_popup_tk)
            except Exception:
                _live_px = None
        if _live_px and _live_px > 0:
            _li = _pdf.index[-1]
            _pdf.loc[_li, "close"] = float(_live_px)
            _pdf.loc[_li, "high"] = max(float(_pdf.loc[_li, "high"]), float(_live_px))
            _pdf.loc[_li, "low"] = min(float(_pdf.loc[_li, "low"]), float(_live_px))
        else:
            _live_px = None
    _last_p = _pdf.iloc[-1]
    _has_buy = bool(_lv.get("buy"))
    _t_fmt_hdr = "%Y-%m-%d %H:%M" if _tf_cfg["intraday"] else "%Y-%m-%d"

    if not _live_on:
        _status_txt = "⏸ Live is off"
    elif _mkt_open:
        _status_txt = f"🟢 LIVE — market open · refreshing every {_POPUP_LIVE_REFRESH_SEC}s"
    elif _mkt.get("known"):
        _st_start = _mkt.get("start") or 0
        _mins = int((_st_start - time.time()) // 60)
        if _mins > 0 and _mins < 60 * 36:
            _status_txt = f"⚪ Market closed — opens in {_mins // 60}h {_mins % 60:02d}m · goes live automatically"
        else:
            _status_txt = "⚪ Market closed — goes live automatically when it opens"
    else:
        _status_txt = f"⚪ Market status unknown — re-checking every {_POPUP_IDLE_REFRESH_SEC}s"

    with _hdr_l:
        st.markdown(
            f"**{_popup_tk} — {_popup_nm}** &nbsp;|&nbsp; "
            + (f"Live: **{_last_p['close']:,.2f}**" if _live_px else f"Last close: **{_last_p['close']:,.2f}**")
            + f" ({_last_p['time'].strftime(_t_fmt_hdr)}) &nbsp;|&nbsp; "
            + (f"Suggested Buy: **USD {_lv['buy']:,.2f}**" if _has_buy else "⚠️ **Tiada cadangan harga beli**")
            + (
                f" &nbsp;|&nbsp; 💼 **{_my_pos['shares']:,.4g}** sh @ **{_my_pos['avg']:,.2f}** → "
                f"**{(float(_last_p['close']) / _my_pos['avg'] - 1) * 100:+.2f}%**"
                if _my_pos and _my_pos.get("avg") else ""
            )
        )
        st.caption(_status_txt + "  ·  ⇧ Shift + drag on the chart = measure % / bars / days (Esc = clear)")
    with _hdr_r:
        try:
            _shot_l1 = f"{_popup_tk} — {_popup_nm}"
            _shot_l2 = (
                (f"Live: {_last_p['close']:,.2f}" if _live_px else f"Last close: {_last_p['close']:,.2f}")
                + f"  ({_last_p['time'].strftime(_t_fmt_hdr)})"
                + (f"   |   Suggested Buy: USD {_lv['buy']:,.2f}" if _has_buy else "")
                + f"   |   TF: {_tf_sel}"
            )
        except Exception:
            _shot_l1, _shot_l2 = str(_popup_tk), ""
        try:
            import html as _html_mod
            _inv_url = _investing_chart_url_for(_popup_tk)
            _inv_btn_html = (
                f'<a id="inv" href="{_html_mod.escape(_inv_url, quote=True)}" target="_blank" rel="noopener noreferrer" '
                f'title="Open {_html_mod.escape(_popup_tk)} on Investing.com in a new tab" '
                'style="display:inline-block;padding:6px 10px;border-radius:6px;border:1px solid #475569;'
                'background:#1e293b;color:#e2e8f0;text-decoration:none;font:600 13px Arial;margin-left:4px;">'
                '🌐 Investing.com</a>'
            )
        except Exception:
            _inv_btn_html = ""
        _cmp_popup.html(
            "<script>window.__ISWD_SHOT=" + json.dumps({"l1": _shot_l1, "l2": _shot_l2}) + ";</script>" +
            """
<button id="fs" style="padding:6px 14px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#e2e8f0;cursor:pointer;font:600 13px Arial;">🖥️ Fullscreen</button>
<button id="shot" title="Save chart as PNG" style="padding:6px 10px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#e2e8f0;cursor:pointer;font:600 13px Arial;margin-left:4px;">📸</button>
<button id="cpy" title="Copy chart image to clipboard (paste anywhere)" style="padding:6px 10px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#e2e8f0;cursor:pointer;font:600 13px Arial;margin-left:4px;">📋 Copy</button>
""" + _inv_btn_html + """
<span id="hint" style="color:#94a3b8;font:11px Arial;margin-left:6px;white-space:nowrap;"></span>
<script>
(function () {
  function poke() { try { window.parent.dispatchEvent(new Event("resize")); } catch (e) {} }
  [300, 900, 1800, 3500].forEach(function (ms) { setTimeout(poke, ms); });
  try { window.parent.document.addEventListener("fullscreenchange", function () { setTimeout(poke, 150); setTimeout(poke, 700); }); } catch (e) {}
  try { window.parent.addEventListener("resize", function () { setTimeout(poke, 400); }); } catch (e) {}
})();
document.getElementById("fs").onclick = function () {
  var docs = [];
  try { docs.push(window.parent.document); } catch (e) {}
  try { docs.push(window.top.document); } catch (e) {}
  docs.push(document);
  for (var k = 0; k < docs.length; k++) {
    if (docs[k].fullscreenElement) { try { docs[k].exitFullscreen(); } catch (e) {} return; }
  }
  (function tryNext(i) {
    if (i >= docs.length) { document.getElementById("hint").textContent = "Tekan F11"; return; }
    try {
      var p = docs[i].documentElement.requestFullscreen();
      if (p && p.catch) { p.catch(function () { tryNext(i + 1); }); }
    } catch (e) { tryNext(i + 1); }
  })(0);
};

/* ---------- screenshot / copy image of the chart ---------- */
(function () {
  var hint = document.getElementById("hint");
  function say(t, ms) { hint.textContent = t; if (ms) { setTimeout(function () { if (hint.textContent === t) { hint.textContent = ""; } }, ms); } }
  function loadImg(src) {
    return new Promise(function (res, rej) {
      var im = new Image();
      im.onload = function () { res(im); };
      im.onerror = function () { rej(new Error("img")); };
      im.src = src;
    });
  }
  function findGd(PD) {
    var all = PD.querySelectorAll(".js-plotly-plot"), best = null, area = 0;
    for (var i = 0; i < all.length; i++) {
      var r = all[i].getBoundingClientRect();
      if (r.width * r.height > area) { area = r.width * r.height; best = all[i]; }
    }
    return best;
  }
  // builds a canvas with the plotly chart + the pattern overlay (Head & Shoulders etc.)
  async function renderChart() {
    var P = window.parent, PD = P.document;
    var gd = findGd(PD);
    if (!gd) { throw new Error("Chart not found"); }
    if (!P.Plotly) { throw new Error("Plotly still loading - try again"); }
    var host = gd.querySelector(".svg-container") || gd;
    var hr = host.getBoundingClientRect();
    var W = Math.round(hr.width), H = Math.round(hr.height);
    var SC = 2;
    var url = await P.Plotly.toImage(gd, {format: "png", width: W, height: H, scale: SC});
    var base = await loadImg(url);
    var T = window.__ISWD_SHOT || {l1: "", l2: ""};
    var HB = (T.l1 || T.l2) ? 56 * SC : 0;       // title bar height
    var cv = document.createElement("canvas");
    cv.width = base.width; cv.height = base.height + HB;
    var cx = cv.getContext("2d");
    var bgc = "#0f172a";
    try {
      var t0 = document.createElement("canvas"); t0.width = 3; t0.height = 3;
      var t1 = t0.getContext("2d"); t1.drawImage(base, 0, 0);
      var px = t1.getImageData(1, 1, 1, 1).data;
      if (px[3] > 0) { bgc = "rgb(" + px[0] + "," + px[1] + "," + px[2] + ")"; }
    } catch (e) {}
    cx.fillStyle = bgc; cx.fillRect(0, 0, cv.width, cv.height);
    cx.drawImage(base, 0, HB);
    if (HB) {
      cx.textBaseline = "alphabetic";
      cx.fillStyle = "#f1f5f9"; cx.font = "700 " + (22 * SC) + "px Arial, sans-serif";
      cx.fillText(T.l1 || "", 14 * SC, 26 * SC);
      cx.fillStyle = "#94a3b8"; cx.font = "400 " + (14 * SC) + "px Arial, sans-serif";
      cx.fillText(T.l2 || "", 14 * SC, 46 * SC);
    }
    // overlay svg(s) drawn by the pattern script live outside plotly's own svg -> add them manually
    var ovs = host.querySelectorAll("svg[data-iswd-mp]");
    for (var k = 0; k < ovs.length; k++) {
      try {
        var o = ovs[k], orr = o.getBoundingClientRect();
        var cl = o.cloneNode(true);
        cl.setAttribute("xmlns", "http://www.w3.org/2000/svg");
        cl.setAttribute("width", Math.round(orr.width));
        cl.setAttribute("height", Math.round(orr.height));
        cl.setAttribute("viewBox", "0 0 " + Math.round(orr.width) + " " + Math.round(orr.height));
        cl.removeAttribute("style");
        var xml = new XMLSerializer().serializeToString(cl);
        var im = await loadImg("data:image/svg+xml;charset=utf-8," + encodeURIComponent(xml));
        cx.drawImage(im, (orr.left - hr.left) * cv.width / W, (orr.top - hr.top) * base.height / H + HB,
                     orr.width * cv.width / W, orr.height * base.height / H);
      } catch (e) {}
    }
    return cv;
  }
  function toBlob(cv) { return new Promise(function (res) { cv.toBlob(res, "image/png"); }); }
  function stamp() {
    var d = new Date(), z = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + z(d.getMonth() + 1) + z(d.getDate()) + "-" + z(d.getHours()) + z(d.getMinutes()) + z(d.getSeconds());
  }
  function download(blob) {
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "chart_" + stamp() + ".png";
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 4000);
  }

  document.getElementById("shot").onclick = async function () {
    say("⏳ ...");
    try { download(await toBlob(await renderChart())); say("✅ Saved", 3000); }
    catch (e) { say("❌ " + (e && e.message ? e.message : "failed"), 5000); }
  };

  document.getElementById("cpy").onclick = async function () {
    say("⏳ ...");
    var blobP = renderChart().then(toBlob);   // promise keeps the click gesture valid for the clipboard
    var done = false, lastErr = null;
    var navs = [navigator];
    try { navs.push(window.parent.navigator); } catch (e) {}
    for (var i = 0; i < navs.length && !done; i++) {
      try {
        if (navs[i].clipboard && window.ClipboardItem) {
          await navs[i].clipboard.write([new ClipboardItem({"image/png": blobP})]);
          done = true;
        }
      } catch (e) { lastErr = e; }
    }
    if (done) { say("✅ Copied - paste with Ctrl+V", 4000); return; }
    try { download(await blobP); say("⚠️ Clipboard blocked - saved PNG instead", 6000); }
    catch (e) { say("❌ " + (lastErr && lastErr.message ? lastErr.message : (e && e.message) || "failed"), 5000); }
  };
})();
</script>
""" + _popup_crosshair_script(bool(_tf_cfg["intraday"])) + _POPUP_PATTERN_JS,
            height=42,
        )

    # ---- calculator box (under the Fullscreen / Screenshot / Copy buttons)
    _POPUP_CALC_HTML = r"""
<style>
  html,body{margin:0;padding:0;background:transparent;overflow:hidden;font-family:'Segoe UI',Arial,sans-serif;}
  *{box-sizing:border-box;}
  .box{height:132px;padding:5px;border-radius:10px;border:1px solid #334155;
       background:linear-gradient(160deg,#162033 0%,#0f172a 100%);
       box-shadow:0 2px 10px rgba(0,0,0,.35),inset 0 1px 0 rgba(255,255,255,.04);}
  .disp{position:relative;height:34px;border-radius:6px;background:#0b1220;border:1px solid #263349;padding:1px 6px 1px 18px;}
  #tg{position:absolute;left:2px;top:1px;width:14px;height:14px;line-height:12px;padding:0;border:0;background:transparent;
      color:#64748b;font-size:10px;cursor:pointer;}
  #tg:hover{color:#60a5fa;}
  #ex{display:block;width:100%;height:16px;margin:0;padding:0;border:0;outline:0;background:transparent;
      color:#e2e8f0;font:600 13px Consolas,'Courier New',monospace;text-align:right;}
  #ex::placeholder{color:#475569;}
  #rs{height:16px;line-height:16px;text-align:right;font:700 15px Consolas,'Courier New',monospace;color:#64748b;
      white-space:nowrap;overflow:hidden;cursor:copy;}
  #rs.ok{color:#4ade80;} #rs.err{color:#f87171;}
  .pad{display:grid;grid-template-columns:repeat(6,1fr);grid-auto-rows:19px;gap:3px;margin-top:3px;}
  .pad button{margin:0;padding:0;border-radius:5px;border:1px solid #334155;background:#1b2740;color:#e2e8f0;
              font:600 12px 'Segoe UI',Arial,sans-serif;cursor:pointer;transition:background .12s,transform .05s;}
  .pad button:hover{background:#27385a;}
  .pad button:active{transform:scale(.94);}
  .pad .op{color:#60a5fa;background:rgba(59,130,246,.14);border-color:rgba(59,130,246,.38);}
  .pad .op:hover{background:rgba(59,130,246,.26);}
  .pad .fn{color:#f87171;background:rgba(239,68,68,.12);border-color:rgba(239,68,68,.34);}
  .pad .fn:hover{background:rgba(239,68,68,.24);}
  .pad .an{color:#c084fc;background:rgba(168,85,247,.13);border-color:rgba(168,85,247,.36);}
  .pad .an:hover{background:rgba(168,85,247,.25);}
  .pad .eq{grid-column:span 2;color:#052e16;font-weight:800;border-color:#16a34a;
           background:linear-gradient(180deg,#4ade80,#22c55e);}
  .pad .eq:hover{background:linear-gradient(180deg,#86efac,#4ade80);}
</style>
<div class="box" id="box">
  <div class="disp">
    <button id="tg" title="Collapse / expand keypad">&#9662;</button>
    <input id="ex" type="text" placeholder="0" autocomplete="off" spellcheck="false" title="Type here too - Enter = equals, Esc = clear">
    <div id="rs" title="Click to copy result"></div>
  </div>
  <div class="pad" id="pad">
    <button data-k="7">7</button><button data-k="8">8</button><button data-k="9">9</button>
    <button class="op" data-k="&divide;">&divide;</button><button class="op" data-k="(">(</button><button class="op" data-k=")">)</button>
    <button data-k="4">4</button><button data-k="5">5</button><button data-k="6">6</button>
    <button class="op" data-k="&times;">&times;</button><button class="op" data-k="%">%</button><button class="fn" data-k="BS">&#9003;</button>
    <button data-k="1">1</button><button data-k="2">2</button><button data-k="3">3</button>
    <button class="op" data-k="&minus;">&minus;</button><button class="op" data-k="^">^</button><button class="fn" data-k="C">C</button>
    <button data-k="0">0</button><button data-k=".">.</button><button class="an" data-k="Ans">Ans</button>
    <button class="op" data-k="+">+</button><button class="eq" data-k="=">=</button>
  </div>
</div>
<script>
(function () {
  var ex = document.getElementById("ex"), rs = document.getElementById("rs"), pad = document.getElementById("pad");
  var ans = 0, done = false, open = true;

  function fmtRaw(v) { return String(parseFloat(Number(v).toPrecision(12))); }
  function fmt(v) {
    var n = parseFloat(Number(v).toPrecision(12));
    return n.toLocaleString("en-US", { maximumFractionDigits: 10 });
  }

  // small safe parser (no eval): + - * / ^ % ( ) and unary minus.  "200 + 10%" = 220 (like a pocket calculator)
  function evalExpr(src) {
    var s = String(src).replace(/ans/gi, "(" + fmtRaw(ans) + ")")
      .replace(/[\u00d7xX]/g, "*").replace(/[\u00f7:]/g, "/").replace(/[\u2212\u2013]/g, "-")
      .replace(/,/g, "").replace(/\s+/g, "");
    if (!s) { throw 0; }
    var open_n = (s.match(/\(/g) || []).length, close_n = (s.match(/\)/g) || []).length;
    for (var q = close_n; q < open_n; q++) { s += ")"; }
    var t = s.match(/(\d+\.?\d*|\.\d+)(e[+-]?\d+)?|[-+*\/^()%]/gi);
    if (!t || t.join("") !== s) { throw 0; }
    var i = 0;
    function peek() { return t[i]; }
    function expr() {
      var v = term().v;
      while (peek() === "+" || peek() === "-") {
        var op = t[i++], r = term(), b = r.p ? v * r.v : r.v;
        v = (op === "+") ? v + b : v - b;
      }
      return v;
    }
    function term() {
      var u = unary(), v = u.v, p = u.p;
      while (peek() === "*" || peek() === "/") {
        var op = t[i++], w = unary();
        v = (op === "*") ? v * w.v : v / w.v; p = false;
      }
      return { v: v, p: p };
    }
    function unary() {
      if (peek() === "-") { i++; var u = unary(); return { v: -u.v, p: u.p }; }
      if (peek() === "+") { i++; return unary(); }
      return power();
    }
    function power() {
      var b = postfix();
      if (peek() === "^") { i++; var e = unary(); return { v: Math.pow(b.v, e.v), p: false }; }
      return b;
    }
    function postfix() {
      var v = primary(), p = false;
      while (peek() === "%") { i++; v = v / 100; p = true; }
      return { v: v, p: p };
    }
    function primary() {
      var x = t[i++];
      if (x === undefined) { throw 0; }
      if (x === "(") { var v = expr(); if (t[i++] !== ")") { throw 0; } return v; }
      var n = parseFloat(x);
      if (isNaN(n)) { throw 0; }
      return n;
    }
    var out = expr();
    if (i !== t.length || !isFinite(out)) { throw 0; }
    return out;
  }

  function isOp(k) { return "+-*/^%\u00d7\u00f7\u2212".indexOf(k) >= 0; }
  function setRes(txt, cls) { rs.textContent = txt; rs.className = cls || ""; }

  function preview() {
    var v = ex.value;
    if (!v || /^[\s\d.,]*$/.test(v)) { setRes(""); return; }
    try { setRes("= " + fmt(evalExpr(v))); } catch (e) { setRes(""); }
  }
  function equals() {
    if (!ex.value.trim()) { return; }
    try { ans = evalExpr(ex.value); done = true; setRes("= " + fmt(ans), "ok"); }
    catch (e) { setRes("Error", "err"); }
  }
  function clearAll() { ex.value = ""; done = false; setRes(""); ex.focus(); }

  function insert(k) {
    if (done) { ex.value = isOp(k.charAt(0)) && k !== "Ans" ? fmtRaw(ans) : ""; done = false; ex.setSelectionRange(ex.value.length, ex.value.length); }
    ex.focus();
    var a = ex.selectionStart == null ? ex.value.length : ex.selectionStart;
    var b = ex.selectionEnd == null ? a : ex.selectionEnd;
    ex.value = ex.value.slice(0, a) + k + ex.value.slice(b);
    ex.setSelectionRange(a + k.length, a + k.length);
    preview();
  }
  function backspace() {
    if (done) { clearAll(); return; }
    ex.focus();
    var a = ex.selectionStart, b = ex.selectionEnd;
    if (a === b && a > 0) { ex.value = ex.value.slice(0, a - 1) + ex.value.slice(b); ex.setSelectionRange(a - 1, a - 1); }
    else if (a !== b) { ex.value = ex.value.slice(0, a) + ex.value.slice(b); ex.setSelectionRange(a, a); }
    preview();
  }

  pad.addEventListener("mousedown", function (e) { e.preventDefault(); });
  pad.addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) { return; }
    var k = b.getAttribute("data-k");
    if (k === "C") { clearAll(); }
    else if (k === "BS") { backspace(); }
    else if (k === "=") { equals(); }
    else { insert(k); }
  });

  ex.addEventListener("keydown", function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey) { return; }
    if (e.key === "Enter") { e.preventDefault(); equals(); return; }
    if (e.key === "Escape") { e.preventDefault(); clearAll(); return; }
    if (e.key.length === 1) {
      if (!/[0-9.+\-*\/^()%xX:,]/.test(e.key)) { e.preventDefault(); return; }
      if (done) {
        ex.value = isOp(e.key) ? fmtRaw(ans) : "";
        done = false; ex.setSelectionRange(ex.value.length, ex.value.length);
      }
    } else if (done && (e.key === "Backspace" || e.key === "Delete")) { e.preventDefault(); clearAll(); }
  });
  ex.addEventListener("input", function () {
    ex.value = ex.value.replace(/[^0-9a-zA-Z.+\-*\/^()%\u00d7\u00f7\u2212:, ]/g, "");
    done = false; preview();
  });

  rs.addEventListener("click", function () {
    if (rs.className !== "ok") { return; }
    var txt = fmtRaw(ans);
    try { navigator.clipboard.writeText(txt); }
    catch (e) { try { var t = document.createElement("textarea"); t.value = txt; document.body.appendChild(t); t.select(); document.execCommand("copy"); document.body.removeChild(t); } catch (e2) {} }
    var old = rs.textContent; rs.textContent = "copied \u2713"; setTimeout(function () { rs.textContent = old; }, 900);
  });

  document.getElementById("tg").onclick = function () {
    open = !open;
    pad.style.display = open ? "grid" : "none";
    document.getElementById("box").style.height = open ? "132px" : "45px";
    this.innerHTML = open ? "&#9662;" : "&#9652;";
    try { window.frameElement.style.height = (open ? 134 : 47) + "px"; } catch (e) {}
  };
})();
</script>
"""
    with _hdr_r:
        _cmp_popup.html(_POPUP_CALC_HTML, height=134, scrolling=False)

    # ---- element buttons: the 11 watchlist-table elements + 10 extra indicators (click = show / hide on the chart)
    _TBL_SHORT = [s_n for _f_n, s_n in _POPUP_TBL_MAP]
    if "iswd_pop_tbl" not in st.session_state:
        st.session_state["iswd_pop_tbl"] = list(_TBL_SHORT)
    st.session_state["iswd_pop_tbl"] = [
        ("D/E & Adj Debt/EBITDA" if x_t == "Debt / Equity" else x_t)
        for x_t in st.session_state["iswd_pop_tbl"]
        if (x_t == "Debt / Equity" or x_t in _TBL_SHORT)
    ]
    if "iswd_pop_ext" not in st.session_state:
        st.session_state["iswd_pop_ext"] = []
    if "iswd_pop_sb" not in st.session_state:
        st.session_state["iswd_pop_sb"] = True

    def _pop_set_all(on: bool) -> None:
        st.session_state["iswd_pop_tbl"] = list(_TBL_SHORT) if on else []
        st.session_state["iswd_pop_ext"] = list(_POPUP_EXT_OPTS) if on else []
        st.session_state["iswd_pop_sb"] = bool(on)

    def _pop_pick(label: str, options: list, key: str) -> list:
        if hasattr(st, "pills"):
            try:
                got = st.pills(label, options, selection_mode="multi", key=key)
                return list(got or [])
            except Exception:
                pass
        return list(st.multiselect(label, options, key=key) or [])

    with _hdr_l:
        _b1, _b2, _b3 = st.columns([1.6, 1, 1])
        with _b1:
            st.checkbox("📍 Suggested Buy levels", key="iswd_pop_sb")
        with _b2:
            st.button("✅ Show all", key="iswd_pop_show_all", on_click=_pop_set_all, args=(True,), use_container_width=True)
        with _b3:
            st.button("🚫 Hide all", key="iswd_pop_hide_all", on_click=_pop_set_all, args=(False,), use_container_width=True)
    _pc_l, _pc_r = st.columns([1.25, 1])
    with _pc_l:
        _sel_tbl = _pop_pick("📊 Table elements (11) — click to show / hide on the chart", _TBL_SHORT, "iswd_pop_tbl")
    with _pc_r:
        _sel_ext = _pop_pick("➕ Extra indicators (11)", _POPUP_EXT_OPTS, "iswd_pop_ext")
    _show_sb = bool(st.session_state.get("iswd_pop_sb", True))

    # text of the table cells (same values as the watchlist table) for the chosen table elements
    _pop_cells: dict = {}
    if _sel_tbl:
        _pop_cells = dict(_popup_indicator_store().get(_popup_tk) or {})
        if not _pop_cells:
            try:
                with st.spinner("Loading the table indicators..."):
                    _row_f = fetch_watchlist_row_data(_popup_tk, _popup_nm, "-", "-", 0.0, 0.0, None, False)
                _pop_cells = {f_n: str(_row_f.get(f_n, "")) for f_n, _sn in _POPUP_TBL_MAP}
                _popup_indicator_store()[_popup_tk] = dict(_pop_cells)
            except Exception:
                _pop_cells = {}
    _ind = _popup_indicators(_pdf)
    _x_all = _pdf["time"]

    _sub_list = [k_s for k_s in ("MACD", "RSI", "RVOL", "ATR") if k_s in _sel_tbl]
    if "Stochastic" in _sel_ext:
        _sub_list.append("Stochastic")
    _prow = {k_s: 3 + i_s for i_s, k_s in enumerate(_sub_list)}
    _n_rows = 2 + len(_sub_list)
    _rh_raw = [1.0, 0.22] + [0.2] * len(_sub_list)
    _row_h = [x_r / sum(_rh_raw) for x_r in _rh_raw]

    # ---- candlestick + volume
    _fig_p = make_subplots(
        rows=_n_rows, cols=1, shared_xaxes=True, row_heights=_row_h,
        vertical_spacing=0.02 if _n_rows <= 4 else 0.012,
    )
    _fig_p.add_trace(
        go.Candlestick(
            x=_pdf["time"], open=_pdf["open"], high=_pdf["high"], low=_pdf["low"], close=_pdf["close"],
            name=_popup_tk, showlegend=False,
            increasing=dict(line=dict(color="#22c55e"), fillcolor="#22c55e"),
            decreasing=dict(line=dict(color="#ef4444"), fillcolor="#ef4444"),
        ),
        row=1, col=1,
    )
    _fig_p.add_trace(
        go.Bar(
            x=_pdf["time"], y=_pdf["volume"], name="Volume", showlegend=False,
            marker_color=["rgba(34,197,94,0.55)" if c >= o else "rgba(239,68,68,0.55)" for o, c in zip(_pdf["open"], _pdf["close"])],
        ),
        row=2, col=1,
    )

    # ---- horizontal lines from 'Cadangan Harga Beli (Suggested Buy)'  (remarks sit at the RIGHT edge)
    _line_prices: list[float] = []

    def _popup_hline(price: float, colr: str, width: float, dash: str, txt: str, size: int, above: bool) -> None:
        _line_prices.append(price)
        _fig_p.add_hline(y=price, row=1, col=1, line=dict(color=colr, width=width, dash=dash))
        _fig_p.add_annotation(
            x=0.998, xref="x domain", xanchor="right",
            y=price, yref="y", yanchor="bottom" if above else "top",
            text=txt, showarrow=False, font=dict(color=colr, size=size),
            bgcolor="rgba(15,23,42,0.72)", borderpad=1,
        )

    if _show_sb and _lv.get("buy"):
        _popup_hline(_lv["buy"], "#facc15", 2.4, "dash", f"Suggested Buy {_lv['buy']:,.2f}", 13, True)
    if _show_sb and _lv.get("lo"):
        _popup_hline(_lv["lo"], "#22c55e", 1.5, "dot", f"Zon Low {_lv['lo']:,.2f}", 11, False)
    if _show_sb and _lv.get("hi"):
        _popup_hline(_lv["hi"], "#22c55e", 1.5, "dot", f"Zon High {_lv['hi']:,.2f}", 11, True)
    if _show_sb and _lv.get("sl"):
        _popup_hline(_lv["sl"], "#ef4444", 1.6, "dot", f"SL {_lv['sl']:,.2f}", 11, False)

    # ---- market OPEN: thin live-price line, green / red like the candle (moves with every refresh).
    #      market not open: pre-market line (orange) when pre-market data exists, otherwise the last price line
    if _mkt_open and _live_px and float(_live_px) > 0:
        _lv_px = float(_live_px)
        # same colours as the candles: green when the live price is at / above the current candle's open, red when below
        _lv_col = "#22c55e" if _lv_px >= float(_last_p["open"]) else "#ef4444"
        _popup_hline(_lv_px, _lv_col, 1.0, "solid", f"Live - {_lv_px:,.2f}", 12, True)
    else:
        try:
            _pm_data = fetch_premarket_data(_popup_tk, _premarket_slot())
        except Exception:
            _pm_data = None
        if _pm_data and float(_pm_data.get("pre") or 0) > 0:
            _pm_px = float(_pm_data["pre"])
            _popup_hline(_pm_px, "#fb923c", 1.1, "dash", f"Pre-market - {_pm_px:,.2f}", 12, True)
        else:
            _lp_px = float(_last_p["close"])
            _popup_hline(_lp_px, "#cbd5e1", 1.1, "dash", f"Last price - {_lp_px:,.2f}", 12, True)

    # ---- my position: average buy price, current price and the % change between them
    _my_pl_box = None
    if _my_pos and _my_pos.get("avg"):
        _my_avg = float(_my_pos["avg"])
        _my_now = float(_last_p["close"])
        _my_pct = (_my_now / _my_avg - 1.0) * 100.0
        _my_amt = (_my_now - _my_avg) * float(_my_pos["shares"])
        _my_up = _my_now >= _my_avg
        _my_col = "#22c55e" if _my_up else "#ef4444"
        _popup_hline(_my_avg, "#e879f9", 1.9, "dashdot",
                     f"My Avg Buy {_my_avg:,.2f} · {_my_pos['shares']:,.4g} sh", 12, not _my_up)
        _popup_hline(_my_now, _my_col, 1.0, "dot",
                     f"Now {_my_now:,.2f} · {_my_pct:+.2f}% ({'+' if _my_amt >= 0 else '-'}${abs(_my_amt):,.0f})", 12, _my_up)
        _fig_p.add_shape(type="line", x0=_pdf["time"].iloc[-1], x1=_pdf["time"].iloc[-1], y0=_my_avg, y1=_my_now,
                         xref="x", yref="y", line=dict(color=_my_col, width=4))
        _my_pl_box = {
            "text": f"<b>{_my_pct:+.2f}%</b><br>{'+' if _my_amt >= 0 else '-'}${abs(_my_amt):,.0f}",
            "color": _my_col,
        }

    # ---- Movement Pattern (Inverted H&S + Bullish Pennant + Fib 61.8% / supply / support): detect, keep targets in range
    _mp_data = None
    if "Movement Pattern" in _sel_ext:
        try:
            _mp_data = _popup_movement_patterns(_pdf, _ind, bool(_tf_cfg["intraday"]))
        except Exception:
            _mp_data = None
        if _mp_data:
            for _mp_k in ("ihs", "pen"):
                _mp_o = _mp_data.get(_mp_k)
                if _mp_o:
                    _line_prices.append(float(_mp_o["target"]))
                    _line_prices.extend(float(_mp_p[1]) for _mp_p in _mp_o["path"])

    # keep every line inside the visible price range
    # (all history since 2019 is loaded; the first view shows only the chosen window)
    _view_days = _POPUP_VIEWS.get(_view_sel)
    if _view_days is None:
        _view_days = _tf_cfg["view_days"]
    _x_last = _pdf["time"].iloc[-1]
    _x_first = _pdf["time"].iloc[0]
    _x_start = _x_first if not _view_days else max(_x_first, _x_last - pd.Timedelta(days=int(_view_days)))
    _pw = _pdf[_pdf["time"] >= _x_start]
    if _pw.empty:
        _pw = _pdf
    _y_lo = min([float(_pw["low"].min())] + _line_prices)
    _y_hi = max([float(_pw["high"].max())] + _line_prices)
    _pad = (_y_hi - _y_lo) * 0.04
    _fig_p.update_yaxes(range=[_y_lo - _pad, _y_hi + _pad], side="right", tickformat=",.2f", row=1, col=1)
    _vmax_w = float(_pw["volume"].max() or 0)
    _fig_p.update_yaxes(side="right", range=[0, _vmax_w * 1.1 if _vmax_w > 0 else 1], row=2, col=1)

    # ---- draw the chosen table elements / extra indicators
    _last_t = _x_all.iloc[-1]

    def _pop_yref(row: int) -> str:
        return "y" if row == 1 else f"y{row}"

    def _pop_lastv(ser, fmt: str = "{:,.2f}") -> str:
        s_ok = ser.dropna()
        return fmt.format(float(s_ok.iloc[-1])) if not s_ok.empty else "n/a"

    def _pop_line(row: int, ser, name: str, colr: str, width: float = 1.4, dash=None, label: bool = True,
                  hover: bool = True, **kw) -> None:
        ln = dict(color=colr, width=width)
        if dash:
            ln["dash"] = dash
        hv = dict(hovertemplate=name + ": %{y:,.2f}<extra></extra>") if hover else dict(hoverinfo="skip")
        _fig_p.add_trace(
            go.Scatter(x=_x_all, y=ser, mode="lines", name=name, showlegend=False, line=ln, **hv, **kw),
            row=row, col=1,
        )
        if label:
            s_ok = ser.dropna()
            if not s_ok.empty:
                _fig_p.add_annotation(
                    x=_last_t, y=float(s_ok.iloc[-1]), xref="x", yref=_pop_yref(row), text=name, showarrow=False,
                    xanchor="left", xshift=4, font=dict(size=10, color=colr),
                )

    def _pop_panel_label(row: int, txt: str) -> None:
        _fig_p.add_annotation(
            xref="x domain", yref=f"{_pop_yref(row)} domain", x=0.004, y=0.97, xanchor="left", yanchor="top",
            showarrow=False, text=txt, font=dict(size=11, color="#94a3b8"),
        )
        _fig_p.update_yaxes(side="right", row=row, col=1)

    def _pop_soft_hline(price: float, colr: str, txt: str, left: bool = False, dash: str = "dot",
                        width: float = 1.1) -> None:
        _fig_p.add_hline(y=price, row=1, col=1, line=dict(color=colr, width=width, dash=dash))
        _fig_p.add_annotation(
            x=0.003 if left else 0.998, xref="x domain", xanchor="left" if left else "right",
            y=price, yref="y", yanchor="bottom", text=txt, showarrow=False,
            font=dict(color=colr, size=10), bgcolor="rgba(15,23,42,0.6)", borderpad=1,
        )

    # ===== table elements =====
    if "Moving Averages" in _sel_tbl:
        _pop_line(1, _ind["sma20"], "SMA 20", "#facc15")
        _pop_line(1, _ind["sma50"], "SMA 50", "#38bdf8")
        _pop_line(1, _ind["sma200"], "SMA 200", "#c4b5fd", 1.8)
        _d50 = _ind["sma50"] - _ind["sma200"]
        _d50p = _d50.shift(1)
        for _msk, _nm_c, _col_c, _sym_c in (
            ((_d50p <= 0) & (_d50 > 0), "Golden Cross 50/200", "#facc15", "star"),
            ((_d50p >= 0) & (_d50 < 0), "Death Cross 50/200", "#ef4444", "x"),
        ):
            if bool(_msk.any()):
                _fig_p.add_trace(
                    go.Scatter(
                        x=_x_all[_msk], y=_ind["sma50"][_msk], mode="markers", name=_nm_c, showlegend=False,
                        marker=dict(symbol=_sym_c, size=13, color=_col_c, line=dict(color="#0f172a", width=1)),
                        hovertemplate=_nm_c + "<br>%{x}<extra></extra>",
                    ),
                    row=1, col=1,
                )
    if "Volume & VWAP" in _sel_tbl:
        _pop_line(1, _ind["vwap20"], "VWAP 20", "#fb923c", 1.6)
    if "Avg Volume" in _sel_tbl:
        _pop_line(2, _ind["avgvol50"], "Avg Vol 50", "#fbbf24", 1.6)
    if "MACD" in _prow:
        _r_m = _prow["MACD"]
        _hist_m = _ind["macd_hist"]
        _fig_p.add_trace(
            go.Bar(
                x=_x_all, y=_hist_m, name="MACD Hist", showlegend=False,
                marker_color=[
                    "rgba(148,163,184,0.3)" if pd.isna(v_h) else ("rgba(34,197,94,0.6)" if v_h >= 0 else "rgba(239,68,68,0.6)")
                    for v_h in _hist_m
                ],
                hovertemplate="Hist: %{y:,.2f}<extra></extra>",
            ),
            row=_r_m, col=1,
        )
        _pop_line(_r_m, _ind["macd"], "MACD", "#38bdf8", 1.3, label=False)
        _pop_line(_r_m, _ind["macd_sig"], "Signal", "#f97316", 1.3, label=False)
        _pop_panel_label(_r_m, f"<b>MACD (12,26,9)</b>  {_pop_lastv(_ind['macd'])} / {_pop_lastv(_ind['macd_sig'])}")
    if "RSI" in _prow:
        _r_r = _prow["RSI"]
        _pop_line(_r_r, _ind["rsi"], "RSI", "#a78bfa", 1.5, label=False)
        _fig_p.add_hline(y=70, row=_r_r, col=1, line=dict(color="#ef4444", width=1, dash="dot"))
        _fig_p.add_hline(y=30, row=_r_r, col=1, line=dict(color="#22c55e", width=1, dash="dot"))
        _fig_p.update_yaxes(range=[0, 100], row=_r_r, col=1)
        _pop_panel_label(_r_r, f"<b>RSI (14)</b>  {_pop_lastv(_ind['rsi'], '{:.1f}')}")
    if "RVOL" in _prow:
        _r_v = _prow["RVOL"]
        _rv = _ind["rvol"]
        _fig_p.add_trace(
            go.Bar(
                x=_x_all, y=_rv, name="RVOL", showlegend=False,
                marker_color=[
                    "rgba(148,163,184,0.3)" if pd.isna(v_r) else (
                        "rgba(249,115,22,0.8)" if v_r >= 2.0 else ("rgba(250,204,21,0.7)" if v_r >= 1.5 else (
                            "rgba(34,197,94,0.6)" if v_r >= 1.0 else "rgba(100,116,139,0.55)"))
                    )
                    for v_r in _rv
                ],
                hovertemplate="RVOL: %{y:,.2f}x<extra></extra>",
            ),
            row=_r_v, col=1,
        )
        _fig_p.add_hline(y=1.0, row=_r_v, col=1, line=dict(color="#94a3b8", width=1, dash="dot"))
        _fig_p.add_hline(y=2.0, row=_r_v, col=1, line=dict(color="#f97316", width=1, dash="dot"))
        _pop_panel_label(_r_v, f"<b>RVOL</b>  {_pop_lastv(_rv, '{:.2f}x')}")
    if "ATR" in _prow:
        _r_a = _prow["ATR"]
        _pop_line(_r_a, _ind["atr"], "ATR 14", "#fbbf24", 1.5, label=False)
        _atr_last = _ind["atr"].dropna()
        _atr_pct = (float(_atr_last.iloc[-1]) / float(_last_p["close"]) * 100.0) if (not _atr_last.empty and float(_last_p["close"]) > 0) else None
        _pop_panel_label(
            _r_a, f"<b>ATR (14)</b>  {_pop_lastv(_ind['atr'])}" + (f" ({_atr_pct:.1f}% of price)" if _atr_pct is not None else "")
        )

    # ===== extra indicators =====
    if "Bollinger Bands" in _sel_ext:
        _pop_line(1, _ind["bb_up"], "BB Upper", "#94a3b8", 1.0, label=False)
        _pop_line(1, _ind["bb_lo"], "BB Lower", "#94a3b8", 1.0, label=False, fill="tonexty", fillcolor="rgba(148,163,184,0.10)")
        _pop_line(1, _ind["bb_mid"], "BB Mid (20)", "#94a3b8", 1.0, dash="dot", label=False)
    if "EMA 9 / 21" in _sel_ext:
        _pop_line(1, _ind["ema9"], "EMA 9", "#2dd4bf", 1.3)
        _pop_line(1, _ind["ema21"], "EMA 21", "#84cc16", 1.3)
    if "52W High / Low" in _sel_ext:
        _m52 = _x_all >= (_last_t - pd.Timedelta(days=365))
        _hi52 = float(_pdf.loc[_m52, "high"].max())
        _lo52 = float(_pdf.loc[_m52, "low"].min())
        _pop_soft_hline(_hi52, "#f59e0b", f"52W High {_hi52:,.2f}", dash="dash", width=1.4)
        _pop_soft_hline(_lo52, "#38bdf8", f"52W Low {_lo52:,.2f}", dash="dash", width=1.4)
    if "Fibonacci" in _sel_ext:
        _fh, _fl = float(_pw["high"].max()), float(_pw["low"].min())
        for _lv_f in (0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0):
            _pf = _fh - _lv_f * (_fh - _fl)
            _pop_soft_hline(_pf, "#fcd34d", f"Fib {_lv_f * 100:.1f}%  {_pf:,.2f}", left=True)
    if "Pivot Points" in _sel_ext and len(_pdf) >= 2:
        _pv = _pdf.iloc[-2]
        _ph, _pl, _pc = float(_pv["high"]), float(_pv["low"]), float(_pv["close"])
        _pp = (_ph + _pl + _pc) / 3.0
        for _nm_p, _val_p, _col_p in (
            ("R2", _pp + (_ph - _pl), "#f87171"), ("R1", 2 * _pp - _pl, "#f87171"), ("Pivot", _pp, "#e2e8f0"),
            ("S1", 2 * _pp - _ph, "#4ade80"), ("S2", _pp - (_ph - _pl), "#4ade80"),
        ):
            _pop_soft_hline(_val_p, _col_p, f"{_nm_p} {_val_p:,.2f}", left=True, dash="dashdot")
    if "Ichimoku Cloud" in _sel_ext:
        _pop_line(1, _ind["ich_tenkan"], "Tenkan 9", "#38bdf8", 1.0, label=False)
        _pop_line(1, _ind["ich_kijun"], "Kijun 26", "#f87171", 1.0, label=False)
        _pop_line(1, _ind["ich_a"], "Senkou A", "#22c55e", 0.8, label=False)
        _pop_line(1, _ind["ich_b"], "Senkou B", "#ef4444", 0.8, label=False, fill="tonexty", fillcolor="rgba(148,163,184,0.12)")
    if "Donchian Channel" in _sel_ext:
        _pop_line(1, _ind["dc_up"], "Donchian High 20", "#22d3ee", 1.0, label=False)
        _pop_line(1, _ind["dc_lo"], "Donchian Low 20", "#22d3ee", 1.0, label=False, fill="tonexty", fillcolor="rgba(34,211,238,0.06)")
    if "Parabolic SAR" in _sel_ext:
        for _k_p, _nm_p, _col_p in (("psar_bull", "SAR up", "#22c55e"), ("psar_bear", "SAR down", "#ef4444")):
            _ser_p = _ind[_k_p]
            _msk_p = _ser_p.notna()
            if bool(_msk_p.any()):
                _fig_p.add_trace(
                    go.Scatter(
                        x=_x_all[_msk_p], y=_ser_p[_msk_p], mode="markers", name=_nm_p, showlegend=False,
                        marker=dict(size=3.5, color=_col_p), hovertemplate=_nm_p + ": %{y:,.2f}<extra></extra>",
                    ),
                    row=1, col=1,
                )
    if "Supertrend" in _sel_ext:
        _pop_line(1, _ind["st_bull"], "Supertrend up", "#22c55e", 2.0, label=False)
        _pop_line(1, _ind["st_bear"], "Supertrend down", "#ef4444", 2.0, label=False)
    if "Stochastic" in _prow:
        _r_s = _prow["Stochastic"]
        _pop_line(_r_s, _ind["stoch_k"], "%K", "#38bdf8", 1.3, label=False)
        _pop_line(_r_s, _ind["stoch_d"], "%D", "#f97316", 1.3, label=False)
        _fig_p.add_hline(y=80, row=_r_s, col=1, line=dict(color="#ef4444", width=1, dash="dot"))
        _fig_p.add_hline(y=20, row=_r_s, col=1, line=dict(color="#22c55e", width=1, dash="dot"))
        _fig_p.update_yaxes(range=[0, 100], row=_r_s, col=1)
        _pop_panel_label(_r_s, f"<b>Stochastic (14,3,3)</b>  %K {_pop_lastv(_ind['stoch_k'], '{:.1f}')} / %D {_pop_lastv(_ind['stoch_d'], '{:.1f}')}")

    # ===== info box: the same text as the watchlist table for every chosen table element =====
    if _sel_tbl:
        _info_lines: list[str] = []
        for _f_n, _s_n in _POPUP_TBL_MAP:
            if _s_n not in _sel_tbl:
                continue
            _cell = str(_pop_cells.get(_f_n, "") or "").strip()
            if not _cell or _cell.lower() == "nan":
                _info_lines.append(f"<span style='color:#94a3b8'>▫ <b>{_s_n}</b> · n/a</span>")
                continue
            _icon, _sep, _rest = _cell.partition(":")
            if not _sep:
                _icon, _rest = "", _cell
            _icon, _rest = _icon.strip(), _rest.strip()[:64]
            _col_i = "#4ade80" if _icon.startswith("✅") else ("#f87171" if _icon.startswith("❌") else ("#fb923c" if _icon.startswith("↔") else "#cbd5e1"))
            _info_lines.append(f"<span style='color:{_col_i}'>{_icon} <b>{_s_n}</b> · {_rest}</span>")
        _fig_p.add_annotation(
            xref="paper", yref="paper", x=0.004, y=0.88, xanchor="left", yanchor="top", align="left", showarrow=False,
            text="<br>".join(_info_lines), font=dict(size=11, color="#e2e8f0"),
            bgcolor="rgba(15,23,42,0.80)", bordercolor="rgba(148,163,184,0.35)", borderwidth=1, borderpad=4,
        )

    # ---- ISWD holdings: Increase / Decrease (Buy / Sell) / New Buy / Full Sell -> line + marker + remark
    try:
        _snap_all = load_daily_files()
    except Exception:
        _snap_all = {}
    _ev_list = _popup_iswd_events(_snap_all, _popup_tk, _popup_nm)
    _ev_tbl = _popup_add_events(
        _fig_p, _pdf, _ev_list, bool(_tf_cfg["intraday"]), price_off=(_y_hi - _y_lo) * 0.02,
    )

    if _my_trades:
        _pl_placed = _popup_add_my_trades(
            _fig_p, _pdf, _my_trades, bool(_tf_cfg["intraday"]), price_off=(_y_hi - _y_lo) * 0.045,
            pl_box=_my_pl_box,
        )
        if not _pl_placed and _my_pl_box:
            # the BUY box is outside the chart range -> keep the % box next to the latest candle
            _fig_p.add_annotation(
                x=_pdf["time"].iloc[-1], y=(_my_avg + _my_now) / 2.0, xref="x", yref="y", xanchor="right", xshift=-8,
                showarrow=False, text=_my_pl_box["text"], font=dict(color="#ffffff", size=13),
                bgcolor=_my_pl_box["color"], borderpad=3,
            )

    # ---- x axis: skip closed days/hours, keep empty room on the right for the remarks
    if _tf_cfg["interval"] in ("1wk", "1mo"):
        _rb = []
    else:
        _rb = [dict(bounds=["sat", "mon"])]
        if _tf_cfg["intraday"]:
            _h_min, _h_max = int(_pdf["time"].dt.hour.min()), int(_pdf["time"].dt.hour.max())
            if _h_max < 23 and (_h_max - _h_min) < 20:
                _rb.append(dict(pattern="hour", bounds=[_h_max + 1, _h_min]))
    _x_span = _x_last - _x_start
    if _x_span <= pd.Timedelta(0):
        _x_span = pd.Timedelta(days=30)
    _fig_p.update_xaxes(
        rangebreaks=_rb, tickfont=dict(color="#cbd5e1", size=12),
        range=[_x_start - _x_span * 0.01, _x_last + _x_span * 0.12],
    )
    _fig_p.update_yaxes(tickfont=dict(color="#cbd5e1", size=12), gridcolor="rgba(148,163,184,0.15)")
    _fig_p.update_layout(
        template="plotly_dark",
        paper_bgcolor="#0f172a", plot_bgcolor="#0f172a",
        margin=dict(t=10, b=20, l=10, r=10),
        xaxis_rangeslider_visible=False,
        xaxis2_rangeslider_visible=False,
        hovermode="x unified",
        dragmode="pan",
        autosize=True,
        uirevision=f"{_popup_tk}|{_tf_sel}|{_view_sel}",
        legend=dict(x=0.005, y=0.995, xanchor="left", yanchor="top",
                    bgcolor="rgba(15,23,42,0.6)", font=dict(size=11, color="#e2e8f0")),
    )
    try:
        _h_px = max(420, min(2200, int(float(st.query_params.get("iswd_h") or 820))))
    except Exception:
        _h_px = 820
    _fig_p.update_layout(height=_h_px)
    if _mp_data:
        _fig_p.update_layout(meta=dict(iswd_mp=_mp_data))
    _popup_cfg = {"scrollZoom": True, "displaylogo": False, "responsive": True}
    try:
        st.plotly_chart(_fig_p, use_container_width=True, config=_popup_cfg)
    except TypeError:
        st.plotly_chart(_fig_p, width="stretch", config=_popup_cfg)

    with st.expander(f"📋 ISWD Increase / Decrease (Buy / Sell) history — {len(_ev_tbl)} event(s)", expanded=False):
        if _ev_tbl.empty:
            st.caption("No Increase / Decrease / New Buy / Full Sell found for this stock in the downloaded ISWD snapshots (inside the chart range).")
        else:
            try:
                st.dataframe(_ev_tbl, use_container_width=True, hide_index=True)
            except TypeError:
                st.dataframe(_ev_tbl, width="stretch", hide_index=True)

    # live data: auto-refresh while the market is open; while closed, re-check every minute so it goes live by itself
    if _live_on:
        _iv_sec = _POPUP_LIVE_REFRESH_SEC if _mkt_open else _POPUP_IDLE_REFRESH_SEC
        if st_autorefresh is not None:
            st_autorefresh(interval=_iv_sec * 1000, key="iswd_popup_autorefresh")
        else:
            time.sleep(_iv_sec)
            (st.rerun if hasattr(st, "rerun") else st.experimental_rerun)()
    st.stop()


# The checked (liked) watchlist tickers live in session state AND in a small file, so they stay when the
# data is refreshed / the watchlist is regenerated, until the user un-checks them.
if "watchlist_checked" not in st.session_state or not st.session_state.get("_wl_synced"):
    st.session_state["watchlist_checked"] = _load_watchlist_checked()
    st.session_state["_wl_synced"] = _gh_pull(WATCHLIST_FILE)


if "action_status" not in st.session_state:
    st.session_state["action_status"] = None

st.title("📊 ISWD Holdings — Daily Chromium Downloader & Analyzer")
st.caption("Reads 'As of' dates from iShares, downloads holdings files, and analyzes every date")

with st.sidebar:
    st.header("Run GitHub Action")
    gh_owner = st.text_input("GitHub Owner", value=DEFAULT_OWNER, placeholder="your-username")
    gh_repo = st.text_input("GitHub Repo", value=DEFAULT_REPO, placeholder="ETF_IShareStock")
    gh_token = st.secrets.get("GITHUB_TOKEN", "") or st.text_input(
        "GitHub Token (Actions: Read/Write)",
        value="",
        type="password",
    )

    _gh_show_status()

    action_feedback = st.empty()
    if st.session_state["action_status"]:
        st_ok, st_msg = st.session_state["action_status"]
        if st_ok:
            action_feedback.success(st_msg)
        else:
            action_feedback.error(st_msg)

    if st.button("🚀 Run GitHub Action Now", use_container_width=True, type="primary"):
        if not gh_owner or not gh_repo or not gh_token:
            st.session_state["action_status"] = (False, "Enter GitHub Owner, Repo, and Token.")
            st.rerun()
        else:
            ok, msg = trigger_and_wait_workflow(
                gh_owner,
                gh_repo,
                DEFAULT_WORKFLOW,
                DEFAULT_REF,
                gh_token,
                action_feedback,
            )
            st.session_state["action_status"] = (ok, msg)
            st.cache_data.clear()
            st.rerun()

    st.divider()
    st.header("Chromium / File Controls")
    if run_chromium_daily_download is not None and st.button("🌐 Run Chromium Download Now", use_container_width=True):
        with st.spinner("Opening iShares in Chromium and downloading date files..."):
            try:
                saved = run_chromium_daily_download()
                st.cache_data.clear()
                st.success(f"Downloaded dates: {', '.join(saved) if saved else 'none'}")
                st.rerun()
            except Exception as exc:
                st.error(f"Chromium run failed: {exc}")

    uploaded_csv = st.file_uploader("Upload Downloaded Holdings File (.csv)", type=["csv"])
    if uploaded_csv is not None and parse_holdings_bytes is not None:
        try:
            raw = uploaded_csv.getvalue()
            _, dt_parsed = parse_holdings_bytes(raw)
            os.makedirs(DAILY_DIR, exist_ok=True)
            with open(os.path.join(DAILY_DIR, f"{dt_parsed}.csv"), "wb") as f:
                f.write(raw)
            st.cache_data.clear()
            st.success(f"Saved {dt_parsed}.csv")
            st.rerun()
        except Exception as exc:
            st.error(f"Could not parse file: {exc}")

if os.path.exists(DATES_LIST_FILE):
    with st.sidebar:
        st.divider()
        st.caption("Detected 'As of' Dates List:")
        with open(DATES_LIST_FILE, "r", encoding="utf-8") as f:
            st.code(f.read().strip() or "(empty)", language="text")

snapshots = load_daily_files()

if not snapshots:
    st.warning(
        "No downloaded date files found in `data/daily/` yet. "
        "Click **🚀 Run GitHub Action Now** or **🌐 Run Chromium Download Now** in the sidebar."
    )
    st.stop()

dates = list(snapshots.keys())

with st.sidebar:
    st.divider()
    selected_date = st.selectbox("Select Date to Analyze", dates, index=0)
    prev_dates = [d for d in dates if d < selected_date]
    compare_date = st.selectbox("Compare With Previous Date", prev_dates, index=0) if prev_dates else None

df_curr = snapshots[selected_date].copy()

# Default Location filter. Add more countries here later, e.g. ["United States", "Japan", "Malaysia"].
DEFAULT_LOCATION_FILTER = ["United States"]

# Watchlist indicator columns, most important first -> least important last. Re-order / edit this list to change the table.
WATCHLIST_INDICATOR_PRIORITY = [
    "Moving Averages (Trend & Crossover)",
    DE_ADJ_COL,
    "Return on Equity (ROE)",
    "Volume & VWAP (Institutional)",
    "Price-to-Earnings (P/E) & PEG",
    "MACD (12,26,9)",
    "Liquidity Ratios",
    "RSI (14)",
    "Relative Volume (RVOL)",
    "ATR (14)",
    "Average Volume",
]

with st.sidebar:
    st.divider()
    st.header("Filters")
    sectors = sorted(df_curr["Sector"].dropna().unique()) if "Sector" in df_curr.columns else []
    sel_sectors = st.multiselect("Sector", sectors, default=sectors)

    locations = sorted(df_curr["Location"].dropna().unique()) if "Location" in df_curr.columns else []
    _wanted_loc = {str(x).strip().upper() for x in DEFAULT_LOCATION_FILTER}
    if "UNITED STATES" in _wanted_loc:
        _wanted_loc |= {"USA", "US"}
    default_locations = [loc_v for loc_v in locations if str(loc_v).strip().upper() in _wanted_loc] or locations
    sel_locations = st.multiselect("Location", locations, default=default_locations)

    all_tk_names: dict[str, str] = {}
    for _dt_k in snapshots:
        _df_s = snapshots[_dt_k]
        if _df_s is None or _df_s.empty or "Ticker" not in _df_s.columns:
            continue
        _tk_s = _df_s["Ticker"].astype(str).str.strip().str.upper()
        _nm_s = _df_s["Name"].astype(str) if "Name" in _df_s.columns else pd.Series([""] * len(_df_s), index=_df_s.index)
        for _t, _n in zip(_tk_s, _nm_s):
            if _t and _t not in all_tk_names:
                all_tk_names[_t] = _n
    stock_filter_choice = st.selectbox(
        "🔎 Single Stock Filter (applies to all tabs)",
        ["All Stocks"] + sorted(all_tk_names.keys()),
        index=0,
        format_func=lambda t: t if t == "All Stocks" else f"{t} — {all_tk_names.get(t, '')}"[:60],
    )
    stock_filter_tk = "" if stock_filter_choice == "All Stocks" else str(stock_filter_choice).strip().upper()

    st.divider()
    st.header("OpenInsider Settings")
    oi_date_basis = st.selectbox("Date Column", ["Trade Date", "Filing Date"], index=0)
    oi_window_days = st.number_input("Date Window (± Days from Selected Date)", min_value=0, max_value=365, value=30, step=1)
    oi_use_chromium = st.checkbox("Use Chromium Fallback if Blocked", value=False)
    oi_max_tickers_table = st.slider("Top Tickers to Enrich in Table", min_value=5, max_value=50, value=15, step=5)

filtered = df_curr.copy()
if sel_sectors and "Sector" in filtered.columns:
    filtered = filtered[filtered["Sector"].isin(sel_sectors)]
if sel_locations and "Location" in filtered.columns:
    filtered = filtered[filtered["Location"].isin(sel_locations)]
if stock_filter_tk and "Ticker" in filtered.columns:
    filtered = filtered[filtered["Ticker"].astype(str).str.strip().str.upper() == stock_filter_tk]
    st.info(f"🔎 Single stock filter active: **{stock_filter_tk}** — all tabs and tables show this stock only.")
    if filtered.empty:
        st.warning(f"{stock_filter_tk} is not held on {selected_date} (or is excluded by the Sector / Location filters).")

c1, c2, c3, c4 = st.columns(4)
c1.metric("Selected Date", selected_date)
c2.metric("Stocks Count", f"{float(len(filtered)):,.2f}")
c3.metric("Total Weight (%)", f"{filtered['Weight (%)'].sum():,.2f}%" if "Weight (%)" in filtered.columns else "0.00%")
c4.metric("Total Market Value", f"${filtered['Market Value'].sum():,.2f}" if "Market Value" in filtered.columns else "$0.00")

st.divider()

tab1, tab_watchlist, tab2, tab3, tab4, tab5, tab6 = st.tabs([
    "📈 Analyst: Total Stocks vs Date",
    "🎯 Watchlist Buy Suggestions",
    "🔄 Stock Increase / Decrease (Buy / Sell)",
    "💰 Market Cap / Value Table",
    "📋 Stock List",
    "🕵️ OpenInsider Buy / Sell",
    "💵 Cashflow & Debt",
])

with tab1:
    st.subheader("Analyst Graph: Total Stocks vs Date")
    rows = []
    for dt_k, dt_df in sorted(snapshots.items(), reverse=True):
        if stock_filter_tk and "Ticker" in dt_df.columns:
            dt_df = dt_df[dt_df["Ticker"].astype(str).str.strip().str.upper() == stock_filter_tk]
        eq_count = int((dt_df["Asset Class"] == "Equity").sum()) if "Asset Class" in dt_df.columns else len(dt_df)
        rows.append({
            "Date": dt_k,
            "Total Stocks": round(float(len(dt_df)), 2),
            "Equity Stocks": round(float(eq_count), 2),
            "Total Weight (%)": round(float(dt_df["Weight (%)"].sum()), 2) if "Weight (%)" in dt_df.columns else 0.00,
            "Total Market Value": round(float(dt_df["Market Value"].sum()), 2) if "Market Value" in dt_df.columns else 0.00,
            "Top Stock": dt_df.nlargest(1, "Weight (%)").iloc[0]["Ticker"] if not dt_df.empty else "",
        })
    summary_df = pd.DataFrame(rows)
    chart_df = summary_df.sort_values("Date")

    fig_stocks = px.line(
        chart_df,
        x="Date",
        y=["Total Stocks", "Equity Stocks"],
        markers=True,
        title="Total Stocks vs Date Across Downloaded Files",
    )
    fig_stocks.update_traces(hovertemplate="%{y:,.2f}")
    fig_stocks.update_layout(xaxis_title="Date", yaxis_title="Number of Stocks", yaxis_tickformat=",.2f", height=420)
    st.plotly_chart(fig_stocks, use_container_width=True)

    st.dataframe(
        summary_df,
        use_container_width=True,
        hide_index=True,
        column_config=_build_number_column_config(summary_df),
    )

with tab_watchlist:
    st.subheader(f"🎯 Watchlist Cadangan Beli & Analisis Fundamental / Teknikal ({selected_date})")
    st.caption(
        "Menilai pegangan saham mengikut Stock Health, Tier Watchlist, Debt/Equity, ROE, P/E & PEG, Liquidity Ratios, "
        "Pemegang Saham Terbesar, Fail Form 4 SEC (OpenInsider), Saiz Pasaran, Status Split, Zon Harga Beli (Entry), "
        "dan Hutang/Tunai. "
        "Disertakan juga Average Volume, RVOL, ATR, Moving Averages, RSI, MACD serta Volume & VWAP (turut dikira dalam Stock Health)."
    )

    wl_ctrl1, wl_ctrl2, wl_ctrl3 = st.columns([2, 2, 1])
    with wl_ctrl1:
        wl_top_n = st.slider(
            "Bilangan Saham Teratas untuk Dianalisis",
            min_value=5,
            max_value=300,
            value=min(15, max(5, len(filtered))),
            step=5,
            key="wl_top_n_slider",
        )
    with wl_ctrl2:
        wl_custom_tickers = st.text_input(
            "Tambah Ticker Tambahan (asingkan dengan koma, cth: NVDA, MSFT, ORCL)",
            value="",
            key="wl_custom_tickers_input",
        )
    with wl_ctrl3:
        st.write("")
        st.write("")
        run_wl_btn = st.button("🔄 Jana / Kemaskini Watchlist", use_container_width=True, type="primary")

    # Compute share change % vs compare_date if available
    share_delta_map: dict[str, float] = {}
    if compare_date is not None and "Shares" in df_curr.columns and "Shares" in snapshots[compare_date].columns:
        df_prev_wl = snapshots[compare_date][["Ticker", "Shares"]].rename(columns={"Shares": "Shares_prev"})
        df_m_wl = pd.merge(df_curr[["Ticker", "Shares"]], df_prev_wl, on="Ticker", how="left")
        for _, rw in df_m_wl.iterrows():
            sp = rw.get("Shares_prev")
            sc = rw.get("Shares")
            if pd.notna(sp) and sp != 0 and pd.notna(sc):
                share_delta_map[str(rw["Ticker"]).strip().upper()] = (sc - sp) / sp * 100.0

    base_wl = filtered.sort_values("Weight (%)", ascending=False).head(int(wl_top_n)).copy()
    target_items: list[dict] = []
    seen_tks: set[str] = set()

    for _, r_wl in base_wl.iterrows():
        tk_item = str(r_wl.get("Ticker", "")).strip().upper()
        if tk_item and tk_item not in seen_tks:
            seen_tks.add(tk_item)
            target_items.append({
                "Ticker": tk_item,
                "Name": str(r_wl.get("Name", tk_item)),
                "Sector": str(r_wl.get("Sector", "-")),
                "Location": str(r_wl.get("Location", "-")),
                "Price": float(r_wl.get("Price", 0.0) or 0.0),
                "Weight": float(r_wl.get("Weight (%)", 0.0) or 0.0),
            })

    if wl_custom_tickers.strip():
        for raw_tk in wl_custom_tickers.split(","):
            c_tk = raw_tk.strip().upper()
            if c_tk and c_tk not in seen_tks:
                seen_tks.add(c_tk)
                match_curr = df_curr[df_curr["Ticker"].astype(str).str.upper() == c_tk]
                if not match_curr.empty:
                    r_m = match_curr.iloc[0]
                    target_items.append({
                        "Ticker": c_tk,
                        "Name": str(r_m.get("Name", c_tk)),
                        "Sector": str(r_m.get("Sector", "-")),
                        "Location": str(r_m.get("Location", "-")),
                        "Price": float(r_m.get("Price", 0.0) or 0.0),
                        "Weight": float(r_m.get("Weight (%)", 0.0) or 0.0),
                    })
                else:
                    target_items.append({
                        "Ticker": c_tk,
                        "Name": c_tk,
                        "Sector": "Custom Watchlist",
                        "Location": "-",
                        "Price": 0.0,
                        "Weight": 0.0,
                    })

    if stock_filter_tk:
        target_items = [x for x in target_items if x["Ticker"] == stock_filter_tk]
        if not target_items:
            match_sf = df_curr[df_curr["Ticker"].astype(str).str.strip().str.upper() == stock_filter_tk]
            r_sf = match_sf.iloc[0] if not match_sf.empty else None
            target_items.append({
                "Ticker": stock_filter_tk,
                "Name": str(r_sf.get("Name", stock_filter_tk)) if r_sf is not None else all_tk_names.get(stock_filter_tk, stock_filter_tk),
                "Sector": str(r_sf.get("Sector", "-")) if r_sf is not None else "-",
                "Location": str(r_sf.get("Location", "-")) if r_sf is not None else "-",
                "Price": float(r_sf.get("Price", 0.0) or 0.0) if r_sf is not None else 0.0,
                "Weight": float(r_sf.get("Weight (%)", 0.0) or 0.0) if r_sf is not None else 0.0,
            })

    if "watchlist_cache" not in st.session_state:
        st.session_state["watchlist_cache"] = {}
    wl_cache_key = f"v20|{selected_date}|{','.join([x['Ticker'] for x in target_items])}|{oi_use_chromium}"

    if run_wl_btn or wl_cache_key not in st.session_state["watchlist_cache"]:
        if run_wl_btn:
            fetch_watchlist_row_data.clear()
            fetch_cashflow_debt_metrics.clear()
            fetch_live_price.clear()
            fetch_premarket_data.clear()
        wl_rows = []
        wl_prog = st.progress(0.0)
        tot_wl = max(len(target_items), 1)
        for idx_w, item_w in enumerate(target_items):
            tk_w = item_w["Ticker"]
            wl_rows.append(
                fetch_watchlist_row_data(
                    ticker=tk_w,
                    name=item_w["Name"],
                    sector=item_w["Sector"],
                    location=item_w["Location"],
                    etf_price=item_w["Price"],
                    etf_weight=item_w["Weight"],
                    shares_delta_pct=share_delta_map.get(tk_w),
                    use_chromium_fallback=oi_use_chromium,
                )
            )
            wl_prog.progress((idx_w + 1) / tot_wl)
        wl_prog.empty()
        st.session_state["watchlist_cache"][wl_cache_key] = pd.DataFrame(wl_rows)

    wl_df = st.session_state["watchlist_cache"].get(wl_cache_key, pd.DataFrame())
    try:
        _ind_store = _popup_indicator_store()
        if not wl_df.empty and "Ticker" in wl_df.columns:
            for _i_s, _r_s in wl_df.iterrows():
                _ind_store[str(_r_s.get("Ticker", "")).strip().upper()] = {
                    f_n: str(_r_s.get(f_n, "")) for f_n, _sn in _POPUP_TBL_MAP
                }
    except Exception:
        pass

    if not wl_df.empty and "Stock Health" in wl_df.columns and "Tier Watchlist" in wl_df.columns:
        f_col1, f_col2, f_col3 = st.columns([2, 2, 2])
        with f_col1:
            all_tiers = sorted(wl_df["Tier Watchlist"].dropna().unique())
            sel_tiers = st.multiselect("Tapis Tier Watchlist", all_tiers, default=all_tiers, key="wl_tier_filter")
        with f_col2:
            all_health = sorted(wl_df["Stock Health"].dropna().unique())
            sel_health = st.multiselect("Tapis Stock Health", all_health, default=all_health, key="wl_health_filter")
        with f_col3:
            wl_search_txt = st.text_input("Cari Ticker / Syarikat / Catatan", "", key="wl_search_txt")

        wl_view = wl_df[
            wl_df["Tier Watchlist"].isin(sel_tiers) & wl_df["Stock Health"].isin(sel_health)
        ].copy()

        if wl_search_txt.strip():
            wl_view = wl_view[
                wl_view.apply(
                    lambda row: wl_search_txt.lower() in " ".join(row.astype(str)).lower(),
                    axis=1,
                )
            ]

        w_m1, w_m2, w_m3, w_m4 = st.columns(4)
        w_m1.metric("Tier 1A / 1B (Calon Utama)", f"{int(wl_df['Tier Watchlist'].str.contains('Tier 1', na=False).sum())}")
        w_m2.metric("Tier 2 (Sederhana)", f"{int(wl_df['Tier Watchlist'].str.contains('Tier 2', na=False).sum())}")
        w_m3.metric("✅ Stock Health Sihat", f"{int(wl_df['Stock Health'].str.contains('SIHAT', na=False).sum())}")
        w_m4.metric("❌ Pangkah / Lemah", f"{int(wl_df['Tier Watchlist'].str.contains('PANGKAH|Tier 3', na=False).sum())}")

        def _style_watchlist_df(df_to_style: pd.DataFrame):
            def _color_tier(val: str) -> str:
                s = str(val)
                if "Tier 1" in s:
                    return "background-color: #d9ead3; color: #134f5c; font-weight: bold;"
                if "Tier 2" in s:
                    return "background-color: #fff2cc; color: #7f6000; font-weight: bold;"
                if "Tier 3" in s:
                    return "background-color: #fce5cd; color: #b45f06;"
                if "PANGKAH" in s:
                    return "background-color: #f4cccc; color: #990000; font-weight: bold;"
                return ""

            def _color_health(val: str) -> str:
                s = str(val)
                if "SIHAT" in s:
                    return "background-color: #d9ead3; color: #274e13; font-weight: bold;"
                if "SEDERHANA" in s or "BERISIKO" in s:
                    return "background-color: #fff2cc; color: #7f6000; font-weight: bold;"
                if "LEMAH" in s or "BAHAYA" in s:
                    return "background-color: #f4cccc; color: #990000; font-weight: bold;"
                return ""

            def _color_pass_fail(val: str) -> str:
                s = str(val).strip()
                if s.startswith("✅"):
                    return "color: #274e13; font-weight: bold;"
                if s.startswith("❌"):
                    return "color: #990000; font-weight: bold;"
                if s.startswith("↔️"):
                    return "color: #e69138;"
                return ""

            def _color_insider(val: str) -> str:
                s = str(val)
                if "AKTIF" in s or "TIADA JUALAN" in s:
                    return "color: #274e13; font-weight: bold;"
                if "JUALAN UTAMA" in s or "FAIL FORM 4" in s or "UNLOCK" in s:
                    return "color: #990000; font-weight: bold;"
                return ""

            def _color_real_updt(val: str) -> str:
                s_v = str(val)
                if "status : fall" in s_v:
                    return "background-color: #f4cccc; color: #990000; font-weight: bold;"
                if "status : breakout" in s_v or "status : over support" in s_v:
                    return "background-color: #cfe2f3; color: #0b5394; font-weight: bold;"
                if "status : maintain" in s_v:
                    return "background-color: #d9ead3; color: #274e13; font-weight: bold;"
                return ""

            def _color_premkt(val: str) -> str:
                s_v = str(val).strip()
                if s_v.startswith("-"):
                    return "background-color: #f4cccc; color: #990000; font-weight: bold;"
                if s_v.startswith("+"):
                    return "background-color: #d9ead3; color: #274e13; font-weight: bold;"
                return ""

            styler = df_to_style.style
            if PREMKT_COL in df_to_style.columns:
                styler = styler.map(_color_premkt, subset=[PREMKT_COL])
            if REAL_UPDT_COL in df_to_style.columns:
                styler = styler.map(_color_real_updt, subset=[REAL_UPDT_COL])
            if "Stock Health" in df_to_style.columns:
                styler = styler.map(_color_health, subset=["Stock Health"])
            if "Tier Watchlist" in df_to_style.columns:
                styler = styler.map(_color_tier, subset=["Tier Watchlist"])
            for pf_col in [
                DE_ADJ_COL,
                "Return on Equity (ROE)",
                "Price-to-Earnings (P/E) & PEG",
                "Liquidity Ratios",
                "Average Volume",
                "Relative Volume (RVOL)",
                "ATR (14)",
                "Moving Averages (Trend & Crossover)",
                "RSI (14)",
                "MACD (12,26,9)",
                "Volume & VWAP (Institutional)",
            ]:
                if pf_col in df_to_style.columns:
                    styler = styler.map(_color_pass_fail, subset=[pf_col])
            if "Status & Kesihatan" in df_to_style.columns:
                styler = styler.map(_color_health, subset=["Status & Kesihatan"])
            if "Status Fail Form 4 SEC (Jualan Insider)" in df_to_style.columns:
                styler = styler.map(_color_insider, subset=["Status Fail Form 4 SEC (Jualan Insider)"])
            return styler

        wl_view = wl_view.drop(
            columns=["Tier Watchlist", "Nisbah Hutang (D/E)", "EV/EBIT", "Net Debt/EBITDAX (Adjusted)", "_calc_price"],
            errors="ignore",
        ).copy()
        _prio_cols = [c_p for c_p in WATCHLIST_INDICATOR_PRIORITY if c_p in wl_view.columns]
        if _prio_cols:
            _all_cols = list(wl_view.columns)
            _first_pos = min(_all_cols.index(c_p) for c_p in _prio_cols)
            _other_cols = [c_o for c_o in _all_cols if c_o not in _prio_cols]
            wl_view = wl_view[_other_cols[:_first_pos] + _prio_cols + _other_cols[_first_pos:]]
        iswd_ev_map = _compute_iswd_event_summary(
            snapshots, selected_date, {x_it["Ticker"]: x_it["Name"] for x_it in target_items}
        )
        iswd_event_cols = [
            ("ISWD New Stock", "new"),
            ("ISWD Increase (Buy)", "inc"),
            ("ISWD Decrease (Sell)", "dec"),
            ("ISWD Full Sell (Removed)", "sell"),
        ]
        iswd_pos = (
            list(wl_view.columns).index("OpenInsider Total") + 1
            if "OpenInsider Total" in wl_view.columns
            else len(wl_view.columns)
        )
        wl_tk_series = wl_view["Ticker"].astype(str).str.strip().str.upper()
        for off_c, (col_nm, key_nm) in enumerate(iswd_event_cols):
            wl_view.insert(
                iswd_pos + off_c,
                col_nm,
                wl_tk_series.map(lambda t_k, k_n=key_nm: _fmt_iswd_events(iswd_ev_map.get(t_k, {}).get(k_n, []))),
            )

        if SUGGESTED_BUY_COL in wl_view.columns:
            from concurrent.futures import ThreadPoolExecutor

            _live_tks = sorted({str(t_x).strip().upper() for t_x in wl_view["Ticker"].dropna()})
            with ThreadPoolExecutor(max_workers=8) as _ex:
                _live_map = dict(zip(_live_tks, _ex.map(fetch_live_price, _live_tks)))
            _calc_map = {}
            if "_calc_price" in wl_df.columns:
                _calc_map = dict(zip(wl_df["Ticker"].astype(str).str.strip().str.upper(), wl_df["_calc_price"]))
            _real_vals = [
                _build_real_update(
                    sb_v,
                    _live_map.get(str(tk_v).strip().upper()),
                    _calc_map.get(str(tk_v).strip().upper()),
                )
                for sb_v, tk_v in zip(wl_view[SUGGESTED_BUY_COL], wl_view["Ticker"])
            ]
            wl_view.insert(list(wl_view.columns).index(SUGGESTED_BUY_COL) + 1, REAL_UPDT_COL, _real_vals)

        if REAL_UPDT_COL in wl_view.columns:
            from concurrent.futures import ThreadPoolExecutor

            if st_autorefresh is not None:
                st_autorefresh(interval=PREMKT_REFRESH_SEC * 1000, key="premkt_autorefresh")
            _pm_slot = _premarket_slot()
            _pm_tks = sorted({str(t_x).strip().upper() for t_x in wl_view["Ticker"].dropna()})
            with ThreadPoolExecutor(max_workers=8) as _ex_pm:
                _pm_map = dict(zip(_pm_tks, _ex_pm.map(lambda t_k: fetch_premarket_data(t_k, _pm_slot), _pm_tks)))
            _pm_vals = [_build_premarket_cell(_pm_map.get(str(tk_v).strip().upper())) for tk_v in wl_view["Ticker"]]
            wl_view.insert(list(wl_view.columns).index(REAL_UPDT_COL) + 1, PREMKT_COL, _pm_vals)
            st.caption(
                "Pre-mrkt: % = (PreM − CP) / CP. CP = harga semasa / penutup biasa terakhir, PreM = harga pre-market hari ini "
                "(US 04:00–09:30 ET). Dikemas kini setiap 30 minit bermula sebaik data pre-market ada"
                + ("." if st_autorefresh is not None else " (auto-refresh perlu `streamlit-autorefresh`; tanpanya data dikemas kini pada setiap interaksi / refresh halaman).")
            )

        if "Nama Syarikat" in wl_view.columns and "Ticker" in wl_view.columns:
            from urllib.parse import unquote_plus as _unq_plus

            _sb_src = wl_view[SUGGESTED_BUY_COL] if SUGGESTED_BUY_COL in wl_view.columns else [""] * len(wl_view)
            _chart_links: list[str] = []
            for _nm_v, _tk_v, _sb_v in zip(wl_view["Nama Syarikat"], wl_view["Ticker"], _sb_src):
                _tk_c = str(_tk_v or "").strip().upper()
                _nm_s = str(_nm_v or "")
                _lbl = _unq_plus(_nm_s.split("#", 1)[1]) if "#" in _nm_s else _tk_c
                _qs = f"?iswd_tk={quote_plus(_tk_c)}&iswd_nm={quote_plus(_lbl)}"
                _mm = _SUGGESTED_BUY_RE.search(str(_sb_v or ""))
                if _mm:
                    _qs += (
                        f"&iswd_buy={_mm.group(1).replace(',', '')}&iswd_lo={_mm.group(3).replace(',', '')}"
                        f"&iswd_hi={_mm.group(4).replace(',', '')}&iswd_sl={_mm.group(5).replace(',', '')}"
                    )
                _chart_links.append(f"{INVESTING_CHART_URL}{_qs}#{quote_plus(_lbl)}")
            wl_view["Nama Syarikat"] = _chart_links

        wl_col_config = _build_number_column_config(wl_view)
        if "Nama Syarikat" in wl_view.columns:
            wl_col_config["Nama Syarikat"] = st.column_config.LinkColumn(
                "Nama Syarikat",
                display_text=r"#(.+)$",
            )
        for spark_col in ["daily", "week", "month", "year", "5y"]:
            if spark_col in wl_view.columns:
                wl_col_config[spark_col] = st.column_config.ImageColumn(
                    spark_col,
                    width="small",
                )

        for oi_cnt_col in ["OpenInsider Buy", "OpenInsider Sell", "OpenInsider Change", "OpenInsider Others", "OpenInsider Total"]:
            if oi_cnt_col in wl_view.columns:
                wl_col_config[oi_cnt_col] = st.column_config.NumberColumn(oi_cnt_col, format="%d")
        st.caption(
            "OpenInsider columns count the latest 100 insider filings (US SEC Form 4): Buy = purchase, Sell = sale, "
            "Change = option exercise / grant / tax / gift etc., Others = the rest. "
            f"ISWD columns show how many times and on which dates the holding changed, up to {selected_date}."
        )
        st.caption(
            f"🧾 {DE_ADJ_COL}: first value = Debt/Equity (OK if ≤ {DE_MAX_OK:.1f}x), second value = Adjusted Net Debt / EBITDA "
            f"(OK if ≤ {ADJ_DEBT_EBITDA_MAX_OK:.1f}x; net cash / negative also OK). "
            "✅ green = both OK, ❌ red = both not OK, ↔️ orange = mixed (✅/❌ shown beside each value)."
        )
        wl_view = _apply_column_filters(
            wl_view,
            key_prefix="wl_tbl",
            skip_cols=("Nama Syarikat", "daily", "week", "month", "year", "5y"),
        )
        watched_set: set[str] = set(st.session_state.get("watchlist_checked", set()))
        wl_view = wl_view.copy()
        wl_view.insert(0, WATCH_COL, wl_view["Ticker"].astype(str).str.strip().str.upper().isin(watched_set))
        wl_col_config[WATCH_COL] = st.column_config.CheckboxColumn(
            WATCH_COL,
            help="Tick to keep this stock in your watchlist. It stays ticked after refresh until you untick it.",
            default=False,
            width="small",
        )
        st.caption(f"⭐ {len(watched_set)} saham ditanda dalam Watchlist Saya (kekal sehingga anda buang tanda).")

        wl_disabled_cols = [c_w for c_w in wl_view.columns if c_w != WATCH_COL]
        wl_editor_key = "wl_editor_" + hashlib.md5(",".join(wl_view["Ticker"].astype(str)).encode("utf-8")).hexdigest()
        wl_edited = None
        try:
            wl_edited = st.data_editor(
                _style_watchlist_df(wl_view),
                use_container_width=True,
                hide_index=True,
                height=620,
                column_config=wl_col_config,
                disabled=wl_disabled_cols,
                key=wl_editor_key,
            )
        except Exception:
            try:
                wl_edited = st.data_editor(
                    wl_view,
                    use_container_width=True,
                    hide_index=True,
                    height=620,
                    column_config=wl_col_config,
                    disabled=wl_disabled_cols,
                    key=wl_editor_key + "_plain",
                )
            except Exception:
                st.dataframe(
                    _style_watchlist_df(wl_view),
                    use_container_width=True,
                    hide_index=True,
                    height=620,
                    column_config=wl_col_config,
                )

        if wl_edited is not None and hasattr(wl_edited, "data") and not hasattr(wl_edited, "columns"):
            wl_edited = wl_edited.data
        _qr_unticked: set[str] = set()
        if wl_edited is not None and hasattr(wl_edited, "columns") and WATCH_COL in wl_edited.columns:
            watch_changed = False
            flags_w = dict(
                zip(
                    wl_edited["Ticker"].astype(str).str.strip().str.upper(),
                    wl_edited[WATCH_COL].fillna(False).astype(bool),
                )
            )
            for tk_flag, is_on in flags_w.items():
                if is_on and tk_flag not in watched_set:
                    watched_set.add(tk_flag)
                    watch_changed = True
                elif (not is_on) and tk_flag in watched_set:
                    watched_set.discard(tk_flag)
                    watch_changed = True
            _qr_unticked = {tk_u for tk_u, on_u in flags_w.items() if not on_u}
            if watch_changed:
                st.session_state["watchlist_checked"] = watched_set
                _save_watchlist_checked(watched_set)
                # re-run right away so the Quick Ranking (and the ⭐ count) match the new ticks immediately
                st.rerun()

        # ---- Chart links: open Investing.com live charts in a full-screen sized window
        try:
            import streamlit.components.v1 as _cmp_fs

            _cmp_fs.html(
                """
<script>
(function () {
  var URL_PREFIX = "https://www.investing.com/charts/live-charts";
  // This function is evaluated INSIDE the parent (Streamlit) window, so it stays alive
  // even after this iframe is destroyed on a rerun.
  var installer = function () {
    var P = window;
    var URL_PREFIX = "https://www.investing.com/charts/live-charts";
    var orig = P.__iswdOrigOpen || P.__origOpen || P.open.bind(P);
    P.__iswdOrigOpen = orig;
    P.__iswdOpenFull = function (url) {
      var w = (P.screen && P.screen.availWidth) || 1920;
      var h = (P.screen && P.screen.availHeight) || 1080;
      var feat = "popup=yes,left=0,top=0,width=" + w + ",height=" + h + ",resizable=yes,scrollbars=yes";
      var win = null;
      try { win = orig(url, "iswd_chart_window", feat); } catch (e) {}
      if (!win) { try { win = orig(url, "_blank"); } catch (e2) {} }
      try { if (win) { win.moveTo(0, 0); win.resizeTo(w, h); win.focus(); } } catch (e3) {}
      return win;
    };
    P.open = function (url) {
      if (url && String(url).indexOf(URL_PREFIX) === 0) {
        var target = String(url);
        try {
          var u = new URL(target);
          var tkr = u.searchParams.get("iswd_tk");
          if (tkr) {
            var q = new URLSearchParams();
            q.set("iswd_chart", tkr);
            ["nm", "buy", "lo", "hi", "sl"].forEach(function (k) {
              var v = u.searchParams.get("iswd_" + k);
              if (v) { q.set("iswd_" + k, v); }
            });
            q.set("iswd_h", String(Math.max(500, Math.floor(((P.screen && P.screen.availHeight) || 1000) - 150))));
            // open the app's own chart page (same app, new window at full screen size)
            target = P.location.href.split("#")[0].split("?")[0] + "?" + q.toString();
          }
        } catch (e) {}
        return P.__iswdOpenFull(target);
      }
      return orig.apply(P, arguments);
    };
    P.__iswdChartPatched = true;
  };
  try {
    window.parent.eval("(" + installer.toString() + ")();");
  } catch (e) {}
  window.__iswdOpenFull = function (url) {
    try {
      if (window.parent.__iswdOpenFull) { return window.parent.__iswdOpenFull(url); }
    } catch (e) {}
    return window.open(url, "_blank");
  };
})();
</script>
<button onclick="window.__iswdOpenFull('https://www.investing.com/charts/live-charts')"
  style="padding:6px 14px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#e2e8f0;cursor:pointer;font:600 13px Arial;">
  🖥️ Open Investing.com Chart (Full Window)
</button>
<span style="color:#94a3b8;font:12px Arial;margin-left:10px;">Selepas chart dibuka, tekan <b>Alt+Enter</b> untuk fullscreen penuh.</span>
""",
                height=48,
            )
        except Exception:
            st.markdown(f"[🖥️ Open Investing.com Chart]({INVESTING_CHART_URL})")

        # ---- Quick Ranking Across All ⭐ Charts You Checked
        st.markdown("**🏆 Quick Ranking Across All ⭐ Charts You Checked**")
        try:
            _qr_df = _build_watch_ranking(wl_df, set(watched_set) - _qr_unticked)
            if _qr_df.empty:
                st.info("Tick ⭐ Watch on one or more stocks in the table above to see the Quick Ranking.")
            else:
                _qr_cfg = {
                    "Rank": st.column_config.NumberColumn("Rank", format="%d", width="small"),
                    "Company": st.column_config.LinkColumn("Company", display_text=r"#(.+)$"),
                    "Score": st.column_config.NumberColumn("Score", format="%.1f", width="small"),
                    "Preferred": st.column_config.TextColumn("Preferred (Short Swing | Long Trade | Short & Long)", width="medium"),
                    "Reason": st.column_config.TextColumn("Reason", width="large"),
                    "Why Up / Down (News & Catalysts)": st.column_config.TextColumn("Why Up / Down (News & Catalysts)", width="large"),
                }
                try:
                    st.dataframe(_qr_df, use_container_width=True, hide_index=True, column_config=_qr_cfg)
                except Exception:
                    st.dataframe(_qr_df, use_container_width=True, hide_index=True)
                st.caption(
                    "Ranking uses each ticked stock's own table/chart data: trend (MA50/MA200 + crossover), distance to the "
                    "suggested buy zone, ATR %, RSI, MACD, RVOL, VWAP, tier, and D/E, Adj. Debt/EBITDA, ROE, P/E and liquidity. "
                    "Higher score = cleaner setup right now. The Why Up / Down column shows the 1D / 5D price move plus the most "
                    "important recent Yahoo Finance headline (earnings, analyst, legal, M&A, etc.); a headline is the latest likely "
                    "catalyst, not a proven cause. It is a screening aid, not financial advice."
                )
        except Exception as _e_qr:
            st.warning(f"Quick Ranking could not be built: {_e_qr}")

        # ---- My Holdings dashboard (sits above "Suggest Price to Enter Level")
        try:
            from urllib.parse import unquote_plus as _unq_h

            _hold_names: dict[str, str] = {}
            if "Nama Syarikat" in wl_df.columns and "Ticker" in wl_df.columns:
                for _nm_h, _tk_h in zip(wl_df["Nama Syarikat"], wl_df["Ticker"]):
                    _s_h = str(_nm_h or "")
                    if "#" in _s_h:
                        _hold_names[str(_tk_h or "").strip().upper()] = _unq_h(_s_h.split("#", 1)[1])
            _hold_syms = sorted({str(t_h).strip().upper() for t_h in wl_df["Ticker"].dropna()}) if "Ticker" in wl_df.columns else []
            _hold_sb: dict[str, str] = {}
            if SUGGESTED_BUY_COL in wl_df.columns and "Ticker" in wl_df.columns:
                _hold_sb = {
                    str(t_sb).strip().upper(): str(c_sb)
                    for t_sb, c_sb in zip(wl_df["Ticker"], wl_df[SUGGESTED_BUY_COL])
                }
            _render_holdings_dashboard(_hold_names, _hold_syms, _hold_sb)
        except Exception as _e_hold:
            st.warning(f"Holdings dashboard could not be shown: {_e_hold}")

        with st.expander("💾 Backup / Restore Watchlist Saya"):
            st.download_button(
                "⬇️ Muat Turun Watchlist (.json)",
                data=json.dumps(sorted(watched_set)),
                file_name="watchlist_checked.json",
                mime="application/json",
                key="wl_download_btn",
            )
            wl_upload = st.file_uploader("Muat Naik Watchlist (.json)", type=["json"], key="wl_upload_file")
            if wl_upload is not None:
                wl_up_id = str(getattr(wl_upload, "file_id", wl_upload.name))
                if st.session_state.get("wl_upload_done") != wl_up_id:
                    try:
                        loaded_w = json.loads(wl_upload.getvalue().decode("utf-8"))
                        watched_set |= {str(x).strip().upper() for x in loaded_w if str(x).strip()}
                        st.session_state["watchlist_checked"] = watched_set
                        _save_watchlist_checked(watched_set)
                        st.session_state["wl_upload_done"] = wl_up_id
                        st.rerun()
                    except Exception as exc_w:
                        st.error(f"Could not read watchlist file: {exc_w}")

            st.divider()
            st.markdown("**Full backup: ticks + holdings + capital**")
            _gh_show_status()
            st.download_button(
                "⬇️ Muat Turun Semua (.json)",
                data=json.dumps(
                    {"watchlist": sorted(watched_set), "holdings": _load_holdings(), "capital": _load_hold_capital()},
                    ensure_ascii=False, indent=1,
                ),
                file_name=f"iswd_backup_{time.strftime('%Y%m%d')}.json",
                mime="application/json",
                key="full_download_btn",
            )
            if st.button("☁️ Save to GitHub now", key="gh_save_now"):
                _save_watchlist_checked(watched_set)
                _save_holdings(_load_holdings())
                _save_hold_capital(_load_hold_capital())
                st.rerun()
            full_upload = st.file_uploader(
                "Restore full backup (.json) — replaces holdings and capital, adds ticks",
                type=["json"], key="full_upload_file",
            )
            if full_upload is not None:
                full_id = str(getattr(full_upload, "file_id", full_upload.name))
                if st.session_state.get("full_upload_done") != full_id:
                    try:
                        data_f = json.loads(full_upload.getvalue().decode("utf-8"))
                        ticks_f = {str(x).strip().upper() for x in data_f["watchlist"] if str(x).strip()}
                        txs_f, cap_f = list(data_f["holdings"]), float(data_f["capital"])
                        watched_set |= ticks_f
                        st.session_state["watchlist_checked"] = watched_set
                        _save_watchlist_checked(watched_set)
                        _save_holdings(txs_f)
                        _save_hold_capital(cap_f)
                        st.session_state.pop("hold_capital", None)
                        st.session_state.pop("hold_capital_txt", None)
                        st.session_state["full_upload_done"] = full_id
                        st.rerun()
                    except Exception as exc_f:
                        st.error(f"Could not read backup file: {exc_f}")

with tab2:
    st.subheader(f"Each Stock Increase / Decrease (Buy / Sell): {selected_date}" + (f" vs {compare_date}" if compare_date else ""))
    if compare_date is None:
        st.info("Need at least two downloaded date files to compare per-stock increases/decreases (purchases/sells).")
    else:
        df_prev = snapshots[compare_date].copy()
        cols = [c for c in ["Ticker", "Name", "Sector", "Weight (%)", "Shares", "Price", "Market Value"] if c in df_curr.columns]
        p_cols = [c for c in ["Ticker", "Name", "Sector", "Weight (%)", "Shares", "Price", "Market Value"] if c in df_prev.columns]

        merged = pd.merge(df_curr[cols], df_prev[p_cols], on="Ticker", how="outer", suffixes=("_curr", "_prev"))
        merged["Name_display"] = merged["Name_curr"].fillna(merged["Name_prev"])
        merged["Sector_display"] = merged["Sector_curr"].fillna(merged["Sector_prev"])
        merged["Shares Change"] = (merged["Shares_curr"].fillna(0.0) - merged["Shares_prev"].fillna(0.0)).round(2)
        merged["Shares Change (%)"] = merged.apply(
            lambda r: round(((r["Shares_curr"] - r["Shares_prev"]) / r["Shares_prev"] * 100.0), 2)
            if pd.notna(r.get("Shares_prev")) and r.get("Shares_prev", 0.0) != 0 and pd.notna(r.get("Shares_curr"))
            else None,
            axis=1,
        )
        merged["Weight Diff (%)"] = (merged["Weight (%)_curr"].fillna(0.0) - merged["Weight (%)_prev"].fillna(0.0)).round(2)
        if "Market Value_curr" in merged.columns and "Market Value_prev" in merged.columns:
            merged["Market Value Change"] = (merged["Market Value_curr"].fillna(0.0) - merged["Market Value_prev"].fillna(0.0)).round(2)

        merged["Action (Purchase / Sell)"] = merged.apply(_classify_trade_action, axis=1)
        if stock_filter_tk:
            merged = merged[merged["Ticker"].astype(str).str.strip().str.upper() == stock_filter_tk].copy()

        action_filter = st.multiselect(
            "Filter by Action",
            ["🟢 New Buy", "📈 Increase (Buy)", "📉 Decrease (Sell)", "🔴 Full Sell (Removed)", "➖ Unchanged"],
            default=["🟢 New Buy", "📈 Increase (Buy)", "📉 Decrease (Sell)", "🔴 Full Sell (Removed)"],
        )
        stock_search = st.text_input("Search Stock Ticker or Name in Changes", "")

        view_changes = merged[merged["Action (Purchase / Sell)"].isin(action_filter)].copy()
        if stock_search:
            view_changes = view_changes[
                view_changes["Ticker"].astype(str).str.contains(stock_search, case=False, na=False)
                | view_changes["Name_display"].astype(str).str.contains(stock_search, case=False, na=False)
            ]

        inc_count = int((merged["Action (Purchase / Sell)"] == "📈 Increase (Buy)").sum())
        dec_count = int((merged["Action (Purchase / Sell)"] == "📉 Decrease (Sell)").sum())
        new_count = int((merged["Action (Purchase / Sell)"] == "🟢 New Buy").sum())
        rem_count = int((merged["Action (Purchase / Sell)"] == "🔴 Full Sell (Removed)").sum())

        s1, s2, s3, s4 = st.columns(4)
        s1.metric("📈 Increase (Buy)", f"{float(inc_count):,.2f}")
        s2.metric("📉 Decrease (Sell)", f"{float(dec_count):,.2f}")
        s3.metric("🟢 New Buy", f"{float(new_count):,.2f}")
        s4.metric("🔴 Full Sell", f"{float(rem_count):,.2f}")

        show_cols = [
            "Ticker",
            "Name_display",
            "Sector_display",
            "Action (Purchase / Sell)",
            "Shares_prev",
            "Shares_curr",
            "Shares Change",
            "Shares Change (%)",
            "Weight (%)_prev",
            "Weight (%)_curr",
            "Weight Diff (%)",
        ]
        if "Market Value Change" in view_changes.columns:
            show_cols.append("Market Value Change")
        show_cols = [c for c in show_cols if c in view_changes.columns]

        # ---- Per-date table: one Shares column per snapshot date, plus separate Δ value and Δ % columns
        # ---- between every two consecutive dates, plus an in-cell graph of the movement.
        st.markdown("**📆 Shares on Every Snapshot Date — change & % between each date + movement graph**")
        _t2_all_dates = [d_t for d_t in sorted(snapshots.keys()) if d_t <= selected_date]
        _t2_shown = st.multiselect(
            "Dates to show (every date that has data)",
            _t2_all_dates,
            default=_t2_all_dates,
            key="tab2_dates_cols",
        )
        _t2_shown = sorted(_t2_shown)

        def _t2_shares_by_date(df_s: pd.DataFrame, d_s: str) -> pd.DataFrame:
            if df_s is None or df_s.empty or "Ticker" not in df_s.columns or "Shares" not in df_s.columns:
                return pd.DataFrame(columns=["Ticker", "Name", "Sector", d_s])
            tmp_s = pd.DataFrame({
                "Ticker": df_s["Ticker"].astype(str).str.strip().str.upper().values,
                "Name": (df_s["Name"].astype(str).str.strip().values if "Name" in df_s.columns else ""),
                "Sector": (df_s["Sector"].astype(str).values if "Sector" in df_s.columns else "-"),
                "Shares": pd.to_numeric(df_s["Shares"], errors="coerce").values,
            })
            tmp_s = tmp_s[tmp_s["Ticker"] != ""]
            grp_s = tmp_s.groupby(["Ticker", "Name"], as_index=False).agg(Sector=("Sector", "first"), Shares=("Shares", "sum"))
            return grp_s.rename(columns={"Shares": d_s})

        _t2_need_dates = sorted(set(_t2_all_dates) | {str(compare_date)})
        wide_t2 = None
        for d_t in _t2_need_dates:
            part_t = _t2_shares_by_date(snapshots.get(d_t), d_t)
            if wide_t2 is None:
                wide_t2 = part_t
            else:
                wide_t2 = pd.merge(wide_t2, part_t, on=["Ticker", "Name"], how="outer", suffixes=("", "_dup"))
                if "Sector_dup" in wide_t2.columns:
                    wide_t2["Sector"] = wide_t2["Sector"].fillna(wide_t2["Sector_dup"])
                    wide_t2 = wide_t2.drop(columns=["Sector_dup"])

        if wide_t2 is None or wide_t2.empty:
            st.info("No share data available for the per-date table.")
        else:
            wide_t2 = wide_t2.copy()
            if stock_filter_tk:
                wide_t2 = wide_t2[wide_t2["Ticker"] == stock_filter_tk]

            # Action = selected date vs compare date (same logic as the summary cards above)
            sp_t = wide_t2[str(compare_date)] if str(compare_date) in wide_t2.columns else pd.Series(float("nan"), index=wide_t2.index)
            sc_t = wide_t2[str(selected_date)] if str(selected_date) in wide_t2.columns else pd.Series(float("nan"), index=wide_t2.index)
            both_t = sp_t.notna() & sc_t.notna()
            act_t = pd.Series("➖ Unchanged", index=wide_t2.index)
            act_t[sp_t.isna() & sc_t.notna()] = "🟢 New Buy"
            act_t[sp_t.notna() & sc_t.isna()] = "🔴 Full Sell (Removed)"
            act_t[both_t & (sc_t > sp_t)] = "📈 Increase (Buy)"
            act_t[both_t & (sc_t < sp_t)] = "📉 Decrease (Sell)"
            wide_t2["Action (Purchase / Sell)"] = act_t
            wide_t2["_abs_chg"] = (sc_t.fillna(0.0) - sp_t.fillna(0.0)).abs()

            wide_t2 = wide_t2[wide_t2["Action (Purchase / Sell)"].isin(action_filter)]
            if stock_search:
                wide_t2 = wide_t2[
                    wide_t2["Ticker"].astype(str).str.contains(stock_search, case=False, na=False)
                    | wide_t2["Name"].astype(str).str.contains(stock_search, case=False, na=False)
                ]
            wide_t2 = wide_t2.sort_values("_abs_chg", ascending=False)

            if wide_t2.empty or not _t2_shown:
                st.info("No rows match the selected filters / dates.")
            else:
                changes_table = pd.DataFrame({
                    "Ticker": wide_t2["Ticker"].values,
                    "Name": wide_t2["Name"].values,
                    "Sector": wide_t2["Sector"].values,
                    "Action (Purchase / Sell)": wide_t2["Action (Purchase / Sell)"].values,
                })
                # In-cell graph: shares movement across the shown dates (not held = 0)
                _spark_vals = (
                    wide_t2[[d_t for d_t in _t2_shown]].fillna(0.0).astype(float).values.tolist()
                    if all(d_t in wide_t2.columns for d_t in _t2_shown)
                    else [[] for _ in range(len(wide_t2))]
                )
                changes_table["Movement Graph (Shares)"] = _spark_vals

                prev_d_t = None
                for d_t in _t2_shown:
                    cur_ser = wide_t2[d_t].astype(float)
                    changes_table[f"Shares ({d_t})"] = cur_ser.values
                    if prev_d_t is not None:
                        prv_ser = wide_t2[prev_d_t].astype(float)
                        delta_ser = (cur_ser.fillna(0.0) - prv_ser.fillna(0.0)).where(cur_ser.notna() | prv_ser.notna())
                        pct_ser = (delta_ser / prv_ser * 100.0).where(prv_ser > 0)
                        changes_table[f"Δ Shares ({prev_d_t} → {d_t})"] = delta_ser.round(2).values
                        changes_table[f"Δ % ({prev_d_t} → {d_t})"] = pct_ser.round(2).values
                    prev_d_t = d_t

                # Same table, drawn as HTML so the Movement Graph hover can show: share value + date (yy-mm-dd, yellow)
                import streamlit.components.v1 as _cmp_mg

                def _t2_short_date(d_x) -> str:
                    try:
                        dt_x = pd.to_datetime(str(d_x), errors="coerce")
                        if pd.notna(dt_x):
                            return dt_x.strftime("%y-%m-%d")
                    except Exception:
                        pass
                    return str(d_x)

                try:
                    _mg_theme = "light" if str(st.context.theme.type).lower() == "light" else "dark"
                except Exception:
                    _mg_theme = "dark"
                _mg_cols = list(changes_table.columns)
                _mg_pct_cols = [c_n for c_n in _mg_cols if str(c_n).startswith("Δ %")]
                _mg_rows = []
                for _i_r in range(len(changes_table)):
                    _row_r = []
                    for c_n in _mg_cols:
                        v_c = changes_table[c_n].iloc[_i_r]
                        if c_n == "Movement Graph (Shares)":
                            _row_r.append([float(x_v) for x_v in (v_c or [])])
                        elif isinstance(v_c, (int, float)) and not isinstance(v_c, bool):
                            _row_r.append(None if pd.isna(v_c) else float(v_c))
                        else:
                            _row_r.append(None if (v_c is None or (not isinstance(v_c, str) and pd.isna(v_c))) else str(v_c))
                    _mg_rows.append(_row_r)
                _mg_payload = {
                    "cols": [str(c_n) for c_n in _mg_cols],
                    "pct": [str(c_n) for c_n in _mg_pct_cols],
                    "graph": "Movement Graph (Shares)",
                    "dates": [_t2_short_date(d_t) for d_t in _t2_shown],
                    "rows": _mg_rows,
                }
                _mg_json = json.dumps(_mg_payload, ensure_ascii=False).replace("</", "<\\/")
                _mg_html = """
<style>
  @import url('https://fonts.googleapis.com/css2?family=Source+Sans+3:wght@400;600&display=swap');
  :root{color-scheme:dark;--bg:#0e1117;--hd:#262730;--tx:#fafafa;--mut:#808495;--ln:rgba(250,250,250,.12);--bd:rgba(250,250,250,.2)}
  html.light{color-scheme:light;--bg:#ffffff;--hd:#f0f2f6;--tx:#31333f;--mut:#9a9da8;--ln:rgba(49,51,63,.12);--bd:rgba(49,51,63,.2)}
  html,body{margin:0;background:transparent;color:var(--tx);font-family:"Source Sans 3","Source Sans Pro","Source Sans",Arial,sans-serif;font-size:14px}
  .wrap{height:448px;overflow:auto;background:var(--bg);border:1px solid var(--bd);border-radius:8px;box-sizing:border-box}
  table{border-collapse:separate;border-spacing:0;min-width:100%}
  th{position:sticky;top:0;background:var(--hd);text-align:left;height:35px;padding:0 8px;font-weight:600;border-bottom:1px solid var(--ln);border-right:1px solid var(--ln);white-space:nowrap;cursor:pointer;z-index:3;user-select:none}
  td{height:34px;padding:0 8px;border-bottom:1px solid var(--ln);border-right:1px solid var(--ln);white-space:nowrap;vertical-align:middle}
  td.num,th.num{text-align:right}
  td.none{color:var(--mut)}
  td.gtd{width:200px;min-width:200px;padding:0 6px}
  .gcell{position:relative;width:100%;height:26px}
  .gcell svg{display:block;width:100%;height:26px;cursor:crosshair}
  .tip{position:absolute;left:4px;top:-6px;display:none;pointer-events:none;line-height:1.15;background:rgba(43,31,34,.96);border:1px solid #d6334d;border-radius:3px;padding:2px 6px;z-index:5}
  .tip .v{color:#fff;font-size:12px;font-weight:600}
  .tip .d{color:#ffd400;font-size:10px}
</style>
<script>document.documentElement.className = "__THEME__";</script>
<div class="wrap"><table id="tb"><thead><tr></tr></thead><tbody></tbody></table></div>
<script>
const P = __DATA__;
const NS = "http://www.w3.org/2000/svg";
const W = 200, Hh = 26, PAD = 3;
const GI = P.cols.indexOf(P.graph);
const fmtN = v => v.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const fmtV = v => (Math.abs(v - Math.round(v)) < 1e-9 ? String(Math.round(v)) : v.toFixed(2));
let sortCol = -1, sortAsc = true;
const isNumCol = c => P.rows.some(r => typeof r[c] === "number") && c !== GI;
const numCols = P.cols.map((_, c) => isNumCol(c));

const headTr = document.querySelector("#tb thead tr");
P.cols.forEach((name, c) => {
  const th = document.createElement("th");
  th.textContent = name; if (numCols[c]) th.className = "num";
  th.addEventListener("click", () => { if (c === GI) return; sortAsc = (sortCol === c) ? !sortAsc : true; sortCol = c; render(); });
  headTr.appendChild(th);
});

function graphCell(v) {
  const cell = document.createElement("div"); cell.className = "gcell";
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 " + W + " " + Hh); svg.setAttribute("preserveAspectRatio", "none");
  const n = v.length;
  if (n === 0) { cell.appendChild(svg); return cell; }
  const mn = Math.min(...v), mx = Math.max(...v), rg = (mx - mn) || 1;
  const xs = v.map((_, i) => n === 1 ? W / 2 : PAD + i * (W - 2 * PAD) / (n - 1));
  const ys = v.map(x => (mx === mn) ? Hh / 2 : (Hh - PAD) - (x - mn) / rg * (Hh - 2 * PAD));
  const line = document.createElementNS(NS, "polyline");
  line.setAttribute("points", xs.map((x, i) => x.toFixed(1) + "," + ys[i].toFixed(1)).join(" "));
  line.setAttribute("fill", "none"); line.setAttribute("stroke", "#ff4b5c"); line.setAttribute("stroke-width", "1.6"); line.setAttribute("vector-effect", "non-scaling-stroke");
  svg.appendChild(line);
  const vl = document.createElementNS(NS, "line");
  vl.setAttribute("y1", 0); vl.setAttribute("y2", Hh); vl.setAttribute("stroke", "#888"); vl.setAttribute("vector-effect", "non-scaling-stroke"); vl.style.display = "none";
  svg.appendChild(vl);
  const tip = document.createElement("div"); tip.className = "tip";
  const tv = document.createElement("div"); tv.className = "v";
  const td_ = document.createElement("div"); td_.className = "d";
  tip.appendChild(tv); tip.appendChild(td_);
  svg.addEventListener("mousemove", e => {
    const box = svg.getBoundingClientRect(); const mx_ = (e.clientX - box.left) / box.width * W;
    let k = 0, best = 1e9;
    xs.forEach((x, i) => { const d = Math.abs(x - mx_); if (d < best) { best = d; k = i; } });
    vl.setAttribute("x1", xs[k]); vl.setAttribute("x2", xs[k]); vl.style.display = "";
    tv.textContent = fmtV(v[k]); td_.textContent = P.dates[k];
    tip.style.display = "block";
    tip.style.left = (xs[k] > W / 2 ? 4 : box.width - 62) + "px";
  });
  svg.addEventListener("mouseleave", () => { vl.style.display = "none"; tip.style.display = "none"; });
  cell.appendChild(svg); cell.appendChild(tip);
  return cell;
}

function render() {
  let idx = P.rows.map((_, i) => i);
  if (sortCol >= 0) {
    idx.sort((a, b) => {
      const x = P.rows[a][sortCol], y = P.rows[b][sortCol];
      if (x === null && y === null) return 0;
      if (x === null) return 1; if (y === null) return -1;
      const r = (typeof x === "number" && typeof y === "number") ? x - y : String(x).localeCompare(String(y));
      return sortAsc ? r : -r;
    });
  }
  const tb = document.querySelector("#tb tbody"); tb.innerHTML = "";
  idx.forEach(i => {
    const r = P.rows[i]; const tr = document.createElement("tr");
    P.cols.forEach((name, c) => {
      const td = document.createElement("td"); const v = r[c];
      if (c === GI) { td.className = "gtd"; td.appendChild(graphCell(v)); }
      else if (numCols[c]) {
        td.className = "num";
        if (v === null) { td.textContent = "None"; td.className = "num none"; }
        else td.textContent = fmtN(v) + (P.pct.indexOf(name) >= 0 ? "%" : "");
      } else { td.textContent = v === null ? "" : v; }
      tr.appendChild(td);
    });
    tb.appendChild(tr);
  });
}
render();
</script>
""".replace("__DATA__", _mg_json).replace("__THEME__", _mg_theme)
                _cmp_mg.html(_mg_html, height=460, scrolling=False)
                st.caption(
                    "Blank Shares = stock not held on that date. Δ Shares / Δ % compare each date with the snapshot date "
                    "just before it (Δ % is blank when the earlier date held none). The graph plots shares across the dates shown."
                )

        st.divider()
        st.subheader("📅 Buy / Sell Events in Date Range (From → To)")
        st.caption(
            "Pick the date range to analyse. Every downloaded snapshot date in between is compared with the snapshot "
            "before it, so you can see each New Buy, Increase, Decrease and Full Sell inside the range."
        )
        dates_asc = sorted(snapshots.keys())
        rg_from_col, rg_to_col = st.columns(2)
        with rg_from_col:
            range_from = st.selectbox(
                "From Date",
                dates_asc,
                index=dates_asc.index(compare_date) if compare_date in dates_asc else 0,
            )
        with rg_to_col:
            range_to = st.selectbox(
                "To Date",
                dates_asc,
                index=dates_asc.index(selected_date) if selected_date in dates_asc else len(dates_asc) - 1,
            )
        if range_from > range_to:
            range_from, range_to = range_to, range_from
            st.warning("From Date was later than To Date, so the two dates were swapped.")

        range_dates = [d for d in dates_asc if range_from <= d <= range_to]
        range_action_order = ["🟢 New Buy", "📈 Increase (Buy)", "📉 Decrease (Sell)", "🔴 Full Sell (Removed)"]

        def _slim_snapshot(df_s: pd.DataFrame, side: str) -> pd.DataFrame:
            if df_s is None or df_s.empty or "Ticker" not in df_s.columns:
                return pd.DataFrame(columns=["Ticker", f"Name_{side}", f"Sector_{side}", f"Shares_{side}"])
            slim = pd.DataFrame({"Ticker": df_s["Ticker"].astype(str).str.strip().str.upper().values})
            slim[f"Name_{side}"] = df_s["Name"].values if "Name" in df_s.columns else None
            slim[f"Sector_{side}"] = df_s["Sector"].values if "Sector" in df_s.columns else None
            slim[f"Shares_{side}"] = (
                pd.to_numeric(df_s["Shares"], errors="coerce").values if "Shares" in df_s.columns else float("nan")
            )
            slim = slim[slim["Ticker"] != ""]
            if stock_filter_tk:
                slim = slim[slim["Ticker"] == stock_filter_tk]
            return slim.drop_duplicates("Ticker")

        range_event_frames: list[pd.DataFrame] = []
        range_summary_rows: list[dict] = []
        for i_r in range(1, len(range_dates)):
            d_prev_r, d_curr_r = range_dates[i_r - 1], range_dates[i_r]
            pair_r = pd.merge(
                _slim_snapshot(snapshots[d_curr_r], "curr"),
                _slim_snapshot(snapshots[d_prev_r], "prev"),
                on="Ticker",
                how="outer",
            )
            if pair_r.empty:
                range_summary_rows.append({"Event Date": d_curr_r, "From Snapshot": d_prev_r, **{a_n: 0 for a_n in range_action_order}})
                continue
            pair_r["Shares_prev"] = pd.to_numeric(pair_r["Shares_prev"], errors="coerce")
            pair_r["Shares_curr"] = pd.to_numeric(pair_r["Shares_curr"], errors="coerce")
            sp_r, sc_r = pair_r["Shares_prev"], pair_r["Shares_curr"]
            both_r = sp_r.notna() & sc_r.notna()
            act_r = pd.Series("➖ Unchanged", index=pair_r.index)
            act_r[sp_r.isna() & sc_r.notna()] = "🟢 New Buy"
            act_r[sp_r.notna() & sc_r.isna()] = "🔴 Full Sell (Removed)"
            act_r[both_r & (sc_r > sp_r)] = "📈 Increase (Buy)"
            act_r[both_r & (sc_r < sp_r)] = "📉 Decrease (Sell)"
            counts_r = act_r.value_counts()
            range_summary_rows.append({
                "Event Date": d_curr_r,
                "From Snapshot": d_prev_r,
                **{a_n: int(counts_r.get(a_n, 0)) for a_n in range_action_order},
            })

            keep_r = pair_r[act_r.isin(action_filter)].copy()
            if keep_r.empty:
                continue
            keep_r["Action (Purchase / Sell)"] = act_r[keep_r.index]
            keep_r["Event Date"] = d_curr_r
            keep_r["From Snapshot"] = d_prev_r
            keep_r["Name"] = keep_r["Name_curr"].fillna(keep_r["Name_prev"])
            keep_r["Sector"] = keep_r["Sector_curr"].fillna(keep_r["Sector_prev"])
            keep_r["Shares Change"] = (keep_r["Shares_curr"].fillna(0.0) - keep_r["Shares_prev"].fillna(0.0)).round(2)
            keep_r["Shares Change (%)"] = (
                ((keep_r["Shares_curr"] - keep_r["Shares_prev"]) / keep_r["Shares_prev"] * 100.0)
                .where(keep_r["Shares_prev"] > 0)
                .round(2)
            )
            range_event_frames.append(
                keep_r[
                    [
                        "Event Date",
                        "From Snapshot",
                        "Ticker",
                        "Name",
                        "Sector",
                        "Action (Purchase / Sell)",
                        "Shares_prev",
                        "Shares_curr",
                        "Shares Change",
                        "Shares Change (%)",
                    ]
                ].rename(columns={"Shares_prev": "Shares (From Snapshot)", "Shares_curr": "Shares (Event Date)"})
            )

        if len(range_dates) < 2:
            st.info("Pick a From / To range that covers at least two downloaded snapshot dates to see events in between.")
        else:
            range_summary_df = pd.DataFrame(range_summary_rows)
            rm1, rm2, rm3, rm4 = st.columns(4)
            rm1.metric("🟢 New Buy (in range)", f"{float(range_summary_df[range_action_order[0]].sum()):,.2f}")
            rm2.metric("📈 Increase (Buy) (in range)", f"{float(range_summary_df[range_action_order[1]].sum()):,.2f}")
            rm3.metric("📉 Decrease (Sell) (in range)", f"{float(range_summary_df[range_action_order[2]].sum()):,.2f}")
            rm4.metric("🔴 Full Sell (in range)", f"{float(range_summary_df[range_action_order[3]].sum()):,.2f}")
            st.caption(
                f"{range_from} → {range_to}: {len(range_dates)} snapshot date(s), {len(range_dates) - 1} interval(s) compared."
            )

            st.markdown("**Events Per Date**")
            st.dataframe(
                range_summary_df.sort_values("Event Date", ascending=False),
                use_container_width=True,
                hide_index=True,
                column_config=_build_number_column_config(range_summary_df),
            )

            if range_event_frames:
                range_events_df = pd.concat(range_event_frames, ignore_index=True)
                if stock_search:
                    range_events_df = range_events_df[
                        range_events_df["Ticker"].astype(str).str.contains(stock_search, case=False, na=False)
                        | range_events_df["Name"].astype(str).str.contains(stock_search, case=False, na=False)
                    ]
                range_events_df = (
                    range_events_df.assign(_abs_change=range_events_df["Shares Change"].abs())
                    .sort_values(["Event Date", "_abs_change"], ascending=[False, False])
                    .drop(columns="_abs_change")
                )
                st.markdown("**All Buy / Sell Events in Range**")
                st.dataframe(
                    range_events_df,
                    use_container_width=True,
                    hide_index=True,
                    height=450,
                    column_config=_build_number_column_config(range_events_df),
                )
            else:
                st.info("No events match the selected Action filter inside this date range.")

        st.divider()
        st.subheader("Price Graph (Filtered Stock Only)")

        all_snapshot_tickers = sorted({
            str(t).strip().upper()
            for df_s in snapshots.values()
            if "Ticker" in df_s.columns
            for t in df_s["Ticker"].dropna().unique()
            if str(t).strip()
        })

        matched_search_tickers: list[str] = []
        search_q = stock_search.strip()
        if search_q:
            q_upper = search_q.upper()
            if q_upper in all_snapshot_tickers:
                matched_search_tickers.append(q_upper)
            if not view_changes.empty and "Ticker" in view_changes.columns:
                for t_val in view_changes["Ticker"].dropna().astype(str).str.strip().str.upper().unique():
                    if t_val and t_val not in matched_search_tickers:
                        matched_search_tickers.append(t_val)
            for t_val in all_snapshot_tickers:
                if q_upper in t_val and t_val not in matched_search_tickers:
                    matched_search_tickers.append(t_val)

        chart_candidates = matched_search_tickers if matched_search_tickers else (
            sorted(df_curr["Ticker"].dropna().astype(str).str.strip().str.upper().unique())
            if "Ticker" in df_curr.columns and not df_curr.empty
            else all_snapshot_tickers
        )

        if stock_filter_tk:
            chart_candidates = [stock_filter_tk]

        if chart_candidates:
            c_pick, c_style, c_rem = st.columns([2, 2, 1])
            with c_pick:
                chosen_ticker = st.selectbox(
                    "Filtered Stock",
                    chart_candidates,
                    index=0,
                    key=f"filtered_stock_pick_{search_q}",
                )
            with c_style:
                price_chart_style = st.selectbox(
                    "Price Chart Style",
                    ["Price Line + Remarks", "Candlestick + Remarks", "Candlestick + Close Line"],
                    index=0,
                    key=f"price_chart_style_{chosen_ticker}",
                )
            with c_rem:
                st.write("")
                st.write("")
                show_chart_labels = st.checkbox(
                    "Remarks",
                    value=True,
                    key=f"show_remarks_{chosen_ticker}",
                )

            chart_actions = st.multiselect(
                "Show Remarks For",
                ["🟢 New Buy", "📈 Increase (Buy)", "📉 Decrease (Sell)", "🔴 Full Sell (Removed)"],
                default=["🟢 New Buy", "📈 Increase (Buy)", "📉 Decrease (Sell)", "🔴 Full Sell (Removed)"],
                key=f"chart_actions_{chosen_ticker}",
            )

            tk_names: list[str] = []
            for _d_n in [selected_date] + sorted(snapshots.keys(), reverse=True):
                _df_n = snapshots.get(_d_n)
                if _df_n is None or _df_n.empty or "Ticker" not in _df_n.columns or "Name" not in _df_n.columns:
                    continue
                _m_n = _df_n[_df_n["Ticker"].astype(str).str.strip().str.upper() == chosen_ticker]
                for _nm in _m_n["Name"].dropna().astype(str).str.strip():
                    if _nm and _nm not in tk_names:
                        tk_names.append(_nm)
            chosen_company = None
            if len(tk_names) > 1:
                _default_idx = 0
                if search_q:
                    for _i_n, _nm in enumerate(tk_names):
                        if search_q.lower() in _nm.lower():
                            _default_idx = _i_n
                            break
                chosen_company = st.selectbox(
                    f"Company (ticker {chosen_ticker} is used by more than one company)",
                    tk_names,
                    index=_default_idx,
                    key=f"company_pick_{chosen_ticker}_{search_q}",
                )

            fig_price, ev_table = build_investing_style_price_chart(
                ticker=chosen_ticker,
                snapshots_dict=snapshots,
                selected_date=range_to,
                compare_date=range_from if range_from != range_to else None,
                only_filtered_comparison=False,
                name_filter=chosen_company,
                chart_style=price_chart_style,
                selected_actions=chart_actions,
                show_remarks=show_chart_labels,
            )
            _render_plotly_with_cursor_price(fig_price, height=520)

            if not ev_table.empty:
                st.dataframe(
                    ev_table,
                    use_container_width=True,
                    hide_index=True,
                    column_config=_build_number_column_config(ev_table),
                )

            hist_rows = []
            for dt_k in sorted(snapshots.keys()):
                sub = snapshots[dt_k][snapshots[dt_k]["Ticker"].astype(str).str.upper() == chosen_ticker]
                if chosen_company and "Name" in sub.columns:
                    sub = sub[sub["Name"].astype(str).str.strip().str.upper() == str(chosen_company).strip().upper()]
                if not sub.empty:
                    r0 = sub.iloc[0]
                    hist_rows.append({
                        "Date": dt_k,
                        "Shares": round(float(r0.get("Shares", 0.0)), 2),
                        "Price": round(float(r0.get("Price", 0.0)), 2),
                        "Market Value": round(float(r0.get("Market Value", 0.0)), 2),
                        "Weight (%)": round(float(r0.get("Weight (%)", 0.0)), 2),
                    })
            if hist_rows:
                tk_df = pd.DataFrame(hist_rows)
                tk_df["Shares Diff vs Prev"] = tk_df["Shares"].diff().round(2)
                st.dataframe(
                    tk_df,
                    use_container_width=True,
                    hide_index=True,
                    column_config=_build_number_column_config(tk_df),
                )
                if len(tk_df) > 1:
                    fig_tk = px.line(
                        tk_df,
                        x="Date",
                        y="Shares",
                        markers=True,
                        title=f"{chosen_ticker} — Shares Across Dates",
                    )
                    fig_tk.update_traces(hovertemplate="%{y:,.2f}")
                    fig_tk.update_layout(yaxis_tickformat=",.2f")
                    st.plotly_chart(fig_tk, use_container_width=True)

with tab3:
    st.subheader(f"Market Cap / Position Value Table ({selected_date})")
    mcap_df = filtered.copy()

    def _size_tier(val: float) -> str:
        if val >= 50_000_000:
            return "Mega Position ($50M+)"
        if val >= 10_000_000:
            return "Large Position ($10M–$50M)"
        if val >= 2_000_000:
            return "Mid Position ($2M–$10M)"
        return "Small Position (<$2M)"

    if "Market Value" in mcap_df.columns:
        mcap_df["Position Tier (by Market Value)"] = mcap_df["Market Value"].apply(_size_tier)

    mcap_search = st.text_input("Filter Market Cap Table by Ticker or Name", "")
    if mcap_search:
        mcap_df = mcap_df[
            mcap_df["Ticker"].astype(str).str.contains(mcap_search, case=False, na=False)
            | mcap_df["Name"].astype(str).str.contains(mcap_search, case=False, na=False)
        ]

    mcap_cols = [
        c
        for c in [
            "Ticker",
            "Name",
            "Sector",
            "Location",
            "Market Value",
            "Position Tier (by Market Value)",
            "Weight (%)",
            "Shares",
            "Price",
            "Market Currency",
        ]
        if c in mcap_df.columns
    ]
    sort_col = "Market Value" if "Market Value" in mcap_df.columns else "Weight (%)"
    mcap_table = mcap_df[mcap_cols].sort_values(sort_col, ascending=False)
    st.dataframe(
        mcap_table,
        use_container_width=True,
        hide_index=True,
        height=550,
        column_config=_build_number_column_config(mcap_table),
    )

with tab4:
    st.subheader(f"All Stocks ({selected_date})")
    q = st.text_input("Search Ticker or Company Name", "")
    out = filtered.copy()
    if q:
        out = out[
            out["Ticker"].astype(str).str.contains(q, case=False, na=False)
            | out["Name"].astype(str).str.contains(q, case=False, na=False)
        ]
    all_table = out.sort_values("Weight (%)", ascending=False)
    st.dataframe(
        all_table,
        use_container_width=True,
        hide_index=True,
        height=550,
        column_config=_build_number_column_config(all_table),
    )

with tab5:
    st.subheader(f"OpenInsider Buy & Sell Analysis ({selected_date})")
    st.caption(
        f"Checks `http://openinsider.com` for stock tickers on **{selected_date}** "
        f"(Basis: **{oi_date_basis}**, Window: **±{oi_window_days} day(s)**)"
    )

    available_oi_tickers = sorted(filtered["Ticker"].dropna().astype(str).str.strip().unique())
    col_pick, col_btn = st.columns([3, 1])
    with col_pick:
        chosen_oi_ticker = st.selectbox(
            "Choose Stock to Check Insider Buy & Sell",
            available_oi_tickers if available_oi_tickers else ["MSFT"],
            index=0,
        )
    with col_btn:
        st.write("")
        st.write("")
        load_table_insider = st.button("📥 Load Table Insider Counts", use_container_width=True)

    oi_single_df = fetch_openinsider_ticker(chosen_oi_ticker, use_chromium_fallback=oi_use_chromium)
    b_cnt, s_cnt, net_cnt, matched_trades = summarize_insider_for_date(
        oi_single_df,
        target_date_str=selected_date,
        window_days=int(oi_window_days),
        date_basis=oi_date_basis,
    )

    o1, o2, o3, o4 = st.columns(4)
    o1.metric("🟢 Insider Buyers (Purchase)", f"{float(b_cnt):,.2f}")
    o2.metric("🔴 Insider Sellers (Sale)", f"{float(s_cnt):,.2f}")
    o3.metric("⚖️ Net Insider (Buyers - Sellers)", f"{float(net_cnt):,.2f}")
    o4.metric("Total Matched Trades", f"{float(len(matched_trades)):,.2f}")

    st.markdown(f"[Open {chosen_oi_ticker} on OpenInsider]({build_openinsider_url(chosen_oi_ticker)})")

    if not oi_single_df.empty:
        col_dt_check = f"{oi_date_basis}_dt"
        latest_oi_dt = oi_single_df[col_dt_check].max() if col_dt_check in oi_single_df.columns else pd.NaT
        latest_dt_str = latest_oi_dt.strftime("%Y-%m-%d") if pd.notna(latest_oi_dt) else "N/A"
        st.caption(f"Fetched {len(oi_single_df)} total OpenInsider rows for `{chosen_oi_ticker}` (latest `{oi_date_basis}`: `{latest_dt_str}`).")

    if not matched_trades.empty:
        disp_cols = [
            c
            for c in [
                "Filing Date",
                "Trade Date",
                "Ticker",
                "Insider Name",
                "Title",
                "Trade Type",
                "Insider_Side",
                "Price",
                "Qty",
                "Owned",
                "Delta Own",
                "Value",
            ]
            if c in matched_trades.columns
        ]
        oi_disp = matched_trades[disp_cols]
        st.dataframe(
            oi_disp,
            use_container_width=True,
            hide_index=True,
            column_config=_build_number_column_config(oi_disp),
        )
    else:
        st.info(
            f"No insider trades found for **{chosen_oi_ticker}** on **{selected_date}** "
            f"(±{oi_window_days} day(s) by {oi_date_basis}). Try increasing **Date Window (± Days from Selected Date)** in the sidebar."
        )

    st.divider()
    st.subheader(f"Holdings Table with Insider Buyers & Sellers ({selected_date})")

    if "oi_summary_cache" not in st.session_state:
        st.session_state["oi_summary_cache"] = {}
    cache_key = f"{selected_date}|{oi_date_basis}|{oi_window_days}|{oi_use_chromium}|{oi_max_tickers_table}"

    if load_table_insider or cache_key not in st.session_state["oi_summary_cache"]:
        top_for_oi = filtered.sort_values("Weight (%)", ascending=False).head(int(oi_max_tickers_table)).copy()
        summary_rows = []
        progress_bar = st.progress(0.0)
        total_t = max(len(top_for_oi), 1)
        for idx_r, (_, r_item) in enumerate(top_for_oi.iterrows()):
            tk_val = str(r_item.get("Ticker", "")).strip()
            tk_oi = fetch_openinsider_ticker(tk_val, use_chromium_fallback=oi_use_chromium)
            nb, ns, nnet, _ = summarize_insider_for_date(
                tk_oi,
                target_date_str=selected_date,
                window_days=int(oi_window_days),
                date_basis=oi_date_basis,
            )
            summary_rows.append({
                "Ticker": tk_val,
                "Insider Buyers": round(float(nb), 2),
                "Insider Sellers": round(float(ns), 2),
                "Net Insider (Buyers - Sellers)": round(float(nnet), 2),
            })
            progress_bar.progress((idx_r + 1) / total_t)
        progress_bar.empty()
        st.session_state["oi_summary_cache"][cache_key] = pd.DataFrame(summary_rows)

    oi_counts_df = st.session_state["oi_summary_cache"].get(cache_key, pd.DataFrame())
    base_analysis_df = filtered.sort_values("Weight (%)", ascending=False).head(int(oi_max_tickers_table)).copy()
    if not oi_counts_df.empty:
        analysis_table = pd.merge(base_analysis_df, oi_counts_df, on="Ticker", how="left")
    else:
        analysis_table = base_analysis_df

    st.dataframe(
        analysis_table,
        use_container_width=True,
        hide_index=True,
        height=500,
        column_config=_build_number_column_config(analysis_table),
    )

with tab6:
    st.subheader(f"Cashflow & Debt Analysis ({selected_date})")
    st.caption("Checks Operating Cash Flow, Free Cash Flow, Total Debt, Total Cash, Net Debt, and Debt / Equity (%)")

    if yf is None:
        st.warning("Install `yfinance` in `requirements.txt` (`yfinance>=0.2.40`) to load live cashflow and debt figures.")
    else:
        cf_tickers = sorted(filtered["Ticker"].dropna().astype(str).str.strip().unique())
        c_sel, c_btn = st.columns([3, 1])
        with c_sel:
            chosen_cf_ticker = st.selectbox(
                "Choose Stock to Inspect Cashflow & Debt",
                cf_tickers if cf_tickers else ["MSFT"],
                key="cf_debt_ticker_select",
            )
        with c_btn:
            st.write("")
            st.write("")
            load_cf_table = st.button("📥 Load Cashflow & Debt Table", use_container_width=True)

        single_cf = fetch_cashflow_debt_metrics(chosen_cf_ticker)
        m_ocf, m_fcf, m_debt, m_ndebt = st.columns(4)
        m_ocf.metric("Operating Cash Flow", f"{single_cf['Operating Cash Flow']:,.2f}")
        m_fcf.metric("Free Cash Flow", f"{single_cf['Free Cash Flow']:,.2f}")
        m_debt.metric("Total Debt", f"{single_cf['Total Debt']:,.2f}")
        m_ndebt.metric("Net Debt", f"{single_cf['Net Debt']:,.2f}")

        st.divider()
        st.subheader(f"Holdings Cashflow & Debt Table ({selected_date})")

        if "cf_debt_cache" not in st.session_state:
            st.session_state["cf_debt_cache"] = {}
        cf_cache_key = f"{selected_date}|{oi_max_tickers_table}|{','.join(cf_tickers[:int(oi_max_tickers_table)])}"

        if load_cf_table or cf_cache_key not in st.session_state["cf_debt_cache"]:
            top_cf = filtered.sort_values("Weight (%)", ascending=False).head(int(oi_max_tickers_table)).copy()
            cf_rows = []
            cf_prog = st.progress(0.0)
            tot_cf = max(len(top_cf), 1)
            for idx_c, (_, r_c) in enumerate(top_cf.iterrows()):
                tk_c = str(r_c.get("Ticker", "")).strip()
                cf_rows.append(fetch_cashflow_debt_metrics(tk_c))
                cf_prog.progress((idx_c + 1) / tot_cf)
            cf_prog.empty()
            st.session_state["cf_debt_cache"][cf_cache_key] = pd.DataFrame(cf_rows)

        cf_metrics_df = st.session_state["cf_debt_cache"].get(cf_cache_key, pd.DataFrame())
        base_cf_df = filtered.sort_values("Weight (%)", ascending=False).head(int(oi_max_tickers_table)).copy()
        if not cf_metrics_df.empty:
            cf_merged = pd.merge(base_cf_df, cf_metrics_df, on="Ticker", how="left")
        else:
            cf_merged = base_cf_df

        st.dataframe(
            cf_merged,
            use_container_width=True,
            hide_index=True,
            height=500,
            column_config=_build_number_column_config(cf_merged),
        )
