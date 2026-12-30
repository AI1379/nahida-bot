"""Portable zero-dependency linear expression classifier (1:1 Rust blueprint).

This module deliberately uses ONLY Python's standard library (`json`, `math`)
for inference so it serves as the exact mathematical specification for the
future Rust implementation in `desktop/src-tauri`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from expression_classifier.features import (
    FeatureConfig,
    extract_feature_weights,
    split_sentences,
    vectorize_tfidf_l2,
)
from expression_classifier.taxonomy import (
    EXPRESSION_LABELS,
    EXPRESSION_MAPPINGS,
    ExpressionMapping,
)

MODEL_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class Prediction:
    """Structured prediction returned for a single sentence."""

    raw_label: str
    label: str
    confidence: float
    margin: float
    fell_back_to_neutral: bool
    mapping: ExpressionMapping
    probabilities: dict[str, float]


def _softmax(logits: list[float]) -> list[float]:
    if not logits:
        return []
    peak = max(logits)
    exps = [math.exp(val - peak) for val in logits]
    total = sum(exps)
    if total <= 0.0:
        uniform = 1.0 / len(logits)
        return [uniform] * len(logits)
    return [val / total for val in exps]


class PortableExpressionClassifier:
    """Sparse TF-IDF + temperature-calibrated linear softmax classifier."""

    def __init__(
        self,
        *,
        labels: tuple[str, ...],
        feature_config: FeatureConfig,
        vocab: dict[str, int],
        idf: list[float],
        weights: list[list[float]],
        biases: list[float],
        temperature: float = 1.0,
        min_confidence: dict[str, float] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.labels = labels
        self.feature_config = feature_config
        self.vocab = vocab
        self.idf = idf
        self.weights = weights
        self.biases = biases
        self.temperature = max(float(temperature), 1e-6)
        self.min_confidence = min_confidence or {
            label: EXPRESSION_MAPPINGS[label].min_confidence for label in labels
        }
        self.metadata = metadata or {}
        self._cue_indices: set[int] = {
            idx for token, idx in vocab.items() if token.startswith("CUE:")
        }
        self._expressive_symbol_indices: set[int] = {
            vocab[tok] for tok in ("CUE:HAS_SPARKLE", "CUE:HAS_MUSIC") if tok in vocab
        }

    def _predict_logits_with_signal(self, text: str) -> tuple[list[float], bool]:
        """Return (unscaled logits, has_lexical_or_symbol_signal)."""
        raw_features = extract_feature_weights(text, self.feature_config)
        sparse_vec = vectorize_tfidf_l2(
            raw_features,
            self.vocab,
            self.idf,
            sublinear_tf=self.feature_config.sublinear_tf,
        )
        has_signal = any(
            idx not in self._cue_indices or idx in self._expressive_symbol_indices
            for idx, _ in sparse_vec
        )
        logits: list[float] = []
        for class_idx in range(len(self.labels)):
            row = self.weights[class_idx]
            score = self.biases[class_idx]
            for feat_idx, feat_val in sparse_vec:
                score += row[feat_idx] * feat_val
            logits.append(score)
        return logits, has_signal

    def predict_logits(self, text: str) -> list[float]:
        """Return unscaled linear logits ordered by `self.labels`."""
        logits, _ = self._predict_logits_with_signal(text)
        return logits

    def predict_proba(self, text: str) -> dict[str, float]:
        """Return temperature-calibrated class probabilities for one utterance."""
        logits = self.predict_logits(text)
        inv_temp = 1.0 / self.temperature
        probs = _softmax([val * inv_temp for val in logits])
        return {self.labels[idx]: probs[idx] for idx in range(len(self.labels))}

    def predict(
        self,
        text: str,
        *,
        apply_neutral_fallback: bool = True,
    ) -> Prediction:
        """Predict label, confidence, margin, and Desktop mapping."""
        logits, has_signal = self._predict_logits_with_signal(text)
        inv_temp = 1.0 / self.temperature
        prob_vec = _softmax([val * inv_temp for val in logits])
        probs = {self.labels[idx]: prob_vec[idx] for idx in range(len(self.labels))}
        ranked = sorted(probs.items(), key=lambda item: item[1], reverse=True)
        raw_label, top_prob = ranked[0]
        second_prob = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = top_prob - second_prob

        threshold = self.min_confidence.get(raw_label, 0.0)
        fell_back = (
            apply_neutral_fallback
            and raw_label != "neutral"
            and (not has_signal or top_prob < threshold)
        )
        final_label = "neutral" if fell_back else raw_label
        mapping = EXPRESSION_MAPPINGS.get(final_label, EXPRESSION_MAPPINGS["neutral"])
        return Prediction(
            raw_label=raw_label,
            label=final_label,
            confidence=top_prob,
            margin=margin,
            fell_back_to_neutral=fell_back,
            mapping=mapping,
            probabilities=probs,
        )

    def predict_reply_segments(
        self,
        text: str,
        *,
        apply_neutral_fallback: bool = True,
        expressive_cooldown: int = 1,
    ) -> list[tuple[str, Prediction]]:
        """Split a multi-sentence reply and apply mild spike cooldown.

        Prevents back-to-back sentences from repeating high-intensity facial
        spikes (`star`, `shy`, `wink`) monotonously.
        """
        sentences = split_sentences(text)
        results: list[tuple[str, Prediction]] = []
        recent_spikes: list[str] = []
        spike_labels = {"star", "shy", "wink"}

        for sentence in sentences:
            pred = self.predict(sentence, apply_neutral_fallback=apply_neutral_fallback)
            if (
                expressive_cooldown > 0
                and pred.label in spike_labels
                and pred.label in recent_spikes[-expressive_cooldown:]
            ):
                # Soften repeated spike into warm `happy` instead of robotic repeat.
                pred = Prediction(
                    raw_label=pred.raw_label,
                    label="happy",
                    confidence=pred.confidence,
                    margin=pred.margin,
                    fell_back_to_neutral=False,
                    mapping=EXPRESSION_MAPPINGS["happy"],
                    probabilities=pred.probabilities,
                )
            results.append((sentence, pred))
            recent_spikes.append(pred.label)
        return results

    def to_artifact_dict(self, *, precision: int = 4) -> dict[str, Any]:
        """Serialize into a compact Rust-ready JSON artifact."""
        # Export vocab ordered by index so Rust only stores `tokens: Vec<String>`.
        ordered_tokens = [""] * len(self.vocab)
        for token, idx in self.vocab.items():
            ordered_tokens[idx] = token

        # Compact sparse representation per class to keep JSON tiny.
        sparse_weights: list[list[list[int | float]]] = []
        cutoff = 10.0 ** (-precision)
        for row in self.weights:
            entries: list[list[int | float]] = []
            for idx, value in enumerate(row):
                rounded = round(float(value), precision)
                if abs(rounded) >= cutoff:
                    entries.append([idx, rounded])
            sparse_weights.append(entries)

        return {
            "schema_version": MODEL_SCHEMA_VERSION,
            "labels": list(self.labels),
            "feature_config": {
                "ngram_min": self.feature_config.ngram_min,
                "ngram_max": self.feature_config.ngram_max,
                "include_word_tokens": self.feature_config.include_word_tokens,
                "split_script_features": self.feature_config.split_script_features,
                "pre_pivot_weight": self.feature_config.pre_pivot_weight,
                "post_pivot_weight": self.feature_config.post_pivot_weight,
                "cue_weight": self.feature_config.cue_weight,
                "sublinear_tf": self.feature_config.sublinear_tf,
            },
            "temperature": round(float(self.temperature), 4),
            "min_confidence": {
                label: round(float(self.min_confidence.get(label, 0.0)), 4)
                for label in self.labels
            },
            "tokens": ordered_tokens,
            "idf": [round(float(v), precision) for v in self.idf],
            "biases": [round(float(b), precision) for b in self.biases],
            "sparse_weights": sparse_weights,
            "metadata": self.metadata,
        }

    def save(self, path: Path, *, precision: int = 4) -> int:
        """Write compact JSON artifact to disk and return byte size."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            self.to_artifact_dict(precision=precision),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        path.write_text(payload, encoding="utf-8")
        return len(payload.encode("utf-8"))

    @classmethod
    def from_artifact_dict(cls, data: dict[str, Any]) -> PortableExpressionClassifier:
        if data.get("schema_version") != MODEL_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported model schema_version: {data.get('schema_version')}"
            )
        labels = tuple(data.get("labels", EXPRESSION_LABELS))
        fc = data["feature_config"]
        feature_config = FeatureConfig(
            ngram_min=int(fc["ngram_min"]),
            ngram_max=int(fc["ngram_max"]),
            include_word_tokens=bool(fc.get("include_word_tokens", False)),
            split_script_features=bool(fc.get("split_script_features", False)),
            pre_pivot_weight=float(fc["pre_pivot_weight"]),
            post_pivot_weight=float(fc["post_pivot_weight"]),
            cue_weight=float(fc["cue_weight"]),
            sublinear_tf=bool(fc["sublinear_tf"]),
        )
        tokens: list[str] = list(data["tokens"])
        vocab = {token: idx for idx, token in enumerate(tokens)}
        idf = [float(v) for v in data["idf"]]
        biases = [float(b) for b in data["biases"]]
        temperature = float(data.get("temperature", 1.0))

        num_features = len(tokens)
        weights: list[list[float]] = []
        for sparse_row in data["sparse_weights"]:
            dense = [0.0] * num_features
            for idx, val in sparse_row:
                dense[int(idx)] = float(val)
            weights.append(dense)

        min_confidence = {
            str(k): float(v) for k, v in data.get("min_confidence", {}).items()
        }
        return cls(
            labels=labels,
            feature_config=feature_config,
            vocab=vocab,
            idf=idf,
            weights=weights,
            biases=biases,
            temperature=temperature,
            min_confidence=min_confidence,
            metadata=dict(data.get("metadata", {})),
        )

    @classmethod
    def load(cls, path: Path) -> PortableExpressionClassifier:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_artifact_dict(data)
