"""Decision-Tree classifier and decision trace builder for the SIR Management System.

Uses scikit-learn's DecisionTreeClassifier trained on electoral-roll verification
criteria to evaluate an enumeration submission.

Safety rules enforced by this module:
- An UNACCEPTABLE result NEVER rejects a voter by itself; it routes the request
  to an officer for human review.
- Any name change or address (house number) change ALWAYS routes to an officer.
- Name similarity threshold and age tolerance are adjustable settings saved on
  each decision trace alongside the compared values.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any

from sklearn.tree import DecisionTreeClassifier, export_text

DEFAULT_NAME_SIMILARITY_THRESHOLD = 0.65
DEFAULT_AGE_TOLERANCE = 2

FEATURE_NAMES = [
    "not_migrated",
    "age_in_range",
    "age_consistent",
    "name_match",
    "house_no_present",
    "address_or_relation_ok",
]


def get_criteria_descriptions(
    name_similarity_threshold: float = DEFAULT_NAME_SIMILARITY_THRESHOLD,
    age_tolerance: int = DEFAULT_AGE_TOLERANCE,
) -> list[str]:
    return [
        "Voter status is not already MIGRATED.",
        "Submitted age is between 18 and 105.",
        f"Submitted age is within ±{age_tolerance} years of the draft electoral roll age.",
        f"Submitted name matches the electoral roll name (similarity ≥ {name_similarity_threshold:.0%}).",
        "A valid residential house number is present.",
        "House number matches the roll, or relation details are on file for address updates.",
    ]


CRITERIA_DESCRIPTIONS = get_criteria_descriptions()


@dataclass(frozen=True)
class AcceptabilityDecision:
    acceptable: bool
    label: str  # 'ACCEPTABLE' | 'UNACCEPTABLE'
    confidence: float
    reasons: list[str]
    features: dict[str, int]
    settings: dict[str, Any] = field(default_factory=dict)
    compared: dict[str, Any] = field(default_factory=dict)
    name_changed: bool = False
    address_changed: bool = False
    needs_officer_review: bool = False
    routing: str = "OFFICER_REVIEW"  # 'AUTO_VERIFIED' | 'OFFICER_REVIEW'

    @property
    def report_text(self) -> str:
        prefix = (
            "[AI Decision Tree — ACCEPTABLE]"
            if self.acceptable
            else "[AI Decision Tree — NEEDS REVIEW]"
        )
        return f"{prefix} {'; '.join(self.reasons)} (confidence: {self.confidence:.0%})"

    def to_trace_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "acceptable": self.acceptable,
            "confidence": round(self.confidence, 4),
            "reasons": list(self.reasons),
            "features": dict(self.features),
            "settings": dict(self.settings),
            "compared": dict(self.compared),
            "name_changed": self.name_changed,
            "address_changed": self.address_changed,
            "needs_officer_review": self.needs_officer_review,
            "routing": self.routing,
        }


def normalize_text(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _safe_int(value: Any, fallback: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return fallback


def name_similarity(roll_name: str, submitted_name: str) -> float:
    a = normalize_text(roll_name)
    b = normalize_text(submitted_name)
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
    *,
    name_similarity_threshold: float = DEFAULT_NAME_SIMILARITY_THRESHOLD,
    age_tolerance: int = DEFAULT_AGE_TOLERANCE,
) -> AcceptabilityDecision:
    """Evaluate a voter record and submission payload using the Decision Tree.

    Thresholds are configurable and recorded in the returned decision trace.
    UNACCEPTABLE results and any name or address change always route to an officer.
    """
    payload = payload or {}
    threshold = max(0.0, min(1.0, float(name_similarity_threshold)))
    tolerance = max(0, int(age_tolerance))

    roll_name = str(voter.get("name") or "")
    roll_age = _safe_int(voter.get("age"), 0)
    roll_house = str(voter.get("house_no") or "").strip()
    relation_name = str(voter.get("relation_name") or "").strip()
    voter_status = str(voter.get("status") or "PENDING").upper()

    raw_name = payload.get("name")
    sub_name = str(raw_name if raw_name not in (None, "") else roll_name).strip()
    raw_age = payload.get("age")
    sub_age = _safe_int(raw_age, roll_age) if raw_age not in (None, "") else roll_age
    raw_house = payload.get("house_no")
    sub_house = str(raw_house if raw_house is not None else roll_house).strip()

    sim = name_similarity(roll_name, sub_name)
    age_diff = abs(sub_age - roll_age) if roll_age > 0 else 0
    invalid_house_tokens = {"", "-", "n/a", "na", "none", "null"}

    name_changed = normalize_text(sub_name) != normalize_text(roll_name)
    address_changed = normalize_text(sub_house) != normalize_text(roll_house)

    not_migrated = 1 if voter_status != "MIGRATED" else 0
    age_in_range = 1 if 18 <= sub_age <= 105 else 0
    age_consistent = 1 if age_diff <= tolerance else 0
    name_match = 1 if sim >= threshold else 0
    house_no_present = 1 if sub_house.lower() not in invalid_house_tokens else 0
    address_or_relation_ok = 1 if (not address_changed or bool(relation_name)) else 0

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
        reasons.append(
            f"Submitted age ({sub_age}) differs from roll age ({roll_age}) by {age_diff} years (>{tolerance})"
        )
    if not name_match:
        reasons.append(
            f"Submitted name '{sub_name}' differs from roll name '{roll_name}' "
            f"({sim:.0%} similarity < {threshold:.0%} threshold)"
        )
    if not house_no_present:
        reasons.append("Residential house number is missing or invalid")
    if not address_or_relation_ok:
        reasons.append("Address changed without relation details on file for identity corroboration")

    if name_changed:
        reasons.append("Name change requires officer review")
    if address_changed:
        reasons.append("Address change requires officer review")

    needs_officer_review = (not acceptable) or name_changed or address_changed
    routing = "OFFICER_REVIEW" if needs_officer_review else "AUTO_VERIFIED"

    if not reasons:
        reasons.append(
            f"All criteria met (name similarity {sim:.0%}, age {sub_age} within ±{tolerance} years of roll, "
            f"valid house '{sub_house}')"
        )

    settings = {
        "name_similarity_threshold": round(threshold, 4),
        "age_tolerance": tolerance,
    }
    compared = {
        "roll_name": roll_name,
        "submitted_name": sub_name,
        "name_similarity": round(sim, 4),
        "roll_age": roll_age,
        "submitted_age": sub_age,
        "age_diff": age_diff,
        "roll_house_no": roll_house,
        "submitted_house_no": sub_house,
        "relation_name_present": bool(relation_name),
        "name_changed": name_changed,
        "address_changed": address_changed,
    }

    return AcceptabilityDecision(
        acceptable=acceptable,
        label="ACCEPTABLE" if acceptable else "UNACCEPTABLE",
        confidence=proba,
        reasons=reasons,
        features=features,
        settings=settings,
        compared=compared,
        name_changed=name_changed,
        address_changed=address_changed,
        needs_officer_review=needs_officer_review,
        routing=routing,
    )
