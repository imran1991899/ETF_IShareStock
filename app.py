import glob
import os
import pandas as pd
import plotly.express as px
import requests
import streamlit as st

try:
    from download_daily import DAILY_DIR, download_daily_file, parse_ishares_csv_bytes
except ImportError:
    DAILY_DIR = os.path.join("data", "daily")
    download_daily_file = None
    parse_ishares_csv_bytes = None

st.set_page_config(
    page_title="ISWD Daily File Analyzer",
    page_icon="📊",
    layout="wide",
)

DEFAULT_OWNER = st.secrets.get("GITHUB_OWNER", "")
DEFAULT_REPO = st.secrets.get("GITHUB_REPO", "ETF_IShareStock")
DEFAULT_WORKFLOW = st.secrets.get("GITHUB_WORKFLOW", "daily_download.yml")
DEFAULT_REF = st.secrets.get("GITHUB_REF", "main")


def trigger_workflow(owner: str, repo: str, workflow_file: str, ref: str, token: str) -> tuple[bool, str]:
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/workflows/{workflow_file}/dispatches"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    resp = requests.post(url, headers=headers, json={"ref": ref}, timeout=20)
    if resp.status_code == 204:
        return True, f"Triggered `{workflow_file}` on `{owner}/{repo}`."
    return False, f"GitHub API error ({resp.status_code}): {resp.text}"


@st.cache_data(ttl=60)
def load_all_daily_files() -> dict[str, pd.DataFrame]:
    os.makedirs(DAILY_DIR, exist_ok=True)
    files = sorted(glob.glob(os.path.join(DAILY_DIR, "*.csv")))
    daily_data: dict[str, pd.DataFrame] = {}
    for file_path in files:
        file_date = os.path.splitext(os.path.basename(file_path))[0]
        with open(file_path, "rb") as f:
            raw_bytes = f.read()
        if parse_ishares_csv_bytes is not None:
            df_day, parsed_dt = parse_ishares_csv_bytes(raw_bytes, fallback_date=file_date)
            daily_data[parsed_dt or file_date] = df_day
    return dict(sorted(daily_data.items(), reverse=True))


st.title("📊 ISWD Daily File Analysis Dashboard")
st.caption("Analyzes every downloaded ISWD holdings file day by day")

with st.sidebar:
    st.header("Run Daily Download Action")
    gh_owner = st.text_input("GitHub Owner", value=DEFAULT_OWNER, placeholder="your-username")
    gh_repo = st.text_input("GitHub Repo", value=DEFAULT_REPO, placeholder="ETF_IShareStock")
    gh_token = st.secrets.get("GITHUB_TOKEN", "") or st.text_input(
        "GitHub Token (Actions: Read/Write)",
        value="",
        type="password",
    )

    if st.button("🚀 Run GitHub Action Now", use_container_width=True, type="primary"):
        if not gh_owner or not gh_repo or not gh_token:
            st.error("Enter GitHub Owner, Repo, and Token.")
        else:
            with st.spinner("Triggering daily download workflow..."):
                ok, msg = trigger_workflow(gh_owner, gh_repo, DEFAULT_WORKFLOW, DEFAULT_REF, gh_token)
                st.success(msg) if ok else st.error(msg)

    st.divider()
    st.header("Direct Download / Upload File")
    if download_daily_file is not None and st.button("📥 Download Today's File Now", use_container_width=True):
        with st.spinner("Downloading file from iShares..."):
            try:
                dt_saved, count_rows = download_daily_file()
                st.cache_data.clear()
                st.success(f"Downloaded {count_rows} stocks for {dt_saved}")
                st.rerun()
            except Exception as exc:
                st.warning(f"Direct download failed: {exc}")

    uploaded = st.file_uploader("Or Upload Downloaded ISWD File (.csv)", type=["csv"])
    if uploaded is not None and parse_ishares_csv_bytes is not None:
        try:
            raw_bytes = uploaded.getvalue()
            parsed_df, dt_found = parse_ishares_csv_bytes(raw_bytes)
            os.makedirs(DAILY_DIR, exist_ok=True)
            with open(os.path.join(DAILY_DIR, f"{dt_found}.csv"), "wb") as f:
                f.write(raw_bytes)
            st.cache_data.clear()
            st.success(f"Saved {len(parsed_df)} stocks for {dt_found}")
            st.rerun()
        except Exception as exc:
            st.error(f"Failed to parse uploaded file: {exc}")

daily_snapshots = load_all_daily_files()

if not daily_snapshots:
    st.warning(
        "No downloaded daily files found in `data/daily/`. "
        "Click **🚀 Run GitHub Action Now**, **📥 Download Today's File Now**, or upload an `ISWD_holdings.csv` file in the sidebar."
    )
    st.stop()

dates_list = list(daily_snapshots.keys())

with st.sidebar:
    st.divider()
    selected_date = st.selectbox("Select Day to Analyze", dates_list, index=0)
    prev_choices = [d for d in dates_list if d < selected_date]
    compare_date = st.selectbox("Compare With Previous Day", prev_choices, index=0) if prev_choices else None

df_day = daily_snapshots[selected_date].copy()

with st.sidebar:
    st.divider()
    st.header("Filters")
    sectors = sorted(df_day["Sector"].dropna().unique()) if "Sector" in df_day.columns else []
    sel_sectors = st.multiselect("Sector", sectors, default=sectors)

    locations = sorted(df_day["Location"].dropna().unique()) if "Location" in df_day.columns else []
    sel_locations = st.multiselect("Location", locations, default=locations)

filtered = df_day.copy()
if sel_sectors and "Sector" in filtered.columns:
    filtered = filtered[filtered["Sector"].isin(sel_sectors)]
if sel_locations and "Location" in filtered.columns:
    filtered = filtered[filtered["Location"].isin(sel_locations)]

# Daily Summary Metrics
total_stocks = len(filtered)
total_mv = filtered["Market Value"].sum() if "Market Value" in filtered.columns else 0.0
total_wt = filtered["Weight (%)"].sum() if "Weight (%)" in filtered.columns else 0.0
top1 = filtered.nlargest(1, "Weight (%)").iloc[0] if not filtered.empty else None

m1, m2, m3, m4 = st.columns(4)
m1.metric("Holdings Date", selected_date)
m2.metric("Stocks Count", f"{total_stocks:,}")
m3.metric("Total Weight (%)", f"{total_wt:.2f}%")
m4.metric("Total Market Value", f"${total_mv:,.2f}")
if top1 is not None:
    st.caption(f"Top Holding: **{top1['Ticker']} ({top1['Name']})** — Weight: **{top1['Weight (%)']:.2f}%** | Price: **{top1.get('Price', 0)}**")

st.divider()

tab1, tab2, tab3, tab4 = st.tabs([
    "📅 Day-by-Day History",
    "🔄 Daily Stock Changes",
    "📊 Sector & Top Holdings",
    "📋 All Stocks List",
])

with tab1:
    st.subheader("All Downloaded Daily Files — Summary Table")
    summary_rows = []
    for dt_key, dt_df in sorted(daily_snapshots.items(), reverse=True):
        summary_rows.append({
            "Date": dt_key,
            "Stocks": len(dt_df),
            "Total Weight (%)": round(dt_df["Weight (%)"].sum(), 2) if "Weight (%)" in dt_df.columns else 0.0,
            "Total Market Value": round(dt_df["Market Value"].sum(), 2) if "Market Value" in dt_df.columns else 0.0,
            "Top Stock": dt_df.nlargest(1, "Weight (%)").iloc[0]["Ticker"] if not dt_df.empty else "",
        })
    summary_df = pd.DataFrame(summary_rows)
    st.dataframe(summary_df, use_container_width=True, hide_index=True)

    if len(summary_df) > 1 and "Total Market Value" in summary_df.columns:
        chart_df = summary_df.sort_values("Date")
        fig_mv = px.line(chart_df, x="Date", y="Total Market Value", markers=True, title="Total Market Value Across Downloaded Days")
        st.plotly_chart(fig_mv, use_container_width=True)

with tab2:
    st.subheader(f"Daily Stock Changes: {selected_date}" + (f" vs {compare_date}" if compare_date else ""))
    if compare_date is None:
        st.info("Only one downloaded day is available so far. Download another day's file to compare stock changes day over day.")
    else:
        prev_df = daily_snapshots[compare_date].copy()
        cols = [c for c in ["Ticker", "Name", "Sector", "Weight (%)", "Shares", "Price", "Market Value"] if c in df_day.columns]
        prev_cols = [c for c in ["Ticker", "Name", "Sector", "Weight (%)", "Shares", "Price", "Market Value"] if c in prev_df.columns]

        merged = pd.merge(df_day[cols], prev_df[prev_cols], on="Ticker", how="outer", suffixes=("_curr", "_prev"))
        merged["Weight Change (%)"] = merged["Weight (%)_curr"].fillna(0.0) - merged["Weight (%)_prev"].fillna(0.0)
        if "Shares_curr" in merged.columns and "Shares_prev" in merged.columns:
            merged["Shares Change"] = merged["Shares_curr"].fillna(0.0) - merged["Shares_prev"].fillna(0.0)

        added = merged[merged["Weight (%)_prev"].isna()]
        removed = merged[merged["Weight (%)_curr"].isna()]

        c_add, c_rem = st.columns(2)
        with c_add:
            st.markdown(f"#### 🟢 Added Stocks ({len(added)})")
            if added.empty:
                st.write("No stocks added.")
            else:
                st.dataframe(
                    added[["Ticker", "Name_curr", "Sector_curr", "Weight (%)_curr"]].rename(
                        columns={"Name_curr": "Name", "Sector_curr": "Sector", "Weight (%)_curr": "Weight (%)"}
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

        with c_rem:
            st.markdown(f"#### 🔴 Removed Stocks ({len(removed)})")
            if removed.empty:
                st.write("No stocks removed.")
            else:
                st.dataframe(
                    removed[["Ticker", "Name_prev", "Sector_prev", "Weight (%)_prev"]].rename(
                        columns={"Name_prev": "Name", "Sector_prev": "Sector", "Weight (%)_prev": "Weight (%)"}
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

        st.markdown("#### 📈 Biggest Weight Movers")
        movers = merged.dropna(subset=["Weight (%)_curr", "Weight (%)_prev"]).copy()
        movers["Abs Change"] = movers["Weight Change (%)"].abs()
        top_movers = movers.sort_values("Abs Change", ascending=False).head(25)
        show_cols = ["Ticker", "Name_curr", "Sector_curr", "Weight (%)_prev", "Weight (%)_curr", "Weight Change (%)"]
        if "Shares Change" in top_movers.columns:
            show_cols.append("Shares Change")
        st.dataframe(
            top_movers[show_cols].rename(
                columns={
                    "Name_curr": "Name",
                    "Sector_curr": "Sector",
                    "Weight (%)_prev": f"Weight ({compare_date})",
                    "Weight (%)_curr": f"Weight ({selected_date})",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )

with tab3:
    col1, col2 = st.columns(2)
    with col1:
        st.subheader("Top 15 Stocks by Weight (%)")
        top15 = filtered.nlargest(15, "Weight (%)").sort_values("Weight (%)", ascending=True)
        fig_top = px.bar(
            top15,
            x="Weight (%)",
            y="Name",
            orientation="h",
            color="Sector" if "Sector" in top15.columns else None,
            text="Weight (%)",
        )
        fig_top.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
        fig_top.update_layout(height=480, yaxis_title="")
        st.plotly_chart(fig_top, use_container_width=True)

    with col2:
        st.subheader("Sector Weight (%)")
        if "Sector" in filtered.columns:
            sec_summary = (
                filtered.groupby("Sector", as_index=False)["Weight (%)"]
                .sum()
                .sort_values("Weight (%)", ascending=False)
            )
            fig_sec = px.pie(sec_summary, names="Sector", values="Weight (%)", hole=0.4)
            fig_sec.update_layout(height=480)
            st.plotly_chart(fig_sec, use_container_width=True)

with tab4:
    st.subheader(f"Stock List for {selected_date}")
    search = st.text_input("Search Ticker or Name", "")
    view_df = filtered.copy()
    if search:
        mask = view_df["Ticker"].astype(str).str.contains(search, case=False, na=False) | view_df[
            "Name"
        ].astype(str).str.contains(search, case=False, na=False)
        view_df = view_df[mask]
    view_df = view_df.sort_values("Weight (%)", ascending=False)
    st.dataframe(view_df, use_container_width=True, hide_index=True, height=550)
