"""SHA-256 hash chain helpers for audit_log integrity verification (Step 6).

Matches the PostgreSQL audit_voter_status() trigger hash formula exactly:
    sha256(prev_hash || '|' || table_name || '|' || record_key || '|' ||
           coalesce(old_value, '') || '|' || coalesce(new_value, '') || '|' ||
           to_char(changed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') || '|' ||
           changed_by)
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

GENESIS_HASH = "GENESIS"


def format_utc_iso(value: Any) -> str:
    """Format a datetime or ISO string identically to PostgreSQL to_char UTC."""
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        dt = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return str(value)


def compute_audit_hash(
    prev_hash: str,
    table_name: str,
    record_key: str,
    old_value: str | None,
    new_value: str | None,
    changed_at_iso: str,
    changed_by: str,
) -> str:
    payload = "|".join(
        [
            prev_hash or GENESIS_HASH,
            table_name,
            record_key,
            old_value or "",
            new_value or "",
            changed_at_iso,
            changed_by,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verify_audit_chain(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify every hash link in audit_log ordered by audit_id ASC."""
    expected_prev = GENESIS_HASH
    checked = 0

    for row in rows:
        checked += 1
        audit_id = row.get("audit_id")
        prev_hash = row.get("prev_hash")
        row_hash = row.get("row_hash")
        changed_at_iso = row.get("changed_at_iso") or format_utc_iso(row.get("changed_at"))

        if not prev_hash or not row_hash:
            return {
                "valid": False,
                "checked": checked,
                "total": len(rows),
                "broken_audit_id": audit_id,
                "reason": f"Row #{audit_id} is missing hash metadata (prev_hash or row_hash).",
            }

        if prev_hash != expected_prev:
            return {
                "valid": False,
                "checked": checked,
                "total": len(rows),
                "broken_audit_id": audit_id,
                "reason": (
                    f"Row #{audit_id} has broken prev_hash link "
                    f"(expected {expected_prev[:12]}..., found {prev_hash[:12]}...)."
                ),
            }

        recomputed = compute_audit_hash(
            prev_hash=prev_hash,
            table_name=str(row.get("table_name") or ""),
            record_key=str(row.get("record_key") or ""),
            old_value=row.get("old_value"),
            new_value=row.get("new_value"),
            changed_at_iso=changed_at_iso,
            changed_by=str(row.get("changed_by") or ""),
        )
        if recomputed != row_hash:
            return {
                "valid": False,
                "checked": checked,
                "total": len(rows),
                "broken_audit_id": audit_id,
                "reason": (
                    f"Row #{audit_id} content was altered after creation "
                    f"(hash mismatch: expected {recomputed[:12]}..., stored {row_hash[:12]}...)."
                ),
            }

        expected_prev = row_hash

    return {
        "valid": True,
        "checked": checked,
        "total": len(rows),
        "broken_audit_id": None,
        "reason": (
            f"All {checked} audit log row(s) verified intact."
            if checked
            else "No audit log entries yet — chain is intact."
        ),
    }
