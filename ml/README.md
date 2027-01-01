# `ml/` — Offline Training & Evaluation Workspace

Isolated offline ML workspace for training, evaluating, and exporting compact local models for Nahida Desktop before porting inference to Rust/TypeScript.

## Modules

- [`expression_classifier/`](expression_classifier/) — Compact script-aware linear classifier predicting Live2D facial expressions (`neutral`, `happy`, `star`, `shy`, `wink`, `thinking`, `worried`) from assistant text.
  - **Features**: CJK char n-grams + ASCII word unigrams/bigrams/4-char stems + contrast-pivot clause weighting (`但是`/`不过`/`幸好`/`but`) + post-pivot structural cues (`CUE:*`) in a single L2-normalized sparse TF-IDF space.
  - **Calibration**: Out-of-fold temperature scaling fitted during 5-fold CV, plus per-class confidence thresholds and an OOV lexical guardrail so unknown tokens fall back safely to `neutral`.
  - **Runtime footprint**: Zero external NLP or neural runtime dependencies; exports a compact JSON weight artifact (`~360 KB`, 3,200 features) running in `~0.10 ms/sentence` in pure Python stdlib (1:1 blueprint for Rust `desktop/src-tauri`).
  - **Feedback loop**: Supports ingesting Desktop `motion-dataset.jsonl` preference corrections (`--feedback-jsonl`, honoring retractions) for iterative retraining.

## Quick Start

Run the commands below from the repository root. For personalized training, pass
`--feedback-jsonl <absolute-path>` to both training and evaluation using the same
snapshot. Evaluation verifies both partitions against the exported model. Retrain
older artifacts that lack this fingerprint before reporting held-out metrics.
Keep feedback and generated model files local because their vocabulary can contain
fragments of personal conversations.

```powershell
# Sync isolated environment under ml/.venv
uv sync --project ml

# Train, run 5-fold CV comparison + OOF temperature calibration, and export artifact
uv run --project ml --directory ml python -m expression_classifier.train

# Evaluate exported JSON artifact on held-out test split + unseen adversarial suite + latency
uv run --project ml --directory ml python -m expression_classifier.evaluate

# Try custom sentences interactively (including multi-sentence segmentation & spike cooldown)
uv run --project ml --directory ml python -m expression_classifier.evaluate --text "虽然刚才有点担心，但现在总算成功啦！"

# Run unit tests (sklearn <-> pure-Python numerical parity, JSON round-trip, zero-leakage)
uv run --project ml --directory ml pytest
```
