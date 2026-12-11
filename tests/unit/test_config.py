from pathlib import Path

import pytest

from app.config import DEFAULT_ALLOWED_HOSTS, ConfigError, load_settings


def test_defaults():
    s = load_settings({})
    assert s.host == "127.0.0.1"
    assert s.port == 8000
    assert s.mcp_path == "/mcp"
    assert s.database_path == Path("data/search.db")
    assert s.allowed_hosts == DEFAULT_ALLOWED_HOSTS
    assert s.log_dir is None


def test_database_path_follows_data_dir():
    s = load_settings({"DATA_DIR": "/srv/prm"})
    assert s.database_path == Path("/srv/prm/search.db")
    s = load_settings({"DATA_DIR": "/srv/prm", "DATABASE_PATH": "/x/y.db"})
    assert s.database_path == Path("/x/y.db")


def test_allowed_hosts_csv():
    s = load_settings({"MCP_ALLOWED_HOSTS": " mcp.example.com , 127.0.0.1:* ,"})
    assert s.allowed_hosts == ("mcp.example.com", "127.0.0.1:*")


def test_secret_required_for_serving():
    with pytest.raises(ConfigError):
        load_settings({}).validate_for_serving()
    with pytest.raises(ConfigError):
        load_settings({"MCP_CLIENT_TOKEN_SECRET": "short"}).validate_for_serving()
    load_settings({"MCP_CLIENT_TOKEN_SECRET": "x" * 32}).validate_for_serving()


def test_secret_not_in_repr():
    s = load_settings({"MCP_CLIENT_TOKEN_SECRET": "s3cr3t-" * 6})
    assert "s3cr3t" not in repr(s)


def test_bad_port():
    with pytest.raises(ConfigError):
        load_settings({"MCP_PORT": "eighty"})


# ---- search config (M2) ---------------------------------------------------------

import tomllib  # noqa: E402

from app.search.config import (  # noqa: E402
    DEFAULT_CONFIG_PATH,
    load_search_config,
    parse_search_config,
)


def _raw():
    return tomllib.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


def test_default_search_config_matches_rulings():
    cfg = load_search_config({})
    assert {n: (r.primary, r.fallback) for n, r in cfg.routes.items()} == {
        "general": ("tavily", "anysearch"), "english": ("tavily", "anysearch"), "tech_docs": ("tavily", "anysearch"),
        "simple": ("tavily", "anysearch"), "chinese": ("bocha", "anysearch"),
        "academic": ("anysearch", "tavily"), "medical": ("anysearch", "tavily"),
    }
    tv = cfg.providers["tavily"]
    assert [(b.metric, b.window, b.limit) for b in tv.budgets] == [
        ("requests", "rolling", 170), ("requests", "hour", 285), ("units", "day", 665), ("units", "month", 4750)]
    assert tv.billing.unit == "credit" and tv.billing.price_per_unit is None
    assert cfg.providers["bocha"].max_qps == 4 and cfg.providers["anysearch"].max_qps == 9
    assert cfg.providers["anysearch"].budgets[0].limit == 950
    assert cfg.providers["deepseek"].billing.price_per_unit == 0.005
    assert all(not p.settings.api_key for p in cfg.providers.values())
    assert cfg.cascade.enabled and cfg.cascade.order == ("tavily", "anysearch", "bocha")
    assert cfg.cascade.last_resort == "deepseek"


def test_last_resort_may_not_be_routed():
    raw = _raw()
    raw["routes"]["simple"] = {"primary": "deepseek", "fallback": "tavily"}
    with pytest.raises(ConfigError, match="last-resort"):
        parse_search_config(raw, {})
    raw = _raw()
    raw["routes"]["general"]["fallback"] = "deepseek"
    with pytest.raises(ConfigError, match="last-resort"):
        parse_search_config(raw, {})


@pytest.mark.parametrize(
    "cascade",
    [{"order": ["tavily", "google"]}, {"order": ["tavily", "tavily"]},
     {"order": ["tavily", "deepseek"]}, {"last_resort": "google"}, {"enabled": "yes"}],
)
def test_cascade_validation(cascade):
    raw = _raw()
    raw["search"]["cascade"].update(cascade)
    with pytest.raises(ConfigError):
        parse_search_config(raw, {})


def test_search_config_env_overrides():
    cfg = load_search_config({"TAVILY_API_KEY": " k ", "TAVILY_BASE_URL": "https://tavily.gw.example", "SEARCH_TIMEOUT": "7"})
    assert cfg.providers["tavily"].settings.api_key == "k"
    assert cfg.providers["tavily"].settings.base_url == "https://tavily.gw.example"
    assert cfg.timeout_seconds == 7 and cfg.providers["bocha"].settings.timeout_seconds == 7
    assert "k" not in repr(cfg.providers["tavily"].settings)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["routes"]["general"].update(primary="google"),
        lambda r: r["routes"]["general"].update(fallback="tavily"),
        lambda r: r["routes"].pop("chinese"),
        lambda r: r["routes"].update(extra={"primary": "tavily"}),
        lambda r: r["providers"]["tavily"]["budgets"].append({"metric": "credits", "window": "day", "limit": 1}),
        lambda r: r["providers"]["tavily"]["budgets"].append({"metric": "units", "window": "rolling", "limit": 1}),
        lambda r: r["providers"]["tavily"]["budgets"].append({"metric": "units", "window": "day"}),
        lambda r: r["providers"]["bocha"].update(max_qps=-1),
        lambda r: r["providers"]["bocha"].update(base_url="ftp://x"),
        lambda r: r["search"].update(default_max_results=99),
    ],
)
def test_search_config_rejects_bad_values(mutate):
    raw = _raw()
    mutate(raw)
    with pytest.raises(ConfigError):
        parse_search_config(raw, {})


def test_search_config_path_errors(tmp_path):
    with pytest.raises(ConfigError):
        load_search_config({"SEARCH_CONFIG_PATH": str(tmp_path / "missing.toml")})
    bad = tmp_path / "bad.toml"
    bad.write_text("not = [valid", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_search_config({"SEARCH_CONFIG_PATH": str(bad)})


def test_quota_offset_setting():
    assert load_settings({"QUOTA_UTC_OFFSET_HOURS": "8"}).quota_utc_offset_hours == 8
    with pytest.raises(ConfigError):
        load_settings({"QUOTA_UTC_OFFSET_HOURS": "abc"})
