"""Single-page Streamlit MIS Dashboard reading directly from the reconciled SQLite DB."""

import base64
import html
import json
from pathlib import Path
import sys

import altair as alt
import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db import DatabaseManager
from src.mis import MISCalculator


def fmt_inr(val: float) -> str:
    """Formats a rupee amount with Indian comma grouping and 2 decimals."""
    sign = "-" if val < 0 else ""
    num = abs(float(val))
    whole, dec = f"{num:.2f}".split(".")
    if len(whole) <= 3:
        return f"{sign}₹{whole}.{dec}"
    last3 = whole[-3:]
    rest = whole[:-3]
    groups = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    return f"{sign}₹{','.join(reversed(groups))},{last3}.{dec}"


LOGO_PATH = ROOT / "zenalyst__ai_logo.jpeg"

st.set_page_config(
    page_title="Zenalyst Mini MIS Dashboard",
    page_icon=str(LOGO_PATH) if LOGO_PATH.exists() else "📊",
    layout="wide",
)

st.markdown(
    """
    <style>
    .stApp {
        background-color: #f5f8f6;
        color: #07332e;
    }
    section[data-testid="stSidebar"] {
        background-color: #ffffff;
        border-right: 1px solid rgba(7, 51, 46, 0.12);
    }
    section[data-testid="stSidebar"] > div:first-child {
        padding-top: 0.75rem;
    }
    section[data-testid="stSidebar"] hr {
        margin: 0.55rem 0;
    }
    section[data-testid="stSidebar"] .stMarkdown p,
    section[data-testid="stSidebar"] .stMarkdown li {
        margin-bottom: 0.15rem;
        font-size: 0.88rem;
        line-height: 1.35;
    }
    .block-container {
        padding-top: 2.75rem;
        padding-bottom: 2.5rem;
        max-width: 1360px;
    }
    .hero-card {
        background: linear-gradient(135deg, #ffffff 0%, #eefaf7 100%);
        border: 1px solid rgba(7, 51, 46, 0.12);
        border-left: 6px solid #0b6f66;
        border-radius: 14px;
        padding: 16px 22px;
        margin-bottom: 1rem;
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 16px;
        box-shadow: 0 2px 8px rgba(7, 51, 46, 0.05);
        transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease;
    }
    .hero-card:hover {
        transform: translateY(-2px);
        box-shadow: 0 8px 20px rgba(11, 111, 102, 0.11);
        border-color: rgba(22, 191, 178, 0.45);
    }
    .hero-left {
        display: flex;
        align-items: center;
        gap: 16px;
    }
    .hero-logo {
        width: 54px;
        height: 54px;
        border-radius: 10px;
        object-fit: cover;
        border: 1px solid rgba(7, 51, 46, 0.12);
        flex-shrink: 0;
        transition: transform 0.2s ease;
    }
    .hero-card:hover .hero-logo {
        transform: scale(1.04);
    }
    .hero-eyebrow {
        font-size: 0.72rem;
        font-weight: 700;
        letter-spacing: 0.08em;
        text-transform: uppercase;
        color: #0b6f66;
        margin: 0 0 3px 0;
    }
    .hero-dot {
        color: #16bfb2;
        margin-right: 4px;
    }
    .hero-title {
        font-size: 1.5rem;
        font-weight: 700;
        color: #07332e;
        margin: 0;
        line-height: 1.2;
    }
    .hero-sub {
        font-size: 0.88rem;
        color: #476863;
        margin: 4px 0 0 0;
    }
    .hero-badges {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        align-items: center;
    }
    .badge-teal {
        background-color: #e6faf8;
        color: #0b6f66;
        border: 1px solid rgba(22, 191, 178, 0.4);
        font-size: 0.82rem;
        font-weight: 600;
        padding: 6px 14px;
        border-radius: 999px;
        white-space: nowrap;
        transition: background-color 0.2s ease, transform 0.2s ease;
    }
    .badge-teal:hover {
        background-color: #cff5f1;
        transform: translateY(-1px);
    }
    .badge-amber {
        background-color: #fef3c7;
        color: #92400e;
        border: 1px solid rgba(217, 119, 6, 0.35);
        font-size: 0.82rem;
        font-weight: 600;
        padding: 6px 14px;
        border-radius: 999px;
        white-space: nowrap;
        transition: background-color 0.2s ease, transform 0.2s ease;
    }
    .badge-amber:hover {
        background-color: #fde68a;
        transform: translateY(-1px);
    }
    .brief-card {
        background-color: #ffffff;
        border: 1px solid rgba(7, 51, 46, 0.12);
        border-left: 5px solid #0b6f66;
        border-radius: 12px;
        padding: 14px 20px;
        margin-bottom: 1.1rem;
        box-shadow: 0 1px 4px rgba(7, 51, 46, 0.04);
        transition: box-shadow 0.2s ease;
    }
    .brief-card:hover {
        box-shadow: 0 6px 16px rgba(11, 111, 102, 0.08);
    }
    .brief-title {
        font-size: 0.86rem;
        font-weight: 700;
        color: #0b6f66;
        text-transform: uppercase;
        letter-spacing: 0.05em;
        margin: 0 0 8px 0;
    }
    .brief-list {
        margin: 0;
        padding-left: 1.2rem;
        color: #07332e;
        font-size: 0.93rem;
        line-height: 1.6;
    }
    .vendor-table-wrap {
        background: #ffffff;
        border: 1px solid rgba(7, 51, 46, 0.12);
        border-radius: 10px;
        overflow: hidden;
        box-shadow: 0 1px 3px rgba(7, 51, 46, 0.04);
    }
    .vendor-table {
        width: 100%;
        border-collapse: collapse;
        font-size: 0.88rem;
    }
    .vendor-table th {
        background-color: #eef5f2;
        color: #07332e;
        font-weight: 700;
        text-align: left;
        padding: 9px 12px;
        border-bottom: 1px solid rgba(7, 51, 46, 0.12);
    }
    .vendor-table th.num, .vendor-table td.num {
        text-align: right;
        font-variant-numeric: tabular-nums;
        white-space: nowrap;
    }
    .vendor-table td {
        padding: 8px 12px;
        color: #07332e;
        border-bottom: 1px solid rgba(7, 51, 46, 0.07);
    }
    .vendor-table tr:last-child td {
        border-bottom: none;
    }
    .vendor-table tr:hover td {
        background-color: #f0faf7;
    }
    .hop-card {
        background: #ffffff;
        border: 1px solid rgba(7, 51, 46, 0.12);
        border-top: 3px solid #0b6f66;
        border-radius: 12px;
        padding: 14px 16px;
        min-height: 148px;
        box-shadow: 0 1px 4px rgba(7, 51, 46, 0.04);
        transition: transform 0.18s ease, box-shadow 0.18s ease;
    }
    .hop-card:hover {
        transform: translateY(-2px);
        box-shadow: 0 8px 18px rgba(11, 111, 102, 0.10);
    }
    .hop-card.empty {
        border-top-color: #cbd5e1;
        background: #f8faf9;
        color: #64748b;
    }
    .hop-step {
        font-size: 0.72rem;
        font-weight: 700;
        letter-spacing: 0.06em;
        text-transform: uppercase;
        color: #0b6f66;
        margin-bottom: 6px;
    }
    .hop-id {
        font-size: 1.02rem;
        font-weight: 700;
        color: #07332e;
        margin-bottom: 4px;
    }
    .hop-meta {
        font-size: 0.84rem;
        color: #3f5e59;
        line-height: 1.45;
        margin-bottom: 8px;
    }
    .pill-teal {
        display: inline-block;
        background: #e6faf8;
        color: #0b6f66;
        border: 1px solid rgba(22, 191, 178, 0.4);
        border-radius: 999px;
        padding: 3px 10px;
        font-size: 0.75rem;
        font-weight: 600;
    }
    .pill-amber {
        display: inline-block;
        background: #fef3c7;
        color: #92400e;
        border: 1px solid rgba(217, 119, 6, 0.35);
        border-radius: 999px;
        padding: 3px 10px;
        font-size: 0.75rem;
        font-weight: 600;
    }
    div[data-testid="stMetric"] {
        background-color: #ffffff;
        border: 1px solid rgba(7, 51, 46, 0.12);
        border-top: 3px solid #0b6f66;
        border-radius: 12px;
        padding: 14px 18px;
        box-shadow: 0 1px 3px rgba(7, 51, 46, 0.04);
        transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease;
        cursor: default;
    }
    div[data-testid="stMetric"]:hover {
        transform: translateY(-3px);
        box-shadow: 0 10px 22px rgba(11, 111, 102, 0.12);
        border-color: #16bfb2;
    }
    div[data-testid="stMetricLabel"] {
        color: #476863 !important;
        font-size: 0.80rem !important;
        font-weight: 600 !important;
        text-transform: uppercase;
        letter-spacing: 0.02em;
    }
    div[data-testid="stMetricValue"] {
        color: #07332e !important;
        font-size: 1.22rem !important;
        font-weight: 700 !important;
        white-space: nowrap !important;
        overflow: visible !important;
    }
    button[data-baseweb="tab"] {
        font-weight: 600 !important;
        font-size: 0.95rem !important;
        border-radius: 8px 8px 0 0 !important;
        padding: 8px 14px !important;
        color: #3f5e59 !important;
        transition: background-color 0.15s ease, color 0.15s ease !important;
    }
    button[data-baseweb="tab"]:hover {
        background-color: #e6faf8 !important;
        color: #0b6f66 !important;
    }
    div[data-testid="stDownloadButton"] button {
        border: 1px solid rgba(7, 51, 46, 0.2);
        color: #07332e;
        transition: transform 0.15s ease, box-shadow 0.15s ease, border-color 0.15s ease, background-color 0.15s ease;
    }
    div[data-testid="stDownloadButton"] button:hover {
        transform: translateY(-1px);
        border-color: #0b6f66;
        background-color: #e6faf8;
        color: #0b6f66;
        box-shadow: 0 4px 10px rgba(11, 111, 102, 0.10);
    }
    details summary {
        border-radius: 8px;
        transition: background-color 0.15s ease;
    }
    details summary:hover {
        background-color: #eefaf7;
    }

    @media (max-width: 1024px) {
        .block-container {
            padding-left: 1.25rem;
            padding-right: 1.25rem;
        }
        .hero-title { font-size: 1.3rem; }
        div[data-testid="stMetricValue"] { font-size: 1.15rem !important; }
    }
    @media (max-width: 768px) {
        .hero-card {
            flex-direction: column;
            align-items: flex-start;
            padding: 14px 16px;
        }
        .hero-title { font-size: 1.15rem; }
        .hero-sub { font-size: 0.82rem; }
        div[data-testid="stHorizontalBlock"] {
            flex-wrap: wrap !important;
            gap: 0.75rem !important;
        }
        div[data-testid="stHorizontalBlock"] > div[data-testid="stColumn"] {
            flex: 1 1 100% !important;
            min-width: 100% !important;
        }
        div[data-baseweb="tab-list"] {
            flex-wrap: wrap !important;
            gap: 4px !important;
        }
        div[data-testid="stMetric"] {
            padding: 12px 14px;
        }
        div[data-testid="stMetricValue"] { font-size: 1.12rem !important; }
    }
    </style>
    """,
    unsafe_allow_html=True,
)

default_db = ROOT / "output" / "mis_reconciliation.db"
logo_b64 = base64.b64encode(LOGO_PATH.read_bytes()).decode("ascii") if LOGO_PATH.exists() else ""
if logo_b64:
    st.sidebar.markdown(
        f'<div style="margin-bottom: 6px;"><img src="data:image/jpeg;base64,{logo_b64}" '
        'style="width: 112px; border-radius: 10px; border: 1px solid rgba(7, 51, 46, 0.12); display: block;" alt="Zenalyst Logo" /></div>',
        unsafe_allow_html=True,
    )

db_path = st.sidebar.text_input("SQLite DB Path", value=str(default_db))

if not Path(db_path).exists():
    st.warning(f"Database not found at `{db_path}`. Run `./run --input . --output output` first.")
    st.stop()

db = DatabaseManager(db_path)
mis_calc = MISCalculator(db)
all_mis = mis_calc.compute_all_months()
months = sorted(all_mis.keys())

if not months:
    st.info("No monthly data found in the database.")
    db.close()
    st.stop()

selected_month = st.sidebar.selectbox("Reporting Month", months, index=0)
m = all_mis[selected_month]
prev_idx = months.index(selected_month) - 1
prev_m = all_mis[months[prev_idx]] if prev_idx >= 0 else None

# Month-scoped bank coverage & exception counts
total_bank_month = db.conn.execute(
    "SELECT COUNT(*) FROM bank_transactions WHERE txn_date LIKE ?",
    (f"{selected_month}%",),
).fetchone()[0]
reconciled_bank_month = max(0, total_bank_month - m["unreconciled_count"])
recon_pct = (reconciled_bank_month / total_bank_month * 100.0) if total_bank_month else 100.0

month_exc_count = db.conn.execute(
    """
    SELECT COUNT(*)
    FROM exceptions e
    LEFT JOIN sap_invoices s ON e.source = 'sap' AND e.record_id = s.document_no
    LEFT JOIN tally_vouchers t ON e.source = 'tally' AND e.record_id = t.voucher_no
    LEFT JOIN bank_transactions b ON e.source = 'bank' AND e.record_id = b.txn_id
    WHERE COALESCE(s.posting_date, t.voucher_date, b.txn_date, '') LIKE ?
    """,
    (f"{selected_month}%",),
).fetchone()[0]

# Hero Header with Connected Sources Eyebrow & Coverage Badges
logo_html = f'<img src="data:image/jpeg;base64,{logo_b64}" class="hero-logo" alt="Zenalyst Logo" />' if logo_b64 else ""

st.markdown(
    f"""
    <div class="hero-card">
      <div class="hero-left">
        {logo_html}
        <div>
          <p class="hero-eyebrow"><span class="hero-dot">●</span>LIVE · 3 SOURCES CONNECTED: SAP · TALLY · BANK</p>
          <p class="hero-title">Zenalyst Mini MIS Dashboard</p>
          <p class="hero-sub">Every number, traced · SAP ↔ Tally ↔ Bank Reconciliation · Monthly CFO MIS</p>
        </div>
      </div>
      <div class="hero-badges">
        <span class="badge-teal">Auto-Reconciled Bank Lines: {reconciled_bank_month} / {total_bank_month} ({recon_pct:.1f}%)</span>
        <span class="badge-amber">Awaiting Finance Review ({selected_month}): {month_exc_count}</span>
      </div>
    </div>
    """,
    unsafe_allow_html=True,
)

# Sidebar stats & exports
st.sidebar.divider()
st.sidebar.markdown("**Database Snapshot**")
for label, tbl in [
    ("SAP Invoices", "sap_invoices"),
    ("Tally Vouchers", "tally_vouchers"),
    ("Bank Lines", "bank_transactions"),
    ("Reconciliation Links", "reconciliation_links"),
    ("Exceptions", "exceptions"),
]:
    cnt = db.conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
    st.sidebar.write(f"- {label}: **{cnt:,}**")

st.sidebar.divider()
st.sidebar.download_button(
    "Download MIS JSON",
    data=json.dumps(all_mis, indent=2),
    file_name="mis_summary.json",
    mime="application/json",
    use_container_width=True,
)
exc_export_rows = db.conn.execute(
    "SELECT source, record_id, exception_type, note FROM exceptions ORDER BY source, record_id"
).fetchall()
if exc_export_rows:
    st.sidebar.download_button(
        "Download Exceptions CSV",
        data=pd.DataFrame([dict(r) for r in exc_export_rows]).to_csv(index=False),
        file_name="exceptions.csv",
        mime="text/csv",
        use_container_width=True,
    )

tab_mis, tab_recon, tab_exc, tab_rules = st.tabs(
    ["📈 MIS Overview", "🔗 Reconciliation & BRS", "⚠️ Exceptions", "🤖 AI Rule Engine"]
)

# ---------------------------------------------------------------------------
# TAB 1: MIS OVERVIEW
# ---------------------------------------------------------------------------
with tab_mis:
    cf_dir = "inflow" if m["net_cash_flow"] >= 0 else "outflow"
    if m["top_5_vendors"] and m["expenses"] > 0:
        top_v = m["top_5_vendors"][0]
        top_v_share = (top_v["net_amount"] / m["expenses"]) * 100.0
        vendor_bullet = (
            f"<strong>Top Vendor Spend:</strong> {html.escape(top_v['vendor'])} led monthly purchases at "
            f"<strong>{fmt_inr(top_v['net_amount'])}</strong> ({top_v_share:.1f}% of {fmt_inr(m['expenses'])} net expenses)."
        )
    else:
        vendor_bullet = f"<strong>Top Vendor Spend:</strong> No vendor purchases recorded in {selected_month}."

    st.markdown(
        f"""
        <div class="brief-card">
          <div class="brief-title">Month-End Brief — {selected_month}</div>
          <ul class="brief-list">
            <li><strong>Cash Position:</strong> Net cash {cf_dir} of <strong>{fmt_inr(m['net_cash_flow'])}</strong>; closing bank balance stands at <strong>{fmt_inr(m['closing_bank_balance'])}</strong>.</li>
            <li>{vendor_bullet}</li>
            <li><strong>Reconciliation Status:</strong> <strong>{reconciled_bank_month} / {total_bank_month} ({recon_pct:.1f}%)</strong> bank lines auto-reconciled; <strong>{month_exc_count}</strong> exception(s) in {selected_month} awaiting finance review.</li>
          </ul>
        </div>
        """,
        unsafe_allow_html=True,
    )

    def _delta(curr: float, prev_val: float | None) -> str | None:
        if prev_val is None:
            return None
        return fmt_inr(curr - prev_val)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Revenue (Net)", fmt_inr(m["revenue"]), _delta(m["revenue"], prev_m["revenue"] if prev_m else None))
    c2.metric("Expenses (Net)", fmt_inr(m["expenses"]), _delta(m["expenses"], prev_m["expenses"] if prev_m else None))
    c3.metric("Net Cash Flow", fmt_inr(m["net_cash_flow"]), _delta(m["net_cash_flow"], prev_m["net_cash_flow"] if prev_m else None))
    c4.metric("Closing Bank Balance", fmt_inr(m["closing_bank_balance"]), _delta(m["closing_bank_balance"], prev_m["closing_bank_balance"] if prev_m else None))

    st.write("")
    c5, c6, c7 = st.columns(3)
    c5.metric("Receivables Outstanding (Gross)", fmt_inr(m["receivables_outstanding"]))
    c6.metric("Payables Outstanding (Gross)", fmt_inr(m["payables_outstanding"]))
    c7.metric(
        "Unreconciled Bank Lines",
        f"{m['unreconciled_count']} ({fmt_inr(m['unreconciled_amount'])})",
    )

    st.divider()
    col_trend, col_vendors = st.columns([1.1, 1])

    with col_trend:
        st.subheader("Monthly Financial Trend")
        trend_rows = []
        for ym, vals in sorted(all_mis.items()):
            for metric_name, key in [
                ("Revenue", "revenue"),
                ("Expenses", "expenses"),
                ("Net Cash Flow", "net_cash_flow"),
            ]:
                trend_rows.append(
                    {
                        "Month": ym,
                        "Metric": metric_name,
                        "Amount": vals[key],
                        "Formatted": fmt_inr(vals[key]),
                    }
                )
        trend_df = pd.DataFrame(trend_rows)
        chart = (
            alt.Chart(trend_df)
            .mark_line(point=alt.OverlayMarkDef(size=70), strokeWidth=3)
            .encode(
                x=alt.X("Month:N", title=None, axis=alt.Axis(labelAngle=0)),
                y=alt.Y("Amount:Q", title="Amount (₹)", axis=alt.Axis(format="~s")),
                color=alt.Color(
                    "Metric:N",
                    scale=alt.Scale(
                        domain=["Revenue", "Expenses", "Net Cash Flow"],
                        range=["#0b6f66", "#d97706", "#07332e"],
                    ),
                    legend=alt.Legend(orient="top", title=None),
                ),
                tooltip=["Month", "Metric", "Formatted"],
            )
            .properties(height=340)
        )
        st.altair_chart(chart, use_container_width=True)

    with col_vendors:
        st.subheader(f"Top 5 Vendors — {selected_month}")
        if m["top_5_vendors"]:
            v_df = pd.DataFrame(m["top_5_vendors"])
            v_df["Formatted"] = v_df["net_amount"].apply(fmt_inr)
            bar = (
                alt.Chart(v_df)
                .mark_bar(cornerRadiusTopRight=6, cornerRadiusBottomRight=6, color="#0b6f66")
                .encode(
                    x=alt.X("net_amount:Q", title="Net Purchase (₹)", axis=alt.Axis(format="~s")),
                    y=alt.Y("vendor:N", sort="-x", title=None, axis=alt.Axis(labelLimit=240)),
                    tooltip=["vendor", "Formatted"],
                )
                .properties(height=205)
            )
            st.altair_chart(bar, use_container_width=True)
            rows_html = "".join(
                f"<tr><td>{html.escape(r['vendor'])}</td><td class='num'>{html.escape(r['Formatted'])}</td></tr>"
                for _, r in v_df.iterrows()
            )
            st.markdown(
                f"""
                <div class="vendor-table-wrap">
                  <table class="vendor-table">
                    <thead><tr><th>Vendor</th><th class="num">Net Amount (₹)</th></tr></thead>
                    <tbody>{rows_html}</tbody>
                  </table>
                </div>
                """,
                unsafe_allow_html=True,
            )
        else:
            st.write("No vendor purchases recorded in this month.")

# ---------------------------------------------------------------------------
# TAB 2: RECONCILIATION & BRS
# ---------------------------------------------------------------------------
with tab_recon:
    st.subheader(f"Bank Reconciliation Statement (BRS) — {selected_month}")
    brs = mis_calc.compute_brs(selected_month)
    b1, b2, b3 = st.columns(3)
    b1.metric("Tally Book Balance", fmt_inr(brs["book_balance"]))
    b2.metric("Bank Statement Balance", fmt_inr(brs["bank_balance"]))
    b3.metric("Timing / Unbooked Diff", fmt_inr(brs["difference"]))

    col_u1, col_u2 = st.columns(2)
    with col_u1:
        with st.expander(f"Uncleared Tally Vouchers ({len(brs['uncleared_tally'])})"):
            if brs["uncleared_tally"]:
                st.dataframe(pd.DataFrame(brs["uncleared_tally"]), use_container_width=True, hide_index=True)
            else:
                st.success("All Tally vouchers cleared by month end.")
    with col_u2:
        with st.expander(f"Unbooked Bank Lines ({len(brs['unbooked_bank'])})"):
            if brs["unbooked_bank"]:
                st.dataframe(pd.DataFrame(brs["unbooked_bank"]), use_container_width=True, hide_index=True)
            else:
                st.success("All bank lines booked in Tally by month end.")

    st.divider()
    col_stats, col_trace = st.columns([0.85, 1.45])
    with col_stats:
        st.subheader("Link Summary")
        link_stats = db.conn.execute(
            """
            SELECT left_source || ' ↔ ' || right_source AS Pair, match_type AS Type, COUNT(*) AS Links
            FROM reconciliation_links
            GROUP BY Pair, Type
            ORDER BY Pair, Type
            """
        ).fetchall()
        st.dataframe(pd.DataFrame([dict(r) for r in link_stats]), use_container_width=True, hide_index=True)

    with col_trace:
        st.subheader('3-Hop Audit Trail ("Trace the Number")')
        sample_ids = [
            r[0]
            for r in db.conn.execute(
                """
                SELECT left_id FROM reconciliation_links WHERE left_source = 'sap'
                UNION
                SELECT right_id FROM reconciliation_links WHERE right_source = 'bank'
                ORDER BY 1 LIMIT 200
                """
            ).fetchall()
        ]
        col_q1, col_q2 = st.columns(2)
        with col_q1:
            typed_id = st.text_input(
                "Enter Document No, Voucher No, or Txn ID",
                placeholder="e.g. 9000045129 or RCT-0417 or T26070400053",
            )
        with col_q2:
            picked_id = st.selectbox("Or quick-pick a reconciled ID", [""] + sample_ids)

        q = typed_id.strip() or picked_id.strip()
        if q:
            all_links = [
                dict(r)
                for r in db.conn.execute(
                    "SELECT match_id, left_source, left_id, right_source, right_id, match_type, confidence, reason FROM reconciliation_links"
                ).fetchall()
            ]
            adj: dict[tuple[str, str], list[dict]] = {}
            seed_nodes: set[tuple[str, str]] = set()
            for lk in all_links:
                lnode = (lk["left_source"], lk["left_id"])
                rnode = (lk["right_source"], lk["right_id"])
                adj.setdefault(lnode, []).append(lk)
                adj.setdefault(rnode, []).append(lk)
                if lk["left_id"] == q or lk["right_id"] == q:
                    seed_nodes.add(lnode)
                    seed_nodes.add(rnode)

            visited = set(seed_nodes)
            queue = list(seed_nodes)
            chain_links: list[dict] = []
            seen_edges: set[tuple[str, str, str, str]] = set()
            while queue:
                curr = queue.pop(0)
                for lk in adj.get(curr, []):
                    ekey = (lk["left_source"], lk["left_id"], lk["right_source"], lk["right_id"])
                    if ekey not in seen_edges:
                        seen_edges.add(ekey)
                        chain_links.append(lk)
                    for nxt in ((lk["left_source"], lk["left_id"]), (lk["right_source"], lk["right_id"])):
                        if nxt not in visited:
                            visited.add(nxt)
                            queue.append(nxt)

            if chain_links:
                order_map = {"sap": 0, "tally": 1, "bank": 2}
                chain_links.sort(key=lambda x: (order_map.get(x["left_source"], 9), x["left_id"], x["right_id"]))

                sap_ids = sorted(nid for src, nid in visited if src == "sap")
                tally_ids = sorted(nid for src, nid in visited if src == "tally")
                bank_ids = sorted(nid for src, nid in visited if src == "bank")

                sap_rows = (
                    db.conn.execute(
                        f"SELECT document_no, posting_date, document_type, party_name, reference, net_amount, gross_amount FROM sap_invoices WHERE document_no IN ({','.join('?' * len(sap_ids))})",
                        sap_ids,
                    ).fetchall()
                    if sap_ids
                    else []
                )
                tally_rows = (
                    db.conn.execute(
                        f"SELECT voucher_no, voucher_date, voucher_type, party_ledger, amount, narration FROM tally_vouchers WHERE voucher_no IN ({','.join('?' * len(tally_ids))})",
                        tally_ids,
                    ).fetchall()
                    if tally_ids
                    else []
                )
                bank_rows = (
                    db.conn.execute(
                        f"SELECT txn_id, txn_date, direction, amount, description FROM bank_transactions WHERE txn_id IN ({','.join('?' * len(bank_ids))})",
                        bank_ids,
                    ).fetchall()
                    if bank_ids
                    else []
                )

                sap_tally_lk = next((l for l in chain_links if l["left_source"] == "sap"), None)
                tally_bank_lk = next((l for l in chain_links if l["right_source"] == "bank"), None)

                def _pill(lk: dict | None, fallback: str) -> str:
                    if not lk:
                        return f'<span class="pill-amber">{html.escape(fallback)}</span>'
                    cls = "pill-amber" if lk["match_type"] == "review" else "pill-teal"
                    txt = f"{lk['match_type']} ({lk['confidence']:.2f}) · {lk['reason']}"
                    return f'<span class="{cls}">{html.escape(txt)}</span>'

                h1, h2, h3 = st.columns(3)
                with h1:
                    if sap_rows:
                        s0 = sap_rows[0]
                        extra = f" (+{len(sap_rows)-1} more)" if len(sap_rows) > 1 else ""
                        total_gross = sum(float(r["gross_amount"]) for r in sap_rows)
                        st.markdown(
                            f"""
                            <div class="hop-card">
                              <div class="hop-step">01 SAP INVOICE</div>
                              <div class="hop-id">{html.escape(s0['document_no'])}{extra}</div>
                              <div class="hop-meta">
                                <strong>{html.escape(s0['party_name'])}</strong><br/>
                                Gross: <strong>{fmt_inr(total_gross)}</strong><br/>
                                Date: {html.escape(s0['posting_date'])} · Ref: {html.escape(s0['reference'] or '—')}
                              </div>
                              {_pill(sap_tally_lk, 'No SAP invoice link')}
                            </div>
                            """,
                            unsafe_allow_html=True,
                        )
                    else:
                        st.markdown(
                            '<div class="hop-card empty"><div class="hop-step">01 SAP INVOICE</div><div class="hop-id">Non-SAP Entry</div><div class="hop-meta">Overhead / Statutory / Bank Journal</div></div>',
                            unsafe_allow_html=True,
                        )
                with h2:
                    if tally_rows:
                        t0 = tally_rows[0]
                        extra = f" (+{len(tally_rows)-1} more)" if len(tally_rows) > 1 else ""
                        total_t = sum(float(r["amount"]) for r in tally_rows)
                        st.markdown(
                            f"""
                            <div class="hop-card">
                              <div class="hop-step">02 TALLY VOUCHER</div>
                              <div class="hop-id">{html.escape(t0['voucher_no'])}{extra}</div>
                              <div class="hop-meta">
                                <strong>{html.escape(t0['party_ledger'])}</strong><br/>
                                Amount: <strong>{fmt_inr(total_t)}</strong><br/>
                                Date: {html.escape(t0['voucher_date'])} · {html.escape(t0['voucher_type'])}
                              </div>
                              {_pill(sap_tally_lk or tally_bank_lk, 'Pending link')}
                            </div>
                            """,
                            unsafe_allow_html=True,
                        )
                    else:
                        st.markdown(
                            '<div class="hop-card empty"><div class="hop-step">02 TALLY VOUCHER</div><div class="hop-id">No Tally Voucher</div></div>',
                            unsafe_allow_html=True,
                        )
                with h3:
                    if bank_rows:
                        b0 = bank_rows[0]
                        extra = f" (+{len(bank_rows)-1} more)" if len(bank_rows) > 1 else ""
                        total_b = sum(float(r["amount"]) for r in bank_rows)
                        st.markdown(
                            f"""
                            <div class="hop-card">
                              <div class="hop-step">03 BANK SETTLEMENT</div>
                              <div class="hop-id">{html.escape(b0['txn_id'])}{extra}</div>
                              <div class="hop-meta">
                                <strong>{html.escape(b0['direction'].upper())}</strong> · <strong>{fmt_inr(total_b)}</strong><br/>
                                Date: {html.escape(b0['txn_date'])}<br/>
                                {html.escape((b0['description'] or '')[:46])}
                              </div>
                              {_pill(tally_bank_lk, 'No bank settlement')}
                            </div>
                            """,
                            unsafe_allow_html=True,
                        )
                    else:
                        st.markdown(
                            '<div class="hop-card empty"><div class="hop-step">03 BANK SETTLEMENT</div><div class="hop-id">Unsettled at Bank</div></div>',
                            unsafe_allow_html=True,
                        )

                st.write("")
                st.dataframe(pd.DataFrame(chain_links), use_container_width=True, hide_index=True)

                with st.expander("View Underlying Source Records in Chain"):
                    if sap_rows:
                        st.markdown("**SAP Invoices**")
                        st.dataframe(pd.DataFrame([dict(r) for r in sap_rows]), use_container_width=True, hide_index=True)
                    if tally_rows:
                        st.markdown("**Tally Vouchers**")
                        st.dataframe(pd.DataFrame([dict(r) for r in tally_rows]), use_container_width=True, hide_index=True)
                    if bank_rows:
                        st.markdown("**Bank Statement Lines**")
                        st.dataframe(pd.DataFrame([dict(r) for r in bank_rows]), use_container_width=True, hide_index=True)
            else:
                st.info(f"No reconciliation links found for `{q}`.")

# ---------------------------------------------------------------------------
# TAB 3: EXCEPTIONS
# ---------------------------------------------------------------------------
with tab_exc:
    st.subheader("Flagged Exceptions — Finance Review Queue")
    exc_df = pd.DataFrame([dict(r) for r in exc_export_rows])
    if not exc_df.empty:
        counts = exc_df["exception_type"].value_counts().to_dict()
        ecols = st.columns(len(counts) + 1)
        ecols[0].metric("Total Exceptions", len(exc_df))
        for idx, (etype, cnt) in enumerate(sorted(counts.items()), start=1):
            ecols[idx].metric(etype.replace("_", " ").title(), cnt)

        st.write("")
        fcol1, fcol2 = st.columns(2)
        with fcol1:
            types = ["All"] + sorted(exc_df["exception_type"].unique().tolist())
            sel_type = st.selectbox("Filter by Exception Type", types)
        with fcol2:
            sources = ["All"] + sorted(exc_df["source"].unique().tolist())
            sel_source = st.selectbox("Filter by Source", sources)

        if sel_type != "All":
            exc_df = exc_df[exc_df["exception_type"] == sel_type]
        if sel_source != "All":
            exc_df = exc_df[exc_df["source"] == sel_source]
        st.caption(f"Showing {len(exc_df)} exception(s)")
        st.dataframe(exc_df, use_container_width=True, hide_index=True)
    else:
        st.success("No exceptions flagged.")

# ---------------------------------------------------------------------------
# TAB 4: AI RULE ENGINE
# ---------------------------------------------------------------------------
with tab_rules:
    st.subheader("AI Rule Engine — Compiled Rules & Record Provenance")

    compiled_json_path = Path(db_path).parent / "compiled_rules.json"
    rule_hash_val = ""
    ambiguities_list: list = []
    compiled_ast: dict = {}

    if compiled_json_path.exists():
        cr_data = json.loads(compiled_json_path.read_text(encoding="utf-8"))
        rule_hash_val = cr_data.get("rule_hash", "")
        ambiguities_list = cr_data.get("ambiguities") or []
        compiled_ast = cr_data.get("compiled_rules") or {}
    else:
        rulesets = db.conn.execute(
            "SELECT rule_hash, compiled_json, ambiguities_json FROM rule_sets ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if rulesets is not None:
            rule_hash_val = rulesets["rule_hash"]
            ambiguities_list = json.loads(rulesets["ambiguities_json"])
            compiled_ast = json.loads(rulesets["compiled_json"])

    if rule_hash_val:
        st.caption(f"Active Rule Hash: `{rule_hash_val}`")
        if ambiguities_list:
            st.warning(f"{len(ambiguities_list)} ambiguous rule(s) flagged:")
            st.json(ambiguities_list)
        else:
            st.success("0 rule ambiguities detected.")
        with st.expander("View Compiled Rules AST (compiled_rules.json)"):
            st.json(compiled_ast)

    std_count = db.conn.execute("SELECT COUNT(*) FROM standard_records").fetchone()[0]
    if std_count > 0:
        std_rows = db.conn.execute(
            """
            SELECT source, source_id, txn_date, party_id, direction, amount, category, reference, flags, rule_trace
            FROM standard_records
            WHERE txn_date LIKE ?
            ORDER BY txn_date, source, source_id
            """,
            (f"{selected_month}%",),
        ).fetchall()
        std_df = pd.DataFrame([dict(r) for r in std_rows])

        rc1, rc2, rc3 = st.columns(3)
        with rc1:
            src_filter = st.selectbox("Filter by Source", ["All", "sap", "tally", "bank"])
        with rc2:
            cats = ["All"] + sorted(std_df["category"].dropna().unique().tolist()) if not std_df.empty else ["All"]
            cat_filter = st.selectbox("Filter by Category", cats)
        with rc3:
            all_flags = sorted({fl for fl_str in std_df["flags"].dropna() for fl in str(fl_str).split(";") if fl}) if not std_df.empty else []
            flag_filter = st.selectbox("Filter by Flag", ["All"] + all_flags)

        if src_filter != "All":
            std_df = std_df[std_df["source"] == src_filter]
        if cat_filter != "All":
            std_df = std_df[std_df["category"] == cat_filter]
        if flag_filter != "All":
            std_df = std_df[std_df["flags"].fillna("").str.contains(flag_filter, regex=False)]

        st.caption(f"Showing {len(std_df)} standardized record(s) for {selected_month}")
        st.dataframe(std_df.head(500), use_container_width=True, hide_index=True)
    else:
        st.info("No standardized records found. Run with `--rules <rules_file.md>` to populate.")

db.close()
