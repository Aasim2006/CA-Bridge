# CA Bridge

**CA Bridge** is a multi-tenant pre-accounting workspace for Chartered Accountants (CA firms) to manage clients, auto-sort and OCR-extract bills, cross-check bank statements, flag anomalies, and export accounting-ready files.

---

## Key Features

- **Multi-Tenant Firm Isolation & Plan Controls:**
  - Strict `firm_id` isolation across all database queries and workspaces.
  - Role-based **Admin** and **Staff** logins with enforced password rules (minimum 6 characters, at least 1 uppercase letter, and at least 1 digit).
  - Plan tiers (**Trial**, **Basic**, **Growth**, **Scale**) with enforced seat limits (`2`, `5`, `10` logins) and page quotas (`150`, `1,000`, `4,000`, `12,000` pages).
  - Focused Activity Logs tracking logins, client add/delete/restore actions, and client workspace activity, plus Settings **Logout** and **Permanent Account/Firm Deletion**.

- **Batch Uploads, Live Preview & Direct Client Links:**
  - Multi-file upload (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.webp`, `.csv`, `.txt`, `.xlsx`) with live selected-file preview, individual file removal before upload, and confirmation.
  - Category tagging (`Auto-Detect (Mixed Batch)`, `Sales Invoices`, `Purchase Bills`, `Bank Statements`, and firm custom categories).
  - Tokenized **Client Upload Links** (`/upload-link/<token>`) so clients can submit documents directly into their monthly intake queue without needing a staff login.

- **Automated OCR, Auto-Sorting & Guardrail Flags:**
  - Built-in OCR and structured parsing via `rapidocr_onnxruntime`, `Pillow`, `pdfplumber`, `pypdf`, `openpyxl`, and `pandas` (with `Re-Extract Unclear / All` support).
  - Automatic detection of **Wrong Month** (`doc_date` outside selected `batch_month`), **Duplicate** (`doc_number` + `party_name` + `total_amount`), and **Needs Check** items.
  - Inline document editing (`doc_date`, `doc_number`, `party_name`, taxable/tax/total amounts, category, status) and multi-select **Delete Selected** bulk cleanup.

- **Bank Cross-Check, Follow-Up Notes & Accounting Exports:**
  - Compares `Bank Statements` transactions against `Sales Invoices` and `Purchase Bills` by amount, date window, and reference to surface matched and unmatched entries.
  - One-click copyable/downloadable **Missing-Bill Follow-Up Note** for each client and month.
  - Exports **Excel workbooks (`.xlsx`)** with separate summary rows for default and custom categories, **Tally/Zoho CSVs (`.csv`)**, **Summary Reports**, and **Full ZIP Bundles (`.zip`)**.

- **Monthly Tracking & Document Retention Lifecycle:**
  - Dashboard filters for **This Month (All)**, **Pending This Month**, **All Active**, **All Pending**, and **Recently Deleted** (29-day restore window).
  - **25-day download alerts** and automated **30-day auto-purge** cleanup for expired files (across local disk and S3/R2).

---

## Tech Stack

- **Backend:** Python 3, Flask, Flask-SQLAlchemy, Flask-WTF (CSRF protection), Gunicorn
- **Database:** SQLite (`ca_bridge.db` locally) / PostgreSQL (`psycopg2-binary` in production)
- **OCR & Data Parsing:** RapidOCR (`rapidocr_onnxruntime`), Pillow, `pdfplumber`, `pypdf`, `pandas`, `openpyxl`
- **Storage:** S3 / Cloudflare R2 via `boto3` (with automatic local `uploads/` fallback)
- **Frontend:** Jinja2 HTML5 templates, CSS3, Vanilla JavaScript

---

## Project Structure

```text
CA Bridge/
├── app.py             # Flask application, routes, auth, CSRF & retention logic
├── models.py          # SQLAlchemy models (Firm, User, Client, Document, Category, etc.)
├── extractor.py       # OCR, PDF/spreadsheet parsing, auto-sort & bank cross-check
├── exports.py         # Excel (.xlsx), Tally/Zoho CSV, Summary & ZIP bundle exports
├── storage.py         # S3/Cloudflare R2 storage adapter with local uploads/ fallback
├── Procfile           # Production Gunicorn process definition
├── requirements.txt   # Python dependencies
├── static/
│   ├── css/style.css
│   └── js/app.js
└── templates/         # Jinja2 UI templates (dashboard, workspace, team, settings, auth)
```

---

## Local Setup

1. **Clone the repository and enter the project folder:**
   ```bash
   git clone https://github.com/Aasim2006/CA-Bridge.git
   cd CA-Bridge
   ```

2. **Create and activate a Python virtual environment:**
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```
   *(On Windows PowerShell: `venv\Scripts\Activate.ps1`)*

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Run the development server:**
   ```bash
   python app.py
   ```
   Open [http://127.0.0.1:5000](http://127.0.0.1:5000) in your browser and create your firm via **Sign Up**. Locally, the app automatically initializes `ca_bridge.db` and stores uploaded files in `uploads/`.

---

## Production Deployment & Environment Variables

A [Procfile](Procfile) is included for WSGI deployment (`web: gunicorn --workers 2 --threads 2 --timeout 120 app:app`). Configure these environment variables in production:

| Variable | Description |
| :--- | :--- |
| `FLASK_ENV` | Set to `production` to enforce `SECRET_KEY`, `ProxyFix`, and `SESSION_COOKIE_SECURE=True`. |
| `SECRET_KEY` | Strong random secret used to sign session cookies and CSRF tokens (required in production). |
| `DATABASE_URL` | PostgreSQL connection URI (`postgres://` is automatically normalized to `postgresql://`). Falls back to local `ca_bridge.db` if unset. |
| `S3_BUCKET_NAME` | Target AWS S3 or Cloudflare R2 bucket name. When unset, files fall back to local `uploads/`. |
| `S3_ENDPOINT_URL` | Custom S3-compatible endpoint (required for Cloudflare R2, e.g., `https://<accountid>.r2.cloudflarestorage.com`). |
| `AWS_ACCESS_KEY_ID` | Access key ID for S3/R2 storage (also supports `S3_ACCESS_KEY_ID`). |
| `AWS_SECRET_ACCESS_KEY` | Secret access key for S3/R2 storage (also supports `S3_SECRET_ACCESS_KEY`). |
| `AWS_REGION` | Bucket region (defaults to `auto` when `S3_ENDPOINT_URL` is set, otherwise `us-east-1`; also supports `S3_REGION`). |
