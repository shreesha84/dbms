"""Decision-Tree classifier for voter acceptability in the SIR Management System.

Uses scikit-learn's DecisionTreeClassifier trained on electoral-roll verification
criteria to automatically classify a voter / enumeration submission as
ACCEPTABLE or UNACCEPTABLE in AI Mode, with human-readable reasons.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any

from sklearn.tree import DecisionTreeClassifier, export_text

FEATURE_NAMES = [
    "not_migrated",
    "age_in_range",
    "age_consistent",
    "name_match",
    "house_no_present",
    "address_or_relation_ok",
]

CRITERIA_DESCRIPTIONS = [
    "Voter status is not already MIGRATED.",
    "Submitted age is between 18 and 105.",
    "Submitted age is within ±2 years of the draft electoral roll age.",
    "Submitted name matches the electoral roll name (similarity ≥ 65%).",
    "A valid residential house number is present.",
    "House number matches the roll, or relation details are on file for address updates.",
]


@dataclass(frozen=True)
class AcceptabilityDecision:
    acceptable: bool
    label: str  # 'ACCEPTABLE' | 'UNACCEPTABLE'
    confidence: float
    reasons: list[str]
    features: dict[str, int]

    @property
    def report_text(self) -> str:
        prefix = (
            "[AI Decision Tree — ACCEPTABLE]"
            if self.acceptable
            else "[AI Decision Tree — UNACCEPTABLE]"
        )
        return f"{prefix} {'; '.join(self.reasons)} (confidence: {self.confidence:.0%})"


def _normalize_text(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _safe_int(value: Any, fallback: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return fallback


def _name_similarity(roll_name: str, submitted_name: str) -> float:
    a = _normalize_text(roll_name)
    b = _normalize_text(submitted_name)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _rule_label(vec: tuple[int, ...]) -> int:
    """Ground-truth electoral-roll acceptability rule used to train the Decision Tree."""
    (
        not_migrated,
        age_in_range,
        age_consistent,
        name_match,
        house_no_present,
        address_or_relation_ok,
    ) = vec
    return int(
        not_migrated == 1
        and age_in_range == 1
        and age_consistent == 1
        and name_match == 1
        and house_no_present == 1
        and address_or_relation_ok == 1
    )


@lru_cache(maxsize=1)
def get_decision_tree() -> DecisionTreeClassifier:
    """Train and cache the scikit-learn DecisionTreeClassifier."""
    X = list(itertools.product([0, 1], repeat=len(FEATURE_NAMES)))
    y = [_rule_label(row) for row in X]
    clf = DecisionTreeClassifier(criterion="entropy", max_depth=6, random_state=42)
    clf.fit(X, y)
    return clf


def get_tree_rules_text() -> str:
    """Return a readable text representation of the trained decision tree."""
    return export_text(get_decision_tree(), feature_names=FEATURE_NAMES)


def evaluate_voter_acceptability(
    voter: dict[str, Any],
    payload: dict[str, Any] | None = None,
) -> AcceptabilityDecision:
    """Evaluate a voter record (and optional enumeration payload) with the Decision Tree."""
    payload = payload or {}

    roll_name = str(voter.get("name") or "")
    roll_age = _safe_int(voter.get("age"), 0)
    roll_house = str(voter.get("house_no") or "").strip()
    relation_name = str(voter.get("relation_name") or "").strip()
    voter_status = str(voter.get("status") or "PENDING").upper()

    sub_name = str(payload.get("name") if payload.get("name") is not None else roll_name).strip()
    sub_age = _safe_int(payload.get("age"), roll_age) if payload.get("age") not in (None, "") else roll_age
    sub_house = str(
        payload.get("house_no") if payload.get("house_no") not in (None, "") else roll_house
    ).strip()

    sim = _name_similarity(roll_name, sub_name)
    age_diff = abs(sub_age - roll_age) if roll_age > 0 else 0
    invalid_house_tokens = {"", "-", "n/a", "na", "none", "null"}

    not_migrated = 1 if voter_status != "MIGRATED" else 0
    age_in_range = 1 if 18 <= sub_age <= 105 else 0
    age_consistent = 1 if age_diff <= 2 else 0
    name_match = 1 if sim >= 0.65 else 0
    house_no_present = 1 if sub_house.lower() not in invalid_house_tokens else 0
    house_same = _normalize_text(sub_house) == _normalize_text(roll_house)
    address_or_relation_ok = 1 if (house_same or bool(relation_name)) else 0

    feature_vector = [
        not_migrated,
        age_in_range,
        age_consistent,
        name_match,
        house_no_present,
        address_or_relation_ok,
    ]
    features = dict(zip(FEATURE_NAMES, feature_vector))

    clf = get_decision_tree()
    pred = int(clf.predict([feature_vector])[0])
    proba = float(clf.predict_proba([feature_vector])[0][pred])
    acceptable = pred == 1

    reasons: list[str] = []
    if not not_migrated:
        reasons.append("Voter already has MIGRATED status")
    if not age_in_range:
        reasons.append(f"Submitted age ({sub_age}) is outside acceptable range 18–105")
    if not age_consistent:
        reasons.append(f"Submitted age ({sub_age}) differs from roll age ({roll_age}) by {age_diff} years (>2)")
    if not name_match:
        reasons.append(f"Submitted name '{sub_name}' does not match roll name '{roll_name}' ({sim:.0%} similarity)")
    if not house_no_present:
        reasons.append("Residential house number is missing or invalid")
    if not address_or_relation_ok:
        reasons.append("Address changed without relation details on file for identity corroboration")

    if not reasons:
        reasons.append(
            f"All criteria met (name similarity {sim:.0%}, age {sub_age} consistent with roll, valid house '{sub_house}')"
        )

    return AcceptabilityDecision(
        acceptable=acceptable,
        label="ACCEPTABLE" if acceptable else "UNACCEPTABLE",
        confidence=proba,
        reasons=reasons,
        features=features,
    )
