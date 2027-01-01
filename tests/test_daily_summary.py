"""Offline examples, arithmetic and isolation checks for the standalone CLI."""

import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import daily_summary as daily  # noqa: E402

DAY = date(2026, 12, 31)
EXAMPLE = ROOT / "examples" / "daily"


def command(*args):
    return subprocess.run(
        [sys.executable, "-B", "-S", str(ROOT / "daily_summary.py"), *map(str, args)],
        capture_output=True, text=True, timeout=10,
    )


def test_documented_example():
    result = command("--date", DAY, "--fixture-dir", EXAMPLE)
    assert result.returncode == 0 and result.stderr == ""
    assert json.loads(result.stdout) == {
        "local_date": "2026-12-31",
        "claude": {"messages": 1, "input_tokens": 5100, "output_tokens": 200},
        "codex": {"sessions": 1, "input_tokens": 1000, "output_tokens": 200},
        "total_tokens": 6500,
        # Claude $0.007575 plus Codex $0.004375, after the previous day's baseline.
        "estimated_api_value_usd": 0.01195,
        "actual_billed_usd": None,
        "unpriced_usage_records": 0,
        "invalid_rows_in_files": 0,
    }


def counter(inp, out):
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": inp, "output_tokens": out},
    }}}


def test_repeat_reset_bad_row_and_independent_sessions():
    context = {"type": "turn_context", "payload": {"model": "gpt-5.4"}}
    streams = [
        [(None, context), (date(2026, 12, 30), counter(100, 10)),
         (DAY, counter(120, 12)), (DAY, counter(120, 12)),
         (DAY, counter(-1, 0)), (DAY, counter(130, 13)), (DAY, counter(5, 1))],
        [(None, context), (DAY, counter(40, 4))],
    ]
    report = daily.summarize_day(DAY, streams)
    assert report["codex"] == {"sessions": 2, "input_tokens": 75, "output_tokens": 8}
    assert report["invalid_rows_in_files"] == 1
    assert report["estimated_api_value_usd"] == pytest.approx(0.0003075)
    assert daily.summarize_day(DAY, streams) == report


def test_unknown_rate_keeps_counts_and_suppresses_partial_estimate():
    context = {"type": "turn_context", "payload": {"model": "gpt-5.4"}}
    streams = [[(None, context), (DAY, counter(50, 5))], [(DAY, counter(20, 2))]]
    report = daily.summarize_day(DAY, streams)
    assert report["total_tokens"] == 77
    assert report["unpriced_usage_records"] == 1
    assert report["estimated_api_value_usd"] is None
    assert report["actual_billed_usd"] is None


def test_local_midnight_dedup_malformed_and_unknown_price(tmp_path):
    local = datetime(2026, 12, 31, 0, 1)
    row = {"type": "assistant", "timestamp": local.astimezone(timezone.utc).isoformat(),
           "message": {"id": "sample", "model": "fictional", "usage": {
               "input_tokens": 4, "output_tokens": 7}}}
    record = json.dumps(row).encode()
    (tmp_path / "one.jsonl").write_bytes(b'\xff\n{\n[]\n' + record + b'\n')
    (tmp_path / "two.jsonl").write_bytes(b'\n'.join([
        record, record.replace(b'"input_tokens": 4', b'"input_tokens": 1e999'),
        record.replace(b'"input_tokens": 4', b'"input_tokens": true'),
        json.dumps({**row, "timestamp": "impossible"}).encode(),
        json.dumps({**counter(10, 1), "timestamp": local.isoformat()}).encode(),
    ]))
    report = daily.summarize_day(DAY, daily.fixture_streams(str(tmp_path)))
    assert report["claude"]["messages"] == 1
    assert report["total_tokens"] == 22
    assert report["invalid_rows_in_files"] == 6
    assert report["unpriced_usage_records"] == 2
    assert report["estimated_api_value_usd"] is report["actual_billed_usd"] is None
    empty = daily.summarize_day(date(2027, 1, 1), daily.fixture_streams(str(tmp_path)))
    assert empty["total_tokens"] == empty["estimated_api_value_usd"] == 0
    assert empty["actual_billed_usd"] is None


def test_private_fields_and_non_fixture_files_excluded(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "fictional-identifier"
    folder.mkdir()
    target = folder / "fictional-identifier.jsonl"
    record = {"type": "assistant", "timestamp": "2026-12-31T12:00:00",
              "sessionId": "fictional-identifier", "actual_billed_usd": 999,
              "message": {"id": "fictional-identifier", "content": "private prompt",
                          "model": "confidential model",
                          "usage": {"input_tokens": 1, "output_tokens": 2}}}
    target.write_text(json.dumps(record), encoding="utf-8")
    (folder / "ignore.txt").write_text("ignored", encoding="utf-8")
    (folder / "nested").mkdir()
    (folder / "nested" / "other.jsonl").write_text("ignored", encoding="utf-8")
    opened = []
    original = Path.open

    def check_open(path, mode="r", *args, **kwargs):
        assert path == target and mode == "rb"
        opened.append(path)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", check_open)
    assert daily.main(["--date", str(DAY), "--fixture-dir", str(folder)]) == 0
    assert opened == [target]
    out, err = capsys.readouterr()
    assert err == ""
    for value in ("fictional-identifier", "private prompt", "confidential model", "999", "timestamp"):
        assert value not in out
    assert json.loads(out)["total_tokens"] == 3


def test_standalone_import_and_run_without_collector_profiles_or_services():
    code = """
import pathlib, sys, tempfile
def forbidden(*args, **kwargs):
    raise AssertionError("profile or cache lookup")
pathlib.Path.home = tempfile.gettempdir = forbidden
for name in ("widget", "tray", "widget_native", "probe_claude", "socket", "subprocess", "tkinter"):
    sys.modules[name] = None
import daily_summary
raise SystemExit(daily_summary.main(sys.argv[1:]))
"""
    result = subprocess.run([sys.executable, "-B", "-S", "-c", code,
                             "--date", str(DAY), "--fixture-dir", str(EXAMPLE)],
                            cwd=ROOT, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["total_tokens"] == 6500


def test_bad_args_and_empty_directory_fail_without_fallback_or_echo(tmp_path):
    folder = tmp_path / "fictional-identifier"
    folder.mkdir()
    for args in (["--date", DAY], ["--fixture-dir", EXAMPLE],
                 ["--date", "2026-02-29", "--fixture-dir", EXAMPLE],
                 ["--date", "20261231", "--fixture-dir", EXAMPLE],
                 ["--date", DAY, "--fixture-dir", ""],
                 ["--date", DAY, "--fixture-dir", folder],
                 ["--date", DAY, "--fixture-dir", folder / "missing"],
                 ["--date", DAY, "--fixture-dir", EXAMPLE, "fictional-identifier"]):
        result = command(*args)
        assert result.returncode == 2 and not result.stdout
        assert "fictional-identifier" not in result.stderr and "Traceback" not in result.stderr


def test_reject_linked_and_profile_inputs(tmp_path):
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}\n", encoding="utf-8")
    folder = tmp_path / "fixtures"
    folder.mkdir()
    os.link(outside, folder / "linked.jsonl")
    profile = tmp_path / ".codex" / "sessions"
    profile.mkdir(parents=True)
    (profile / "example.jsonl").write_text("{}\n", encoding="utf-8")
    for source in (folder, profile):
        with pytest.raises(ValueError):
            list(daily.fixture_streams(str(source)))


def test_reject_remote_and_traversal_before_filesystem_access(monkeypatch):
    def forbidden(*args):
        pytest.fail("unexpected filesystem access")

    monkeypatch.setattr(Path, "lstat", forbidden)
    for path in ("//fictional.invalid/share", "examples/../daily", ".claude/projects"):
        with pytest.raises(ValueError):
            list(daily.fixture_streams(path))


def test_read_failure_returns_no_partial_output(tmp_path, monkeypatch, capsys):
    (tmp_path / "a.jsonl").write_bytes((EXAMPLE / "claude.jsonl").read_bytes())
    (tmp_path / "b.jsonl").write_bytes(b"")
    original = Path.open

    def fail_second(path, *args, **kwargs):
        if path.name == "b.jsonl":
            raise OSError("fictional-identifier")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_second)
    with pytest.raises(SystemExit) as exc:
        daily.main(["--date", str(DAY), "--fixture-dir", str(tmp_path)])
    out, err = capsys.readouterr()
    assert exc.value.code == 2 and not out
    assert "fictional-identifier" not in err and str(tmp_path) not in err
