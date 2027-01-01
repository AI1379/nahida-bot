"""Comprehensive Python evaluation & interactive inspection CLI.

Evaluates the exported portable JSON artifact (NOT sklearn!) on:
1. The held-out stratified test split (per-class precision/recall/F1 + confusion matrix).
2. The strictly unseen adversarial benchmark (negations, clause turns, tech
   false-positives, Nahida metaphors, short particles, bilingual utterances).
3. Pure-Python inference latency & artifact footprint benchmark.
4. Optional ad-hoc `--text` predictions (including multi-sentence segmentation).
"""

from __future__ import annotations

import argparse
import time
from collections import defaultdict
from pathlib import Path

from sklearn.metrics import (
    accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
)

from expression_classifier.dataset import (
    DEFAULT_ADVERSARIAL_EVAL,
    DEFAULT_SEED_CORPUS,
    Sample,
    load_jsonl_samples,
    split_fingerprint,
)
from expression_classifier.model import PortableExpressionClassifier
from expression_classifier.taxonomy import EXPRESSION_LABELS
from expression_classifier.train import DEFAULT_ARTIFACT_PATH, load_split


def _print_confusion_matrix(y_true: list[str], y_pred: list[str]) -> None:
    cm = confusion_matrix(y_true, y_pred, labels=list(EXPRESSION_LABELS))
    header = "true \\ pred".ljust(12) + "".join(
        lbl[:7].rjust(8) for lbl in EXPRESSION_LABELS
    )
    print(header)
    print("-" * len(header))
    for idx, label in enumerate(EXPRESSION_LABELS):
        row = label.ljust(12) + "".join(
            str(int(cm[idx, col])).rjust(8) for col in range(len(EXPRESSION_LABELS))
        )
        print(row)


def evaluate_split(
    model: PortableExpressionClassifier,
    title: str,
    samples: list[Sample],
    *,
    show_errors: int = 15,
    apply_neutral_fallback: bool = True,
) -> dict[str, float]:
    y_true = [s.label for s in samples]
    preds = [
        model.predict(s.text, apply_neutral_fallback=apply_neutral_fallback)
        for s in samples
    ]
    y_pred = [p.label for p in preds]

    macro_f1 = float(f1_score(y_true, y_pred, average="macro", zero_division=0))
    acc = float(accuracy_score(y_true, y_pred))

    print(
        f"\n=== {title} (n={len(samples)}, neutral_fallback={apply_neutral_fallback}) ==="
    )
    print(f"Accuracy: {acc:.4f} | Macro-F1: {macro_f1:.4f}\n")
    print(
        classification_report(
            y_true,
            y_pred,
            labels=list(EXPRESSION_LABELS),
            digits=3,
            zero_division=0,
        )
    )
    _print_confusion_matrix(y_true, y_pred)

    # Category breakdown (especially informative on adversarial eval)
    by_cat: dict[str, list[tuple[Sample, str, float]]] = defaultdict(list)
    for sample, pred in zip(samples, preds, strict=True):
        by_cat[sample.category].append((sample, pred.label, pred.confidence))
    if len(by_cat) > 1:
        print("\nBy category:")
        for cat in sorted(by_cat):
            items = by_cat[cat]
            correct = sum(1 for s, pred_lbl, _ in items if s.label == pred_lbl)
            print(
                f"  {cat:<24} {correct:>3}/{len(items):<3} ({correct / len(items) * 100:5.1f}%)"
            )

    errors = [
        (sample, pred)
        for sample, pred in zip(samples, preds, strict=True)
        if sample.label != pred.label
    ]
    if errors and show_errors > 0:
        print(f"\nSample errors ({min(len(errors), show_errors)}/{len(errors)}):")
        for sample, pred in errors[:show_errors]:
            top2 = sorted(
                pred.probabilities.items(), key=lambda kv: kv[1], reverse=True
            )[:3]
            top_str = ", ".join(f"{k}:{v:.2f}" for k, v in top2)
            print(
                f"  [{sample.category}] gold={sample.label:<8} pred={pred.label:<8} "
                f"({top_str}) | {sample.text}"
            )

    return {"accuracy": acc, "macro_f1": macro_f1}


def benchmark_latency(
    model: PortableExpressionClassifier,
    samples: list[Sample],
    rounds: int = 5,
) -> float:
    texts = [s.text for s in samples]
    # Warm-up
    for text in texts[:20]:
        model.predict(text)
    t0 = time.perf_counter()
    for _ in range(rounds):
        for text in texts:
            model.predict(text)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    per_utterance_ms = elapsed_ms / (len(texts) * rounds)
    print(
        f"\n=== Pure-Python Portable Latency ===\n"
        f"{len(texts) * rounds} predictions in {elapsed_ms:.1f} ms "
        f"-> {per_utterance_ms:.4f} ms / sentence"
    )
    return per_utterance_ms


def inspect_texts(model: PortableExpressionClassifier, texts: list[str]) -> None:
    print("\n=== Interactive Predictions ===")
    for text in texts:
        segments = model.predict_reply_segments(text)
        print(f"\nInput: {text}")
        for seg_text, pred in segments:
            top3 = sorted(
                pred.probabilities.items(), key=lambda kv: kv[1], reverse=True
            )[:3]
            probs_str = ", ".join(f"{k}:{v:.2f}" for k, v in top3)
            fb_tag = " [fallback->neutral]" if pred.fell_back_to_neutral else ""
            print(
                f"  -> [{pred.label:<8} -> emotion={pred.mapping.display_emotion}, "
                f"expr={pred.mapping.expression_key}] conf={pred.confidence:.2f}{fb_tag} "
                f"({probs_str}) | {seg_text}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate the exported portable expression classifier."
    )
    parser.add_argument(
        "--model",
        type=Path,
        default=DEFAULT_ARTIFACT_PATH,
        help="Path to exported portable JSON model.",
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=DEFAULT_SEED_CORPUS,
        help="Path to seed corpus (reproduces held-out test split).",
    )
    parser.add_argument(
        "--feedback-jsonl",
        type=Path,
        help="The same Desktop feedback snapshot used for training.",
    )
    parser.add_argument(
        "--adversarial",
        type=Path,
        default=DEFAULT_ADVERSARIAL_EVAL,
        help="Path to strictly unseen adversarial JSONL benchmark.",
    )
    parser.add_argument(
        "--text",
        action="append",
        default=[],
        help="Run interactive prediction on custom text (repeatable).",
    )
    args = parser.parse_args()

    model = PortableExpressionClassifier.load(args.model)
    artifact_kb = args.model.stat().st_size / 1024.0
    print(
        f"Loaded portable model: {args.model.name} "
        f"({artifact_kb:.1f} KB, vocab={len(model.vocab)}, "
        f"T={model.temperature:.3f}, candidate={model.metadata.get('candidate')})"
    )

    if args.text:
        inspect_texts(model, args.text)
        return

    seed = int(model.metadata.get("split_seed", 42))
    test_size = float(model.metadata.get("test_size", 0.20))
    train_samples, test_samples = load_split(
        args.corpus, args.feedback_jsonl, test_size, seed
    )
    if model.metadata.get("split_fingerprint") != split_fingerprint(
        train_samples, test_samples
    ):
        parser.error(
            "Cannot reproduce training split. Use the original --corpus and "
            "--feedback-jsonl snapshots or retrain the model."
        )

    evaluate_split(
        model,
        "Held-out Stratified Test Split (with calibrated neutral fallback)",
        test_samples,
        apply_neutral_fallback=True,
    )
    evaluate_split(
        model,
        "Held-out Stratified Test Split (raw argmax)",
        test_samples,
        show_errors=10,
        apply_neutral_fallback=False,
    )

    if args.adversarial.exists():
        adv_samples = load_jsonl_samples(args.adversarial, default_source="adversarial")
        seen = {" ".join(s.text.lower().split()) for s in train_samples}
        if any(" ".join(s.text.lower().split()) in seen for s in adv_samples):
            parser.error("Adversarial samples overlap the training split.")
        if not adv_samples:
            parser.error("The adversarial corpus is empty.")
        evaluate_split(
            model,
            "Unseen Adversarial & OOD Benchmark (with neutral fallback)",
            adv_samples,
            show_errors=25,
            apply_neutral_fallback=True,
        )
        evaluate_split(
            model,
            "Unseen Adversarial & OOD Benchmark (raw argmax)",
            adv_samples,
            show_errors=10,
            apply_neutral_fallback=False,
        )
        benchmark_latency(model, adv_samples)


if __name__ == "__main__":
    main()
