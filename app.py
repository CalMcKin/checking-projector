import base64
import csv
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DB_PATH = os.environ.get("CHECKING_DB", str(ROOT / "data" / "checking.db"))
COOKIE_NAME = "checking_session"
SESSION_DAYS = 30
PASSWORD_ITERATIONS = 240_000
MAX_BODY_BYTES = 1_000_000
MAX_HORIZON_DAYS = 730
MONEY_LIMIT = 100_000_000


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


def connect_db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                name TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                csrf_token TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                warning_threshold REAL NOT NULL DEFAULT 1000
            );
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                as_of_date TEXT NOT NULL,
                balance REAL NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS recurring (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                amount_variable INTEGER NOT NULL DEFAULT 0 CHECK (amount_variable IN (0, 1)),
                emoji TEXT NOT NULL DEFAULT '',
                frequency TEXT NOT NULL CHECK (frequency IN ('weekly', 'biweekly', 'monthly')),
                anchor_date TEXT NOT NULL,
                end_date TEXT,
                active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                deleted INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1)),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                transaction_date TEXT NOT NULL,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('planned', 'actual', 'void')),
                recurrence_id INTEGER REFERENCES recurring(id),
                recurrence_date TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK ((recurrence_id IS NULL AND recurrence_date IS NULL) OR
                       (recurrence_id IS NOT NULL AND recurrence_date IS NOT NULL))
            );
            CREATE INDEX IF NOT EXISTS transaction_history
                ON transactions(user_id, transaction_date DESC, id DESC);
            CREATE INDEX IF NOT EXISTS snapshot_history
                ON snapshots(user_id, as_of_date DESC, id DESC);
            """
        )
        recurring_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(recurring)")
        }
        if "amount_variable" not in recurring_columns:
            db.execute(
                """ALTER TABLE recurring ADD COLUMN amount_variable INTEGER NOT NULL
                   DEFAULT 0 CHECK (amount_variable IN (0, 1))"""
            )
        if "emoji" not in recurring_columns:
            db.execute("ALTER TABLE recurring ADD COLUMN emoji TEXT NOT NULL DEFAULT ''")
        if "deleted" not in recurring_columns:
            db.execute(
                """ALTER TABLE recurring ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0
                   CHECK (deleted IN (0, 1))"""
            )
        if "end_date" not in recurring_columns:
            db.execute("ALTER TABLE recurring ADD COLUMN end_date TEXT")
        db.execute("DROP INDEX IF EXISTS one_actual_per_occurrence")
        db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS one_occurrence_override
               ON transactions(user_id, recurrence_id, recurrence_date)
               WHERE recurrence_id IS NOT NULL AND status IN ('planned', 'actual')"""
        )


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_date(value, field="date"):
    if not isinstance(value, str):
        raise ApiError(400, f"{field} must be a date.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise ApiError(400, f"{field} must be a valid YYYY-MM-DD date.") from error
    if parsed.isoformat() != value:
        raise ApiError(400, f"{field} must use YYYY-MM-DD format.")
    return parsed


def parse_optional_date(value, field="date"):
    if value is None or value == "":
        return None
    return parse_date(value, field)


def parse_money(value, field="amount"):
    try:
        amount = float(value)
    except (TypeError, ValueError) as error:
        raise ApiError(400, f"{field} must be a number.") from error
    if not math.isfinite(amount) or abs(amount) > MONEY_LIMIT:
        raise ApiError(400, f"{field} is outside the supported range.")
    return round(amount, 2)


def password_digest(password, salt):
    raw_salt = base64.urlsafe_b64decode(salt.encode("ascii"))
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), raw_salt, PASSWORD_ITERATIONS
    ).hex()


def new_password_hash(password):
    salt = base64.urlsafe_b64encode(secrets.token_bytes(16)).decode("ascii")
    return salt, password_digest(password, salt)


def add_months(anchor, month_offset):
    month_index = anchor.year * 12 + anchor.month - 1 + month_offset
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    next_month = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    last_day = (next_month - timedelta(days=1)).day
    return date(year, month, min(anchor.day, last_day))


def occurrences(rule, after_date, through_date):
    anchor = date.fromisoformat(rule["anchor_date"])
    end_date = date.fromisoformat(rule["end_date"]) if rule["end_date"] else None
    if end_date is not None:
        through_date = min(through_date, end_date)
    if through_date <= after_date:
        return
    if rule["frequency"] in ("weekly", "biweekly"):
        interval = 7 if rule["frequency"] == "weekly" else 14
        first_index = max(0, (after_date - anchor).days // interval + 1)
        day = anchor + timedelta(days=first_index * interval)
        while day <= through_date:
            yield day
            day += timedelta(days=interval)
        return

    month_offset = max(
        0, (after_date.year - anchor.year) * 12 + after_date.month - anchor.month
    )
    day = add_months(anchor, month_offset)
    while day <= after_date:
        month_offset += 1
        day = add_months(anchor, month_offset)
    while day <= through_date:
        yield day
        month_offset += 1
        day = add_months(anchor, month_offset)


def recurring_actual_averages(db, user_id):
    rows = db.execute(
        """SELECT t.recurrence_id, ROUND(AVG(ABS(t.amount)), 2) AS average_amount,
                  COUNT(*) AS actual_count
           FROM transactions AS t
           JOIN recurring AS r ON r.id = t.recurrence_id AND r.user_id = t.user_id
           WHERE t.user_id = ? AND r.amount_variable = 1 AND t.status = 'actual'
             AND t.transaction_date <= ?
           GROUP BY t.recurrence_id""",
        (user_id, date.today().isoformat()),
    ).fetchall()
    return {
        row["recurrence_id"]: {
            "amount": row["average_amount"],
            "count": row["actual_count"],
        }
        for row in rows
    }


def recurring_typical_amount(rule, actual_averages):
    actuals = actual_averages.get(rule["id"])
    if actuals is None:
        return rule["amount"]
    return actuals["amount"] if rule["amount"] >= 0 else -actuals["amount"]


def build_projection(db, user_id, days=180):
    days = max(1, min(int(days), MAX_HORIZON_DAYS))
    snapshot = db.execute(
        """SELECT id, as_of_date, balance FROM snapshots
           WHERE user_id = ? ORDER BY as_of_date DESC, id DESC LIMIT 1""",
        (user_id,),
    ).fetchone()
    setting = db.execute(
        "SELECT warning_threshold FROM settings WHERE user_id = ?", (user_id,)
    ).fetchone()
    threshold = setting["warning_threshold"] if setting else 1000.0
    if snapshot is None:
        return {
            "configured": False,
            "threshold": threshold,
            "days": [],
            "events": [],
            "low_days": [],
            "lowest": None,
            "snapshot": None,
        }

    start_date = date.fromisoformat(snapshot["as_of_date"])
    end_date = start_date + timedelta(days=days)
    rules = db.execute(
        "SELECT * FROM recurring WHERE user_id = ? AND deleted = 0", (user_id,)
    ).fetchall()
    actual_averages = recurring_actual_averages(db, user_id)
    rules_by_id = {rule["id"]: rule for rule in rules}
    transactions = db.execute(
        """SELECT * FROM transactions
           WHERE user_id = ? AND status IN ('planned', 'actual')
             AND transaction_date > ? AND transaction_date <= ?""",
        (user_id, start_date.isoformat(), end_date.isoformat()),
    ).fetchall()

    by_date = {}
    transactions = [
        row
        for row in transactions
        if not (
            row["status"] == "planned"
            and row["recurrence_id"] in rules_by_id
            and rules_by_id[row["recurrence_id"]]["end_date"] is not None
            and row["recurrence_date"] > rules_by_id[row["recurrence_id"]]["end_date"]
        )
    ]
    overridden = {
        (row["recurrence_id"], row["recurrence_date"])
        for row in transactions
        if row["recurrence_id"] is not None
    }
    for row in transactions:
        day = row["transaction_date"]
        by_date.setdefault(day, []).append(
            {
                "date": day,
                "description": row["description"],
                "amount": row["amount"],
                "status": row["status"],
                "type": "transaction",
                "id": row["id"],
                "recurrence_id": row["recurrence_id"],
                "recurrence_date": row["recurrence_date"],
                "amount_variable": bool(
                    rules_by_id[row["recurrence_id"]]["amount_variable"]
                ) if row["recurrence_id"] in rules_by_id else False,
                "emoji": (
                    rules_by_id[row["recurrence_id"]]["emoji"]
                    if row["recurrence_id"] in rules_by_id
                    else ""
                ),
            }
        )
    for rule in rules:
        if not rule["active"]:
            continue
        for day in occurrences(rule, start_date, end_date):
            day_text = day.isoformat()
            if (rule["id"], day_text) in overridden:
                continue
            by_date.setdefault(day_text, []).append(
                {
                    "date": day_text,
                    "description": rule["description"],
                    "amount": recurring_typical_amount(rule, actual_averages),
                    "status": "forecast",
                    "type": "recurring",
                    "recurrence_id": rule["id"],
                    "amount_variable": bool(rule["amount_variable"]),
                    "emoji": rule["emoji"],
                }
            )

    balance = round(snapshot["balance"], 2)
    daily = [{"date": start_date.isoformat(), "balance": balance, "change": 0.0}]
    low_days = []
    if balance < threshold:
        low_days.append(daily[0])
    for offset in range(1, days + 1):
        day = start_date + timedelta(days=offset)
        day_text = day.isoformat()
        change = round(sum(event["amount"] for event in by_date.get(day_text, [])), 2)
        balance = round(balance + change, 2)
        item = {"date": day_text, "balance": balance, "change": change}
        daily.append(item)
        if balance < threshold:
            low_days.append(item)
    return {
        "configured": True,
        "threshold": threshold,
        "days": daily,
        "events": sorted(
            [event for event_list in by_date.values() for event in event_list],
            key=lambda event: (event["date"], event["description"].casefold()),
        ),
        "low_days": low_days,
        "lowest": min(daily, key=lambda item: item["balance"]),
        "snapshot": {
            "id": snapshot["id"],
            "date": snapshot["as_of_date"],
            "balance": snapshot["balance"],
        },
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "CheckingProjector/1.0"

    def log_message(self, format_string, *args):
        print("%s - %s" % (self.address_string(), format_string % args))

    def send_json(self, status, data, headers=None):
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ApiError(400, "Invalid request body length.") from error
        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError(413, "Request body is too large.")
        try:
            value = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ApiError(400, "Request body must be valid JSON.") from error
        if not isinstance(value, dict):
            raise ApiError(400, "Request body must be a JSON object.")
        return value

    def cookie_token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = cookie.get(COOKIE_NAME)
        return morsel.value if morsel else None

    def current_session(self, db):
        token = self.cookie_token()
        if not token:
            raise ApiError(401, "Please sign in.")
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        row = db.execute(
            """SELECT s.csrf_token, u.id, u.email, u.name
               FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ?""",
            (token_hash, now_utc()),
        ).fetchone()
        if row is None:
            raise ApiError(401, "Your session has expired. Please sign in again.")
        return row

    def require_csrf(self, session):
        if not hmac.compare_digest(
            self.headers.get("X-CSRF-Token", ""), session["csrf_token"]
        ):
            raise ApiError(403, "Security token is missing or invalid. Refresh and retry.")

    def create_session(self, db, user_id):
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        expiry = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
        db.execute(
            "INSERT INTO sessions(token_hash, user_id, csrf_token, expires_at) VALUES (?, ?, ?, ?)",
            (
                hashlib.sha256(token.encode("ascii")).hexdigest(),
                user_id,
                csrf,
                expiry.isoformat(timespec="seconds"),
            ),
        )
        cookie = f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_DAYS * 86400}"
        if os.environ.get("COOKIE_SECURE", "0") == "1":
            cookie += "; Secure"
        return csrf, cookie

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            try:
                with connect_db() as db:
                    session = self.current_session(db)
                    if parsed.path == "/api/me":
                        self.get_me(db, session)
                    elif parsed.path == "/api/dashboard":
                        self.get_dashboard(db, session, parsed)
                    elif parsed.path == "/api/history":
                        self.get_history(db, session, parsed)
                    elif parsed.path == "/api/export":
                        self.get_export(db, session)
                    else:
                        raise ApiError(404, "Not found.")
            except ApiError as error:
                self.send_json(error.status, {"error": error.message})
            except sqlite3.Error:
                self.send_json(500, {"error": "The database request failed."})
            return
        path = parsed.path
        file_name = "index.html" if path == "/" else path.lstrip("/")
        if file_name not in {"index.html", "app.js", "styles.css", "favicon.svg"}:
            self.send_error(404)
            return
        content_type = {
            "index.html": "text/html; charset=utf-8",
            "app.js": "text/javascript; charset=utf-8",
            "styles.css": "text/css; charset=utf-8",
            "favicon.svg": "image/svg+xml",
        }[file_name]
        body = (STATIC / file_name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            body = self.read_json()
            with connect_db() as db:
                if parsed.path == "/api/register":
                    self.register(db, body)
                elif parsed.path == "/api/login":
                    self.login(db, body)
                else:
                    session = self.current_session(db)
                    self.require_csrf(session)
                    if parsed.path == "/api/logout":
                        db.execute(
                            "DELETE FROM sessions WHERE token_hash = ?",
                            (
                                hashlib.sha256(
                                    self.cookie_token().encode("ascii")
                                ).hexdigest(),
                            ),
                        )
                        self.send_json(
                            200,
                            {"ok": True},
                            {"Set-Cookie": f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"},
                        )
                    elif parsed.path == "/api/snapshots":
                        self.create_snapshot(db, session, body)
                    elif parsed.path == "/api/transactions":
                        self.create_transaction(db, session, body)
                    elif parsed.path == "/api/recurring":
                        self.create_recurring(db, session, body)
                    elif parsed.path == "/api/settings":
                        self.update_settings(db, session, body)
                    else:
                        raise ApiError(404, "Not found.")
        except ApiError as error:
            self.send_json(error.status, {"error": error.message})
        except sqlite3.IntegrityError as error:
            message = "That scheduled occurrence already has an amount override." if "one_occurrence_override" in str(error) else "The record could not be saved because it conflicts with existing data."
            self.send_json(409, {"error": message})
        except sqlite3.Error:
            self.send_json(500, {"error": "The database request failed."})

    def do_PATCH(self):
        parsed = urlparse(self.path)
        try:
            body = self.read_json()
            with connect_db() as db:
                session = self.current_session(db)
                self.require_csrf(session)
                if parsed.path.startswith("/api/transactions/"):
                    transaction_id = self.path_id(parsed.path, "/api/transactions/")
                    self.update_transaction(db, session, transaction_id, body)
                elif parsed.path.startswith("/api/recurring/"):
                    recurring_id = self.path_id(parsed.path, "/api/recurring/")
                    if "active" in body:
                        self.set_recurring_active(db, session, recurring_id, body)
                    else:
                        self.update_recurring(db, session, recurring_id, body)
                else:
                    raise ApiError(404, "Not found.")
        except ApiError as error:
            self.send_json(error.status, {"error": error.message})
        except sqlite3.IntegrityError:
            self.send_json(409, {"error": "The record conflicts with an existing scheduled occurrence."})
        except sqlite3.Error:
            self.send_json(500, {"error": "The database request failed."})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        try:
            with connect_db() as db:
                session = self.current_session(db)
                self.require_csrf(session)
                if parsed.path.startswith("/api/recurring/"):
                    recurring_id = self.path_id(parsed.path, "/api/recurring/")
                    self.delete_recurring(db, session, recurring_id)
                else:
                    raise ApiError(404, "Not found.")
        except ApiError as error:
            self.send_json(error.status, {"error": error.message})
        except sqlite3.Error:
            self.send_json(500, {"error": "The database request failed."})

    @staticmethod
    def path_id(path, prefix):
        raw = path[len(prefix):]
        if not raw.isdigit() or int(raw) < 1:
            raise ApiError(404, "Not found.")
        return int(raw)

    @staticmethod
    def required_text(value, field, limit):
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
            raise ApiError(400, f"{field} is required and must be at most {limit} characters.")
        return value.strip()

    def register(self, db, body):
        email = self.required_text(body.get("email"), "Email", 254).lower()
        name = self.required_text(body.get("name"), "Name", 80)
        password = body.get("password")
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) is None:
            raise ApiError(400, "Enter a valid email address.")
        if not isinstance(password, str) or len(password) < 12 or len(password) > 1024:
            raise ApiError(400, "Password must be at least 12 characters.")
        salt, digest = new_password_hash(password)
        try:
            cursor = db.execute(
                "INSERT INTO users(email, name, password_salt, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                (email, name, salt, digest, now_utc()),
            )
        except sqlite3.IntegrityError as error:
            raise ApiError(409, "An account with that email already exists.") from error
        user_id = cursor.lastrowid
        db.execute("INSERT INTO settings(user_id) VALUES (?)", (user_id,))
        csrf, cookie = self.create_session(db, user_id)
        self.send_json(
            201,
            {"user": {"id": user_id, "email": email, "name": name}, "csrf": csrf},
            {"Set-Cookie": cookie},
        )

    def login(self, db, body):
        email = self.required_text(body.get("email"), "Email", 254)
        password = body.get("password")
        user = db.execute(
            "SELECT id, email, name, password_salt, password_hash FROM users WHERE email = ?",
            (email,),
        ).fetchone()
        if (
            user is None
            or not isinstance(password, str)
            or not hmac.compare_digest(
                password_digest(password, user["password_salt"]),
                user["password_hash"],
            )
        ):
            raise ApiError(401, "Email or password is incorrect.")
        csrf, cookie = self.create_session(db, user["id"])
        self.send_json(
            200,
            {
                "user": {
                    "id": user["id"],
                    "email": user["email"],
                    "name": user["name"],
                },
                "csrf": csrf,
            },
            {"Set-Cookie": cookie},
        )

    def get_me(self, db, session):
        settings = db.execute(
            "SELECT warning_threshold FROM settings WHERE user_id = ?",
            (session["id"],),
        ).fetchone()
        snapshot = db.execute(
            """SELECT as_of_date, balance, note FROM snapshots WHERE user_id = ?
               ORDER BY as_of_date DESC, id DESC LIMIT 1""",
            (session["id"],),
        ).fetchone()
        recurring = db.execute(
            """SELECT * FROM recurring WHERE user_id = ? AND deleted = 0
               ORDER BY active DESC, anchor_date, id""",
            (session["id"],),
        ).fetchall()
        actual_averages = recurring_actual_averages(db, session["id"])
        recurring_items = []
        for row in recurring:
            actuals = actual_averages.get(row["id"])
            item = dict(row)
            item["typical_amount"] = recurring_typical_amount(
                row, actual_averages
            )
            item["actual_count"] = actuals["count"] if actuals else 0
            recurring_items.append(item)
        self.send_json(
            200,
            {
                "user": {
                    "id": session["id"],
                    "email": session["email"],
                    "name": session["name"],
                },
                "csrf": session["csrf_token"],
                "threshold": settings["warning_threshold"] if settings else 1000,
                "snapshot": dict(snapshot) if snapshot else None,
                "recurring": recurring_items,
            },
        )

    def get_dashboard(self, db, session, parsed):
        query = parse_qs(parsed.query)
        try:
            days = int(query.get("days", ["180"])[0])
        except ValueError as error:
            raise ApiError(400, "days must be a whole number.") from error
        projection = build_projection(db, session["id"], days=days)
        today = date.today()
        next_month = add_months(today, 1)
        upcoming = [
            event
            for event in projection["events"]
            if today.isoformat() < event["date"] <= next_month.isoformat()
        ]
        self.send_json(
            200,
            {
                "projection": projection,
                "upcoming": upcoming,
                "next_month_count": sum(
                    today.isoformat() < event["date"] <= next_month.isoformat()
                    for event in projection["events"]
                ),
            },
        )

    def get_history(self, db, session, parsed):
        query = {}
        for pair in parsed.query.split("&"):
            if "=" in pair:
                key, value = pair.split("=", 1)
                query[key] = value
        try:
            offset = max(0, int(query.get("offset", "0")))
            limit = min(100, max(1, int(query.get("limit", "50"))))
        except ValueError as error:
            raise ApiError(400, "History offset and limit must be whole numbers.") from error
        rows = db.execute(
            """SELECT * FROM (
                 SELECT id, as_of_date AS date, 'balance' AS kind,
                        CASE WHEN note = '' THEN 'Balance snapshot' ELSE note END AS description,
                        balance AS amount, 'actual' AS status, created_at
                   FROM snapshots WHERE user_id = ?
                 UNION ALL
                 SELECT id, transaction_date AS date, 'transaction' AS kind, description,
                        amount, status, created_at
                   FROM transactions WHERE user_id = ?
               ) ORDER BY date DESC, created_at DESC, id DESC LIMIT ? OFFSET ?""",
            (session["id"], session["id"], limit + 1, offset),
        ).fetchall()
        has_more = len(rows) > limit
        self.send_json(
            200,
            {"items": [dict(row) for row in rows[:limit]], "has_more": has_more},
        )

    def get_export(self, db, session):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["record_type", "date", "description", "amount", "status", "created_at"])
        for row in db.execute(
            """SELECT date, record_type, description, amount, status, created_at FROM (
                 SELECT as_of_date AS date, 'balance' AS record_type,
                        CASE WHEN note = '' THEN 'Balance snapshot' ELSE note END AS description,
                        balance AS amount, 'actual' AS status, created_at
                   FROM snapshots WHERE user_id = ?
                 UNION ALL
                 SELECT transaction_date, 'transaction', description, amount, status, created_at
                   FROM transactions WHERE user_id = ?
               ) ORDER BY date, created_at""",
            (session["id"], session["id"]),
        ):
            values = list(row)
            values[2] = self.csv_safe(values[2])
            writer.writerow(values)
        body = output.getvalue().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="checking-history.csv"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def csv_safe(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + value
        return value

    def create_snapshot(self, db, session, body):
        balance = parse_money(body.get("balance"), "Balance")
        as_of = parse_date(body.get("date"), "Snapshot date")
        note = body.get("note", "")
        if not isinstance(note, str) or len(note) > 240:
            raise ApiError(400, "Note must be at most 240 characters.")
        db.execute(
            "INSERT INTO snapshots(user_id, as_of_date, balance, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (session["id"], as_of.isoformat(), balance, note.strip(), now_utc()),
        )
        self.send_json(201, {"ok": True})

    def create_transaction(self, db, session, body):
        transaction_date = parse_date(body.get("date"), "Transaction date")
        description = self.required_text(body.get("description"), "Description", 120)
        amount = parse_money(body.get("amount"))
        status = body.get("status", "actual")
        if status not in ("planned", "actual"):
            raise ApiError(400, "Status must be planned or actual.")
        recurrence_id = body.get("recurrence_id")
        recurrence_date = body.get("recurrence_date")
        if recurrence_id is not None:
            try:
                recurrence_id = int(recurrence_id)
            except (TypeError, ValueError) as error:
                raise ApiError(400, "Invalid recurring schedule.") from error
            if recurrence_date != transaction_date.isoformat():
                raise ApiError(400, "Recurring occurrence date must match the transaction date.")
            rule = db.execute(
                "SELECT id FROM recurring WHERE id = ? AND user_id = ?",
                (recurrence_id, session["id"]),
            ).fetchone()
            if rule is None:
                raise ApiError(400, "Recurring schedule not found.")
        db.execute(
            """INSERT INTO transactions(user_id, transaction_date, description, amount, status,
                                         recurrence_id, recurrence_date, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session["id"],
                transaction_date.isoformat(),
                description,
                amount,
                status,
                recurrence_id,
                recurrence_date,
                now_utc(),
                now_utc(),
            ),
        )
        self.send_json(201, {"ok": True})

    def update_transaction(self, db, session, transaction_id, body):
        row = db.execute(
            "SELECT * FROM transactions WHERE id = ? AND user_id = ?",
            (transaction_id, session["id"]),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Transaction not found.")
        status = body.get("status", row["status"])
        if status not in ("planned", "actual", "void"):
            raise ApiError(400, "Invalid transaction status.")
        transaction_date = parse_date(
            body.get("date", row["transaction_date"]), "Transaction date"
        )
        description = self.required_text(
            body.get("description", row["description"]), "Description", 120
        )
        amount = parse_money(body.get("amount", row["amount"]))
        if row["status"] == "actual" and status == "planned":
            raise ApiError(409, "An actual transaction cannot be changed back to planned.")
        db.execute(
            """UPDATE transactions SET transaction_date = ?, description = ?, amount = ?,
               status = ?, updated_at = ? WHERE id = ? AND user_id = ?""",
            (
                transaction_date.isoformat(),
                description,
                amount,
                status,
                now_utc(),
                transaction_id,
                session["id"],
            ),
        )
        self.send_json(200, {"ok": True})

    def create_recurring(self, db, session, body):
        description = self.required_text(body.get("description"), "Description", 120)
        amount = parse_money(body.get("amount"))
        amount_variable = body.get("amount_variable", False)
        if not isinstance(amount_variable, bool):
            raise ApiError(400, "amount_variable must be true or false.")
        emoji = self.recurring_emoji(body.get("emoji", ""))
        frequency = body.get("frequency")
        if frequency not in ("weekly", "biweekly", "monthly"):
            raise ApiError(400, "Frequency must be weekly, biweekly, or monthly.")
        anchor = parse_date(body.get("anchor_date"), "First occurrence")
        end_date = parse_optional_date(body.get("end_date"), "End date")
        if end_date is not None and end_date < anchor:
            raise ApiError(400, "End date cannot be before the first occurrence.")
        db.execute(
            """INSERT INTO recurring(user_id, description, amount, amount_variable, emoji,
                                     frequency, anchor_date, end_date, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session["id"],
                description,
                amount,
                int(amount_variable),
                emoji,
                frequency,
                anchor.isoformat(),
                end_date.isoformat() if end_date else None,
                now_utc(),
            ),
        )
        self.send_json(201, {"ok": True})

    @staticmethod
    def recurring_emoji(value):
        if not isinstance(value, str) or len(value) > 40 or any(ord(char) < 32 for char in value):
            raise ApiError(400, "Enter an emoji of at most 40 characters.")
        return value.strip()

    def update_recurring(self, db, session, recurring_id, body):
        row = db.execute(
            "SELECT * FROM recurring WHERE id = ? AND user_id = ? AND deleted = 0",
            (recurring_id, session["id"]),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Recurring schedule not found.")
        description = self.required_text(
            body.get("description", row["description"]), "Description", 120
        )
        amount = parse_money(body.get("amount", row["amount"]))
        amount_variable = body.get("amount_variable", bool(row["amount_variable"]))
        if not isinstance(amount_variable, bool):
            raise ApiError(400, "amount_variable must be true or false.")
        emoji = self.recurring_emoji(body.get("emoji", row["emoji"]))
        frequency = body.get("frequency", row["frequency"])
        if frequency not in ("weekly", "biweekly", "monthly"):
            raise ApiError(400, "Frequency must be weekly, biweekly, or monthly.")
        anchor = parse_date(body.get("anchor_date", row["anchor_date"]), "First occurrence")
        end_date = parse_optional_date(body.get("end_date", row["end_date"]), "End date")
        if end_date is not None and end_date < anchor:
            raise ApiError(400, "End date cannot be before the first occurrence.")
        db.execute(
            """UPDATE recurring SET description = ?, amount = ?, amount_variable = ?,
               emoji = ?, frequency = ?, anchor_date = ?, end_date = ?
               WHERE id = ? AND user_id = ?""",
            (
                description,
                amount,
                int(amount_variable),
                emoji,
                frequency,
                anchor.isoformat(),
                end_date.isoformat() if end_date else None,
                recurring_id,
                session["id"],
            ),
        )
        self.send_json(200, {"ok": True})

    def set_recurring_active(self, db, session, recurring_id, body):
        active = body.get("active")
        if not isinstance(active, bool):
            raise ApiError(400, "active must be true or false.")
        cursor = db.execute(
            """UPDATE recurring SET active = ?
               WHERE id = ? AND user_id = ? AND deleted = 0""",
            (int(active), recurring_id, session["id"]),
        )
        if cursor.rowcount == 0:
            raise ApiError(404, "Recurring schedule not found.")
        self.send_json(200, {"ok": True})

    def delete_recurring(self, db, session, recurring_id):
        row = db.execute(
            "SELECT id FROM recurring WHERE id = ? AND user_id = ? AND deleted = 0",
            (recurring_id, session["id"]),
        ).fetchone()
        if row is None:
            raise ApiError(404, "Recurring schedule not found.")
        timestamp = now_utc()
        db.execute(
            """UPDATE transactions SET status = 'void', updated_at = ?
               WHERE user_id = ? AND recurrence_id = ? AND status = 'planned'""",
            (timestamp, session["id"], recurring_id),
        )
        db.execute(
            """UPDATE recurring SET active = 0, deleted = 1
               WHERE id = ? AND user_id = ?""",
            (recurring_id, session["id"]),
        )
        self.send_json(200, {"ok": True})

    def update_settings(self, db, session, body):
        threshold = parse_money(body.get("threshold"), "Warning threshold")
        if threshold < 0:
            raise ApiError(400, "Warning threshold cannot be negative.")
        db.execute(
            "INSERT INTO settings(user_id, warning_threshold) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET warning_threshold = excluded.warning_threshold",
            (session["id"], threshold),
        )
        self.send_json(200, {"ok": True})


if __name__ == "__main__":
    initialize_database()
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Checking Projector listening on 0.0.0.0:{port}")
    server.serve_forever()
