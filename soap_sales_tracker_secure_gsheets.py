"""
Mella Soap & Detergent: Sales & Inventory Management System
Streamlit app backed by Google Sheets. Four role-based logins.

Put the theme file at .streamlit/config.toml (provided alongside this script).
"""

import hmac
import io
import time
from datetime import date, datetime

import gspread
import pandas as pd
import streamlit as st
from google.oauth2.service_account import Credentials

st.set_page_config(page_title="Mella Soap & Detergent", page_icon="🧼",
                   layout="wide", initial_sidebar_state="expanded")

# ---------------------------------------------------------------------------
# THEME: aqua background, deep-teal sidebar, white cards
# ---------------------------------------------------------------------------
st.markdown("""
<style>
  .stApp { background: linear-gradient(180deg, #DDF0F2 0, #F4F8F9 340px); }
  .block-container { padding-top: 2rem; max-width: 1180px; }
  #MainMenu, footer { visibility: hidden; }
  section[data-testid="stSidebar"] { background: linear-gradient(180deg, #0B3C49, #0A2E38); }
  section[data-testid="stSidebar"] * { color: #E6F3F4; }
  section[data-testid="stSidebar"] .stButton > button {
      background: rgba(255,255,255,.08); border: 1px solid rgba(255,255,255,.18); }
  section[data-testid="stSidebar"] .stButton > button:hover { background: rgba(255,255,255,.16); }
  .stButton > button, .stFormSubmitButton > button, .stDownloadButton > button {
      width: 100%; min-height: 2.75rem; font-weight: 600; border-radius: 10px; }
  div[data-testid="stMetric"] { background: #fff; border: 1px solid #D5E6E9; border-radius: 14px;
      padding: .9rem 1rem; box-shadow: 0 1px 2px rgba(11,60,73,.06); }
  div[data-testid="stVerticalBlockBorderWrapper"] { background: #fff; border-radius: 14px; }
  .page-head h1 { margin: 0; font-size: 1.7rem; color: #0B3C49; }
  .page-head p { margin: .15rem 0 1.2rem; color: #4F6F78; }
  .brand { font-weight: 700; font-size: 1.15rem; }
  .pill { display: inline-block; padding: .15rem .7rem; border-radius: 99px; font-weight: 600; font-size: .85rem; }
  .pill.ok { background: #DDF3E8; color: #146C43; }
  .pill.bad { background: #FBE3E1; color: #A4281F; }
  .pill.warn { background: #FFF0D0; color: #8A5A00; }
  @media (max-width: 640px) { .page-head h1 { font-size: 1.35rem; } .block-container { padding-top: 1rem; } }
</style>
""", unsafe_allow_html=True)

SHEET_SALES, SHEET_INVENTORY, SHEET_SETTINGS = "Sales_Tracker", "Inventory_Dispatch", "System_Settings"

SALES_COLUMNS = ["Sales Date", "Truck Code", "Received 200g Ctn", "Received 100g Ctn",
                 "Sold 200g Ctn", "Sold 100g Ctn", "Total Sales ETB", "Deposited ETB",
                 "Bank Name", "Variance ETB", "Status", "Remarks"]
INVENTORY_COLUMNS = ["Date", "Select Truck", "200g Cartons Sent", "100g Cartons Sent", "Remarks"]

ROLES = {
    "Executive Dashboard": {"icon": "📈", "secret_key": "PASSWORD_EXEC", "default": "exec123"},
    "Inventory Dispatch Department": {"icon": "🏭", "secret_key": "PASSWORD_INV", "default": "inv123"},
    "Sales Department (Robel)": {"icon": "💰", "secret_key": "PASSWORD_ROBEL", "default": "robel123"},
    "System Settings & Data Audit": {"icon": "⚙️", "secret_key": "PASSWORD_SETTINGS", "default": "settings123"},
}

DEFAULT_PRICE_200G, DEFAULT_PRICE_100G = 1800.0, 1750.0
DEFAULT_TRUCKS = ["TRUCK-01 (Aklilu Assefa)", "TRUCK-02 (Zemen)"]
DEFAULT_BANKS = ["Commercial Bank of Ethiopia (CBE)", "Awash Bank", "Dashen Bank", "Wegagen Bank",
                 "Hibret Bank", "Bank of Abyssinia", "Abay Bank"]
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------
def safe_float(value, default=0.0):
    try:
        text = str(value).replace(",", "").strip()
        return float(text) if text else default
    except (TypeError, ValueError):
        return default


def safe_int(value, default=0):
    return int(round(safe_float(value, default)))


def reconcile(total, deposited):
    """Variance and status, rounded so float noise never shows as a shortage."""
    variance = round(deposited - total, 2)
    status = "Balanced" if variance == 0 else ("Shortage" if variance < 0 else "Overage")
    return variance, status


def status_pill(status):
    css = {"Balanced": "ok", "Shortage": "bad", "Overage": "warn"}[status]
    return f'<span class="pill {css}">{status}</span>'


def with_current(options, current):
    """Keep a saved value selectable even if it was later removed from settings."""
    return options if (not current or current in options) else [current] + options


def parse_date(value):
    parsed = pd.to_datetime(value, errors="coerce")
    return date.today() if pd.isna(parsed) else parsed.date()


def page_header(icon, title, subtitle):
    st.markdown(f'<div class="page-head"><h1>{icon} {title}</h1><p>{subtitle}</p></div>',
                unsafe_allow_html=True)


def flash(message, icon="✅"):
    """Queue a toast that survives the rerun (st.success would vanish instantly)."""
    st.session_state["_flash"] = (message, icon)


def show_flash():
    item = st.session_state.pop("_flash", None)
    if item:
        st.toast(item[0], icon=item[1])


def to_excel_bytes(sheets):
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for name, frame in sheets.items():
            frame.to_excel(writer, index=False, sheet_name=name[:31])
    return buffer.getvalue()


def download_buttons(df, stem, key):
    if df is None or df.empty:
        return
    left, right = st.columns(2)
    left.download_button("⬇️ CSV", df.to_csv(index=False).encode("utf-8"), f"{stem}.csv",
                         "text/csv", key=f"{key}_csv")
    right.download_button("⬇️ Excel", to_excel_bytes({stem: df}), f"{stem}.xlsx",
                          XLSX_MIME, key=f"{key}_xlsx")


# ---------------------------------------------------------------------------
# GOOGLE SHEETS
# ---------------------------------------------------------------------------
@st.cache_resource(show_spinner=False)
def get_spreadsheet():
    creds = Credentials.from_service_account_info(
        dict(st.secrets["gcp_service_account"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    return gspread.authorize(creds).open_by_url(st.secrets["google_sheet_url"])


def get_worksheet(name):
    return get_spreadsheet().worksheet(name)


@st.cache_data(ttl=30, show_spinner=False)
def load_sheet(name):
    """Cached read for display (30 s, or instantly via Refresh)."""
    return pd.DataFrame(get_worksheet(name).get_all_records())


def load_sheet_fresh(name):
    """Uncached read. Used before edit/delete so a row number is never stale."""
    return pd.DataFrame(get_worksheet(name).get_all_records())


def refresh_data():
    st.cache_data.clear()
    st.rerun()


def load_settings():
    df = load_sheet(SHEET_SETTINGS)
    p200, p100 = DEFAULT_PRICE_200G, DEFAULT_PRICE_100G
    trucks, banks = list(DEFAULT_TRUCKS), list(DEFAULT_BANKS)
    if not df.empty and {"Setting", "Value"}.issubset(df.columns):
        look = dict(zip(df["Setting"], df["Value"]))
        p200 = safe_float(look.get("price_200g"), p200)
        p100 = safe_float(look.get("price_100g"), p100)
        split = lambda text: [x.strip() for x in str(text).split(",") if x.strip()]
        trucks = split(look.get("trucks", "")) or trucks
        banks = split(look.get("banks", "")) or banks
    return p200, p100, trucks, banks


def append_row(sheet, values):
    get_worksheet(sheet).append_row(values, value_input_option="USER_ENTERED")


def save_settings(p200, p100, trucks, banks):
    """One overwrite call; the sheet is never cleared first."""
    get_worksheet(SHEET_SETTINGS).update(
        range_name="A1:B5", value_input_option="USER_ENTERED",
        values=[["Setting", "Value"], ["price_200g", str(p200)], ["price_100g", str(p100)],
                ["trucks", ", ".join(trucks)], ["banks", ", ".join(banks)]])


# ---------------------------------------------------------------------------
# AUTHENTICATION
# ---------------------------------------------------------------------------
def check_password(role, entered):
    cfg = ROLES[role]
    expected = str(st.secrets.get(cfg["secret_key"], cfg["default"]))
    return hmac.compare_digest(entered.encode(), expected.encode())


def show_login():
    _, mid, _ = st.columns([1, 1.5, 1])
    with mid:
        st.markdown('<div class="page-head" style="text-align:center;margin-top:3rem">'
                    '<h1>🧼 Mella Soap &amp; Detergent</h1><p>Sales &amp; inventory management</p></div>',
                    unsafe_allow_html=True)
        with st.form("login", border=True):
            role = st.selectbox("Department", list(ROLES),
                                format_func=lambda r: f"{ROLES[r]['icon']}  {r}")
            password = st.text_input("Password", type="password")
            go = st.form_submit_button("Log in", type="primary")

        wait = st.session_state.get("_locked_until", 0) - time.time()
        if go and wait > 0:
            st.error(f"Too many attempts. Try again in {int(wait) + 1} seconds.")
        elif go:
            if check_password(role, password):
                st.session_state.update(authenticated=True, role=role, _fails=0)
                st.rerun()
            fails = st.session_state.get("_fails", 0) + 1
            st.session_state["_fails"] = fails
            if fails >= 5:
                st.session_state.update(_locked_until=time.time() + 60, _fails=0)
            st.error("Wrong password for this department.")

        defaults = [r for r, c in ROLES.items() if c["secret_key"] not in st.secrets]
        if defaults:
            st.warning("Some departments still use the built-in default password. "
                       "Set them in your app secrets.")


def show_sidebar():
    with st.sidebar:
        st.markdown('<div class="brand">🧼 Mella</div>', unsafe_allow_html=True)
        role = st.session_state.role
        st.caption(f"{ROLES[role]['icon']} {role}")
        if st.button("🔄 Refresh data"):
            refresh_data()
        if st.button("🚪 Log out"):
            st.session_state.update(authenticated=False, role=None)
            st.rerun()
        st.caption(f"Updated {datetime.now():%H:%M}")


# ---------------------------------------------------------------------------
# 1. EXECUTIVE DASHBOARD
# ---------------------------------------------------------------------------
def prep(df, columns, numeric, date_col):
    df = df.reindex(columns=columns, fill_value="").copy()
    for col in numeric:
        df[col] = df[col].apply(safe_float)
    df["_date"] = pd.to_datetime(df[date_col], errors="coerce")
    return df


def module_executive():
    page_header("📈", "Executive summary", "Revenue, deposits and reconciliation across all trucks.")
    sales = prep(load_sheet(SHEET_SALES), SALES_COLUMNS,
                 ["Received 200g Ctn", "Received 100g Ctn", "Sold 200g Ctn", "Sold 100g Ctn",
                  "Total Sales ETB", "Deposited ETB", "Variance ETB"], "Sales Date")
    inv = prep(load_sheet(SHEET_INVENTORY), INVENTORY_COLUMNS,
               ["200g Cartons Sent", "100g Cartons Sent"], "Date")

    dates = pd.concat([sales["_date"], inv["_date"]]).dropna()
    lo, hi = (dates.min().date(), dates.max().date()) if not dates.empty else (date.today(), date.today())
    picked = st.date_input("Date range", (lo, hi))
    start, end = (picked[0], picked[1]) if len(picked) == 2 else (picked[0], picked[0])
    in_range = lambda d: d[(d["_date"].dt.date >= start) & (d["_date"].dt.date <= end)]
    sales, inv = in_range(sales), in_range(inv)

    revenue, deposits = sales["Total Sales ETB"].sum(), sales["Deposited ETB"].sum()
    variance = round(deposits - revenue, 2)
    cartons = int(sales["Sold 200g Ctn"].sum() + sales["Sold 100g Ctn"].sum())
    shortages = int((sales["Status"] == "Shortage").sum())

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Revenue", f"{revenue:,.0f} ETB")
    c2.metric("Bank deposits", f"{deposits:,.0f} ETB")
    c3.metric("Net variance", f"{variance:,.0f} ETB", delta=f"{variance:,.0f}" if variance else None)
    c4.metric("Cartons sold", f"{cartons:,}", delta=f"{shortages} shortage(s)" if shortages else None,
              delta_color="inverse")

    if not sales.empty:
        left, right = st.columns(2)
        daily = sales.dropna(subset=["_date"]).groupby(sales["_date"].dt.date)[
            ["Total Sales ETB", "Deposited ETB"]].sum()
        with left.container(border=True):
            st.markdown("**Revenue vs deposits by day**")
            st.bar_chart(daily, color=["#0E7C86", "#F5A524"])
        with right.container(border=True):
            st.markdown("**Revenue by truck**")
            st.bar_chart(sales.groupby("Truck Code")["Total Sales ETB"].sum(), color="#0E7C86")

        st.markdown("##### Stock by truck")
        stock = pd.DataFrame({
            "Dispatched 200g": inv.groupby("Select Truck")["200g Cartons Sent"].sum(),
            "Dispatched 100g": inv.groupby("Select Truck")["100g Cartons Sent"].sum(),
            "Sold 200g": sales.groupby("Truck Code")["Sold 200g Ctn"].sum(),
            "Sold 100g": sales.groupby("Truck Code")["Sold 100g Ctn"].sum(),
        }).fillna(0).astype(int)
        stock["Left 200g"] = stock["Dispatched 200g"] - stock["Sold 200g"]
        stock["Left 100g"] = stock["Dispatched 100g"] - stock["Sold 100g"]
        st.dataframe(stock, use_container_width=True)

    tab_sales, tab_inv = st.tabs(["📋 Sales ledger", "🚛 Dispatch history"])
    with tab_sales:
        view = sales[SALES_COLUMNS]
        st.dataframe(view, use_container_width=True, hide_index=True) if not view.empty \
            else st.info("No sales in this date range.")
        download_buttons(view, "mella_sales_ledger", "exec_sales")
    with tab_inv:
        view = inv[INVENTORY_COLUMNS]
        st.dataframe(view, use_container_width=True, hide_index=True) if not view.empty \
            else st.info("No dispatches in this date range.")
        download_buttons(view, "mella_inventory_dispatch", "exec_inv")

    if not sales.empty or not inv.empty:
        st.download_button("📦 Download full backup (Excel, both ledgers)",
                           to_excel_bytes({"Sales_Tracker": sales[SALES_COLUMNS],
                                           "Inventory_Dispatch": inv[INVENTORY_COLUMNS]}),
                           f"mella_full_backup_{date.today():%Y-%m-%d}.xlsx", XLSX_MIME)


# ---------------------------------------------------------------------------
# 2. INVENTORY DISPATCH
# ---------------------------------------------------------------------------
def module_dispatch(trucks):
    page_header("🏭", "Factory dispatch", "Record cartons sent out on each truck.")
    n = st.session_state.setdefault("disp_n", 0)  # bumping n resets the form
    with st.container(border=True):
        c1, c2 = st.columns(2)
        d = c1.date_input("Dispatch date", date.today(), key=f"disp_d{n}")
        truck = c1.selectbox("Truck", trucks, key=f"disp_t{n}")
        q200 = c2.number_input("200g cartons sent", min_value=0, step=1, key=f"disp_a{n}")
        q100 = c2.number_input("100g cartons sent", min_value=0, step=1, key=f"disp_b{n}")
        remarks = st.text_area("Notes", key=f"disp_r{n}")
        empty = q200 == 0 and q100 == 0
        if empty:
            st.caption("Enter at least one carton to save.")
        if st.button("Save dispatch", type="primary", disabled=empty):
            append_row(SHEET_INVENTORY, [d.strftime("%Y-%m-%d"), truck, int(q200), int(q100), remarks])
            st.session_state["disp_n"] = n + 1
            flash("Dispatch saved")
            refresh_data()

    st.markdown("##### Recent dispatches")
    df = load_sheet(SHEET_INVENTORY)
    if df.empty:
        st.info("No dispatches yet. Your first entry will show up here.")
    else:
        st.dataframe(df.tail(10).iloc[::-1], use_container_width=True, hide_index=True)
        download_buttons(df, "mella_inventory_dispatch", "disp")


# ---------------------------------------------------------------------------
# 3. SALES DEPARTMENT
# ---------------------------------------------------------------------------
def sales_problem(v):
    if v["Sold 200g Ctn"] > v["Received 200g Ctn"] or v["Sold 100g Ctn"] > v["Received 100g Ctn"]:
        return "Sold cartons can't exceed received cartons."
    return None


def sales_row(v, p200, p100):
    total = v["Sold 200g Ctn"] * p200 + v["Sold 100g Ctn"] * p100
    variance, status = reconcile(total, v["Deposited ETB"])
    return [v["Sales Date"].strftime("%Y-%m-%d"), v["Truck Code"], int(v["Received 200g Ctn"]),
            int(v["Received 100g Ctn"]), int(v["Sold 200g Ctn"]), int(v["Sold 100g Ctn"]),
            float(total), float(v["Deposited ETB"]), v["Bank Name"], float(variance), status, v["Remarks"]]


def module_sales(trucks, banks, p200, p100):
    page_header("💰", "Sales & bank reconciliation", "Log a truck's sales and match them to the bank deposit.")
    n = st.session_state.setdefault("sales_n", 0)
    with st.container(border=True):
        c1, c2 = st.columns(2)
        v = {
            "Sales Date": c1.date_input("Sales date", date.today(), key=f"s_d{n}"),
            "Truck Code": c1.selectbox("Truck", trucks, key=f"s_t{n}"),
            "Received 200g Ctn": c1.number_input("Received 200g cartons", min_value=0, step=1, key=f"s_r2{n}"),
            "Received 100g Ctn": c1.number_input("Received 100g cartons", min_value=0, step=1, key=f"s_r1{n}"),
            "Sold 200g Ctn": c2.number_input("Sold 200g cartons", min_value=0, step=1, key=f"s_s2{n}"),
            "Sold 100g Ctn": c2.number_input("Sold 100g cartons", min_value=0, step=1, key=f"s_s1{n}"),
            "Deposited ETB": c2.number_input("Deposited amount (ETB)", min_value=0.0, step=100.0, key=f"s_dep{n}"),
            "Bank Name": c2.selectbox("Bank", banks, key=f"s_b{n}"),
            "Remarks": st.text_area("Notes", key=f"s_n{n}"),
        }
        row = sales_row(v, p200, p100)
        total, variance, status = row[6], row[9], row[10]
        m1, m2, m3 = st.columns(3)
        m1.metric("Total sales", f"{total:,.2f} ETB")
        m2.metric("Variance", f"{variance:,.2f} ETB")
        m3.markdown(f"Status<br>{status_pill(status)}", unsafe_allow_html=True)

        problem = sales_problem(v)
        if problem:
            st.error(problem)
        if st.button("Save sales record", type="primary", disabled=bool(problem)):
            append_row(SHEET_SALES, row)
            st.session_state["sales_n"] = n + 1
            flash(f"Sales saved. Status: {status}")
            refresh_data()

    st.markdown("##### Recent sales")
    df = load_sheet(SHEET_SALES)
    if df.empty:
        st.info("No sales yet. Your first entry will show up here.")
    else:
        st.dataframe(df.tail(10).iloc[::-1], use_container_width=True, hide_index=True)
        download_buttons(df, "mella_sales_ledger", "sales")


# ---------------------------------------------------------------------------
# 4. SETTINGS & AUDIT
# ---------------------------------------------------------------------------
def module_settings(p200, p100, trucks, banks):
    page_header("⚙️", "Settings & data audit", "Prices, fleet, banks, and corrections to saved records.")
    tab_cfg, tab_sales, tab_inv = st.tabs(["Prices & fleet", "Audit sales", "Audit dispatches"])

    with tab_cfg:
        c1, c2 = st.columns(2)
        new200 = c1.number_input("200g carton price (ETB)", min_value=0.0, value=p200, step=50.0)
        new100 = c1.number_input("100g carton price (ETB)", min_value=0.0, value=p100, step=50.0)
        t_text = c2.text_area("Trucks (one per line)", "\n".join(trucks), height=120)
        b_text = c2.text_area("Banks (one per line)", "\n".join(banks), height=120)
        clean = lambda text: list(dict.fromkeys(x.strip().replace(",", " ") for x in text.splitlines() if x.strip()))
        new_t, new_b = clean(t_text), clean(b_text)
        if not new_t or not new_b:
            st.error("Add at least one truck and one bank.")
        if st.button("Save settings", type="primary", disabled=not (new_t and new_b)):
            save_settings(new200, new100, new_t, new_b)
            flash("Settings saved")
            refresh_data()

    with tab_sales:
        sales_fields = [("Sales Date", "date"), ("Truck Code", "truck"), ("Received 200g Ctn", "int"),
                        ("Received 100g Ctn", "int"), ("Sold 200g Ctn", "int"), ("Sold 100g Ctn", "int"),
                        ("Deposited ETB", "float"), ("Bank Name", "bank"), ("Remarks", "text")]
        audit(SHEET_SALES, SALES_COLUMNS, sales_fields, ["Sales Date", "Truck Code", "Deposited ETB"],
              trucks, banks, lambda v: sales_row(v, p200, p100), sales_problem, "mella_sales_ledger")

    with tab_inv:
        inv_fields = [("Date", "date"), ("Select Truck", "truck"), ("200g Cartons Sent", "int"),
                      ("100g Cartons Sent", "int"), ("Remarks", "text")]
        audit(SHEET_INVENTORY, INVENTORY_COLUMNS, inv_fields, ["Date", "Select Truck", "200g Cartons Sent"],
              trucks, banks,
              lambda v: [v["Date"].strftime("%Y-%m-%d"), v["Select Truck"], int(v["200g Cartons Sent"]),
                         int(v["100g Cartons Sent"]), v["Remarks"]],
              lambda v: None, "mella_inventory_dispatch")


def audit(sheet, columns, fields, label_cols, trucks, banks, build_row, validate, stem):
    """Edit or delete a saved record. Always reads fresh data so row numbers are exact."""
    df = load_sheet_fresh(sheet).reindex(columns=columns, fill_value="")
    if df.empty:
        st.info("No records yet.")
        return
    df["_row"] = range(2, len(df) + 2)  # sheet row = header + position
    download_buttons(df.drop(columns="_row"), stem, f"aud_{sheet}")

    def label(r):
        rec = df.loc[df["_row"] == r].iloc[0]
        return f"Row {r}: " + ", ".join(str(rec[c]) for c in label_cols)

    chosen = st.selectbox("Record to edit", df["_row"].tolist()[::-1], format_func=label, key=f"pick_{sheet}")
    rec = df.loc[df["_row"] == chosen].iloc[0]
    values, cols = {}, st.columns(2)
    for i, (col, kind) in enumerate(fields):
        box, key, cur = cols[i % 2], f"aud_{sheet}_{chosen}_{col}", rec[col]
        if kind == "date":
            values[col] = box.date_input(col, parse_date(cur), key=key)
        elif kind in ("truck", "bank"):
            opts = with_current(trucks if kind == "truck" else banks, cur)
            values[col] = box.selectbox(col, opts, index=opts.index(cur) if cur in opts else 0, key=key)
        elif kind == "int":
            values[col] = box.number_input(col, min_value=0, value=safe_int(cur), step=1, key=key)
        elif kind == "float":
            values[col] = box.number_input(col, min_value=0.0, value=safe_float(cur), step=100.0, key=key)
        else:
            values[col] = box.text_input(col, value=str(cur), key=key)

    problem = validate(values)
    if problem:
        st.error(problem)
    last_col = chr(64 + len(columns))
    left, right = st.columns(2)
    if left.button("Save changes", type="primary", disabled=bool(problem), key=f"upd_{sheet}"):
        get_worksheet(sheet).update(range_name=f"A{chosen}:{last_col}{chosen}", values=[build_row(values)],
                                    value_input_option="USER_ENTERED")
        flash(f"Row {chosen} updated")
        refresh_data()
    sure = right.checkbox("Confirm delete", key=f"sure_{sheet}_{chosen}")
    if right.button("🗑️ Delete record", disabled=not sure, key=f"del_{sheet}"):
        get_worksheet(sheet).delete_rows(int(chosen))
        flash(f"Row {chosen} deleted", "🗑️")
        refresh_data()


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------
def main():
    st.session_state.setdefault("authenticated", False)
    st.session_state.setdefault("role", None)
    if not st.session_state.authenticated:
        show_login()
        return

    show_sidebar()
    show_flash()
    p200, p100, trucks, banks = load_settings()
    {
        "Executive Dashboard": lambda: module_executive(),
        "Inventory Dispatch Department": lambda: module_dispatch(trucks),
        "Sales Department (Robel)": lambda: module_sales(trucks, banks, p200, p100),
        "System Settings & Data Audit": lambda: module_settings(p200, p100, trucks, banks),
    }[st.session_state.role]()


if __name__ == "__main__":
    main()
