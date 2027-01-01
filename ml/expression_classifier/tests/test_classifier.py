"""Unit tests for the offline expression classifier and portable inference."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

from expression_classifier.dataset import (
    DEFAULT_ADVERSARIAL_EVAL,
    DEFAULT_SEED_CORPUS,
    load_desktop_feedback_samples,
    load_jsonl_samples,
    split_fingerprint,
)
from expression_classifier.evaluate import main as evaluate
from expression_classifier.features import (
    extract_feature_weights,
    split_contrast_clauses,
    split_sentences,
)
from expression_classifier.model import PortableExpressionClassifier
from expression_classifier.taxonomy import EXPRESSION_LABELS
from expression_classifier.train import (
    CANDIDATES,
    fit_portable_model,
    load_split,
    samples_to_csr,
)


def test_contrast_clause_splitting_weights_tail_higher() -> None:
    before, after = split_contrast_clauses("虽然刚才有点担心，但现在总算成功啦！")
    assert "担心" in before
    assert "成功" in after

    feats = extract_feature_weights("虽然刚才有点担心，但现在总算成功啦！")
    assert feats["成"] > feats["担"]
    assert "CUE:CONTRAST_PIVOT" in feats


def test_negated_worry_cue_respects_contrast_pivot() -> None:
    # Reassurance after pivot -> cue fires
    reassured = extract_feature_weights("虽然刚才报错了，但现在完全正常，别担心！")
    assert "CUE:NEGATED_WORRY" in reassured

    # Reassurance BEFORE a negative pivot -> cue must NOT mask the failure
    regressed = extract_feature_weights("本来一切正常，但是现在突然崩溃了！")
    assert "CUE:NEGATED_WORRY" not in regressed


def test_ascii_word_tokens_extracted_for_bilingual_inputs() -> None:
    feats = extract_feature_weights("Don't worry, pytest passed!")
    assert "W:worry" in feats
    assert "W:pytest" in feats
    assert "W:passed" in feats
    assert "B:pytest_passed" in feats
    assert "P:worr" in feats
    assert "CUE:NEGATED_WORRY" in feats
    # Script-split mode avoids noisy pure-ASCII char n-grams like "ed" or "o".
    assert "ed" not in feats
    assert "o" not in feats


def test_portable_inference_matches_sklearn_probabilities() -> None:
    samples = load_jsonl_samples(DEFAULT_SEED_CORPUS)
    candidate = CANDIDATES[2]
    portable, clf = fit_portable_model(
        samples, candidate, temperature=1.0, prune_top_k=None
    )

    probe_texts = [
        "太好了，全部测试一次性通过了！",
        "函数名是 handle_error，返回 0 表示正常退出。",
        "别担心，这个问题已经顺利解决啦。",
        "让我想一想，为什么这一步没有触发呢？",
        "抱歉，刚才连接断开导致发送失败了。",
        "别这样夸我啦，我会脸红的…",
        "嘿嘿，这可是我们之间的小秘密哦～",
        "Oh no, the WebSocket timed out with HTTP 504.",
    ]
    probe_samples = [
        type(samples[0])(text=text, label="neutral") for text in probe_texts
    ]
    x_probe = samples_to_csr(
        probe_samples,
        candidate.feature_config,
        portable.vocab,
        portable.idf,
    )
    sk_probs = clf.predict_proba(x_probe)

    for row_idx, text in enumerate(probe_texts):
        port_probs = portable.predict_proba(text)
        for cls_idx, label in enumerate(EXPRESSION_LABELS):
            assert math.isclose(
                port_probs[label],
                float(sk_probs[row_idx, cls_idx]),
                abs_tol=1e-6,
            )


def test_temperature_scaling_sharpens_without_changing_ranking() -> None:
    samples = load_jsonl_samples(DEFAULT_SEED_CORPUS)
    candidate = CANDIDATES[2]
    uncal, _ = fit_portable_model(samples, candidate, temperature=1.0)
    sharp, _ = fit_portable_model(samples, candidate, temperature=0.5)

    p_uncal = uncal.predict(
        "太好了，所有测试一次性全部通过了！", apply_neutral_fallback=False
    )
    p_sharp = sharp.predict(
        "太好了，所有测试一次性全部通过了！", apply_neutral_fallback=False
    )
    assert p_uncal.raw_label == p_sharp.raw_label
    assert p_sharp.confidence > p_uncal.confidence


def test_artifact_json_roundtrip_preserves_predictions(tmp_path: Path) -> None:
    samples = load_jsonl_samples(DEFAULT_SEED_CORPUS)
    portable, _ = fit_portable_model(
        samples, CANDIDATES[2], temperature=0.55, prune_top_k=2400
    )
    out = tmp_path / "model.json"
    size_bytes = portable.save(out)
    assert size_bytes < 512 * 1024  # Compact enough to embed in desktop app

    reloaded = PortableExpressionClassifier.load(out)
    assert math.isclose(reloaded.temperature, 0.55, abs_tol=1e-4)
    for text in [
        "虽然刚才有点担心，但现在总算成功啦！",
        "让我想一想，这里是不是缓存的问题？",
        "函数名是 handle_error，返回 0 表示正常。",
        "Don't worry, everything is working fine now.",
    ]:
        p1 = portable.predict(text)
        p2 = reloaded.predict(text)
        assert p1.label == p2.label
        assert math.isclose(p1.confidence, p2.confidence, abs_tol=1e-3)


def test_evaluation_requires_the_original_feedback_split(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    feedback = tmp_path / "feedback.jsonl"
    feedback.write_text(
        '{"type":"motion_preference","preferenceId":"p1","assistantText":"单独的测试纠正样本",'
        '"correction":{"emotion":"happy"}}',
        encoding="utf-8",
    )
    train, test = load_split(DEFAULT_SEED_CORPUS, feedback, 0.2, 42)
    assert sum(s.source == "feedback" for s in train + test) == 1
    portable, _ = fit_portable_model(
        train,
        CANDIDATES[2],
        temperature=1.0,
        prune_top_k=None,
        metadata={"split_fingerprint": split_fingerprint(train, test)},
    )
    out = tmp_path / "model.json"
    portable.save(out)
    args = ["evaluate", "--model", str(out), "--adversarial", str(tmp_path / "absent")]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit, match="2"):
        evaluate()
    assert "Cannot reproduce training split" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", [*args, "--feedback-jsonl", str(feedback)])
    evaluate()
    assert "Held-out Stratified Test Split" in capsys.readouterr().out


def test_desktop_feedback_loader_respects_retractions(tmp_path: Path) -> None:
    jsonl = tmp_path / "motion-dataset.jsonl"
    jsonl.write_text(
        "\n".join(
            [
                '{"type":"motion_preference","preferenceId":"p1","assistantText":"别担心，已经修好啦","correction":{"emotion":"happy"}}',
                '{"type":"motion_preference","preferenceId":"p2","assistantText":"误标注样本","correction":{"emotion":"worried"}}',
                '{"type":"motion_preference_retraction","retractsPreferenceId":"p2"}',
            ]
        ),
        encoding="utf-8",
    )
    loaded = load_desktop_feedback_samples(jsonl)
    assert len(loaded) == 1
    assert loaded[0].text == "别担心，已经修好啦"
    assert loaded[0].label == "happy"


def test_oov_short_utterance_falls_back_to_neutral() -> None:
    samples = load_jsonl_samples(DEFAULT_SEED_CORPUS)
    portable, _ = fit_portable_model(samples, CANDIDATES[3], temperature=0.5)
    pred = portable.predict("Qwertyuiop.")
    assert pred.label == "neutral"
    assert pred.fell_back_to_neutral or pred.raw_label == "neutral"


def test_sentence_splitter_and_adversarial_corpus_integrity() -> None:
    segs = split_sentences("虽然刚才有点担心。但现在总算通过啦！休息一下吧？")
    assert len(segs) == 3

    seed = load_jsonl_samples(DEFAULT_SEED_CORPUS)
    adv = load_jsonl_samples(DEFAULT_ADVERSARIAL_EVAL)
    seed_texts = {" ".join(s.text.strip().lower().split()) for s in seed}
    adv_texts = {" ".join(s.text.strip().lower().split()) for s in adv}
    # Strictly zero leakage between seed corpus and adversarial benchmark!
    assert seed_texts.isdisjoint(adv_texts)
    assert len(adv) >= 100
