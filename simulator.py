"""Read-only Rule Simulator for the SIR Management System (Step 4).

Generates ~200 deterministic synthetic change requests derived from the loaded
pseudonymised electoral-roll records and runs every request through the exact
same evaluate_voter_acceptability() decision tree and routing checks.

No voter records are modified.
"""
from __future__ import annotations

import random
from typing import Any

from acceptability_tree import (
    DEFAULT_AGE_TOLERANCE,
    DEFAULT_NAME_SIMILARITY_THRESHOLD,
    evaluate_voter_acceptability,
)

AGE_BANDS = ("18–29", "30–44", "45–59", "60+")
GENDERS = ("M", "F", "T")


def _age_band(age: int) -> str:
    if age < 30:
        return "18–29"
    if age < 45:
        return "30–44"
    if age < 60:
        return "45–59"
    return "60+"


def _typo_name(name: str, rng: random.Random) -> str:
    """Introduce a small realistic spelling variation (1–2 characters)."""
    chars = list(name.strip())
    if len(chars) < 4:
        return name + "a"
    # Swap two adjacent letters or drop a vowel/letter
    idx = rng.randrange(1, len(chars) - 1)
    if rng.random() < 0.5 and chars[idx] != " " and chars[idx + 1] != " ":
        chars[idx], chars[idx + 1] = chars[idx + 1], chars[idx]
    else:
        if chars[idx] != " ":
            chars[idx] = rng.choice("aeiou")
    return "".join(chars)


def _major_name_change(name: str) -> str:
    parts = name.split()
    if len(parts) >= 2:
        return f"Ramesh {parts[-1]}"
    return "Suresh Kumar"


def generate_test_requests(
    voters: list[dict[str, Any]],
    count: int = 200,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Build ~200 deterministic change requests from loaded voter rows.

    Includes a balanced mix of exact confirmations, minor typos, larger name
    mismatches, small/medium/large age adjustments, address updates, and blank
    house numbers so threshold changes visibly shift review counts.
    """
    if not voters:
        return []

    rng = random.Random(seed)
    target = min(count, len(voters)) if len(voters) >= count else count
    sampled = [
        voters[i % len(voters)]
        for i in rng.sample(range(len(voters)), len(voters))
    ]
    cases: list[dict[str, Any]] = []

    for i in range(target):
        voter = sampled[i % len(sampled)]
        roll_name = str(voter.get("name") or "")
        roll_age = int(voter.get("age") or 30)
        roll_house = str(voter.get("house_no") or "").strip()

        bucket = i % 10
        if bucket < 4:
            # Exact match (40%) — should pass under normal thresholds
            scenario = "Exact confirmation"
            payload = {"name": roll_name, "age": str(roll_age), "house_no": roll_house}
        elif bucket < 6:
            # Small age drift ±1..±4 years (20%) — sensitive to age_tolerance
            delta = rng.choice([1, -1, 2, 3, -3, 4])
            new_age = max(18, min(105, roll_age + delta))
            scenario = f"Age delta ({delta:+d} yr)"
            payload = {"name": roll_name, "age": str(new_age), "house_no": roll_house}
        elif bucket < 8:
            # Minor spelling typo in name (20%) — sensitive to name_similarity_threshold
            scenario = "Minor name spelling difference"
            payload = {"name": _typo_name(roll_name, rng), "age": str(roll_age), "house_no": roll_house}
        elif bucket == 8:
            # Address change (10%) — always routed to officer review
            scenario = "Address change"
            payload = {"name": roll_name, "age": str(roll_age), "house_no": f"New-{100 + i}"}
        else:
            # Major name change or missing house (10%)
            if i % 20 == 9:
                scenario = "Major name mismatch"
                payload = {"name": _major_name_change(roll_name), "age": str(roll_age), "house_no": roll_house}
            else:
                scenario = "Missing house number"
                payload = {"name": roll_name, "age": str(roll_age), "house_no": ""}

        cases.append(
            {
                "voter": {
                    "epic": voter.get("epic", ""),
                    "name": roll_name,
                    "age": roll_age,
                    "gender": str(voter.get("gender") or "T").strip().upper(),
                    "house_no": roll_house,
                    "relation_name": str(voter.get("relation_name") or ""),
                    "status": str(voter.get("status") or "PENDING"),
                },
                "payload": payload,
                "scenario": scenario,
            }
        )
    return cases


def run_simulation(
    voters: list[dict[str, Any]],
    *,
    name_similarity_threshold: float = DEFAULT_NAME_SIMILARITY_THRESHOLD,
    age_tolerance: int = DEFAULT_AGE_TOLERANCE,
    count: int = 200,
    seed: int = 42,
) -> dict[str, Any]:
    """Run the read-only rule simulation and summarize results by gender and age band."""
    threshold = max(0.0, min(1.0, float(name_similarity_threshold)))
    tolerance = max(0, int(age_tolerance))
    cases = generate_test_requests(voters, count=count, seed=seed)

    by_gender: dict[str, dict[str, int]] = {
        g: {"passed": 0, "review": 0, "total": 0} for g in GENDERS
    }
    by_age_band: dict[str, dict[str, int]] = {
        band: {"passed": 0, "review": 0, "total": 0} for band in AGE_BANDS
    }
    passed_total = 0
    review_total = 0
    sample_reviews: list[dict[str, Any]] = []

    for case in cases:
        voter = case["voter"]
        decision = evaluate_voter_acceptability(
            voter,
            case["payload"],
            name_similarity_threshold=threshold,
            age_tolerance=tolerance,
        )
        # "Passed" = acceptable AND does not need officer review
        passed = decision.acceptable and not decision.needs_officer_review

        g = voter["gender"] if voter["gender"] in by_gender else "T"
        band = _age_band(int(voter["age"]))

        by_gender[g]["total"] += 1
        by_age_band[band]["total"] += 1
        if passed:
            passed_total += 1
            by_gender[g]["passed"] += 1
            by_age_band[band]["passed"] += 1
        else:
            review_total += 1
            by_gender[g]["review"] += 1
            by_age_band[band]["review"] += 1
            if len(sample_reviews) < 8:
                sample_reviews.append(
                    {
                        "epic": voter["epic"],
                        "scenario": case["scenario"],
                        "tree_label": decision.label,
                        "reasons": decision.reasons,
                        "name_similarity": decision.compared.get("name_similarity", 0.0),
                        "age_diff": decision.compared.get("age_diff", 0),
                    }
                )

    return {
        "settings": {
            "name_similarity_threshold": round(threshold, 4),
            "age_tolerance": tolerance,
        },
        "total_requests": len(cases),
        "passed": passed_total,
        "review": review_total,
        "by_gender": by_gender,
        "by_age_band": by_age_band,
        "sample_reviews": sample_reviews,
        "note": "Read-only simulation on generated test change requests derived from the loaded roll. No voter records were modified.",
    }
