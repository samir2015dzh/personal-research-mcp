"""Blind-test harness: question set integrity, run -> sheet -> score, metrics."""

import csv
import json
import sqlite3
from pathlib import Path

import pytest

from app import blindtest
from tests.conftest import DATA, TEST_KEYS

QUESTIONS = DATA / "blindtest" / "questions.json"


def test_question_set_is_30_by_5x6():
    qs = blindtest.load_questions(QUESTIONS)
    assert len(qs) == 30
    for cat in blindtest.CATEGORIES:
        assert sum(1 for q in qs if q["category"] == cat) == 6
    assert all(len(q["query"]) <= 128 for q in qs)  # fits DeepSeek's limit with no syntax added
    assert all(q.get("time_range") in (None, "day", "week", "month", "year") for q in qs)


@pytest.fixture
def run_env(monkeypatch, settings):
    for k, v in TEST_KEYS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("DATABASE_PATH", str(settings.database_path))
    monkeypatch.setenv("MCP_CLIENT_TOKEN_SECRET", settings.token_secret)
    return settings


def test_dry_run_sends_nothing(run_env, upstream, tmp_path, capsys):
    code = blindtest.main(["run", "--questions", str(QUESTIONS), "--out", str(tmp_path), "--dry-run"], transport=upstream.transport)
    assert code == 0 and upstream.requests == []
    err = capsys.readouterr().err
    assert "bocha: 30 calls" in err and "1.080 CNY" in err and "tavily: 30 calls, up to 30 credit(s) billed, unpriced" in err


def test_missing_keys_refuse_to_run(monkeypatch, settings, tmp_path, upstream, capsys):
    monkeypatch.setenv("DATABASE_PATH", str(settings.database_path))
    code = blindtest.main(["run", "--questions", str(QUESTIONS), "--out", str(tmp_path)], transport=upstream.transport)
    assert code == 2 and upstream.requests == [] and "missing API keys" in capsys.readouterr().err


def test_run_sheet_score_end_to_end(run_env, upstream, tmp_path, capsys):
    out = tmp_path / "bt"
    code = blindtest.main(["run", "--questions", str(QUESTIONS), "--out", str(out), "--only", "E01", "C01"], transport=upstream.transport)
    assert code == 0
    run_path = Path(capsys.readouterr().out.strip())
    run = json.loads(run_path.read_text(encoding="utf-8"))
    assert [q["id"] for q in run["questions"]] == ["E01", "C01"]
    e01 = run["questions"][0]["responses"]
    assert set(e01) == {"tavily", "anysearch", "bocha", "deepseek"} and all(r["ok"] for r in e01.values())
    # every provider got the question unchanged, content requested where supported
    assert upstream.calls("tavily")[0]["include_raw_content"] == "markdown"
    assert upstream.calls("deepseek")[0]["need_content"] is True
    assert upstream.calls("deepseek")[1]["query"].startswith("个人所得税 专项附加扣除 最新标准 after:")
    assert len(upstream.calls("tavily")) == 2  # no cache between providers/questions
    # usage accounting applies to the harness too
    conn = sqlite3.connect(run_env.database_path)
    clients = {r[0] for r in conn.execute("SELECT DISTINCT client_id FROM usage_upstream")}
    conn.close()
    assert clients == {"blindtest"}

    assert blindtest.main(["sheet", "--run", str(run_path), "--seed", "7"]) == 0
    capsys.readouterr()
    base = run_path.with_suffix("")
    sheet_path = base.with_name(base.name + ".sheet.csv")
    key = json.loads(base.with_name(base.name + ".key.json").read_text(encoding="utf-8"))["labels"]
    with sheet_path.open(encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert rows and "provider" not in rows[0] and set(r["label"] for r in rows) <= {"A", "B", "C", "D"}
    assert sorted(key["E01"].values()) == ["anysearch", "bocha", "deepseek", "tavily"]

    # score refuses an unannotated sheet
    assert blindtest.main(["score", "--run", str(run_path), "--sheet", str(sheet_path)]) == 2
    capsys.readouterr()

    # annotate: python.org / gov.cn results relevant (2) and authoritative (2), the rest 0
    for r in rows:
        good = "python.org" in r["url"] or "gov.cn" in r["url"]
        r["relevance"] = "2" if good else "0"
        r["authority"] = "2" if good else "0"
        r["fresh"] = "1" if r["time_sensitive"] == "1" and good else ("0" if r["time_sensitive"] == "1" else "")
    with sheet_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=blindtest.SHEET_FIELDS)
        w.writeheader()
        w.writerows(rows)
    assert blindtest.main(["score", "--run", str(run_path), "--sheet", str(sheet_path)]) == 0
    md = capsys.readouterr().out
    report = json.loads(base.with_name(base.name + ".scores.json").read_text(encoding="utf-8"))
    o = report["overall"]
    # E01 pool: docs.python.org/3/library/asyncio-task.html (+ variants), peps.python.org, whatsnew page
    assert o["tavily"]["questions"] == 2 and o["tavily"]["error_rate"] == 0
    assert o["bocha"]["content_success"] is None  # Bocha has no content capability
    assert o["bocha"]["estimated_cost"] == {"CNY": 0.072}
    assert o["deepseek"]["estimated_cost"] == {"CNY": 0.01}
    assert 0 <= o["deepseek"]["recall_at_10"] <= 1 and o["tavily"]["precision_at_5"] > 0
    assert "## english_tech" in md and "| tavily |" in md


def test_score_metrics_by_hand():
    run = {"run_id": "t", "questions": [
        {"id": "Q1", "category": "general", "query": "q", "time_sensitive": True, "responses": {
            "p1": {"ok": True, "latency_ms": 100, "billed_units": 1, "estimated_cost": 0.01, "currency": "CNY",
                   "results": [{"rank": 1, "url": "https://a.com", "has_content": True},
                               {"rank": 2, "url": "https://b.com", "has_content": False}]},
            "p2": {"ok": False, "error": {"code": "TIMEOUT"}},
        }}]}
    key = {"Q1": {"A": "p1"}}
    sheet = [
        {"qid": "Q1", "label": "A", "rank": "1", "url": "https://a.com", "relevance": "2", "authority": "1", "fresh": "1"},
        {"qid": "Q1", "label": "A", "rank": "2", "url": "https://b.com", "relevance": "0", "authority": "0", "fresh": "0"},
    ]
    rep = blindtest.score(run, sheet, key)
    p1, p2 = rep["overall"]["p1"], rep["overall"]["p2"]
    assert p1["recall_at_10"] == 1.0 and p1["precision_at_5"] == 0.2 and p1["relevance_top5"] == 0.4
    assert p1["authority_top5"] == 0.5 and p1["freshness_top5"] == 0.5 and p1["content_success"] == 0.5
    assert p1["latency_ms_median"] == 100 and p1["estimated_cost"] == {"CNY": 0.01}
    assert p2["error_rate"] == 1.0 and p2["recall_at_10"] == 0.0 and p2["precision_at_5"] == 0.0
    with pytest.raises(ValueError):
        blindtest.score(run, [{**sheet[0], "relevance": "5"}], key)
