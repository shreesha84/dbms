"""Tests for the Decision Tree acceptability classifier, AI/Manual mode endpoints, and templates."""
from __future__ import annotations

import pytest
from starlette.requests import Request

from acceptability_tree import (
    CRITERIA_DESCRIPTIONS,
    evaluate_voter_acceptability,
    get_tree_rules_text,
)
from app import (
    HTTPException,
    mark_notification_read,
    run_ai_auto_review,
    run_ai_single_review,
    set_blo_mode,
    templates,
)


def _fake_request(path: str = "/", session: dict | None = None) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [],
        "query_string": b"",
        "session": session if session is not None else {},
    }
    return Request(scope)


def _sample_voter(**overrides):
    base = {
        "epic": "DEM0000001",
        "name": "Aryan Maharaj",
        "age": 56,
        "house_no": "18/196",
        "relation_name": "Udant Dewan",
        "status": "PENDING",
    }
    base.update(overrides)
    return base


def test_decision_tree_accepts_consistent_submission():
    decision = evaluate_voter_acceptability(
        _sample_voter(),
        {"name": "Aryan Maharaj", "age": "57", "house_no": "18/196"},
    )
    assert decision.acceptable is True
    assert decision.label == "ACCEPTABLE"
    assert decision.confidence == 1.0
    assert "[AI Decision Tree — ACCEPTABLE]" in decision.report_text


def test_decision_tree_accepts_address_change_when_relation_on_file():
    decision = evaluate_voter_acceptability(
        _sample_voter(relation_name="Udant Dewan"),
        {"name": "Aryan Maharaj", "age": "56", "house_no": "24/102 Main Rd"},
    )
    assert decision.acceptable is True
    assert decision.label == "ACCEPTABLE"


def test_decision_tree_rejects_mismatched_name():
    decision = evaluate_voter_acceptability(
        _sample_voter(),
        {"name": "Completely Different Person", "age": "56", "house_no": "18/196"},
    )
    assert decision.acceptable is False
    assert decision.label == "UNACCEPTABLE"
    assert any("does not match roll name" in r for r in decision.reasons)


def test_decision_tree_rejects_large_age_discrepancy_and_extreme_age():
    dec_diff = evaluate_voter_acceptability(
        _sample_voter(age=56),
        {"name": "Aryan Maharaj", "age": "30", "house_no": "18/196"},
    )
    assert dec_diff.acceptable is False
    assert any("differs from roll age" in r for r in dec_diff.reasons)

    dec_extreme = evaluate_voter_acceptability(
        _sample_voter(age=110),
        {"name": "Aryan Maharaj", "age": "110", "house_no": "18/196"},
    )
    assert dec_extreme.acceptable is False
    assert any("outside acceptable range" in r for r in dec_extreme.reasons)


def test_decision_tree_rejects_missing_house_or_uncorroborated_address_change():
    dec_missing = evaluate_voter_acceptability(
        _sample_voter(house_no=""),
        {"name": "Aryan Maharaj", "age": "56", "house_no": ""},
    )
    assert dec_missing.acceptable is False
    assert any("house number is missing" in r for r in dec_missing.reasons)

    dec_no_rel = evaluate_voter_acceptability(
        _sample_voter(relation_name=""),
        {"name": "Aryan Maharaj", "age": "56", "house_no": "New-House-99"},
    )
    assert dec_no_rel.acceptable is False
    assert any("without relation details" in r for r in dec_no_rel.reasons)


def test_decision_tree_rejects_migrated_voter_and_exports_rules():
    decision = evaluate_voter_acceptability(
        _sample_voter(status="MIGRATED"),
        {"name": "Aryan Maharaj", "age": "56", "house_no": "18/196"},
    )
    assert decision.acceptable is False
    assert any("MIGRATED" in r for r in decision.reasons)

    rules = get_tree_rules_text()
    assert "not_migrated" in rules
    assert "name_match" in rules


def test_mode_and_notification_endpoint_permissions():
    voter_req = _fake_request("/blo/mode", session={"user": {"role": "VOTER", "voter_epic": "DEM0000001"}})
    with pytest.raises(HTTPException) as exc:
        set_blo_mode(voter_req, mode="ai")
    assert exc.value.status_code == 403

    blo_req = _fake_request("/blo/mode", session={"user": {"role": "BLO", "blo_id": 1}})
    with pytest.raises(HTTPException) as exc_bad:
        set_blo_mode(blo_req, mode="invalid_mode")
    assert exc_bad.value.status_code == 400

    with pytest.raises(HTTPException) as exc_run:
        run_ai_auto_review(voter_req)
    assert exc_run.value.status_code == 403

    with pytest.raises(HTTPException) as exc_single:
        run_ai_single_review(voter_req, request_id=1)
    assert exc_single.value.status_code == 403

    with pytest.raises(HTTPException) as exc_notif:
        mark_notification_read(blo_req, notification_id=1)
    assert exc_notif.value.status_code == 403


def test_blo_and_voter_templates_render_modes_acceptability_and_notifications():
    req = _fake_request("/dashboard")
    blo_ctx = {
        "title": "BLO Dashboard",
        "user": {"username": "blo1", "role": "BLO"},
        "blo": {
            "blo_id": 1,
            "full_name": "Demo BLO One",
            "part_no": 271,
            "booth_name": "Mahadevapura",
            "assembly_constituency": 174,
            "ai_mode": True,
        },
        "ai_mode": True,
        "criteria": CRITERIA_DESCRIPTIONS,
        "tree_rules": get_tree_rules_text(),
        "rows": [
            {
                "serial_no": 1,
                "epic": "DEM0000001",
                "name": "Aryan Maharaj",
                "section_no": 1,
                "section_name": "Sec 1",
                "house_no": "18/196",
                "age": 56,
                "gender": "F",
                "status": "VERIFIED",
                "acceptability": "ACCEPTABLE",
            }
        ],
        "requests": [
            {
                "request_id": 10,
                "form_id": 5,
                "epic": "DEM0000002",
                "current_name": "Ayushman Chander",
                "current_age": 54,
                "current_house_no": "08/38",
                "payload": {"name": "Wrong Name", "age": "54", "house_no": "08/38"},
                "ai_preview": evaluate_voter_acceptability(
                    _sample_voter(name="Ayushman Chander", age=54, house_no="08/38"),
                    {"name": "Wrong Name", "age": "54", "house_no": "08/38"},
                ),
            }
        ],
        "flash": None,
    }
    ai_html = templates.TemplateResponse(req, "blo.html", blo_ctx).body.decode("utf-8")
    assert "AI Mode (Decision Tree)" in ai_html
    assert "Run AI Auto-Review on Open Requests" in ai_html
    assert "UNACCEPTABLE" in ai_html
    assert "ACCEPTABLE" in ai_html

    blo_ctx["ai_mode"] = False
    manual_html = templates.TemplateResponse(req, "blo.html", blo_ctx).body.decode("utf-8")
    assert "Manual Mode (BLO Review)" in manual_html
    assert "Submit Field Report" in manual_html

    voter_ctx = {
        "title": "Voter Dashboard",
        "user": {"username": "voter1", "role": "VOTER"},
        "voter": {
            "epic": "DEM0000002",
            "name": "Ayushman Chander",
            "status": "REJECTED",
            "acceptability": "UNACCEPTABLE",
            "part_no": 271,
            "booth_name": "Mahadevapura",
            "section_no": 1,
            "section_name": "Sec 1",
            "house_no": "08/38",
            "age": 54,
            "gender": "F",
            "blo_name": "Demo BLO One",
        },
        "forms": [],
        "migrations": [],
        "notifications": [
            {
                "notification_id": 1,
                "request_id": 10,
                "title": "Verification Rejected",
                "message": "Your verification request #10 was rejected. Reason: Name mismatch.",
                "is_read": False,
                "created_at": "2026-12-05 12:30:00",
            }
        ],
        "unread_count": 1,
        "flash": None,
    }
    voter_html = templates.TemplateResponse(req, "voter.html", voter_ctx).body.decode("utf-8")
    assert "Acceptability: UNACCEPTABLE" in voter_html
    assert "Profile Notifications" in voter_html
    assert "Verification Rejected" in voter_html
    assert "Mark as read" in voter_html
