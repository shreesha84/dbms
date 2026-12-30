"""Unusual Household Check for the SIR Management System (Step 5B).

Groups voters by (part_no, section_no, normalized house number), skipping blank
or placeholder house numbers, computes four household-level signals, and scores
each household with scikit-learn's IsolationForest.

Advisory rule: a flag only asks an officer to look. Large families and hostels
can be genuine, and no voter record is ever modified automatically.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any

from sklearn.ensemble import IsolationForest

from acceptability_tree import normalize_text

INVALID_HOUSE_TOKENS = {"", "-", "n/a", "na", "none", "null", "unknown"}


def _is_valid_house(house_no: Any) -> bool:
    return normalize_text(house_no) not in INVALID_HOUSE_TOKENS


def build_household_features(voters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate voter rows into household feature dicts (skipping blank house numbers)."""
    groups: dict[tuple[int, int, str], list[dict[str, Any]]] = defaultdict(list)
    display_house: dict[tuple[int, int, str], str] = {}
    section_names: dict[tuple[int, int], str] = {}

    for v in voters:
        house_raw = str(v.get("house_no") or "").strip()
        if not _is_valid_house(house_raw):
            continue
        part_no = int(v.get("part_no") or 271)
        section_no = int(v.get("section_no") or 1)
        norm_house = normalize_text(house_raw)
        key = (part_no, section_no, norm_house)
        groups[key].append(v)
        display_house.setdefault(key, house_raw)
        if v.get("section_name"):
            section_names[(part_no, section_no)] = str(v["section_name"])

    households: list[dict[str, Any]] = []
    for (part_no, section_no, norm_house), members in groups.items():
        ages = [int(m.get("age") or 0) for m in members]
        voter_count = len(members)
        age_spread = (max(ages) - min(ages)) if len(ages) > 1 else 0
        males = sum(1 for m in members if str(m.get("gender") or "").strip().upper() == "M")
        gender_ratio = round(males / voter_count, 3) if voter_count else 0.0
        distinct_relations = len(
            {
                normalize_text(m.get("relation_name"))
                for m in members
                if normalize_text(m.get("relation_name"))
            }
        )

        households.append(
            {
                "part_no": part_no,
                "section_no": section_no,
                "section_name": section_names.get((part_no, section_no), f"Section {section_no}"),
                "house_no": display_house[(part_no, section_no, norm_house)],
                "norm_house": norm_house,
                "voter_count": voter_count,
                "age_spread": age_spread,
                "gender_ratio": gender_ratio,
                "distinct_relations": distinct_relations,
                "epics": [str(m.get("epic") or "") for m in members],
            }
        )

    return households


def _describe_differences(row: dict[str, Any], medians: dict[str, float]) -> list[str]:
    diffs: list[str] = []
    if row["voter_count"] > medians["voter_count"]:
        diffs.append(f"Voter count {row['voter_count']} vs typical {medians['voter_count']:.0f}")
    if row["age_spread"] > medians["age_spread"]:
        diffs.append(f"Age spread {row['age_spread']} yrs vs typical {medians['age_spread']:.0f} yrs")
    if abs(row["gender_ratio"] - medians["gender_ratio"]) >= 0.35:
        diffs.append(
            f"Male ratio {row['gender_ratio']:.0%} vs typical {medians['gender_ratio']:.0%}"
        )
    if row["distinct_relations"] > medians["distinct_relations"]:
        diffs.append(
            f"Distinct relation names {row['distinct_relations']} vs typical {medians['distinct_relations']:.0f}"
        )
    if not diffs:
        diffs.append("Combined feature pattern differs from typical household")
    return diffs


def check_unusual_households(
    voters: list[dict[str, Any]],
    *,
    top_n: int = 10,
    seed: int = 42,
) -> dict[str, Any]:
    """Score households with IsolationForest and return the top N unusual ones."""
    households = build_household_features(voters)
    skipped_blank = sum(1 for v in voters if not _is_valid_house(v.get("house_no")))

    if not households:
        return {
            "total_households": 0,
            "skipped_blank": skipped_blank,
            "medians": {"voter_count": 0, "age_spread": 0, "gender_ratio": 0.0, "distinct_relations": 0},
            "top": [],
        }

    medians = {
        "voter_count": float(statistics.median(h["voter_count"] for h in households)),
        "age_spread": float(statistics.median(h["age_spread"] for h in households)),
        "gender_ratio": float(statistics.median(h["gender_ratio"] for h in households)),
        "distinct_relations": float(statistics.median(h["distinct_relations"] for h in households)),
    }

    if len(households) >= 5:
        X = [
            [h["voter_count"], h["age_spread"], h["gender_ratio"], h["distinct_relations"]]
            for h in households
        ]
        iso = IsolationForest(random_state=seed, contamination="auto")
        iso.fit(X)
        # decision_function: lower = more anomalous. Invert so higher = more unusual.
        raw_scores = iso.decision_function(X)
        for h, s in zip(households, raw_scores):
            h["anomaly_score"] = round(float(-s), 4)
            h["differences"] = _describe_differences(h, medians)
    else:
        for h in households:
            h["anomaly_score"] = 0.0
            h["differences"] = _describe_differences(h, medians)

    households.sort(
        key=lambda h: (h["anomaly_score"], h["voter_count"], h["distinct_relations"]),
        reverse=True,
    )

    return {
        "total_households": len(households),
        "skipped_blank": skipped_blank,
        "medians": {k: round(v, 2) for k, v in medians.items()},
        "top": households[:top_n],
    }


def evaluate_planted_odd_households(
    voters: list[dict[str, Any]],
    *,
    top_n: int = 10,
    seed: int = 42,
) -> dict[str, Any]:
    """Plant 3 synthetic odd households in a test copy and report how many reach top 10."""
    test_copy = [dict(v) for v in voters]
    planted_houses = [
        ("ODD-HOSTEL-1", 12, "M"),
        ("ODD-CROWD-2", 9, "F"),
        ("ODD-MIX-3", 8, "M"),
    ]
    planted_keys: set[str] = set()
    serial_base = 90000
    for idx, (house_no, size, gender) in enumerate(planted_houses):
        planted_keys.add(normalize_text(house_no))
        for m in range(size):
            test_copy.append(
                {
                    "epic": f"ODD{serial_base + idx * 100 + m:07d}",
                    "part_no": 271,
                    "section_no": 1,
                    "section_name": "Planted Test Section",
                    "name": f"Planted Resident {idx + 1}-{m + 1}",
                    "relation_name": f"Unrelated Family {idx + 1}-{m + 1}",
                    "house_no": house_no,
                    "age": 19 + (m * 7) % 70,
                    "gender": gender if m % 3 != 0 else ("F" if gender == "M" else "M"),
                }
            )

    result = check_unusual_households(test_copy, top_n=top_n, seed=seed)
    reached_top = sum(1 for h in result["top"] if h["norm_house"] in planted_keys)
    return {
        "planted_count": len(planted_houses),
        "reached_top_n": reached_top,
        "top_n": top_n,
        "label": "Measured on synthetic odd households planted in an in-memory test copy",
    }
