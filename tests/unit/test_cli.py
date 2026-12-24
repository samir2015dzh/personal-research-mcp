import json

import pytest

from app import cli


@pytest.fixture
def env(monkeypatch, settings):
    monkeypatch.setenv("MCP_CLIENT_TOKEN_SECRET", settings.token_secret)
    monkeypatch.setenv("DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DATABASE_PATH", str(settings.database_path))
    return settings


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_client_lifecycle(env, capsys):
    code, out, err = run(capsys, "client", "add", "test-client", "--owner", "测试员", "--device", "test device", "--daily-quota", "200")
    assert code == 0 and out.strip().startswith("prm_") and "shown once" in err
    token = out.strip()
    run(capsys, "client", "add", "cc", "--owner", "测试员", "--device", "Claude Code")
    run(capsys, "client", "add", "bob", "--owner", "Bob", "--device", "codex")
    code, out, _ = run(capsys, "client", "list", "--owner", "测试员")
    assert code == 0 and "test device" in out and "bob" not in out and token not in out
    code, out, _ = run(capsys, "client", "set", "cc", "--monthly-quota", "500", "--daily-quota", "none")
    assert "monthly_quota=500" in out and "daily_quota=-" in out
    code, out, _ = run(capsys, "client", "revoke", "--owner", "测试员")
    assert code == 0 and "revoked 2 token(s)" in out
    code, out, _ = run(capsys, "client", "list")
    assert out.count("revoked") >= 2


def test_add_requires_owner_and_device(env, capsys):
    with pytest.raises(SystemExit):
        cli.main(["client", "add", "x", "--owner", "a"])
    code, _, err = run(capsys, "client", "add", "x", "--owner", "  ", "--device", "d")
    assert code == 2 and "owner_name is required" in err


def test_usage_reports(env, capsys):
    run(capsys, "client", "add", "desk", "--owner", "测试员", "--device", "Desktop")
    code, out, _ = run(capsys, "usage", "summary", "--json")
    assert code == 0 and json.loads(out) == []
    code, out, _ = run(capsys, "usage", "summary", "--by", "client", "--period", "month", "--since", "2026-11-01")
    assert code == 0 and "periods in UTC" in out
    code, out, _ = run(capsys, "usage", "budget")
    assert "tavily" in out and "665 units / day" in out
    assert "github-search" in out and "9 requests / rolling 60s" in out and "4500 requests / rolling 3600s" in out
    code, out, _ = run(capsys, "usage", "recent")
    assert code == 0


def test_providers_status_shows_missing_keys(env, capsys):
    code, out, _ = run(capsys, "providers", "status")
    assert code == 0 and "MISSING" in out and "academic.paper" in out
    assert "github: NOT CONFIGURED (GITHUB_TOKEN missing)" in out


def test_providers_status_github_configured(env, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_TESTONLY_x")
    code, out, _ = run(capsys, "providers", "status")
    assert "github: configured (GITHUB_TOKEN set)" in out and "github_pat_TESTONLY_x" not in out


def test_client_github_repos_grants(env, capsys):
    code, out, err = run(capsys, "client", "add", "desk", "--owner", "测试员", "--device", "Desktop", "--github-repos", "all")
    assert code == 0
    run(capsys, "client", "add", "guest", "--owner", "访客", "--device", "phone")
    code, out, _ = run(capsys, "client", "list")
    assert "all" in out and "public only" in out
    code, out, _ = run(capsys, "client", "set", "guest", "--github-repos", "Octo-Org/Hello, me/*")
    assert code == 0 and "github_private=octo-org/hello,me/*" in out
    code, out, _ = run(capsys, "client", "set", "guest", "--github-repos", "none")
    assert "github_private=public only" in out
    code, _, err = run(capsys, "client", "set", "guest", "--github-repos", "not a repo")
    assert code == 2 and "owner/repo" in err


def test_anysearch_catalog_without_key_fails_cleanly(env, capsys):
    code, _, err = run(capsys, "providers", "anysearch-catalog", "academic")
    assert code == 1 and "NOT_CONFIGURED" in err
