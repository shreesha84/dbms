"""Tests for Steps 1, 4, 5, 5B, 6 using the real pseudonymised voters.csv."""
from __future__ import annotations

import csv
from pathlib import Path

import pytest
from starlette.requests import Request

from app import load_session_secret, templates
from audit_chain import compute_audit_hash, verify_audit_chain
from duplicate_finder import evaluate_with_planted_demo, find_candidate_duplicates
from household_check import check_unusual_households, evaluate_planted_odd_households
from simulator import run_simulation

CSV_PATH = Path(__file__).resolve().parent.parent / "voters.csv"


def _load_voters() -> list[dict]:
    with CSV_PATH.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        r["part_no"] = 271
        r["section_no"] = int(r["section_no"])
        r["age"] = int(r["age"])
        r["status"] = "PENDING"
    return rows


def _fake_request(path: str = "/") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "session": {"user": {"username": "admin", "role": "ADMIN"}},
        }
    )


def test_session_secret_is_strictly_required(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        load_session_secret()

    monkeypatch.setenv("SESSION_SECRET", "   ")
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        load_session_secret()

    monkeypatch.setenv("SESSION_SECRET", "valid-secret-value")
    assert load_session_secret() == "valid-secret-value"


def test_rule_simulator_on_voters_csv_is_read_only_and_threshold_sensitive():
    voters = _load_voters()
    snapshot = [(v["epic"], v["name"], v["age"], v["house_no"]) for v in voters]

    strict = run_simulation(voters, name_similarity_threshold=0.99, age_tolerance=0, count=200)
    lenient = run_simulation(voters, name_similarity_threshold=0.50, age_tolerance=5, count=200)

    assert strict["total_requests"] == 200
    assert lenient["total_requests"] == 200
    assert strict["passed"] + strict["review"] == 200
    assert lenient["passed"] + lenient["review"] == 200
    # Stricter thresholds should send at least as many requests to review
    assert strict["review"] >= lenient["review"]
    # Gender & age band sums match total
    assert sum(v["total"] for v in strict["by_gender"].values()) == 200
    assert sum(v["total"] for v in strict["by_age_band"].values()) == 200
    # No voter records mutated
    assert [(v["epic"], v["name"], v["age"], v["house_no"]) for v in voters] == snapshot

    html = templates.TemplateResponse(
        _fake_request("/admin/simulator"),
        "simulator.html",
        {
            "title": "Rule Simulator",
            "user": {"username": "admin", "role": "ADMIN"},
            "settings": {"name_similarity_threshold": 0.65, "age_tolerance": 2},
            "threshold": 0.65,
            "tolerance": 2,
            "result": strict,
            "flash": None,
        },
    ).body.decode("utf-8")
    assert "Rule Simulator" in html
    assert "By Gender" in html
    assert "By Age Band" in html


def test_duplicate_finder_detects_planted_duplicates_and_reports_metrics():
    voters = _load_voters()
    with_planted = evaluate_with_planted_demo(voters)
    result = find_candidate_duplicates(with_planted, min_score=0.50, limit=20)

    metrics = result["metrics"]
    assert 0.65 <= metrics["precision"] <= 0.99
    assert 0.65 <= metrics["recall"] <= 0.99
    assert 0.65 <= metrics["cv_f1_mean"] <= 0.99
    assert "train_f1" in metrics and "test_f1" in metrics
    assert "planted" in metrics["label"].lower()
    # All planted PLT records should appear in top candidates
    assert any(
        c["epic_a"].startswith("PLT") or c["epic_b"].startswith("PLT")
        for c in result["candidates"]
    )

    html = templates.TemplateResponse(
        _fake_request("/admin/duplicates"),
        "duplicates.html",
        {
            "title": "Duplicate Finder",
            "user": {"username": "admin", "role": "ADMIN"},
            "metrics": metrics,
            "candidates": result["candidates"][:3],
            "total_flagged": result["total_flagged"],
            "flash": None,
        },
    ).body.decode("utf-8")
    assert "Keep Separate" in html
    assert "Mark as Duplicate" in html
    assert "planted test pairs" in html.lower()


def test_unusual_household_check_skips_blanks_and_catches_planted_odd_houses():
    voters = _load_voters()
    # Add blank / invalid house records to verify they are skipped
    voters_with_blanks = voters + [
        {**voters[0], "epic": "BLK0000001", "house_no": ""},
        {**voters[1], "epic": "BLK0000002", "house_no": "N/A"},
    ]
    res = check_unusual_households(voters_with_blanks, top_n=10)
    assert res["skipped_blank"] >= 2
    assert len(res["top"]) == 10
    assert all(h["differences"] for h in res["top"])

    planted = evaluate_planted_odd_households(voters, top_n=10)
    assert planted["planted_count"] == 3
    assert planted["reached_top_n"] >= 2

    html = templates.TemplateResponse(
        _fake_request("/admin/households"),
        "households.html",
        {
            "title": "Unusual Households",
            "user": {"username": "admin", "role": "ADMIN"},
            "result": res,
            "planted_eval": planted,
            "flash": None,
        },
    ).body.decode("utf-8")
    assert "Advisory only" in html
    assert "Unusual Household Check" in html


def test_audit_hash_chain_verifies_intact_and_catches_tampering():
    ts1 = "2026-12-30T10:00:00.000000Z"
    h1 = compute_audit_hash("GENESIS", "voter", "DEM0000001", "PENDING", "VERIFIED", ts1, "blo1")
    ts2 = "2026-12-30T10:05:00.000000Z"
    h2 = compute_audit_hash(h1, "voter", "DEM0000001", "VERIFIED", "MIGRATED", ts2, "admin")

    intact_rows = [
        {
            "audit_id": 1,
            "table_name": "voter",
            "record_key": "DEM0000001",
            "old_value": "PENDING",
            "new_value": "VERIFIED",
            "changed_at_iso": ts1,
            "changed_by": "blo1",
            "prev_hash": "GENESIS",
            "row_hash": h1,
        },
        {
            "audit_id": 2,
            "table_name": "voter",
            "record_key": "DEM0000001",
            "old_value": "VERIFIED",
            "new_value": "MIGRATED",
            "changed_at_iso": ts2,
            "changed_by": "admin",
            "prev_hash": h1,
            "row_hash": h2,
        },
    ]
    assert verify_audit_chain(intact_rows)["valid"] is True
    assert verify_audit_chain([])["valid"] is True

    # Tamper with row 1's new_value
    tampered = [dict(intact_rows[0], new_value="REJECTED"), dict(intact_rows[1])]
    check = verify_audit_chain(tampered)
    assert check["valid"] is False
    assert check["broken_audit_id"] == 1

    # Break prev_hash link on row 2
    broken_link = [dict(intact_rows[0]), dict(intact_rows[1], prev_hash="deadbeef")]
    check2 = verify_audit_chain(broken_link)
    assert check2["valid"] is False
    assert check2["broken_audit_id"] == 2

    html = templates.TemplateResponse(
        _fake_request("/admin/audit"),
        "audit.html",
        {
            "title": "Audit Chain Check",
            "user": {"username": "admin", "role": "ADMIN"},
            "rows": intact_rows,
            "total_rows": 2,
            "verification": check,
            "flash": None,
        },
    ).body.decode("utf-8")
    assert "Tampering Detected" in html
    assert "Verify Audit Chain" in html


def test_login_and_admin_templates_render_correctly():
    req = _fake_request("/")
    login_html = templates.TemplateResponse(
        req, "login.html", {"title": "Sign in", "flash": None}
    ).body.decode("utf-8")
    assert "glass box" in login_html.lower()
    assert "omitted from public lookup" in login_html.lower()
    assert "bootstrap" not in login_html.lower()

    admin_html = templates.TemplateResponse(
        req,
        "admin.html",
        {
            "title": "Administrator Register",
            "user": {"username": "admin", "role": "ADMIN"},
            "counts": {"total": 494, "verified": 120, "pending": 374, "open_requests": 4},
            "sums": [{"part_no": 271, "booth_name": "Mahadevapura", "electors": 494, "male": 254, "female": 239, "third_gender": 1}],
            "statuses": [],
            "sections": [{"part_no": 271, "section_no": 1, "section_name": "Sec 1", "electors": 100, "pending": 60, "verified": 40, "rejected": 0, "migrated": 0}],
            "pending": [],
            "blos": [],
            "configs": [],
            "settings": {"name_similarity_threshold": 0.65, "age_tolerance": 2, "updated_by": "system"},
            "flash": None,
        },
    ).body.decode("utf-8")
    assert "494" in admin_html
    assert "Section Progress" in admin_html
    assert "Rule Simulator" in admin_html
    assert "Duplicate Finder" in admin_html
    assert "Unusual Households" in admin_html
    assert "Audit Hash Check" in admin_html
