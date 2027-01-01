"""Isolated file summaries. All logs and databases are fictional test inputs."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import widget
from test_usage_polling import (
    claude_usage_line,
    codex_token_line,
    fresh_reference_view,
    make_fixture_tree,
    normalize_view,
)

NOW = datetime(2026, 12, 31, 17, 30, tzinfo=timezone.utc)


@pytest.fixture
def sample(tmp_path):
    files = make_fixture_tree(tmp_path / "project #1", NOW)
    files["db"] = tmp_path / "state #1" / "usage.sqlite3"
    return files


def collector(files, path=None):
    return widget.UsageCollector(
        files["claude_dir"],
        files["codex_dir"],
        path or files["db"],
        files["rl_cache"],
    )


def check(c, files):
    assert normalize_view(c.collect(NOW)) == fresh_reference_view(files, NOW)
    return c.last_stats


def rows(files):
    with closing(sqlite3.connect(files["db"])) as db:
        return dict(db.execute("SELECT path, payload FROM summaries"))


def append(file, text):
    with file.open("a", encoding="utf-8") as stream:
        stream.write(text + "\n")


def test_incremental_rows_and_idle_restart(sample):
    c = collector(sample)
    initial = check(c, sample)
    before = rows(sample)
    assert initial["cache_rows_written"] == len(before) == 4
    assert initial["cache_payload_bytes"] == sum(map(len, before.values()))
    append(sample["f_c1"], claude_usage_line(NOW, "active-file"))
    update = check(c, sample)
    saved = rows(sample)
    assert update["cache_rows_written"] == 1
    assert [path for path in saved if before[path] != saved[path]] == [str(sample["f_c1"])]
    assert update["cache_payload_bytes"] == len(saved[str(sample["f_c1"])])
    warm = collector(sample)
    loaded = check(warm, sample)
    assert loaded["cache_loaded"] and not loaded["cache_saved"]
    assert loaded["bytes_read"] == loaded["cache_payload_bytes"] == 0
    with closing(sqlite3.connect(sample["db"])) as db:
        db.execute("BEGIN EXCLUSIVE")
        # Idle refreshes must not even open the busy database.
        assert check(warm, sample)["cache_rows_written"] == 0


def test_delete_rewrite_and_environment_change(sample, monkeypatch):
    c = collector(sample)
    check(c, sample)
    sample["f_x2"].unlink()
    removed = check(c, sample)
    assert removed["cache_rows_removed"] == 1 and removed["cache_rows_written"] == 0
    assert str(sample["f_x2"]) not in rows(sample)
    sample["f_c2"].write_text(claude_usage_line(NOW, "replaced") + "\n", encoding="utf-8")
    assert check(c, sample)["cache_rows_written"] == 1
    monkeypatch.setitem(widget.CLAUDE_PRICES["sonnet"], "in", 7.25)
    assert check(c, sample)["cache_rows_written"] == 3
    assert check(collector(sample), sample)["cache_loaded"]
    monkeypatch.setattr(widget, "_tz_signature", lambda _: "simulated-timezone-change")
    assert check(collector(sample), sample)["cache_rows_written"] == 3


def test_different_root_cannot_reuse_or_mix_summaries(sample, tmp_path):
    check(collector(sample), sample)
    second = make_fixture_tree(tmp_path / "second", NOW)
    second["db"] = sample["db"]
    state = check(collector(second), second)
    assert not state["cache_loaded"]
    assert all(str(tmp_path / "second") in name for name in rows(second))
    assert check(collector(sample), sample)["files_full_rescanned"] == 4


def test_other_collectors_changes_survive_partial_polls(sample):
    first = collector(sample)
    second = collector(sample)
    check(first, sample)
    check(second, sample)
    append(sample["f_c2"], claude_usage_line(NOW, "parallel-append"))
    first.scan_claude(NOW)
    assert first.last_stats["cache_rows_written"] == 1
    append(sample["f_x1"], codex_token_line(NOW, 100000, 8000))
    second.scan_codex(NOW)
    assert second.last_stats["cache_rows_written"] == 1
    assert check(collector(sample), sample)["bytes_read"] == 0


def test_busy_cache_is_retried_without_rereading_logs(sample):
    c = collector(sample)
    check(c, sample)
    original = rows(sample)
    append(sample["f_c1"], claude_usage_line(NOW, "new-message"))
    with closing(sqlite3.connect(sample["db"])) as db:
        db.execute("BEGIN IMMEDIATE")
        assert not check(c, sample)["cache_saved"]
    assert rows(sample) == original
    retried = check(c, sample)
    assert retried["bytes_read"] == 0 and retried["cache_rows_written"] == 1
    assert check(collector(sample), sample)["bytes_read"] == 0


def test_transaction_is_rolled_back_on_serializer_failure(sample, monkeypatch):
    c = collector(sample)
    check(c, sample)
    original = rows(sample)
    append(sample["f_c1"], claude_usage_line(NOW, "should-rollback"))
    append(sample["f_x1"], codex_token_line(NOW, 100000, 8000))

    def broken(_state):
        raise ValueError("simulated failure after the first row")

    with monkeypatch.context() as patched:
        patched.setattr(widget, "_serialize_codex_state", broken)
        assert not check(c, sample)["cache_saved"]
    assert rows(sample) == original
    assert check(c, sample)["cache_rows_written"] == 2


@pytest.mark.parametrize("invalid", ["{", "{}", "null"])
def test_bad_summary_reloads_every_file(sample, invalid):
    check(collector(sample), sample)
    with closing(sqlite3.connect(sample["db"])) as db, db:
        db.execute("UPDATE summaries SET payload=? WHERE path=?", (invalid, str(sample["f_x2"])))
    stats = check(collector(sample), sample)
    assert not stats["cache_loaded"] and stats["cache_rows_written"] == 4
    assert check(collector(sample), sample)["bytes_read"] == 0


def test_foreign_database_and_unreadable_file_are_never_replaced(sample):
    file = sample["db"]
    file.parent.mkdir()
    with closing(sqlite3.connect(file)) as other, other:
        other.execute("CREATE TABLE my_table (label TEXT)")
        other.execute("INSERT INTO my_table VALUES ('example')")
    for _ in range(2):
        before = file.read_bytes()
        assert not check(collector(sample), sample)["cache_saved"]
        assert file.read_bytes() == before
        file.write_bytes(b"invalid sqlite file")


def test_legacy_json_stays_json_and_cache_does_not_keep_prompt_text(sample):
    append(sample["f_c2"], claude_usage_line(NOW, "fixture").replace("hello", "DO-NOT-SAVE-BODY"))
    legacy = sample["cache_file"]
    check(collector(sample, legacy), sample)
    contents = json.loads(legacy.read_text(encoding="utf-8"))
    assert len(contents["claude_files"]) == 2
    original = legacy.read_bytes()
    check(collector(sample), sample)
    assert legacy.read_bytes() == original
    assert b"DO-NOT-SAVE-BODY" not in sample["db"].read_bytes()
    assert all("DO-NOT-SAVE-BODY" not in payload for payload in rows(sample).values())


def test_removed_file_is_recreated_on_next_change(sample):
    c = collector(sample)
    check(c, sample)
    sample["db"].unlink()
    assert not check(c, sample)["cache_saved"]
    assert not sample["db"].exists()
    append(sample["f_x1"], codex_token_line(NOW, 180000, 10000))
    assert check(c, sample)["cache_rows_written"] == 4
    assert check(collector(sample), sample)["bytes_read"] == 0


def test_repair_broken_metadata_but_respect_unknown_formats(sample):
    check(collector(sample), sample)
    with closing(sqlite3.connect(sample["db"])) as db, db:
        db.execute("UPDATE metadata SET value='{'")
    assert check(collector(sample), sample)["cache_rows_written"] == 4
    assert check(collector(sample), sample)["bytes_read"] == 0
    with closing(sqlite3.connect(sample["db"])) as db, db:
        db.execute("PRAGMA user_version=500")
    unknown = sample["db"].read_bytes()
    assert not check(collector(sample), sample)["cache_saved"]
    assert sample["db"].read_bytes() == unknown


def test_stale_row_after_interleaved_writes_is_reconciled(sample):
    c = collector(sample)
    check(c, sample)
    first = rows(sample)
    changed = str(sample["f_c2"])
    append(sample["f_c2"], claude_usage_line(NOW, "newer"))
    check(c, sample)
    with closing(sqlite3.connect(sample["db"])) as db, db:
        db.execute("UPDATE summaries SET payload=? WHERE path=?", (first[changed], changed))
    stats = check(collector(sample), sample)
    assert stats["cache_loaded"] and stats["cache_rows_written"] == 1
    assert stats["files_incremental"] == 1 and stats["files_skipped_idle"] == 3
    assert check(collector(sample), sample)["bytes_read"] == 0
