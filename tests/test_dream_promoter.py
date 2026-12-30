"""Tests for legacy dream-promotion config tolerance and rollback script."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from nahida_bot.plugins.knowledge_base.config import parse_kb_config
from scripts import rollback_dream_promotions as rollback


def test_legacy_dream_promotion_config_is_tolerated() -> None:
    """V3 retired DreamPromoter; legacy config blocks must still parse cleanly."""
    config = parse_kb_config(
        {
            "dream_promotion": {
                "enabled": True,
                "min_confidence": 0.85,
                "daily_limit": 10,
                "kinds": ["fact"],
            }
        }
    )
    assert config.max_search_results == 5


def _seed_dreams_kb(main_db: Path, kb_dir: Path) -> None:
    kb_dir.mkdir(parents=True, exist_ok=True)
    kb = kb_dir / "dreams.db"
    con = sqlite3.connect(str(kb))
    con.executescript(
        """
        CREATE TABLE dreams_docs (doc_id TEXT PRIMARY KEY, title TEXT, content TEXT,
            status TEXT, metadata_json TEXT, created_at TEXT, updated_at TEXT,
            retrieval_text TEXT, path TEXT, source_id TEXT, chunk_index INTEGER,
            parent_id TEXT, root_id TEXT, node_type TEXT);
        CREATE TABLE dreams_doc_fts (doc_id TEXT, title_index TEXT, content_index TEXT);
        CREATE TABLE dreams_doc_embeddings (embedding_id TEXT PRIMARY KEY,
            doc_id TEXT, provider_id TEXT, model TEXT, dimensions INTEGER,
            content_hash TEXT, embedding_json TEXT, created_at TEXT);
        """
    )
    for index, (promoted, source) in enumerate(
        [(True, "m1"), (True, "m2"), (False, "wiki")]
    ):
        metadata = (
            {"dream_promotion": True, "promoted_from_item_id": source}
            if promoted
            else {"path": "manual.md"}
        )
        con.execute(
            "INSERT INTO dreams_docs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"doc{index}",
                "t",
                "c",
                "active",
                json.dumps(metadata),
                "2026",
                "2026",
                "",
                "",
                source,
                0,
                "",
                "",
                "passage",
            ),
        )
        con.execute(
            "INSERT INTO dreams_doc_embeddings VALUES (?,?, 'p','m',4,'h','[]','t')",
            (f"e{index}", f"doc{index}"),
        )
    con.commit()
    con.close()

    main = sqlite3.connect(str(main_db))
    main.executescript(
        """
        CREATE TABLE plugin_data (plugin_id TEXT, key TEXT, value_json TEXT,
            created_at TEXT, updated_at TEXT);
        """
    )
    main.execute(
        "INSERT INTO plugin_data VALUES ('knowledge_base', 'dream_promotions', ?, 't','t')",
        (json.dumps({"m1": {"status": "promoted"}, "m2": {"status": "promoted"}}),),
    )
    main.commit()
    main.close()


def test_rollback_removes_promoted_docs_and_ledger(tmp_path: Path) -> None:
    main_db = tmp_path / "main.db"
    kb_dir = tmp_path / "kb"
    _seed_dreams_kb(main_db, kb_dir)

    kb_con = sqlite3.connect(str(kb_dir / "dreams.db"))
    docs = rollback._find_docs(kb_con, "dreams")
    kb_con.close()
    assert [doc_id for doc_id, _ in docs] == ["doc0", "doc1"]

    import sys as _sys

    _sys.argv = [
        "rollback",
        "--db",
        str(main_db),
        "--kb-dir",
        str(kb_dir),
    ]
    rollback.main()

    kb_con = sqlite3.connect(str(kb_dir / "dreams.db"))
    remaining = kb_con.execute("SELECT COUNT(*) FROM dreams_docs").fetchone()[0]
    remaining_emb = kb_con.execute(
        "SELECT COUNT(*) FROM dreams_doc_embeddings"
    ).fetchone()[0]
    kb_con.close()
    assert remaining == 1
    assert remaining_emb == 1

    main_con = sqlite3.connect(str(main_db))
    ledger_rows = main_con.execute(
        "SELECT COUNT(*) FROM plugin_data WHERE key='dream_promotions'"
    ).fetchone()[0]
    main_con.close()
    assert ledger_rows == 0
