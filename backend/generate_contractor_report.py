import os
import re
import sys
import json
import argparse
import urllib.request
import urllib.parse
from datetime import datetime
from collections import defaultdict, Counter

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

"""
Amestx TxDOT Contractor Year-Wise Bid Intelligence Excel Generator
==================================================================
Pulls all official TxDOT Rank #1 winning contracts and itemized bid prices
for any contractor (e.g. "Touchstone", "Texas Materials") across all years
from official TxDOT Socrata Bid Tabulations (de7b-7dna) + local monthly caches.

Usage:
    python backend/generate_contractor_report.py "Touchstone"
    python backend/generate_contractor_report.py "Texas Materials"
    python backend/generate_contractor_report.py "Touchstone" "Texas Materials"
"""

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")

MONTH_ABBR = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"
]


def socrata_get_all(dataset_id, select_cols, where_clause, page_size=5000):
    """Paginate through Socrata API until all matching rows are retrieved."""
    all_rows = []
    offset = 0
    while True:
        params = {
            "$select": select_cols,
            "$where": where_clause,
            "$limit": page_size,
            "$offset": offset,
        }
        qs = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
        url = f"https://data.texas.gov/resource/{dataset_id}.json?{qs}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            batch = json.loads(resp.read().decode("utf-8"))
        if not batch:
            break
        all_rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return all_rows


def load_local_project_types():
    """Load rich projectType / typeOfWork from all local monthly_cache_*.json files."""
    by_csj = {}
    if not os.path.exists(DOWNLOADS_DIR):
        return by_csj
    for fname in sorted(os.listdir(DOWNLOADS_DIR)):
        if not (fname.startswith("monthly_cache_") and fname.endswith(".json")):
            continue
        p = os.path.join(DOWNLOADS_DIR, fname)
        try:
            with open(p, "r", encoding="utf-8") as f:
                for row in json.load(f):
                    csj = (row.get("csj") or "").strip()
                    if csj:
                        by_csj[csj] = row
        except Exception:
            pass
    return by_csj


def safe_float(val):
    try:
        return float(val) if val is not None and str(val).strip() != "" else 0.0
    except Exception:
        return 0.0


def safe_int(val):
    try:
        return int(float(val)) if val is not None and str(val).strip() != "" else 0
    except Exception:
        return 0


def parse_let_date(iso_str):
    if not iso_str:
        return "", "", ""
    try:
        dp = str(iso_str).split("T")[0]
        y, m, d = dp.split("-")
        mo_idx = int(m) - 1
        m_label = f"{MONTH_ABBR[mo_idx]} {y}" if 0 <= mo_idx < 12 else f"{y}-{m}"
        return y, f"{y}-{m} ({m_label})", f"{m}/{d}/{y}"
    except Exception:
        return "", "", str(iso_str)


def clean_filename(name):
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_")
    return cleaned or "Contractor"


def fetch_contractor_wins(search_term, local_meta, exact=False):
    """Fetch all Rank #1 winning bid item rows for a contractor across all available years."""
    term_upper = search_term.strip().upper().replace("'", "''")
    select_cols = ",".join([
        "controlling_project_id_ccsj",
        "control_section_job_csj",
        "project_actual_let_date",
        "county",
        "highway",
        "project_classification",
        "project_name",
        "vendor_name",
        "bid_total_amount",
        "sealed_engineer_s_estimate",
        "sealed_engineer_s_estimate_1",
        "bid_code",
        "bid_item_sequence_number",
        "bid_item_description",
        "measurement_unit",
        "bid_item_quantity",
        "bid_item_unit_price_amount",
        "engineer_s_estimate_unit",
    ])
    if exact:
        where_clause = f"upper(vendor_name)='{term_upper}' and bid_rank_sequence_number='1'"
    else:
        where_clause = f"upper(vendor_name) like '%{term_upper}%' and bid_rank_sequence_number='1'"
    print(f"Fetching official TxDOT Rank #1 wins for '{search_term}' from de7b-7dna...")
    raw_rows = socrata_get_all("de7b-7dna", select_cols, where_clause)
    print(f"  -> Retrieved {len(raw_rows):,} itemized bid rows.")

    if not raw_rows:
        return None, [], []

    vendor_counts = Counter((r.get("vendor_name") or "").strip() for r in raw_rows if r.get("vendor_name"))
    primary_vendor = vendor_counts.most_common(1)[0][0]
    all_vendors = sorted(vendor_counts.keys())

    # Group into unique Master Contracts (by controlling_project_id_ccsj) and deduplicated line items
    contracts = {}
    items_dedup = {}

    for r in raw_rows:
        ccsj = (r.get("controlling_project_id_ccsj") or r.get("control_section_job_csj") or "").strip()
        sub_csj = (r.get("control_section_job_csj") or ccsj).strip()
        if not ccsj:
            continue

        yr, month_disp, let_date = parse_let_date(r.get("project_actual_let_date"))
        if not yr:
            continue

        loc = local_meta.get(ccsj, {})
        raw_ptype = loc.get("projectType") or loc.get("typeOfWork") or r.get("project_classification") or "Highway Construction"
        ptype = " ".join(str(raw_ptype).strip().split())
        county = (loc.get("county") or r.get("county") or "N/A").strip()
        highway = (loc.get("highway") or r.get("highway") or "N/A").strip()
        proj_name = (r.get("project_name") or loc.get("projectName") or loc.get("projectDescription") or ptype).strip()
        vendor_name = (r.get("vendor_name") or primary_vendor).strip()

        bid_total = safe_float(r.get("bid_total_amount"))
        eng_est = max(
            safe_float(r.get("sealed_engineer_s_estimate")),
            safe_float(r.get("sealed_engineer_s_estimate_1")),
            safe_float(loc.get("estimate")),
        )

        if ccsj not in contracts:
            contracts[ccsj] = {
                "year": yr,
                "month_disp": month_disp,
                "let_date": let_date,
                "let_iso": (r.get("project_actual_let_date") or "")[:10],
                "csj": ccsj,
                "county": county,
                "highway": highway,
                "project_type": ptype,
                "project_name": proj_name,
                "vendor_name": vendor_name,
                "winning_bid": bid_total,
                "eng_est": eng_est,
                "item_count": 0,
            }
        else:
            if bid_total > contracts[ccsj]["winning_bid"]:
                contracts[ccsj]["winning_bid"] = bid_total
            if eng_est > contracts[ccsj]["eng_est"]:
                contracts[ccsj]["eng_est"] = eng_est

        bid_code_raw = (r.get("bid_code") or "").strip()
        seq_num = safe_int(r.get("bid_item_sequence_number"))
        if bid_code_raw:
            item_key = (ccsj, sub_csj, bid_code_raw, seq_num)
            qty = safe_float(r.get("bid_item_quantity"))
            unit_price = safe_float(r.get("bid_item_unit_price_amount"))
            eng_unit = safe_float(r.get("engineer_s_estimate_unit"))
            if item_key not in items_dedup:
                items_dedup[item_key] = {
                    "year": yr,
                    "month_disp": month_disp,
                    "let_date": let_date,
                    "let_iso": (r.get("project_actual_let_date") or "")[:10],
                    "csj": ccsj,
                    "sub_csj": sub_csj,
                    "county": county,
                    "highway": highway,
                    "project_type": ptype,
                    "vendor_name": vendor_name,
                    "seq": seq_num,
                    "item_code": bid_code_raw.replace("-", " "),
                    "description": (r.get("bid_item_description") or "").strip(),
                    "unit": (r.get("measurement_unit") or "").strip(),
                    "quantity": qty,
                    "unit_price": unit_price,
                    "eng_unit_price": eng_unit,
                }

    # Count items per contract
    for it in items_dedup.values():
        if it["csj"] in contracts:
            contracts[it["csj"]]["item_count"] += 1

    contract_list = sorted(
        contracts.values(),
        key=lambda c: (-int(c["year"]), c["let_iso"], c["csj"]),
    )
    item_list = sorted(
        items_dedup.values(),
        key=lambda it: (-int(it["year"]), it["let_iso"], it["csj"], it["seq"], it["item_code"]),
    )

    info = {
        "search_term": search_term,
        "primary_vendor": primary_vendor,
        "matched_vendors": all_vendors,
    }
    return info, contract_list, item_list


def write_contractor_excel(info, contracts, items, out_path):
    wb = openpyxl.Workbook()

    # Palette & Styles
    navy_fill = PatternFill("solid", fgColor="1E293B")
    subhdr_fill = PatternFill("solid", fgColor="0F172A")
    accent_fill = PatternFill("solid", fgColor="0284C7")
    accent2_fill = PatternFill("solid", fgColor="0369A1")
    zebra_fill = PatternFill("solid", fgColor="F8FAFC")
    total_fill = PatternFill("solid", fgColor="E2E8F0")

    title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="CBD5E1")
    sec_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    hdr_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, color="0F172A")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    green_font = Font(name="Calibri", size=10, bold=True, color="047857")
    total_font = Font(name="Calibri", size=10, bold=True, color="0F172A")

    thin_side = Side(style="thin", color="CBD5E1")
    med_navy = Side(style="medium", color="1E293B")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    total_border = Border(top=med_navy, bottom=med_navy, left=thin_side, right=thin_side)

    currency_fmt = "$#,##0.00"
    qty_fmt = "#,##0.00"
    int_fmt = "#,##0"
    pct_fmt = "0.0%"

    vendor_title = info["primary_vendor"]
    years_present = sorted(set(c["year"] for c in contracts), reverse=True)
    years_span = f"{years_present[-1]} - {years_present[0]}" if len(years_present) > 1 else years_present[0]
    generated_str = datetime.now().strftime("%m/%d/%Y %I:%M %p")

    def style_banner(ws, title, subtitle, max_col):
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_col)
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=max_col)
        c1 = ws.cell(row=1, column=1, value=title)
        c1.font = title_font
        c1.fill = navy_fill
        c1.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[1].height = 28

        c2 = ws.cell(row=2, column=1, value=subtitle)
        c2.font = subtitle_font
        c2.fill = subhdr_fill
        c2.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[2].height = 20

    def style_header_row(ws, row_idx, headers, fill=accent_fill):
        ws.row_dimensions[row_idx].height = 24
        for col_idx, text in enumerate(headers, start=1):
            c = ws.cell(row=row_idx, column=col_idx, value=text)
            c.font = hdr_font
            c.fill = fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = cell_border

    # =========================================================================
    # SHEET 1: Year-Wise Summary (+ Monthly Breakdown)
    # =========================================================================
    ws1 = wb.active
    ws1.title = "Year-Wise Summary"
    ws1.views.sheetView[0].showGridLines = True

    s1_headers = [
        "Year",
        "Projects Won",
        "Total Winning Bid Value ($)",
        "Total Engineer's Estimate ($)",
        "Average Project Value ($)",
        "Variance vs Estimate ($)",
        "Variance (%)",
        "Total Pay Items",
        "Counties Won",
        "Top Project Type",
    ]
    style_banner(
        ws1,
        f"Contractor Bid Intelligence: {vendor_title} (Year-Wise {years_span})",
        f"Official TxDOT Bid Tabulations (amestx.com / de7b-7dna) | {len(contracts):,} Projects Won | {len(items):,} Itemized Prices | Generated {generated_str}",
        len(s1_headers),
    )
    style_header_row(ws1, 4, s1_headers)

    by_year_contracts = defaultdict(list)
    for c in contracts:
        by_year_contracts[c["year"]].append(c)

    by_year_items = defaultdict(list)
    for it in items:
        by_year_items[it["year"]].append(it)

    for idx, yr in enumerate(years_present, start=5):
        ws1.row_dimensions[idx].height = 21
        y_con = by_year_contracts[yr]
        y_its = by_year_items[yr]
        tot_bid = sum(x["winning_bid"] for x in y_con)
        tot_est = sum(x["eng_est"] for x in y_con)
        counties_cnt = len(set(x["county"] for x in y_con if x["county"] and x["county"] != "N/A"))
        top_pt, top_pt_n = Counter(x["project_type"] for x in y_con).most_common(1)[0]

        vals = [
            int(yr),
            len(y_con),
            tot_bid,
            tot_est,
            f"=IF(B{idx}>0,C{idx}/B{idx},0)",
            f"=C{idx}-D{idx}",
            f"=IF(D{idx}>0,(C{idx}-D{idx})/D{idx},0)",
            len(y_its),
            counties_cnt,
            f"{top_pt} ({top_pt_n})",
        ]
        is_alt = (idx % 2 == 0)
        for col_idx, val in enumerate(vals, start=1):
            c = ws1.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 2) else body_font
            c.border = cell_border
            if is_alt:
                c.fill = zebra_fill
            if col_idx in (3, 4, 5, 6):
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
                if col_idx == 3:
                    c.font = green_font
            elif col_idx == 7:
                c.number_format = pct_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx in (1, 2, 8, 9):
                c.number_format = "0" if col_idx == 1 else int_fmt
                c.alignment = Alignment(horizontal="center", vertical="center")
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

    tot_row1 = len(years_present) + 5
    ws1.row_dimensions[tot_row1].height = 24
    tot_vals1 = [
        "ALL YEARS TOTAL",
        f"=SUM(B5:B{tot_row1-1})",
        f"=SUM(C5:C{tot_row1-1})",
        f"=SUM(D5:D{tot_row1-1})",
        f"=IF(B{tot_row1}>0,C{tot_row1}/B{tot_row1},0)",
        f"=C{tot_row1}-D{tot_row1}",
        f"=IF(D{tot_row1}>0,(C{tot_row1}-D{tot_row1})/D{tot_row1},0)",
        f"=SUM(H5:H{tot_row1-1})",
        len(set(x["county"] for x in contracts if x["county"] and x["county"] != "N/A")),
        "",
    ]
    for col_idx, val in enumerate(tot_vals1, start=1):
        c = ws1.cell(row=tot_row1, column=col_idx, value=val)
        c.font = total_font
        c.fill = total_fill
        c.border = total_border
        if col_idx in (3, 4, 5, 6):
            c.number_format = currency_fmt
            c.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx == 7:
            c.number_format = pct_fmt
            c.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx in (2, 8, 9):
            c.number_format = int_fmt
            c.alignment = Alignment(horizontal="center", vertical="center")
        else:
            c.alignment = Alignment(horizontal="left" if col_idx == 1 else "center", vertical="center")

    # Secondary Table on Sheet 1: Monthly Breakdown by Year
    sec_row = tot_row1 + 3
    ws1.merge_cells(start_row=sec_row, start_column=1, end_row=sec_row, end_column=7)
    sc = ws1.cell(row=sec_row, column=1, value="Monthly Winning Activity Breakdown (Year-Wise)")
    sc.font = sec_font
    sc.fill = navy_fill
    sc.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws1.row_dimensions[sec_row].height = 24

    m_hdr_row = sec_row + 1
    style_header_row(ws1, m_hdr_row, [
        "Year", "Month", "Projects Won", "Total Winning Bid ($)",
        "Total Engineer's Estimate ($)", "Variance vs Est ($)", "Variance (%)"
    ], fill=accent2_fill)

    by_ym = defaultdict(list)
    for c in contracts:
        by_ym[(c["year"], c["month_disp"])].append(c)

    sorted_yms = sorted(by_ym.keys(), key=lambda kv: (kv[0], kv[1]), reverse=True)
    m_start = m_hdr_row + 1
    for i_m, (yr, m_disp) in enumerate(sorted_yms):
        r_idx = m_start + i_m
        ws1.row_dimensions[r_idx].height = 19
        m_con = by_ym[(yr, m_disp)]
        m_bid = sum(x["winning_bid"] for x in m_con)
        m_est = sum(x["eng_est"] for x in m_con)
        m_vals = [
            int(yr),
            m_disp,
            len(m_con),
            m_bid,
            m_est,
            f"=D{r_idx}-E{r_idx}",
            f"=IF(E{r_idx}>0,(D{r_idx}-E{r_idx})/E{r_idx},0)",
        ]
        is_alt = (r_idx % 2 == 0)
        for col_idx, val in enumerate(m_vals, start=1):
            c = ws1.cell(row=r_idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 2) else body_font
            c.border = cell_border
            if is_alt:
                c.fill = zebra_fill
            if col_idx in (4, 5, 6):
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx == 7:
                c.number_format = pct_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx in (1, 3):
                c.number_format = "0" if col_idx == 1 else int_fmt
                c.alignment = Alignment(horizontal="center", vertical="center")
            else:
                c.alignment = Alignment(horizontal="center", vertical="center")

    ws1.freeze_panes = "A5"
    for col_idx, w in enumerate([16, 22, 24, 24, 22, 22, 14, 16, 15, 36], start=1):
        ws1.column_dimensions[get_column_letter(col_idx)].width = w

    # =========================================================================
    # SHEET 2: Winning Projects by CSJ (All Years)
    # =========================================================================
    ws2 = wb.create_sheet("Winning Projects by CSJ")
    ws2.views.sheetView[0].showGridLines = True

    s2_headers = [
        "Year",
        "Bid Tabulation Month",
        "Let Date",
        "CSJ (CCSJ)",
        "County",
        "Highway",
        "Project Type",
        "Project Name",
        "# Pay Items",
        "Winning Bid Total ($)",
        "Engineer's Estimate ($)",
        "Variance vs Est ($)",
        "Variance (%)",
    ]
    style_banner(
        ws2,
        f"All Winning Projects by CSJ - {vendor_title} ({years_span})",
        f"{len(contracts):,} Master Contracts Won | Use the Year filter on Row 4 to isolate 2025, 2026, or any individual year",
        len(s2_headers),
    )
    style_header_row(ws2, 4, s2_headers)

    for idx, c_rec in enumerate(contracts, start=5):
        ws2.row_dimensions[idx].height = 19
        is_alt = (idx % 2 == 0)
        vals = [
            int(c_rec["year"]),
            c_rec["month_disp"],
            c_rec["let_date"],
            c_rec["csj"],
            c_rec["county"],
            c_rec["highway"],
            c_rec["project_type"],
            c_rec["project_name"],
            c_rec["item_count"],
            c_rec["winning_bid"],
            c_rec["eng_est"],
            f"=J{idx}-K{idx}",
            f"=IF(K{idx}>0,(J{idx}-K{idx})/K{idx},0)",
        ]
        for col_idx, val in enumerate(vals, start=1):
            c = ws2.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 4) else body_font
            c.border = cell_border
            if is_alt:
                c.fill = zebra_fill
            if col_idx in (10, 11, 12):
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
                if col_idx == 10:
                    c.font = green_font
            elif col_idx == 13:
                c.number_format = pct_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx in (1, 2, 3, 4, 9):
                c.alignment = Alignment(horizontal="center", vertical="center")
                if col_idx == 1:
                    c.number_format = "0"
                elif col_idx == 9:
                    c.number_format = int_fmt
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

    tot_row2 = len(contracts) + 5
    ws2.row_dimensions[tot_row2].height = 24
    for col_idx in range(1, len(s2_headers) + 1):
        c = ws2.cell(row=tot_row2, column=col_idx)
        c.fill = total_fill
        c.border = total_border
        c.font = total_font
    ws2.cell(row=tot_row2, column=1, value=f"TOTAL ({len(contracts):,})")
    ws2.cell(row=tot_row2, column=9, value=f"=SUM(I5:I{tot_row2-1})").number_format = int_fmt
    ws2.cell(row=tot_row2, column=10, value=f"=SUM(J5:J{tot_row2-1})").number_format = currency_fmt
    ws2.cell(row=tot_row2, column=11, value=f"=SUM(K5:K{tot_row2-1})").number_format = currency_fmt
    ws2.cell(row=tot_row2, column=12, value=f"=J{tot_row2}-K{tot_row2}").number_format = currency_fmt
    ws2.cell(row=tot_row2, column=13, value=f"=IF(K{tot_row2}>0,(J{tot_row2}-K{tot_row2})/K{tot_row2},0)").number_format = pct_fmt

    ws2.freeze_panes = "A5"
    ws2.auto_filter.ref = f"A4:{get_column_letter(len(s2_headers))}{tot_row2-1}"
    for col_idx, w in enumerate([10, 21, 13, 15, 16, 14, 30, 42, 12, 22, 22, 20, 14], start=1):
        ws2.column_dimensions[get_column_letter(col_idx)].width = w

    # Helper to render an Item Prices by CSJ sheet (reused for All Years + dedicated 2025 sheet!)
    def write_items_sheet(ws, title, subtitle, sheet_items):
        ws.views.sheetView[0].showGridLines = True
        headers = [
            "Year",
            "Let Date",
            "CSJ (CCSJ)",
            "Sub-CSJ",
            "County",
            "Project Type",
            "Seq #",
            "Item Code",
            "Item Description",
            "Unit",
            "Quantity",
            "Contractor Unit Price ($)",
            "Extended Bid Price ($)",
            "Eng. Est. Unit Price ($)",
            "Unit Diff vs Est ($)",
            "Unit Diff (%)",
        ]
        style_banner(ws, title, subtitle, len(headers))
        style_header_row(ws, 4, headers)

        for idx, it in enumerate(sheet_items, start=5):
            ws.row_dimensions[idx].height = 19
            is_alt = (idx % 2 == 0)
            vals = [
                int(it["year"]),
                it["let_date"],
                it["csj"],
                it["sub_csj"],
                it["county"],
                it["project_type"],
                it["seq"],
                it["item_code"],
                it["description"],
                it["unit"],
                it["quantity"],
                it["unit_price"],
                f"=K{idx}*L{idx}",
                it["eng_unit_price"],
                f"=IF(N{idx}>0,L{idx}-N{idx},0)",
                f"=IF(N{idx}>0,(L{idx}-N{idx})/N{idx},0)",
            ]
            for col_idx, val in enumerate(vals, start=1):
                c = ws.cell(row=idx, column=col_idx, value=val)
                c.font = bold_font if col_idx in (3, 8) else body_font
                c.border = cell_border
                if is_alt:
                    c.fill = zebra_fill
                if col_idx in (12, 13, 14, 15):
                    c.number_format = currency_fmt
                    c.alignment = Alignment(horizontal="right", vertical="center")
                    if col_idx == 12:
                        c.font = green_font
                elif col_idx == 11:
                    c.number_format = qty_fmt
                    c.alignment = Alignment(horizontal="right", vertical="center")
                elif col_idx == 16:
                    c.number_format = pct_fmt
                    c.alignment = Alignment(horizontal="right", vertical="center")
                elif col_idx in (1, 2, 3, 4, 7, 8, 10):
                    c.alignment = Alignment(horizontal="center", vertical="center")
                    if col_idx in (1, 7):
                        c.number_format = "0"
                else:
                    c.alignment = Alignment(horizontal="left", vertical="center")

        tot_r = len(sheet_items) + 5
        ws.row_dimensions[tot_r].height = 24
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=tot_r, column=col_idx)
            c.fill = total_fill
            c.border = total_border
            c.font = total_font
        ws.cell(row=tot_r, column=1, value=f"TOTAL ({len(sheet_items):,} ITEMS)")
        if sheet_items:
            ws.cell(row=tot_r, column=13, value=f"=SUM(M5:M{tot_r-1})").number_format = currency_fmt

        ws.freeze_panes = "A5"
        if sheet_items:
            ws.auto_filter.ref = f"A4:{get_column_letter(len(headers))}{tot_r-1}"
        widths = [9, 12, 14, 14, 15, 26, 8, 13, 44, 8, 14, 21, 21, 20, 18, 13]
        for col_idx, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(col_idx)].width = w

    # =========================================================================
    # SHEET 3: Item Prices by CSJ (All Years)
    # =========================================================================
    ws3 = wb.create_sheet("Item Prices by CSJ (All)")
    write_items_sheet(
        ws3,
        f"Itemized Bid Prices by CSJ - {vendor_title} (All Years: {years_span})",
        f"{len(items):,} Winning Bid Line Items across {len(contracts):,} Projects | Exact contractor unit prices vs. TxDOT Engineer's Estimate",
        items,
    )

    # =========================================================================
    # SHEET 4: Dedicated 2025 Item Prices by CSJ (if 2025 wins exist)
    # =========================================================================
    items_2025 = [it for it in items if it["year"] == "2025"]
    contracts_2025 = [c for c in contracts if c["year"] == "2025"]
    if items_2025:
        ws4 = wb.create_sheet("2025 Item Prices by CSJ")
        tot_2025_val = sum(c["winning_bid"] for c in contracts_2025)
        write_items_sheet(
            ws4,
            f"2025 Winning Item Prices by CSJ - {vendor_title}",
            f"2025 Summary: {len(contracts_2025):,} Projects Won | Total Value: ${tot_2025_val:,.2f} | {len(items_2025):,} Itemized Bid Prices",
            items_2025,
        )

    # =========================================================================
    # SHEET 5: Year-Wise Item Pricing Benchmark (by Item Code & Year)
    # =========================================================================
    ws5 = wb.create_sheet("Item Pricing Benchmark")
    ws5.views.sheetView[0].showGridLines = True

    s5_headers = [
        "Year",
        "Item Code",
        "Item Description",
        "Unit",
        "CSJs Won",
        "Total Quantity Won",
        "Min Unit Price ($)",
        "Avg Unit Price ($)",
        "Weighted Avg Price ($)",
        "Max Unit Price ($)",
        "Total Extended Value ($)",
    ]
    style_banner(
        ws5,
        f"Year-Wise Unit Price Benchmark by Item Code - {vendor_title}",
        "Compare min, average, weighted-average & max unit prices bid by this contractor for each TxDOT Item Code across years",
        len(s5_headers),
    )
    style_header_row(ws5, 4, s5_headers)

    grp_items = defaultdict(list)
    for it in items:
        grp_items[(it["year"], it["item_code"], it["unit"])].append(it)

    bench_rows = []
    for (yr, code, unit), grp in grp_items.items():
        desc = Counter(x["description"] for x in grp if x["description"]).most_common(1)
        desc_str = desc[0][0] if desc else ""
        csj_cnt = len(set(x["csj"] for x in grp))
        tot_qty = sum(x["quantity"] for x in grp)
        prices = [x["unit_price"] for x in grp]
        tot_ext = sum(x["quantity"] * x["unit_price"] for x in grp)
        w_avg = (tot_ext / tot_qty) if tot_qty > 0 else (sum(prices) / len(prices))
        bench_rows.append({
            "year": yr,
            "code": code,
            "desc": desc_str,
            "unit": unit,
            "csj_cnt": csj_cnt,
            "tot_qty": tot_qty,
            "min_p": min(prices),
            "avg_p": sum(prices) / len(prices),
            "w_avg": w_avg,
            "max_p": max(prices),
            "tot_ext": tot_ext,
        })
    bench_rows.sort(key=lambda b: (-int(b["year"]), -b["tot_ext"]))

    for idx, br in enumerate(bench_rows, start=5):
        ws5.row_dimensions[idx].height = 19
        is_alt = (idx % 2 == 0)
        vals = [
            int(br["year"]),
            br["code"],
            br["desc"],
            br["unit"],
            br["csj_cnt"],
            br["tot_qty"],
            br["min_p"],
            br["avg_p"],
            br["w_avg"],
            br["max_p"],
            br["tot_ext"],
        ]
        for col_idx, val in enumerate(vals, start=1):
            c = ws5.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 2) else body_font
            c.border = cell_border
            if is_alt:
                c.fill = zebra_fill
            if col_idx in (7, 8, 9, 10, 11):
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
                if col_idx == 9:
                    c.font = green_font
            elif col_idx == 6:
                c.number_format = qty_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx in (1, 2, 4, 5):
                c.alignment = Alignment(horizontal="center", vertical="center")
                if col_idx == 1:
                    c.number_format = "0"
                elif col_idx == 5:
                    c.number_format = int_fmt
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

    ws5.freeze_panes = "A5"
    if bench_rows:
        ws5.auto_filter.ref = f"A4:{get_column_letter(len(s5_headers))}{len(bench_rows)+4}"
    for col_idx, w in enumerate([10, 14, 46, 9, 12, 18, 18, 18, 20, 18, 22], start=1):
        ws5.column_dimensions[get_column_letter(col_idx)].width = w

    wb.save(out_path)
    print(f"\nSaved: {out_path}")
    for yr in years_present:
        y_con = by_year_contracts[yr]
        y_its = by_year_items[yr]
        print(f"  {yr}: {len(y_con):3d} projects won | ${sum(x['winning_bid'] for x in y_con):15,.2f} | {len(y_its):4d} item prices")


def main():
    parser = argparse.ArgumentParser(description="Generate Year-Wise Contractor Bid Intelligence Excel Report")
    parser.add_argument("contractors", nargs="*", default=["Touchstone", "Texas Materials"],
                        help="One or more contractor name keywords (e.g. 'Touchstone' 'Texas Materials')")
    parser.add_argument("--exact", action="store_true",
                        help="Match exact official TxDOT vendor_name instead of substring LIKE")
    args = parser.parse_args()

    local_meta = load_local_project_types()
    for term in args.contractors:
        print("\n============================================================")
        print(f"  GENERATING CONTRACTOR REPORT: {term}")
        print("============================================================")
        info, contracts, items = fetch_contractor_wins(term, local_meta, exact=args.exact)
        if not info or not contracts:
            print(f"No Rank #1 winning bids found for '{term}'.")
            continue
        fname = f"Contractor_Report_{clean_filename(info['primary_vendor'])}_Yearwise.xlsx"
        out_path = os.path.join(BACKEND_DIR, fname)
        write_contractor_excel(info, contracts, items, out_path)


if __name__ == "__main__":
    main()
