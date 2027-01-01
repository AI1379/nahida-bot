"""Dataset loading, Desktop preference ingestion, and stratified splitting."""

from __future__ import annotations

import json
from hashlib import sha256
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from expression_classifier.taxonomy import EXPRESSION_LABELS

CORPORA_DIR = Path(__file__).resolve().parent / "corpora"
DEFAULT_SEED_CORPUS = CORPORA_DIR / "seed_corpus.jsonl"
DEFAULT_ADVERSARIAL_EVAL = CORPORA_DIR / "adversarial_eval.jsonl"

# Maps Desktop MotionFeedbackPanel correction.emotion / intent into our 7-class space.
_FEEDBACK_EMOTION_MAP: dict[str, str] = {
    "neutral": "neutral",
    "happy": "happy",
    "surprised": "star",
    "thinking": "thinking",
    "worried": "worried",
    "error": "worried",
    "offline": "worried",
    "star": "star",
    "shy": "shy",
    "wink": "wink",
}

_FEEDBACK_INTENT_MAP: dict[str, str] = {
    "celebrate": "star",
    "surprised": "star",
    "apology": "worried",
    "concerned": "worried",
    "error": "worried",
    "thinking": "thinking",
    "greet": "happy",
    "agree": "happy",
    "explain": "neutral",
    "idle": "neutral",
}


@dataclass(frozen=True, slots=True)
class Sample:
    """One labeled training or evaluation utterance."""

    text: str
    label: str
    category: str = "general"
    source: str = "seed"
    weight: float = 1.0


def load_jsonl_samples(
    path: Path,
    *,
    default_source: str = "seed",
) -> list[Sample]:
    """Load labeled samples from a JSONL file."""
    valid_labels = set(EXPRESSION_LABELS)
    samples: list[Sample] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            record = json.loads(stripped)
            text = str(record.get("text", "")).strip()
            label = str(record.get("label", "")).strip()
            if not text:
                raise ValueError(f"{path}:{line_no}: empty text")
            if label not in valid_labels:
                raise ValueError(f"{path}:{line_no}: unknown label {label!r}")
            samples.append(
                Sample(
                    text=text,
                    label=label,
                    category=str(record.get("category", "general")),
                    source=str(record.get("source", default_source)),
                    weight=float(record.get("weight", 1.0)),
                )
            )
    return samples


def _parse_feedback_records(
    path: Path,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Parse preference records and retracted IDs from a JSONL stream."""
    records: list[dict[str, Any]] = []
    retracted_ids: set[str] = set()
    with path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            rec_type = record.get("type")
            if rec_type == "motion_preference_retraction":
                target = record.get("retractsPreferenceId")
                if isinstance(target, str) and target:
                    retracted_ids.add(target)
            elif rec_type == "motion_preference":
                records.append(record)
    return records, retracted_ids


def _feedback_record_to_sample(
    record: dict[str, Any],
    retracted_ids: set[str],
    sample_weight: float,
) -> Sample | None:
    """Convert one non-retracted preference record into a Sample, or None."""
    pref_id = record.get("preferenceId")
    if isinstance(pref_id, str) and pref_id in retracted_ids:
        return None
    raw_text = record.get("assistantText")
    if not isinstance(raw_text, str):
        return None
    text = raw_text.strip()
    correction = record.get("correction")
    if not text or not isinstance(correction, dict):
        return None
    raw_emotion = str(correction.get("emotion", "")).strip().lower()
    raw_intent = str(correction.get("intent", "")).strip().lower()
    mapped = _FEEDBACK_EMOTION_MAP.get(raw_emotion) or _FEEDBACK_INTENT_MAP.get(
        raw_intent
    )
    if not mapped:
        return None
    return Sample(
        text=text,
        label=mapped,
        category="desktop_feedback",
        source="feedback",
        weight=sample_weight,
    )


def load_desktop_feedback_samples(
    path: Path,
    *,
    sample_weight: float = 2.0,
) -> list[Sample]:
    """Extract user-corrected training samples from Desktop motion-dataset.jsonl.

    Honors retraction records (`type == "motion_preference_retraction"`) so
    undone ratings never leak into retraining.
    """
    records, retracted_ids = _parse_feedback_records(path)
    samples: list[Sample] = []
    for record in records:
        sample = _feedback_record_to_sample(record, retracted_ids, sample_weight)
        if sample is not None:
            samples.append(sample)
    return samples


def deduplicate_samples(samples: list[Sample]) -> list[Sample]:
    """Keep the highest-priority sample when identical normalized text appears."""
    seen: dict[str, Sample] = {}
    for sample in samples:
        key = " ".join(sample.text.strip().lower().split())
        existing = seen.get(key)
        if existing is None or sample.weight > existing.weight:
            seen[key] = sample
    return list(seen.values())


def split_fingerprint(train: list[Sample], test: list[Sample]) -> str:
    """Identify both partitions without storing user feedback in metadata."""
    partitions = [
        [(sample.text, sample.label, sample.weight) for sample in part]
        for part in (train, test)
    ]
    return sha256(json.dumps(partitions, separators=(",", ":")).encode()).hexdigest()
