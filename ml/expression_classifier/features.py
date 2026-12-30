"""Rust-portable text feature extraction for local expression classification.

Design goals:
- Zero external NLP/tokenization dependencies (no jieba, no spaCy, no regex
  backtracking tricks) so the exact same feature pipeline can be ported to
  ~130 lines of pure Rust with < 1e-6 numerical drift.
- Clause-aware weighting: Chinese and English dialogue pivots on contrast
  markers ("但是", "不过", "幸好", "but", ...). Features after the last
  contrast marker receive higher weight while pre-contrast clauses are damped,
  and pragmatic cues focus on the dominant post-pivot clause.
- Script-aware hybrid representation:
  - Non-ASCII / CJK text uses char n-grams (morpheme-rich in Chinese).
  - ASCII / English text uses word unigrams (`W:<word>`), word bigrams
    (`B:<w1>_<w2>`), and 4-char stem prefixes (`P:<stem>` for len >= 5) instead
    of noisy ASCII char 1-3 grams like `'o'` or `'ed '`.
  - Explicit structural cue tokens (`CUE:*`) live in the same sparse L2 TF-IDF
    vector space.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# Pivot markers ordered longest-first so multi-char phrases match first.
PIVOT_MARKERS: tuple[str, ...] = (
    "不过好在",
    "不过现在",
    "但是现在",
    "还好现在",
    "幸好现在",
    "但是",
    "不过",
    "可是",
    "然而",
    "幸好",
    "还好",
    "好在",
    "总算",
    "反而",
    "但",
    " but ",
    " however",
    " thankfully",
    " luckily",
)

NEGATED_WORRY_PATTERNS: tuple[str, ...] = (
    "别担心",
    "不用担心",
    "不必担心",
    "不要担心",
    "没什么好担心",
    "别害怕",
    "别怕",
    "不用怕",
    "别紧张",
    "不用紧张",
    "别慌",
    "别焦虑",
    "不用焦虑",
    "别自责",
    "不用自责",
    "不必自责",
    "别太自责",
    "不用抱歉",
    "不必抱歉",
    "不用道歉",
    "不必道歉",
    "别道歉",
    "别客气",
    "不用客气",
    "不用谢",
    "没关系",
    "不要紧",
    "不碍事",
    "不算大事",
    "没什么大不了",
    "没问题",
    "没有问题",
    "没有报错",
    "无报错",
    "没有错误",
    "无错误",
    "零错误",
    "零失败",
    "没有失败",
    "没有异常",
    "没有泄漏",
    "没有丢",
    "没有风险",
    "没有坏",
    "没坏",
    "没出岔子",
    "没有出岔子",
    "一切正常",
    "完全正常",
    "不算难",
    "不难",
    "不棘手",
    "不算棘手",
    "不算严重",
    "don't worry",
    "no need to worry",
    "no worries",
    "don't be afraid",
    "don't panic",
    "no need to apologize",
    "don't be sorry",
    "no problem",
    "not a problem",
    "nothing went wrong",
    "nothing broke",
    "no errors",
    "zero errors",
    "zero failures",
    "all clear",
)

CODE_OR_IDENTIFIER_RE = re.compile(
    r"(?:`[^`]+`|[a-z]+_[a-z0-9_]+|[a-z0-9_]+\.(?:py|ts|rs|json|yaml|md|exe)|/[a-z0-9_./-]{3,}|\b(?:http|status)\s*\d{3}\b|0x[0-9a-f]+)"
)
ASCII_WORD_RE = re.compile(r"[a-z][a-z']{1,}")
ASCII_RUN_RE = re.compile(r"[a-z0-9'_]+")
WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class FeatureConfig:
    """Hyperparameters shared by Python training and exported Rust artifacts."""

    ngram_min: int = 1
    ngram_max: int = 3
    include_word_tokens: bool = True
    split_script_features: bool = True
    pre_pivot_weight: float = 0.45
    post_pivot_weight: float = 1.45
    cue_weight: float = 1.15
    sublinear_tf: bool = True


def normalize_text(text: str) -> str:
    """Deterministic lowercase + whitespace normalization."""
    return WHITESPACE_RE.sub(" ", text.strip().lower())


def split_contrast_clauses(text: str) -> tuple[str, str]:
    """Split text at the last contrast pivot marker into (before, after).

    If no pivot is found, returns ("", text).
    """
    best_idx = -1
    best_len = 0
    for marker in PIVOT_MARKERS:
        idx = text.rfind(marker)
        if idx > 0 and idx >= best_idx:
            # Avoid splitting inside "不但" or "但愿".
            if marker == "但" and text[idx : idx + 2] in {"不但", "但愿"}:
                continue
            if idx > best_idx or len(marker) > best_len:
                best_idx = idx
                best_len = len(marker)

    if best_idx <= 0:
        return "", text
    return text[:best_idx].strip(), text[best_idx:].strip()


def _emit_char_ngrams(
    text: str,
    weight: float,
    config: FeatureConfig,
    counts: dict[str, float],
) -> None:
    if not text or weight <= 0.0:
        return
    source = (
        WHITESPACE_RE.sub(" ", ASCII_RUN_RE.sub(" ", text)).strip()
        if config.split_script_features
        else text
    )
    if not source:
        return
    # Pad with boundary spaces like sklearn's char_wb so word/sentence start
    # and end cues (e.g. " 哇", "啦！ ") are preserved naturally.
    padded = f" {source} "
    length = len(padded)
    for n in range(config.ngram_min, config.ngram_max + 1):
        if length < n:
            continue
        for i in range(length - n + 1):
            gram = padded[i : i + n]
            if gram.isspace():
                continue
            if config.split_script_features and gram.isascii():
                continue
            counts[gram] = counts.get(gram, 0.0) + weight


def _emit_ascii_words(
    text: str,
    weight: float,
    emit_bigrams_and_stems: bool,
    counts: dict[str, float],
) -> None:
    """Emit lowercase English/ASCII word unigrams, bigrams, and 4-char stems."""
    if not text or weight <= 0.0:
        return
    words: list[str] = []
    for match in ASCII_WORD_RE.finditer(text):
        word = match.group(0).strip("'")
        if len(word) >= 2:
            words.append(word)
            key = f"W:{word}"
            counts[key] = counts.get(key, 0.0) + weight
            if emit_bigrams_and_stems and len(word) >= 5:
                stem = f"P:{word[:4]}"
                counts[stem] = counts.get(stem, 0.0) + weight * 0.7

    if emit_bigrams_and_stems and len(words) >= 2:
        for i in range(len(words) - 1):
            bigram = f"B:{words[i]}_{words[i + 1]}"
            counts[bigram] = counts.get(bigram, 0.0) + weight * 0.85


def _add_cue(
    counts: dict[str, float], name: str, weight: float, mult: float = 1.0
) -> None:
    key = f"CUE:{name}"
    counts[key] = counts.get(key, 0.0) + weight * mult


def _emit_length_and_punct_cues(
    normalized: str,
    active_clause: str,
    cue_weight: float,
    counts: dict[str, float],
) -> None:
    if len(normalized) <= 6:
        _add_cue(counts, "VERY_SHORT", cue_weight, 0.9)
    elif len(normalized) <= 14:
        _add_cue(counts, "SHORT", cue_weight, 0.8)
    elif len(normalized) >= 42:
        _add_cue(counts, "LONG", cue_weight, 0.8)

    if active_clause.endswith(("?", "？")):
        _add_cue(counts, "ENDS_QUESTION", cue_weight, 1.15)
    if "?" in active_clause or "？" in active_clause:
        _add_cue(counts, "HAS_QUESTION", cue_weight, 0.9)
    if active_clause.endswith(("!", "！")):
        _add_cue(counts, "ENDS_EXCLAIM", cue_weight, 1.0)
    if active_clause.count("!") + active_clause.count("！") >= 2:
        _add_cue(counts, "MULTI_EXCLAIM", cue_weight, 1.1)


def _emit_semantic_and_tail_cues(
    normalized: str,
    active_clause: str,
    has_pivot: bool,
    cue_weight: float,
    counts: dict[str, float],
) -> None:
    if any(ch in active_clause for ch in ("✨", "🌟", "☆", "★", "⭐")):
        _add_cue(counts, "HAS_SPARKLE", cue_weight, 1.25)
    if any(ch in active_clause for ch in ("♪", "♫")):
        _add_cue(counts, "HAS_MUSIC", cue_weight, 0.9)
    if "~" in active_clause or "～" in active_clause:
        _add_cue(counts, "HAS_TILDE", cue_weight, 0.45)
    if "……" in active_clause or "..." in active_clause or "…" in active_clause:
        _add_cue(counts, "HAS_ELLIPSIS", cue_weight, 0.55)
    if has_pivot:
        _add_cue(counts, "CONTRAST_PIVOT", cue_weight, 0.9)

    # Check negated-worry patterns on the dominant post-pivot clause so a
    # pre-pivot reassurance ("本来没问题，但现在崩了") never masks a failure.
    if any(pat in active_clause for pat in NEGATED_WORRY_PATTERNS):
        _add_cue(counts, "NEGATED_WORRY", cue_weight, 1.55)
    if CODE_OR_IDENTIFIER_RE.search(normalized):
        _add_cue(counts, "HAS_TECH_TOKEN", cue_weight, 0.65)

    # Dialogue particles at sentence tail carry pragmatic emotion cues.
    tail = active_clause.rstrip("。！？!?~～… ")
    if tail.endswith(("啦", "呀", "耶", "咯", "哒")):
        _add_cue(counts, "TAIL_BRIGHT", cue_weight, 0.85)
    if tail.endswith(("呢", "嘛", "哦", "噢", "诶")):
        _add_cue(counts, "TAIL_SOFT", cue_weight, 0.75)
    if tail.endswith(("吗", "么", "吧")):
        _add_cue(counts, "TAIL_QUERY_OR_HEDGE", cue_weight, 0.75)


def _emit_cue_features(
    normalized: str,
    active_clause: str,
    has_pivot: bool,
    cue_weight: float,
    counts: dict[str, float],
) -> None:
    if cue_weight <= 0.0:
        return
    if not normalized:
        _add_cue(counts, "EMPTY", cue_weight)
        return
    _emit_length_and_punct_cues(normalized, active_clause, cue_weight, counts)
    _emit_semantic_and_tail_cues(
        normalized, active_clause, has_pivot, cue_weight, counts
    )


def extract_feature_weights(
    text: str,
    config: FeatureConfig = FeatureConfig(),
) -> dict[str, float]:
    """Extract raw weighted term frequencies for a single utterance.

    Returns a sparse dict `{feature_token: raw_tf_weight}`. Identical logic is
    used during training and standalone portable inference.
    """
    normalized = normalize_text(text)
    counts: dict[str, float] = {}
    if not normalized:
        return counts

    before, after = split_contrast_clauses(normalized)
    has_pivot = bool(before)
    active_clause = after if has_pivot else normalized

    if has_pivot:
        _emit_char_ngrams(before, config.pre_pivot_weight, config, counts)
        _emit_char_ngrams(after, config.post_pivot_weight, config, counts)
        if config.include_word_tokens:
            _emit_ascii_words(
                before,
                config.pre_pivot_weight,
                config.split_script_features,
                counts,
            )
            _emit_ascii_words(
                after,
                config.post_pivot_weight,
                config.split_script_features,
                counts,
            )
    else:
        _emit_char_ngrams(normalized, 1.0, config, counts)
        if config.include_word_tokens:
            _emit_ascii_words(
                normalized,
                1.0,
                config.split_script_features,
                counts,
            )

    _emit_cue_features(normalized, active_clause, has_pivot, config.cue_weight, counts)
    return counts


def vectorize_tfidf_l2(
    feature_weights: dict[str, float],
    vocab: dict[str, int],
    idf: list[float],
    *,
    sublinear_tf: bool = True,
) -> list[tuple[int, float]]:
    """Transform sparse raw feature weights into an L2-normalized TF-IDF vector.

    This is the exact 1:1 formula to replicate in Rust.
    """
    weighted: list[tuple[int, float]] = []
    norm_sq = 0.0
    for token, raw_tf in feature_weights.items():
        idx = vocab.get(token)
        if idx is None or raw_tf <= 0.0:
            continue
        tf = (1.0 + math.log(raw_tf)) if sublinear_tf else raw_tf
        val = tf * idf[idx]
        weighted.append((idx, val))
        norm_sq += val * val

    if norm_sq <= 0.0:
        return []
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return [(idx, val * inv_norm) for idx, val in weighted]


def split_sentences(text: str) -> list[str]:
    """Lightweight sentence splitter for multi-sentence desktop replies."""
    cleaned = text.strip()
    if not cleaned:
        return []
    parts = re.split(r"(?<=[。！？!?\n])\s*", cleaned)
    return [part.strip() for part in parts if part.strip()]
