import io
import time
import calendar
import datetime
import threading
import requests
import pandas as pd
import streamlit as st
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait

st.set_page_config(page_title="Namecheap Buy Now — Domain Hunter", layout="wide")

# Namecheap-inspired styling
st.markdown("""
<style>
    .stButton > button[kind="primary"] {
        background-color: #de3723;
        border-color: #de3723;
        color: white;
        font-weight: 600;
    }
    .stButton > button[kind="primary"]:hover {
        background-color: #bd2c1b;
        border-color: #bd2c1b;
        color: white;
    }
    .stButton > button[kind="secondary"] {
        border-color: #cfd4d8;
        color: #2e3133;
        font-weight: 500;
    }
    .stButton > button[kind="secondary"]:hover {
        border-color: #de3723;
        color: #de3723;
    }
    .nc-header {
        display: flex;
        align-items: center;
        gap: 12px;
        padding-bottom: 10px;
        border-bottom: 2px solid #f0f0f0;
        margin-bottom: 20px;
    }
    .nc-badge {
        background-color: #de3723;
        color: white;
        padding: 4px 10px;
        border-radius: 4px;
        font-weight: 700;
        font-size: 0.85rem;
        letter-spacing: 0.5px;
    }
    .nc-title {
        font-size: 1.6rem;
        font-weight: 700;
        color: #2e3133;
        margin: 0;
    }
    .nc-filter-label {
        font-size: 0.875rem;
        font-weight: 400;
        margin-bottom: 0.35rem;
        color: inherit;
    }
    .nc-estimate {
        background-color: #f7f8fa;
        border: 1px solid #e3e6ea;
        border-left: 4px solid #de3723;
        border-radius: 6px;
        padding: 8px 14px;
        font-size: 0.9rem;
        line-height: 1.45;
    }
</style>
""", unsafe_allow_html=True)

GRAPHQL_URL = "https://aftermarketapi.namecheap.com/client/graphql"
QUERY_HASH = "72f851454082af6e7237a56f0d5110c783015ffc144515e3fd9549368cd06871"
MAX_PAGES_PER_KEYWORD = 10  # safety cap: up to 1,000 results per keyword
NOT_CHECKED = "Not checked"
NO_DATE = "N/A"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

NAMECHEAP_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Content-Type": "application/json",
    "Origin": "https://www.namecheap.com",
    "Referer": "https://www.namecheap.com/market/buynow/",
}

WAYBACK_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://web.archive.org/",
}

RDAP_HEADERS = {
    "User-Agent": "DomainHunter/1.0",
    "Accept": "application/rdap+json, application/json",
}

POPULAR_TLDS = [
    ".com", ".net", ".org", ".co", ".io", ".ai", ".info", ".biz", ".us", ".me",
    ".tv", ".cc", ".xyz", ".app", ".dev", ".tech", ".online", ".site", ".store",
    ".shop", ".club", ".pro", ".capital", ".ventures", ".holdings", ".partners",
    ".group", ".advisors", ".wealth", ".agency", ".consulting", ".solutions",
    ".network", ".digital", ".global", ".finance", ".money", ".fund",
    ".investments", ".media", ".studio", ".design", ".cloud", ".data",
    ".software", ".systems", ".services", ".company", ".email", ".life",
    ".live", ".news", ".one", ".world", ".zone", ".vip", ".uk", ".ca", ".de",
    ".eu", ".in", ".gg", ".vc", ".fm", ".ly", ".to", ".so", ".sh", ".is",
    ".it", ".fr", ".es", ".nl", ".se", ".ch", ".au", ".nz", ".mx", ".br",
    ".jp", ".kr", ".sg", ".hk", ".ae", ".il",
]

DEFAULT_NICHES = {
    "Family Office": "familyoffice, capital, wealth, ventures, holdings, advisors, legacy",
    "Executive Search": "executivesearch, execsearch, executive, leadership, boardsearch",
    "Headhunting": "headhunt, recruiting, talent, staffing, recruiters",
    "Speakers Search": "speakers, keynote, speakerbureau, voices",
}

MONTH_OPTIONS = list(range(1, 13))
MONTH_LABELS = {m: f"{m:02d} — {calendar.month_abbr[m]}" for m in MONTH_OPTIONS}
CURRENT_YEAR = datetime.date.today().year
YEAR_OPTIONS = list(range(CURRENT_YEAR, 1989, -1))

_wayback_lock = threading.Lock()
_last_wayback_call = 0.0


@st.cache_data(ttl=86400, show_spinner=False)
def load_tld_options():
    """Popular Namecheap Market TLDs first, followed by the full IANA TLD list."""
    seen = set()
    options = []
    for t in POPULAR_TLDS:
        clean = t.strip().lower()
        if clean and clean not in seen:
            seen.add(clean)
            options.append(clean)

    try:
        r = requests.get(
            "https://data.iana.org/TLD/tlds-alpha-by-domain.txt",
            headers={"User-Agent": BROWSER_UA},
            timeout=10,
        )
        if r.status_code == 200:
            for line in r.text.splitlines():
                raw = line.strip().lower()
                if not raw or raw.startswith("#") or raw.startswith("xn--"):
                    continue
                dotted = f".{raw}"
                if dotted not in seen:
                    seen.add(dotted)
                    options.append(dotted)
    except Exception:
        pass

    return options


def normalize_tld_token(raw_tld):
    return raw_tld.strip().lower().lstrip(".")


def parse_comma_terms(raw_text):
    return [t.strip().lower() for t in str(raw_text).split(",") if t.strip()]


def format_duration(seconds):
    seconds = max(1, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    mins, secs = divmod(seconds, 60)
    if mins < 60:
        return f"{mins}m {secs:02d}s" if secs else f"{mins}m"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


def estimate_search_time(num_keywords, tlds, max_price, check_rdap_auto, check_wbm_auto):
    """Return (low_seconds, high_seconds, note) before search starts."""
    if num_keywords == 0:
        return 0, 0, "Add or enable at least one keyword."

    # Namecheap GraphQL fetch time per keyword
    fetch_low = num_keywords * 1.1
    fetch_high = num_keywords * 2.2

    if not check_rdap_auto and not check_wbm_auto:
        return fetch_low, fetch_high, "Namecheap fetch only (RDAP & Wayback can be checked on demand in the table)."

    # Rough domain count heuristic before Namecheap returns exact totals
    tld_factor = 1.0 if (tlds and len(tlds) <= 2) else (1.5 if tlds else 2.2)
    price_factor = 0.8 if max_price <= 30 else (1.0 if max_price <= 100 else 1.4)
    est_domains_low = max(10, int(num_keywords * 10 * tld_factor * price_factor))
    est_domains_high = max(25, int(num_keywords * 28 * tld_factor * price_factor))

    # RDAP runs with 3 workers (~0.35-0.75s/domain effective)
    rdap_low = est_domains_low * 0.35 if check_rdap_auto else 0
    rdap_high = est_domains_high * 0.75 if check_rdap_auto else 0

    # If both filters are active, RDAP filters domains first so Wayback checks fewer
    wbm_low_count = int(est_domains_low * 0.45) if (check_rdap_auto and check_wbm_auto) else est_domains_low
    wbm_high_count = int(est_domains_high * 0.85) if (check_rdap_auto and check_wbm_auto) else est_domains_high

    # Wayback is paced at >=0.6s per request (~0.75-1.25s/domain effective)
    wbm_low = wbm_low_count * 0.75 if check_wbm_auto else 0
    wbm_high = wbm_high_count * 1.25 if check_wbm_auto else 0

    checks = []
    if check_rdap_auto:
        checks.append("Registration Date (RDAP)")
    if check_wbm_auto:
        checks.append("Wayback Machine")
    note = f"Includes automatic {' + '.join(checks)} checks in parallel (~{est_domains_low}–{est_domains_high} est. domains)."
    if check_rdap_auto and check_wbm_auto:
        return fetch_low + max(rdap_low, wbm_low), fetch_high + max(rdap_high, wbm_high), note
    return fetch_low + rdap_low + wbm_low, fetch_high + rdap_high + wbm_high, note


def fetch_namecheap_keyword_page(keyword, tlds, min_price, max_price, no_numbers, no_hyphens, page=1):
    filter_obj = {
        "price": {"min": min_price, "max": max_price},
        "keywords": keyword,
    }
    clean_tlds = [normalize_tld_token(t) for t in tlds if normalize_tld_token(t)]
    if clean_tlds:
        filter_obj["tld"] = ",".join(clean_tlds)
    if no_numbers:
        filter_obj["noNumbers"] = True
    if no_hyphens:
        filter_obj["noHyphens"] = True

    payload = {
        "operationName": "BuyNowTable",
        "variables": {
            "filter": filter_obj,
            "sort": [],
            "page": page,
            "pageSize": 100,
        },
        "extensions": {
            "clientLibrary": {"name": "@apollo/client", "version": "4.1.9"},
            "persistedQuery": {"version": 1, "sha256Hash": QUERY_HASH},
        },
    }

    for attempt in range(3):
        try:
            r = requests.post(GRAPHQL_URL, json=payload, headers=NAMECHEAP_HEADERS, timeout=15)
            if r.status_code == 429:
                time.sleep(6 * (attempt + 1))
                continue
            if r.status_code == 200:
                bin_sales = (r.json().get("data") or {}).get("binSales") or {}
                return bin_sales.get("items") or [], int(bin_sales.get("total") or 0)
            return [], 0
        except Exception:
            time.sleep(2)
    return [], 0


def get_registration_date_rdap(domain):
    """Return exact registration date (ISO YYYY-MM-DD str) via RDAP, or 'N/A'."""
    tld = domain.rsplit(".", 1)[-1].lower() if "." in domain else ""
    urls = [f"https://rdap.org/domain/{domain}"]
    if tld == "com":
        urls.insert(0, f"https://rdap.verisign.com/com/v1/domain/{domain}")
    elif tld == "net":
        urls.insert(0, f"https://rdap.verisign.com/net/v1/domain/{domain}")
    elif tld == "org":
        urls.insert(0, f"https://rdap.publicinterestregistry.org/rdap/domain/{domain}")

    for url in urls:
        try:
            r = requests.get(url, headers=RDAP_HEADERS, timeout=10)
            if r.status_code != 200:
                continue
            for ev in r.json().get("events", []):
                if ev.get("eventAction") == "registration" and ev.get("eventDate"):
                    return datetime.date.fromisoformat(ev["eventDate"][:10]).isoformat()
        except Exception:
            continue
    return NO_DATE


def _pace_wayback(min_interval=0.6):
    """Light rate pacing to avoid Wayback Machine 429 bot-traffic blocks."""
    global _last_wayback_call
    with _wayback_lock:
        now = time.monotonic()
        wait = min_interval - (now - _last_wayback_call)
        if wait > 0:
            time.sleep(wait)
        _last_wayback_call = time.monotonic()


def _wayback_available_fallback(domain):
    """Fallback to Wayback availability API if CDX fails or is rate-limited."""
    try:
        _pace_wayback(0.5)
        r = requests.get(
            "https://archive.org/wayback/available",
            params={"url": domain},
            headers=WAYBACK_HEADERS,
            timeout=12,
        )
        if r.status_code == 200 and r.text.strip():
            closest = (r.json().get("archived_snapshots") or {}).get("closest")
            if closest and closest.get("available"):
                return "1+"
            return "0"
    except Exception:
        pass
    return None


def get_wayback_snapshots(domain):
    """Fetch Wayback Machine snapshot count as a string with proper User-Agent, pacing, and retries."""
    cdx_url = "https://web.archive.org/cdx/search/cdx"
    params = {
        "url": domain,
        "output": "json",
        "fl": "timestamp",
        "limit": 10,
    }
    last_status = None

    for attempt in range(3):
        try:
            _pace_wayback(0.6)
            r = requests.get(cdx_url, params=params, headers=WAYBACK_HEADERS, timeout=(10, 20))
            last_status = r.status_code
            if r.status_code in (429, 503):
                retry_after = r.headers.get("Retry-After", "")
                wait = int(retry_after) if retry_after.isdigit() else 3 * (attempt + 1)
                time.sleep(min(wait, 15))
                continue
            if r.status_code == 200:
                body = r.text.strip()
                if not body:
                    return "0"
                data = r.json()
                if not isinstance(data, list) or len(data) <= 1:
                    return "0"
                count = len(data) - 1
                return "10+" if count >= 10 else str(count)
            break
        except requests.exceptions.Timeout:
            last_status = "Timeout"
            time.sleep(2 * (attempt + 1))
        except Exception:
            last_status = "Request Error"
            break

    fallback = _wayback_available_fallback(domain)
    if fallback is not None:
        return fallback

    if last_status == 429:
        return "Rate Limited (429)"
    if last_status == "Timeout":
        return "Timeout"
    if isinstance(last_status, int):
        return f"HTTP {last_status}"
    return "Error"


def matches_registration_filter(reg_date_str, mode, start_date, end_date):
    if mode == "Any":
        return True
    if not reg_date_str or reg_date_str in (NOT_CHECKED, NO_DATE):
        return False
    try:
        d = datetime.date.fromisoformat(reg_date_str[:10])
    except ValueError:
        return False
    if mode == "From":
        return d >= start_date
    if mode == "Up to":
        return d <= end_date
    if mode == "Between":
        return start_date <= d <= end_date
    return True


def history_sort_key(val):
    s = str(val).strip()
    if s.isdigit():
        return (2, int(s))
    if s.endswith("+") and s[:-1].isdigit():
        return (2, int(s[:-1]) + 0.5)
    return (0, -1)


LIVE_TABLE_COLS = [
    "Domain",
    "Price ($)",
    "Niche",
    "Keyword",
    "Registration Date",
    "History (Snapshots)",
    "Wayback Link",
    "Buy Link",
]

LIVE_COLUMN_CONFIG = {
    "Domain": st.column_config.TextColumn("Domain"),
    "Price ($)": st.column_config.NumberColumn("Price ($)", format="$%.2f"),
    "Niche": st.column_config.TextColumn("Category"),
    "Keyword": st.column_config.TextColumn("Keyword"),
    "Registration Date": st.column_config.TextColumn("Registration Date"),
    "History (Snapshots)": st.column_config.TextColumn("History (Snapshots)"),
    "Wayback Link": st.column_config.LinkColumn("Wayback", display_text="View"),
    "Buy Link": st.column_config.LinkColumn("Action", display_text="Buy Now"),
}


def render_live_table(slot, rows):
    if slot is None:
        return
    live_df = pd.DataFrame(rows)[LIVE_TABLE_COLS] if rows else pd.DataFrame(columns=LIVE_TABLE_COLS)
    slot.dataframe(
        live_df,
        width="stretch",
        height=420,
        hide_index=True,
        column_config=LIVE_COLUMN_CONFIG,
    )


def run_rdap_batch(
    domains,
    progress_label="Checking Registration Dates (RDAP)",
    match_fn=None,
    row_lookup=None,
    live_table_slot=None,
):
    """Run RDAP checks with progress bar, live ETA, and optional live streaming table."""
    results = {}
    total = len(domains)
    if total == 0:
        return results

    progress = st.progress(0.0, text=f"{progress_label}: 0/{total}...")
    live_rows = []
    if live_table_slot is not None and match_fn is not None:
        render_live_table(live_table_slot, live_rows)
    start_ts = time.monotonic()
    matched = 0

    with ThreadPoolExecutor(max_workers=3) as ex:
        futures = {ex.submit(get_registration_date_rdap, d): d for d in domains}
        for done, fut in enumerate(as_completed(futures), start=1):
            domain = futures[fut]
            val = fut.result()
            results[domain] = val
            if match_fn is not None and match_fn(val):
                matched += 1
                if live_table_slot is not None and row_lookup is not None and domain in row_lookup:
                    row = dict(row_lookup[domain])
                    row["Registration Date"] = val
                    live_rows.append(row)
                    render_live_table(live_table_slot, live_rows)
            elapsed = time.monotonic() - start_ts
            eta = (elapsed / done) * (total - done)
            extra = f" | Matched: {matched}/{done}" if match_fn is not None else ""
            progress.progress(
                done / total,
                text=f"{progress_label}: {done}/{total} ({domain}){extra} — est. {format_duration(eta)} left",
            )

    progress.empty()
    return results


def run_wayback_batch(
    domains,
    progress_label="Checking Wayback Machine",
    match_fn=None,
    row_lookup=None,
    live_table_slot=None,
):
    """Run paced Wayback checks with progress bar, live ETA, and optional live streaming table."""
    results = {}
    total = len(domains)
    if total == 0:
        return results

    progress = st.progress(0.0, text=f"{progress_label}: 0/{total}...")
    live_rows = []
    if live_table_slot is not None and match_fn is not None:
        render_live_table(live_table_slot, live_rows)
    start_ts = time.monotonic()
    matched = 0

    with ThreadPoolExecutor(max_workers=2) as ex:
        futures = {ex.submit(get_wayback_snapshots, d): d for d in domains}
        for done, fut in enumerate(as_completed(futures), start=1):
            domain = futures[fut]
            val = fut.result()
            results[domain] = val
            if match_fn is not None and match_fn(val):
                matched += 1
                if live_table_slot is not None and row_lookup is not None and domain in row_lookup:
                    row = dict(row_lookup[domain])
                    row["History (Snapshots)"] = val
                    live_rows.append(row)
                    render_live_table(live_table_slot, live_rows)
            elapsed = time.monotonic() - start_ts
            eta = (elapsed / done) * (total - done)
            extra = f" | Matched: {matched}/{done}" if match_fn is not None else ""
            progress.progress(
                done / total,
                text=f"{progress_label}: {done}/{total} ({domain}){extra} — est. {format_duration(eta)} left",
            )

    progress.empty()
    return results


def run_parallel_checks(rdap_domains, wbm_domains):
    """Run RDAP and Wayback checks simultaneously with two independent progress bars."""
    rdap_results = {}
    wbm_results = {}
    total_rdap = len(rdap_domains)
    total_wbm = len(wbm_domains)
    if total_rdap == 0 and total_wbm == 0:
        return rdap_results, wbm_results

    rdap_bar = st.progress(0.0, text=f"RDAP (Registration Date): 0/{total_rdap}...") if total_rdap else None
    wbm_bar = st.progress(0.0, text=f"Wayback Machine: 0/{total_wbm}...") if total_wbm else None
    start_ts = time.monotonic()

    with ThreadPoolExecutor(max_workers=3) as rdap_ex, ThreadPoolExecutor(max_workers=2) as wbm_ex:
        pending_rdap = {rdap_ex.submit(get_registration_date_rdap, d): d for d in rdap_domains}
        pending_wbm = {wbm_ex.submit(get_wayback_snapshots, d): d for d in wbm_domains}
        rdap_done = 0
        wbm_done = 0

        while pending_rdap or pending_wbm:
            active = set(pending_rdap.keys()) | set(pending_wbm.keys())
            done_futs, _ = wait(active, return_when=FIRST_COMPLETED)
            elapsed = time.monotonic() - start_ts
            rdap_updated = False
            wbm_updated = False

            for fut in done_futs:
                if fut in pending_rdap:
                    d = pending_rdap.pop(fut)
                    rdap_results[d] = fut.result()
                    rdap_done += 1
                    rdap_updated = True
                elif fut in pending_wbm:
                    d = pending_wbm.pop(fut)
                    wbm_results[d] = fut.result()
                    wbm_done += 1
                    wbm_updated = True

            if rdap_bar and rdap_updated:
                if rdap_done < total_rdap:
                    eta = (elapsed / rdap_done) * (total_rdap - rdap_done)
                    rdap_bar.progress(
                        rdap_done / total_rdap,
                        text=f"RDAP (Registration Date): {rdap_done}/{total_rdap} — est. {format_duration(eta)} left",
                    )
                else:
                    rdap_bar.progress(1.0, text=f"RDAP (Registration Date): {rdap_done}/{total_rdap} — Done")

            if wbm_bar and wbm_updated:
                if wbm_done < total_wbm:
                    eta = (elapsed / wbm_done) * (total_wbm - wbm_done)
                    wbm_bar.progress(
                        wbm_done / total_wbm,
                        text=f"Wayback Machine: {wbm_done}/{total_wbm} — est. {format_duration(eta)} left",
                    )
                else:
                    wbm_bar.progress(1.0, text=f"Wayback Machine: {wbm_done}/{total_wbm} — Done")

    if rdap_bar:
        rdap_bar.empty()
    if wbm_bar:
        wbm_bar.empty()
    return rdap_results, wbm_results


def run_pipelined_filter_checks(domains, rdap_match_fn, wbm_match_fn, row_lookup=None, live_table_slot=None):
    """Stream domains passing RDAP directly into Wayback with two independent bars and live results table."""
    rdap_results = {}
    wbm_results = {}
    total = len(domains)
    if total == 0:
        return rdap_results, wbm_results

    rdap_bar = st.progress(0.0, text=f"RDAP (Registration Date): 0/{total}...")
    wbm_bar = st.progress(0.0, text="Wayback Machine: waiting for domains passing RDAP...")
    live_rows = []
    if live_table_slot is not None:
        render_live_table(live_table_slot, live_rows)
    start_ts = time.monotonic()
    wbm_start_ts = None

    with ThreadPoolExecutor(max_workers=3) as rdap_ex, ThreadPoolExecutor(max_workers=2) as wbm_ex:
        pending_rdap = {rdap_ex.submit(get_registration_date_rdap, d): d for d in domains}
        pending_wbm = {}
        rdap_done = 0
        rdap_passed = 0
        wbm_done = 0
        wbm_matched = 0

        while pending_rdap or pending_wbm:
            active = set(pending_rdap.keys()) | set(pending_wbm.keys())
            done_futs, _ = wait(active, return_when=FIRST_COMPLETED)
            elapsed = time.monotonic() - start_ts

            for fut in done_futs:
                if fut in pending_rdap:
                    d = pending_rdap.pop(fut)
                    val = fut.result()
                    rdap_results[d] = val
                    rdap_done += 1
                    if rdap_match_fn(val):
                        rdap_passed += 1
                        if wbm_start_ts is None:
                            wbm_start_ts = time.monotonic()
                        pending_wbm[wbm_ex.submit(get_wayback_snapshots, d)] = d
                elif fut in pending_wbm:
                    d = pending_wbm.pop(fut)
                    val = fut.result()
                    wbm_results[d] = val
                    wbm_done += 1
                    if wbm_match_fn(val):
                        wbm_matched += 1
                        if live_table_slot is not None and row_lookup is not None and d in row_lookup:
                            row = dict(row_lookup[d])
                            row["Registration Date"] = rdap_results.get(d, NOT_CHECKED)
                            row["History (Snapshots)"] = val
                            live_rows.append(row)
                            render_live_table(live_table_slot, live_rows)

            if rdap_done < total:
                rdap_eta = (elapsed / rdap_done) * (total - rdap_done)
                rdap_bar.progress(
                    rdap_done / total,
                    text=(
                        f"RDAP (Registration Date): {rdap_done}/{total} (passed {rdap_passed}) "
                        f"— est. {format_duration(rdap_eta)} left"
                    ),
                )
            else:
                rdap_bar.progress(
                    1.0,
                    text=f"RDAP (Registration Date): {rdap_done}/{total} (passed {rdap_passed}) — Done",
                )

            if rdap_passed == 0:
                if pending_rdap:
                    wbm_bar.progress(0.0, text="Wayback Machine: waiting for domains passing RDAP...")
                else:
                    wbm_bar.progress(1.0, text="Wayback Machine: 0/0 — No domains passed RDAP")
            else:
                wbm_frac = min(1.0, wbm_done / rdap_passed)
                if pending_rdap:
                    wbm_bar.progress(
                        wbm_frac,
                        text=(
                            f"Wayback Machine: {wbm_done}/{rdap_passed} checked (matched {wbm_matched}) "
                            f"— queue growing as RDAP finishes"
                        ),
                    )
                elif wbm_done < rdap_passed and wbm_start_ts is not None:
                    wbm_elapsed = time.monotonic() - wbm_start_ts
                    wbm_eta = (wbm_elapsed / max(wbm_done, 1)) * (rdap_passed - wbm_done)
                    wbm_bar.progress(
                        wbm_frac,
                        text=(
                            f"Wayback Machine: {wbm_done}/{rdap_passed} checked (matched {wbm_matched}) "
                            f"— est. {format_duration(wbm_eta)} left"
                        ),
                    )
                else:
                    wbm_bar.progress(
                        1.0,
                        text=f"Wayback Machine: {wbm_done}/{rdap_passed} (matched {wbm_matched}) — Done",
                    )

    rdap_bar.empty()
    wbm_bar.empty()
    return rdap_results, wbm_results


def apply_check_results(df, rdap_map=None, wbm_map=None):
    updated = df.copy()
    if rdap_map:
        updated["Registration Date"] = updated.apply(
            lambda row: rdap_map.get(row["Domain"], row["Registration Date"]),
            axis=1,
        )
    if wbm_map:
        updated["History (Snapshots)"] = updated.apply(
            lambda row: wbm_map.get(row["Domain"], row["History (Snapshots)"]),
            axis=1,
        )
    return updated


def invalidate_table_view():
    st.session_state.table_view_sig = None
    st.session_state.table_editor_df = None


def init_state():
    defaults = {
        "results_df": None,
        "search_summary": None,
        "no_numbers": True,
        "no_hyphens": False,
        "no_wbm_snapshots": False,
        "niches": dict(DEFAULT_NICHES),
        "niche_enabled": {k: True for k in DEFAULT_NICHES},
        "niche_keywords": dict(DEFAULT_NICHES),
        "selected_domains": set(),
        "data_version": 0,
        "table_view_sig": None,
        "table_editor_df": None,
        "table_editor_version": 0,
        "add_niche_msg": None,
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val


init_state()

# ================= HEADER =================
st.markdown("""
<div class="nc-header">
    <span class="nc-badge">BUY NOW</span>
    <h1 class="nc-title">Namecheap Market — Domain Hunter</h1>
</div>
""", unsafe_allow_html=True)

# ================= MARKET FILTERS =================
tld_options = load_tld_options()

with st.container(border=True):
    st.markdown("**Market Filters**")

    # Row 1: TLD, Price, Toggle Buttons
    c1, c2, c3, c4, c5, c6 = st.columns([2.2, 0.85, 0.85, 1.0, 1.0, 1.25])
    with c1:
        selected_tlds = st.multiselect(
            "TLD (add one or more, empty = all)",
            options=tld_options,
            default=[".com"],
            accept_new_options=True,
            filter_mode="fuzzy",
            placeholder="Search & add TLDs (e.g. .com, .ai, .io)...",
            key="tld_multiselect",
        )
    with c2:
        min_price = st.number_input("Min Price ($)", min_value=0, max_value=10000, value=0, step=5)
    with c3:
        max_price = st.number_input("Max Price ($)", min_value=5, max_value=50000, value=50, step=5)
    with c4:
        st.markdown('<div class="nc-filter-label">&nbsp;</div>', unsafe_allow_html=True)
        if st.button(
            "✓ No Numbers" if st.session_state.no_numbers else "No Numbers",
            type="primary" if st.session_state.no_numbers else "secondary",
            use_container_width=True,
            key="toggle_no_numbers",
            help="Exclude domains containing digits (0-9)",
        ):
            st.session_state.no_numbers = not st.session_state.no_numbers
            st.rerun()
    with c5:
        st.markdown('<div class="nc-filter-label">&nbsp;</div>', unsafe_allow_html=True)
        if st.button(
            "✓ No Hyphens" if st.session_state.no_hyphens else "No Hyphens",
            type="primary" if st.session_state.no_hyphens else "secondary",
            use_container_width=True,
            key="toggle_no_hyphens",
            help="Exclude domains containing hyphens (-)",
        ):
            st.session_state.no_hyphens = not st.session_state.no_hyphens
            st.rerun()
    with c6:
        st.markdown('<div class="nc-filter-label">&nbsp;</div>', unsafe_allow_html=True)
        if st.button(
            "✓ No WBM Snapshots" if st.session_state.no_wbm_snapshots else "No WBM Snapshots",
            type="primary" if st.session_state.no_wbm_snapshots else "secondary",
            use_container_width=True,
            key="toggle_no_wbm",
            help="When active, automatically checks Wayback Machine during search and keeps only domains with 0 snapshots",
        ):
            st.session_state.no_wbm_snapshots = not st.session_state.no_wbm_snapshots
            st.rerun()

    # Row 2: Registration Date Filter
    r2c1, r2c2, r2c3, r2c4, r2c5 = st.columns([1.2, 0.95, 1.05, 0.95, 1.05])
    with r2c1:
        reg_mode = st.selectbox(
            "Registration Date",
            options=["Any", "From", "Up to", "Between"],
            index=0,
            key="reg_mode",
            help="When set to 'From', 'Up to', or 'Between', RDAP registration dates are checked automatically during search.",
        )

    reg_start_date = None
    reg_end_date = None
    reg_range_valid = True

    if reg_mode == "Any":
        with r2c2:
            st.markdown('<div class="nc-filter-label">&nbsp;</div>', unsafe_allow_html=True)
            st.caption("No date limit — RDAP can still be checked in the table.")

    if reg_mode in ("From", "Between"):
        default_from_year = max(2015, CURRENT_YEAR - 10)
        with r2c2:
            from_year = st.selectbox("From Year", YEAR_OPTIONS, index=YEAR_OPTIONS.index(default_from_year), key="reg_from_year")
        with r2c3:
            from_month = st.selectbox(
                "From Month",
                MONTH_OPTIONS,
                format_func=lambda m: MONTH_LABELS[m],
                index=0,
                key="reg_from_month",
            )
        reg_start_date = datetime.date(from_year, from_month, 1)

    if reg_mode == "Up to":
        default_to_year = min(2020, CURRENT_YEAR)
        with r2c2:
            to_year = st.selectbox("Up to Year", YEAR_OPTIONS, index=YEAR_OPTIONS.index(default_to_year), key="reg_upto_year")
        with r2c3:
            to_month = st.selectbox(
                "Up to Month",
                MONTH_OPTIONS,
                format_func=lambda m: MONTH_LABELS[m],
                index=11,
                key="reg_upto_month",
            )
        last_day = calendar.monthrange(to_year, to_month)[1]
        reg_end_date = datetime.date(to_year, to_month, last_day)

    if reg_mode == "Between":
        with r2c4:
            to_year = st.selectbox("To Year", YEAR_OPTIONS, index=0, key="reg_to_year")
        with r2c5:
            to_month = st.selectbox(
                "To Month",
                MONTH_OPTIONS,
                format_func=lambda m: MONTH_LABELS[m],
                index=11,
                key="reg_to_month",
            )
        last_day = calendar.monthrange(to_year, to_month)[1]
        reg_end_date = datetime.date(to_year, to_month, last_day)
        if reg_start_date > reg_end_date:
            reg_range_valid = False
            st.warning("Registration Date range is invalid: 'From' must be earlier than or equal to 'To'.")

# ================= EDITABLE KEYWORDS PANEL =================
with st.expander("Search Keywords by Category (Click to Edit)", expanded=True):
    st.caption("Edit, add, or remove comma-separated keywords for each category. Uncheck a category to skip it, or add a new category below.")

    active_keywords = []
    niche_names = list(st.session_state.niches.keys())

    if niche_names:
        niche_cols = st.columns(2)
        for idx, niche in enumerate(niche_names):
            with niche_cols[idx % 2]:
                enabled = st.checkbox(
                    f"**{niche}**",
                    value=st.session_state.niche_enabled.get(niche, True),
                    key=f"enable_cat_{niche}",
                )
                st.session_state.niche_enabled[niche] = enabled

                kw_val = st.text_area(
                    label=f"{niche} keywords",
                    value=st.session_state.niche_keywords.get(niche, ""),
                    height=68,
                    label_visibility="collapsed",
                    key=f"kw_cat_{niche}",
                    disabled=not enabled,
                )
                st.session_state.niche_keywords[niche] = kw_val

                if enabled and kw_val.strip():
                    for k in kw_val.split(","):
                        if k.strip():
                            active_keywords.append((niche, k.strip().lower()))

    st.markdown("---")
    st.markdown("**Add New Category**")
    with st.form("add_category_form", clear_on_submit=True):
        ac1, ac2, ac3 = st.columns([1.6, 3.2, 1.1])
        with ac1:
            new_cat_name = st.text_input("Category Name", placeholder="e.g., Venture Capital", label_visibility="collapsed")
        with ac2:
            new_cat_kws = st.text_input("Keywords", placeholder="Comma-separated keywords (e.g., vc, seedfund, angel)", label_visibility="collapsed")
        with ac3:
            add_cat_submit = st.form_submit_button("+ Add Category", use_container_width=True)

        if add_cat_submit:
            clean_name = new_cat_name.strip()
            if not clean_name:
                st.session_state.add_niche_msg = ("warning", "Please enter a category name.")
            elif clean_name in st.session_state.niches:
                st.session_state.add_niche_msg = ("warning", f"Category '{clean_name}' already exists.")
            else:
                st.session_state.niches[clean_name] = new_cat_kws.strip()
                st.session_state.niche_enabled[clean_name] = True
                st.session_state.niche_keywords[clean_name] = new_cat_kws.strip()
                st.session_state.add_niche_msg = ("success", f"Added category '{clean_name}'.")
                st.rerun()

    if st.session_state.add_niche_msg:
        level, text = st.session_state.add_niche_msg
        if level == "warning":
            st.warning(text)
        else:
            st.success(text)
        st.session_state.add_niche_msg = None

    custom_kw = st.text_input("Additional Custom Keywords (comma-separated)", placeholder="e.g., partners, group, advisory")
    if custom_kw.strip():
        for k in custom_kw.split(","):
            if k.strip():
                active_keywords.append(("Custom", k.strip().lower()))

    exclude_keywords_raw = st.text_input(
        "Exclude Keywords (filtered before checks, comma-separated)",
        placeholder="e.g., casino, betting, apk, cheap, rental",
        key="upfront_exclude_kw",
    )

# ================= SEARCH BUTTON + ESTIMATE TIME =================
check_rdap_auto = reg_mode != "Any"
check_wbm_auto = st.session_state.no_wbm_snapshots
est_low, est_high, est_note = estimate_search_time(
    len(active_keywords),
    selected_tlds,
    max_price,
    check_rdap_auto,
    check_wbm_auto,
)

exclude_terms_upfront = parse_comma_terms(exclude_keywords_raw)

fetch_col, est_col = st.columns([1.7, 4.3])
with fetch_col:
    fetch_btn = st.button(
        f"Search Namecheap ({len(active_keywords)} keywords)",
        type="primary",
        use_container_width=True,
        disabled=not reg_range_valid,
    )
with est_col:
    if len(active_keywords) == 0:
        est_text = "<strong>Estimated Time:</strong> —"
    else:
        est_text = f"<strong>Estimated Time:</strong> ~{format_duration(est_low)}–{format_duration(est_high)}"
    tld_summary = ", ".join(selected_tlds) if selected_tlds else "All TLDs"
    excl_summary = f" | Excluding: <b>{len(exclude_terms_upfront)}</b> term(s)" if exclude_terms_upfront else ""
    if reg_mode == "From":
        reg_summary = f"From {reg_start_date.strftime('%Y-%m')}"
    elif reg_mode == "Up to":
        reg_summary = f"Up to {reg_end_date.strftime('%Y-%m')}"
    elif reg_mode == "Between":
        reg_summary = f"{reg_start_date.strftime('%Y-%m')} to {reg_end_date.strftime('%Y-%m')}"
    else:
        reg_summary = "Any"
    st.markdown(
        f'<div class="nc-estimate">{est_text}<br>'
        f'<span style="font-size:0.82rem;color:#555;">{est_note}<br>'
        f'TLDs: <b>{tld_summary}</b> | Price: <b>${min_price}–${max_price}</b> | '
        f'Reg. Date: <b>{reg_summary}</b> | No WBM Snapshots: <b>{"ON" if check_wbm_auto else "OFF"}</b>'
        f'{excl_summary}</span></div>',
        unsafe_allow_html=True,
    )

# ================= RUN SEARCH (+ AUTOMATIC PRE-FILTER CHECKS IF ACTIVE) =================
if fetch_btn:
    if not active_keywords:
        st.warning("Please enable at least one category or enter custom keywords.")
    elif min_price > max_price:
        st.warning("Min Price cannot be greater than Max Price.")
    else:
        domains_map = {}
        seen_unique = set()
        excluded_kw_count = 0
        progress = st.progress(0.0, text="Fetching domains from Namecheap Market...")
        total_kws = len(active_keywords)

        for kw_idx, (niche, kw) in enumerate(active_keywords):
            page = 1
            while page <= MAX_PAGES_PER_KEYWORD:
                frac = (kw_idx + (page - 1) / MAX_PAGES_PER_KEYWORD) / total_kws
                progress.progress(
                    min(frac, 0.99),
                    text=(
                        f"Fetching '{kw}' ({niche}) — Page {page} ({kw_idx + 1}/{total_kws}) | "
                        f"Unique domains: {len(domains_map)}"
                    ),
                )
                items, total_count = fetch_namecheap_keyword_page(
                    kw,
                    selected_tlds,
                    min_price,
                    max_price,
                    st.session_state.no_numbers,
                    st.session_state.no_hyphens,
                    page,
                )
                for it in items:
                    name = it["product"]["name"].lower()
                    if st.session_state.no_hyphens and "-" in name:
                        continue
                    is_new_unique = name not in seen_unique
                    seen_unique.add(name)
                    if exclude_terms_upfront and any(term in name for term in exclude_terms_upfront):
                        if is_new_unique:
                            excluded_kw_count += 1
                        continue
                    if name not in domains_map:
                        domains_map[name] = {
                            "Domain": name,
                            "Price ($)": float(it["price"]),
                            "Niche": niche,
                            "Keyword": kw,
                            "Registration Date": NOT_CHECKED,
                            "History (Snapshots)": NOT_CHECKED,
                            "Wayback Link": f"https://web.archive.org/web/*/{name}",
                            "Buy Link": f"https://www.namecheap.com/market/buynow/{name}/",
                        }
                    else:
                        existing_niches = [x.strip() for x in domains_map[name]["Niche"].split(",")]
                        if niche not in existing_niches:
                            domains_map[name]["Niche"] += f", {niche}"
                        existing_kws = [x.strip() for x in domains_map[name]["Keyword"].split(",")]
                        if kw not in existing_kws:
                            domains_map[name]["Keyword"] += f", {kw}"

                if len(items) < 100 or (total_count and page * 100 >= total_count):
                    break
                page += 1
                time.sleep(0.8)
            time.sleep(0.6)

        progress.empty()

        raw_found_count = len(seen_unique)
        df = pd.DataFrame(list(domains_map.values()))
        rdap_dropped_count = 0
        wbm_dropped_count = 0
        wbm_error_count = 0

        # Live streaming results table shown right below the progress bars while checks run
        live_header = st.empty()
        live_bars_box = st.container()
        live_table_slot = st.empty()

        # Run RDAP & Wayback in parallel: when both filters are active, domains passing
        # RDAP stream immediately into Wayback (zero wasted Wayback calls + true parallelism).
        if not df.empty and check_rdap_auto and check_wbm_auto:
            live_header.subheader("Live Matching Results (updating as checks complete)")
            with live_bars_box:
                rdap_map, wbm_map = run_pipelined_filter_checks(
                    df["Domain"].tolist(),
                    rdap_match_fn=lambda d: matches_registration_filter(d, reg_mode, reg_start_date, reg_end_date),
                    wbm_match_fn=lambda v: str(v) == "0",
                    row_lookup=domains_map,
                    live_table_slot=live_table_slot,
                )
            df = apply_check_results(df, rdap_map=rdap_map, wbm_map=wbm_map)

            before_rdap = len(df)
            keep_rdap = df["Registration Date"].apply(
                lambda d: matches_registration_filter(d, reg_mode, reg_start_date, reg_end_date)
            )
            df = df[keep_rdap].copy()
            rdap_dropped_count = before_rdap - len(df)

            before_wbm = len(df)
            is_zero = df["History (Snapshots)"] == "0"
            is_error = ~df["History (Snapshots)"].apply(lambda v: str(v).isdigit() or (str(v).endswith("+") and str(v)[:-1].isdigit()))
            wbm_error_count = int(is_error.sum())
            df = df[is_zero].copy()
            wbm_dropped_count = before_wbm - len(df) - wbm_error_count
        elif not df.empty and check_rdap_auto:
            live_header.subheader("Live Matching Results (updating as RDAP checks complete)")
            with live_bars_box:
                rdap_map = run_rdap_batch(
                    df["Domain"].tolist(),
                    progress_label="RDAP (Registration Date)",
                    match_fn=lambda d: matches_registration_filter(d, reg_mode, reg_start_date, reg_end_date),
                    row_lookup=domains_map,
                    live_table_slot=live_table_slot,
                )
            df = apply_check_results(df, rdap_map=rdap_map)
            before = len(df)
            keep_mask = df["Registration Date"].apply(
                lambda d: matches_registration_filter(d, reg_mode, reg_start_date, reg_end_date)
            )
            df = df[keep_mask].copy()
            rdap_dropped_count = before - len(df)
        elif not df.empty and check_wbm_auto:
            live_header.subheader("Live Matching Results (updating as Wayback checks complete)")
            with live_bars_box:
                wbm_map = run_wayback_batch(
                    df["Domain"].tolist(),
                    progress_label="Wayback Machine",
                    match_fn=lambda v: str(v) == "0",
                    row_lookup=domains_map,
                    live_table_slot=live_table_slot,
                )
            df = apply_check_results(df, wbm_map=wbm_map)
            before = len(df)
            is_zero = df["History (Snapshots)"] == "0"
            is_error = ~df["History (Snapshots)"].apply(lambda v: str(v).isdigit() or (str(v).endswith("+") and str(v)[:-1].isdigit()))
            wbm_error_count = int(is_error.sum())
            df = df[is_zero].copy()
            wbm_dropped_count = before - len(df) - wbm_error_count

        live_header.empty()
        live_table_slot.empty()

        if not df.empty:
            df = df.sort_values(by=["Price ($)", "Domain"]).reset_index(drop=True)

        st.session_state.results_df = df
        st.session_state.selected_domains = set()
        st.session_state.data_version += 1
        invalidate_table_view()

        summary_parts = [f"Found **{raw_found_count}** unique domains"]
        if exclude_terms_upfront:
            summary_parts.append(f"removed **{excluded_kw_count}** via Exclude Keywords")
        if check_rdap_auto:
            summary_parts.append(f"removed **{rdap_dropped_count}** outside Registration Date range")
        if check_wbm_auto:
            summary_parts.append(f"removed **{wbm_dropped_count}** with Wayback snapshots")
            if wbm_error_count:
                summary_parts.append(f"skipped **{wbm_error_count}** due to Wayback error/rate limit")
        summary_parts.append(f"**{len(df)}** final results.")
        st.session_state.search_summary = " → ".join(summary_parts)

# ================= SINGLE UNIFIED RESULTS TABLE =================
if st.session_state.results_df is not None:
    st.divider()
    st.subheader("Results")

    if st.session_state.search_summary:
        st.info(st.session_state.search_summary)

    results_df = st.session_state.results_df
    if results_df.empty:
        st.warning("No domains matched all your filters. Try loosening the filters or keywords and searching again.")
    else:
        available_niches = sorted({
            part.strip()
            for val in results_df["Niche"].dropna().astype(str)
            for part in val.split(",")
            if part.strip()
        })

        f1, f2, f3, f4, f5 = st.columns([2.0, 1.2, 1.5, 1.45, 0.8])
        with f1:
            search_filter = st.text_input("Filter results (domain, category, keyword):", "", key="tbl_search")
        with f2:
            niche_filter = st.selectbox("Category:", ["All"] + available_niches, key="tbl_niche")
        with f3:
            hide_filter = st.text_input("Hide words (comma-separated):", placeholder="e.g., demo, blog", key="tbl_hide")
        with f4:
            sort_col = st.selectbox(
                "Sort by:",
                ["Price ($)", "Domain", "Niche", "Keyword", "Registration Date", "History (Snapshots)", "Select"],
                index=0,
                key="tbl_sort_col",
            )
        with f5:
            sort_dir = st.selectbox("Order:", ["Asc", "Desc"], index=0, key="tbl_sort_dir")

        view_sig = (
            st.session_state.data_version,
            search_filter.strip().lower(),
            niche_filter,
            hide_filter.strip().lower(),
            sort_col,
            sort_dir,
        )

        # Freeze the editor's backing DataFrame between checkbox clicks to avoid
        # Streamlit's double-click reset bug. Only rebuild when data/filter/sort changes.
        if st.session_state.table_view_sig != view_sig or st.session_state.table_editor_df is None:
            vdf = results_df.copy()
            if search_filter.strip():
                q = search_filter.strip().lower()
                mask = (
                    vdf["Domain"].str.lower().str.contains(q, na=False, regex=False)
                    | vdf["Niche"].str.lower().str.contains(q, na=False, regex=False)
                    | vdf["Keyword"].str.lower().str.contains(q, na=False, regex=False)
                )
                vdf = vdf[mask]
            if niche_filter != "All":
                vdf = vdf[vdf["Niche"].apply(lambda x: niche_filter in [p.strip() for p in str(x).split(",")])]
            if hide_filter.strip():
                for bw in parse_comma_terms(hide_filter):
                    vdf = vdf[~vdf["Domain"].str.contains(bw, na=False, regex=False)]

            vdf.insert(0, "Select", vdf["Domain"].isin(st.session_state.selected_domains))
            vdf["Registration Date"] = vdf["Registration Date"].astype(str)
            vdf["History (Snapshots)"] = vdf["History (Snapshots)"].astype(str)

            ascending = sort_dir == "Asc"
            if sort_col == "Select":
                vdf = vdf.sort_values(by=["Select", "Price ($)", "Domain"], ascending=[ascending, True, True])
            elif sort_col == "History (Snapshots)":
                vdf["_sort_hist"] = vdf["History (Snapshots)"].apply(history_sort_key)
                vdf = vdf.sort_values(by=["_sort_hist", "Domain"], ascending=[ascending, True]).drop(columns=["_sort_hist"])
            elif sort_col == "Registration Date":
                vdf["_sort_reg"] = pd.to_datetime(vdf["Registration Date"], errors="coerce")
                vdf = vdf.sort_values(
                    by=["_sort_reg", "Domain"],
                    ascending=[ascending, True],
                    na_position="last",
                ).drop(columns=["_sort_reg"])
            else:
                vdf = vdf.sort_values(by=[sort_col, "Domain"], ascending=[ascending, True])

            vdf = vdf[
                [
                    "Select",
                    "Domain",
                    "Price ($)",
                    "Niche",
                    "Keyword",
                    "Registration Date",
                    "History (Snapshots)",
                    "Wayback Link",
                    "Buy Link",
                ]
            ].reset_index(drop=True)
            st.session_state.table_editor_df = vdf
            st.session_state.table_view_sig = view_sig
            st.session_state.table_editor_version += 1

        editor_key = f"unified_table_{st.session_state.table_editor_version}"
        edited_df = st.data_editor(
            st.session_state.table_editor_df,
            key=editor_key,
            width="stretch",
            height=480,
            hide_index=True,
            column_config={
                "Select": st.column_config.CheckboxColumn("Select", default=False),
                "Domain": st.column_config.TextColumn("Domain"),
                "Price ($)": st.column_config.NumberColumn("Price ($)", format="$%.2f"),
                "Niche": st.column_config.TextColumn("Category"),
                "Keyword": st.column_config.TextColumn("Keyword"),
                "Registration Date": st.column_config.TextColumn("Registration Date"),
                "History (Snapshots)": st.column_config.TextColumn("History (Snapshots)"),
                "Wayback Link": st.column_config.LinkColumn("Wayback", display_text="View"),
                "Buy Link": st.column_config.LinkColumn("Action", display_text="Buy Now"),
            },
            disabled=[
                "Domain",
                "Price ($)",
                "Niche",
                "Keyword",
                "Registration Date",
                "History (Snapshots)",
                "Wayback Link",
                "Buy Link",
            ],
        )

        # Sync selection by Domain name (immune to sorting & never mutates editor_df).
        if not edited_df.empty:
            checked_in_view = set(edited_df.loc[edited_df["Select"] == True, "Domain"].tolist())
            unchecked_in_view = set(edited_df.loc[edited_df["Select"] == False, "Domain"].tolist())
            st.session_state.selected_domains = (st.session_state.selected_domains | checked_in_view) - unchecked_in_view

        selected_list = results_df[results_df["Domain"].isin(st.session_state.selected_domains)]["Domain"].tolist()
        selected_count = len(selected_list)
        visible_df = st.session_state.table_editor_df
        unchecked_rdap_all = results_df[results_df["Registration Date"] == NOT_CHECKED]["Domain"].tolist()
        unchecked_wbm_all = results_df[results_df["History (Snapshots)"] == NOT_CHECKED]["Domain"].tolist()
        unchecked_any_count = len(set(unchecked_rdap_all) | set(unchecked_wbm_all))

        st.caption(
            f"Showing **{len(visible_df)}** of **{len(results_df)}** domains | "
            f"**{selected_count}** selected | "
            f"Unchecked: **{len(unchecked_rdap_all)}** Reg. Date, **{len(unchecked_wbm_all)}** Wayback"
        )

        # Action Buttons directly for the unified table
        ab1, ab2, ab3, ab4, ab5 = st.columns([1.5, 1.3, 1.3, 1.45, 1.35])
        with ab1:
            check_both_btn = st.button(
                f"Check Selected ({selected_count})",
                type="primary",
                disabled=selected_count == 0,
                use_container_width=True,
                help="Run both Registration Date (RDAP) and Wayback Machine checks on selected rows",
            )
        with ab2:
            check_rdap_btn = st.button(
                f"Check Reg. Date ({selected_count})",
                disabled=selected_count == 0,
                use_container_width=True,
                help="Check Registration Date (RDAP) only for selected rows",
            )
        with ab3:
            check_wbm_btn = st.button(
                f"Check Wayback ({selected_count})",
                disabled=selected_count == 0,
                use_container_width=True,
                help="Check Wayback Machine snapshots only for selected rows",
            )
        with ab4:
            check_all_unchecked_btn = st.button(
                f"Check All Unchecked ({unchecked_any_count})",
                disabled=unchecked_any_count == 0,
                use_container_width=True,
                help="Check Registration Date and/or Wayback for every row that still says 'Not checked'",
            )
        with ab5:
            export_df = visible_df.drop(columns=["Select"]).copy()
            buffer = io.BytesIO()
            with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
                export_df.to_excel(writer, index=False, sheet_name="Domains")
            st.download_button(
                label="Download Excel (.xlsx)",
                data=buffer.getvalue(),
                file_name="namecheap_domains.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )

        rdap_targets = []
        wbm_targets = []
        if check_both_btn:
            rdap_targets = selected_list
            wbm_targets = selected_list
        elif check_rdap_btn:
            rdap_targets = selected_list
        elif check_wbm_btn:
            wbm_targets = selected_list
        elif check_all_unchecked_btn:
            rdap_targets = unchecked_rdap_all
            wbm_targets = unchecked_wbm_all

        if rdap_targets and wbm_targets:
            rdap_map, wbm_map = run_parallel_checks(rdap_targets, wbm_targets)
            st.session_state.results_df = apply_check_results(
                st.session_state.results_df,
                rdap_map=rdap_map,
                wbm_map=wbm_map,
            )
            st.session_state.data_version += 1
            invalidate_table_view()
            st.rerun()
        elif rdap_targets or wbm_targets:
            rdap_map = run_rdap_batch(rdap_targets) if rdap_targets else None
            wbm_map = run_wayback_batch(wbm_targets) if wbm_targets else None
            st.session_state.results_df = apply_check_results(
                st.session_state.results_df,
                rdap_map=rdap_map,
                wbm_map=wbm_map,
            )
            st.session_state.data_version += 1
            invalidate_table_view()
            st.rerun()
