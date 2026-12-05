"""FastAPI + Jinja2 web interface for the SIR Management System.

All database access uses visible, parameterized SQL via psycopg3.
No ORM or JavaScript framework is used.
"""
from __future__ import annotations

import csv
import os
from contextlib import contextmanager
from io import StringIO
from pathlib import Path

import psycopg
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from passlib.context import CryptContext
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from starlette.middleware.sessions import SessionMiddleware

from acceptability_tree import (
    AcceptabilityDecision,
    CRITERIA_DESCRIPTIONS,
    evaluate_voter_acceptability,
    get_tree_rules_text,
)

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://sir:sir@localhost:5432/sir")
pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")

app = FastAPI(title="SIR Management System")
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET", "dev-change-me-for-local-coursework"),
)
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


@contextmanager
def db():
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        yield conn


def current(request: Request) -> dict:
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in")
    return user


def require(request: Request, role: str) -> dict:
    user = current(request)
    if user["role"] != role:
        raise HTTPException(status_code=403, detail="Role permission denied")
    return user


def set_flash(request: Request, category: str, text: str) -> None:
    request.session["flash"] = {"category": category, "text": text}


def pop_flash(request: Request) -> dict | None:
    return request.session.pop("flash", None)


def _pg_message(exc: psycopg.Error) -> str:
    diag = getattr(exc, "diag", None)
    if diag and diag.message_primary:
        return diag.message_primary
    return str(exc).splitlines()[0]


def _process_verification_with_ai(conn: psycopg.Connection, request_id: int) -> AcceptabilityDecision:
    """Run the Decision Tree classifier on an OPEN verification request and record the outcome."""
    row = conn.execute(
        """
        SELECT vr.request_id, vr.epic, ef.payload,
               v.name, v.age, v.house_no, v.relation_name, v.status
        FROM verification_request vr
        JOIN enumeration_form ef ON ef.form_id = vr.form_id
        JOIN voter v ON v.epic = vr.epic
        WHERE vr.request_id = %s
        """,
        (request_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Verification request not found")

    decision = evaluate_voter_acceptability(row, row["payload"])
    conn.execute(
        "SELECT fn_record_verification(%s, %s, %s)",
        (request_id, decision.acceptable, decision.report_text),
    )
    return decision


@app.exception_handler(psycopg.OperationalError)
def db_connection_error(request: Request, exc: psycopg.OperationalError):
    return templates.TemplateResponse(
        request,
        "message.html",
        {
            "title": "Database Connection Error",
            "category": "danger",
            "message": (
                f"Could not connect to PostgreSQL ({_pg_message(exc)}). "
                "Ensure the PostgreSQL service is running, DATABASE_URL is set correctly, "
                "and db/schema.sql has been applied."
            ),
            "back_url": "/",
            "back_label": "Back to sign in",
        },
        status_code=503,
    )


@app.exception_handler(psycopg.Error)
def db_query_error(request: Request, exc: psycopg.Error):
    return templates.TemplateResponse(
        request,
        "message.html",
        {
            "title": "Database Error",
            "category": "danger",
            "message": (
                f"Database error: {_pg_message(exc)}. "
                "Verify that db/schema.sql, etl/load_roll.py, and seed.py have been run."
            ),
            "back_url": "/",
            "back_label": "Back to sign in",
        },
        status_code=500,
    )


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(
        request,
        "login.html",
        {"title": "Sign in — SIR Management", "flash": pop_flash(request)},
    )


@app.get("/voter/status", response_class=HTMLResponse)
def voter_status(request: Request, epic: str):
    cleaned = epic.strip().upper()
    with db() as conn:
        voter = conn.execute(
            """
            SELECT v.epic, v.name, v.status, v.acceptability, v.part_no, v.section_no, v.updated_at,
                   p.name AS booth_name
            FROM voter v
            JOIN part p ON p.part_no = v.part_no
            WHERE v.epic = %s
            """,
            (cleaned,),
        ).fetchone()

    if not voter:
        return templates.TemplateResponse(
            request,
            "message.html",
            {
                "title": "Voter status not found",
                "category": "warning",
                "message": f"No voter record was found for EPIC '{cleaned}'.",
                "back_url": "/",
                "back_label": "Back to sign in",
            },
            status_code=404,
        )

    return templates.TemplateResponse(
        request,
        "message.html",
        {
            "title": f"Voter status — {voter['epic']}",
            "category": "info",
            "message": (
                f"{voter['name']} ({voter['epic']}) — Status: {voter['status']} | "
                f"Acceptability: {voter['acceptability']} | "
                f"Part {voter['part_no']} ({voter['booth_name']}), Section {voter['section_no']} | "
                f"Last updated: {voter['updated_at']}"
            ),
            "back_url": "/",
            "back_label": "Back to sign in",
        },
    )


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    with db() as conn:
        user = conn.execute(
            """
            SELECT user_id, username, password_hash, role, voter_epic, blo_id
            FROM app_user
            WHERE username = %s
            """,
            (username.strip(),),
        ).fetchone()

    if not user or not pwd.verify(password, user["password_hash"]):
        set_flash(request, "danger", "Invalid username or password.")
        return RedirectResponse("/", status_code=303)

    request.session["user"] = {
        key: user[key] for key in ("user_id", "username", "role", "voter_epic", "blo_id")
    }
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/", status_code=303)
    flash = pop_flash(request)

    if user["role"] == "VOTER":
        with db() as conn:
            voter = conn.execute(
                """
                SELECT v.*, p.name AS booth_name, s.section_name, b.full_name AS blo_name
                FROM voter v
                JOIN part p ON p.part_no = v.part_no
                JOIN section s ON s.part_no = v.part_no AND s.section_no = v.section_no
                LEFT JOIN blo b ON b.blo_id = v.assigned_blo_id
                WHERE v.epic = %s
                """,
                (user["voter_epic"],),
            ).fetchone()
            forms = conn.execute(
                """
                SELECT form_id, status, error_reason, payload, submitted_at, validated_at
                FROM enumeration_form
                WHERE epic = %s
                ORDER BY submitted_at DESC
                LIMIT 10
                """,
                (user["voter_epic"],),
            ).fetchall()
            migrations = conn.execute(
                """
                SELECT migration_id, from_address, to_address, reported_at, applied_at
                FROM migration_record
                WHERE epic = %s
                ORDER BY reported_at DESC
                LIMIT 10
                """,
                (user["voter_epic"],),
            ).fetchall()
            notifications = conn.execute(
                """
                SELECT notification_id, request_id, title, message, is_read, created_at
                FROM voter_notification
                WHERE epic = %s
                ORDER BY created_at DESC
                LIMIT 20
                """,
                (user["voter_epic"],),
            ).fetchall()

        unread_count = sum(1 for n in notifications if not n["is_read"])

        return templates.TemplateResponse(
            request,
            "voter.html",
            {
                "title": "Voter Dashboard — SIR Management",
                "user": user,
                "voter": voter,
                "forms": forms,
                "migrations": migrations,
                "notifications": notifications,
                "unread_count": unread_count,
                "flash": flash,
            },
        )

    if user["role"] == "BLO":
        with db() as conn:
            blo_info = conn.execute(
                """
                SELECT b.blo_id, b.username, b.full_name, b.part_no, b.ai_mode,
                       p.assembly_constituency, p.name AS booth_name
                FROM blo b
                JOIN part p ON p.part_no = b.part_no
                WHERE b.blo_id = %s
                """,
                (user["blo_id"],),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT *
                FROM v_blo_assigned_voters
                WHERE blo_id = %s
                ORDER BY serial_no
                """,
                (user["blo_id"],),
            ).fetchall()
            reqs = conn.execute(
                """
                SELECT vr.request_id, vr.form_id, vr.epic, vr.status, vr.created_at,
                       ef.payload, v.name AS current_name, v.age AS current_age,
                       v.house_no AS current_house_no, v.relation_name,
                       v.status AS current_status, v.acceptability
                FROM verification_request vr
                JOIN enumeration_form ef ON ef.form_id = vr.form_id
                JOIN voter v ON v.epic = vr.epic
                WHERE vr.blo_id = %s AND vr.status = 'OPEN'
                ORDER BY vr.created_at
                """,
                (user["blo_id"],),
            ).fetchall()

        for r in reqs:
            preview_voter = {
                "name": r["current_name"],
                "age": r["current_age"],
                "house_no": r["current_house_no"],
                "relation_name": r["relation_name"],
                "status": r["current_status"],
            }
            r["ai_preview"] = evaluate_voter_acceptability(preview_voter, r["payload"])

        ai_mode = bool(blo_info["ai_mode"]) if blo_info else False

        return templates.TemplateResponse(
            request,
            "blo.html",
            {
                "title": "BLO Dashboard — SIR Management",
                "user": user,
                "blo": blo_info,
                "ai_mode": ai_mode,
                "criteria": CRITERIA_DESCRIPTIONS,
                "tree_rules": get_tree_rules_text(),
                "rows": rows,
                "requests": reqs,
                "flash": flash,
            },
        )

    if user["role"] != "ADMIN":
        raise HTTPException(status_code=403, detail="Unknown user role")

    with db() as conn:
        sums = conn.execute("SELECT * FROM part_summary ORDER BY part_no").fetchall()
        statuses = conn.execute("SELECT * FROM status_summary ORDER BY status").fetchall()
        sections = conn.execute(
            "SELECT * FROM section_summary ORDER BY part_no, section_no"
        ).fetchall()
        pending = conn.execute("SELECT * FROM pending_by_blo ORDER BY blo_id").fetchall()
        blos = conn.execute(
            "SELECT blo_id, full_name, part_no FROM blo WHERE active ORDER BY part_no, full_name"
        ).fetchall()
        configs = conn.execute(
            """
            SELECT config_id, start_date, end_date, approved, approved_by, approved_at
            FROM sir_config
            ORDER BY config_id DESC
            LIMIT 10
            """
        ).fetchall()

    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "title": "Administrator Dashboard — SIR Management",
            "user": user,
            "sums": sums,
            "statuses": statuses,
            "sections": sections,
            "pending": pending,
            "blos": blos,
            "configs": configs,
            "flash": flash,
        },
    )


# Process 1.0 (Receive) -> Process 2.1 (Validate) -> Process 2.2 (Send Verification Request)
@app.post("/voter/form")
def submit_form(
    request: Request,
    name: str = Form(""),
    age: str = Form(""),
    house_no: str = Form(""),
):
    user = require(request, "VOTER")
    payload = {"name": name.strip(), "age": age.strip(), "house_no": house_no.strip()}
    try:
        with db() as conn:
            form_id = conn.execute(
                "SELECT fn_submit_form(%s, %s::jsonb) AS form_id",
                (user["voter_epic"], Jsonb(payload)),
            ).fetchone()["form_id"]
            status = conn.execute(
                "SELECT fn_validate_form(%s) AS status",
                (form_id,),
            ).fetchone()["status"]

            if status == "VALID":
                try:
                    with conn.transaction():
                        req_id = conn.execute(
                            "SELECT fn_send_verification_request(%s) AS request_id",
                            (form_id,),
                        ).fetchone()["request_id"]
                        blo_mode = conn.execute(
                            """
                            SELECT b.ai_mode
                            FROM verification_request vr
                            JOIN blo b ON b.blo_id = vr.blo_id
                            WHERE vr.request_id = %s
                            """,
                            (req_id,),
                        ).fetchone()
                        if blo_mode and blo_mode["ai_mode"]:
                            _process_verification_with_ai(conn, req_id)
                except psycopg.Error as exc:
                    set_flash(
                        request,
                        "warning",
                        f"Form #{form_id} is VALID, but could not be queued for BLO verification: "
                        f"{_pg_message(exc)}",
                    )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Could not submit enumeration form: {_pg_message(exc)}")
        return RedirectResponse("/dashboard", status_code=303)

    return RedirectResponse(f"/voter/form/{form_id}", status_code=303)


# Read-only Acknowledgement & Validation Outcome View for Process 1.0 / 2.1 / 2.2
@app.get("/voter/form/{form_id}", response_class=HTMLResponse)
def validate_view(request: Request, form_id: int):
    user = require(request, "VOTER")
    flash = pop_flash(request)
    with db() as conn:
        form_row = conn.execute(
            """
            SELECT ef.form_id, ef.epic, ef.status, ef.error_reason,
                   vr.request_id, vr.status AS verification_status, vr.field_report
            FROM enumeration_form ef
            LEFT JOIN verification_request vr ON vr.form_id = ef.form_id
            WHERE ef.form_id = %s
            """,
            (form_id,),
        ).fetchone()
        if not form_row or form_row["epic"] != user["voter_epic"]:
            raise HTTPException(status_code=404, detail="Enumeration form not found")

    status = form_row["status"]
    if status == "VALID":
        if form_row["request_id"]:
            if form_row["verification_status"] == "VERIFIED":
                msg = (
                    f"Acknowledgement: Form #{form_id} was automatically verified "
                    f"(Verification Request #{form_row['request_id']}). "
                    f"Report: {form_row['field_report'] or 'Accepted'}"
                )
                category = "success"
            elif form_row["verification_status"] == "REJECTED":
                msg = (
                    f"Form #{form_id} was rejected during verification "
                    f"(Verification Request #{form_row['request_id']}). "
                    f"Reason: {form_row['field_report'] or 'Unacceptable'}. "
                    "A notification has been sent to your profile."
                )
                category = "danger"
            else:
                msg = (
                    f"Acknowledgement: Form #{form_id} passed validation and was sent to your "
                    f"assigned BLO (Verification Request #{form_row['request_id']}, "
                    f"status: {form_row['verification_status']})."
                )
                category = "success"
        else:
            msg = (
                flash["text"]
                if flash
                else f"Form #{form_id} is VALID, but no BLO verification request has been queued yet."
            )
            category = "warning"
    elif status == "INVALID":
        msg = (
            f"Form #{form_id} is INVALID: "
            f"{form_row['error_reason'] or 'Please correct the details and resubmit.'}"
        )
        category = "danger"
    else:
        msg = f"Form #{form_id} has been received (status: {status})."
        category = "info"

    return templates.TemplateResponse(
        request,
        "message.html",
        {
            "title": f"Enumeration Form #{form_id} — {status}",
            "category": category,
            "message": msg,
            "back_url": "/dashboard",
            "back_label": "Back to dashboard",
        },
    )


# Process 4.0: Record Migration
@app.post("/voter/migration")
def migration(
    request: Request,
    from_address: str = Form(...),
    to_address: str = Form(...),
):
    user = require(request, "VOTER")
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT fn_record_migration(%s, %s, %s) AS migration_id",
                (user["voter_epic"], from_address, to_address),
            ).fetchone()
        set_flash(
            request,
            "success",
            f"Migration request #{row['migration_id']} recorded. It will be applied during the approved SIR roll update.",
        )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Could not record migration: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Voter Notification Read Receipt
@app.post("/voter/notifications/{notification_id}/read")
def mark_notification_read(request: Request, notification_id: int):
    user = require(request, "VOTER")
    with db() as conn:
        conn.execute(
            """
            UPDATE voter_notification
            SET is_read = true
            WHERE notification_id = %s AND epic = %s
            """,
            (notification_id, user["voter_epic"]),
        )
    return RedirectResponse("/dashboard", status_code=303)


# BLO Verification Mode Toggle (AI Mode vs Manual Mode)
@app.post("/blo/mode")
def set_blo_mode(request: Request, mode: str = Form(...)):
    user = require(request, "BLO")
    cleaned = mode.strip().lower()
    if cleaned not in ("ai", "manual"):
        raise HTTPException(status_code=400, detail="Mode must be 'ai' or 'manual'")
    ai_enabled = cleaned == "ai"
    with db() as conn:
        conn.execute(
            "UPDATE blo SET ai_mode = %s WHERE blo_id = %s",
            (ai_enabled, user["blo_id"]),
        )
    if ai_enabled:
        set_flash(
            request,
            "info",
            "Switched to AI Mode (Decision Tree): new submissions will be auto-evaluated, "
            "and you can run AI Auto-Review on open requests below.",
        )
    else:
        set_flash(
            request,
            "info",
            "Switched to Manual Mode: open verification requests await your manual field report.",
        )
    return RedirectResponse("/dashboard", status_code=303)


# BLO AI Mode: Auto-evaluate all OPEN verification requests with Decision Tree
@app.post("/blo/ai/run")
def run_ai_auto_review(request: Request):
    user = require(request, "BLO")
    accepted = 0
    rejected = 0
    try:
        with db() as conn:
            open_reqs = conn.execute(
                """
                SELECT request_id
                FROM verification_request
                WHERE blo_id = %s AND status = 'OPEN'
                ORDER BY created_at
                """,
                (user["blo_id"],),
            ).fetchall()
            for r in open_reqs:
                decision = _process_verification_with_ai(conn, r["request_id"])
                if decision.acceptable:
                    accepted += 1
                else:
                    rejected += 1
        if accepted + rejected == 0:
            set_flash(request, "info", "No open verification requests to evaluate.")
        else:
            note = (
                f" Rejection notification(s) sent to {rejected} voter profile(s)."
                if rejected
                else ""
            )
            set_flash(
                request,
                "success",
                f"AI Decision Tree processed {accepted + rejected} request(s): "
                f"{accepted} accepted (ACCEPTABLE), {rejected} rejected (UNACCEPTABLE).{note}",
            )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"AI auto-review failed: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# BLO AI Mode: Auto-evaluate a single OPEN verification request with Decision Tree
@app.post("/blo/ai/evaluate/{request_id}")
def run_ai_single_review(request: Request, request_id: int):
    user = require(request, "BLO")
    try:
        with db() as conn:
            owner = conn.execute(
                "SELECT blo_id FROM verification_request WHERE request_id = %s",
                (request_id,),
            ).fetchone()
            if not owner or owner["blo_id"] != user["blo_id"]:
                raise HTTPException(status_code=403, detail="Verification request is not assigned to you")
            decision = _process_verification_with_ai(conn, request_id)
        if decision.acceptable:
            set_flash(
                request,
                "success",
                f"AI Decision Tree marked Request #{request_id} VERIFIED (ACCEPTABLE).",
            )
        else:
            set_flash(
                request,
                "warning",
                f"AI Decision Tree marked Request #{request_id} REJECTED (UNACCEPTABLE) "
                "and sent a notification to the voter's profile.",
            )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"AI evaluation failed: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Process 2.3: BLO submits verification result & field report (Manual Mode)
@app.post("/blo/verification/{request_id}")
def verify(
    request: Request,
    request_id: int,
    verified: bool = Form(...),
    field_report: str = Form(...),
):
    user = require(request, "BLO")
    try:
        with db() as conn:
            owner = conn.execute(
                "SELECT blo_id FROM verification_request WHERE request_id = %s",
                (request_id,),
            ).fetchone()
            if not owner or owner["blo_id"] != user["blo_id"]:
                raise HTTPException(status_code=403, detail="Verification request is not assigned to you")

            conn.execute(
                "SELECT fn_record_verification(%s, %s, %s)",
                (request_id, verified, field_report),
            )
        if verified:
            set_flash(request, "success", f"Verification request #{request_id} marked VERIFIED (ACCEPTABLE).")
        else:
            set_flash(
                request,
                "warning",
                f"Verification request #{request_id} marked REJECTED (UNACCEPTABLE). "
                "A rejection notification has been sent to the voter's profile.",
            )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Verification update failed: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Process 3.0: Manage Booth & BLO Allocation
@app.post("/admin/assign")
def assign_blo(request: Request, part_no: int = Form(...), blo_id: int = Form(...)):
    require(request, "ADMIN")
    try:
        with db() as conn:
            count = conn.execute(
                "SELECT fn_assign_booth_and_blo(%s, %s) AS n",
                (part_no, blo_id),
            ).fetchone()["n"]
        set_flash(request, "success", f"Assigned {count} voter(s) in Part {part_no} to BLO #{blo_id}.")
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Booth/BLO assignment failed: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Process 5.0: SIR Configuration & Approval
@app.post("/admin/config")
def config(
    request: Request,
    start_date: str = Form(...),
    end_date: str = Form(...),
    approve: bool = Form(False),
):
    user = require(request, "ADMIN")
    try:
        with db() as conn:
            conn.execute(
                """
                INSERT INTO sir_config(start_date, end_date, approved, approved_by, approved_at)
                VALUES (%s, %s, %s, %s, CASE WHEN %s THEN now() END)
                """,
                (start_date, end_date, approve, user["username"] if approve else None, approve),
            )
        state = "approved" if approve else "saved (unapproved)"
        set_flash(request, "success", f"SIR window {start_date} to {end_date} {state}.")
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Could not save SIR configuration: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Process 5.0: Apply Electoral Roll Update
@app.post("/admin/apply")
def apply_roll_update(request: Request):
    require(request, "ADMIN")
    try:
        with db() as conn:
            count = conn.execute("SELECT fn_apply_roll_update() AS n").fetchone()["n"]
        set_flash(
            request,
            "success",
            f"Electoral roll update completed cleanly: {count} verified migration(s) applied.",
        )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Roll update blocked (transaction rolled back): {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Process 6.0: Export SIR Summary Report (CSV)
@app.get("/admin/report.csv")
def report(request: Request):
    require(request, "ADMIN")
    with db() as conn:
        rows = conn.execute("SELECT * FROM part_summary ORDER BY part_no").fetchall()

    buf = StringIO()
    fieldnames = (
        list(rows[0].keys())
        if rows
        else ["part_no", "assembly_constituency", "booth_name", "electors", "male", "female", "third_gender"]
    )
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sir-report.csv"},
    )
