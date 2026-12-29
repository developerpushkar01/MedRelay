import hmac
import math
import os
import secrets
import shutil
from datetime import date, datetime, timedelta
from functools import wraps

from dotenv import load_dotenv
from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from flask_login import (
    LoginManager, UserMixin, current_user, login_required, login_user, logout_user
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, or_
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

app = Flask(__name__, instance_relative_config=True)

data_dir = os.getenv("DATA_DIR", "").strip()
production_mode = (
    os.getenv("APP_ENV", "").strip().lower() == "production"
    or bool(data_dir)
)

os.makedirs(app.instance_path, exist_ok=True)

# Prefer the platform-provided secret. If absent, persist a strong generated
# key in the writable app data directory so Gunicorn can boot safely.
secret_key = os.getenv("SECRET_KEY", "").strip()
if not secret_key:
    secret_dir = data_dir or app.instance_path
    os.makedirs(secret_dir, exist_ok=True)
    secret_path = os.path.join(secret_dir, ".medrelay_secret_key")
    try:
        with open(secret_path, "r", encoding="utf-8") as secret_file:
            secret_key = secret_file.read().strip()
    except FileNotFoundError:
        generated_key = secrets.token_urlsafe(48)
        try:
            fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as secret_file:
                secret_file.write(generated_key)
            secret_key = generated_key
        except FileExistsError:
            with open(secret_path, "r", encoding="utf-8") as secret_file:
                secret_key = secret_file.read().strip()
    if not secret_key:
        raise RuntimeError(
            "MedRelay could not load or create a persistent session secret. "
            "Set SECRET_KEY in the deployment environment."
        )

app.config["SECRET_KEY"] = secret_key
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = production_mode
app.config["DEMO_MODE"] = os.getenv("DEMO_MODE", "0").strip() == "1"

database_url = os.getenv("DATABASE_URL", "").strip()

if database_url:
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
else:
    database_dir = data_dir or app.instance_path
    os.makedirs(database_dir, exist_ok=True)

    database_path = os.path.join(database_dir, "medrelay.db")
    original_database = os.path.join(app.instance_path, "medrelay.db")

    # Preserve the existing demo database on the first persistent deployment.
    if (
        data_dir
        and not os.path.exists(database_path)
        and os.path.isfile(original_database)
    ):
        shutil.copy2(original_database, database_path)

    app.config["SQLALCHEMY_DATABASE_URI"] = (
        "sqlite:///" + os.path.abspath(database_path)
    )

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message_category = "info"

FACILITY_TYPES = ["Hospital", "Clinic", "Registered Pharmacy"]
URGENCY_LEVELS = ["Routine", "High", "Critical"]
FACILITY_STATUSES = ["Pending", "Approved", "Rejected", "Suspended"]
EXPIRY_THRESHOLD_DAYS = int(os.getenv("EXPIRY_THRESHOLD_DAYS", "90"))


class Facility(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    facility_type = db.Column(db.String(40), nullable=False)
    registration_no = db.Column(db.String(100), nullable=False, unique=True)
    address = db.Column(db.String(250), nullable=False)
    city = db.Column(db.String(100), nullable=False)
    state = db.Column(db.String(100), nullable=False)
    pincode = db.Column(db.String(12), nullable=False)
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)
    status = db.Column(db.String(20), default="Pending", nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    users = db.relationship("User", backref="facility", lazy=True)
    inventory_items = db.relationship("InventoryItem", backref="facility", lazy=True)


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(180), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(30), default="facility_admin", nullable=False)
    facility_id = db.Column(db.Integer, db.ForeignKey("facility.id"))
    is_active_account = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def is_active(self):
        return self.is_active_account

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Medicine(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, index=True)
    generic_name = db.Column(db.String(160), nullable=False, default="")
    strength = db.Column(db.String(80), nullable=False, default="")
    dosage_form = db.Column(db.String(80), nullable=False, default="Tablet")
    unit = db.Column(db.String(40), nullable=False, default="packs")
    medicine_code = db.Column(db.String(80), unique=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    inventory_items = db.relationship("InventoryItem", backref="medicine", lazy=True)


class InventoryItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(db.Integer, db.ForeignKey("facility.id"), nullable=False, index=True)
    medicine_id = db.Column(db.Integer, db.ForeignKey("medicine.id"), nullable=False, index=True)
    batch_number = db.Column(db.String(100), nullable=False)
    expiry_date = db.Column(db.Date, nullable=False)
    quantity_on_hand = db.Column(db.Integer, nullable=False, default=0)
    reserved_quantity = db.Column(db.Integer, nullable=False, default=0)
    stock_condition = db.Column(db.String(20), nullable=False, default="Usable")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    @property
    def is_expired(self):
        return self.expiry_date < date.today()

    @property
    def days_to_expiry(self):
        return (self.expiry_date - date.today()).days

    @property
    def is_expiring_soon(self):
        return date.today() <= self.expiry_date <= (date.today() + timedelta(days=EXPIRY_THRESHOLD_DAYS))

    @property
    def expiry_status(self):
        if self.is_expired:
            return "Expired"
        elif self.is_expiring_soon:
            return "Expiring Soon"
        return "Usable"

    @property
    def available_quantity(self):
        if self.stock_condition != "Usable" or self.is_expired:
            return 0
        return max(0, self.quantity_on_hand - self.reserved_quantity)


class MedicineRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    requesting_facility_id = db.Column(db.Integer, db.ForeignKey("facility.id"), nullable=False, index=True)
    medicine_id = db.Column(db.Integer, db.ForeignKey("medicine.id"), nullable=False)
    quantity_requested = db.Column(db.Integer, nullable=False)
    quantity_fulfilled = db.Column(db.Integer, nullable=False, default=0)
    urgency = db.Column(db.String(20), nullable=False, default="Routine")
    reason = db.Column(db.Text, nullable=False)
    required_by = db.Column(db.DateTime, nullable=False)
    status = db.Column(db.String(25), nullable=False, default="Open")
    priority_score = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    requesting_facility = db.relationship("Facility", foreign_keys=[requesting_facility_id])
    medicine = db.relationship("Medicine")
    transfers = db.relationship("Transfer", backref="medicine_request", lazy=True)

    @property
    def active_reserved_quantity(self):
        return sum(t.quantity for t in self.transfers if t.status in ["Accepted", "Dispatched"])

    @property
    def remaining_needed_quantity(self):
        return max(0, self.quantity_requested - self.quantity_fulfilled - self.active_reserved_quantity)


class Transfer(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("medicine_request.id"), nullable=False, index=True)
    supplier_facility_id = db.Column(db.Integer, db.ForeignKey("facility.id"), nullable=False)
    inventory_item_id = db.Column(db.Integer, db.ForeignKey("inventory_item.id"), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(25), nullable=False, default="Offered")
    note = db.Column(db.String(500), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    accepted_at = db.Column(db.DateTime)
    dispatched_at = db.Column(db.DateTime)
    received_at = db.Column(db.DateTime)

    supplier_facility = db.relationship("Facility", foreign_keys=[supplier_facility_id])
    inventory_item = db.relationship("InventoryItem")


class EmergencyReserve(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(db.Integer, db.ForeignKey("facility.id"), nullable=False, index=True)
    medicine_id = db.Column(db.Integer, db.ForeignKey("medicine.id"), nullable=False, index=True)
    reserve_quantity = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (db.UniqueConstraint("facility_id", "medicine_id", name="uq_facility_medicine_reserve"),)

    facility = db.relationship("Facility")
    medicine = db.relationship("Medicine")


def get_facility_stock_summary(facility_id, medicine_id):
    """Calculate usable stock, emergency reserve, transfer reserved, and shareable stock."""
    usable_items = InventoryItem.query.filter(
        InventoryItem.facility_id == facility_id,
        InventoryItem.medicine_id == medicine_id,
        InventoryItem.stock_condition == "Usable",
        InventoryItem.expiry_date >= date.today()
    ).all()
    total_usable = sum(item.quantity_on_hand for item in usable_items)
    total_transfer_reserved = sum(item.reserved_quantity for item in usable_items)

    reserve_record = EmergencyReserve.query.filter_by(
        facility_id=facility_id, medicine_id=medicine_id
    ).first()
    emergency_reserve = reserve_record.reserve_quantity if reserve_record else 0

    # Shareable stock cannot breach the protected emergency reserve
    shareable = max(0, total_usable - emergency_reserve - total_transfer_reserved)
    return {
        "total_usable": total_usable,
        "emergency_reserve": emergency_reserve,
        "transfer_reserved": total_transfer_reserved,
        "shareable_stock": shareable
    }


class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    facility_id = db.Column(db.Integer, db.ForeignKey("facility.id"), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True, index=True)
    action = db.Column(db.String(80), nullable=False, index=True)
    entity_type = db.Column(db.String(50), nullable=False)
    entity_id = db.Column(db.Integer, nullable=True)
    details = db.Column(db.String(500), nullable=False, default="")
    ip_address = db.Column(db.String(45), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    facility = db.relationship("Facility", foreign_keys=[facility_id])
    user = db.relationship("User", foreign_keys=[user_id])


def log_audit(action, entity_type, entity_id=None, details="", facility_id=None, user_id=None):
    try:
        f_id = facility_id if facility_id is not None else (current_user.facility_id if current_user and current_user.is_authenticated else None)
        u_id = user_id if user_id is not None else (current_user.id if current_user and current_user.is_authenticated else None)
        ip = request.remote_addr if request else None
        entry = AuditLog(
            facility_id=f_id,
            user_id=u_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=str(details)[:500],
            ip_address=ip,
            created_at=datetime.utcnow()
        )
        db.session.add(entry)
    except Exception:
        pass


def generate_csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_hex(32)
    return session["_csrf_token"]


@app.context_processor
def inject_template_globals():
    return {
        "today": date.today(),
        "csrf_token": generate_csrf_token,
        "expiry_threshold_days": EXPIRY_THRESHOLD_DAYS
    }


@app.before_request
def csrf_protect():
    if request.method in ["POST", "PUT", "PATCH", "DELETE"]:
        if app.config.get("TESTING") and not app.config.get("CSRF_ENABLED", True):
            return
        token = session.get("_csrf_token")
        sent_token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not token or not sent_token or not hmac.compare_digest(token, sent_token):
            abort(400, description="Invalid or missing CSRF token. Please refresh the page and try again.")


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def approved_facility_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if current_user.role != "admin":
            if not current_user.facility or current_user.facility.status != "Approved":
                flash("Your facility must be approved before using this feature.", "warning")
                return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if current_user.role != "admin":
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def facility_user_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if current_user.role == "admin" or not current_user.facility_id:
            abort(403)
        if current_user.facility.status != "Approved":
            flash("Your facility must be approved before using this feature.", "warning")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


def calculate_priority(urgency, required_by):
    score = {"Routine": 10, "High": 30, "Critical": 50}.get(urgency, 10)
    now = datetime.utcnow()
    if required_by <= now:
        score += 25
    elif required_by <= now + timedelta(hours=6):
        score += 20
    elif required_by <= now + timedelta(hours=24):
        score += 10
    return score


def distance_km(a, b):
    if None in (a.latitude, a.longitude, b.latitude, b.longitude):
        return None
    radius = 6371
    lat1, lat2 = math.radians(a.latitude), math.radians(b.latitude)
    dlat = math.radians(b.latitude - a.latitude)
    dlon = math.radians(b.longitude - a.longitude)
    x = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return radius * 2 * math.atan2(math.sqrt(x), math.sqrt(max(0, 1 - x)))


def get_matches(med_request):
    """Simple, explainable matching: approved facility, exact medicine, usable stock, emergency reserve protection, freshness."""
    items = (InventoryItem.query.join(Facility)
             .filter(InventoryItem.medicine_id == med_request.medicine_id,
                     Facility.status == "Approved",
                     Facility.id != med_request.requesting_facility_id,
                     InventoryItem.stock_condition == "Usable",
                     InventoryItem.expiry_date >= date.today())
             .all())
    matches = []
    facility_shareable = {}
    for item in items:
        if item.available_quantity <= 0:
            continue
        if item.facility_id not in facility_shareable:
            facility_shareable[item.facility_id] = get_facility_stock_summary(
                item.facility_id, med_request.medicine_id
            )["shareable_stock"]

        # Shareable quantity protects the facility's emergency reserve
        shareable_qty = min(item.available_quantity, facility_shareable[item.facility_id])
        if shareable_qty <= 0:
            continue

        km = distance_km(med_request.requesting_facility, item.facility)
        matches.append({"item": item, "distance": km, "shareable_quantity": shareable_qty})
    # Prioritize same-city options, then known/shorter distance, then fresher stock.
    matches.sort(key=lambda x: (
        x["item"].facility.city.lower() != med_request.requesting_facility.city.lower(),
        x["distance"] is None,
        x["distance"] if x["distance"] is not None else 999999,
        x["item"].updated_at
    ))
    return matches


@app.route("/")
def index():
    stats = {
        "facilities": Facility.query.filter_by(status="Approved").count(),
        "medicines": Medicine.query.count(),
        "open_requests": MedicineRequest.query.filter(
            MedicineRequest.status.in_(["Open", "Partially Fulfilled"])
        ).count(),
    }
    return render_template("index.html", stats=stats, demo_mode=app.config["DEMO_MODE"])


@app.route("/demo-access")
def demo_access():
    """Public evaluator page for the designated MedRelay demo accounts."""
    demo_accounts = [
        {"role": "Hospital", "email": "demo.hospital@medrelay.local"},
        {"role": "Clinic", "email": "demo.clinic@medrelay.local"},
        {"role": "Pharmacy", "email": "demo.pharmacy@medrelay.local"},
        {"role": "Healthcare Centre", "email": "demo.centre@medrelay.local"},
    ]
    return render_template("demo_access.html", demo_accounts=demo_accounts,
                           demo_password=os.getenv("DEMO_ACCOUNT_PASSWORD", "MedRelayDemo2026!"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        facility_name = request.form.get("facility_name", "").strip()
        facility_type = request.form.get("facility_type", "")
        registration_no = request.form.get("registration_no", "").strip()
        address = request.form.get("address", "").strip()
        city = request.form.get("city", "").strip()
        state = request.form.get("state", "").strip()
        pincode = request.form.get("pincode", "").strip()
        lat_text, lon_text = request.form.get("latitude", "").strip(), request.form.get("longitude", "").strip()

        required = [full_name, email, password, facility_name, facility_type, registration_no, address, city, state, pincode]
        if not all(required):
            flash("Please complete all required fields.", "danger")
        elif len(password) < 8:
            flash("Use a password with at least 8 characters.", "danger")
        elif facility_type not in FACILITY_TYPES:
            flash("Choose a valid facility type.", "danger")
        elif User.query.filter_by(email=email).first():
            flash("An account with that email already exists.", "danger")
        elif Facility.query.filter_by(registration_no=registration_no).first():
            flash("That registration reference is already registered.", "danger")
        else:
            try:
                lat = float(lat_text) if lat_text else None
                lon = float(lon_text) if lon_text else None
                if (lat is None) != (lon is None):
                    raise ValueError()
                if lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError()
            except ValueError:
                flash("Latitude and longitude must both be valid numbers, or both be blank.", "danger")
                return render_template("register.html", facility_types=FACILITY_TYPES)

            facility = Facility(
                name=facility_name, facility_type=facility_type,
                registration_no=registration_no, address=address, city=city,
                state=state, pincode=pincode, latitude=lat, longitude=lon,
                status="Pending"
            )
            user = User(full_name=full_name, email=email, role="facility_admin")
            user.set_password(password)
            db.session.add(facility)
            db.session.flush()
            user.facility_id = facility.id
            db.session.add(user)
            db.session.flush()
            log_audit("FACILITY_REGISTERED", "Facility", facility.id,
                      f"Facility registered: {facility.name} ({facility.registration_no}) by {user.email}",
                      facility_id=facility.id, user_id=user.id)
            db.session.commit()
            flash("Registration submitted. An administrator must approve your facility before you can manage stock or requests.", "success")
            return redirect(url_for("login"))
    return render_template("register.html", facility_types=FACILITY_TYPES)


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email).first()
        if user and user.is_active_account and user.check_password(password):
            login_user(user)
            log_audit("USER_LOGIN", "User", user.id, f"User signed in: {user.email}", facility_id=user.facility_id, user_id=user.id)
            db.session.commit()
            flash("Welcome back.", "success")
            next_url = request.args.get("next", "")
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("dashboard"))
        flash("Email or password is incorrect, or the account is disabled.", "danger")
    return render_template("login.html")


@app.route("/admin/setup", methods=["GET", "POST"])
def admin_setup():
    """Temporary, token-protected admin bootstrap/reset. Disable after use."""
    setup_token = os.getenv("ADMIN_SETUP_TOKEN", "").strip()
    if not setup_token:
        abort(404)

    if request.method == "POST":
        supplied_token = request.form.get("setup_token", "")
        if not hmac.compare_digest(supplied_token, setup_token):
            abort(403)

        email = request.form.get("email", "admin@medrelay.local").strip().lower()
        full_name = request.form.get("full_name", "MedRelay Administrator").strip()
        password = request.form.get("password", "")

        if not email or not full_name or len(password) < 12:
            flash("Enter a name, valid email, and a password of at least 12 characters.", "danger")
            return render_template("admin_setup.html")

        user = User.query.filter_by(email=email).first()
        if user and user.role != "admin":
            flash("That email belongs to a non-admin account. Choose a separate admin email.", "danger")
            return render_template("admin_setup.html")

        if user is None:
            user = User(full_name=full_name, email=email, role="admin", facility_id=None)
            db.session.add(user)
        else:
            user.full_name = full_name
            user.facility_id = None

        user.role = "admin"
        user.is_active_account = True
        user.set_password(password)
        db.session.commit()
        flash("Admin account created/updated. Remove ADMIN_SETUP_TOKEN from Embarko environment variables now.", "success")
        return render_template("admin_setup.html", completed=True)

    return render_template("admin_setup.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been signed out.", "info")
    return redirect(url_for("index"))


@app.route("/dashboard")
@login_required
def dashboard():
    if current_user.role == "admin":
        pending = Facility.query.filter_by(status="Pending").count()
        open_requests = MedicineRequest.query.filter(
            MedicineRequest.status.in_(["Open", "Partially Fulfilled"])
        ).count()
        critical = MedicineRequest.query.filter_by(urgency="Critical").filter(
            MedicineRequest.status.in_(["Open", "Partially Fulfilled"])
        ).count()
        return render_template("dashboard_admin.html", pending=pending, open_requests=open_requests, critical=critical)

    facility = current_user.facility
    if not facility:
        abort(403)
    if facility.status != "Approved":
        return render_template("pending.html", facility=facility)
    inventory_count = InventoryItem.query.filter_by(facility_id=facility.id).count()
    requests = MedicineRequest.query.filter_by(requesting_facility_id=facility.id).order_by(
        MedicineRequest.created_at.desc()).limit(8).all()
    incoming_offers = Transfer.query.filter(
        Transfer.request_id.in_(
            db.session.query(MedicineRequest.id).filter_by(requesting_facility_id=facility.id)
        ), Transfer.status == "Offered"
    ).order_by(Transfer.created_at.desc()).all()
    outgoing_transfers = Transfer.query.filter_by(supplier_facility_id=facility.id).filter(
        Transfer.status.in_(["Accepted", "Dispatched"])
    ).order_by(Transfer.created_at.desc()).all()
    return render_template("dashboard_facility.html", facility=facility,
                           inventory_count=inventory_count, requests=requests,
                           incoming_offers=incoming_offers, outgoing_transfers=outgoing_transfers)


@app.route("/admin/facilities")
@admin_required
def admin_facilities():
    facilities = Facility.query.order_by(
        db.case((Facility.status == "Pending", 0), else_=1), Facility.created_at.desc()
    ).all()
    return render_template("admin_facilities.html", facilities=facilities)


@app.route("/admin/facilities/<int:facility_id>/<action>", methods=["POST"])
@admin_required
def facility_action(facility_id, action):
    facility = db.get_or_404(Facility, facility_id)
    actions = {"approve": "Approved", "reject": "Rejected", "suspend": "Suspended"}
    if action not in actions:
        abort(400)
    old_status = facility.status
    facility.status = actions[action]
    log_audit(f"FACILITY_{action.upper()}", "Facility", facility.id,
              f"Administrator changed status of {facility.name} from {old_status} to {facility.status}",
              facility_id=facility.id)
    db.session.commit()
    flash(f"{facility.name} is now marked {facility.status.lower()}.", "success")
    return redirect(url_for("admin_facilities"))


@app.route("/medicines", methods=["GET", "POST"])
@approved_facility_required
def medicines():
    if request.method == "POST":
        if current_user.role not in ["admin", "facility_admin", "inventory_manager"]:
            abort(403)
        name = request.form.get("name", "").strip()
        generic_name = request.form.get("generic_name", "").strip()
        strength = request.form.get("strength", "").strip()
        dosage_form = request.form.get("dosage_form", "").strip()
        unit = request.form.get("unit", "").strip() or "packs"
        code = request.form.get("medicine_code", "").strip() or None
        if not name or not dosage_form:
            flash("Medicine name and dosage form are required.", "danger")
        elif code and Medicine.query.filter_by(medicine_code=code).first():
            flash("That medicine code already exists.", "danger")
        else:
            med = Medicine(name=name, generic_name=generic_name, strength=strength,
                           dosage_form=dosage_form, unit=unit, medicine_code=code)
            db.session.add(med)
            db.session.flush()
            log_audit("MEDICINE_CATALOGUE_ADDED", "Medicine", med.id,
                      f"Added catalogue entry: {med.name} ({med.strength or 'N/A'}, {med.dosage_form})")
            db.session.commit()
            flash("Medicine added to the shared catalogue.", "success")
            return redirect(url_for("medicines"))
    q = request.args.get("q", "").strip()
    query = Medicine.query
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Medicine.name.ilike(like), Medicine.generic_name.ilike(like),
                                 Medicine.strength.ilike(like)))
    catalogue = query.order_by(Medicine.name.asc()).all()
    return render_template("medicines.html", medicines=catalogue, q=q)


@app.route("/inventory")
@facility_user_required
def inventory():
    q = request.args.get("q", "").strip()
    expiry_filter = request.args.get("expiry", "all").strip().lower()
    condition_filter = request.args.get("condition", "all").strip()

    query = InventoryItem.query.filter_by(facility_id=current_user.facility_id).join(Medicine)

    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            Medicine.name.ilike(like),
            Medicine.generic_name.ilike(like),
            InventoryItem.batch_number.ilike(like)
        ))

    today = date.today()
    threshold = today + timedelta(days=EXPIRY_THRESHOLD_DAYS)
    if expiry_filter == "usable":
        query = query.filter(InventoryItem.expiry_date > threshold)
    elif expiry_filter == "expiring_soon":
        query = query.filter(InventoryItem.expiry_date >= today, InventoryItem.expiry_date <= threshold)
    elif expiry_filter == "expired":
        query = query.filter(InventoryItem.expiry_date < today)

    if condition_filter in ["Usable", "Quarantined", "Damaged"]:
        query = query.filter(InventoryItem.stock_condition == condition_filter)

    items = query.order_by(Medicine.name.asc(), InventoryItem.expiry_date.asc()).all()

    # Calculate facility emergency reserve & stock summary per distinct medicine in inventory
    distinct_med_ids = [m[0] for m in db.session.query(InventoryItem.medicine_id).filter_by(
        facility_id=current_user.facility_id
    ).distinct().all()]
    facility_medicines = Medicine.query.filter(Medicine.id.in_(distinct_med_ids)).order_by(Medicine.name.asc()).all() if distinct_med_ids else []

    medicine_summaries = []
    for m in facility_medicines:
        summary = get_facility_stock_summary(current_user.facility_id, m.id)
        medicine_summaries.append({
            "medicine": m,
            "total_usable": summary["total_usable"],
            "emergency_reserve": summary["emergency_reserve"],
            "transfer_reserved": summary["transfer_reserved"],
            "shareable_stock": summary["shareable_stock"]
        })

    return render_template("inventory.html", items=items, q=q,
                           expiry_filter=expiry_filter, condition_filter=condition_filter,
                           medicine_summaries=medicine_summaries)


@app.route("/inventory/reserve", methods=["POST"])
@facility_user_required
def update_emergency_reserve():
    medicine_id = request.form.get("medicine_id", type=int)
    reserve_qty = request.form.get("reserve_quantity", type=int)
    if not medicine_id or reserve_qty is None or reserve_qty < 0:
        flash("Please enter a valid non-negative emergency reserve quantity.", "danger")
        return redirect(url_for("inventory"))
    medicine = db.session.get(Medicine, medicine_id)
    if not medicine:
        abort(404)
    record = EmergencyReserve.query.filter_by(
        facility_id=current_user.facility_id, medicine_id=medicine.id
    ).first()
    if not record:
        record = EmergencyReserve(
            facility_id=current_user.facility_id,
            medicine_id=medicine.id,
            reserve_quantity=reserve_qty
        )
        db.session.add(record)
    else:
        record.reserve_quantity = reserve_qty
        record.updated_at = datetime.utcnow()
    db.session.flush()
    log_audit("EMERGENCY_RESERVE_UPDATED", "EmergencyReserve", record.id,
              f"Emergency reserve for {medicine.name} set to {reserve_qty} {medicine.unit}",
              facility_id=current_user.facility_id)
    db.session.commit()
    flash(f"Protected emergency reserve for {medicine.name} updated to {reserve_qty} {medicine.unit}.", "success")
    return redirect(url_for("inventory"))


@app.route("/inventory/add", methods=["GET", "POST"])
@facility_user_required
def inventory_add():
    if request.method == "POST":
        medicine_id = request.form.get("medicine_id", type=int)
        batch = request.form.get("batch_number", "").strip()
        expiry_text = request.form.get("expiry_date", "")
        quantity = request.form.get("quantity_on_hand", type=int)
        condition = request.form.get("stock_condition", "Usable")
        medicine = db.session.get(Medicine, medicine_id) if medicine_id else None
        try:
            expiry = date.fromisoformat(expiry_text)
        except ValueError:
            expiry = None
        if not medicine or not batch or not expiry or quantity is None or quantity < 0:
            flash("Enter a medicine, batch, valid expiry date, and non-negative quantity.", "danger")
        elif condition not in ["Usable", "Quarantined", "Damaged"]:
            flash("Choose a valid stock condition.", "danger")
        else:
            item = InventoryItem(facility_id=current_user.facility_id, medicine_id=medicine.id,
                                 batch_number=batch, expiry_date=expiry, quantity_on_hand=quantity,
                                 stock_condition=condition)
            db.session.add(item)
            db.session.flush()
            log_audit("INVENTORY_ADDED", "InventoryItem", item.id,
                      f"Added batch {batch} for {medicine.name}: Qty {quantity}, Expiry {expiry.isoformat()}, Condition {condition}",
                      facility_id=current_user.facility_id)
            db.session.commit()
            flash("Inventory item added.", "success")
            return redirect(url_for("inventory"))
    catalogue = Medicine.query.order_by(Medicine.name.asc()).all()
    return render_template("inventory_add.html", medicines=catalogue)


@app.route("/marketplace")
@facility_user_required
def marketplace():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "all").strip()
    urgency = request.args.get("urgency", "all").strip()
    medicine_id = request.args.get("medicine_id", type=int)

    query = MedicineRequest.query.filter(
        MedicineRequest.requesting_facility_id != current_user.facility_id
    ).join(Medicine).join(Facility, MedicineRequest.requesting_facility_id == Facility.id)

    if status in ["Open", "Partially Fulfilled"]:
        query = query.filter(MedicineRequest.status == status)
    else:
        query = query.filter(MedicineRequest.status.in_(["Open", "Partially Fulfilled"]))

    if urgency in URGENCY_LEVELS:
        query = query.filter(MedicineRequest.urgency == urgency)

    if medicine_id:
        query = query.filter(MedicineRequest.medicine_id == medicine_id)

    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            Medicine.name.ilike(like),
            Medicine.generic_name.ilike(like),
            Facility.name.ilike(like),
            Facility.city.ilike(like)
        ))

    open_requests = query.order_by(MedicineRequest.priority_score.desc(), MedicineRequest.required_by.asc()).all()
    medicines = Medicine.query.order_by(Medicine.name.asc()).all()
    return render_template("marketplace.html", requests=open_requests, medicines=medicines,
                           q=q, status=status, urgency=urgency, medicine_id=medicine_id)


@app.route("/requests")
@facility_user_required
def requests_list():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "all").strip()
    urgency = request.args.get("urgency", "all").strip()

    query = MedicineRequest.query.filter_by(
        requesting_facility_id=current_user.facility_id
    ).join(Medicine)

    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            Medicine.name.ilike(like),
            Medicine.generic_name.ilike(like)
        ))
    if status in ["Open", "Partially Fulfilled", "Fulfilled"]:
        query = query.filter(MedicineRequest.status == status)
    if urgency in URGENCY_LEVELS:
        query = query.filter(MedicineRequest.urgency == urgency)

    own_requests = query.order_by(MedicineRequest.created_at.desc()).all()
    return render_template("requests.html", requests=own_requests, q=q, status=status, urgency=urgency)


@app.route("/requests/new", methods=["GET", "POST"])
@facility_user_required
def request_new():
    if request.method == "POST":
        medicine_id = request.form.get("medicine_id", type=int)
        quantity = request.form.get("quantity_requested", type=int)
        urgency = request.form.get("urgency", "")
        reason = request.form.get("reason", "").strip()
        required_text = request.form.get("required_by", "")
        medicine = db.session.get(Medicine, medicine_id) if medicine_id else None
        try:
            required_by = datetime.fromisoformat(required_text)
        except ValueError:
            required_by = None
        if not medicine or quantity is None or quantity <= 0 or urgency not in URGENCY_LEVELS or not reason or not required_by:
            flash("Please enter valid request details. Quantity must be greater than zero.", "danger")
        else:
            med_request = MedicineRequest(
                requesting_facility_id=current_user.facility_id, medicine_id=medicine.id,
                quantity_requested=quantity, urgency=urgency, reason=reason,
                required_by=required_by, priority_score=calculate_priority(urgency, required_by)
            )
            db.session.add(med_request)
            db.session.flush()
            log_audit("REQUEST_CREATED", "MedicineRequest", med_request.id,
                      f"Created request #{med_request.id} for {medicine.name} (Qty {quantity} {medicine.unit}, Urgency: {urgency})",
                      facility_id=current_user.facility_id)
            db.session.commit()
            flash("Medicine request created. Available matching stock is shown below.", "success")
            return redirect(url_for("request_detail", request_id=med_request.id))
    catalogue = Medicine.query.order_by(Medicine.name.asc()).all()
    default_required = (datetime.utcnow() + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M")
    return render_template("request_new.html", medicines=catalogue, urgency_levels=URGENCY_LEVELS,
                           default_required=default_required)


@app.route("/requests/<int:request_id>")
@facility_user_required
def request_detail(request_id):
    med_request = db.get_or_404(MedicineRequest, request_id)
    is_requester = med_request.requesting_facility_id == current_user.facility_id
    is_supplier = Transfer.query.filter_by(request_id=med_request.id, supplier_facility_id=current_user.facility_id).first() is not None
    is_open_marketplace_request = med_request.status in ["Open", "Partially Fulfilled"]

    # Allow viewing if admin, requester, involved supplier, or any approved facility inspecting an open marketplace request
    if current_user.role != "admin" and not (is_requester or is_supplier or is_open_marketplace_request):
        abort(403)
    matches = get_matches(med_request) if is_open_marketplace_request else []
    offers = Transfer.query.filter_by(request_id=med_request.id).order_by(Transfer.created_at.desc()).all()
    return render_template("request_detail.html", med_request=med_request, matches=matches, offers=offers)


@app.route("/requests/<int:request_id>/offer/<int:item_id>", methods=["POST"])
@facility_user_required
def offer_stock(request_id, item_id):
    med_request = db.get_or_404(MedicineRequest, request_id)
    item = db.get_or_404(InventoryItem, item_id)
    if item.facility_id != current_user.facility_id:
        abort(403)
    if med_request.status not in ["Open", "Partially Fulfilled"]:
        flash("This request is no longer open for offers.", "warning")
        return redirect(url_for("inventory"))
    if item.is_expired or item.stock_condition != "Usable":
        flash("Expired or damaged stock cannot be offered.", "danger")
        return redirect(url_for("request_detail", request_id=med_request.id))

    qty = request.form.get("quantity", type=int)
    stock_summary = get_facility_stock_summary(current_user.facility_id, med_request.medicine_id)
    remaining_unfulfilled = med_request.quantity_requested - med_request.quantity_fulfilled

    if item.medicine_id != med_request.medicine_id or qty is None or qty <= 0:
        flash("Offer quantity must be greater than zero.", "danger")
    elif qty > item.available_quantity:
        flash("Offer quantity exceeds currently available batch stock.", "danger")
    elif qty > stock_summary["shareable_stock"]:
        flash(f"Offer exceeds shareable stock ({stock_summary['shareable_stock']} {item.medicine.unit} available after protecting emergency reserve of {stock_summary['emergency_reserve']}).", "danger")
    elif qty > remaining_unfulfilled:
        flash(f"Offer quantity ({qty}) exceeds remaining unfulfilled request capacity ({remaining_unfulfilled} {med_request.medicine.unit}).", "danger")
    elif item.facility_id == med_request.requesting_facility_id:
        flash("You cannot offer stock to your own facility.", "danger")
    else:
        transfer = Transfer(request_id=med_request.id, supplier_facility_id=item.facility_id,
                            inventory_item_id=item.id, quantity=qty, status="Offered")
        db.session.add(transfer)
        db.session.flush()
        log_audit("TRANSFER_OFFERED", "Transfer", transfer.id,
                  f"Offered {qty} {item.medicine.unit} for request #{med_request.id} ({med_request.medicine.name})",
                  facility_id=item.facility_id)
        db.session.commit()
        flash("Supply offer sent to the requesting facility.", "success")
    return redirect(url_for("request_detail", request_id=med_request.id))


@app.route("/transfers/<int:transfer_id>/<action>", methods=["POST"])
@facility_user_required
def transfer_action(transfer_id, action):
    try:
        transfer = db.get_or_404(Transfer, transfer_id)
        med_request = transfer.medicine_request
        is_requester = med_request.requesting_facility_id == current_user.facility_id
        is_supplier = transfer.supplier_facility_id == current_user.facility_id
        item = transfer.inventory_item

        if action == "accept":
            if not is_requester or transfer.status != "Offered":
                abort(403)
            if med_request.status not in ["Open", "Partially Fulfilled"]:
                flash("This request is already fulfilled or closed.", "warning")
                return redirect(url_for("request_detail", request_id=med_request.id))

            # Multi-facility fulfillment: prevent over-allocating
            active_other_transfers = sum(
                t.quantity for t in med_request.transfers if t.id != transfer.id and t.status in ["Accepted", "Dispatched"]
            )
            remaining_needed = med_request.quantity_requested - med_request.quantity_fulfilled - active_other_transfers
            if remaining_needed <= 0:
                flash("This request has already been fully reserved or fulfilled by other transfers.", "warning")
                return redirect(url_for("request_detail", request_id=med_request.id))

            if transfer.quantity > remaining_needed:
                flash(f"This offer ({transfer.quantity} {med_request.medicine.unit}) exceeds remaining needed quantity ({remaining_needed} {med_request.medicine.unit}).", "warning")
                return redirect(url_for("request_detail", request_id=med_request.id))

            # Recheck expiry
            if item.is_expired or item.stock_condition != "Usable":
                transfer.status = "Rejected"
                log_audit("TRANSFER_AUTO_REJECTED", "Transfer", transfer.id,
                          f"Offer rejected because batch {item.batch_number} has expired or condition is {item.stock_condition}",
                          facility_id=current_user.facility_id)
                db.session.commit()
                flash("The offer could not be accepted because the stock has expired or is no longer usable.", "warning")
                return redirect(url_for("request_detail", request_id=med_request.id))

            # Recheck available quantity and protected emergency reserve
            stock_summary = get_facility_stock_summary(transfer.supplier_facility_id, med_request.medicine_id)
            if item.available_quantity < transfer.quantity or stock_summary["shareable_stock"] < transfer.quantity:
                transfer.status = "Rejected"
                log_audit("TRANSFER_AUTO_REJECTED", "Transfer", transfer.id,
                          f"Offer rejected due to changed stock availability or emergency reserve",
                          facility_id=current_user.facility_id)
                db.session.commit()
                flash("The offer could not be accepted because the supplier's available shareable quantity has changed.", "warning")
            else:
                item.reserved_quantity += transfer.quantity
                transfer.status = "Accepted"
                transfer.accepted_at = datetime.utcnow()
                log_audit("TRANSFER_ACCEPTED", "Transfer", transfer.id,
                          f"Accepted offer #{transfer.id} ({transfer.quantity} {med_request.medicine.unit}) from {transfer.supplier_facility.name}",
                          facility_id=current_user.facility_id)
                db.session.commit()
                flash("Offer accepted and stock reserved for this transfer.", "success")
        elif action == "reject":
            if not is_requester or transfer.status != "Offered":
                abort(403)
            transfer.status = "Rejected"
            log_audit("TRANSFER_REJECTED", "Transfer", transfer.id,
                      f"Declined supply offer #{transfer.id} ({transfer.quantity} {med_request.medicine.unit})",
                      facility_id=current_user.facility_id)
            db.session.commit()
            flash("Supply offer declined.", "info")
        elif action == "dispatch":
            if not is_supplier or transfer.status != "Accepted":
                abort(403)
            if item.reserved_quantity < transfer.quantity or item.quantity_on_hand < transfer.quantity:
                flash("Stock reservation is inconsistent. Contact the administrator.", "danger")
            else:
                item.reserved_quantity -= transfer.quantity
                item.quantity_on_hand -= transfer.quantity
                item.updated_at = datetime.utcnow()
                transfer.status = "Dispatched"
                transfer.dispatched_at = datetime.utcnow()
                log_audit("TRANSFER_DISPATCHED", "Transfer", transfer.id,
                          f"Dispatched {transfer.quantity} {med_request.medicine.unit} for request #{med_request.id}",
                          facility_id=current_user.facility_id)
                db.session.commit()
                flash("Transfer marked as dispatched. The requesting facility should confirm receipt.", "success")
        elif action == "receive":
            if not is_requester or transfer.status != "Dispatched":
                abort(403)
            transfer.status = "Received"
            transfer.received_at = datetime.utcnow()
            med_request.quantity_fulfilled += transfer.quantity
            if med_request.quantity_fulfilled >= med_request.quantity_requested:
                med_request.status = "Fulfilled"
            else:
                med_request.status = "Partially Fulfilled"
            log_audit("TRANSFER_RECEIVED", "Transfer", transfer.id,
                      f"Confirmed receipt of {transfer.quantity} {med_request.medicine.unit}. Request status is now {med_request.status}.",
                      facility_id=current_user.facility_id)
            db.session.commit()
            flash("Receipt confirmed and request fulfilment updated.", "success")
        elif action == "cancel":
            if not (is_supplier or is_requester) or transfer.status not in ["Offered", "Accepted"]:
                abort(403)
            if transfer.status == "Accepted":
                item.reserved_quantity = max(0, item.reserved_quantity - transfer.quantity)
            transfer.status = "Cancelled"
            log_audit("TRANSFER_CANCELLED", "Transfer", transfer.id,
                      f"Cancelled transfer #{transfer.id} (Status was reset, reserved stock freed if applicable)",
                      facility_id=current_user.facility_id)
            db.session.commit()
            flash("Transfer cancelled.", "info")
        else:
            abort(400)
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("request_detail", request_id=med_request.id))


@app.route("/reports")
@facility_user_required
def reports():
    facility_id = current_user.facility_id
    total_items = InventoryItem.query.filter_by(facility_id=facility_id).count()
    low_stock = InventoryItem.query.filter_by(facility_id=facility_id, stock_condition="Usable").filter(
        InventoryItem.quantity_on_hand - InventoryItem.reserved_quantity <= 10,
        InventoryItem.expiry_date >= date.today()
    ).count()
    near_expiry = InventoryItem.query.filter_by(facility_id=facility_id, stock_condition="Usable").filter(
        InventoryItem.expiry_date >= date.today(),
        InventoryItem.expiry_date <= date.today() + timedelta(days=90)
    ).count()
    open_requests = MedicineRequest.query.filter_by(requesting_facility_id=facility_id).filter(
        MedicineRequest.status.in_(["Open", "Partially Fulfilled"])
    ).count()
    return render_template("reports.html", total_items=total_items, low_stock=low_stock,
                           near_expiry=near_expiry, open_requests=open_requests)


@app.route("/health")
def health():
    return {"status": "ok", "app": "MedRelay"}


@app.errorhandler(400)
def bad_request(error):
    message = getattr(error, "description", "The request was invalid or could not be verified.")
    return render_template("error.html", code=400, message=message), 400


@app.errorhandler(403)
def forbidden(_error):
    return render_template("error.html", code=403, message="You do not have permission to access this page."), 403


@app.errorhandler(404)
def not_found(_error):
    return render_template("error.html", code=404, message="The page or record could not be found."), 404


with app.app_context():
    db.create_all()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG", "0") == "1",
    )
