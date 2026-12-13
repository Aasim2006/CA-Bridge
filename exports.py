import csv
import io
import os
import re
import zipfile

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from models import DEFAULT_CATEGORIES
from storage import read_file_bytes


def safe_slug(text):
    """Return filesystem-safe filename stem."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (text or "").strip())
    return cleaned.strip("_") or "client"


def build_category_summary_rows(documents, custom_category_names):
    """Build separate summary rows for every default category and firm custom category."""
    active_docs = [d for d in documents if d.status != "Excluded"]

    ordered_specs = [(name, "Default") for name in DEFAULT_CATEGORIES]
    for cname in custom_category_names:
        ordered_specs.append((cname, "Custom"))

    # Include Needs Review if any active doc is still in Needs Review.
    if any(d.assigned_category == "Needs Review" for d in active_docs):
        ordered_specs.append(("Needs Review", "System"))

    rows = []
    for cat_name, cat_type in ordered_specs:
        cat_docs = [d for d in active_docs if d.assigned_category == cat_name]
        rows.append({
            "category": cat_name,
            "type": cat_type,
            "count": len(cat_docs),
            "taxable": round(sum(float(d.taxable_amount or 0.0) for d in cat_docs), 2),
            "tax": round(sum(float(d.tax_amount or 0.0) for d in cat_docs), 2),
            "total": round(sum(float(d.total_amount or 0.0) for d in cat_docs), 2),
        })
    return rows


def generate_excel_bytes(firm, client, period_label, documents, custom_category_names, reconciliation):
    """Create Excel (.xlsx) workbook with Extracted Documents, Category Summary, and Bank Cross-Check."""
    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E40AF", end_color="1E40AF", fill_type="solid")
    bold_font = Font(bold=True)

    # Sheet 1: Extracted Documents + inline Category Summary rows
    ws_docs = wb.active
    ws_docs.title = "Extracted Documents"

    headers = [
        "Doc ID",
        "Batch Month",
        "File Name",
        "Upload Tag",
        "Assigned Category",
        "Doc Date",
        "Doc Number",
        "Party Name",
        "Taxable Amount",
        "Tax Amount",
        "Total Amount",
        "Status",
        "Flags",
        "Uploaded At (UTC)",
    ]
    ws_docs.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws_docs.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    for doc in documents:
        ws_docs.append([
            doc.id,
            doc.batch_month,
            doc.original_filename,
            doc.upload_tag,
            doc.assigned_category,
            doc.doc_date or "",
            doc.doc_number or "",
            doc.party_name or "",
            round(float(doc.taxable_amount or 0.0), 2),
            round(float(doc.tax_amount or 0.0), 2),
            round(float(doc.total_amount or 0.0), 2),
            doc.status,
            doc.flag_reason or "",
            doc.created_at.strftime("%Y-%m-%d %H:%M"),
        ])

    summary_rows = build_category_summary_rows(documents, custom_category_names)

    # Also append separate category summary rows at the bottom of Sheet 1
    ws_docs.append([])
    ws_docs.append(["Category Summary (Active Rows)", "Type", "Files", "Taxable Total", "Tax Total", "Grand Total"])
    title_row_idx = ws_docs.max_row
    for col_idx in range(1, 7):
        ws_docs.cell(row=title_row_idx, column=col_idx).font = bold_font

    for srow in summary_rows:
        ws_docs.append([
            srow["category"],
            srow["type"],
            srow["count"],
            srow["taxable"],
            srow["tax"],
            srow["total"],
        ])

    ws_docs.append([
        "Grand Total (Active)",
        "",
        sum(r["count"] for r in summary_rows),
        round(sum(r["taxable"] for r in summary_rows), 2),
        round(sum(r["tax"] for r in summary_rows), 2),
        round(sum(r["total"] for r in summary_rows), 2),
    ])
    for col_idx in range(1, 7):
        ws_docs.cell(row=ws_docs.max_row, column=col_idx).font = bold_font

    # Sheet 2: Dedicated Category Summary
    ws_sum = wb.create_sheet(title="Category Summary")
    ws_sum.append(["Firm", firm.firm_name, "Client", client.name, "Period", period_label])
    ws_sum.append([])
    sum_headers = ["Category", "Type", "Active File Count", "Taxable Total", "Tax Total", "Grand Total"]
    ws_sum.append(sum_headers)
    sum_header_row = ws_sum.max_row
    for col_idx in range(1, len(sum_headers) + 1):
        cell = ws_sum.cell(row=sum_header_row, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    for srow in summary_rows:
        ws_sum.append([
            srow["category"],
            srow["type"],
            srow["count"],
            srow["taxable"],
            srow["tax"],
            srow["total"],
        ])

    ws_sum.append([
        "Grand Total (Active)",
        "",
        sum(r["count"] for r in summary_rows),
        round(sum(r["taxable"] for r in summary_rows), 2),
        round(sum(r["tax"] for r in summary_rows), 2),
        round(sum(r["total"] for r in summary_rows), 2),
    ])
    for col_idx in range(1, 7):
        ws_sum.cell(row=ws_sum.max_row, column=col_idx).font = bold_font

    # Sheet 3: Bank Cross-Check
    ws_bank = wb.create_sheet(title="Bank Cross-Check")
    ws_bank.append(["Section", "Date", "Number / Ref", "Party / Description", "Amount", "Details"])
    for col_idx in range(1, 7):
        cell = ws_bank.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill

    for m in reconciliation["matched"]:
        bill = m["bill"]
        entry = m["bank_entry"]
        ws_bank.append([
            "Matched",
            bill.doc_date or entry["date"],
            bill.doc_number or entry["ref"],
            bill.party_name or entry["description"],
            round(float(bill.total_amount or 0.0), 2),
            f"{m['reason']} (Bank: {entry['source_filename']})",
        ])

    for bill in reconciliation["unmatched_bills"]:
        ws_bank.append([
            "Unmatched Bill",
            bill.doc_date or "",
            bill.doc_number or bill.original_filename,
            bill.party_name or "",
            round(float(bill.total_amount or 0.0), 2),
            bill.assigned_category,
        ])

    for entry in reconciliation["unmatched_bank_entries"]:
        ws_bank.append([
            "Unmatched Bank Entry",
            entry["date"],
            entry["ref"],
            entry["description"],
            entry["amount"],
            f"{entry['tx_type']} in {entry['source_filename']}",
        ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_tally_csv_bytes(client, documents):
    """Create Tally / Zoho compatible CSV rows for active documents."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Voucher Date",
        "Voucher Type",
        "Voucher Number",
        "Party Ledger",
        "Category Ledger",
        "Taxable Amount",
        "Tax Amount",
        "Total Amount",
        "Status",
        "Narration",
    ])

    voucher_type_map = {
        "Sales Invoices": "Sales",
        "Purchase Bills": "Purchase",
        "Bank Statements": "Contra",
    }

    for doc in documents:
        if doc.status == "Excluded":
            continue
        vtype = voucher_type_map.get(doc.assigned_category, "Journal")
        writer.writerow([
            doc.doc_date or f"{doc.batch_month}-01",
            vtype,
            doc.doc_number or f"DOC-{doc.id}",
            doc.party_name or client.name,
            doc.assigned_category,
            f"{float(doc.taxable_amount or 0.0):.2f}",
            f"{float(doc.tax_amount or 0.0):.2f}",
            f"{float(doc.total_amount or 0.0):.2f}",
            doc.status,
            f"{client.name} | {doc.original_filename} | {doc.batch_month}",
        ])

    return buf.getvalue().encode("utf-8")


def generate_summary_report_bytes(firm, client, period_label, documents, custom_category_names, reconciliation):
    """Create plain-text summary report with category totals, flags, and missing-bill note."""
    summary_rows = build_category_summary_rows(documents, custom_category_names)
    flagged = [d for d in documents if d.is_duplicate or d.is_wrong_month or d.needs_review_flag]

    lines = [
        "CA BRIDGE — CLIENT PRE-ACCOUNTING SUMMARY REPORT",
        "=" * 55,
        f"CA Firm       : {firm.firm_name}",
        f"Client        : {client.name}",
        f"GSTIN / PAN   : {client.gstin or 'N/A'} / {client.pan or 'N/A'}",
        f"Period        : {period_label}",
        f"Total Files   : {len(documents)}",
        "",
        "CATEGORY SUMMARY (ACTIVE FILES)",
        "-" * 55,
    ]

    for srow in summary_rows:
        lines.append(
            f"- {srow['category']} [{srow['type']}]: {srow['count']} file(s) | "
            f"Taxable: Rs. {srow['taxable']:,.2f} | Tax: Rs. {srow['tax']:,.2f} | Total: Rs. {srow['total']:,.2f}"
        )

    lines.extend([
        "-" * 55,
        f"GRAND TOTAL (ACTIVE): {sum(r['count'] for r in summary_rows)} file(s) | "
        f"Taxable: Rs. {sum(r['taxable'] for r in summary_rows):,.2f} | "
        f"Tax: Rs. {sum(r['tax'] for r in summary_rows):,.2f} | "
        f"Total: Rs. {sum(r['total'] for r in summary_rows):,.2f}",
        "",
        "FLAGGED ITEMS",
        "-" * 55,
    ])

    if flagged:
        for doc in flagged:
            lines.append(f"- {doc.original_filename} ({doc.assigned_category}): {doc.flag_reason}")
    else:
        lines.append("None")

    lines.extend([
        "",
        "BANK CROSS-CHECK & FOLLOW-UP NOTE",
        "-" * 55,
        f"Matched: {len(reconciliation['matched'])} | "
        f"Unmatched Bills: {len(reconciliation['unmatched_bills'])} | "
        f"Unmatched Bank Entries: {len(reconciliation['unmatched_bank_entries'])}",
        "",
        reconciliation["followup_note"],
        "",
    ])

    return "\n".join(lines).encode("utf-8")


def generate_zip_bundle_bytes(firm, client, period_label, documents, custom_category_names, reconciliation, base_dir):
    """Bundle Excel, Tally/Zoho CSV, summary report, and uploaded source files into a ZIP archive."""
    slug = safe_slug(client.name)
    period_slug = safe_slug(period_label)

    excel_bytes = generate_excel_bytes(
        firm, client, period_label, documents, custom_category_names, reconciliation
    )
    csv_bytes = generate_tally_csv_bytes(client, documents)
    report_bytes = generate_summary_report_bytes(
        firm, client, period_label, documents, custom_category_names, reconciliation
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{slug}_{period_slug}.xlsx", excel_bytes)
        zf.writestr(f"{slug}_{period_slug}_tally_zoho.csv", csv_bytes)
        zf.writestr(f"{slug}_{period_slug}_summary.txt", report_bytes)

        used_arcnames = set()
        for doc in documents:
            file_bytes = read_file_bytes(doc.stored_path, base_dir)
            if file_bytes is None:
                continue
            cat_folder = safe_slug(doc.assigned_category)
            filename = os.path.basename(doc.original_filename) or f"doc_{doc.id}"
            arcname = f"documents/{cat_folder}/{filename}"
            if arcname in used_arcnames:
                arcname = f"documents/{cat_folder}/{doc.id}_{filename}"
            used_arcnames.add(arcname)
            zf.writestr(arcname, file_bytes)

    return buf.getvalue()
