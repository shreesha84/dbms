"""AI Duplicate Finder for the SIR Management System.

Trains a standardized, regularized scikit-learn LogisticRegression pipeline on
realistic planted duplicate pairs AND hard negative pairs (same-gender close-age
voters with similar names/surnames and shared households) created in an in-memory
test copy. Reports both train and held-out test precision/recall plus 5-fold
cross-validation F1 so overfitting or underfitting can be inspected directly.

Human-in-the-loop rule: candidates are ALWAYS reviewed by an officer via
Keep Separate / Mark as Duplicate. This module never deletes records.
"""
from __future__ import annotations

import random
from typing import Any

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score, precision_score, recall_score
from sklearn.model_selection import StratifiedKFold, cross_val_score, train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from acceptability_tree import name_similarity, normalize_text

PAIR_FEATURE_NAMES = [
    "name_similarity",
    "relation_similarity",
    "age_gap_norm",
    "same_gender",
    "same_house",
]


def _mutate_spelling(text: str, rng: random.Random, strength: str = "light") -> str:
    s = (text or "").strip()
    if len(s) < 4:
        return s + "a"
    chars = list(s)
    edits = rng.choice([1, 2]) if strength == "light" else rng.choice([2, 3, 4])
    for _ in range(edits):
        if len(chars) < 4:
            break
        idx = rng.randrange(1, len(chars) - 1)
        op = rng.choice(["swap", "drop", "vowel", "replace"])
        if op == "swap" and chars[idx] != " " and chars[idx + 1] != " ":
            chars[idx], chars[idx + 1] = chars[idx + 1], chars[idx]
        elif op == "drop" and chars[idx] != " ":
            chars.pop(idx)
        elif op == "vowel" and chars[idx] != " ":
            chars[idx] = rng.choice("aeiou")
        elif chars[idx] != " ":
            chars[idx] = rng.choice("kprstmnh")
    return "".join(chars)


def _abbreviate_or_swap_name(name: str, rng: random.Random) -> str:
    parts = (name or "").strip().split()
    if len(parts) < 2:
        return _mutate_spelling(name, rng, strength="heavy")
    mode = rng.choice(["initial_first", "swap_order", "drop_middle_or_last", "heavy_typo"])
    if mode == "initial_first":
        return f"{parts[0][0]}. {' '.join(parts[1:])}"
    if mode == "swap_order":
        return f"{parts[-1]} {' '.join(parts[:-1])}"
    if mode == "drop_middle_or_last":
        return parts[0]
    return _mutate_spelling(name, rng, strength="heavy")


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


def _make_planted_duplicate(src: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    """Create a realistic duplicate with varying noise difficulty."""
    dup = dict(src)
    dup["epic"] = f"DUP-{src.get('epic', '')}"

    roll = rng.random()
    if roll < 0.45:
        # Easy/moderate typo
        dup["name"] = _mutate_spelling(str(src.get("name") or ""), rng, strength="light")
        dup["relation_name"] = (
            _mutate_spelling(str(src.get("relation_name") or ""), rng, strength="light")
            if rng.random() < 0.8
            else str(src.get("relation_name") or "")
        )
        dup["age"] = max(18, min(105, int(src.get("age") or 30) + rng.choice([-2, -1, 0, 1, 2])))
    elif roll < 0.80:
        # Harder duplicate: initial/swapped name or heavier edit, age drift up to ±4
        dup["name"] = _abbreviate_or_swap_name(str(src.get("name") or ""), rng)
        dup["relation_name"] = (
            _mutate_spelling(str(src.get("relation_name") or ""), rng, strength="heavy")
            if rng.random() < 0.6
            else ""
        )
        dup["age"] = max(18, min(105, int(src.get("age") or 30) + rng.choice([-4, -3, -2, 0, 2, 3, 4])))
        if rng.random() < 0.45:
            dup["house_no"] = f"H.No. {src.get('house_no', '')}"
    else:
        # Hard case: moved/reformatted house, missing relation, spelling change
        dup["name"] = _mutate_spelling(str(src.get("name") or ""), rng, strength="heavy")
        dup["relation_name"] = "" if rng.random() < 0.5 else str(src.get("relation_name") or "")
        dup["age"] = max(18, min(105, int(src.get("age") or 30) + rng.choice([-5, -3, 1, 3, 5])))
        dup["house_no"] = f"New-{rng.randint(10, 999)}"

    return dup


def _build_hard_negatives(
    voters: list[dict[str, Any]],
    count: int,
    rng: random.Random,
) -> list[dict[str, float]]:
    """Build realistic non-duplicate pairs including hard negatives.

    Mixes:
    - Same-household / family-like pairs (different person, same address & relation)
    - High-similarity distinct pairs (same gender, close age, similar name)
    - Synthetic hard look-alikes (same gender & close age, partial name overlap)
    - Random distinct voter pairs
    """
    n = len(voters)
    features: list[dict[str, float]] = []
    seen: set[tuple[int, int]] = set()

    # 1. Same-house distinct voter pairs (genuine family members at same address)
    by_house: dict[str, list[int]] = {}
    for idx, v in enumerate(voters):
        h = normalize_text(v.get("house_no"))
        if h:
            by_house.setdefault(h, []).append(idx)
    for idxs in by_house.values():
        if len(idxs) >= 2:
            for a_pos in range(len(idxs)):
                for b_pos in range(a_pos + 1, len(idxs)):
                    i, j = idxs[a_pos], idxs[b_pos]
                    seen.add((min(i, j), max(i, j)))
                    features.append(compute_pair_features(voters[i], voters[j]))
                    if len(features) >= count // 3:
                        break
                if len(features) >= count // 3:
                    break
        if len(features) >= count // 3:
            break

    # 2. Highest-similarity same-gender close-age distinct pairs from the roll
    scored_candidates: list[tuple[float, int, int]] = []
    sample_indices = rng.sample(range(n), min(n, 220))
    for a_pos in range(len(sample_indices)):
        i = sample_indices[a_pos]
        ai = int(voters[i].get("age") or 0)
        gi = str(voters[i].get("gender") or "").upper()
        for b_pos in range(a_pos + 1, len(sample_indices)):
            j = sample_indices[b_pos]
            if (min(i, j), max(i, j)) in seen:
                continue
            aj = int(voters[j].get("age") or 0)
            gj = str(voters[j].get("gender") or "").upper()
            if gi == gj and abs(ai - aj) <= 4:
                sim = name_similarity(str(voters[i].get("name") or ""), str(voters[j].get("name") or ""))
                if sim >= 0.42:
                    scored_candidates.append((sim, i, j))
    scored_candidates.sort(key=lambda t: t[0], reverse=True)
    for _, i, j in scored_candidates[: count // 3]:
        seen.add((min(i, j), max(i, j)))
        features.append(compute_pair_features(voters[i], voters[j]))

    # 3. Synthetic family/namesake hard negatives (same surname OR same house + same relation, different first name)
    first_names = ["Ramesh", "Suresh", "Anitha", "Priya", "Kiran", "Deepak", "Meena", "Vijay", "Sunita", "Arjun"]
    target_synth = len(features) + count // 4
    while len(features) < min(count, target_synth):
        src = rng.choice(voters)
        parts = str(src.get("name") or "User Name").split()
        surname = parts[-1] if len(parts) > 1 else "Kumar"
        other_first = rng.choice(first_names)
        if other_first.lower() == parts[0].lower():
            continue
        other = dict(src)
        other["name"] = f"{other_first} {surname}"
        other["age"] = max(18, min(105, int(src.get("age") or 30) + rng.choice([-6, -4, -2, 0, 2, 4, 6])))
        # Keep relation sometimes (siblings/relatives) and house sometimes
        if rng.random() < 0.55:
            other["relation_name"] = _mutate_spelling(str(src.get("relation_name") or ""), rng, strength="heavy")
        else:
            other["relation_name"] = rng.choice(voters).get("relation_name", "")
        if rng.random() < 0.5:
            other["house_no"] = f"Alt-{rng.randint(1, 500)}"
        features.append(compute_pair_features(src, other))

    # 4. Fill remaining with random distinct voter pairs
    attempts = 0
    while len(features) < count and attempts < count * 20:
        attempts += 1
        i, j = rng.sample(range(n), 2)
        key = (min(i, j), max(i, j))
        if key in seen:
            continue
        seen.add(key)
        features.append(compute_pair_features(voters[i], voters[j]))

    return features[:count]


def _build_planted_dataset(
    voters: list[dict[str, Any]],
    num_positives: int = 120,
    seed: int = 42,
) -> tuple[list[list[float]], list[int]]:
    """Create balanced planted duplicate pairs and hard negative pairs."""
    rng = random.Random(seed)
    n = len(voters)
    if n < 2:
        raise ValueError("Need at least 2 voter records to train duplicate finder")

    pos_count = min(num_positives, n)
    chosen = rng.sample(voters, pos_count)

    X: list[list[float]] = []
    y: list[int] = []

    for src in chosen:
        dup = _make_planted_duplicate(src, rng)
        feat = compute_pair_features(src, dup)
        X.append(_feature_vector(feat))
        y.append(1)

    neg_features = _build_hard_negatives(voters, pos_count, rng)
    for feat in neg_features:
        X.append(_feature_vector(feat))
        y.append(0)

    return X, y


def train_and_evaluate(
    voters: list[dict[str, Any]],
    *,
    num_positives: int = 120,
    seed: int = 42,
) -> dict[str, Any]:
    """Train standardized LogisticRegression and report train, test, and CV metrics."""
    X, y = _build_planted_dataset(voters, num_positives=num_positives, seed=seed)
    X_arr = np.array(X, dtype=float)
    y_arr = np.array(y, dtype=int)

    X_train, X_test, y_train, y_test = train_test_split(
        X_arr, y_arr, test_size=0.30, random_state=seed, stratify=y_arr
    )

    model = Pipeline(
        [
            ("scaler", StandardScaler()),
            ("clf", LogisticRegression(C=0.5, max_iter=500, random_state=seed)),
        ]
    )
    model.fit(X_train, y_train)

    y_train_pred = model.predict(X_train)
    y_test_pred = model.predict(X_test)

    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=seed)
    cv_f1 = cross_val_score(model, X_arr, y_arr, cv=cv, scoring="f1")

    train_f1 = float(f1_score(y_train, y_train_pred, zero_division=0))
    test_f1 = float(f1_score(y_test, y_test_pred, zero_division=0))
    precision = float(precision_score(y_test, y_test_pred, zero_division=0))
    recall = float(recall_score(y_test, y_test_pred, zero_division=0))

    return {
        "model": model,
        "metrics": {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "test_f1": round(test_f1, 4),
            "train_f1": round(train_f1, 4),
            "cv_f1_mean": round(float(cv_f1.mean()), 4),
            "cv_f1_std": round(float(cv_f1.std()), 4),
            "train_pairs": int(len(y_train)),
            "test_pairs": int(len(y_test)),
            "label": "Measured on planted duplicate + hard-negative test pairs (in-memory copy)",
        },
    }


def find_candidate_duplicates(
    voters: list[dict[str, Any]],
    *,
    min_score: float = 0.50,
    limit: int = 20,
    seed: int = 42,
) -> dict[str, Any]:
    """Score real roll pairs (plus train/test/CV metrics on planted test pairs)."""
    trained = train_and_evaluate(voters, seed=seed)
    model: Pipeline = trained["model"]

    candidates: list[dict[str, Any]] = []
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
                if (
                    feat["name_similarity"] < 0.50
                    and feat["relation_similarity"] < 0.50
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
        dup["name"] = _mutate_spelling(str(src.get("name") or ""), rng, strength="light")
        dup["age"] = int(src.get("age") or 30) + 1
        planted.append(dup)
    return copy + planted
