from datetime import datetime, timedelta, timezone
import math
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()

# Plan definitions mapped by tier key for consistent quota & seat enforcement.
PLAN_TIERS = {
    "trial": {"label": "Trial", "max_logins": 2, "page_quota": 150},
    "basic": {"label": "Basic", "max_logins": 2, "page_quota": 1000},
    "growth": {"label": "Growth", "max_logins": 5, "page_quota": 4000},
    "scale": {"label": "Scale", "max_logins": 10, "page_quota": 12000},
}

CLIENT_STATUSES = ("In Progress", "Needs Review", "Completed")
DOCUMENT_STATUSES = ("Pending Review", "Verified", "Excluded")
AUTO_DETECT_TAG = "Auto-Detect (Mixed Batch)"

DEFAULT_CATEGORIES = (
    "Sales Invoices",
    "Purchase Bills",
    "Bank Statements",
)


def utc_now():
    """Return naive UTC datetime for consistent SQLite timestamp storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Firm(db.Model):
    __tablename__ = "firms"

    id = db.Column(db.Integer, primary_key=True)
    firm_name = db.Column(db.String(150), nullable=False)
    address = db.Column(db.Text, nullable=False)
    plan_tier = db.Column(db.String(20), nullable=False, default="trial")
    max_logins = db.Column(db.Integer, nullable=False, default=2)
    page_quota = db.Column(db.Integer, nullable=False, default=150)
    pages_used = db.Column(db.Integer, nullable=False, default=0)
    trial_ends_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: utc_now() + timedelta(days=14),
    )
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    users = db.relationship("User", backref="firm", lazy=True, cascade="all, delete-orphan")
    clients = db.relationship("Client", backref="firm", lazy=True, cascade="all, delete-orphan")
    categories = db.relationship("Category", backref="firm", lazy=True, cascade="all, delete-orphan")
    activities = db.relationship("ActivityLog", backref="firm", lazy=True, cascade="all, delete-orphan")

    @property
    def trial_days_remaining(self):
        """Return whole days remaining in the 14-day trial, clamped to 0."""
        if not self.trial_ends_at:
            return 0
        remaining_seconds = (self.trial_ends_at - utc_now()).total_seconds()
        return max(0, math.ceil(remaining_seconds / 86400))

    @property
    def quota_percent(self):
        """Return percentage of monthly/plan page quota consumed."""
        if self.page_quota <= 0:
            return 0
        return min(100, round((self.pages_used / self.page_quota) * 100))

    @property
    def plan_label(self):
        return PLAN_TIERS.get(self.plan_tier, {}).get("label", self.plan_tier.title())

    def apply_plan_tier(self, tier_key):
        """Update plan tier, seat limit, and page quota from PLAN_TIERS."""
        config = PLAN_TIERS.get(tier_key)
        if not config:
            raise ValueError(f"Unknown plan tier: {tier_key}")
        self.plan_tier = tier_key
        self.max_logins = config["max_logins"]
        self.page_quota = config["page_quota"]


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    firm_id = db.Column(db.Integer, db.ForeignKey("firms.id"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    mobile = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="staff")  # 'admin' or 'staff'
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    activities = db.relationship("ActivityLog", backref="user", lazy=True)

    def set_password(self, raw_password):
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password):
        return check_password_hash(self.password_hash, raw_password)

    @property
    def is_admin(self):
        return self.role == "admin"


class Client(db.Model):
    __tablename__ = "clients"

    id = db.Column(db.Integer, primary_key=True)
    firm_id = db.Column(db.Integer, db.ForeignKey("firms.id"), nullable=False, index=True)
    name = db.Column(db.String(150), nullable=False)
    gstin = db.Column(db.String(20), nullable=True, default="")
    pan = db.Column(db.String(20), nullable=True, default="")
    status = db.Column(db.String(30), nullable=False, default="In Progress")
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    documents = db.relationship("Document", backref="client", lazy=True, cascade="all, delete-orphan")
    upload_links = db.relationship("ClientUploadLink", backref="client", lazy=True, cascade="all, delete-orphan")

    @property
    def days_left_to_restore(self):
        """Return remaining days within the 29-day soft-delete restore window."""
        if not self.deleted_at:
            return None
        elapsed_days = (utc_now() - self.deleted_at).days
        return max(0, 29 - elapsed_days)


class Document(db.Model):
    __tablename__ = "documents"

    id = db.Column(db.Integer, primary_key=True)
    firm_id = db.Column(db.Integer, db.ForeignKey("firms.id"), nullable=False, index=True)
    client_id = db.Column(db.Integer, db.ForeignKey("clients.id"), nullable=False, index=True)
    batch_month = db.Column(db.String(7), nullable=False, index=True)  # e.g. "2026-12"
    original_filename = db.Column(db.String(255), nullable=False)
    stored_path = db.Column(db.String(500), nullable=False)
    upload_tag = db.Column(db.String(100), nullable=False)
    assigned_category = db.Column(db.String(100), nullable=False, default="Needs Review")
    page_count = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(db.String(30), nullable=False, default="Pending Review")
    uploaded_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    # Phase 2 extracted fields and guardrail flags
    doc_date = db.Column(db.String(20), nullable=True, default="")
    doc_number = db.Column(db.String(100), nullable=True, default="")
    party_name = db.Column(db.String(150), nullable=True, default="")
    taxable_amount = db.Column(db.Float, nullable=False, default=0.0)
    tax_amount = db.Column(db.Float, nullable=False, default=0.0)
    total_amount = db.Column(db.Float, nullable=False, default=0.0)
    is_duplicate = db.Column(db.Boolean, nullable=False, default=False)
    is_wrong_month = db.Column(db.Boolean, nullable=False, default=False)
    needs_review_flag = db.Column(db.Boolean, nullable=False, default=False)
    flag_reason = db.Column(db.Text, nullable=True, default="")

    uploader = db.relationship("User", foreign_keys=[uploaded_by])

    @property
    def age_days(self):
        return max(0, (utc_now() - self.created_at).days)

    @property
    def is_expiring_soon(self):
        """Return True during the 25-to-29-day download alert window before 30-day purge."""
        return 25 <= self.age_days < 30

    @property
    def days_until_purge(self):
        return max(0, 30 - self.age_days)


class ClientUploadLink(db.Model):
    __tablename__ = "client_upload_links"

    id = db.Column(db.Integer, primary_key=True)
    firm_id = db.Column(db.Integer, db.ForeignKey("firms.id"), nullable=False, index=True)
    client_id = db.Column(db.Integer, db.ForeignKey("clients.id"), nullable=False, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    batch_month = db.Column(db.String(7), nullable=False)
    default_tag = db.Column(db.String(100), nullable=False, default=AUTO_DETECT_TAG)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    creator = db.relationship("User", foreign_keys=[created_by])


class Category(db.Model):
    __tablename__ = "categories"

    id = db.Column(db.Integer, primary_key=True)
    firm_id = db.Column(db.Integer, db.ForeignKey("firms.id"), nullable=True, index=True)
    name = db.Column(db.String(100), nullable=False)
    is_default = db.Column(db.Boolean, nullable=False, default=False)


class ActivityLog(db.Model):
    __tablename__ = "activity_logs"

    id = db.Column(db.Integer, primary_key=True)
    firm_id = db.Column(db.Integer, db.ForeignKey("firms.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    action_text = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)


def ensure_document_columns():
    """Safely add Phase 2 columns to an existing documents table on SQLite or PostgreSQL."""
    inspector = db.inspect(db.engine)
    if not inspector.has_table("documents"):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("documents")}
    bool_default = "0" if db.engine.dialect.name == "sqlite" else "FALSE"
    column_ddl = {
        "doc_date": "VARCHAR(20) DEFAULT ''",
        "doc_number": "VARCHAR(100) DEFAULT ''",
        "party_name": "VARCHAR(150) DEFAULT ''",
        "taxable_amount": "FLOAT NOT NULL DEFAULT 0.0",
        "tax_amount": "FLOAT NOT NULL DEFAULT 0.0",
        "total_amount": "FLOAT NOT NULL DEFAULT 0.0",
        "is_duplicate": f"BOOLEAN NOT NULL DEFAULT {bool_default}",
        "is_wrong_month": f"BOOLEAN NOT NULL DEFAULT {bool_default}",
        "needs_review_flag": f"BOOLEAN NOT NULL DEFAULT {bool_default}",
        "flag_reason": "TEXT DEFAULT ''",
    }
    with db.engine.begin() as conn:
        for col_name, col_type in column_ddl.items():
            if col_name not in existing_cols:
                conn.execute(
                    db.text(f"ALTER TABLE documents ADD COLUMN {col_name} {col_type}")
                )


def seed_default_categories():
    """Ensure the 3 built-in default categories exist with firm_id=None."""
    existing_names = {
        cat.name
        for cat in Category.query.filter_by(firm_id=None, is_default=True).all()
    }
    created = False
    for name in DEFAULT_CATEGORIES:
        if name not in existing_names:
            db.session.add(Category(firm_id=None, name=name, is_default=True))
            created = True
    if created:
        db.session.commit()
