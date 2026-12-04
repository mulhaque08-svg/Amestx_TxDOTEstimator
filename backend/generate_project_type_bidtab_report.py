import os
import json
import urllib.request
import urllib.parse
from datetime import datetime
from collections import defaultdict, Counter

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

"""
Amestx TxDOT 12-Month Project Type & Bid Tabulation Excel Report Generator
==========================================================================
Compiles a rolling 12-month Excel workbook in backend/ containing:
  1. Project Type Summary       - Totals, averages, variance vs estimate, top winner per Project Type
  2. Project Type x Month       - 12-month winning bid matrix by Project Type
  3. All Bid Tabulations (12Mo) - Complete contract-level detail with Project Type, Month,
                                  Bid Winner Name, Winning Bid Value, Estimate, & Bidder Count
  4. Top Bid Winners (12Mo)     - Contractor leaderboard ranked by total winning bid value

Data sources (identical to https://amestx.com/app.html):
  - TxDOT Socrata de7b-7dna (Official Bid Tabulations - Rank #1 Low Bidder & Winning Bid Total)
  - TxDOT Socrata drau-zphx (Official Letting Metadata - Type of Work, District, Estimate)
  - Local monthly_cache_YYYY-MM.json files in downloads/
"""

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")

MONTH_ABBR = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"
]


def get_last_12_months():
    """Return rolling 12-month list of (YYYY-MM, 'Mon YYYY') ending with current calendar month."""
    now = datetime.now()
    end_ym = now.year * 12 + (now.month - 1)
    start_ym = end_ym - 11
    months = []
    for ym in range(start_ym, end_ym + 1):
        yr, m0 = divmod(ym, 12)
        mo = m0 + 1
        months.append((f"{yr:04d}-{mo:02d}", f"{MONTH_ABBR[m0]} {yr}"))
    nyr, nm0 = divmod(end_ym + 1, 12)
    start_iso = f"{months[0][0]}-01T00:00:00"
    end_iso = f"{nyr:04d}-{nm0 + 1:02d}-01T00:00:00"
    return months, start_iso, end_iso


def socrata_get(dataset_id, params):
    qs = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
    url = f"https://data.texas.gov/resource/{dataset_id}.json?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


def normalize_project_type(raw):
    if not raw:
        return "Unspecified / Other"
    s = " ".join(str(raw).strip().split())
    if not s:
        return "Unspecified / Other"
    # Normalize ALL-CAPS strings cleanly to Title Case while preserving common TxDOT acronyms
    acronyms = {
        "MBGF": "MBGF", "IH": "IH", "US": "US", "SH": "SH", "FM": "FM",
        "ROW": "ROW", "ITS": "ITS", "LRA": "LRA", "HMA": "HMA", "ACP": "ACP",
        "PCC": "PCC", "HMAC": "HMAC", "LED": "LED", "ADA": "ADA", "RPM": "RPM",
        "CTB": "CTB", "TMA": "TMA", "BPM": "BPM", "RMC": "RMC", "MMC": "MMC",
        "TY": "TY", "GR": "GR", "AC": "AC", "DC": "DC", "SW3P": "SW3P",
    }
    if s.isupper():
        words = s.split(" ")
        out = []
        for w in words:
            clean_w = w.strip("()/,.-")
            if clean_w in acronyms:
                out.append(w)
            elif "/" in w:
                out.append("/".join(p if p in acronyms else p.capitalize() for p in w.split("/")))
            elif "-" in w:
                out.append("-".join(p if p in acronyms else p.capitalize() for p in w.split("-")))
            else:
                out.append(w.capitalize())
        s = " ".join(out)
    # Harmonize common minor capitalization/punctuation variants
    lower_map = {
        "seal coat": "Seal Coat",
        "crack seal": "Crack Seal",
        "mowing highway right of way": "Mowing Highway Right of Way",
        "bridge replacement": "Bridge Replacement",
        "bridge maintenance": "Bridge Maintenance",
        "bridge preventative maintenance": "Bridge Preventative Maintenance",
        "bridge preventative maintenance - sealed": "Bridge Preventative Maintenance",
        "preventive maintenance": "Preventive Maintenance",
        "preventative maintenance": "Preventive Maintenance",
        "rehabilitate existing roadway": "Rehabilitate Existing Roadway",
        "rehabilitation of existing road": "Rehabilitate Existing Roadway",
        "hot mix": "Hot Mix Asphalt",
        "hot mix asphalt": "Hot Mix Asphalt",
        "limestone rock asphalt": "Limestone Rock Asphalt",
        "aggregate": "Aggregate",
        "emulsion": "Emulsion",
        "winter weather material": "Winter Weather Material",
        "de-icing salt": "De-Icing Salt",
        "litter removal": "Litter Removal",
        "tree trimming and brush removal": "Tree Trimming and Brush Removal",
        "metal beam guard fence repair": "Metal Beam Guard Fence Repair",
        "cable barrier repair": "Cable Barrier Repair",
        "sweeping and debris removal": "Sweeping and Debris Removal",
        "hazard elimination & safety": "Hazard Elimination & Safety",
        "safety improvement projects": "Safety Improvement Projects",
        "routine maintenance project - sealed": "Routine Maintenance Project",
        "routine maintenance project": "Routine Maintenance Project",
        "material maintenance project": "Material Maintenance Project",
    }
    return lower_map.get(s.lower(), s)


def is_generic_type(s):
    if not s:
        return True
    low = s.strip().lower()
    return low in (
        "", "unspecified / other", "construction", "highway construction",
        "maintenance", "routine maintenance project", "routine maintenance project - sealed",
        "material maintenance project", "state use project", "other"
    )


def load_local_monthly_metadata(month_codes):
    """Load local monthly_cache_YYYY-MM.json files for rich Project Type & metadata."""
    meta_by_csj = {}
    for m_code, _ in month_codes:
        p = os.path.join(DOWNLOADS_DIR, f"monthly_cache_{m_code}.json")
        if not os.path.exists(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                for row in json.load(f):
                    csj = (row.get("csj") or "").strip()
                    if csj:
                        meta_by_csj[csj] = row
        except Exception as e:
            print(f"Warning: could not read {p}: {e}")
    return meta_by_csj


def fetch_all_bid_tabulation_winners(start_iso, end_iso):
    """Fetch official Rank #1 winners, bidder counts, and drau-zphx work types for the 12-month window."""
    print(f"Fetching official TxDOT Bid Tabulations (de7b-7dna) for {start_iso[:10]} to {end_iso[:10]}...")
    winners = socrata_get("de7b-7dna", {
        "$select": (
            "controlling_project_id_ccsj, "
            "max(project_actual_let_date) as let_date, "
            "max(county) as county, "
            "max(highway) as highway, "
            "max(project_classification) as proj_class, "
            "max(project_name) as proj_name, "
            "max(vendor_name) as winner, "
            "max(bid_total_amount) as winning_bid, "
            "max(sealed_engineer_s_estimate) as eng_est, "
            "max(sealed_engineer_s_estimate_1) as eng_est_1"
        ),
        "$where": (
            f"project_actual_let_date >= '{start_iso}' "
            f"and project_actual_let_date < '{end_iso}' "
            "and bid_rank_sequence_number='1'"
        ),
        "$group": "controlling_project_id_ccsj",
        "$limit": 5000,
    })
    print(f"  -> Retrieved {len(winners)} Rank #1 bid winners.")

    print("Fetching bidder counts per contract (de7b-7dna)...")
    bidder_counts_raw = socrata_get("de7b-7dna", {
        "$select": "controlling_project_id_ccsj, count(distinct vendor_name) as bidder_cnt",
        "$where": (
            f"project_actual_let_date >= '{start_iso}' "
            f"and project_actual_let_date < '{end_iso}' "
            "and bid_rank_sequence_number != 'EE'"
        ),
        "$group": "controlling_project_id_ccsj",
        "$limit": 5000,
    })
    bidder_counts = {
        (r.get("controlling_project_id_ccsj") or "").strip(): int(r.get("bidder_cnt") or 0)
        for r in bidder_counts_raw
    }

    print("Fetching TxDOT Project Types & Districts (drau-zphx)...")
    drau_rows = socrata_get("drau-zphx", {
        "$select": (
            "controlling_project_id_ccsj, "
            "max(type_of_work) as type_of_work, "
            "max(short_description) as short_desc, "
            "max(project_classification) as proj_class, "
            "max(project_description) as proj_desc, "
            "max(district_division) as district, "
            "max(let_type_description) as let_type, "
            "max(sealed_engineer_s_estimate) as eng_est"
        ),
        "$where": (
            f"(project_approved_let_date >= '{start_iso}' and project_approved_let_date < '{end_iso}') "
            f"or (project_estimated_let_date >= '{start_iso}' and project_estimated_let_date < '{end_iso}') "
            f"or (bid_received_until_date_and >= '{start_iso}' and bid_received_until_date_and < '{end_iso}')"
        ),
        "$group": "controlling_project_id_ccsj",
        "$limit": 5000,
    })
    drau_by_csj = {
        (r.get("controlling_project_id_ccsj") or "").strip(): r
        for r in drau_rows if r.get("controlling_project_id_ccsj")
    }
    print(f"  -> Retrieved {len(drau_by_csj)} drau-zphx project metadata records.")
    return winners, bidder_counts, drau_by_csj


def safe_float(val):
    try:
        return float(val) if val is not None and str(val).strip() != "" else 0.0
    except Exception:
        return 0.0


def format_let_date(iso_str):
    if not iso_str:
        return ""
    try:
        date_part = iso_str.split("T")[0]
        y, m, d = date_part.split("-")
        return f"{m}/{d}/{y}"
    except Exception:
        return str(iso_str)


def build_records(months, winners, bidder_counts, drau_by_csj, local_meta):
    month_label_map = {code: label for code, label in months}
    records = []

    for w in winners:
        csj = (w.get("controlling_project_id_ccsj") or "").strip()
        if not csj:
            continue

        let_iso = w.get("let_date") or ""
        month_code = let_iso[:7]
        if month_code not in month_label_map:
            continue

        loc = local_meta.get(csj, {})
        dr = drau_by_csj.get(csj, {})

        # Choose the richest Project Type matching https://amestx.com/app.html
        candidates = [
            dr.get("type_of_work"),
            loc.get("projectType"),
            loc.get("typeOfWork"),
            dr.get("short_desc"),
            w.get("proj_class"),
            dr.get("proj_class"),
        ]
        chosen_type = ""
        for c in candidates:
            if c and not is_generic_type(c):
                chosen_type = c
                break
        if not chosen_type:
            for c in candidates:
                if c and str(c).strip():
                    chosen_type = c
                    break
        project_type = normalize_project_type(chosen_type)

        winner_name = (w.get("winner") or "").strip()
        if winner_name.upper().startswith("(INACTIVE)"):
            winner_name = winner_name[10:].strip()

        winning_bid = safe_float(w.get("winning_bid"))
        eng_est = max(
            safe_float(w.get("eng_est")),
            safe_float(w.get("eng_est_1")),
            safe_float(dr.get("eng_est")),
            safe_float(loc.get("estimate")),
        )

        county = (loc.get("county") or w.get("county") or "N/A").strip()
        district = (dr.get("district") or "").strip()
        highway = (loc.get("highway") or w.get("highway") or "N/A").strip()
        proj_desc = (dr.get("proj_desc") or loc.get("projectDescription") or w.get("proj_name") or loc.get("projectName") or "").strip()
        let_type = (dr.get("let_type") or loc.get("letType") or "").strip()

        records.append({
            "project_type": project_type,
            "month_code": month_code,
            "month_label": month_label_map[month_code],
            "let_date": format_let_date(let_iso),
            "csj": csj,
            "county": county,
            "district": district,
            "highway": highway,
            "let_type": let_type,
            "winner": winner_name,
            "winning_bid": winning_bid,
            "eng_est": eng_est,
            "bidder_count": bidder_counts.get(csj, 1),
            "description": proj_desc,
        })

    # Sort cleanly by Project Type A-Z, then Month chronological, then Winning Bid descending
    records.sort(key=lambda r: (r["project_type"].lower(), r["month_code"], -r["winning_bid"]))
    return records


def write_excel_report(records, months, out_path):
    wb = openpyxl.Workbook()

    # Palette & Styles (Clean Executive Navy + Slate + Emerald/Amber accents)
    navy_fill = PatternFill("solid", fgColor="1E293B")
    subhdr_fill = PatternFill("solid", fgColor="0F172A")
    accent_fill = PatternFill("solid", fgColor="0284C7")
    zebra_fill = PatternFill("solid", fgColor="F8FAFC")
    total_fill = PatternFill("solid", fgColor="E2E8F0")

    title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="CBD5E1")
    hdr_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, color="0F172A")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    green_font = Font(name="Calibri", size=10, bold=True, color="047857")
    red_font = Font(name="Calibri", size=10, bold=True, color="B91C1C")
    total_font = Font(name="Calibri", size=10, bold=True, color="0F172A")

    thin_side = Side(style="thin", color="CBD5E1")
    med_navy = Side(style="medium", color="1E293B")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    total_border = Border(top=med_navy, bottom=med_navy, left=thin_side, right=thin_side)

    currency_fmt = "$#,##0.00"
    int_fmt = "#,##0"
    pct_fmt = "0.0%"

    period_label = f"{months[0][1]} - {months[-1][1]}"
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

    def style_header_row(ws, row_idx, headers):
        ws.row_dimensions[row_idx].height = 24
        for col_idx, text in enumerate(headers, start=1):
            c = ws.cell(row=row_idx, column=col_idx, value=text)
            c.font = hdr_font
            c.fill = accent_fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = cell_border

    # =========================================================================
    # SHEET 1: Project Type Summary
    # =========================================================================
    ws1 = wb.active
    ws1.title = "Project Type Summary"
    ws1.views.sheetView[0].showGridLines = True

    by_type = defaultdict(list)
    for r in records:
        by_type[r["project_type"]].append(r)

    summary_rows = []
    for ptype, items in by_type.items():
        cnt = len(items)
        tot_bid = sum(x["winning_bid"] for x in items)
        tot_est = sum(x["eng_est"] for x in items)
        months_active = sorted(set(x["month_label"] for x in items), key=lambda ml: next(i for i, (_, l) in enumerate(months) if l == ml))
        # Top winner by total winning bid value in this project type
        winner_totals = defaultdict(lambda: [0, 0.0])
        for x in items:
            winner_totals[x["winner"]][0] += 1
            winner_totals[x["winner"]][1] += x["winning_bid"]
        top_w_name, (top_w_cnt, top_w_val) = max(winner_totals.items(), key=lambda kv: kv[1][1])
        summary_rows.append({
            "project_type": ptype,
            "count": cnt,
            "tot_est": tot_est,
            "tot_bid": tot_bid,
            "top_winner": f"{top_w_name} ({top_w_cnt} wins)",
            "top_winner_val": top_w_val,
            "months_count": len(months_active),
            "months_span": f"{months_active[0]} - {months_active[-1]}" if len(months_active) > 1 else months_active[0],
        })
    summary_rows.sort(key=lambda x: -x["tot_bid"])

    s1_headers = [
        "Project Type",
        "Contracts Awarded",
        "Total Engineer's Estimate ($)",
        "Total Winning Bid ($)",
        "Average Winning Bid ($)",
        "Variance vs Estimate ($)",
        "Variance (%)",
        "Months Active",
        "Top Bid Winner in Category",
        "Top Winner Volume ($)",
    ]
    style_banner(
        ws1,
        f"AmesTx TxDOT Report - Project Type Bid Tabulations ({period_label})",
        f"Source: Official TxDOT Bid Tabulations (amestx.com / de7b-7dna) | {len(records):,} Awarded Contracts | Generated {generated_str}",
        len(s1_headers),
    )
    style_header_row(ws1, 4, s1_headers)

    for idx, sr in enumerate(summary_rows, start=5):
        ws1.row_dimensions[idx].height = 20
        vals = [
            sr["project_type"],
            sr["count"],
            sr["tot_est"],
            sr["tot_bid"],
            f"=IF(B{idx}>0,D{idx}/B{idx},0)",
            f"=D{idx}-C{idx}",
            f"=IF(C{idx}>0,(D{idx}-C{idx})/C{idx},0)",
            f"{sr['months_count']} mo ({sr['months_span']})",
            sr["top_winner"],
            sr["top_winner_val"],
        ]
        is_alt = (idx % 2 == 0)
        for col_idx, val in enumerate(vals, start=1):
            c = ws1.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx == 1 else body_font
            c.border = cell_border
            if is_alt:
                c.fill = zebra_fill
            if col_idx in (3, 4, 5, 6, 10):
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx == 2:
                c.number_format = int_fmt
                c.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 7:
                c.number_format = pct_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx == 8:
                c.alignment = Alignment(horizontal="center", vertical="center")
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

    tot_row1 = len(summary_rows) + 5
    ws1.row_dimensions[tot_row1].height = 24
    tot_vals1 = [
        "GRAND TOTAL (ALL PROJECT TYPES)",
        f"=SUM(B5:B{tot_row1-1})",
        f"=SUM(C5:C{tot_row1-1})",
        f"=SUM(D5:D{tot_row1-1})",
        f"=IF(B{tot_row1}>0,D{tot_row1}/B{tot_row1},0)",
        f"=D{tot_row1}-C{tot_row1}",
        f"=IF(C{tot_row1}>0,(D{tot_row1}-C{tot_row1})/C{tot_row1},0)",
        f"{len(months)} Months",
        "",
        f"=SUM(J5:J{tot_row1-1})",
    ]
    for col_idx, val in enumerate(tot_vals1, start=1):
        c = ws1.cell(row=tot_row1, column=col_idx, value=val)
        c.font = total_font
        c.fill = total_fill
        c.border = total_border
        if col_idx in (3, 4, 5, 6, 10):
            c.number_format = currency_fmt
            c.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx == 2:
            c.number_format = int_fmt
            c.alignment = Alignment(horizontal="center", vertical="center")
        elif col_idx == 7:
            c.number_format = pct_fmt
            c.alignment = Alignment(horizontal="right", vertical="center")
        else:
            c.alignment = Alignment(horizontal="left" if col_idx == 1 else "center", vertical="center")

    ws1.freeze_panes = "A5"
    ws1.auto_filter.ref = f"A4:{get_column_letter(len(s1_headers))}{tot_row1-1}"
    for col_idx, w in enumerate([36, 17, 24, 22, 22, 22, 14, 24, 38, 22], start=1):
        ws1.column_dimensions[get_column_letter(col_idx)].width = w

    # =========================================================================
    # SHEET 2: Project Type x Month Matrix
    # =========================================================================
    ws2 = wb.create_sheet("Project Type x Month")
    ws2.views.sheetView[0].showGridLines = True

    s2_headers = ["Project Type"] + [lbl for _, lbl in months] + ["12-Month Total ($)", "Contracts"]
    style_banner(
        ws2,
        f"Winning Bid Volume by Project Type & Month ({period_label})",
        "Monthly winning bid totals ($) across each Project Type | Use to track seasonal TxDOT letting activity",
        len(s2_headers),
    )
    style_header_row(ws2, 4, s2_headers)

    type_month_sum = defaultdict(float)
    type_cnt = Counter()
    for r in records:
        type_month_sum[(r["project_type"], r["month_code"])] += r["winning_bid"]
        type_cnt[r["project_type"]] += 1

    ordered_types = [sr["project_type"] for sr in summary_rows]
    last_month_col_letter = get_column_letter(1 + len(months))
    tot_col_idx = 2 + len(months)
    cnt_col_idx = 3 + len(months)

    for idx, ptype in enumerate(ordered_types, start=5):
        ws2.row_dimensions[idx].height = 20
        is_alt = (idx % 2 == 0)
        c0 = ws2.cell(row=idx, column=1, value=ptype)
        c0.font = bold_font
        c0.border = cell_border
        c0.alignment = Alignment(horizontal="left", vertical="center")
        if is_alt:
            c0.fill = zebra_fill

        for m_i, (m_code, _) in enumerate(months, start=2):
            val = type_month_sum.get((ptype, m_code), 0.0)
            cm = ws2.cell(row=idx, column=m_i, value=val if val > 0 else None)
            cm.font = body_font
            cm.border = cell_border
            cm.number_format = currency_fmt
            cm.alignment = Alignment(horizontal="right", vertical="center")
            if is_alt:
                cm.fill = zebra_fill

        ct = ws2.cell(row=idx, column=tot_col_idx, value=f"=SUM(B{idx}:{last_month_col_letter}{idx})")
        ct.font = bold_font
        ct.border = cell_border
        ct.number_format = currency_fmt
        ct.alignment = Alignment(horizontal="right", vertical="center")
        if is_alt:
            ct.fill = zebra_fill

        cc = ws2.cell(row=idx, column=cnt_col_idx, value=type_cnt[ptype])
        cc.font = body_font
        cc.border = cell_border
        cc.number_format = int_fmt
        cc.alignment = Alignment(horizontal="center", vertical="center")
        if is_alt:
            cc.fill = zebra_fill

    tot_row2 = len(ordered_types) + 5
    ws2.row_dimensions[tot_row2].height = 24
    c_lbl = ws2.cell(row=tot_row2, column=1, value="MONTHLY TOTAL")
    c_lbl.font = total_font
    c_lbl.fill = total_fill
    c_lbl.border = total_border
    for col_idx in range(2, cnt_col_idx + 1):
        col_let = get_column_letter(col_idx)
        c = ws2.cell(row=tot_row2, column=col_idx, value=f"=SUM({col_let}5:{col_let}{tot_row2-1})")
        c.font = total_font
        c.fill = total_fill
        c.border = total_border
        if col_idx == cnt_col_idx:
            c.number_format = int_fmt
            c.alignment = Alignment(horizontal="center", vertical="center")
        else:
            c.number_format = currency_fmt
            c.alignment = Alignment(horizontal="right", vertical="center")

    ws2.freeze_panes = "B5"
    ws2.auto_filter.ref = f"A4:{get_column_letter(len(s2_headers))}{tot_row2-1}"
    ws2.column_dimensions["A"].width = 36
    for col_idx in range(2, tot_col_idx):
        ws2.column_dimensions[get_column_letter(col_idx)].width = 16
    ws2.column_dimensions[get_column_letter(tot_col_idx)].width = 20
    ws2.column_dimensions[get_column_letter(cnt_col_idx)].width = 13

    # =========================================================================
    # SHEET 3: All Bid Tabulations (12 Months Detail)
    # =========================================================================
    ws3 = wb.create_sheet("All Bid Tabulations (12Mo)")
    ws3.views.sheetView[0].showGridLines = True

    s3_headers = [
        "Project Type",
        "Bid Tabulation Month",
        "Let Date",
        "CSJ",
        "County",
        "District",
        "Highway",
        "Bid Winner Name",
        "Winning Bid Value ($)",
        "Engineer's Estimate ($)",
        "Diff vs Est ($)",
        "Diff vs Est (%)",
        "# Bidders",
        "Letting Type",
        "Project Description",
    ]
    style_banner(
        ws3,
        f"All TxDOT Bid Tabulations by Project Type ({period_label})",
        f"Every bid-tabulated project ({len(records):,} contracts) showing Project Type, Bid Tabulation Month, Bid Winner Name & Winning Bid Value",
        len(s3_headers),
    )
    style_header_row(ws3, 4, s3_headers)

    for idx, r in enumerate(records, start=5):
        ws3.row_dimensions[idx].height = 19
        is_alt = (idx % 2 == 0)
        row_vals = [
            r["project_type"],
            f"{r['month_code']} ({r['month_label']})",
            r["let_date"],
            r["csj"],
            r["county"],
            r["district"],
            r["highway"],
            r["winner"],
            r["winning_bid"],
            r["eng_est"],
            f"=I{idx}-J{idx}",
            f"=IF(J{idx}>0,(I{idx}-J{idx})/J{idx},0)",
            r["bidder_count"],
            r["let_type"],
            r["description"],
        ]
        for col_idx, val in enumerate(row_vals, start=1):
            c = ws3.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 8) else body_font
            c.border = cell_border
            if is_alt:
                c.fill = zebra_fill
            if col_idx in (9, 10, 11):
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
                if col_idx == 9:
                    c.font = green_font
            elif col_idx == 12:
                c.number_format = pct_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx in (2, 3, 4, 13):
                c.alignment = Alignment(horizontal="center", vertical="center")
                if col_idx == 13:
                    c.number_format = int_fmt
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

    tot_row3 = len(records) + 5
    ws3.row_dimensions[tot_row3].height = 24
    ws3.cell(row=tot_row3, column=1, value=f"TOTAL ({len(records):,} CONTRACTS)").font = total_font
    for col_idx in range(1, len(s3_headers) + 1):
        c = ws3.cell(row=tot_row3, column=col_idx)
        c.fill = total_fill
        c.border = total_border
        c.font = total_font
    ws3.cell(row=tot_row3, column=9, value=f"=SUM(I5:I{tot_row3-1})").number_format = currency_fmt
    ws3.cell(row=tot_row3, column=10, value=f"=SUM(J5:J{tot_row3-1})").number_format = currency_fmt
    ws3.cell(row=tot_row3, column=11, value=f"=I{tot_row3}-J{tot_row3}").number_format = currency_fmt
    ws3.cell(row=tot_row3, column=12, value=f"=IF(J{tot_row3}>0,(I{tot_row3}-J{tot_row3})/J{tot_row3},0)").number_format = pct_fmt
    ws3.cell(row=tot_row3, column=13, value=f"=AVERAGE(M5:M{tot_row3-1})").number_format = "0.0"

    ws3.freeze_panes = "A5"
    ws3.auto_filter.ref = f"A4:{get_column_letter(len(s3_headers))}{tot_row3-1}"
    s3_widths = [32, 22, 13, 14, 16, 15, 14, 38, 20, 20, 18, 13, 11, 20, 48]
    for col_idx, w in enumerate(s3_widths, start=1):
        ws3.column_dimensions[get_column_letter(col_idx)].width = w

    # =========================================================================
    # SHEET 4: Top Bid Winners Leaderboard
    # =========================================================================
    ws4 = wb.create_sheet("Top Bid Winners (12Mo)")
    ws4.views.sheetView[0].showGridLines = True

    by_winner = defaultdict(list)
    for r in records:
        by_winner[r["winner"]].append(r)

    winner_rows = []
    for w_name, items in by_winner.items():
        tot_bid = sum(x["winning_bid"] for x in items)
        tot_est = sum(x["eng_est"] for x in items)
        type_counts = Counter(x["project_type"] for x in items)
        top_pt, top_pt_cnt = type_counts.most_common(1)[0]
        months_won = len(set(x["month_code"] for x in items))
        winner_rows.append({
            "winner": w_name,
            "wins": len(items),
            "tot_bid": tot_bid,
            "tot_est": tot_est,
            "primary_type": f"{top_pt} ({top_pt_cnt})",
            "months_won": months_won,
        })
    winner_rows.sort(key=lambda x: -x["tot_bid"])

    s4_headers = [
        "Rank",
        "Bid Winner Name",
        "Contracts Won",
        "Total Winning Bid ($)",
        "Average Winning Bid ($)",
        "Total Engineer's Est ($)",
        "Variance vs Est (%)",
        "Months Won",
        "Primary Project Type",
    ]
    style_banner(
        ws4,
        f"Top TxDOT Bid Winners Leaderboard ({period_label})",
        f"{len(winner_rows):,} Distinct Winning Contractors ranked by 12-Month Total Winning Bid Value",
        len(s4_headers),
    )
    style_header_row(ws4, 4, s4_headers)

    for rank_i, wr in enumerate(winner_rows, start=1):
        idx = rank_i + 4
        ws4.row_dimensions[idx].height = 19
        is_alt = (idx % 2 == 0)
        vals = [
            rank_i,
            wr["winner"],
            wr["wins"],
            wr["tot_bid"],
            f"=IF(C{idx}>0,D{idx}/C{idx},0)",
            wr["tot_est"],
            f"=IF(F{idx}>0,(D{idx}-F{idx})/F{idx},0)",
            wr["months_won"],
            wr["primary_type"],
        ]
        for col_idx, val in enumerate(vals, start=1):
            c = ws4.cell(row=idx, column=col_idx, value=val)
            c.font = bold_font if col_idx in (1, 2) else body_font
            c.border = cell_border
            if is_alt:
                c.fill = zebra_fill
            if col_idx in (4, 5, 6):
                c.number_format = currency_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
                if col_idx == 4:
                    c.font = green_font
            elif col_idx == 7:
                c.number_format = pct_fmt
                c.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx in (1, 3, 8):
                c.number_format = int_fmt
                c.alignment = Alignment(horizontal="center", vertical="center")
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

    ws4.freeze_panes = "A5"
    ws4.auto_filter.ref = f"A4:{get_column_letter(len(s4_headers))}{len(winner_rows)+4}"
    for col_idx, w in enumerate([8, 42, 15, 22, 22, 22, 17, 13, 36], start=1):
        ws4.column_dimensions[get_column_letter(col_idx)].width = w

    wb.save(out_path)
    print(f"\nExcel report saved successfully to: {out_path}")
    print(f"  Period:          {period_label}")
    print(f"  Total Contracts: {len(records):,}")
    print(f"  Project Types:   {len(summary_rows):,}")
    print(f"  Unique Winners:  {len(winner_rows):,}")
    print(f"  Total Bid Value: ${sum(r['winning_bid'] for r in records):,.2f}")


def main():
    months, start_iso, end_iso = get_last_12_months()
    local_meta = load_local_monthly_metadata(months)
    winners, bidder_counts, drau_by_csj = fetch_all_bid_tabulation_winners(start_iso, end_iso)
    records = build_records(months, winners, bidder_counts, drau_by_csj, local_meta)

    out_filename = "TxDOT_Project_Type_Bid_Tabulations_Last_12_Months.xlsx"
    out_path = os.path.join(BACKEND_DIR, out_filename)
    write_excel_report(records, months, out_path)


if __name__ == "__main__":
    main()
