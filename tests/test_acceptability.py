"""Tests for the Decision Tree classifier, safety routing rules, and templates."""
from __future__ import annotations

import pytest
from starlette.requests import Request

from acceptability_tree import (
    evaluate_voter_acceptability,
    get_criteria_descriptions,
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


def test_decision_tree_accepts_unchanged_consistent_submission():
    decision = evaluate_voter_acceptability(
        _sample_voter(),
        {"name": "Aryan Maharaj", "age": "57", "house_no": "18/196"},
    )
    assert decision.acceptable is True
    assert decision.label == "ACCEPTABLE"
    assert decision.needs_officer_review is False
    assert decision.routing == "AUTO_VERIFIED"
    assert decision.confidence == 1.0
    assert "[AI Decision Tree — ACCEPTABLE]" in decision.report_text


def test_address_change_with_relation_is_acceptable_but_routes_to_officer():
    decision = evaluate_voter_acceptability(
        _sample_voter(relation_name="Udant Dewan"),
        {"name": "Aryan Maharaj", "age": "56", "house_no": "24/102 Main Rd"},
    )
    assert decision.acceptable is True
    assert decision.address_changed is True
    assert decision.needs_officer_review is True
    assert decision.routing == "OFFICER_REVIEW"
    assert any("Address change requires officer review" in r for r in decision.reasons)


def test_name_change_always_routes_to_officer():
    decision = evaluate_voter_acceptability(
        _sample_voter(),
        {"name": "Aryan M. Maharaj", "age": "56", "house_no": "18/196"},
    )
    assert decision.name_changed is True
    assert decision.needs_officer_review is True
    assert decision.routing == "OFFICER_REVIEW"
    assert any("Name change requires officer review" in r for r in decision.reasons)


def test_unacceptable_mismatched_name_routes_to_officer_never_auto_rejects():
    decision = evaluate_voter_acceptability(
        _sample_voter(),
        {"name": "Completely Different Person", "age": "56", "house_no": "18/196"},
    )
    assert decision.acceptable is False
    assert decision.label == "UNACCEPTABLE"
    assert decision.needs_officer_review is True
    assert decision.routing == "OFFICER_REVIEW"
    assert "[AI Decision Tree — NEEDS REVIEW]" in decision.report_text
    assert any("differs from roll name" in r for r in decision.reasons)


def test_adjustable_thresholds_change_outcome_and_are_saved_in_trace():
    voter = _sample_voter(age=56)
    payload = {"name": "Aryan Maharaj", "age": "60", "house_no": "18/196"}

    strict = evaluate_voter_acceptability(voter, payload, age_tolerance=2)
    assert strict.acceptable is False
    assert strict.settings["age_tolerance"] == 2
    assert strict.compared["age_diff"] == 4

    lenient = evaluate_voter_acceptability(voter, payload, age_tolerance=5)
    assert lenient.acceptable is True
    assert lenient.settings["age_tolerance"] == 5

    trace = strict.to_trace_dict()
    assert trace["settings"]["age_tolerance"] == 2
    assert trace["compared"]["roll_age"] == 56
    assert trace["compared"]["submitted_age"] == 60


def test_decision_tree_flags_extreme_age_missing_house_and_migrated():
    dec_extreme = evaluate_voter_acceptability(
        _sample_voter(age=110),
        {"name": "Aryan Maharaj", "age": "110", "house_no": "18/196"},
    )
    assert dec_extreme.acceptable is False
    assert dec_extreme.needs_officer_review is True
    assert any("outside acceptable range" in r for r in dec_extreme.reasons)

    dec_missing = evaluate_voter_acceptability(
        _sample_voter(house_no=""),
        {"name": "Aryan Maharaj", "age": "56", "house_no": ""},
    )
    assert dec_missing.acceptable is False
    assert any("house number is missing" in r for r in dec_missing.reasons)

    dec_migrated = evaluate_voter_acceptability(
        _sample_voter(status="MIGRATED"),
        {"name": "Aryan Maharaj", "age": "56", "house_no": "18/196"},
    )
    assert dec_migrated.acceptable is False
    assert any("MIGRATED" in r for r in dec_migrated.reasons)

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


def test_blo_and_voter_templates_render_public_register_ui():
    req = _fake_request("/dashboard")
    blo_ctx = {
        "title": "Officer Review Queue",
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
        "settings": {"name_similarity_threshold": 0.65, "age_tolerance": 2},
        "criteria": get_criteria_descriptions(0.65, 2),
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
                "relation_name": "Viraj Tiwari",
                "payload": {"name": "Wrong Name", "age": "54", "house_no": "08/38"},
                "ai_preview": evaluate_voter_acceptability(
                    _sample_voter(name="Ayushman Chander", age=54, house_no="08/38"),
                    {"name": "Wrong Name", "age": "54", "house_no": "08/38"},
                ),
            }
        ],
        "recent_decisions": [],
        "flash": None,
    }
    ai_html = templates.TemplateResponse(req, "blo.html", blo_ctx).body.decode("utf-8")
    assert "AI-Assisted Mode" in ai_html
    assert "Approve Request" in ai_html
    assert "Reject (Keep Roll Unchanged)" in ai_html
    assert "UNACCEPTABLE" in ai_html
    assert "bootstrap" not in ai_html.lower()
    assert not ai_html.startswith("psql")

    voter_ctx = {
        "title": "Voter Register",
        "user": {"username": "voter1", "role": "VOTER"},
        "voter": {
            "epic": "DEM0000002",
            "name": "Ayushman Chander",
            "status": "PENDING",
            "acceptability": "UNREVIEWED",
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
        "traces": [
            {
                "request_id": 10,
                "form_id": 5,
                "status": "OPEN",
                "field_report": None,
                "decided_by": None,
                "blo_name": "Demo BLO One",
                "submitted_at": "2026-12-30 10:00:00",
                "completed_at": None,
                "payload": {"name": "Wrong Name", "age": "54", "house_no": "08/38"},
                "decision_trace": evaluate_voter_acceptability(
                    _sample_voter(name="Ayushman Chander", age=54, house_no="08/38"),
                    {"name": "Wrong Name", "age": "54", "house_no": "08/38"},
                ).to_trace_dict(),
            }
        ],
        "has_open_request": True,
        "migrations": [],
        "notifications": [
            {
                "notification_id": 1,
                "request_id": 10,
                "title": "Request Rejected — Roll Record Unchanged",
                "message": "Your verification request #10 was rejected. Your existing record remains unchanged.",
                "is_read": False,
                "created_at": "2026-12-30 12:30:00",
            }
        ],
        "unread_count": 1,
        "flash": None,
    }
    voter_html = templates.TemplateResponse(req, "voter.html", voter_ctx).body.decode("utf-8")
    assert "Decision Trace Timeline" in voter_html
    assert "Only one open request is allowed per voter" in voter_html
    assert "Profile Notifications" in voter_html
    assert "Mark as read" in voter_html
