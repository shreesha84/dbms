"""FastAPI + Jinja2 web interface for the SIR Management System.

All database access uses visible, parameterized SQL via psycopg3.
No ORM or JavaScript framework is used.

Key guarantees:
- SESSION_SECRET is strictly required at startup.
- Public lookup never exposes voter names.
- Rejecting a verification request leaves the voter's roll record unchanged.
- UNACCEPTABLE tree outcomes, name changes, and address changes always route
  to an officer for human decision.
- Only one open verification request is allowed per voter.
"""
from __future__ import annotations

import csv
import os
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from passlib.context import CryptContext
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from starlette.middleware.sessions import SessionMiddleware

from acceptability_tree import (
    AcceptabilityDecision,
    DEFAULT_AGE_TOLERANCE,
    DEFAULT_NAME_SIMILARITY_THRESHOLD,
    evaluate_voter_acceptability,
    get_criteria_descriptions,
    get_tree_rules_text,
)
from audit_chain import verify_audit_chain
from duplicate_finder import find_candidate_duplicates
from household_check import check_unusual_households, evaluate_planted_odd_households
from simulator import run_simulation


def load_session_secret() -> str:
    """Require a non-empty SESSION_SECRET environment variable."""
    secret = os.getenv("SESSION_SECRET", "").strip()
    if not secret:
        raise RuntimeError(
            "SESSION_SECRET environment variable is required and cannot be empty. "
            "Set it before starting the app (e.g. $env:SESSION_SECRET = 'your-random-secret')."
        )
    return secret


DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://sir:sir@localhost:5432/sir")
pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")

BASE_DIR = Path(__file__).resolve().parent
app = FastAPI(title="SIR Management System")
app.add_middleware(SessionMiddleware, secret_key=load_session_secret())
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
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


def _get_rule_settings(conn: psycopg.Connection) -> dict[str, Any]:
    """Read adjustable rule settings from PostgreSQL (falling back to defaults)."""
    row = conn.execute(
        """
        SELECT name_similarity_threshold, age_tolerance, updated_by, updated_at
        FROM rule_settings
        WHERE id = 1
        """
    ).fetchone()
    if not row:
        return {
            "name_similarity_threshold": DEFAULT_NAME_SIMILARITY_THRESHOLD,
            "age_tolerance": DEFAULT_AGE_TOLERANCE,
            "updated_by": "default",
            "updated_at": None,
        }
    return {
        "name_similarity_threshold": float(row["name_similarity_threshold"]),
        "age_tolerance": int(row["age_tolerance"]),
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def _evaluate_and_record_trace(
    conn: psycopg.Connection,
    request_id: int,
    *,
    allow_auto_verify: bool = False,
) -> AcceptabilityDecision:
    """Compute and save the decision trace on a verification request.

    Safety rules:
    - UNACCEPTABLE results NEVER reject a voter automatically.
    - Name or address changes ALWAYS remain OPEN for officer review.
    - Auto-verification only happens when allow_auto_verify=True AND the
      decision tree returns ACCEPTABLE with no name/address change.
    """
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

    settings = _get_rule_settings(conn)
    decision = evaluate_voter_acceptability(
        row,
        row["payload"],
        name_similarity_threshold=settings["name_similarity_threshold"],
        age_tolerance=settings["age_tolerance"],
    )
    trace = decision.to_trace_dict()

    if allow_auto_verify and not decision.needs_officer_review:
        conn.execute(
            "SELECT fn_record_verification(%s, true, %s)",
            (request_id, decision.report_text),
        )
        conn.execute(
            """
            UPDATE verification_request
            SET decision_trace = %s::jsonb,
                decided_by     = 'decision-tree (auto)'
            WHERE request_id = %s
            """,
            (Jsonb(trace), request_id),
        )
    else:
        # Leave OPEN for human officer review — never auto-reject!
        trace["routing"] = "OFFICER_REVIEW"
        conn.execute(
            """
            UPDATE verification_request
            SET decision_trace = %s::jsonb
            WHERE request_id = %s
            """,
            (Jsonb(trace), request_id),
        )
    return decision


def _fetch_all_voters(conn: psycopg.Connection) -> list[dict[str, Any]]:
    return conn.execute(
        """
        SELECT v.epic, v.part_no, v.section_no, s.section_name, v.serial_no,
               v.name, v.relation_type, v.relation_name, v.house_no,
               v.age, v.gender, v.status, v.acceptability
        FROM voter v
        JOIN section s ON s.part_no = v.part_no AND s.section_no = v.section_no
        ORDER BY v.part_no, v.serial_no
        """
    ).fetchall()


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
                "Ensure PostgreSQL is running, DATABASE_URL is set correctly, "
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
        {"title": "Sign in — SIR Management System", "flash": pop_flash(request)},
    )


# Public status lookup: intentionally omits voter name (privacy rule, Step 1)
@app.get("/voter/status", response_class=HTMLResponse)
def voter_status(request: Request, epic: str):
    cleaned = epic.strip().upper()
    with db() as conn:
        voter = conn.execute(
            """
            SELECT v.epic, v.status, v.acceptability, v.part_no, v.section_no, v.updated_at,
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
            "title": f"Roll Status — {voter['epic']}",
            "category": "info",
            "message": (
                f"EPIC {voter['epic']} — Status: {voter['status']} | "
                f"Acceptability: {voter['acceptability']} | "
                f"Part {voter['part_no']} ({voter['booth_name']}), Section {voter['section_no']} | "
                f"Last updated: {voter['updated_at']}. "
                "Personal names are omitted from public lookup."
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
            traces = conn.execute(
                """
                SELECT vr.request_id, vr.form_id, vr.status, vr.field_report,
                       vr.decision_trace, vr.decided_by, vr.created_at, vr.completed_at,
                       ef.payload, ef.submitted_at, b.full_name AS blo_name
                FROM verification_request vr
                JOIN enumeration_form ef ON ef.form_id = vr.form_id
                JOIN blo b ON b.blo_id = vr.blo_id
                WHERE vr.epic = %s
                ORDER BY vr.created_at DESC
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
        has_open_request = any(t["status"] == "OPEN" for t in traces)

        return templates.TemplateResponse(
            request,
            "voter.html",
            {
                "title": "Voter Register — SIR Management System",
                "user": user,
                "voter": voter,
                "forms": forms,
                "traces": traces,
                "has_open_request": has_open_request,
                "migrations": migrations,
                "notifications": notifications,
                "unread_count": unread_count,
                "flash": flash,
            },
        )

    if user["role"] == "BLO":
        with db() as conn:
            settings = _get_rule_settings(conn)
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
                SELECT vr.request_id, vr.form_id, vr.epic, vr.status,
                       vr.decision_trace, vr.created_at,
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
            recent_decisions = conn.execute(
                """
                SELECT vr.request_id, vr.form_id, vr.epic, vr.status,
                       vr.field_report, vr.decision_trace, vr.decided_by, vr.completed_at
                FROM verification_request vr
                WHERE vr.blo_id = %s AND vr.status <> 'OPEN'
                ORDER BY vr.completed_at DESC
                LIMIT 10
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
            r["ai_preview"] = evaluate_voter_acceptability(
                preview_voter,
                r["payload"],
                name_similarity_threshold=settings["name_similarity_threshold"],
                age_tolerance=settings["age_tolerance"],
            )

        ai_mode = bool(blo_info["ai_mode"]) if blo_info else False

        return templates.TemplateResponse(
            request,
            "blo.html",
            {
                "title": "Officer Review Queue — SIR Management System",
                "user": user,
                "blo": blo_info,
                "ai_mode": ai_mode,
                "settings": settings,
                "criteria": get_criteria_descriptions(
                    settings["name_similarity_threshold"],
                    settings["age_tolerance"],
                ),
                "tree_rules": get_tree_rules_text(),
                "rows": rows,
                "requests": reqs,
                "recent_decisions": recent_decisions,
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
        settings = _get_rule_settings(conn)
        open_requests_count = conn.execute(
            "SELECT count(*) AS n FROM verification_request WHERE status = 'OPEN'"
        ).fetchone()["n"]

    total_electors = sum(int(r["electors"]) for r in sums)
    status_map = {r["status"]: int(r["electors"]) for r in statuses}
    counts = {
        "total": total_electors,
        "verified": status_map.get("VERIFIED", 0),
        "pending": status_map.get("PENDING", 0),
        "open_requests": int(open_requests_count),
        "migrated_or_rejected": status_map.get("MIGRATED", 0) + status_map.get("REJECTED", 0),
    }

    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "title": "Administrator Register — SIR Management System",
            "user": user,
            "counts": counts,
            "sums": sums,
            "statuses": statuses,
            "sections": sections,
            "pending": pending,
            "blos": blos,
            "configs": configs,
            "settings": settings,
            "flash": flash,
        },
    )


# Process 1.0 (Receive) -> Process 2.1 (Validate) -> Process 2.2 (Queue & Trace)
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
            existing_open = conn.execute(
                "SELECT request_id FROM verification_request WHERE epic = %s AND status = 'OPEN'",
                (user["voter_epic"],),
            ).fetchone()
            if existing_open:
                set_flash(
                    request,
                    "warning",
                    f"You already have an open verification request (#{existing_open['request_id']}) awaiting review. "
                    "Only one open request is allowed per voter.",
                )
                return RedirectResponse("/dashboard", status_code=303)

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
                        auto_allowed = bool(blo_mode and blo_mode["ai_mode"])
                        _evaluate_and_record_trace(
                            conn, req_id, allow_auto_verify=auto_allowed
                        )
                except psycopg.Error as exc:
                    set_flash(
                        request,
                        "warning",
                        f"Form #{form_id} is VALID, but could not be queued for review: "
                        f"{_pg_message(exc)}",
                    )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Could not submit enumeration form: {_pg_message(exc)}")
        return RedirectResponse("/dashboard", status_code=303)

    return RedirectResponse(f"/voter/form/{form_id}", status_code=303)


@app.get("/voter/form/{form_id}", response_class=HTMLResponse)
def validate_view(request: Request, form_id: int):
    user = require(request, "VOTER")
    flash = pop_flash(request)
    with db() as conn:
        form_row = conn.execute(
            """
            SELECT ef.form_id, ef.epic, ef.status, ef.error_reason,
                   vr.request_id, vr.status AS verification_status,
                   vr.field_report, vr.decision_trace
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
                    f"Form #{form_id} was verified (Request #{form_row['request_id']}). "
                    f"Report: {form_row['field_report'] or 'Accepted'}"
                )
                category = "success"
            elif form_row["verification_status"] == "REJECTED":
                msg = (
                    f"Request #{form_row['request_id']} was rejected by an officer. "
                    "Your existing electoral roll record remains unchanged. "
                    f"Reason: {form_row['field_report'] or 'Not approved'}."
                )
                category = "warning"
            else:
                msg = (
                    f"Form #{form_id} passed initial validation and is queued for officer review "
                    f"(Request #{form_row['request_id']}). View the full decision trace on your dashboard."
                )
                category = "info"
        else:
            msg = (
                flash["text"]
                if flash
                else f"Form #{form_id} is VALID, but no officer verification request has been queued yet."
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
            "back_label": "Back to my register",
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


# BLO Verification Mode Toggle (AI Assist vs Manual Mode)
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
            "Switched to AI-Assisted Mode: matching unchanged-name/address confirmations are auto-verified; "
            "all UNACCEPTABLE results, name changes, and address changes stay in your queue for human review.",
        )
    else:
        set_flash(
            request,
            "info",
            "Switched to Manual Mode: every request awaits your explicit Approve or Reject decision.",
        )
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/blo/ai/run")
def run_ai_auto_review(request: Request):
    user = require(request, "BLO")
    verified = 0
    kept_for_review = 0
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
                decision = _evaluate_and_record_trace(
                    conn, r["request_id"], allow_auto_verify=True
                )
                if not decision.needs_officer_review:
                    verified += 1
                else:
                    kept_for_review += 1
        if verified + kept_for_review == 0:
            set_flash(request, "info", "No open verification requests to evaluate.")
        else:
            set_flash(
                request,
                "success",
                f"Decision tree evaluated {verified + kept_for_review} request(s): "
                f"{verified} auto-verified, {kept_for_review} kept open for officer review. "
                "No voter was auto-rejected.",
            )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Decision tree check failed: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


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
                raise HTTPException(
                    status_code=403, detail="Verification request is not assigned to you"
                )
            decision = _evaluate_and_record_trace(
                conn, request_id, allow_auto_verify=True
            )
        if not decision.needs_officer_review:
            set_flash(
                request,
                "success",
                f"Decision tree verified Request #{request_id} (all checks passed, no name/address change).",
            )
        else:
            set_flash(
                request,
                "warning",
                f"Request #{request_id} kept OPEN for officer review ({decision.label}). "
                "The voter's record was not changed.",
            )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"AI evaluation failed: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Process 2.3: Officer submits explicit Approve or Reject decision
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
                "SELECT blo_id, decision_trace FROM verification_request WHERE request_id = %s",
                (request_id,),
            ).fetchone()
            if not owner or owner["blo_id"] != user["blo_id"]:
                raise HTTPException(
                    status_code=403, detail="Verification request is not assigned to you"
                )

            # Ensure a decision trace exists before closing the request
            if not owner["decision_trace"]:
                _evaluate_and_record_trace(conn, request_id, allow_auto_verify=False)

            conn.execute(
                "SELECT fn_record_verification(%s, %s, %s)",
                (request_id, verified, field_report),
            )
            conn.execute(
                "UPDATE verification_request SET decided_by = %s WHERE request_id = %s",
                (user["username"], request_id),
            )
        if verified:
            set_flash(request, "success", f"Request #{request_id} approved and voter record updated.")
        else:
            set_flash(
                request,
                "warning",
                f"Request #{request_id} rejected. The voter's existing roll record was left unchanged "
                "and a notification was sent.",
            )
    except psycopg.Error as exc:
        set_flash(request, "danger", f"Verification update failed: {_pg_message(exc)}")
    return RedirectResponse("/dashboard", status_code=303)


# Step 3: Admin updates adjustable rule settings
@app.post("/admin/rules")
def update_rules(
    request: Request,
    name_similarity_threshold: float = Form(...),
    age_tolerance: int = Form(...),
):
    user = require(request, "ADMIN")
    threshold = max(0.0, min(1.0, float(name_similarity_threshold)))
    tolerance = max(0, min(20, int(age_tolerance)))
    with db() as conn:
        conn.execute(
            """
            INSERT INTO rule_settings(id, name_similarity_threshold, age_tolerance, updated_by, updated_at)
            VALUES (1, %s, %s, %s, now())
            ON CONFLICT (id) DO UPDATE
            SET name_similarity_threshold = EXCLUDED.name_similarity_threshold,
                age_tolerance             = EXCLUDED.age_tolerance,
                updated_by                = EXCLUDED.updated_by,
                updated_at                = now()
            """,
            (threshold, tolerance, user["username"]),
        )
    set_flash(
        request,
        "success",
        f"Updated active rules: name similarity ≥ {threshold:.0%}, age tolerance ±{tolerance} years.",
    )
    return RedirectResponse("/dashboard", status_code=303)


# Step 4: Rule Simulator (read-only)
@app.get("/admin/simulator", response_class=HTMLResponse)
def simulator_page(request: Request):
    user = require(request, "ADMIN")
    with db() as conn:
        settings = _get_rule_settings(conn)
        voters = _fetch_all_voters(conn)
    result = run_simulation(
        voters,
        name_similarity_threshold=settings["name_similarity_threshold"],
        age_tolerance=settings["age_tolerance"],
    )
    return templates.TemplateResponse(
        request,
        "simulator.html",
        {
            "title": "Rule Simulator — SIR Management System",
            "user": user,
            "settings": settings,
            "threshold": settings["name_similarity_threshold"],
            "tolerance": settings["age_tolerance"],
            "result": result,
            "flash": pop_flash(request),
        },
    )


@app.post("/admin/simulator", response_class=HTMLResponse)
def simulator_run(
    request: Request,
    name_similarity_threshold: float = Form(...),
    age_tolerance: int = Form(...),
):
    user = require(request, "ADMIN")
    threshold = max(0.0, min(1.0, float(name_similarity_threshold)))
    tolerance = max(0, min(20, int(age_tolerance)))
    with db() as conn:
        settings = _get_rule_settings(conn)
        voters = _fetch_all_voters(conn)
    result = run_simulation(
        voters,
        name_similarity_threshold=threshold,
        age_tolerance=tolerance,
    )
    return templates.TemplateResponse(
        request,
        "simulator.html",
        {
            "title": "Rule Simulator — SIR Management System",
            "user": user,
            "settings": settings,
            "threshold": threshold,
            "tolerance": tolerance,
            "result": result,
            "flash": pop_flash(request),
        },
    )


# Step 5: Duplicate Finder (AI — LogisticRegression, never auto-deletes)
@app.get("/admin/duplicates", response_class=HTMLResponse)
def duplicates_page(request: Request):
    user = require(request, "ADMIN")
    with db() as conn:
        voters = _fetch_all_voters(conn)
        saved = conn.execute(
            "SELECT epic_a, epic_b, status, decided_by, decided_at FROM duplicate_review"
        ).fetchall()
    decision_map = {(r["epic_a"], r["epic_b"]): r for r in saved}
    found = find_candidate_duplicates(voters, min_score=0.45, limit=25)
    for c in found["candidates"]:
        c["review"] = decision_map.get((c["epic_a"], c["epic_b"]))

    return templates.TemplateResponse(
        request,
        "duplicates.html",
        {
            "title": "Duplicate Finder — SIR Management System",
            "user": user,
            "metrics": found["metrics"],
            "candidates": found["candidates"],
            "total_flagged": found["total_flagged"],
            "flash": pop_flash(request),
        },
    )


@app.post("/admin/duplicates/decide")
def decide_duplicate(
    request: Request,
    epic_a: str = Form(...),
    epic_b: str = Form(...),
    score: float = Form(...),
    decision: str = Form(...),
):
    user = require(request, "ADMIN")
    cleaned = decision.strip().upper()
    if cleaned not in ("KEEP", "DUPLICATE"):
        raise HTTPException(status_code=400, detail="Decision must be KEEP or DUPLICATE")
    first, second = sorted([epic_a.strip().upper(), epic_b.strip().upper()])
    with db() as conn:
        conn.execute(
            """
            INSERT INTO duplicate_review(epic_a, epic_b, score, status, decided_by, decided_at)
            VALUES (%s, %s, %s, %s, %s, now())
            ON CONFLICT (epic_a, epic_b) DO UPDATE
            SET status = EXCLUDED.status,
                score = EXCLUDED.score,
                decided_by = EXCLUDED.decided_by,
                decided_at = now()
            """,
            (first, second, float(score), cleaned, user["username"]),
        )
    label = "kept separate" if cleaned == "KEEP" else "flagged as duplicate for manual resolution"
    set_flash(
        request,
        "success",
        f"Pair {first} / {second} {label}. No voter record was deleted.",
    )
    return RedirectResponse("/admin/duplicates", status_code=303)


# Step 5B: Unusual Household Check (IsolationForest, advisory only)
@app.get("/admin/households", response_class=HTMLResponse)
def households_page(request: Request):
    user = require(request, "ADMIN")
    with db() as conn:
        voters = _fetch_all_voters(conn)
        saved = conn.execute(
            "SELECT part_no, section_no, house_no, status, note, decided_by, decided_at FROM household_review"
        ).fetchall()
    review_map = {(r["part_no"], r["section_no"], r["house_no"]): r for r in saved}
    result = check_unusual_households(voters, top_n=10)
    planted_eval = evaluate_planted_odd_households(voters, top_n=10)
    for h in result["top"]:
        h["review"] = review_map.get((h["part_no"], h["section_no"], h["house_no"]))

    return templates.TemplateResponse(
        request,
        "households.html",
        {
            "title": "Unusual Households — SIR Management System",
            "user": user,
            "result": result,
            "planted_eval": planted_eval,
            "flash": pop_flash(request),
        },
    )


@app.post("/admin/households/note")
def note_household(
    request: Request,
    part_no: int = Form(...),
    section_no: int = Form(...),
    house_no: str = Form(...),
    anomaly_score: float = Form(...),
    note: str = Form("Reviewed by officer"),
):
    user = require(request, "ADMIN")
    with db() as conn:
        conn.execute(
            """
            INSERT INTO household_review(part_no, section_no, house_no, anomaly_score, status, note, decided_by, decided_at)
            VALUES (%s, %s, %s, %s, 'NOTED', %s, %s, now())
            ON CONFLICT (part_no, section_no, house_no) DO UPDATE
            SET status = 'NOTED',
                note = EXCLUDED.note,
                anomaly_score = EXCLUDED.anomaly_score,
                decided_by = EXCLUDED.decided_by,
                decided_at = now()
            """,
            (part_no, section_no, house_no.strip(), float(anomaly_score), note.strip(), user["username"]),
        )
    set_flash(
        request,
        "success",
        f"House '{house_no}' (Part {part_no}, Section {section_no}) marked as reviewed. No voter record was changed.",
    )
    return RedirectResponse("/admin/households", status_code=303)


# Step 6: Audit Log Hash Chain Verification
@app.get("/admin/audit", response_class=HTMLResponse)
def audit_page(request: Request):
    user = require(request, "ADMIN")
    with db() as conn:
        rows = conn.execute(
            """
            SELECT audit_id, table_name, record_key, old_value, new_value,
                   changed_at, changed_by, prev_hash, row_hash,
                   to_char(changed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS changed_at_iso
            FROM audit_log
            ORDER BY audit_id ASC
            """
        ).fetchall()
    return templates.TemplateResponse(
        request,
        "audit.html",
        {
            "title": "Audit Chain Check — SIR Management System",
            "user": user,
            "rows": list(reversed(rows[-50:])),
            "total_rows": len(rows),
            "verification": None,
            "flash": pop_flash(request),
        },
    )


@app.post("/admin/audit/verify", response_class=HTMLResponse)
def audit_verify(request: Request):
    user = require(request, "ADMIN")
    with db() as conn:
        rows = conn.execute(
            """
            SELECT audit_id, table_name, record_key, old_value, new_value,
                   changed_at, changed_by, prev_hash, row_hash,
                   to_char(changed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS changed_at_iso
            FROM audit_log
            ORDER BY audit_id ASC
            """
        ).fetchall()
    verification = verify_audit_chain(rows)
    return templates.TemplateResponse(
        request,
        "audit.html",
        {
            "title": "Audit Chain Check — SIR Management System",
            "user": user,
            "rows": list(reversed(rows[-50:])),
            "total_rows": len(rows),
            "verification": verification,
            "flash": pop_flash(request),
        },
    )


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
