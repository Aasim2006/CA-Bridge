import os

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

from datetime import timedelta
from functools import wraps
import io
import logging
import mimetypes
import re
import secrets
from urllib.parse import urlsplit
import uuid

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_wtf.csrf import CSRFError, CSRFProtect
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

from exports import (
    generate_excel_bytes,
    generate_summary_report_bytes,
    generate_tally_csv_bytes,
    generate_zip_bundle_bytes,
    safe_slug,
)
from extractor import (
    build_bank_reconciliation,
    classify_document,
    extract_accounting_fields,
    extract_text_from_file,
    recompute_client_guardrails,
)
from models import (
    AUTO_DETECT_TAG,
    ActivityLog,
    Category,
    CLIENT_STATUSES,
    Client,
    ClientUploadLink,
    DEFAULT_CATEGORIES,
    DOCUMENT_STATUSES,
    Document,
    Firm,
    PLAN_TIERS,
    User,
    db,
    ensure_document_columns,
    seed_default_categories,
    utc_now,
)
from storage import (
    delete_firm_storage,
    delete_stored_file,
    materialize_temp_file,
    read_file_bytes,
    save_file_bytes,
)

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOADS_ROOT = os.path.join(BASE_DIR, "uploads")
ALLOWED_EXTENSIONS = {"pdf", "jpg", "jpeg", "png"}
MAX_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB per file (no per-batch file count limit)
MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

FLASK_ENV = os.environ.get("FLASK_ENV", "development").strip().lower()
IS_PRODUCTION = FLASK_ENV == "production"

secret_key = os.environ.get("SECRET_KEY", "").strip()
missing_secret_key = not secret_key
if missing_secret_key:
    if IS_PRODUCTION:
        raise RuntimeError("SECRET_KEY environment variable must be set in production.")
    secret_key = "ca-bridge-phase1-dev-key"

db_url = os.environ.get("DATABASE_URL", "").strip()
# requirements.txt installs psycopg2, so force that driver for any postgres URL.
db_url = re.sub(r"^(postgres|postgresql)(\+\w+)?://", "postgresql+psycopg2://", db_url)
if not db_url:
    db_url = f"sqlite:///{os.path.join(BASE_DIR, 'ca_bridge.db')}"

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
app.logger.setLevel(logging.INFO)
logging.getLogger("extractor").setLevel(logging.INFO)

if missing_secret_key:
    app.logger.warning(
        "SECRET_KEY environment variable is not set; using deterministic fallback key. "
        "Set a persistent SECRET_KEY in production so sessions/CSRF tokens stay valid across workers."
    )

is_railway = bool(os.environ.get("RAILWAY_ENVIRONMENT", "").strip())
app.config["SECRET_KEY"] = secret_key
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
if db_url.startswith("postgresql"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
        "pool_size": 5,
        "max_overflow": 5,
        "connect_args": {
            "sslmode": "require",
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
        },
    }
else:
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = IS_PRODUCTION or is_railway
app.config["SESSION_REFRESH_EACH_REQUEST"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)
app.config["WTF_CSRF_TIME_LIMIT"] = None

app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

csrf = CSRFProtect(app)
db.init_app(app)


@app.errorhandler(CSRFError)
def handle_csrf_error(err):
    """Handle expired/invalid CSRF tokens cleanly for both AJAX requests and HTML forms."""
    app.logger.warning(
        "CSRF error on %s %s: %s",
        request.method,
        request.path,
        err.description,
    )
    is_ajax = (
        request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or (
            request.accept_mimetypes.accept_json
            and not request.accept_mimetypes.accept_html
        )
    )
    if is_ajax:
        return (
            jsonify(
                {
                    "ok": False,
                    "csrf_expired": True,
                    "error": "Security token expired. Please reload the page and try again.",
                }
            ),
            400,
        )

    desc_low = (err.description or "").lower()
    if "expired" in desc_low or "session token is missing" in desc_low:
        flash("Your form session expired. Please submit again.", "warning")
        target = None
        if request.referrer:
            parsed = urlsplit(request.referrer)
            if parsed.netloc == request.host and parsed.path:
                target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        if not target:
            if getattr(g, "current_user", None) or session.get("user_id"):
                target = url_for("dashboard")
            elif request.path in {"/signup", "/login"} or request.path.startswith("/upload-link/"):
                target = request.path
            else:
                target = url_for("login")
        return redirect(target)

    flash("Security check failed. Please reload the page and try again.", "error")
    return render_template("login.html", email=""), 400


@app.errorhandler(RequestEntityTooLarge)
def handle_request_too_large(err):
    """Return a friendly message if a proxy/request body limit triggers 413."""
    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Upload payload exceeded the server request limit (max 5 MB per file).",
                }
            ),
            413,
        )
    flash("Upload payload is too large (max 5 MB per file). Please upload smaller files.", "error")
    target = url_for("dashboard") if session.get("user_id") else url_for("login")
    if request.referrer:
        parsed = urlsplit(request.referrer)
        if parsed.netloc == request.host and parsed.path:
            target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return redirect(target)


def init_db():
    """Create any missing tables/columns cleanly and seed built-in default categories."""
    os.makedirs(UPLOADS_ROOT, exist_ok=True)
    with app.app_context():
        db.create_all()
        ensure_document_columns()
        seed_default_categories()


def is_allowed_file(filename):
    """Check whether filename has an allowed extension."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def validate_password_strength(password):
    """Enforce >= 6 chars, >= 1 uppercase letter, and >= 1 digit with detailed message."""
    missing = []
    if len(password or "") < 6:
        missing.append("be at least 6 characters")
    if not any(ch.isupper() for ch in (password or "")):
        missing.append("include at least 1 capital letter")
    if not any(ch.isdigit() for ch in (password or "")):
        missing.append("include at least 1 number")

    if not missing:
        return True, ""
    if len(missing) == 1:
        return False, f"Password must {missing[0]}."
    return False, f"Password must {', '.join(missing[:-1])}, and {missing[-1]}."


def get_firm_category_options(firm_id):
    """Return upload tag options, assignable category options, and custom names for a firm."""
    custom_cats = (
        Category.query.filter_by(firm_id=firm_id, is_default=False)
        .order_by(Category.name.asc())
        .all()
    )
    custom_names = [c.name for c in custom_cats]
    base_names = list(DEFAULT_CATEGORIES) + custom_names
    upload_tags = [AUTO_DETECT_TAG] + base_names
    assignable_categories = list(DEFAULT_CATEGORIES) + ["Needs Review"] + custom_names
    return upload_tags, assignable_categories, custom_names


def log_activity(action_text, firm_id=None, user_id=None):
    """Record a firm-scoped activity entry."""
    target_firm_id = firm_id if firm_id is not None else g.current_user.firm_id
    target_user_id = user_id if user_id is not None else g.current_user.id
    entry = ActivityLog(
        firm_id=target_firm_id,
        user_id=target_user_id,
        action_text=action_text,
    )
    db.session.add(entry)


def log_work_on_client(client):
    """Record '<User Name> work on client <Client Name>', avoiding immediate 5s duplicates."""
    action_text = f"{g.current_user.name} work on client {client.name}"
    latest = (
        ActivityLog.query.filter_by(firm_id=g.current_user.firm_id)
        .order_by(ActivityLog.id.desc())
        .first()
    )
    if (
        latest
        and latest.user_id == g.current_user.id
        and latest.action_text == action_text
        and (utc_now() - latest.created_at).total_seconds() < 5
    ):
        return
    log_activity(action_text)


def run_30_day_auto_purge(firm_id):
    """Delete documents older than 30 days and remove their stored files cleanly."""
    purge_cutoff = utc_now() - timedelta(days=30)
    expired_docs = Document.query.filter(
        Document.firm_id == firm_id,
        Document.created_at < purge_cutoff,
    ).all()
    if not expired_docs:
        return 0

    touched_clients = {}
    for doc in expired_docs:
        delete_stored_file(doc.stored_path, BASE_DIR)
        touched_clients[doc.client_id] = touched_clients.get(doc.client_id, 0) + 1
        db.session.delete(doc)

    db.session.flush()
    for cid, count in touched_clients.items():
        recompute_client_guardrails(cid, firm_id)
        client = Client.query.filter_by(id=cid, firm_id=firm_id).first()
        if client:
            app.logger.info("30-day auto-purge removed %d file(s) for client %s", count, client.name)
            if g.current_user:
                log_work_on_client(client)

    db.session.commit()
    return len(expired_docs)


def _extract_from_saved_or_bytes(stored_path, original_name, file_bytes):
    """Extract text & fields from local disk path if present, else from a temporary file of file_bytes."""
    import tempfile

    local_path = os.path.join(BASE_DIR, stored_path)
    if os.path.isfile(local_path):
        extracted_text = extract_text_from_file(local_path, original_name)
        return extracted_text, extract_accounting_fields(original_name, extracted_text, abs_path=local_path)

    ext = os.path.splitext(original_name)[1]
    tmp = tempfile.NamedTemporaryFile(suffix=ext, delete=False)
    try:
        tmp.write(file_bytes)
        tmp.close()
        extracted_text = extract_text_from_file(tmp.name, original_name)
        return extracted_text, extract_accounting_fields(original_name, extracted_text, abs_path=tmp.name)
    finally:
        if os.path.isfile(tmp.name):
            os.remove(tmp.name)


def _resolve_category_and_log_extraction(
    original_name, upload_tag, extracted_text, custom_names, fields, source_label="upload"
):
    """Assign category with Needs Review fallback on low confidence and log OCR/parser results."""
    if upload_tag == AUTO_DETECT_TAG:
        assigned_category, is_uncertain = classify_document(original_name, extracted_text, custom_names)
        missing_all_core = (
            not fields.get("doc_date")
            and not (fields.get("party_name") or "").strip()
            and float(fields.get("total_amount") or 0.0) <= 0.0
        )
        if is_uncertain or missing_all_core:
            assigned_category = "Needs Review"
    else:
        assigned_category = upload_tag
        is_uncertain = False

    snippet = " ".join((extracted_text or "").split())[:240]
    app.logger.info(
        "Extraction [%s] file=%s chars=%d category=%s uncertain=%s snippet=%r fields=%s",
        source_label,
        original_name,
        len(extracted_text or ""),
        assigned_category,
        is_uncertain,
        snippet,
        fields,
    )
    return assigned_category


def _measure_file_size(file_storage):
    """Measure uploaded file size in bytes without loading oversized files into RAM."""
    stream = getattr(file_storage, "stream", file_storage)
    try:
        stream.seek(0, os.SEEK_END)
        size = int(stream.tell())
        stream.seek(0)
        return size
    except Exception:
        chunk = stream.read(MAX_FILE_SIZE_BYTES + 1)
        try:
            stream.seek(0)
        except Exception:
            pass
        return len(chunk)


def process_uploaded_files(firm, client, batch_month, upload_tag, raw_files, uploader_user_id):
    """Validate quota, extensions, and 5 MB per-file size; process sequentially and recompute guardrails."""
    if not MONTH_PATTERN.match(batch_month):
        return False, "Please choose a valid batch month (YYYY-MM).", 0

    upload_tags, _, custom_names = get_firm_category_options(firm.id)
    if upload_tag not in upload_tags:
        return False, "Invalid category tag selected.", 0

    valid_files = [f for f in raw_files if f and f.filename]
    if not valid_files:
        return False, "Please select at least one file to upload.", 0

    invalid_files = [f.filename for f in valid_files if not is_allowed_file(f.filename)]
    if invalid_files:
        return (
            False,
            f"Unsupported file type: {', '.join(invalid_files)}. "
            "Allowed types: PDF, JPG, JPEG, PNG.",
            0,
        )

    oversized_files = []
    for uploaded_file in valid_files:
        size_bytes = _measure_file_size(uploaded_file)
        if size_bytes > MAX_FILE_SIZE_BYTES:
            oversized_files.append(
                f"{uploaded_file.filename.strip()} ({size_bytes / (1024 * 1024):.2f} MB)"
            )
    if oversized_files:
        return (
            False,
            f"File size limit exceeded (max 5 MB per file): {', '.join(oversized_files)}. "
            "Please upload files of 5 MB or less.",
            0,
        )

    total_new_pages = len(valid_files)
    if firm.pages_used + total_new_pages > firm.page_quota:
        return (
            False,
            f"Page quota exceeded ({firm.pages_used}/{firm.page_quota} pages used). "
            f"Cannot upload {total_new_pages} more file(s).",
            0,
        )

    for uploaded_file in valid_files:
        original_name = uploaded_file.filename.strip()
        safe_name = secure_filename(original_name) or "document"
        unique_name = f"{uuid.uuid4().hex}_{safe_name}"
        try:
            uploaded_file.stream.seek(0)
        except Exception:
            pass
        file_bytes = uploaded_file.read()
        if len(file_bytes) > MAX_FILE_SIZE_BYTES:
            return (
                False,
                f"File size limit exceeded (max 5 MB per file): {original_name}.",
                0,
            )

        stored_path = save_file_bytes(
            firm_id=firm.id,
            client_id=client.id,
            unique_filename=unique_name,
            file_bytes=file_bytes,
            base_dir=BASE_DIR,
            uploads_root=UPLOADS_ROOT,
            content_type=getattr(uploaded_file, "mimetype", None),
        )

        extracted_text, fields = _extract_from_saved_or_bytes(stored_path, original_name, file_bytes)
        del file_bytes
        assigned_category = _resolve_category_and_log_extraction(
            original_name, upload_tag, extracted_text, custom_names, fields, source_label="upload"
        )

        doc = Document(
            firm_id=firm.id,
            client_id=client.id,
            batch_month=batch_month,
            original_filename=original_name,
            stored_path=stored_path,
            upload_tag=upload_tag,
            assigned_category=assigned_category,
            page_count=1,
            status="Pending Review",
            uploaded_by=uploader_user_id,
            doc_date=fields["doc_date"],
            doc_number=fields["doc_number"],
            party_name=fields["party_name"],
            taxable_amount=fields["taxable_amount"],
            tax_amount=fields["tax_amount"],
            total_amount=fields["total_amount"],
        )
        db.session.add(doc)

    db.session.flush()
    recompute_client_guardrails(client.id, firm.id)
    firm.pages_used += total_new_pages
    return True, f"Uploaded {total_new_pages} file(s) to {client.name} ({batch_month}).", total_new_pages


def get_active_login_count(firm_id):
    """Count active users belonging strictly to the given firm."""
    return User.query.filter_by(firm_id=firm_id, is_active=True).count()


def login_required(view_func):
    """Require an authenticated, active firm user in session."""

    @wraps(view_func)
    def wrapped_view(*args, **kwargs):
        if g.current_user is None:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        return view_func(*args, **kwargs)

    return wrapped_view


def admin_required(view_func):
    """Restrict route access to firm admin users."""

    @wraps(view_func)
    def wrapped_view(*args, **kwargs):
        if g.current_user is None:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        if not g.current_user.is_admin:
            flash("Only firm admins can perform this action.", "error")
            return redirect(url_for("dashboard"))
        return view_func(*args, **kwargs)

    return wrapped_view


@app.before_request
def load_logged_in_user():
    """Load current_user into flask.g with strict firm_id + active check."""
    user_id = session.get("user_id")
    firm_id = session.get("firm_id")
    if user_id and firm_id:
        user = User.query.filter_by(id=user_id, firm_id=firm_id, is_active=True).first()
        if user is None:
            session.clear()
        g.current_user = user
    else:
        g.current_user = None


@app.context_processor
def inject_template_globals():
    """Expose current_user, current_firm, and configuration constants to Jinja2."""
    current_user = getattr(g, "current_user", None)
    current_firm = current_user.firm if current_user else None
    return {
        "current_user": current_user,
        "current_firm": current_firm,
        "plan_tiers": PLAN_TIERS,
        "client_statuses": CLIENT_STATUSES,
        "document_statuses": DOCUMENT_STATUSES,
    }


@app.route("/")
def index():
    if g.current_user:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if g.current_user:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        mobile = request.form.get("mobile", "").strip()
        email = request.form.get("email", "").strip().lower()
        address = request.form.get("address", "").strip()
        firm_name = request.form.get("firm_name", "").strip()
        password = request.form.get("password", "")

        if not all([name, mobile, email, address, firm_name, password]):
            flash("All fields are required to create your firm account.", "error")
            return render_template("signup.html", form_data=request.form)

        pw_ok, pw_error = validate_password_strength(password)
        if not pw_ok:
            flash(pw_error, "error")
            return render_template("signup.html", form_data=request.form)

        if User.query.filter_by(email=email).first():
            flash("An account with that email already exists. Please log in.", "error")
            return render_template("signup.html", form_data=request.form)

        # New firms always start on the 14-day capped trial plan.
        firm = Firm(
            firm_name=firm_name,
            address=address,
            plan_tier="trial",
            max_logins=PLAN_TIERS["trial"]["max_logins"],
            page_quota=PLAN_TIERS["trial"]["page_quota"],
            pages_used=0,
            trial_ends_at=utc_now() + timedelta(days=14),
        )
        db.session.add(firm)
        db.session.flush()

        admin_user = User(
            firm_id=firm.id,
            name=name,
            mobile=mobile,
            email=email,
            role="admin",
            is_active=True,
        )
        admin_user.set_password(password)
        db.session.add(admin_user)
        db.session.flush()
        log_activity(
            f"{admin_user.name} logged in",
            firm_id=firm.id,
            user_id=admin_user.id,
        )
        db.session.commit()

        session.permanent = True
        session["user_id"] = admin_user.id
        session["firm_id"] = firm.id
        flash(f"Welcome to CA Bridge, {admin_user.name}! Your 14-day trial is active.", "success")
        return redirect(url_for("dashboard"))

    return render_template("signup.html", form_data={})


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.current_user:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = User.query.filter_by(email=email).first()
        if user is None or not user.check_password(password):
            flash("Invalid email or password.", "error")
            return render_template("login.html", email=email)

        if not user.is_active:
            flash("Your login has been deactivated by your firm admin.", "error")
            return render_template("login.html", email=email)

        session.clear()
        session.permanent = True
        session["user_id"] = user.id
        session["firm_id"] = user.firm_id
        log_activity(f"{user.name} logged in", firm_id=user.firm_id, user_id=user.id)
        db.session.commit()

        flash(f"Logged in as {user.name}.", "success")
        return redirect(url_for("dashboard"))

    return render_template("login.html", email="")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    firm_id = g.current_user.firm_id
    run_30_day_auto_purge(firm_id)

    active_tab = request.args.get("tab", "active")
    selected_filter = request.args.get("filter", "month_all")
    search_query = request.args.get("q", "").strip()

    now = utc_now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    restore_cutoff = now - timedelta(days=29)
    alert_cutoff = now - timedelta(days=25)

    base_active_query = Client.query.filter_by(firm_id=firm_id, deleted_at=None)

    # Summary stats computed strictly within firm_id.
    total_active_count = base_active_query.count()
    in_progress_count = base_active_query.filter_by(status="In Progress").count()
    needs_review_count = base_active_query.filter_by(status="Needs Review").count()
    completed_count = base_active_query.filter_by(status="Completed").count()

    clients_query = base_active_query
    if selected_filter == "month_pending":
        clients_query = clients_query.filter(
            Client.created_at >= month_start,
            Client.status != "Completed",
        )
    elif selected_filter == "month_all":
        clients_query = clients_query.filter(Client.created_at >= month_start)
    elif selected_filter == "all_pending":
        clients_query = clients_query.filter(Client.status != "Completed")
    # 'all' shows all non-deleted clients across all months.

    if search_query:
        like_pattern = f"%{search_query}%"
        clients_query = clients_query.filter(
            db.or_(
                Client.name.ilike(like_pattern),
                Client.gstin.ilike(like_pattern),
                Client.pan.ilike(like_pattern),
            )
        )

    active_clients = clients_query.order_by(Client.created_at.desc()).all()

    deleted_clients = (
        Client.query.filter(
            Client.firm_id == firm_id,
            Client.deleted_at.isnot(None),
            Client.deleted_at >= restore_cutoff,
        )
        .order_by(Client.deleted_at.desc())
        .all()
    )

    expiring_docs = Document.query.filter(
        Document.firm_id == firm_id,
        Document.created_at <= alert_cutoff,
    ).all()
    expiring_client_ids = {d.client_id for d in expiring_docs}

    recent_activities = (
        ActivityLog.query.filter_by(firm_id=firm_id)
        .order_by(ActivityLog.created_at.desc())
        .limit(15)
        .all()
    )

    return render_template(
        "dashboard.html",
        active_tab=active_tab,
        selected_filter=selected_filter,
        search_query=search_query,
        current_month_label=now.strftime("%B %Y"),
        active_clients=active_clients,
        deleted_clients=deleted_clients,
        recent_activities=recent_activities,
        expiring_docs_count=len(expiring_docs),
        expiring_client_ids=expiring_client_ids,
        stats={
            "total_active": total_active_count,
            "in_progress": in_progress_count,
            "needs_review": needs_review_count,
            "completed": completed_count,
            "deleted": len(deleted_clients),
        },
    )


@app.route("/clients/add", methods=["POST"])
@login_required
def add_client():
    name = request.form.get("name", "").strip()
    gstin = request.form.get("gstin", "").strip().upper()
    pan = request.form.get("pan", "").strip().upper()
    status = request.form.get("status", "In Progress").strip()

    if not name:
        flash("Client name is required.", "error")
        return redirect(url_for("dashboard"))

    if status not in CLIENT_STATUSES:
        status = "In Progress"

    client = Client(
        firm_id=g.current_user.firm_id,
        name=name,
        gstin=gstin,
        pan=pan,
        status=status,
    )
    db.session.add(client)
    log_activity(f"{g.current_user.name} added client {client.name}")
    db.session.commit()

    flash(f"Client '{client.name}' added.", "success")
    return redirect(url_for("dashboard"))


@app.route("/clients/<int:client_id>/status", methods=["POST"])
@login_required
def update_client_status(client_id):
    client = Client.query.filter_by(
        id=client_id,
        firm_id=g.current_user.firm_id,
        deleted_at=None,
    ).first_or_404()

    new_status = (
        request.json.get("status")
        if request.is_json
        else request.form.get("status", "")
    )
    new_status = (new_status or "").strip()
    source = (
        request.json.get("source", "")
        if request.is_json
        else request.form.get("source", "")
    )

    if new_status not in CLIENT_STATUSES:
        if request.is_json:
            return jsonify({"ok": False, "error": "Invalid client status"}), 400
        flash("Invalid client status selected.", "error")
        if source == "workspace":
            return redirect(url_for("client_detail", client_id=client.id, nolog=1))
        return redirect(url_for("dashboard"))

    old_status = client.status
    if old_status != new_status:
        client.status = new_status
        if source == "workspace":
            log_work_on_client(client)
        db.session.commit()

    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": True, "status": client.status, "client_id": client.id})

    flash(f"Updated '{client.name}' status to {new_status}.", "success")
    if source == "workspace":
        return redirect(url_for("client_detail", client_id=client.id, nolog=1))
    return redirect(url_for("dashboard", filter=request.form.get("filter", "month_all")))


@app.route("/clients/<int:client_id>/delete", methods=["POST"])
@login_required
def soft_delete_client(client_id):
    client = Client.query.filter_by(
        id=client_id,
        firm_id=g.current_user.firm_id,
        deleted_at=None,
    ).first_or_404()

    client.deleted_at = utc_now()
    log_activity(f"{g.current_user.name} deleted client {client.name}")
    db.session.commit()

    flash(f"Client '{client.name}' moved to Recently Deleted (recoverable for 29 days).", "success")
    return redirect(url_for("dashboard"))


@app.route("/clients/<int:client_id>/restore", methods=["POST"])
@login_required
def restore_client(client_id):
    client = Client.query.filter(
        Client.id == client_id,
        Client.firm_id == g.current_user.firm_id,
        Client.deleted_at.isnot(None),
    ).first_or_404()

    restore_cutoff = utc_now() - timedelta(days=29)
    if client.deleted_at < restore_cutoff:
        flash("This client exceeded the 29-day restore window and cannot be restored.", "error")
        return redirect(url_for("dashboard", tab="deleted"))

    client.deleted_at = None
    log_activity(f"{g.current_user.name} restored client {client.name}")
    db.session.commit()

    flash(f"Client '{client.name}' has been restored.", "success")
    return redirect(url_for("dashboard", tab="active"))


def _get_client_documents_for_period(firm_id, client_id, selected_month):
    """Return filtered documents and normalized period label for a client."""
    current_month = utc_now().strftime("%Y-%m")
    docs_query = Document.query.filter_by(firm_id=firm_id, client_id=client_id)
    if selected_month != "all":
        if not MONTH_PATTERN.match(selected_month):
            selected_month = current_month
        docs_query = docs_query.filter_by(batch_month=selected_month)
    documents = docs_query.order_by(Document.created_at.desc()).all()
    period_label = "All Months" if selected_month == "all" else selected_month
    return documents, selected_month, period_label


@app.route("/client/<int:client_id>")
@login_required
def client_detail(client_id):
    firm_id = g.current_user.firm_id
    run_30_day_auto_purge(firm_id)

    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    current_month = utc_now().strftime("%Y-%m")
    selected_month = request.args.get("month", current_month).strip()

    if request.args.get("nolog") != "1":
        log_work_on_client(client)
        db.session.commit()

    upload_tags, assignable_categories, _ = get_firm_category_options(firm_id)
    documents, selected_month, period_label = _get_client_documents_for_period(
        firm_id, client.id, selected_month
    )

    active_docs = [d for d in documents if d.status != "Excluded"]
    totals = {
        "count": len(documents),
        "active_count": len(active_docs),
        "taxable": round(sum(float(d.taxable_amount or 0.0) for d in active_docs), 2),
        "tax": round(sum(float(d.tax_amount or 0.0) for d in active_docs), 2),
        "total": round(sum(float(d.total_amount or 0.0) for d in active_docs), 2),
        "flagged": sum(1 for d in documents if d.is_duplicate or d.is_wrong_month or d.needs_review_flag),
        "expiring": sum(1 for d in documents if d.is_expiring_soon),
    }

    reconciliation = build_bank_reconciliation(
        documents, BASE_DIR, client.name, period_label
    )

    active_links = (
        ClientUploadLink.query.filter_by(
            firm_id=firm_id, client_id=client.id, is_active=True
        )
        .order_by(ClientUploadLink.created_at.desc())
        .all()
    )

    month_rows = (
        db.session.query(Document.batch_month)
        .filter_by(firm_id=firm_id, client_id=client.id)
        .distinct()
        .all()
    )
    available_months = sorted(
        {current_month} | {row[0] for row in month_rows},
        reverse=True,
    )

    return render_template(
        "client_detail.html",
        client=client,
        documents=documents,
        totals=totals,
        reconciliation=reconciliation,
        active_links=active_links,
        current_month=current_month,
        selected_month=selected_month,
        period_label=period_label,
        available_months=available_months,
        upload_tags=upload_tags,
        assignable_categories=assignable_categories,
    )


@app.route("/client/<int:client_id>/upload", methods=["POST"])
@login_required
def upload_client_documents(client_id):
    firm = g.current_user.firm
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm.id,
        deleted_at=None,
    ).first_or_404()

    current_month = utc_now().strftime("%Y-%m")
    batch_month = request.form.get("batch_month", current_month).strip()
    upload_tag = request.form.get("upload_tag", AUTO_DETECT_TAG).strip()
    raw_files = request.files.getlist("files")

    ok, message, _ = process_uploaded_files(
        firm=firm,
        client=client,
        batch_month=batch_month,
        upload_tag=upload_tag,
        raw_files=raw_files,
        uploader_user_id=g.current_user.id,
    )
    if not ok:
        flash(message, "error")
        redirect_month = batch_month if MONTH_PATTERN.match(batch_month) else current_month
        return redirect(url_for("client_detail", client_id=client.id, month=redirect_month, nolog=1))

    log_work_on_client(client)
    db.session.commit()

    flash(message, "success")
    return redirect(url_for("client_detail", client_id=client.id, month=batch_month, nolog=1))


@app.route("/client/<int:client_id>/crosscheck", methods=["POST"])
@login_required
def run_client_crosscheck(client_id):
    client = Client.query.filter_by(
        id=client_id,
        firm_id=g.current_user.firm_id,
        deleted_at=None,
    ).first_or_404()
    selected_month = request.form.get("month", utc_now().strftime("%Y-%m")).strip()

    recompute_client_guardrails(client.id, g.current_user.firm_id)
    log_work_on_client(client)
    db.session.commit()

    flash("Bank cross-check and guardrails refreshed.", "success")
    return redirect(
        url_for("client_detail", client_id=client.id, month=selected_month, nolog=1) + "#bank-crosscheck"
    )


@app.route("/client/<int:client_id>/re-extract", methods=["POST"])
@login_required
def reextract_client_documents(client_id):
    firm_id = g.current_user.firm_id
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    current_month = utc_now().strftime("%Y-%m")
    selected_month = request.form.get("month", current_month).strip()
    documents, selected_month, _ = _get_client_documents_for_period(
        firm_id, client.id, selected_month
    )
    _, _, custom_names = get_firm_category_options(firm_id)

    processed = 0
    for doc in documents:
        with materialize_temp_file(doc.stored_path, doc.original_filename, BASE_DIR) as abs_path:
            if not abs_path or not os.path.isfile(abs_path):
                continue
            extracted_text = extract_text_from_file(abs_path, doc.original_filename)
            fields = extract_accounting_fields(
                doc.original_filename, extracted_text, abs_path=abs_path
            )
            effective_tag = doc.upload_tag if doc.upload_tag == AUTO_DETECT_TAG else doc.assigned_category
            doc.assigned_category = _resolve_category_and_log_extraction(
                doc.original_filename,
                effective_tag,
                extracted_text,
                custom_names,
                fields,
                source_label="re-extract",
            )
            doc.doc_date = fields["doc_date"]
            doc.doc_number = fields["doc_number"]
            doc.party_name = fields["party_name"]
            doc.taxable_amount = fields["taxable_amount"]
            doc.tax_amount = fields["tax_amount"]
            doc.total_amount = fields["total_amount"]
            processed += 1

    db.session.flush()
    recompute_client_guardrails(client.id, firm_id)
    log_work_on_client(client)
    db.session.commit()

    flash(
        f"Re-extracted {processed} document(s) and refreshed guardrails & Bank Cross-Check.",
        "success",
    )
    return redirect(url_for("client_detail", client_id=client.id, month=selected_month, nolog=1))


@app.route("/client/<int:client_id>/export/<export_type>")
@login_required
def export_client_data(client_id, export_type):
    firm = g.current_user.firm
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm.id,
        deleted_at=None,
    ).first_or_404()

    current_month = utc_now().strftime("%Y-%m")
    selected_month = request.args.get("month", current_month).strip()
    documents, selected_month, period_label = _get_client_documents_for_period(
        firm.id, client.id, selected_month
    )
    _, _, custom_names = get_firm_category_options(firm.id)
    reconciliation = build_bank_reconciliation(
        documents, BASE_DIR, client.name, period_label
    )

    slug = safe_slug(client.name)
    period_slug = safe_slug(period_label)

    if export_type == "excel":
        payload = generate_excel_bytes(
            firm, client, period_label, documents, custom_names, reconciliation
        )
        filename = f"{slug}_{period_slug}.xlsx"
        mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif export_type == "csv":
        payload = generate_tally_csv_bytes(client, documents)
        filename = f"{slug}_{period_slug}_tally_zoho.csv"
        mimetype = "text/csv"
    elif export_type == "report":
        payload = generate_summary_report_bytes(
            firm, client, period_label, documents, custom_names, reconciliation
        )
        filename = f"{slug}_{period_slug}_summary.txt"
        mimetype = "text/plain"
    elif export_type == "zip":
        payload = generate_zip_bundle_bytes(
            firm, client, period_label, documents, custom_names, reconciliation, BASE_DIR
        )
        filename = f"{slug}_{period_slug}_bundle.zip"
        mimetype = "application/zip"
    else:
        flash("Unknown export format requested.", "error")
        return redirect(url_for("client_detail", client_id=client.id, month=selected_month, nolog=1))

    log_work_on_client(client)
    db.session.commit()

    return send_file(
        io.BytesIO(payload),
        as_attachment=True,
        download_name=filename,
        mimetype=mimetype,
    )


@app.route("/client/<int:client_id>/upload-link/create", methods=["POST"])
@login_required
def create_upload_link(client_id):
    firm_id = g.current_user.firm_id
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    current_month = utc_now().strftime("%Y-%m")
    batch_month = request.form.get("batch_month", current_month).strip()
    if not MONTH_PATTERN.match(batch_month):
        batch_month = current_month

    upload_tags, _, _ = get_firm_category_options(firm_id)
    default_tag = request.form.get("default_tag", AUTO_DETECT_TAG).strip()
    if default_tag not in upload_tags:
        default_tag = AUTO_DETECT_TAG

    link = ClientUploadLink(
        firm_id=firm_id,
        client_id=client.id,
        created_by=g.current_user.id,
        token=secrets.token_urlsafe(24),
        batch_month=batch_month,
        default_tag=default_tag,
        is_active=True,
    )
    db.session.add(link)
    log_work_on_client(client)
    db.session.commit()

    flash("Client upload link generated.", "success")
    return redirect(
        url_for("client_detail", client_id=client.id, month=batch_month, nolog=1) + "#upload-links"
    )


@app.route("/client/<int:client_id>/upload-link/<int:link_id>/revoke", methods=["POST"])
@login_required
def revoke_upload_link(client_id, link_id):
    firm_id = g.current_user.firm_id
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    link = ClientUploadLink.query.filter_by(
        id=link_id,
        client_id=client.id,
        firm_id=firm_id,
    ).first_or_404()

    link.is_active = False
    log_work_on_client(client)
    db.session.commit()

    flash("Client upload link revoked.", "success")
    return redirect(
        url_for(
            "client_detail",
            client_id=client.id,
            month=request.form.get("month", link.batch_month),
            nolog=1,
        )
        + "#upload-links"
    )


@app.route("/upload-link/<token>", methods=["GET", "POST"])
def public_upload_link(token):
    link = ClientUploadLink.query.filter_by(token=token, is_active=True).first_or_404()
    client = Client.query.filter_by(
        id=link.client_id,
        firm_id=link.firm_id,
        deleted_at=None,
    ).first_or_404()
    firm = Firm.query.get_or_404(link.firm_id)

    upload_tags, _, _ = get_firm_category_options(firm.id)

    if request.method == "POST":
        upload_tag = request.form.get("upload_tag", link.default_tag).strip()
        if upload_tag not in upload_tags:
            upload_tag = link.default_tag
        raw_files = request.files.getlist("files")

        ok, message, _ = process_uploaded_files(
            firm=firm,
            client=client,
            batch_month=link.batch_month,
            upload_tag=upload_tag,
            raw_files=raw_files,
            uploader_user_id=link.created_by,
        )
        if not ok:
            flash(message, "error")
            return render_template(
                "public_upload.html",
                link=link,
                client=client,
                firm=firm,
                upload_tags=upload_tags,
                uploaded_ok=False,
            )

        log_activity(
            f"{client.name} / link",
            firm_id=firm.id,
            user_id=link.created_by,
        )
        db.session.commit()
        flash(message, "success")
        return render_template(
            "public_upload.html",
            link=link,
            client=client,
            firm=firm,
            upload_tags=upload_tags,
            uploaded_ok=True,
        )

    return render_template(
        "public_upload.html",
        link=link,
        client=client,
        firm=firm,
        upload_tags=upload_tags,
        uploaded_ok=False,
    )


def _parse_amount(raw_val):
    """Parse non-negative float from form/JSON input, defaulting to 0.0."""
    try:
        return max(0.0, round(float(raw_val or 0), 2))
    except (TypeError, ValueError):
        return 0.0


@app.route("/client/<int:client_id>/doc/<int:doc_id>/view")
@login_required
def view_document(client_id, doc_id):
    """Stream an uploaded document inline for preview or as attachment when ?download=1."""
    firm_id = g.current_user.firm_id
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    doc = Document.query.filter_by(
        id=doc_id,
        client_id=client.id,
        firm_id=firm_id,
    ).first_or_404()

    raw_bytes = read_file_bytes(doc.stored_path, BASE_DIR)
    if raw_bytes is None:
        app.logger.warning(
            "Stored file missing for doc_id=%s client_id=%s firm_id=%s key=%s",
            doc.id,
            client.id,
            firm_id,
            doc.stored_path,
        )
        wants_json = (
            request.is_json
            or request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or (
                request.accept_mimetypes.accept_json
                and not request.accept_mimetypes.accept_html
            )
        )
        if wants_json:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": f"File '{doc.original_filename}' could not be found in storage.",
                    }
                ),
                404,
            )
        flash(
            f"File '{doc.original_filename}' is missing or has already been deleted from storage.",
            "error",
        )
        return redirect(
            url_for(
                "client_detail",
                client_id=client.id,
                month=request.args.get("month", doc.batch_month),
                nolog=1,
            )
        )

    is_download = request.args.get("download", "").strip().lower() in {"1", "true", "yes"}
    mime_type = mimetypes.guess_type(doc.original_filename)[0] or "application/octet-stream"
    response = send_file(
        io.BytesIO(raw_bytes),
        mimetype=mime_type,
        as_attachment=is_download,
        download_name=doc.original_filename,
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/client/<int:client_id>/documents/<int:doc_id>/update", methods=["POST"])
@login_required
def update_document_row(client_id, doc_id):
    firm_id = g.current_user.firm_id
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    doc = Document.query.filter_by(
        id=doc_id,
        client_id=client.id,
        firm_id=firm_id,
    ).first_or_404()

    _, assignable_categories, _ = get_firm_category_options(firm_id)
    data = request.json if request.is_json else request.form

    new_category = (data.get("assigned_category") or doc.assigned_category).strip()
    if new_category not in assignable_categories:
        flash("Invalid category selected.", "error")
        return redirect(url_for("client_detail", client_id=client.id, month=doc.batch_month, nolog=1))

    new_status = (data.get("status") or doc.status).strip()
    if new_status not in DOCUMENT_STATUSES:
        flash("Invalid document status selected.", "error")
        return redirect(url_for("client_detail", client_id=client.id, month=doc.batch_month, nolog=1))

    doc.doc_date = (data.get("doc_date") or "").strip()[:20]
    doc.doc_number = (data.get("doc_number") or "").strip()[:100]
    doc.party_name = (data.get("party_name") or "").strip()[:150]
    doc.taxable_amount = _parse_amount(data.get("taxable_amount"))
    doc.tax_amount = _parse_amount(data.get("tax_amount"))
    doc.total_amount = _parse_amount(data.get("total_amount"))
    doc.assigned_category = new_category
    doc.status = new_status

    recompute_client_guardrails(client.id, firm_id)
    log_work_on_client(client)
    db.session.commit()

    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({
            "ok": True,
            "doc_id": doc.id,
            "is_duplicate": doc.is_duplicate,
            "is_wrong_month": doc.is_wrong_month,
            "needs_review_flag": doc.needs_review_flag,
            "flag_reason": doc.flag_reason,
        })

    flash(f"Saved changes for '{doc.original_filename}'.", "success")
    return redirect(
        url_for(
            "client_detail",
            client_id=client.id,
            month=request.form.get("month", doc.batch_month),
            nolog=1,
        )
    )


@app.route("/client/<int:client_id>/documents/<int:doc_id>/category", methods=["POST"])
@login_required
def update_document_category(client_id, doc_id):
    firm_id = g.current_user.firm_id
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    doc = Document.query.filter_by(
        id=doc_id,
        client_id=client.id,
        firm_id=firm_id,
    ).first_or_404()

    _, assignable_categories, _ = get_firm_category_options(firm_id)
    new_category = (
        request.json.get("assigned_category")
        if request.is_json
        else request.form.get("assigned_category", "")
    )
    new_category = (new_category or "").strip()

    if new_category not in assignable_categories:
        if request.is_json:
            return jsonify({"ok": False, "error": "Invalid category"}), 400
        flash("Invalid category selected.", "error")
        return redirect(url_for("client_detail", client_id=client.id, month=doc.batch_month, nolog=1))

    if doc.assigned_category != new_category:
        doc.assigned_category = new_category
        recompute_client_guardrails(client.id, firm_id)
        log_work_on_client(client)
        db.session.commit()

    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": True, "assigned_category": doc.assigned_category, "doc_id": doc.id})

    flash(f"Category updated to '{new_category}'.", "success")
    return redirect(
        url_for(
            "client_detail",
            client_id=client.id,
            month=request.form.get("month", doc.batch_month),
            nolog=1,
        )
    )


@app.route("/client/<int:client_id>/documents/<int:doc_id>/status", methods=["POST"])
@login_required
def update_document_status(client_id, doc_id):
    firm_id = g.current_user.firm_id
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm_id,
        deleted_at=None,
    ).first_or_404()

    doc = Document.query.filter_by(
        id=doc_id,
        client_id=client.id,
        firm_id=firm_id,
    ).first_or_404()

    new_status = (
        request.json.get("status")
        if request.is_json
        else request.form.get("status", "")
    )
    new_status = (new_status or "").strip()

    if new_status not in DOCUMENT_STATUSES:
        if request.is_json:
            return jsonify({"ok": False, "error": "Invalid document status"}), 400
        flash("Invalid document status selected.", "error")
        return redirect(url_for("client_detail", client_id=client.id, month=doc.batch_month, nolog=1))

    if doc.status != new_status:
        doc.status = new_status
        recompute_client_guardrails(client.id, firm_id)
        log_work_on_client(client)
        db.session.commit()

    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": True, "status": doc.status, "doc_id": doc.id})

    flash(f"Updated '{doc.original_filename}' status to {new_status}.", "success")
    return redirect(
        url_for(
            "client_detail",
            client_id=client.id,
            month=request.form.get("month", doc.batch_month),
            nolog=1,
        )
    )


def _remove_document_and_file(doc, firm):
    """Remove a document's stored file from disk or S3/R2, delete DB row, and adjust pages_used."""
    delete_stored_file(doc.stored_path, BASE_DIR)
    firm.pages_used = max(0, firm.pages_used - int(doc.page_count or 1))
    db.session.delete(doc)


@app.route("/client/<int:client_id>/documents/<int:doc_id>/delete", methods=["POST"])
@login_required
def delete_document(client_id, doc_id):
    firm = g.current_user.firm
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm.id,
        deleted_at=None,
    ).first_or_404()

    doc = Document.query.filter_by(
        id=doc_id,
        client_id=client.id,
        firm_id=firm.id,
    ).first_or_404()

    filename = doc.original_filename
    batch_month = request.form.get("month", doc.batch_month)
    _remove_document_and_file(doc, firm)
    db.session.flush()
    recompute_client_guardrails(client.id, firm.id)
    log_work_on_client(client)
    db.session.commit()

    flash(f"Deleted '{filename}'.", "success")
    return redirect(url_for("client_detail", client_id=client.id, month=batch_month, nolog=1))


@app.route("/client/<int:client_id>/documents/bulk-delete", methods=["POST"])
@login_required
def bulk_delete_documents(client_id):
    firm = g.current_user.firm
    client = Client.query.filter_by(
        id=client_id,
        firm_id=firm.id,
        deleted_at=None,
    ).first_or_404()

    batch_month = request.form.get("month", utc_now().strftime("%Y-%m")).strip()
    raw_ids = request.form.getlist("doc_ids")
    selected_ids = []
    for raw in raw_ids:
        try:
            selected_ids.append(int(raw))
        except (TypeError, ValueError):
            continue

    if not selected_ids:
        flash("Please select at least one file to delete.", "warning")
        return redirect(url_for("client_detail", client_id=client.id, month=batch_month, nolog=1))

    docs_to_delete = Document.query.filter(
        Document.firm_id == firm.id,
        Document.client_id == client.id,
        Document.id.in_(selected_ids),
    ).all()

    if not docs_to_delete:
        flash("No matching files found to delete.", "warning")
        return redirect(url_for("client_detail", client_id=client.id, month=batch_month, nolog=1))

    for doc in docs_to_delete:
        _remove_document_and_file(doc, firm)

    db.session.flush()
    recompute_client_guardrails(client.id, firm.id)
    log_work_on_client(client)
    db.session.commit()

    flash(f"Deleted {len(docs_to_delete)} selected file(s).", "success")
    return redirect(url_for("client_detail", client_id=client.id, month=batch_month, nolog=1))


@app.route("/team")
@login_required
def team():
    firm_id = g.current_user.firm_id
    members = (
        User.query.filter_by(firm_id=firm_id)
        .order_by(User.role.asc(), User.created_at.asc())
        .all()
    )
    active_login_count = get_active_login_count(firm_id)
    return render_template(
        "team.html",
        members=members,
        active_login_count=active_login_count,
    )


@app.route("/team/add", methods=["POST"])
@login_required
@admin_required
def add_staff():
    firm = g.current_user.firm
    active_login_count = get_active_login_count(firm.id)

    if active_login_count >= firm.max_logins:
        flash(
            f"Seat limit reached ({active_login_count}/{firm.max_logins} active logins). "
            "Switch to a higher plan tier or deactivate an existing login first.",
            "error",
        )
        return redirect(url_for("team"))

    name = request.form.get("name", "").strip()
    mobile = request.form.get("mobile", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if not all([name, mobile, email, password]):
        flash("All fields are required to add a staff member.", "error")
        return redirect(url_for("team"))

    pw_ok, pw_error = validate_password_strength(password)
    if not pw_ok:
        flash(pw_error, "error")
        return redirect(url_for("team"))

    if User.query.filter_by(email=email).first():
        flash("A user with that email already exists.", "error")
        return redirect(url_for("team"))

    staff = User(
        firm_id=firm.id,
        name=name,
        mobile=mobile,
        email=email,
        role="staff",
        is_active=True,
    )
    staff.set_password(password)
    db.session.add(staff)
    db.session.commit()

    flash(f"Staff login created for {staff.name}.", "success")
    return redirect(url_for("team"))


@app.route("/team/<int:user_id>/toggle", methods=["POST"])
@login_required
@admin_required
def toggle_staff_status(user_id):
    firm = g.current_user.firm
    member = User.query.filter_by(id=user_id, firm_id=firm.id).first_or_404()

    if member.id == g.current_user.id:
        flash("You cannot deactivate your own admin account.", "error")
        return redirect(url_for("team"))

    if not member.is_active:
        active_login_count = get_active_login_count(firm.id)
        if active_login_count >= firm.max_logins:
            flash(
                f"Cannot activate {member.name}: seat limit reached "
                f"({active_login_count}/{firm.max_logins}).",
                "error",
            )
            return redirect(url_for("team"))

    member.is_active = not member.is_active
    action_word = "activated" if member.is_active else "deactivated"
    db.session.commit()

    flash(f"Login for {member.name} has been {action_word}.", "success")
    return redirect(url_for("team"))


@app.route("/team/plan", methods=["POST"])
@login_required
@admin_required
def switch_plan_tier():
    firm = g.current_user.firm
    new_tier = request.form.get("plan_tier", "").strip().lower()

    if new_tier not in PLAN_TIERS:
        flash("Invalid plan tier selected.", "error")
        return redirect(url_for("team"))

    target_max_logins = PLAN_TIERS[new_tier]["max_logins"]
    active_login_count = get_active_login_count(firm.id)
    if active_login_count > target_max_logins:
        flash(
            f"Cannot switch to {PLAN_TIERS[new_tier]['label']} ({target_max_logins} max logins) "
            f"while {active_login_count} logins are active. Deactivate extra logins first.",
            "error",
        )
        return redirect(url_for("team"))

    firm.apply_plan_tier(new_tier)
    db.session.commit()

    flash(
        f"Plan switched to {firm.plan_label} "
        f"({firm.max_logins} logins, {firm.page_quota:,} pages).",
        "success",
    )
    return redirect(url_for("team"))


@app.route("/settings")
@login_required
def settings():
    firm_id = g.current_user.firm_id
    default_categories = (
        Category.query.filter_by(firm_id=None, is_default=True)
        .order_by(Category.id.asc())
        .all()
    )
    custom_categories = (
        Category.query.filter_by(firm_id=firm_id, is_default=False)
        .order_by(Category.name.asc())
        .all()
    )
    return render_template(
        "settings.html",
        default_categories=default_categories,
        custom_categories=custom_categories,
    )


@app.route("/settings/categories/add", methods=["POST"])
@login_required
def add_category():
    firm_id = g.current_user.firm_id
    name = request.form.get("name", "").strip()

    if not name:
        flash("Category name cannot be empty.", "error")
        return redirect(url_for("settings"))

    existing = Category.query.filter(
        db.or_(
            db.and_(Category.firm_id.is_(None), Category.is_default.is_(True)),
            Category.firm_id == firm_id,
        )
    ).all()

    if any(cat.name.lower() == name.lower() for cat in existing):
        flash(f"Category '{name}' already exists.", "error")
        return redirect(url_for("settings"))

    category = Category(firm_id=firm_id, name=name, is_default=False)
    db.session.add(category)
    db.session.commit()

    flash(f"Custom category '{name}' added.", "success")
    return redirect(url_for("settings"))


@app.route("/settings/categories/<int:category_id>/delete", methods=["POST"])
@login_required
def delete_category(category_id):
    category = Category.query.filter_by(
        id=category_id,
        firm_id=g.current_user.firm_id,
        is_default=False,
    ).first_or_404()

    category_name = category.name
    db.session.delete(category)
    db.session.commit()

    flash(f"Custom category '{category_name}' deleted.", "success")
    return redirect(url_for("settings"))


@app.route("/settings/account/delete", methods=["POST"])
@login_required
def delete_account():
    user = g.current_user
    firm = user.firm
    current_password = request.form.get("current_password", "")

    if user.is_admin:
        confirm_text = request.form.get("confirm_text", "").strip()
        if confirm_text != "DELETE":
            flash('Please type "DELETE" in all caps to confirm permanent firm deletion.', "error")
            return redirect(url_for("settings"))

    if not current_password or not user.check_password(current_password):
        flash("Current password is incorrect.", "error")
        return redirect(url_for("settings"))

    if user.is_admin:
        firm_id = firm.id
        firm_name = firm.firm_name

        firm_docs = Document.query.filter_by(firm_id=firm_id).all()
        for doc in firm_docs:
            delete_stored_file(doc.stored_path, BASE_DIR)
        delete_firm_storage(firm_id, UPLOADS_ROOT)

        ActivityLog.query.filter_by(firm_id=firm_id).delete(synchronize_session=False)
        ClientUploadLink.query.filter_by(firm_id=firm_id).delete(synchronize_session=False)
        Document.query.filter_by(firm_id=firm_id).delete(synchronize_session=False)
        Client.query.filter_by(firm_id=firm_id).delete(synchronize_session=False)
        Category.query.filter_by(firm_id=firm_id).delete(synchronize_session=False)
        User.query.filter_by(firm_id=firm_id).delete(synchronize_session=False)
        Firm.query.filter_by(id=firm_id).delete(synchronize_session=False)
        db.session.commit()

        session.clear()
        flash(
            f"Firm '{firm_name}' and all associated accounts, clients, and files have been permanently deleted.",
            "success",
        )
        return redirect(url_for("signup"))

    # Staff member: reassign audit/document/link ownership to the firm admin before deleting user.
    admin_user = (
        User.query.filter_by(firm_id=firm.id, role="admin")
        .filter(User.id != user.id)
        .order_by(User.id.asc())
        .first()
    )
    if admin_user:
        Document.query.filter_by(firm_id=firm.id, uploaded_by=user.id).update(
            {"uploaded_by": admin_user.id}, synchronize_session=False
        )
        ClientUploadLink.query.filter_by(firm_id=firm.id, created_by=user.id).update(
            {"created_by": admin_user.id}, synchronize_session=False
        )
        ActivityLog.query.filter_by(firm_id=firm.id, user_id=user.id).update(
            {"user_id": admin_user.id}, synchronize_session=False
        )
    else:
        ActivityLog.query.filter_by(firm_id=firm.id, user_id=user.id).delete(synchronize_session=False)
        ClientUploadLink.query.filter_by(firm_id=firm.id, created_by=user.id).delete(synchronize_session=False)

    db.session.delete(user)
    db.session.commit()

    session.clear()
    flash("Your account has been permanently deleted.", "success")
    return redirect(url_for("login"))


init_db()

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
