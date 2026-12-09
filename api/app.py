import csv
import io
import logging
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timezone
from xml.etree import ElementTree as ET

from flask import Flask, Response, g, jsonify, request

try:  # optional: reads a local .env file if python-dotenv is installed
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from deadline_service import calculate_clearance_deadline
from registrar_client import fetch_all_students
from security import (
    hash_password,
    make_slip_token,
    make_token,
    read_slip_token,
    require_roles,
    verify_password,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

app = Flask(__name__)
DB_PATH = os.environ.get("HUB_DB_PATH", "clearance_hub.db")

STUDENT_ID_RULE = re.compile(r"^\d{4}-\d{5}$")
USERNAME_RULE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")
OFFICE_ORDER = ["Registrar", "Library", "Accounting", "Student Affairs"]
ALLOWED_OFFICES = set(OFFICE_ORDER)
ALLOWED_STATUSES = {"CLEARED", "HOLD"}
ALLOWED_PROGRAMS = {"IT", "IS", "CRIM", "AGRI", "EDMATH"}
REPORT_FORMATS = {"json", "csv", "xml"}

# Demo staff accounts. Passwords are NOT in the code: they come from SEED_PASSWORD.
STAFF_ACCOUNTS = [
    ("registrar_staff", "staff", "Registrar"),
    ("library_staff", "staff", "Library"),
    ("accounting_staff", "staff", "Accounting"),
    ("affairs_staff", "staff", "Student Affairs"),
    ("registrar_admin", "admin", ""),
]

ALLOWED_ORIGINS = {
    o.strip()
    for o in os.environ.get(
        "ALLOWED_ORIGINS", "http://127.0.0.1:5500,http://localhost:5500"
    ).split(",")
    if o.strip()
}

_seed_password = None


# ---------------------------------------------------------------- helpers
def err(message, status):
    """Error body that works for both the old and the new endpoints."""
    return jsonify({"error": message, "message": message}), status


def mask_id(student_id):
    """2023-59928 -> 2023-***28"""
    return student_id[:5] + "***" + student_id[-2:]


def get_db():
    """Open a SQLite connection that returns rows as dictionaries."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def get_seed_password():
    global _seed_password
    if _seed_password is None:
        _seed_password = os.environ.get("SEED_PASSWORD")
        if not _seed_password:
            _seed_password = secrets.token_urlsafe(9)
            print("=" * 60)
            print("SEED_PASSWORD is not set. Demo password for all accounts:")
            print(_seed_password)
            print("=" * 60)
    return _seed_password


def add_user(conn, username, role, student_id="", office=""):
    exists = conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
    if exists:
        return
    salt, pw_hash = hash_password(get_seed_password())
    conn.execute(
        "INSERT INTO users (username, password_hash, salt, role, student_id, office) VALUES (?, ?, ?, ?, ?, ?)",
        (username, pw_hash, salt, role, student_id, office),
    )


def seed_student_accounts(conn):
    rows = conn.execute("SELECT student_id FROM students").fetchall()
    for r in rows:
        if STUDENT_ID_RULE.match(r["student_id"]):
            add_user(conn, r["student_id"], "student", student_id=r["student_id"])


def init_db():
    """Create the Hub tables if they do not exist yet."""
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS students (
            student_id TEXT PRIMARY KEY,
            full_name TEXT NOT NULL,
            program_code TEXT NOT NULL,
            program_name TEXT NOT NULL,
            year_level INTEGER NOT NULL,
            email TEXT NOT NULL,
            enrollment_status TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS clearance_records (
            student_id TEXT NOT NULL,
            office TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (student_id, office),
            FOREIGN KEY (student_id) REFERENCES students(student_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            role TEXT NOT NULL,
            student_id TEXT DEFAULT '',
            office TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            student_id TEXT NOT NULL,
            office TEXT NOT NULL,
            detail TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)
    for username, role, office in STAFF_ACCOUNTS:
        add_user(conn, username, role, office=office)
    seed_student_accounts(conn)
    conn.commit()
    conn.close()


def upsert_students(students):
    conn = get_db()
    try:
        for s in students:
            conn.execute("""
                INSERT INTO students
                    (student_id, full_name, program_code, program_name, year_level, email, enrollment_status)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(student_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    program_code = excluded.program_code,
                    program_name = excluded.program_name,
                    year_level = excluded.year_level,
                    email = excluded.email,
                    enrollment_status = excluded.enrollment_status
            """, (
                s["student_id"], s["full_name"], s["program_code"],
                s["program_name"], s["year_level"], s["email"], s["enrollment_status"]
            ))
        seed_student_accounts(conn)
        conn.commit()
    finally:
        conn.close()


def compute_overall_status(enrollment_status, office_records):
    """Compute overall clearance status, including documented LOA handling."""
    if any(rec["status"] == "HOLD" for rec in office_records):
        return "HOLD"
    if office_records and all(rec["status"] == "CLEARED" for rec in office_records):
        return "CLEARED (LOA)" if enrollment_status == "LOA" else "CLEARED"
    if enrollment_status == "LOA":
        return "LOA (NO ACTIVE HOLDS)"
    return "PENDING"


def build_offices(records):
    """Always return all 4 offices. An office with no record yet shows as PENDING."""
    by_office = {r["office"]: r for r in records}
    result = []
    for office in OFFICE_ORDER:
        rec = by_office.get(office)
        if rec:
            result.append({
                "office": office,
                "status": rec["status"],
                "reason": rec["reason"] or "",
                "updated_at": rec["updated_at"],
            })
        else:
            result.append({
                "office": office,
                "status": "PENDING",
                "reason": "Waiting for office review",
                "updated_at": None,
            })
    return result


def save_clearance(conn, student_id, office, status, reason, actor):
    """Save a sign-off or hold and write it to the audit log (who, what, when)."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("""
        INSERT INTO clearance_records (student_id, office, status, reason, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(student_id, office) DO UPDATE SET
            status = excluded.status,
            reason = excluded.reason,
            updated_at = excluded.updated_at
    """, (student_id, office, status, reason, now))
    action = "SIGNOFF" if status == "CLEARED" else "HOLD"
    conn.execute(
        "INSERT INTO audit_log (actor, action, student_id, office, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (actor, action, student_id, office, reason, now),
    )
    return now


def staff_office_ok(office):
    """Staff can only act on their own office. Admin can act on any."""
    return g.user["r"] == "admin" or g.user.get("off") == office


def get_deadline_text():
    try:
        result = calculate_clearance_deadline(working_days=5)
    except Exception:
        return None
    if isinstance(result, dict):
        for key in ("deadline", "deadline_date", "date"):
            if result.get(key):
                return str(result[key])
        return None
    return str(result) if result else None


def build_report_rows():
    """Report rows with MASKED student IDs (safe to post)."""
    conn = get_db()
    students = conn.execute("SELECT * FROM students ORDER BY student_id").fetchall()
    records = conn.execute(
        "SELECT student_id, office, status, reason, updated_at FROM clearance_records"
    ).fetchall()
    conn.close()

    by_student = {}
    for rec in records:
        by_student.setdefault(rec["student_id"], []).append(rec)

    rows = []
    for s in students:
        offices = build_offices(by_student.get(s["student_id"], []))
        rows.append({
            "student_id": mask_id(s["student_id"]),
            "program_code": s["program_code"],
            "year_level": s["year_level"],
            "enrollment_status": s["enrollment_status"],
            "overall_status": compute_overall_status(s["enrollment_status"], offices),
        })
    return rows


# ------------------------------------------------------------------- CORS
@app.after_request
def add_cors_headers(resp):
    origin = request.headers.get("Origin")
    if origin in ALLOWED_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, OPTIONS"
    return resp


# ------------------------------------------------- endpoints the dashboard uses
@app.route("/api/auth/login", methods=["POST"])
def login():
    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))

    if not USERNAME_RULE.match(username) or not 1 <= len(password) <= 128:
        return err("Invalid username or password format.", 400)

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    conn.close()

    if not user or not verify_password(password, user["salt"], user["password_hash"]):
        return err("Wrong username or password.", 401)

    token = make_token(user["username"], user["role"], user["student_id"], user["office"])
    return jsonify({"token": token, "role": user["role"], "username": user["username"]}), 200


@app.route("/api/clearance/me", methods=["GET"])
@require_roles("student")
def my_clearance():
    student_id = g.user.get("sid", "")
    conn = get_db()
    student = conn.execute("SELECT * FROM students WHERE student_id = ?", (student_id,)).fetchone()
    if not student:
        conn.close()
        return err("Student record not found. Ask the Registrar to sync.", 404)
    records = conn.execute(
        "SELECT office, status, reason, updated_at FROM clearance_records WHERE student_id = ?",
        (student_id,),
    ).fetchall()
    conn.close()

    offices = build_offices(records)
    overall = compute_overall_status(student["enrollment_status"], offices)
    slip_token = make_slip_token(student_id) if overall == "CLEARED" else None

    return jsonify({
        "name": student["full_name"],
        "program": student["program_name"],
        "year": student["year_level"],
        "overall_status": overall,
        "deadline": get_deadline_text(),
        "offices": offices,
        "slip_token": slip_token,
    }), 200


@app.route("/api/clearance/decision", methods=["POST"])
@require_roles("staff", "admin")
def clearance_decision():
    body = request.get_json(silent=True) or {}
    student_id = str(body.get("student_id", "")).strip()
    status = str(body.get("status", "")).strip().upper()
    reason = str(body.get("reason", "")).strip()
    office = str(body.get("office", "")).strip() if g.user["r"] == "admin" else g.user.get("off", "")

    if not STUDENT_ID_RULE.match(student_id):
        return err("Student ID must look like 2023-59928.", 400)
    if office not in ALLOWED_OFFICES:
        return err(f"Invalid office. Allowed: {sorted(ALLOWED_OFFICES)}", 400)
    if status not in ALLOWED_STATUSES:
        return err("Status must be CLEARED or HOLD.", 400)
    if status == "HOLD" and not reason:
        return err("A reason is required when putting a HOLD.", 400)
    if len(reason) > 200:
        return err("Reason is too long (200 characters max).", 400)

    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM students WHERE student_id = ?", (student_id,)).fetchone():
            return err("Student not found.", 404)
        updated_at = save_clearance(conn, student_id, office, status, reason, g.user["u"])
        conn.commit()
    finally:
        conn.close()

    return jsonify({
        "message": "Saved",
        "student_id": student_id,
        "office": office,
        "status": status,
        "reason": reason,
        "updated_at": updated_at,
    }), 200


@app.route("/api/reports/registrar", methods=["GET"])
@require_roles("admin")
def registrar_report():
    fmt = request.args.get("format", "json").strip().lower()
    if fmt not in REPORT_FORMATS:
        return err("format must be json, csv or xml.", 400)

    rows = build_report_rows()

    if fmt == "json":
        return jsonify({"total_students": len(rows), "records": rows}), 200

    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.DictWriter(
            buffer,
            fieldnames=["student_id", "program_code", "year_level", "enrollment_status", "overall_status"],
        )
        writer.writeheader()
        writer.writerows(rows)
        return Response(buffer.getvalue(), mimetype="text/csv")

    root = ET.Element("clearance_report", total=str(len(rows)))
    for row in rows:
        item = ET.SubElement(root, "student")
        for key, value in row.items():
            ET.SubElement(item, key).text = str(value)
    return Response(ET.tostring(root, encoding="unicode"), mimetype="application/xml")


# ----------------------------------------------------------- /api/v1 endpoints
@app.route("/api/v1/health", methods=["GET"])
def health_check():
    return jsonify({"status": "ok", "service": "DNSC e-Clearance Hub API"}), 200


@app.route("/api/v1/registrar/sync", methods=["POST"])
@require_roles("admin")
def sync_registrar():
    try:
        students = fetch_all_students(page_size=10)
    except RuntimeError as e:
        return err(str(e), 502)
    upsert_students(students)
    return jsonify({"message": "Registrar masterlist synced", "count": len(students)}), 200


@app.route("/api/v1/students", methods=["GET"])
@require_roles("staff", "admin")
def list_students():
    program = request.args.get("program", "").strip().upper()
    enrollment = request.args.get("status", "").strip().upper()

    if program and program not in ALLOWED_PROGRAMS:
        return err(f"Invalid program. Allowed: {sorted(ALLOWED_PROGRAMS)}", 400)
    if enrollment and enrollment not in {"ENROLLED", "LOA"}:
        return err("Invalid status. Allowed: ENROLLED, LOA", 400)

    query = "SELECT * FROM students WHERE 1=1"
    params = []
    if program:
        query += " AND program_code = ?"
        params.append(program)
    if enrollment:
        query += " AND enrollment_status = ?"
        params.append(enrollment)
    query += " ORDER BY student_id"

    conn = get_db()
    rows = conn.execute(query, tuple(params)).fetchall()
    conn.close()

    students = [dict(r) for r in rows]
    return jsonify({"count": len(students), "students": students}), 200


@app.route("/api/v1/students/<student_id>/clearance", methods=["GET"])
@require_roles("student", "staff", "admin")
def get_student_clearance(student_id):
    if not STUDENT_ID_RULE.match(student_id):
        return err("student_id must match YYYY-NNNNN (e.g., 2023-59928)", 400)
    if g.user["r"] == "student" and g.user.get("sid") != student_id:
        return err("You can only view your own clearance.", 403)

    conn = get_db()
    student = conn.execute("SELECT * FROM students WHERE student_id = ?", (student_id,)).fetchone()
    if not student:
        conn.close()
        return err("Student not found", 404)

    records = conn.execute(
        "SELECT office, status, reason, updated_at FROM clearance_records WHERE student_id = ?",
        (student_id,),
    ).fetchall()
    conn.close()

    offices = build_offices(records)
    overall = compute_overall_status(student["enrollment_status"], offices)

    return jsonify({
        "student": dict(student),
        "overall_status": overall,
        "offices": offices,
    }), 200


@app.route("/api/v1/students/<student_id>/clearance", methods=["POST"])
@require_roles("staff", "admin")
def create_clearance_record(student_id):
    if not STUDENT_ID_RULE.match(student_id):
        return err("Invalid student_id format", 400)

    body = request.get_json(silent=True) or {}
    office = str(body.get("office", "")).strip()
    status = str(body.get("status", "")).strip().upper()
    reason = str(body.get("reason", "")).strip()

    if office not in ALLOWED_OFFICES:
        return err(f"Invalid office. Allowed: {sorted(ALLOWED_OFFICES)}", 400)
    if not staff_office_ok(office):
        return err("Staff can only update their own office.", 403)
    if status not in ALLOWED_STATUSES:
        return err("status must be CLEARED or HOLD", 400)
    if status == "HOLD" and not reason:
        return err("reason is required when placing a HOLD", 400)
    if len(reason) > 200:
        return err("reason is too long (200 characters max)", 400)

    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM students WHERE student_id = ?", (student_id,)).fetchone():
            return err("Student not found", 404)
        if conn.execute(
            "SELECT 1 FROM clearance_records WHERE student_id = ? AND office = ?", (student_id, office)
        ).fetchone():
            return err("Clearance record for this office already exists; use PATCH to update", 409)
        updated_at = save_clearance(conn, student_id, office, status, reason, g.user["u"])
        conn.commit()
    finally:
        conn.close()

    return jsonify({
        "message": "Clearance record created",
        "student_id": student_id,
        "office": office,
        "status": status,
        "reason": reason,
        "updated_at": updated_at,
    }), 201


@app.route("/api/v1/students/<student_id>/clearance/<office>", methods=["PATCH"])
@require_roles("staff", "admin")
def update_clearance_record(student_id, office):
    if not STUDENT_ID_RULE.match(student_id):
        return err("Invalid student_id format", 400)
    if office not in ALLOWED_OFFICES:
        return err(f"Invalid office. Allowed: {sorted(ALLOWED_OFFICES)}", 400)
    if not staff_office_ok(office):
        return err("Staff can only update their own office.", 403)

    body = request.get_json(silent=True) or {}
    status = str(body.get("status", "")).strip().upper()
    reason = str(body.get("reason", "")).strip()

    if status not in ALLOWED_STATUSES:
        return err("status must be CLEARED or HOLD", 400)
    if status == "HOLD" and not reason:
        return err("reason is required when placing a HOLD", 400)
    if len(reason) > 200:
        return err("reason is too long (200 characters max)", 400)

    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM students WHERE student_id = ?", (student_id,)).fetchone():
            return err("Student not found", 404)
        updated_at = save_clearance(conn, student_id, office, status, reason, g.user["u"])
        conn.commit()
    finally:
        conn.close()

    return jsonify({
        "message": "Clearance updated",
        "student_id": student_id,
        "office": office,
        "status": status,
        "reason": reason,
        "updated_at": updated_at,
    }), 200


@app.route("/api/v1/offices/<office>/holds", methods=["GET"])
@require_roles("staff", "admin")
def get_office_holds(office):
    if office not in ALLOWED_OFFICES:
        return err(f"Invalid office. Allowed: {sorted(ALLOWED_OFFICES)}", 400)

    conn = get_db()
    rows = conn.execute("""
        SELECT s.student_id, s.full_name, s.program_code, c.reason, c.updated_at
        FROM clearance_records c
        JOIN students s ON s.student_id = c.student_id
        WHERE c.office = ? AND c.status = 'HOLD'
        ORDER BY s.student_id
    """, (office,)).fetchall()
    conn.close()

    holds = [dict(r) for r in rows]
    return jsonify({"office": office, "hold_count": len(holds), "students_on_hold": holds}), 200


@app.route("/api/v1/deadline", methods=["GET"])
def get_deadline():
    raw_days = request.args.get("days", "5")
    raw_start = request.args.get("start", "").strip()

    try:
        days = int(raw_days)
        if not 1 <= days <= 60:
            raise ValueError
    except ValueError:
        return err("days must be an integer between 1 and 60", 400)

    start_date = None
    if raw_start:
        try:
            start_date = date.fromisoformat(raw_start)
        except ValueError:
            return err("start must be a valid YYYY-MM-DD date", 400)

    try:
        result = calculate_clearance_deadline(start_date=start_date, working_days=days)
    except RuntimeError as e:
        return err(str(e), 502)

    return jsonify(result), 200


@app.route("/api/v1/reports/clearance", methods=["GET"])
@require_roles("staff", "admin")
def clearance_summary_report():
    rows = build_report_rows()
    return jsonify({"total_students": len(rows), "records": rows}), 200


@app.route("/api/v1/slips/verify", methods=["GET"])
@require_roles("staff", "admin")
def verify_slip():
    """Any office can check a clearance slip (QR code or short code)."""
    token = request.args.get("token", "").strip()
    if not token or len(token) > 200:
        return err("token is required (max 200 characters)", 400)

    student_id = read_slip_token(token)
    if not student_id or not STUDENT_ID_RULE.match(student_id):
        return jsonify({"valid": False, "reason": "Slip is fake, tampered or expired"}), 200

    conn = get_db()
    student = conn.execute("SELECT * FROM students WHERE student_id = ?", (student_id,)).fetchone()
    records = conn.execute(
        "SELECT office, status, reason, updated_at FROM clearance_records WHERE student_id = ?",
        (student_id,),
    ).fetchall()
    conn.close()

    if not student:
        return jsonify({"valid": False, "reason": "Student not found"}), 200

    overall = compute_overall_status(student["enrollment_status"], build_offices(records))
    if overall != "CLEARED":
        return jsonify({"valid": False, "reason": "Student is no longer fully cleared"}), 200

    return jsonify({
        "valid": True,
        "student_id": mask_id(student_id),
        "name": student["full_name"],
        "overall_status": overall,
    }), 200


@app.route("/api/v1/audit", methods=["GET"])
@require_roles("admin")
def get_audit_log():
    conn = get_db()
    rows = conn.execute(
        "SELECT actor, action, student_id, office, detail, created_at FROM audit_log ORDER BY id DESC LIMIT 100"
    ).fetchall()
    conn.close()
    return jsonify({"count": len(rows), "entries": [dict(r) for r in rows]}), 200


@app.errorhandler(500)
def handle_internal_error(e):
    logging.exception("Unexpected server error: %s", e)
    return err("An internal server error occurred.", 500)


if __name__ == "__main__":
    init_db()

    # First run: load the Registrar masterlist automatically
    conn = get_db()
    student_count = conn.execute("SELECT COUNT(*) FROM students").fetchone()[0]
    conn.close()
    if student_count == 0:
        try:
            upsert_students(fetch_all_students(page_size=10))
            logging.info("Registrar masterlist loaded.")
        except RuntimeError as e:
            logging.warning("Registrar sync skipped: %s", e)

    port = int(os.environ.get("PORT", "5000"))
    app.run(host="127.0.0.1", port=port, debug=False)
