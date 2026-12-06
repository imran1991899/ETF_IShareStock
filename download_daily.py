import io
import os
import re
from datetime import datetime, timezone
import pandas as pd
from playwright.sync_api import Page, sync_playwright

ISWD_URL = (
    "https://www.ishares.com/uk/individual/en/products/251394/"
    "ishares-msci-world-islamic-ucits-etf?switchLocale=y&siteEntryPassthrough=true"
)

RAW_XPATH = (
    "/html/body/div/div/div/div/div/div/section/div/div[1]/div/div/main/div/"
    "div/div[13]/div/div/div[2]/walrus-render-on-client[2]/div/div[3]/button/text()"
)
BUTTON_XPATH = RAW_XPATH.removesuffix("/text()")

DATA_DIR = "data"
DAILY_DIR = os.path.join(DATA_DIR, "daily")
DATES_LIST_FILE = os.path.join(DATA_DIR, "available_as_of_dates.txt")


def _parse_date_to_iso(raw_label: str) -> str | None:
    cleaned = re.sub(r"\s+", " ", raw_label.strip())
    cleaned = cleaned.replace("-", "/").replace("Sept", "Sep")
    for fmt in ("%d/%b/%Y", "%d/%B/%Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_holdings_bytes(raw_bytes: bytes, fallback_date: str | None = None) -> tuple[pd.DataFrame, str]:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()

    holdings_date = fallback_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for line in lines[:15]:
        if "Fund Holdings as of" in line or "Holdings as of" in line:
            m = re.search(r"([0-9]{1,2}[/-][A-Za-z]{3,4}[/-][0-9]{4})", line)
            if m:
                parsed = _parse_date_to_iso(m.group(1))
                if parsed:
                    holdings_date = parsed
                    break

    header_idx = None
    for idx, line in enumerate(lines):
        norm = line.replace('"', "").replace("'", "").strip()
        if norm.startswith("Ticker,Name,") or ("Ticker" in norm.split(",") and "Name" in norm.split(",")):
            header_idx = idx
            break

    if header_idx is None:
        raise ValueError("Could not locate 'Ticker,Name' table header in downloaded file.")

    df = pd.read_csv(io.StringIO("\n".join(lines[header_idx:])))
    df.columns = [str(c).strip() for c in df.columns]
    df = df.dropna(subset=["Ticker", "Name"]).copy()
    df = df[~df["Ticker"].astype(str).str.strip().isin(["", "-", "nan", "NaN", "None"])].copy()

    for col in ["Market Value", "Weight (%)", "Notional Value", "Shares", "Price"]:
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


def _dismiss_tnc_and_banners(page: Page) -> None:
    # 1. Handle iShares Terms & Conditions modal (dialog.oneds-tnc-modal)
    tnc_dialog = page.locator("dialog.oneds-tnc-modal, dialog[open]").first
    try:
        if tnc_dialog.count() > 0 and tnc_dialog.is_visible(timeout=3000):
            print("Terms & Conditions modal detected; attempting to accept...")
            # Scroll inside modal body in case Accept is gated on scrolling
            scrollable = tnc_dialog.locator("div, section, article").filter(has_text=re.compile("Access to information", re.I))
            if scrollable.count() > 0:
                try:
                    scrollable.first.evaluate("el => { el.scrollTop = el.scrollHeight; }")
                    page.wait_for_timeout(400)
                except Exception:
                    pass

            accept_btn = tnc_dialog.locator("button, a").filter(
                has_text=re.compile(r"accept|agree|confirm|continue|proceed|individual", re.I)
            )
            for idx in range(accept_btn.count()):
                btn = accept_btn.nth(idx)
                try:
                    if btn.is_visible() and btn.is_enabled():
                        btn.click(timeout=3000)
                        page.wait_for_timeout(1200)
                        if not tnc_dialog.is_visible():
                            print("Terms & Conditions modal accepted.")
                            break
                except Exception:
                    continue
    except Exception as exc:
        print(f"TNC modal check note: {exc}")

    # 2. Handle cookie/other banners
    for label in ["Accept All Cookies", "Accept all cookies", "Accept", "I Agree", "Continue"]:
        btn = page.get_by_role("button", name=re.compile(f"^{re.escape(label)}$", re.I))
        try:
            if btn.count() > 0 and btn.first.is_visible(timeout=1500):
                btn.first.click(timeout=2000)
                page.wait_for_timeout(500)
                break
        except Exception:
            continue


def _scroll_to_detailed_holdings(page: Page) -> None:
    for heading_text in ["Detailed Holdings and Analytics", "Holdings"]:
        loc = page.get_by_text(heading_text, exact=False)
        try:
            if loc.count() > 0:
                loc.first.scroll_into_view_if_needed(timeout=5000)
                page.wait_for_timeout(800)
                return
        except Exception:
            continue


def _get_as_of_options(page: Page) -> list[tuple[str, str]]:
    """Return all (display_text, iso_date_or_raw) options from the 'As of' date selector."""
    # Case 1: Native <select> elements
    selects = page.locator("select")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            opt_locs = sel.locator("option")
            if opt_locs.count() >= 1:
                vals: list[tuple[str, str]] = []
                for j in range(opt_locs.count()):
                    txt = opt_locs.nth(j).inner_text().strip()
                    val = (opt_locs.nth(j).get_attribute("value") or "").strip()
                    if txt:
                        vals.append((txt, _parse_date_to_iso(txt) or val or txt))
                if any(_parse_date_to_iso(t) for t, _ in vals):
                    return vals
        except Exception:
            continue

    # Case 2: Custom dropdown button/combobox near "As of"
    as_of_label = page.get_by_text(re.compile(r"^\s*as\s*of\s*$", re.I))
    options: list[tuple[str, str]] = []
    if as_of_label.count() > 0:
        try:
            container = as_of_label.first.locator("xpath=ancestor::*[self::div or self::section][2]")
            trigger = container.locator("button, [role='combobox'], [role='listbox'], input").first
            if trigger.count() > 0:
                trigger.click(timeout=3000)
                page.wait_for_timeout(500)
                items = page.locator("[role='option'], li, button")
                for k in range(items.count()):
                    txt = items.nth(k).inner_text().strip()
                    if _parse_date_to_iso(txt) and (txt, _parse_date_to_iso(txt) or txt) not in options:
                        options.append((txt, _parse_date_to_iso(txt) or txt))
                page.keyboard.press("Escape")
        except Exception:
            pass

    return options


def _select_date_in_ui(page: Page, display_label: str) -> None:
    _dismiss_tnc_and_banners(page)

    selects = page.locator("select")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            opt_texts = [sel.locator("option").nth(j).inner_text().strip() for j in range(sel.locator("option").count())]
            if display_label in opt_texts:
                sel.select_option(label=display_label)
                page.wait_for_timeout(1500)
                return
        except Exception:
            continue

    as_of_label = page.get_by_text(re.compile(r"^\s*as\s*of\s*$", re.I))
    if as_of_label.count() > 0:
        container = as_of_label.first.locator("xpath=ancestor::*[self::div or self::section][2]")
        trigger = container.locator("button, [role='combobox'], [role='listbox'], input").first
        trigger.click(timeout=3000)
        page.wait_for_timeout(400)
        page.get_by_text(display_label, exact=False).first.click(timeout=3000)
        page.wait_for_timeout(1500)


def _click_download_and_get_bytes(page: Page) -> bytes:
    _dismiss_tnc_and_banners(page)
    _scroll_to_detailed_holdings(page)

    xpath_btn = page.locator(f"xpath={BUTTON_XPATH}")
    if xpath_btn.count() > 0:
        try:
            with page.expect_download(timeout=20000) as dl_info:
                xpath_btn.first.scroll_into_view_if_needed(timeout=4000)
                xpath_btn.first.click(timeout=5000)
            download = dl_info.value
            path = download.path()
            if path:
                with open(path, "rb") as f:
                    return f.read()
        except Exception as exc:
            print(f"Direct XPath click fallback triggered: {exc}")

    dl_by_attr = page.locator("[data-id='holdings-document-download']").first
    if dl_by_attr.count() > 0:
        with page.expect_download(timeout=20000) as dl_info:
            dl_by_attr.scroll_into_view_if_needed(timeout=4000)
            dl_by_attr.click(timeout=5000)
        download = dl_info.value
        path = download.path()
        if path:
            with open(path, "rb") as f:
                return f.read()

    raise RuntimeError("Download did not produce a local file.")


def run_chromium_daily_download(max_dates: int | None = None) -> list[str]:
    os.makedirs(DAILY_DIR, exist_ok=True)
    saved_dates: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            accept_downloads=True,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 900},
        )
        page = context.new_page()
        page.set_default_timeout(30000)

        print(f"Opening {ISWD_URL} in Chromium...")
        page.goto(ISWD_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        _dismiss_tnc_and_banners(page)
        _scroll_to_detailed_holdings(page)

        date_options = _get_as_of_options(page)
        print(f"Found 'As of' date options ({len(date_options)}): {date_options}")

        with open(DATES_LIST_FILE, "w", encoding="utf-8") as df_log:
            for disp, iso_or_raw in date_options:
                df_log.write(f"{disp}\t{iso_or_raw}\n")

        if date_options:
            targets = date_options[:max_dates] if max_dates else date_options
            for disp_label, iso_guess in targets:
                try:
                    _select_date_in_ui(page, disp_label)
                    raw_bytes = _click_download_and_get_bytes(page)
                    df, actual_date = parse_holdings_bytes(
                        raw_bytes,
                        fallback_date=iso_guess if re.match(r"^\d{4}-\d{2}-\d{2}$", iso_guess) else None,
                    )
                    out_csv = os.path.join(DAILY_DIR, f"{actual_date}.csv")
                    with open(out_csv, "wb") as f:
                        f.write(raw_bytes)
                    saved_dates.append(actual_date)
                    print(f"Downloaded {len(df)} stocks for {disp_label} -> {out_csv}")
                except Exception as exc:
                    print(f"Failed for date option '{disp_label}': {exc}")
        else:
            raw_bytes = _click_download_and_get_bytes(page)
            df, actual_date = parse_holdings_bytes(raw_bytes)
            out_csv = os.path.join(DAILY_DIR, f"{actual_date}.csv")
            with open(out_csv, "wb") as f:
                f.write(raw_bytes)
            saved_dates.append(actual_date)
            print(f"Downloaded current date ({len(df)} stocks) -> {out_csv}")

        browser.close()

    return sorted(set(saved_dates), reverse=True)


if __name__ == "__main__":
    dates = run_chromium_daily_download()
    print(f"Completed Chromium download. Dates saved: {dates}")
