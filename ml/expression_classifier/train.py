"""Offline training, 5-fold CV comparison, OOF temperature calibration, and export.

Usage:
    uv run --project ml --directory ml python -m expression_classifier.train
    uv run --project ml --directory ml python -m expression_classifier.train --feedback-jsonl path/to/motion-dataset.jsonl
"""

from __future__ import annotations

import argparse
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from scipy.optimize import minimize_scalar
from scipy.sparse import csr_matrix
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score, log_loss
from sklearn.model_selection import StratifiedKFold, train_test_split

from expression_classifier.dataset import (
    DEFAULT_SEED_CORPUS,
    Sample,
    deduplicate_samples,
    load_desktop_feedback_samples,
    load_jsonl_samples,
    split_fingerprint,
)
from expression_classifier.features import (
    FeatureConfig,
    extract_feature_weights,
    vectorize_tfidf_l2,
)
from expression_classifier.model import PortableExpressionClassifier
from expression_classifier.taxonomy import EXPRESSION_LABELS, LABEL_TO_INDEX

DEFAULT_ARTIFACT_PATH = (
    Path(__file__).resolve().parent / "artifacts" / "expression_model_v1.json"
)


@dataclass(frozen=True, slots=True)
class CandidateConfig:
    """One hyperparameter candidate evaluated via stratified 5-fold CV."""

    name: str
    feature_config: FeatureConfig
    min_df: int
    max_features: int | None
    alpha: float  # L2 penalty strength (alpha = 1 / C in sklearn >= 1.10)


CANDIDATES: tuple[CandidateConfig, ...] = (
    CandidateConfig(
        name="baseline_char13_no_pivot",
        feature_config=FeatureConfig(
            ngram_min=1,
            ngram_max=3,
            include_word_tokens=False,
            split_script_features=False,
            pre_pivot_weight=1.0,
            post_pivot_weight=1.0,
            cue_weight=0.0,
        ),
        min_df=2,
        max_features=4500,
        alpha=0.25,
    ),
    CandidateConfig(
        name="char13_word_mixed_a0125",
        feature_config=FeatureConfig(
            ngram_min=1,
            ngram_max=3,
            include_word_tokens=True,
            split_script_features=False,
        ),
        min_df=2,
        max_features=6000,
        alpha=0.125,
    ),
    CandidateConfig(
        name="script_split_a025",
        feature_config=FeatureConfig(
            ngram_min=1,
            ngram_max=3,
            include_word_tokens=True,
            split_script_features=True,
        ),
        min_df=2,
        max_features=6000,
        alpha=0.25,
    ),
    CandidateConfig(
        name="script_split_a0125",
        feature_config=FeatureConfig(
            ngram_min=1,
            ngram_max=3,
            include_word_tokens=True,
            split_script_features=True,
        ),
        min_df=2,
        max_features=6000,
        alpha=0.125,
    ),
    CandidateConfig(
        name="script_split_a008",
        feature_config=FeatureConfig(
            ngram_min=1,
            ngram_max=3,
            include_word_tokens=True,
            split_script_features=True,
        ),
        min_df=2,
        max_features=6000,
        alpha=0.08,
    ),
    CandidateConfig(
        name="script_split_char14_a0125",
        feature_config=FeatureConfig(
            ngram_min=1,
            ngram_max=4,
            include_word_tokens=True,
            split_script_features=True,
        ),
        min_df=2,
        max_features=7000,
        alpha=0.125,
    ),
)


def build_tfidf_vocab(
    samples: list[Sample],
    feature_config: FeatureConfig,
    *,
    min_df: int = 2,
    max_features: int | None = 5500,
) -> tuple[dict[str, int], list[float]]:
    """Build deterministic TF-IDF vocabulary & smooth IDF vector from training docs."""
    doc_freq: dict[str, int] = {}
    total_tf: dict[str, float] = {}
    n_docs = len(samples)

    for sample in samples:
        feats = extract_feature_weights(sample.text, feature_config)
        for token, tf in feats.items():
            doc_freq[token] = doc_freq.get(token, 0) + 1
            total_tf[token] = total_tf.get(token, 0.0) + tf

    kept = [
        (token, df)
        for token, df in doc_freq.items()
        if df >= min_df
        or token.startswith("CUE:")
        or (feature_config.split_script_features and token.startswith(("W:", "P:")))
    ]
    # Keep all cue tokens and highest-document-frequency features when capped.
    kept.sort(
        key=lambda item: (
            0 if item[0].startswith("CUE:") else 1,
            -item[1],
            -total_tf[item[0]],
            item[0],
        )
    )
    if max_features is not None and len(kept) > max_features:
        kept = kept[:max_features]

    # Sort deterministically by token for stable diff-friendly exports.
    kept.sort(key=lambda item: item[0])
    vocab = {token: idx for idx, (token, _) in enumerate(kept)}
    idf = [math.log((1.0 + n_docs) / (1.0 + df)) + 1.0 for _, df in kept]
    return vocab, idf


def samples_to_csr(
    samples: list[Sample],
    feature_config: FeatureConfig,
    vocab: dict[str, int],
    idf: list[float],
) -> csr_matrix:
    """Convert samples into a CSR matrix using the exact portable feature math."""
    indptr = [0]
    indices: list[int] = []
    data: list[float] = []
    for sample in samples:
        feats = extract_feature_weights(sample.text, feature_config)
        sparse = vectorize_tfidf_l2(
            feats, vocab, idf, sublinear_tf=feature_config.sublinear_tf
        )
        for idx, val in sparse:
            indices.append(idx)
            data.append(val)
        indptr.append(len(indices))
    return csr_matrix(
        (
            np.asarray(data, dtype=np.float64),
            np.asarray(indices, dtype=np.int32),
            np.asarray(indptr, dtype=np.int32),
        ),
        shape=(len(samples), len(vocab)),
    )


def fit_temperature_scaling(
    oof_logits: np.ndarray,
    y_true: np.ndarray,
) -> tuple[float, float, float]:
    """Fit scalar temperature T > 0 on out-of-fold logits to minimize NLL.

    Returns `(best_temperature, raw_nll, calibrated_nll)`.
    """

    def nll_for_temp(temp: float) -> float:
        scaled = oof_logits / temp
        shifted = scaled - np.max(scaled, axis=1, keepdims=True)
        exps = np.exp(shifted)
        probs = exps / np.sum(exps, axis=1, keepdims=True)
        return float(
            log_loss(
                y_true,
                probs,
                labels=list(range(len(EXPRESSION_LABELS))),
            )
        )

    raw_nll = nll_for_temp(1.0)
    res = minimize_scalar(
        nll_for_temp,
        bounds=(0.20, 2.50),
        method="bounded",
    )
    best_temp = float(res.x)
    cal_nll = float(res.fun)
    return best_temp, raw_nll, cal_nll


def fit_portable_model(
    train_samples: list[Sample],
    candidate: CandidateConfig,
    *,
    temperature: float = 1.0,
    prune_top_k: int | None = None,
    metadata: dict[str, object] | None = None,
) -> tuple[PortableExpressionClassifier, LogisticRegression]:
    """Fit a scikit-learn LogisticRegression and wrap as a portable classifier."""
    vocab, idf = build_tfidf_vocab(
        train_samples,
        candidate.feature_config,
        min_df=candidate.min_df,
        max_features=candidate.max_features,
    )
    x_train = samples_to_csr(train_samples, candidate.feature_config, vocab, idf)
    y_train = np.asarray(
        [LABEL_TO_INDEX[s.label] for s in train_samples], dtype=np.int64
    )
    sample_weights = np.asarray([s.weight for s in train_samples], dtype=np.float64)

    clf = LogisticRegression(
        alpha=candidate.alpha,
        class_weight="balanced",
        max_iter=1500,
        random_state=42,
    )
    clf.fit(x_train, y_train, sample_weight=sample_weights)

    weights = clf.coef_.tolist()
    biases = clf.intercept_.tolist()

    if prune_top_k is not None and prune_top_k < len(vocab):
        # Prune to features with largest L2 weight norm across classes so the
        # exported artifact stays small without losing discriminative power.
        norms = np.linalg.norm(clf.coef_, axis=0)
        keep_indices = set(np.argsort(norms)[-prune_top_k:].tolist())
        # Always preserve explicit CUE:* structural features.
        for token, idx in vocab.items():
            if token.startswith("CUE:"):
                keep_indices.add(idx)
        sorted_keep = sorted(keep_indices)
        old_to_new = {old: new for new, old in enumerate(sorted_keep)}
        ordered_old_tokens = [""] * len(vocab)
        for token, idx in vocab.items():
            ordered_old_tokens[idx] = token
        vocab = {ordered_old_tokens[old]: new for old, new in old_to_new.items()}
        idf = [idf[old] for old in sorted_keep]
        weights = [[row[old] for old in sorted_keep] for row in weights]

    portable = PortableExpressionClassifier(
        labels=EXPRESSION_LABELS,
        feature_config=candidate.feature_config,
        vocab=vocab,
        idf=idf,
        weights=weights,
        biases=biases,
        temperature=temperature,
        metadata={
            "candidate": candidate.name,
            "train_samples": len(train_samples),
            "vocab_size": len(vocab),
            "temperature": round(temperature, 4),
            "trained_at": datetime.now(UTC).isoformat(),
            **(metadata or {}),
        },
    )
    return portable, clf


@dataclass(frozen=True, slots=True)
class CvResult:
    mean_macro_f1: float
    mean_accuracy: float
    temperature: float
    raw_nll: float
    cal_nll: float
    oof_fallback_macro_f1: float


def cross_validate_candidate(
    samples: list[Sample],
    candidate: CandidateConfig,
    *,
    n_splits: int = 5,
    seed: int = 42,
) -> CvResult:
    """Run stratified K-fold CV and fit out-of-fold temperature scaling."""
    y = np.asarray([LABEL_TO_INDEX[s.label] for s in samples], dtype=np.int64)
    skf = StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=seed)
    f1s: list[float] = []
    accs: list[float] = []
    oof_logits = np.zeros((len(samples), len(EXPRESSION_LABELS)), dtype=np.float64)

    for train_idx, val_idx in skf.split(np.zeros(len(samples)), y):
        tr = [samples[i] for i in train_idx]
        va = [samples[i] for i in val_idx]
        model, _ = fit_portable_model(tr, candidate)
        y_true = [s.label for s in va]
        y_pred: list[str] = []
        for idx, s in zip(val_idx, va, strict=True):
            logits = model.predict_logits(s.text)
            oof_logits[idx] = logits
            pred_idx = int(np.argmax(logits))
            y_pred.append(EXPRESSION_LABELS[pred_idx])
        f1s.append(float(f1_score(y_true, y_pred, average="macro")))
        accs.append(float(accuracy_score(y_true, y_pred)))

    temp, raw_nll, cal_nll = fit_temperature_scaling(oof_logits, y)

    # Check calibrated OOF macro-F1 with default neutral fallback thresholds.
    scaled = oof_logits / temp
    shifted = scaled - np.max(scaled, axis=1, keepdims=True)
    exps = np.exp(shifted)
    probs = exps / np.sum(exps, axis=1, keepdims=True)
    oof_pred_fb: list[str] = []
    from expression_classifier.taxonomy import EXPRESSION_MAPPINGS

    for row in probs:
        top_idx = int(np.argmax(row))
        lbl = EXPRESSION_LABELS[top_idx]
        if (
            lbl != "neutral"
            and float(row[top_idx]) < EXPRESSION_MAPPINGS[lbl].min_confidence
        ):
            lbl = "neutral"
        oof_pred_fb.append(lbl)
    oof_fb_f1 = float(
        f1_score([s.label for s in samples], oof_pred_fb, average="macro")
    )

    return CvResult(
        mean_macro_f1=float(np.mean(f1s)),
        mean_accuracy=float(np.mean(accs)),
        temperature=temp,
        raw_nll=raw_nll,
        cal_nll=cal_nll,
        oof_fallback_macro_f1=oof_fb_f1,
    )


def load_split(
    corpus: Path, feedback: Path | None, test_size: float, seed: int
) -> tuple[list[Sample], list[Sample]]:
    """Reproduce the same corpus, corrections and split during evaluation."""
    samples = load_jsonl_samples(corpus)
    if feedback is not None:
        samples.extend(load_desktop_feedback_samples(feedback))
    samples = deduplicate_samples(samples)
    train, test = train_test_split(
        samples,
        test_size=test_size,
        stratify=[s.label for s in samples],
        random_state=seed,
    )
    return train, test


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Train and export the local Nahida expression classifier."
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=DEFAULT_SEED_CORPUS,
        help="Path to labeled JSONL corpus.",
    )
    parser.add_argument(
        "--feedback-jsonl",
        type=Path,
        default=None,
        help="Optional Desktop motion-dataset.jsonl with user preference corrections.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_ARTIFACT_PATH,
        help="Output path for the exported compact JSON artifact.",
    )
    parser.add_argument(
        "--prune-top-k",
        type=int,
        default=3200,
        help="Keep top-K most informative features (plus all CUE:* tokens).",
    )
    parser.add_argument(
        "--test-size",
        type=float,
        default=0.20,
        help="Held-out stratified test split ratio (excluded from CV & training).",
    )
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    train_samples, test_samples = load_split(
        args.corpus, args.feedback_jsonl, args.test_size, args.seed
    )

    print(
        f"Dataset: {len(train_samples) + len(test_samples)} unique samples "
        f"(train={len(train_samples)}, held-out test={len(test_samples)})"
    )
    print("\n5-fold Stratified Cross-Validation (on train split):")
    print(
        f"{'Candidate':<28} {'Macro-F1':>9} {'Acc':>8} "
        f"{'Temp':>6} {'NLL(1->T)':>15} {'CalFB-F1':>9}"
    )
    print("-" * 80)

    best_candidate = CANDIDATES[0]
    best_res: CvResult | None = None
    cv_summary: dict[str, dict[str, float]] = {}

    for candidate in CANDIDATES:
        res = cross_validate_candidate(
            train_samples, candidate, n_splits=5, seed=args.seed
        )
        cv_summary[candidate.name] = {
            "macro_f1": round(res.mean_macro_f1, 4),
            "accuracy": round(res.mean_accuracy, 4),
            "temperature": round(res.temperature, 4),
            "raw_nll": round(res.raw_nll, 4),
            "cal_nll": round(res.cal_nll, 4),
            "oof_fallback_macro_f1": round(res.oof_fallback_macro_f1, 4),
        }
        print(
            f"{candidate.name:<28} {res.mean_macro_f1:>9.4f} {res.mean_accuracy:>8.4f} "
            f"{res.temperature:>6.3f} {res.raw_nll:>6.3f} -> {res.cal_nll:<6.3f} "
            f"{res.oof_fallback_macro_f1:>9.4f}"
        )
        if best_res is None or res.mean_macro_f1 > best_res.mean_macro_f1:
            best_res = res
            best_candidate = candidate

    assert best_res is not None
    print(
        f"\nSelected best candidate: {best_candidate.name} "
        f"(CV macro-F1={best_res.mean_macro_f1:.4f}, "
        f"calibrated T={best_res.temperature:.3f}, "
        f"NLL {best_res.raw_nll:.3f} -> {best_res.cal_nll:.3f})"
    )

    # Fit on train_samples only so evaluate.py measures strictly unseen held-out test data.
    portable, _ = fit_portable_model(
        train_samples,
        best_candidate,
        temperature=best_res.temperature,
        prune_top_k=args.prune_top_k,
        metadata={
            "split_seed": args.seed,
            "split_fingerprint": split_fingerprint(train_samples, test_samples),
            "test_size": args.test_size,
            "cv_macro_f1": round(best_res.mean_macro_f1, 4),
            "cv_raw_nll": round(best_res.raw_nll, 4),
            "cv_cal_nll": round(best_res.cal_nll, 4),
            "cv_summary": cv_summary,
        },
    )

    size_bytes = portable.save(args.output)
    y_true = [s.label for s in test_samples]
    y_pred_raw = [
        portable.predict(s.text, apply_neutral_fallback=False).label
        for s in test_samples
    ]
    y_pred_cal = [
        portable.predict(s.text, apply_neutral_fallback=True).label
        for s in test_samples
    ]
    print(
        f"Held-out test ({len(test_samples)} samples): "
        f"raw macro-F1={f1_score(y_true, y_pred_raw, average='macro'):.4f}, "
        f"raw acc={accuracy_score(y_true, y_pred_raw):.4f} | "
        f"with neutral-threshold macro-F1={f1_score(y_true, y_pred_cal, average='macro'):.4f}, "
        f"acc={accuracy_score(y_true, y_pred_cal):.4f}"
    )
    print(
        f"Exported portable artifact: {args.output} "
        f"({size_bytes / 1024:.1f} KB, vocab={len(portable.vocab)} features)"
    )


if __name__ == "__main__":
    main()
