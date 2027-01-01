"""Canonical expression label taxonomy for Nahida Desktop Live2D models.

Each class maps cleanly onto both the universal `DisplayEmotion` enum and the
richer `expressionKey` entries in `Nahida_1080` (`Happy1`, `StarEye`, `Shy`,
`Wink`, `Halfeyes`, `Sad1`). High-severity states (`Angry`, `Sad2`/`ParamPale`,
`black`) are intentionally excluded from text classification so ambiguous
sentences never flash harsh expressions; those remain driven by explicit system
events (errors, disconnects, cheek-poke Easter eggs).
"""

from __future__ import annotations

from dataclasses import dataclass

EXPRESSION_LABELS: tuple[str, ...] = (
    "neutral",
    "happy",
    "star",
    "shy",
    "wink",
    "thinking",
    "worried",
)

LABEL_TO_INDEX: dict[str, int] = {
    label: idx for idx, label in enumerate(EXPRESSION_LABELS)
}


@dataclass(frozen=True, slots=True)
class ExpressionMapping:
    """Mapping from a classifier label to Desktop runtime presentation fields."""

    label: str
    display_emotion: str
    expression_key: str
    default_motion: str
    min_confidence: float


# Expressive spikes (star / shy / wink) require slightly higher confidence so
# borderline utterances stay calm and natural instead of over-acting.
EXPRESSION_MAPPINGS: dict[str, ExpressionMapping] = {
    "neutral": ExpressionMapping(
        label="neutral",
        display_emotion="neutral",
        expression_key="neutral",
        default_motion="speaking",
        min_confidence=0.0,
    ),
    "happy": ExpressionMapping(
        label="happy",
        display_emotion="happy",
        expression_key="happy",
        default_motion="nod",
        min_confidence=0.40,
    ),
    "star": ExpressionMapping(
        label="star",
        display_emotion="happy",
        expression_key="star",
        default_motion="notify",
        min_confidence=0.46,
    ),
    "shy": ExpressionMapping(
        label="shy",
        display_emotion="happy",
        expression_key="shy",
        default_motion="wave",
        min_confidence=0.46,
    ),
    "wink": ExpressionMapping(
        label="wink",
        display_emotion="happy",
        expression_key="wink",
        default_motion="wave",
        min_confidence=0.46,
    ),
    "thinking": ExpressionMapping(
        label="thinking",
        display_emotion="thinking",
        expression_key="thinking",
        default_motion="point",
        min_confidence=0.40,
    ),
    "worried": ExpressionMapping(
        label="worried",
        display_emotion="worried",
        expression_key="worried",
        default_motion="speaking",
        min_confidence=0.44,
    ),
}
