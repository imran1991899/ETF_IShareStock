import glob
import os
import time
import pandas as pd
import plotly.express as px
import requests
import streamlit as st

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

with st.sidebar:
    st.divider()
    st.header("Filters")
    sectors = sorted(df_curr["Sector"].dropna().unique()) if "Sector" in df_curr.columns else []
    sel_sectors = st.multiselect("Sector", sectors, default=sectors)

    locations = sorted(df_curr["Location"].dropna().unique()) if "Location" in df_curr.columns else []
    sel_locations = st.multiselect("Location", locations, default=locations)

filtered = df_curr.copy()
if sel_sectors and "Sector" in filtered.columns:
    filtered = filtered[filtered["Sector"].isin(sel_sectors)]
if sel_locations and "Location" in filtered.columns:
    filtered = filtered[filtered["Location"].isin(sel_locations)]

c1, c2, c3, c4 = st.columns(4)
c1.metric("Selected Date", selected_date)
c2.metric("Stocks Count", f"{len(filtered):,}")
c3.metric("Total Weight (%)", f"{filtered['Weight (%)'].sum():.2f}%" if "Weight (%)" in filtered.columns else "0.00%")
c4.metric("Total Market Value", f"${filtered['Market Value'].sum():,.2f}" if "Market Value" in filtered.columns else "$0.00")

st.divider()

tab1, tab2, tab3 = st.tabs(["📅 All Downloaded Dates", "🔄 Daily Stock Changes", "📋 Stock List"])

with tab1:
    st.subheader("Summary Across Every Downloaded Date")
    rows = []
    for dt_k, dt_df in sorted(snapshots.items(), reverse=True):
        rows.append({
            "Date": dt_k,
            "Stocks": len(dt_df),
            "Total Weight (%)": round(dt_df["Weight (%)"].sum(), 2) if "Weight (%)" in dt_df.columns else 0.0,
            "Total Market Value": round(dt_df["Market Value"].sum(), 2) if "Market Value" in dt_df.columns else 0.0,
            "Top Stock": dt_df.nlargest(1, "Weight (%)").iloc[0]["Ticker"] if not dt_df.empty else "",
        })
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

with tab2:
    st.subheader(f"Stock Changes on {selected_date}" + (f" vs {compare_date}" if compare_date else ""))
    if compare_date is None:
        st.info("Need at least two downloaded date files to compare daily stock changes.")
    else:
        df_prev = snapshots[compare_date].copy()
        cols = [c for c in ["Ticker", "Name", "Sector", "Weight (%)", "Shares", "Price"] if c in df_curr.columns]
        p_cols = [c for c in ["Ticker", "Name", "Sector", "Weight (%)", "Shares", "Price"] if c in df_prev.columns]
        merged = pd.merge(df_curr[cols], df_prev[p_cols], on="Ticker", how="outer", suffixes=("_curr", "_prev"))
        merged["Weight Diff (%)"] = merged["Weight (%)_curr"].fillna(0.0) - merged["Weight (%)_prev"].fillna(0.0)

        added = merged[merged["Weight (%)_prev"].isna()]
        removed = merged[merged["Weight (%)_curr"].isna()]

        l_col, r_col = st.columns(2)
        with l_col:
            st.markdown(f"#### 🟢 Added Stocks ({len(added)})")
            if added.empty:
                st.write("None")
            else:
                st.dataframe(
                    added[["Ticker", "Name_curr", "Sector_curr", "Weight (%)_curr"]].rename(
                        columns={"Name_curr": "Name", "Sector_curr": "Sector", "Weight (%)_curr": "Weight (%)"}
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
        with r_col:
            st.markdown(f"#### 🔴 Removed Stocks ({len(removed)})")
            if removed.empty:
                st.write("None")
            else:
                st.dataframe(
                    removed[["Ticker", "Name_prev", "Sector_prev", "Weight (%)_prev"]].rename(
                        columns={"Name_prev": "Name", "Sector_prev": "Sector", "Weight (%)_prev": "Weight (%)"}
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

        st.markdown("#### 📊 Top Weight Changes")
        common = merged.dropna(subset=["Weight (%)_curr", "Weight (%)_prev"]).copy()
        common["Abs Diff"] = common["Weight Diff (%)"].abs()
        top_diff = common.sort_values("Abs Diff", ascending=False).head(25)
        st.dataframe(
            top_diff[["Ticker", "Name_curr", "Sector_curr", "Weight (%)_prev", "Weight (%)_curr", "Weight Diff (%)"]].rename(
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

    st.divider()
    top15 = filtered.nlargest(15, "Weight (%)").sort_values("Weight (%)", ascending=True)
    fig = px.bar(top15, x="Weight (%)", y="Name", orientation="h", text="Weight (%)")
    fig.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
    st.plotly_chart(fig, use_container_width=True)

with tab3:
    st.subheader(f"All Stocks ({selected_date})")
    q = st.text_input("Search Ticker or Company Name", "")
    out = filtered.copy()
    if q:
        out = out[
            out["Ticker"].astype(str).str.contains(q, case=False, na=False)
            | out["Name"].astype(str).str.contains(q, case=False, na=False)
        ]
    st.dataframe(out.sort_values("Weight (%)", ascending=False), use_container_width=True, hide_index=True, height=550)
