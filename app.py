from datetime import date
import glob
import os
import pandas as pd
import plotly.express as px
import requests
import streamlit as st

try:
    from fetch_holdings import HISTORY_DIR, parse_raw_holdings, save_snapshot, sync_all_holdings
except ImportError:
    HISTORY_DIR = os.path.join("data", "history")
    parse_raw_holdings = None
    save_snapshot = None
    sync_all_holdings = None

st.set_page_config(
    page_title="ISWD | iShares MSCI World Islamic ETF Dashboard",
    page_icon="📊",
    layout="wide",
)

DEFAULT_OWNER = st.secrets.get("GITHUB_OWNER", "")
DEFAULT_REPO = st.secrets.get("GITHUB_REPO", "ETF_IShareStock")
DEFAULT_WORKFLOW = st.secrets.get("GITHUB_WORKFLOW", "daily_fetch.yml")
DEFAULT_REF = st.secrets.get("GITHUB_REF", "main")


def trigger_github_action(owner: str, repo: str, workflow_file: str, ref: str, token: str) -> tuple[bool, str]:
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/workflows/{workflow_file}/dispatches"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    resp = requests.post(url, headers=headers, json={"ref": ref}, timeout=20)
    if resp.status_code == 204:
        return True, f"Triggered `{workflow_file}` on `{owner}/{repo}` ({ref})."
    return False, f"GitHub API error ({resp.status_code}): {resp.text}"


@st.cache_data(ttl=60)
def load_snapshots() -> dict[str, pd.DataFrame]:
    files = sorted(glob.glob(os.path.join(HISTORY_DIR, "*.csv")))
    snapshots: dict[str, pd.DataFrame] = {}
    for f in files:
        date_str = os.path.splitext(os.path.basename(f))[0]
        snapshots[date_str] = pd.read_csv(f)
    return snapshots


st.title("📊 iShares MSCI World Islamic UCITS ETF (ISWD) — Daily Tracker")
st.caption("Automated Shariah-Compliant Global Equity Holdings & Analytics (ISIN: IE00B27YCN58)")

with st.sidebar:
    st.header("GitHub Action Trigger")
    gh_owner = st.text_input("GitHub Username / Owner", value=DEFAULT_OWNER, placeholder="your-username")
    gh_repo = st.text_input("Repository Name", value=DEFAULT_REPO, placeholder="ETF_IShareStock")
    gh_token = st.secrets.get("GITHUB_TOKEN", "") or st.text_input(
        "GitHub Token (Actions: Read/Write)",
        value="",
        type="password",
    )

    if st.button("🚀 Run GitHub Action Now", use_container_width=True, type="primary"):
        if not gh_owner or not gh_repo or not gh_token:
            st.error("Enter GitHub Owner, Repo, and Token first.")
        else:
            with st.spinner("Dispatching GitHub workflow..."):
                ok, msg = trigger_github_action(gh_owner, gh_repo, DEFAULT_WORKFLOW, DEFAULT_REF, gh_token)
                st.success(msg) if ok else st.error(msg)

    st.divider()
    st.header("Direct Fetch & CSV Upload")
    if sync_all_holdings is not None and st.button("🔄 Try Direct iShares Fetch", use_container_width=True):
        with st.spinner("Attempting direct fetch from iShares..."):
            try:
                dates_synced = sync_all_holdings()
                st.cache_data.clear()
                st.success(f"Synced {len(dates_synced)} date(s).")
                st.rerun()
            except Exception as exc:
                st.warning(f"Direct fetch blocked/failed: {exc}")

    uploaded_file = st.file_uploader("Upload iShares CSV / XLS", type=["csv", "xls", "xlsx"])
    override_dt = st.date_input("Fallback As-Of Date (if not in file)", value=date.today())
    if uploaded_file is not None and parse_raw_holdings is not None and save_snapshot is not None:
        try:
            parsed_df, detected_date = parse_raw_holdings(
                uploaded_file.getvalue(),
                override_date=override_dt.strftime("%Y-%m-%d"),
            )
            save_snapshot(parsed_df, detected_date, update_latest=True)
            st.cache_data.clear()
            st.success(f"Saved {len(parsed_df)} holdings for {detected_date}")
        except Exception as exc:
            st.error(f"Could not parse uploaded file: {exc}")

snapshots = load_snapshots()

if not snapshots:
    st.warning(
        "No holdings CSV files found in `data/history/`. "
        "Upload a downloaded iShares CSV/XLS in the sidebar, run `fetch_holdings.py` locally, or check GitHub Actions logs."
    )
    st.stop()

available_dates = sorted(snapshots.keys(), reverse=True)

with st.sidebar:
    st.divider()
    selected_date = st.selectbox("Select Holdings Date", available_dates, index=0)
    compare_options = [d for d in available_dates if d < selected_date]
    compare_date = (
        st.selectbox("Compare Against Date", compare_options, index=0)
        if compare_options
        else None
    )

df = snapshots[selected_date].copy()

with st.sidebar:
    st.divider()
    st.header("Filters")
    asset_classes = sorted(df["Asset Class"].dropna().unique()) if "Asset Class" in df.columns else []
    selected_asset = st.multiselect(
        "Asset Class",
        asset_classes,
        default=["Equity"] if "Equity" in asset_classes else asset_classes,
    )

    sectors = sorted(df["Sector"].dropna().unique()) if "Sector" in df.columns else []
    selected_sectors = st.multiselect("Sector", sectors, default=sectors)

    locations = sorted(df["Location"].dropna().unique()) if "Location" in df.columns else []
    selected_locations = st.multiselect("Country / Location", locations, default=locations)

filtered_df = df.copy()
if selected_asset and "Asset Class" in filtered_df.columns:
    filtered_df = filtered_df[filtered_df["Asset Class"].isin(selected_asset)]
if selected_sectors and "Sector" in filtered_df.columns:
    filtered_df = filtered_df[filtered_df["Sector"].isin(selected_sectors)]
if selected_locations and "Location" in filtered_df.columns:
    filtered_df = filtered_df[filtered_df["Location"].isin(selected_locations)]

total_holdings = len(filtered_df)
total_mv = filtered_df["Market Value"].sum() if "Market Value" in filtered_df.columns else 0.0
top10_weight = filtered_df.nlargest(10, "Weight (%)")["Weight (%)"].sum() if not filtered_df.empty else 0.0
top_holding = filtered_df.nlargest(1, "Weight (%)").iloc[0] if not filtered_df.empty else None

c1, c2, c3, c4 = st.columns(4)
c1.metric("As-Of Date", selected_date)
c2.metric("Filtered Positions", f"{total_holdings:,}")
c3.metric("Total Market Value (USD)", f"${total_mv:,.0f}")
c4.metric(
    "Top 10 Concentration",
    f"{top10_weight:.2f}%",
    f"#1: {top_holding['Ticker']} ({top_holding['Weight (%)']:.2f}%)" if top_holding is not None else None,
)

st.divider()

tab1, tab2, tab3 = st.tabs(["📈 Portfolio Analytics", "🔄 Daily Stock Updates", "📋 Full Stock List"])

with tab1:
    col_left, col_right = st.columns(2)

    with col_left:
        st.subheader("Top 15 Holdings by Weight (%)")
        top15 = filtered_df.nlargest(15, "Weight (%)").sort_values("Weight (%)", ascending=True)
        fig_bar = px.bar(
            top15,
            x="Weight (%)",
            y="Name",
            orientation="h",
            color="Sector" if "Sector" in top15.columns else None,
            text="Weight (%)",
        )
        fig_bar.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
        fig_bar.update_layout(height=500, yaxis_title="", xaxis_title="Portfolio Weight (%)")
        st.plotly_chart(fig_bar, use_container_width=True)

    with col_right:
        st.subheader("Sector Allocation (%)")
        if "Sector" in filtered_df.columns:
            sector_df = filtered_df.groupby("Sector", as_index=False)["Weight (%)"].sum()
            fig_pie = px.pie(sector_df, names="Sector", values="Weight (%)", hole=0.45)
            fig_pie.update_layout(height=500)
            st.plotly_chart(fig_pie, use_container_width=True)

    if "Location" in filtered_df.columns:
        st.subheader("Geographic Exposure by Country (%)")
        geo_df = (
            filtered_df.groupby("Location", as_index=False)["Weight (%)"]
            .sum()
            .sort_values("Weight (%)", ascending=False)
            .head(15)
        )
        fig_geo = px.bar(geo_df, x="Location", y="Weight (%)", text="Weight (%)")
        fig_geo.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
        fig_geo.update_layout(height=380, xaxis_title="", yaxis_title="Weight (%)")
        st.plotly_chart(fig_geo, use_container_width=True)

with tab2:
    st.subheader("Daily & Period-over-Period Stock Changes")
    if compare_date is None:
        st.info("Only one snapshot exists so far. Add another date snapshot to compare.")
    else:
        st.write(f"Comparing **{selected_date}** vs. **{compare_date}**")
        prev_df = snapshots[compare_date]

        if "Asset Class" in df.columns:
            curr_eq = df[df["Asset Class"] == "Equity"][["Ticker", "Name", "Sector", "Weight (%)", "Shares"]].copy()
        else:
            curr_eq = df[["Ticker", "Name", "Sector", "Weight (%)", "Shares"]].copy()

        if "Asset Class" in prev_df.columns:
            prev_eq = prev_df[prev_df["Asset Class"] == "Equity"][["Ticker", "Name", "Sector", "Weight (%)", "Shares"]].copy()
        else:
            prev_eq = prev_df[["Ticker", "Name", "Sector", "Weight (%)", "Shares"]].copy()

        merged = pd.merge(curr_eq, prev_eq, on="Ticker", how="outer", suffixes=("_curr", "_prev"))
        merged["Weight_Change (%)"] = merged["Weight (%)_curr"].fillna(0.0) - merged["Weight (%)_prev"].fillna(0.0)
        merged["Shares_Change"] = merged["Shares_curr"].fillna(0.0) - merged["Shares_prev"].fillna(0.0)

        new_entries = merged[merged["Weight (%)_prev"].isna()]
        exited = merged[merged["Weight (%)_curr"].isna()]

        m1, m2 = st.columns(2)
        with m1:
            st.markdown(f"#### 🟢 New Stocks Added ({len(new_entries)})")
            if new_entries.empty:
                st.write("No new additions.")
            else:
                st.dataframe(
                    new_entries[["Ticker", "Name_curr", "Sector_curr", "Weight (%)_curr", "Shares_curr"]].rename(
                        columns={
                            "Name_curr": "Company",
                            "Sector_curr": "Sector",
                            "Weight (%)_curr": "Weight (%)",
                            "Shares_curr": "Shares",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

        with m2:
            st.markdown(f"#### 🔴 Stocks Removed ({len(exited)})")
            if exited.empty:
                st.write("No removals.")
            else:
                st.dataframe(
                    exited[["Ticker", "Name_prev", "Sector_prev", "Weight (%)_prev", "Shares_prev"]].rename(
                        columns={
                            "Name_prev": "Company",
                            "Sector_prev": "Sector",
                            "Weight (%)_prev": "Weight (%)",
                            "Shares_prev": "Shares",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

        st.markdown("#### 📊 Biggest Weight Movers (Top 25)")
        movers = merged.dropna(subset=["Weight (%)_curr", "Weight (%)_prev"]).copy()
        movers["Abs_Change"] = movers["Weight_Change (%)"].abs()
        top_movers = movers.sort_values("Abs_Change", ascending=False).head(25)
        st.dataframe(
            top_movers[
                [
                    "Ticker",
                    "Name_curr",
                    "Sector_curr",
                    "Weight (%)_prev",
                    "Weight (%)_curr",
                    "Weight_Change (%)",
                    "Shares_Change",
                ]
            ].rename(
                columns={
                    "Name_curr": "Company",
                    "Sector_curr": "Sector",
                    "Weight (%)_prev": f"Weight ({compare_date})",
                    "Weight (%)_curr": f"Weight ({selected_date})",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )

with tab3:
    st.subheader(f"Complete Holdings List ({selected_date})")
    search_query = st.text_input("🔍 Search by Ticker or Company Name", "")
    display_df = filtered_df.copy()
    if search_query:
        mask = display_df["Ticker"].astype(str).str.contains(search_query, case=False, na=False) | display_df[
            "Name"
        ].astype(str).str.contains(search_query, case=False, na=False)
        display_df = display_df[mask]

    display_df = display_df.sort_values("Weight (%)", ascending=False)
    st.dataframe(display_df, use_container_width=True, hide_index=True, height=600)

    csv_export = display_df.to_csv(index=False).encode("utf-8")
    st.download_button(
        label="⬇️ Download Filtered CSV",
        data=csv_export,
        file_name=f"ISWD_holdings_{selected_date}.csv",
        mime="text/csv",
    )
