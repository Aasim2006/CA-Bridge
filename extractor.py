import csv
from datetime import datetime
import gc
import io
import logging
import os
import re
import xml.etree.ElementTree as ET
import zipfile

from models import Document
from storage import materialize_temp_file

logger = logging.getLogger(__name__)

ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})(?!\d)")
DMY_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})(?!\d)")
TEXT_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?[-\s,]+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[-\s,]+(\d{2,4})(?!\d)",
    re.IGNORECASE,
)
MONTH_FIRST_DATE_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[-\s.]+(\d{1,2})(?:st|nd|rd|th)?[,.\s]+(\d{2,4})(?!\d)",
    re.IGNORECASE,
)

PRIMARY_DOC_NUM_PATTERNS = (
    re.compile(
        r"(?:tax\s*invoice|invoice|bill|cash\s*memo|memo|voucher|receipt|challan|order|doc(?:ument)?|payment(?!\s*ref))\s*(?:no\.?|number|#)?\s*[:#\-]\s*([A-Z0-9][A-Z0-9\-_\/]{1,28})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:tax\s*invoice|invoice|bill|cash\s*memo|memo|voucher|receipt|challan|order|doc(?:ument)?|payment(?!\s*ref))\s+(?:no\.?|number)\s*\.?\s*([A-Z0-9][A-Z0-9\-_\/]{1,28})",
        re.IGNORECASE,
    ),
    re.compile(r"\bB\.?\s*No\.?\s*[:.\-]?\s*([A-Z0-9][A-Z0-9\-_\/]{1,20})", re.IGNORECASE),
)
GENERIC_DOC_NUM_PATTERNS = (
    re.compile(r"(?:^|\s)(?:No\.?|#)\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-_\/]{1,24})", re.IGNORECASE),
    re.compile(r"\b((?:INV|BILL|REC|SI|PB|PY|ORD)[-_/]?[A-Z0-9\-_\/]{1,18})\b", re.IGNORECASE),
)
DOC_NUM_PATTERNS = PRIMARY_DOC_NUM_PATTERNS + GENERIC_DOC_NUM_PATTERNS

PAYMENT_REF_RE = re.compile(
    r"\b((?:NEFT|RTGS|IMPS|UPI|UTR)[-_\/]?[A-Z0-9]{4,24})\b",
    re.IGNORECASE,
)
PAYMENT_REF_LABEL_RE = re.compile(
    r"\b(?:payment\s*ref(?:erence)?|utr(?:\s*no\.?)?|ref(?:erence)?\s*(?:no\.?|id|#)?)\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-_\/]{3,28})",
    re.IGNORECASE,
)

PARTY_LABEL_RE = re.compile(
    r"^(?:suppl[il]er\s*/?\s*vendor|vendor(?:\s*name)?|supplier(?:\s*name)?|sold\s*by|billed\s*by|issued\s*by|seller(?:\s*name)?|party\s*name|merchant|paid\s*to|payee|customer(?:\s*name)?|from|m/s)\s*[:?\-]*\s*(.*)$",
    re.IGNORECASE,
)

TAXABLE_RE = re.compile(
    r"(?:total\s*taxable(?:\s*amount|\s*value)?|taxable(?:\s*amount|\s*value)?|assessable\s*value|sub[\s\-]*total|base\s*amount|goods\s*value|amount\s*before\s*tax|total\s*before\s*tax|net\s*amount)\s*[:\-]?\s*(?:rs\.?|inr|₹|\$|r)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
TAX_COMPONENT_RE = re.compile(
    r"\b(?:cgst|sgst|igst|utgst)(?:\s*\(?\s*(?:@\s*)?\d+(?:\.\d+)?%?\s*\)?)?\s*[:\-]?\s*(?:rs\.?|inr|₹|\$|r)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
TAX_FALLBACK_RE = re.compile(
    r"\b(?:total\s*(?:gst|tax)|gst\s*amount|tax\s*amount|sales\s*tax|gst|vat|tax)\s*(?:\(?\s*(?:@\s*)?\d+(?:\.\d+)?%\s*\)?)?\s*[:\-]\s*(?:rs\.?|inr|₹|\$|r)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
TOTAL_PATTERNS = (
    re.compile(
        r"(?:grand\s*total|invoice\s*total|bill\s*total|total\s*invoice\s*(?:value|amount)|net\s*(?:amount\s*)?payable|amount\s*payable|amount\s*pa[il]d|total\s*payable|final\s*(?:total|amount)|balance\s*due|total\s*amount(?!\s*(?:before|excl))|invoice\s*value)\s*(?:\(\s*incl\.?[^)]*\))?\s*[:\-]?\s*(?:rs\.?|inr|₹|\$|r)?\s*([\d,]+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:total\s*debits|closing\s*balance)\s*[:\-]?\s*(?:rs\.?|inr|₹|\$|r)?\s*([\d,]+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!taxable\s)(?<!sub\s)(?<!sub-)(?<!sub)(?<!before\s)\btotal\s*(?:\(\s*incl\.?[^)]*\))?(?!\s*(?:taxable|before\s*tax|excl))\s*[:\-]\s*(?:rs\.?|inr|₹|\$|r)?\s*([\d,]+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!taxable\s)(?<!sub\s)(?<!sub-)(?<!sub)(?<!before\s)\btotal\s*(?:\(\s*incl\.?[^)]*\))?(?!\s*(?:taxable|before\s*tax|excl))\s+(?:rs\.?|inr|₹|\$)?\s*([\d,]+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
)

BANK_KEYWORDS = (
    "bank statement",
    "statement of account",
    "currentaccountstatement",
    "current account",
    "passbook",
    "ifsc",
    "opening balance",
    "closing balance",
    "total debits",
    "total credits",
    "neft",
    "rtgs",
    "imps",
    "upi",
    "account summary",
    "statebankofindia",
    "hdfc",
    "icici",
    "sbi",
    "axis bank",
    "kotak",
    "bank",
)

SALES_KEYWORDS = (
    "sales invoice",
    "sale invoice",
    "tax invoice",
    "sold to",
    "bill to",
    "billed to",
    "customer",
    "buyer",
    "output gst",
    "sales",
    "sale_",
    "sales_",
)

PURCHASE_KEYWORDS = (
    "purchase bill",
    "purchase invoice",
    "purchase order",
    "purchasebill",
    "cashmemo",
    "cash memo",
    "suppller",
    "supplier",
    "vendor",
    "bill from",
    "expense",
    "input gst",
    "purchase",
    "bno.",
    "dinein",
    "restaurant",
    "pur_",
    "bill_",
    "vendor_",
)

_RAPID_OCR_ENGINE = None


def _get_rapid_ocr():
    """Lazily initialize and cache RapidOCR engine inside OCR calls (not at app startup)."""
    global _RAPID_OCR_ENGINE
    if _RAPID_OCR_ENGINE is None:
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        try:
            _RAPID_OCR_ENGINE = RapidOCR(use_angle_cls=False)
        except TypeError:
            _RAPID_OCR_ENGINE = RapidOCR()
        if hasattr(_RAPID_OCR_ENGINE, "text_recognizer") and hasattr(
            _RAPID_OCR_ENGINE.text_recognizer, "rec_batch_num"
        ):
            _RAPID_OCR_ENGINE.text_recognizer.rec_batch_num = 1
    return _RAPID_OCR_ENGINE


def _parse_float(raw_value):
    if raw_value is None:
        return 0.0
    cleaned = str(raw_value).replace(",", "").replace("₹", "").replace("$", "").strip()
    cleaned = re.sub(r"^[Rr](?=\d)", "", cleaned)
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        return 0.0
    try:
        return round(float(match.group(0)), 2)
    except ValueError:
        return 0.0


def _normalize_year(year_int):
    if year_int < 100:
        return 2000 + year_int
    return year_int


def _normalize_date(raw_text):
    if not raw_text:
        return ""
    text = str(raw_text).strip()
    text = re.sub(r"\b2O(\d{2})\b", r"20\1", text)

    match = TEXT_DATE_RE.search(text)
    if match:
        day, mon, year = int(match.group(1)), match.group(2)[:3], _normalize_year(int(match.group(3)))
        if 2000 <= year <= 2100:
            try:
                return datetime.strptime(f"{day} {mon} {year}", "%d %b %Y").strftime("%Y-%m-%d")
            except ValueError:
                pass

    match = MONTH_FIRST_DATE_RE.search(text)
    if match:
        mon, day, year = match.group(1)[:3], int(match.group(2)), _normalize_year(int(match.group(3)))
        if 2000 <= year <= 2100:
            try:
                return datetime.strptime(f"{day} {mon} {year}", "%d %b %Y").strftime("%Y-%m-%d")
            except ValueError:
                pass

    match = ISO_DATE_RE.search(text)
    if match:
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if 2000 <= year <= 2100:
            try:
                return datetime(year, month, day).strftime("%Y-%m-%d")
            except ValueError:
                pass

    match = DMY_DATE_RE.search(text)
    if match:
        first, second, year = int(match.group(1)), int(match.group(2)), _normalize_year(int(match.group(3)))
        if 2000 <= year <= 2100:
            day, month = first, second
            if month > 12 and day <= 12:
                day, month = second, first
            try:
                return datetime(year, month, day).strftime("%Y-%m-%d")
            except ValueError:
                pass

    return ""


def _group_ocr_boxes_into_lines(ocr_results):
    """Cluster RapidOCR bounding boxes into horizontal reading-order lines."""
    if not ocr_results:
        return []

    items = []
    for entry in ocr_results:
        box, text = entry[0], (entry[1] or "").strip()
        if not text:
            continue
        ys = [pt[1] for pt in box]
        xs = [pt[0] for pt in box]
        y_mid = (min(ys) + max(ys)) / 2.0
        height = max(12.0, max(ys) - min(ys))
        items.append((y_mid, min(xs), height, text))

    items.sort(key=lambda it: (it[0], it[1]))

    rows = []
    for item in items:
        y_mid, x_left, height, text = item
        if rows:
            row_y, row_h, row_items = rows[-1]
            tolerance = max(18.0, row_h * 0.65)
            if abs(y_mid - row_y) <= tolerance:
                row_items.append((x_left, text))
                rows[-1] = (
                    (row_y * (len(row_items) - 1) + y_mid) / len(row_items),
                    max(row_h, height),
                    row_items,
                )
                continue
        rows.append((y_mid, height, [(x_left, text)]))

    lines = []
    for _, _, row_items in rows:
        row_items.sort(key=lambda pair: pair[0])
        lines.append("  ".join(pair[1] for pair in row_items))
    return lines


def _extract_xlsx_text(abs_path):
    try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(abs_path, data_only=True, read_only=True)
        lines = []
        for sheet in wb.worksheets:
            for row in sheet.iter_rows(values_only=True):
                cells = [str(cell).strip() for cell in row if cell is not None and str(cell).strip()]
                if cells:
                    lines.append(" | ".join(cells))
        wb.close()
        return "\n".join(lines)
    except Exception:
        pass

    try:
        with zipfile.ZipFile(abs_path, "r") as zf:
            shared_strings = []
            if "xl/sharedStrings.xml" in zf.namelist():
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in root.iter():
                    if si.tag.endswith("}t") and si.text:
                        shared_strings.append(si.text)

            lines = []
            sheet_names = sorted(
                name for name in zf.namelist() if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
            )
            for sheet_name in sheet_names:
                root = ET.fromstring(zf.read(sheet_name))
                for row in root.iter():
                    if not row.tag.endswith("}row"):
                        continue
                    row_vals = []
                    for cell in row:
                        cell_type = cell.attrib.get("t", "")
                        val_text = ""
                        for child in cell:
                            if child.tag.endswith("}v") and child.text:
                                if cell_type == "s" and child.text.isdigit():
                                    idx = int(child.text)
                                    if 0 <= idx < len(shared_strings):
                                        val_text = shared_strings[idx]
                                else:
                                    val_text = child.text
                            elif child.tag.endswith("}is"):
                                val_text = "".join(child.itertext())
                        if val_text.strip():
                            row_vals.append(val_text.strip())
                    if row_vals:
                        lines.append(" | ".join(row_vals))
            return "\n".join(lines)
    except Exception:
        return ""


def _extract_pdf_text(abs_path):
    try:
        import pdfplumber  # type: ignore

        with pdfplumber.open(abs_path) as pdf:
            text = "\n".join((page.extract_text() or "") for page in pdf.pages)
            if text.strip():
                return text
    except Exception:
        pass

    for mod_name in ("pypdf", "PyPDF2"):
        try:
            pdf_mod = __import__(mod_name)
            reader = pdf_mod.PdfReader(abs_path)
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
            if text.strip():
                return text
        except Exception as exc:
            logger.debug("%s failed on %s: %s", mod_name, abs_path, exc)
            continue

    try:
        with open(abs_path, "rb") as f:
            raw = f.read(512 * 1024)
        chunks = re.findall(rb"[A-Za-z0-9][A-Za-z0-9\s\-\/:.,@#&*()_+=]{3,}", raw)
        filtered = []
        for chunk in chunks[:500]:
            s = chunk.decode("latin-1", errors="ignore").strip()
            low = s.lower()
            if re.match(r"^pdf-\d+\.\d+$", low) or low in {"endobj", "endstream", "startxref", "xref", "obj", "stream", "eof"}:
                continue
            filtered.append(s)
        return "\n".join(filtered)
    except Exception:
        return ""


MAX_OCR_IMAGE_DIM = 1050


def _extract_image_text_with_error(abs_path):
    """Preprocess image to grayscale (max side 1050px), run RapidOCR, and release memory."""
    rapid_exc = None
    img_array = None
    results = None
    try:
        import numpy as np  # type: ignore
        from PIL import Image, ImageOps  # type: ignore

        with Image.open(abs_path) as img:
            processed = ImageOps.exif_transpose(img).convert("L")
            try:
                w, h = processed.size
                max_dim = max(w, h)
                if max_dim > MAX_OCR_IMAGE_DIM:
                    processed.thumbnail((MAX_OCR_IMAGE_DIM, MAX_OCR_IMAGE_DIM), Image.Resampling.LANCZOS)
                elif max_dim < 500:
                    scale = min(3.0, MAX_OCR_IMAGE_DIM / max(1, max_dim))
                    resized = processed.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
                    processed.close()
                    processed = resized
                elif max_dim < 1000:
                    scale = min(2.0, MAX_OCR_IMAGE_DIM / max(1, max_dim))
                    resized = processed.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
                    processed.close()
                    processed = resized
                w, h = processed.size

                try:
                    ocr = _get_rapid_ocr()
                    img_array = np.array(processed)
                    results, _ = ocr(img_array)
                    lines = _group_ocr_boxes_into_lines(results)
                    if lines:
                        return "\n".join(lines), None
                    logger.info("RapidOCR detected 0 text lines on %s (size=%sx%s)", abs_path, w, h)
                except Exception as exc:
                    rapid_exc = exc
                    logger.exception("RapidOCR failed on %s", abs_path)

                try:
                    import pytesseract  # type: ignore

                    return pytesseract.image_to_string(processed), None
                except Exception as tess_exc:
                    if rapid_exc is not None:
                        logger.warning(
                            "Tesseract fallback also failed on %s after RapidOCR error: %s",
                            abs_path,
                            tess_exc,
                        )
                        return "", f"RapidOCR: {rapid_exc}; Tesseract: {tess_exc}"
                    logger.debug("Tesseract fallback unavailable/failed on %s: %s", abs_path, tess_exc)
                    return "", None
            finally:
                processed.close()
                del processed
    except Exception as exc:
        logger.exception("Image preprocessing/OCR failed on %s", abs_path)
        return "", str(exc)
    finally:
        if img_array is not None:
            del img_array
        if results is not None:
            del results
        gc.collect()


def _extract_image_text(abs_path):
    text, _ = _extract_image_text_with_error(abs_path)
    return text


def extract_text_from_file(abs_path, original_filename):
    """Extract readable text from TXT, CSV, XLSX, PDF, or image files with safe fallbacks."""
    ext = os.path.splitext(original_filename)[1].lower()
    text = ""
    ocr_error = None
    if ext in {".csv", ".txt"}:
        try:
            with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read(512 * 1024)
        except Exception as exc:
            ocr_error = str(exc)
            logger.exception("Text read failed on %s", abs_path)
    elif ext == ".xlsx":
        text = _extract_xlsx_text(abs_path)
    elif ext == ".pdf":
        text = _extract_pdf_text(abs_path)
        gc.collect()
    elif ext in {".jpg", ".jpeg", ".png", ".webp"}:
        text, ocr_error = _extract_image_text_with_error(abs_path)

    compact_snippet = " ".join((text or "").split())[:240]
    if compact_snippet:
        logger.info(
            "OCR/text extract (file=%s, ext=%s, chars=%d, snippet=%r)",
            original_filename,
            ext,
            len(text),
            compact_snippet,
        )
    elif ocr_error:
        logger.error(
            "OCR/text extract failed (file=%s, ext=%s, error=%s)",
            original_filename,
            ext,
            ocr_error,
        )
    else:
        logger.warning("OCR/text extract returned empty text (file=%s, ext=%s)", original_filename, ext)
    return text


def classify_document(original_filename, extracted_text, custom_category_names=None):
    """Heuristically classify an Auto-Detect document and return (category, is_uncertain)."""
    raw_text = (extracted_text or "").strip()
    haystack = f"{original_filename}\n{raw_text}".lower()

    for custom_name in custom_category_names or ():
        if custom_name.lower() in haystack:
            return custom_name, False

    if not raw_text:
        return "Needs Review", True

    bank_score = sum(1 for kw in BANK_KEYWORDS if kw in haystack)
    sales_score = sum(1 for kw in SALES_KEYWORDS if kw in haystack)
    purchase_score = sum(1 for kw in PURCHASE_KEYWORDS if kw in haystack)

    if "tax invoice" in haystack:
        sales_score += 2
    if "cashmemo" in haystack or "cash memo" in haystack or "purchasebill" in haystack:
        purchase_score += 2
    if "currentaccountstatement" in haystack or "opening balance" in haystack:
        bank_score += 2

    if sales_score == 0 and purchase_score == 0 and ("invoice" in haystack or "inv_" in haystack or "inv-" in haystack):
        sales_score = 1

    scores = {
        "Bank Statements": bank_score,
        "Sales Invoices": sales_score,
        "Purchase Bills": purchase_score,
    }
    best_cat = max(scores, key=scores.get)
    best_score = scores[best_cat]
    top_ties = [cat for cat, score in scores.items() if score == best_score and score > 0]

    if best_score == 0 or len(top_ties) > 1:
        return "Needs Review", True

    return best_cat, False


def _extract_from_tabular_rows(rows):
    """Extract primary accounting fields from structured dict rows (CSV or XLSX)."""
    if not rows:
        return None
    first_row = rows[0]
    norm_row = {(k or "").strip().lower(): (str(v) if v is not None else "").strip() for k, v in first_row.items()}

    doc_date = ""
    doc_number = ""
    party_name = ""
    taxable = 0.0
    tax = 0.0
    total = 0.0

    for key, val in norm_row.items():
        if not val:
            continue
        if not doc_date and ("date" in key):
            doc_date = _normalize_date(val)
        elif not doc_number and any(tok in key for tok in ("invoice", "bill", "doc_no", "doc no", "ref", "utr", "number")):
            doc_number = val[:100]
        elif not party_name and any(tok in key for tok in ("party", "vendor", "supplier", "customer", "client", "name", "description", "narration")):
            party_name = val[:150]
        elif taxable == 0.0 and any(tok in key for tok in ("taxable", "subtotal", "sub_total", "base")):
            taxable = _parse_float(val)
        elif tax == 0.0 and any(tok in key for tok in ("tax", "gst", "cgst", "sgst", "igst")):
            tax = _parse_float(val)
        elif total == 0.0 and any(tok in key for tok in ("total", "amount", "payable", "debit", "credit", "withdrawal", "deposit", "closing")):
            total = _parse_float(val)

    if any([doc_date, doc_number, party_name, taxable, tax, total]):
        return {
            "doc_date": doc_date,
            "doc_number": doc_number,
            "party_name": party_name,
            "taxable_amount": taxable,
            "tax_amount": tax,
            "total_amount": total,
        }
    return None


def _read_tabular_dicts(abs_path, original_filename):
    ext = os.path.splitext(original_filename)[1].lower()
    if ext == ".csv":
        try:
            import pandas as pd  # type: ignore

            df = pd.read_csv(abs_path, dtype=str, keep_default_na=False)
            return df.to_dict(orient="records")
        except Exception:
            try:
                with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
                    return list(csv.DictReader(f))
            except Exception:
                return []
    if ext == ".xlsx":
        try:
            import pandas as pd  # type: ignore

            df = pd.read_excel(abs_path, dtype=str).fillna("")
            return df.to_dict(orient="records")
        except Exception:
            return []
    return []


def _is_table_header_line(line):
    low = line.lower()
    header_hits = sum(
        1 for tok in ("s.no", "particulars", "qty", "rate", "hsn", "description", "unit", "amount") if tok in low
    )
    return header_hits >= 2


def _clean_party(text):
    cleaned = re.sub(r"\s*\([\d,.\s]+\)\s*$", "", text or "").strip(" :?|-")
    return cleaned[:150]


def _extract_party_from_lines(lines):
    """Extract merchant/supplier/customer name from OCR/text lines."""
    for idx, line in enumerate(lines):
        m = PARTY_LABEL_RE.match(line.strip())
        if m:
            candidate = _clean_party(m.group(1))
            compact_cand = re.sub(r"\s+", "", candidate.lower())
            if (
                candidate
                and compact_cand not in {"cash/self", "name", "[name]", "none", "n/a"}
                and not _is_table_header_line(candidate)
            ):
                return candidate
            if compact_cand == "cash/self":
                break
            if idx + 1 < len(lines):
                nxt = _clean_party(lines[idx + 1])
                if nxt and not _normalize_date(nxt) and not re.match(r"^[\d,().]+$", nxt) and not _is_table_header_line(nxt):
                    return nxt

    for line in lines[:6]:
        low = line.lower()
        if "statebankofindia" in low:
            return "State Bank of India"
        if "bank" in low and "statement" not in low:
            return re.sub(r"[^A-Za-z0-9\s&\-.]", "", line).strip()[:150]

    skip_words = {
        "invoice",
        "tax invoice",
        "retail invoice",
        "proforma invoice",
        "original for recipient",
        "duplicate for transporter",
        "cashmemo",
        "cash memo",
        "newpayment",
        "currentaccountstatement",
        "[company name]",
        "receipt",
        "bill",
    }
    for line in lines[:8]:
        clean = _clean_party(line)
        low = clean.lower()
        if len(clean) < 3 or low in skip_words or _is_table_header_line(clean):
            continue
        if clean.startswith("[") or _normalize_date(clean):
            continue
        if any(
            tok in low
            for tok in (
                "gstin",
                "gtin",
                "pan:",
                "tan:",
                "cin:",
                "phone",
                "tel:",
                "mob:",
                "email",
                "http",
                "www.",
                "address",
                "place of supply",
                "state:",
                "no.",
                "date:",
            )
        ):
            continue
        if re.search(r"[A-Za-z]{3,}", clean):
            return clean

    return ""


def _is_secondary_date_line(low_line):
    return any(tok in low_line for tok in ("p.o.", "po-", "po no", "po date", "due date", "valid", "expiry"))


def _extract_primary_date(lines, combined_text):
    """Prefer primary Invoice/Bill/Receipt/Payment Date over P.O. or Due Date."""
    for line in lines:
        low = line.lower()
        if _is_secondary_date_line(low):
            continue
        if any(tok in low for tok in ("invoice date", "bill date", "receipt date", "payment date", "doc date", "date:", "dated", "date ", "dt.", "period:")):
            dt = _normalize_date(line)
            if dt:
                return dt

    for line in lines:
        if _is_secondary_date_line(line.lower()):
            continue
        dt = _normalize_date(line)
        if dt:
            return dt

    return _normalize_date(combined_text)


def extract_accounting_fields(original_filename, extracted_text, abs_path=None):
    """Extract accounting fields from file text, tabular rows, and filename."""
    combined = f"{original_filename}\n{extracted_text}"

    tabular_fields = None
    source_kind = "ocr/text"
    if abs_path and os.path.splitext(original_filename)[1].lower() in {".csv", ".xlsx"}:
        rows = _read_tabular_dicts(abs_path, original_filename)
        tabular_fields = _extract_from_tabular_rows(rows)

    if tabular_fields:
        source_kind = "tabular"
        doc_date = tabular_fields["doc_date"] or _normalize_date(combined)
        doc_number = tabular_fields["doc_number"]
        party_name = tabular_fields["party_name"]
        taxable = tabular_fields["taxable_amount"]
        tax = tabular_fields["tax_amount"]
        total = tabular_fields["total_amount"]
    else:
        lines = [ln.strip() for ln in (extracted_text or "").splitlines() if ln.strip()]
        doc_date = _extract_primary_date(lines, combined)

        reserved_doc_tokens = {"no", "number", "date", "null", "payment", "invoice", "bill", "ref", "reference"}
        doc_number = ""

        # Pass 1: Explicit labeled document/invoice/bill patterns first (excluding payment transfer refs)
        for pattern in PRIMARY_DOC_NUM_PATTERNS:
            for line in lines:
                low_line = line.lower()
                if "p.o." in low_line or "vehicle no" in low_line:
                    continue
                if (
                    re.search(r"\b(?:payment\s*ref|utr|ref(?:erence)?\s*(?:no\.?|number|#|:))", low_line)
                    and not re.search(r"\b(?:invoice|bill|cash\s*memo|receipt)\b", low_line)
                ):
                    continue
                m = pattern.search(line)
                if m:
                    candidate = m.group(1).strip()
                    if (
                        candidate.lower() not in reserved_doc_tokens
                        and any(ch.isdigit() for ch in candidate)
                        and not _is_payment_transfer_ref(candidate)
                    ):
                        doc_number = candidate[:100]
                        break
            if doc_number:
                break

        # Pass 2: Next-line value below labeled headers (e.g. "Payment No?" / "Account Number:")
        if not doc_number:
            for idx, line in enumerate(lines[:-1]):
                if re.search(r"payment\s*ref", line, re.IGNORECASE):
                    continue
                if re.search(r"(?:invoice|bill|payment|receipt|account)\s*(?:no\.?|number)\s*[?:]?", line, re.IGNORECASE):
                    for tok in lines[idx + 1].split():
                        clean_tok = tok.strip(",;")
                        if (
                            re.match(r"^[A-Z0-9xX][A-Z0-9xX\-\/]{2,25}$", clean_tok, re.IGNORECASE)
                            and clean_tok.lower() not in reserved_doc_tokens
                            and any(ch.isdigit() for ch in clean_tok)
                            and not _normalize_date(clean_tok)
                            and not _is_payment_transfer_ref(clean_tok)
                        ):
                            doc_number = clean_tok[:100]
                            break
                    if doc_number:
                        break

        # Pass 3: Generic fallback patterns (#123, No. 412, INV-...)
        if not doc_number:
            for pattern in GENERIC_DOC_NUM_PATTERNS:
                for line in lines:
                    low = line.lower()
                    if any(skip in low for skip in ("road", "street", "lane", "nagar", "pin", "phone", "gstin", "vehicle", "hsn")):
                        continue
                    if (
                        re.search(r"\b(?:payment\s*ref|utr|ref(?:erence)?\s*(?:no\.?|number|#|:))", low)
                        and not re.search(r"\b(?:invoice|bill|cash\s*memo|receipt)\b", low)
                    ):
                        continue
                    m = pattern.search(line)
                    if m:
                        candidate = m.group(1).strip()
                        if (
                            candidate.lower() not in reserved_doc_tokens
                            and any(ch.isdigit() for ch in candidate)
                            and not _normalize_date(candidate)
                            and not _is_payment_transfer_ref(candidate)
                        ):
                            doc_number = candidate[:100]
                            break
                if doc_number:
                    break

        party_name = _extract_party_from_lines(lines)

        norm_lines = [re.sub(r"(?:^|\s)[Rr](?=\d)", " ", ln) for ln in lines]
        norm_text = "\n".join(norm_lines)

        taxable_match = TAXABLE_RE.search(norm_text)
        taxable = _parse_float(taxable_match.group(1)) if taxable_match else 0.0

        gst_parts = [_parse_float(m.group(1)) for m in TAX_COMPONENT_RE.finditer(norm_text)]
        if gst_parts:
            tax = round(sum(gst_parts), 2)
        else:
            tax_match = TAX_FALLBACK_RE.search(norm_text)
            tax = _parse_float(tax_match.group(1)) if tax_match else 0.0

        # Match totals line-by-line first so multi-column headers don't cross newlines.
        # Prefer highest-priority total pattern (Grand Total / Invoice Total) and bottom-most
        # match, favoring tax-inclusive totals over pre-tax subtotals when GST is present.
        total_candidates = []
        for prio, pat in enumerate(TOTAL_PATTERNS):
            for ln in norm_lines:
                for m in pat.finditer(ln):
                    val = _parse_float(m.group(1))
                    if val > 0:
                        total_candidates.append((prio, val))

        total = 0.0
        if total_candidates:
            expected_incl = round(taxable + tax, 2) if (taxable > 0 and tax > 0) else 0.0
            incl_matches = [v for _, v in total_candidates if expected_incl > 0 and abs(v - expected_incl) <= 1.0]
            if incl_matches:
                total = incl_matches[-1]
            else:
                best_prio = total_candidates[0][0]
                best_vals = [v for p, v in total_candidates if p == best_prio]
                total = best_vals[-1]
                if taxable > 0 and tax > 0 and abs(total - taxable) < 0.01:
                    larger = [v for _, v in total_candidates if v > taxable + 0.01]
                    if larger:
                        total = larger[-1]

        # Next-line fallback for multi-column summary headers ("Total Debits ... Closing Balance")
        if total == 0.0:
            for idx, line in enumerate(norm_lines[:-1]):
                low_hdr = line.lower()
                if re.search(r"(?:grand\s*total|invoice\s*total|amount\s*pa[il]d|total\s*debits|closing\s*balance)", low_hdr):
                    nums = [_parse_float(n) for n in re.findall(r"\b[\d,]+(?:\.\d{2})?\b", norm_lines[idx + 1])]
                    valid_nums = [v for v in nums if v > 0]
                    if valid_nums:
                        if "total debits" in low_hdr and "opening balance" in low_hdr and len(valid_nums) >= 2:
                            total = valid_nums[1]
                        else:
                            total = valid_nums[-1]
                        break

        if total == 0.0:
            for pat in TOTAL_PATTERNS:
                m = pat.search(norm_text)
                if m:
                    total = _parse_float(m.group(1))
                    if total > 0:
                        break

        # Guard against spurious OCR tax exceeding total
        if total > 0 and tax > total:
            tax = 0.0

    if total == 0.0 and taxable > 0:
        total = round(taxable + tax, 2)
    elif taxable > 0 and tax > 0 and tax < taxable and abs(total - taxable) < 0.01:
        total = round(taxable + tax, 2)
    elif taxable == 0.0 and total > 0 and tax > 0 and total >= tax:
        taxable = round(total - tax, 2)

    payment_ref = _extract_payment_ref(extracted_text)

    fields = {
        "doc_date": doc_date,
        "doc_number": doc_number,
        "payment_ref": payment_ref,
        "party_name": party_name,
        "taxable_amount": taxable,
        "tax_amount": tax,
        "total_amount": total,
    }
    logger.info("Parsed accounting fields (file=%s, source=%s, fields=%s)", original_filename, source_kind, fields)
    return fields


def _is_payment_transfer_ref(val):
    """Return True if val looks like a bank transfer / payment reference (NEFT/RTGS/IMPS/UPI/UTR)."""
    return bool(re.match(r"^(?:NEFT|RTGS|IMPS|UPI|UTR)\b|^(?:NEFT|RTGS|IMPS|UPI|UTR)\d", (val or "").strip(), re.IGNORECASE))


def _extract_payment_ref(text):
    """Extract payment transfer / UTR reference separately from invoice/bill numbers."""
    if not text:
        return ""
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue
        m = PAYMENT_REF_RE.search(line)
        if m:
            return m.group(1).strip()[:100]
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue
        m = PAYMENT_REF_LABEL_RE.search(line)
        if m:
            cand = (m.group(1) if m.lastindex else m.group(0)).strip()
            if cand and cand.lower() not in {"no", "number", "date", "null", "ref", "reference"} and any(ch.isdigit() for ch in cand):
                return cand[:100]
    return ""


def recompute_client_guardrails(client_id, firm_id):
    """Re-evaluate wrong-month, duplicate, and unclear-field flags for a client's documents."""
    docs = Document.query.filter_by(client_id=client_id, firm_id=firm_id).all()

    sig_counts = {}
    for doc in docs:
        if doc.status == "Excluded":
            continue
        doc_num = (doc.doc_number or "").strip().lower()
        party = (doc.party_name or "").strip().lower()
        total = round(float(doc.total_amount or 0.0), 2)
        if doc_num and party and total > 0:
            sig = (doc_num, party, total)
            sig_counts[sig] = sig_counts.get(sig, 0) + 1

    for doc in docs:
        reasons = []

        is_dup = False
        if doc.status != "Excluded":
            doc_num = (doc.doc_number or "").strip().lower()
            party = (doc.party_name or "").strip().lower()
            total = round(float(doc.total_amount or 0.0), 2)
            if doc_num and party and total > 0 and sig_counts.get((doc_num, party, total), 0) > 1:
                is_dup = True
                reasons.append("Duplicate invoice")
        doc.is_duplicate = is_dup

        is_wrong = False
        doc_date = (doc.doc_date or "").strip()
        if len(doc_date) >= 7 and re.match(r"^\d{4}-\d{2}", doc_date):
            if doc_date[:7] != doc.batch_month:
                is_wrong = True
                reasons.append("Wrong month")
        doc.is_wrong_month = is_wrong

        missing_fields = (
            not doc_date
            or not (doc.party_name or "").strip()
            or float(doc.total_amount or 0.0) <= 0.0
            or doc.assigned_category == "Needs Review"
        )
        doc.needs_review_flag = missing_fields
        if missing_fields:
            reasons.append("Unclear/missing fields")

        doc.flag_reason = ", ".join(reasons)


def _extract_bank_entries_from_doc(doc, base_dir):
    """Parse individual bank transaction entries from a Bank Statements document."""
    with materialize_temp_file(doc.stored_path, doc.original_filename, base_dir) as abs_path:
        return _parse_bank_entries_from_path(abs_path, doc)


def _is_bank_header_or_summary_line(low):
    """Return True if a lowercase bank statement line is a header, opening/closing balance, or summary row."""
    if not low:
        return True
    if any(
        tok in low
        for tok in (
            "opening",
            "0pening",
            "closing",
            "brought forward",
            "carried forward",
            "period:",
            "total debits",
            "total credits",
            "statement summary",
            "account summary",
            "balance b/f",
            "balance c/f",
        )
    ):
        return True
    if re.search(r"\b(?:b/f|c/f|op\.?\s*bal|cl\.?\s*bal)\b", low):
        return True
    if ("debit" in low and "credit" in low) or (
        "date" in low and any(col in low for col in ("description", "remarks", "particulars", "narration", "balance"))
    ):
        return True
    return False


def _parse_bank_entries_from_path(abs_path, doc):
    entries = []

    if abs_path and os.path.isfile(abs_path):
        ext = os.path.splitext(doc.original_filename)[1].lower()
        if ext in {".csv", ".xlsx"}:
            rows = _read_tabular_dicts(abs_path, doc.original_filename)
            for idx, row in enumerate(rows, start=1):
                norm = {(k or "").strip().lower(): (str(v) if v is not None else "").strip() for k, v in row.items()}
                row_joined = " ".join(v for v in norm.values() if v).lower()
                if _is_bank_header_or_summary_line(row_joined):
                    continue
                tx_date = ""
                ref = ""
                desc = ""
                debit = 0.0
                credit = 0.0
                amount = 0.0

                for k, v in norm.items():
                    if not v:
                        continue
                    if not tx_date and "date" in k:
                        tx_date = _normalize_date(v)
                    elif not ref and any(tok in k for tok in ("ref", "utr", "chq", "cheque", "txn", "voucher", "doc")):
                        ref = v
                    elif not desc and any(tok in k for tok in ("desc", "narration", "particular", "party", "remark", "detail")):
                        desc = v
                    elif "debit" in k or "withdrawal" in k or k == "dr":
                        debit = _parse_float(v)
                    elif "credit" in k or "deposit" in k or k == "cr":
                        credit = _parse_float(v)
                    elif amount == 0.0 and any(tok in k for tok in ("amount", "total")):
                        amount = _parse_float(v)

                tx_type = "Debit" if debit > 0 else ("Credit" if credit > 0 else "Entry")
                tx_amt = debit if debit > 0 else (credit if credit > 0 else amount)
                if tx_amt > 0:
                    entries.append({
                        "entry_id": f"{doc.id}-{idx}",
                        "doc_id": doc.id,
                        "source_filename": doc.original_filename,
                        "date": tx_date or doc.doc_date or "",
                        "ref": ref or doc.doc_number or "",
                        "description": desc or doc.party_name or doc.original_filename,
                        "tx_type": tx_type,
                        "amount": round(tx_amt, 2),
                    })
        else:
            text = extract_text_from_file(abs_path, doc.original_filename)
            raw_lines = text.splitlines()
            prev_balance = None
            for idx, line in enumerate(raw_lines, start=1):
                low = line.lower()
                if _is_bank_header_or_summary_line(low):
                    bal_nums = re.findall(r"\b\d[\d,]*\.\d{2}\b", line)
                    if (
                        prev_balance is None
                        and (
                            any(k in low for k in ("opening", "0pening", "brought forward"))
                            or re.search(r"\b(?:b/f|op\.?\s*bal)\b", low)
                        )
                        and bal_nums
                    ):
                        prev_balance = _parse_float(bal_nums[-1])
                    continue

                line_date = _normalize_date(line)
                if not line_date:
                    continue

                dec_nums = [_parse_float(n) for n in re.findall(r"\b\d[\d,]*\.\d{2}\b", line)]
                if not dec_nums:
                    continue

                if len(dec_nums) >= 2:
                    tx_amt = dec_nums[-2]
                    curr_balance = dec_nums[-1]
                else:
                    tx_amt = dec_nums[0]
                    curr_balance = None

                if tx_amt <= 0:
                    continue

                if curr_balance is not None and prev_balance is not None:
                    tx_type = "Credit" if curr_balance > prev_balance else "Debit"
                elif re.search(r"\b(?:cr|credit|deposit|sales|received)\b", low):
                    tx_type = "Credit"
                else:
                    tx_type = "Debit"

                if curr_balance is not None:
                    prev_balance = curr_balance

                ref = ""
                m_pay_ref = PAYMENT_REF_RE.search(line)
                if m_pay_ref:
                    ref = m_pay_ref.group(1).strip()
                else:
                    m_chq = re.search(r"\b(?:CHQ|CHEQUE)\s*(?:NO\.?|#|:)?\s*(?=[A-Z0-9-]*\d)([A-Z0-9-]{4,16})\b", line, re.IGNORECASE)
                    if m_chq:
                        ref = m_chq.group(1).strip()
                    else:
                        m_num_ref = re.search(r"(?<![\d.,])\b(\d{5,10})(?![\d.,])\b", line)
                        if m_num_ref:
                            ref = m_num_ref.group(1)

                desc = line
                desc = TEXT_DATE_RE.sub("", desc)
                desc = MONTH_FIRST_DATE_RE.sub("", desc)
                desc = ISO_DATE_RE.sub("", desc)
                desc = DMY_DATE_RE.sub("", desc)
                desc = re.sub(r"\b\d[\d,]*\.\d{2}\b", "", desc)
                if ref:
                    desc = desc.replace(ref, "")
                desc = re.sub(r"\bProcessed\b", "", desc, flags=re.IGNORECASE)
                desc = re.sub(r"\s{2,}", " ", desc).strip(" -|")

                if not desc and idx >= 2:
                    prev_line = raw_lines[idx - 2].strip()
                    prev_low = prev_line.lower()
                    if (
                        prev_line
                        and not _normalize_date(prev_line)
                        and not _is_bank_header_or_summary_line(prev_low)
                        and not any(h in prev_low for h in ("balance", "credit", "debit", "remarks/description", "account"))
                    ):
                        desc = prev_line

                entries.append({
                    "entry_id": f"{doc.id}-{idx}",
                    "doc_id": doc.id,
                    "source_filename": doc.original_filename,
                    "date": line_date,
                    "ref": ref,
                    "description": desc[:120] or doc.original_filename,
                    "tx_type": tx_type,
                    "amount": round(tx_amt, 2),
                })

    if not entries and float(doc.total_amount or 0.0) > 0:
        entries.append({
            "entry_id": f"{doc.id}-0",
            "doc_id": doc.id,
            "source_filename": doc.original_filename,
            "date": doc.doc_date or "",
            "ref": doc.doc_number or "",
            "description": doc.party_name or doc.original_filename,
            "tx_type": "Entry",
            "amount": round(float(doc.total_amount), 2),
        })

    return entries


def _dates_within_window(date_a, date_b, max_days=15):
    if not date_a or not date_b:
        return True
    try:
        da = datetime.strptime(date_a[:10], "%Y-%m-%d")
        db_ = datetime.strptime(date_b[:10], "%Y-%m-%d")
        return abs((da - db_).days) <= max_days
    except ValueError:
        return True


def build_bank_reconciliation(documents, base_dir, client_name, period_label):
    """Cross-check Sales Invoices & Purchase Bills against Bank Statements and draft a follow-up note."""
    active_docs = [d for d in documents if d.status != "Excluded"]
    bank_docs = [d for d in active_docs if d.assigned_category == "Bank Statements"]
    bill_docs = [d for d in active_docs if d.assigned_category in ("Sales Invoices", "Purchase Bills")]

    bank_entries = []
    for bdoc in bank_docs:
        bank_entries.extend(_extract_bank_entries_from_doc(bdoc, base_dir))

    used_entry_ids = set()
    matched = []
    unmatched_bills = []

    for bill in bill_docs:
        bill_amt = round(float(bill.total_amount or 0.0), 2)
        if bill_amt <= 0:
            unmatched_bills.append(bill)
            continue

        bill_ref = (bill.doc_number or "").strip().lower()
        bill_party_tokens = [
            tok for tok in re.split(r"[^a-z0-9]+", (bill.party_name or "").lower()) if len(tok) >= 3
        ]

        best_entry = None
        best_score = -1
        best_reason = ""

        for entry in bank_entries:
            if entry["entry_id"] in used_entry_ids:
                continue
            if abs(entry["amount"] - bill_amt) > 1.0:
                continue
            if not _dates_within_window(bill.doc_date, entry["date"], max_days=15):
                continue

            score = 1
            reasons = ["Amount match"]
            haystack = f"{entry['ref']} {entry['description']}".lower()
            if bill_ref and bill_ref in haystack:
                score += 4
                reasons.append("Ref match")
            if bill_party_tokens and any(tok in haystack for tok in bill_party_tokens):
                score += 2
                reasons.append("Party match")
            if bill.doc_date and entry["date"] and bill.doc_date[:10] == entry["date"][:10]:
                score += 1
                reasons.append("Same date")

            if score > best_score:
                best_score = score
                best_entry = entry
                best_reason = " + ".join(reasons)

        if best_entry is not None:
            used_entry_ids.add(best_entry["entry_id"])
            matched.append({"bill": bill, "bank_entry": best_entry, "reason": best_reason})
        else:
            unmatched_bills.append(bill)

    unmatched_bank_entries = [e for e in bank_entries if e["entry_id"] not in used_entry_ids]
    flagged_docs = [d for d in active_docs if d.is_duplicate or d.is_wrong_month or d.needs_review_flag]

    note_lines = [
        f"Subject: Missing Bills & Clarification Follow-Up — {client_name} ({period_label})",
        "",
        f"Hi {client_name} Team,",
        f"While reviewing your pre-accounting documents for {period_label}, we noted the following items that need bills or clarification:",
        "",
    ]

    if unmatched_bank_entries:
        note_lines.append("1. Bank Entries Missing Supporting Invoices/Bills:")
        for entry in unmatched_bank_entries:
            dt = entry["date"] or "Date N/A"
            ref = f" (Ref: {entry['ref']})" if entry["ref"] else ""
            note_lines.append(
                f"   - {dt} | {entry['description']}{ref} | Rs. {entry['amount']:,.2f} [{entry['tx_type']}]"
            )
        note_lines.append("")

    if unmatched_bills:
        note_lines.append("2. Invoices/Bills Not Matched in Uploaded Bank Statements (pending/cash/missing bank page?):")
        for bill in unmatched_bills:
            dt = bill.doc_date or "Date N/A"
            num = bill.doc_number or bill.original_filename
            party = bill.party_name or "Party N/A"
            note_lines.append(
                f"   - {dt} | {bill.assigned_category} | {num} ({party}) | Rs. {float(bill.total_amount or 0):,.2f}"
            )
        note_lines.append("")

    if flagged_docs:
        note_lines.append("3. Flagged Documents Requiring Verification:")
        for fdoc in flagged_docs:
            note_lines.append(
                f"   - {fdoc.original_filename}: {fdoc.flag_reason or 'Needs review'}"
            )
        note_lines.append("")

    if not unmatched_bank_entries and not unmatched_bills and not flagged_docs:
        note_lines = [
            f"Reconciliation Complete — {client_name} ({period_label})",
            "",
            "All uploaded Sales Invoices, Purchase Bills, and Bank Statement entries are matched with zero flagged items.",
        ]
    else:
        note_lines.extend([
            "Please share the missing PDFs/images or reply via your upload link at your earliest convenience.",
            "Thank you!",
        ])

    return {
        "bank_entries_count": len(bank_entries),
        "matched": matched,
        "unmatched_bills": unmatched_bills,
        "unmatched_bank_entries": unmatched_bank_entries,
        "followup_note": "\n".join(note_lines),
    }
