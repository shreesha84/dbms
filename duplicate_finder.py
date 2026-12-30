"""AI Duplicate Finder for the SIR Management System (Step 5).

Trains a scikit-learn LogisticRegression classifier on planted duplicate pairs
(created in an in-memory test copy by altering spellings/minor fields) and
measures precision and recall on held-out planted test pairs.

Human-in-the-loop rule: candidates are ALWAYS reviewed by an officer via
Keep Separate / Mark as Duplicate. This module never deletes records.
"""
from __future__ import annotations

import random
from typing import Any

from sklearn.linear_model import LogisticRegression
from sklearn.metrics import precision_score, recall_score
from sklearn.model_selection import train_test_split

from acceptability_tree import name_similarity, normalize_text

PAIR_FEATURE_NAMES = [
    "name_similarity",
    "relation_similarity",
    "age_gap_norm",
    "same_gender",
    "same_house",
]


def _mutate_spelling(text: str, rng: random.Random) -> str:
    s = (text or "").strip()
    if len(s) < 4:
        return s + "a"
    chars = list(s)
    # 1 or 2 small character edits (swap, drop, vowel substitute)
    edits = rng.choice([1, 2])
    for _ in range(edits):
        if len(chars) < 4:
            break
        idx = rng.randrange(1, len(chars) - 1)
        op = rng.choice(["swap", "drop", "vowel"])
        if op == "swap" and chars[idx] != " " and chars[idx + 1] != " ":
            chars[idx], chars[idx + 1] = chars[idx + 1], chars[idx]
        elif op == "drop" and chars[idx] != " ":
            chars.pop(idx)
        else:
            if chars[idx] != " ":
                chars[idx] = rng.choice("aeiou")
    return "".join(chars)


def compute_pair_features(a: dict[str, Any], b: dict[str, Any]) -> dict[str, float]:
    n_sim = name_similarity(str(a.get("name") or ""), str(b.get("name") or ""))
    r_sim = name_similarity(
        str(a.get("relation_name") or ""), str(b.get("relation_name") or "")
    )
    age_a = int(a.get("age") or 0)
    age_b = int(b.get("age") or 0)
    age_gap = abs(age_a - age_b)
    age_gap_norm = min(age_gap / 20.0, 1.0)

    gender_a = str(a.get("gender") or "").strip().upper()
    gender_b = str(b.get("gender") or "").strip().upper()
    same_gender = 1.0 if gender_a and gender_a == gender_b else 0.0

    house_a = normalize_text(a.get("house_no"))
    house_b = normalize_text(b.get("house_no"))
    same_house = 1.0 if house_a and house_a == house_b else 0.0

    return {
        "name_similarity": round(n_sim, 4),
        "relation_similarity": round(r_sim, 4),
        "age_gap": float(age_gap),
        "age_gap_norm": round(age_gap_norm, 4),
        "same_gender": same_gender,
        "same_house": same_house,
    }


def _feature_vector(feat: dict[str, float]) -> list[float]:
    return [feat[k] for k in PAIR_FEATURE_NAMES]


def _build_planted_dataset(
    voters: list[dict[str, Any]],
    num_positives: int = 80,
    seed: int = 42,
) -> tuple[list[list[float]], list[int]]:
    """Create planted duplicate pairs and non-duplicate pairs in a test copy."""
    rng = random.Random(seed)
    n = len(voters)
    if n < 2:
        raise ValueError("Need at least 2 voter records to train duplicate finder")

    pos_count = min(num_positives, n)
    chosen = rng.sample(voters, pos_count)

    X: list[list[float]] = []
    y: list[int] = []

    # Planted duplicate pairs (label = 1): spelling mutations, ±0..2 yr age, same/similar house
    for src in chosen:
        dup = dict(src)
        dup["epic"] = f"DUP-{src.get('epic', '')}"
        dup["name"] = _mutate_spelling(str(src.get("name") or ""), rng)
        if rng.random() < 0.7:
            dup["relation_name"] = _mutate_spelling(str(src.get("relation_name") or ""), rng)
        dup["age"] = max(18, min(105, int(src.get("age") or 30) + rng.choice([-1, 0, 0, 1, 2])))
        if rng.random() < 0.25:
            dup["house_no"] = str(src.get("house_no") or "") + " A"
        feat = compute_pair_features(src, dup)
        X.append(_feature_vector(feat))
        y.append(1)

    # Negative pairs (label = 0): distinct voters from the roll
    seen_neg: set[tuple[int, int]] = set()
    attempts = 0
    while len(y) < pos_count * 2 and attempts < pos_count * 20:
        attempts += 1
        i, j = rng.sample(range(n), 2)
        key = (min(i, j), max(i, j))
        if key in seen_neg:
            continue
        seen_neg.add(key)
        feat = compute_pair_features(voters[i], voters[j])
        X.append(_feature_vector(feat))
        y.append(0)

    return X, y


def train_and_evaluate(
    voters: list[dict[str, Any]],
    *,
    num_positives: int = 80,
    seed: int = 42,
) -> dict[str, Any]:
    """Train LogisticRegression on planted duplicates and report held-out metrics."""
    X, y = _build_planted_dataset(voters, num_positives=num_positives, seed=seed)
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.3, random_state=seed, stratify=y
    )
    model = LogisticRegression(max_iter=500, random_state=seed)
    model.fit(X_train, y_train)
    y_pred = model.predict(X_test)

    precision = float(precision_score(y_test, y_pred, zero_division=0))
    recall = float(recall_score(y_test, y_pred, zero_division=0))

    return {
        "model": model,
        "metrics": {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "train_pairs": len(y_train),
            "test_pairs": len(y_test),
            "label": "Measured on planted test pairs (in-memory copy)",
        },
    }


def find_candidate_duplicates(
    voters: list[dict[str, Any]],
    *,
    min_score: float = 0.50,
    limit: int = 20,
    seed: int = 42,
) -> dict[str, Any]:
    """Score real roll pairs (plus evaluation metrics on planted test pairs)."""
    trained = train_and_evaluate(voters, seed=seed)
    model: LogisticRegression = trained["model"]

    candidates: list[dict[str, Any]] = []
    # Block loosely by same gender and age gap <= 5 (keeps scoring fast & focused)
    by_gender: dict[str, list[dict[str, Any]]] = {}
    for v in voters:
        g = str(v.get("gender") or "").strip().upper()
        by_gender.setdefault(g, []).append(v)

    for group in by_gender.values():
        sorted_group = sorted(group, key=lambda r: int(r.get("age") or 0))
        n = len(sorted_group)
        for i in range(n):
            a = sorted_group[i]
            age_a = int(a.get("age") or 0)
            for j in range(i + 1, n):
                b = sorted_group[j]
                age_b = int(b.get("age") or 0)
                if age_b - age_a > 5:
                    break
                feat = compute_pair_features(a, b)
                # Cheap pre-filter before calling model
                if (
                    feat["name_similarity"] < 0.55
                    and feat["relation_similarity"] < 0.55
                    and feat["same_house"] == 0.0
                ):
                    continue
                score = float(model.predict_proba([_feature_vector(feat)])[0][1])
                if score >= min_score:
                    epic_a = str(a.get("epic") or "")
                    epic_b = str(b.get("epic") or "")
                    first, second = (a, b) if epic_a <= epic_b else (b, a)
                    candidates.append(
                        {
                            "epic_a": str(first.get("epic") or ""),
                            "epic_b": str(second.get("epic") or ""),
                            "record_a": first,
                            "record_b": second,
                            "score": round(score, 4),
                            "features": feat,
                        }
                    )

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return {
        "metrics": trained["metrics"],
        "candidates": candidates[:limit],
        "total_flagged": len(candidates),
    }


def evaluate_with_planted_demo(voters: list[dict[str, Any]], seed: int = 42) -> list[dict[str, Any]]:
    """Create a small in-memory test copy with 3 planted duplicates for demonstration."""
    if len(voters) < 3:
        return []
    rng = random.Random(seed)
    copy = [dict(v) for v in voters]
    planted: list[dict[str, Any]] = []
    for src in copy[:3]:
        dup = dict(src)
        dup["epic"] = f"PLT{str(src.get('serial_no', 0)).zfill(7)}"
        dup["name"] = _mutate_spelling(str(src.get("name") or ""), rng)
        dup["age"] = int(src.get("age") or 30) + 1
        planted.append(dup)
    return copy + planted
