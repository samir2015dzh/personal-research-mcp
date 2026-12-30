"""Operator CLI: client tokens (person x device), quotas, usage reports, providers.

    python -m app.cli init-db
    python -m app.cli client add <client_id> --owner NAME --device LABEL
                                 [--daily-quota N] [--monthly-quota N] [--note TEXT]
                                 [--github-repos none|all|owner/repo,owner/*]
    python -m app.cli client list [--owner NAME]
    python -m app.cli client set <client_id> [--owner NAME] [--device LABEL]
                                 [--daily-quota N|none] [--monthly-quota N|none]
                                 [--github-repos none|all|owner/repo,owner/*]
    python -m app.cli client revoke <client_id>
    python -m app.cli client revoke --owner NAME          # every token of that person
    python -m app.cli usage summary [--by owner|client] [--period day|month]
                                 [--since YYYY-MM-DD] [--until YYYY-MM-DD]
                                 [--owner NAME] [--client ID] [--json]
    python -m app.cli usage recent [--owner NAME | --client ID] [--limit N]
    python -m app.cli usage budget                         # provider budgets used so far
    python -m app.cli providers status
    python -m app.cli providers anysearch-catalog DOMAIN [DOMAIN ...]
    python -m app.cli admin hash-password                  # prompt twice; print ADMIN_PASSWORD_HASH line
    python -m app.cli admin gen-secrets-key                # print a new MCP_SECRETS_KEY line

Tokens are printed once, on stdout, by `client add`; nothing else prints them.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import unicodedata
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import anyio

from app.config import ConfigError, load_settings
from app.providers.base import ProviderError
from app.services.clients import UNCHANGED, ClientError
from app.services.container import AppServices, build_services
from app.services.database import Database


def _services() -> AppServices:
    settings = load_settings()
    settings.validate_for_serving()
    return build_services(settings)


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [_width(h) for h in headers]
    for row in rows:
        widths = [max(w, _width(c)) for w, c in zip(widths, row, strict=True)]
    def line(cells: list[str]) -> str:
        return "  ".join(c + " " * (w - _width(c)) for c, w in zip(cells, widths, strict=True)).rstrip()
    return "\n".join([line(headers), line(["-" * w for w in widths]), *(line(r) for r in rows)])


GITHUB_REPOS_HELP = (
    "private GitHub repositories this token may read through the server's GITHUB_TOKEN: "
    "'none' (default: public repositories only), 'all', or a comma list of owner/repo and owner/*"
)


def _quota_arg(text: str) -> int | None:
    if text.strip().lower() in ("none", "null", "unlimited", "-"):
        return None
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("quota must be a non-negative integer or 'none'") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("quota must be a non-negative integer or 'none'")
    return value


def _date_arg(text: str) -> str:
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("dates are YYYY-MM-DD") from exc
    return text


def _local_midnight(day: str, offset_hours: float) -> datetime:
    tz = timezone(timedelta(hours=offset_hours))
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz).astimezone(UTC)


def _fmt_q(value: int | None) -> str:
    return "-" if value is None else str(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="create the database and apply migrations")

    client = sub.add_parser("client", help="manage client tokens (one token per person x device)")
    cs = client.add_subparsers(dest="action", required=True)
    add = cs.add_parser("add", help="issue a token and print it once")
    add.add_argument("client_id")
    add.add_argument("--owner", required=True, help="the person using the token, e.g. alice")
    add.add_argument("--device", required=True, help="device / client app, e.g. 'laptop desktop app'")
    add.add_argument("--daily-quota", type=_quota_arg, default=None, help="calls per day (default unlimited)")
    add.add_argument("--monthly-quota", type=_quota_arg, default=None, help="calls per month (default unlimited)")
    add.add_argument("--github-repos", default=None, help=GITHUB_REPOS_HELP)
    add.add_argument("--note")
    lst = cs.add_parser("list", help="list tokens (never shows the tokens themselves)")
    lst.add_argument("--owner")
    st = cs.add_parser("set", help="change owner, device label or quotas of a token")
    st.add_argument("client_id")
    st.add_argument("--owner")
    st.add_argument("--device")
    st.add_argument("--daily-quota", type=_quota_arg, default=UNCHANGED)
    st.add_argument("--monthly-quota", type=_quota_arg, default=UNCHANGED)
    st.add_argument("--github-repos", default=UNCHANGED, help=GITHUB_REPOS_HELP)
    rv = cs.add_parser("revoke", help="revoke one token, or every token of one person")
    target = rv.add_mutually_exclusive_group(required=True)
    target.add_argument("client_id", nargs="?")
    target.add_argument("--owner")

    usage = sub.add_parser("usage", help="usage and cost reports")
    us = usage.add_subparsers(dest="action", required=True)
    sm = us.add_parser("summary", help="calls and estimated cost per person or token, per day or month")
    sm.add_argument("--by", choices=("owner", "client"), default="owner")
    sm.add_argument("--period", choices=("day", "month"), default="day")
    sm.add_argument("--since", type=_date_arg)
    sm.add_argument("--until", type=_date_arg, help="exclusive")
    sm.add_argument("--owner")
    sm.add_argument("--client")
    sm.add_argument("--json", action="store_true")
    rc = us.add_parser("recent", help="most recent tool calls")
    rc.add_argument("--owner")
    rc.add_argument("--client")
    rc.add_argument("--limit", type=int, default=20)
    us.add_parser("budget", help="provider budgets used in the current windows")
    ucl = us.add_parser("clients", help="per token: last seen, calls / errors / 429s in 24 h, errors in 7 days, flag")
    ucl.add_argument("--json", action="store_true")

    prov = sub.add_parser("providers", help="search providers")
    ps = prov.add_subparsers(dest="action", required=True)
    ps.add_parser("status", help="which providers have keys; routing table")
    admin = sub.add_parser("admin", help="admin WebUI setup (provider key entry)")
    ads = admin.add_subparsers(dest="action", required=True)
    ads.add_parser("hash-password", help="prompt for the admin password and print ADMIN_PASSWORD_HASH=...")
    ads.add_parser("gen-secrets-key", help="print a new MCP_SECRETS_KEY=... (encrypts stored provider keys)")

    ops = sub.add_parser("ops", help="operations: backup, restore check, egress probe, housekeeping (M6)")
    os_ = ops.add_subparsers(dest="action", required=True)
    bk = os_.add_parser("backup", help="consistent online copy of the database (SQLite backup API) + sha256")
    bk.add_argument("--out", required=True, help="target file (must not exist)")
    cr = os_.add_parser("check-restore", help="check the data directory this config points at (after a restore)")
    cr.add_argument("--json", action="store_true")
    eg = os_.add_parser("egress-probe", help="reach every upstream API directly and via a proxy; recommend one")
    eg.add_argument("--proxy", help="proxy to compare with, e.g. http://192.0.2.55:7890")
    eg.add_argument("--rounds", type=int, default=5)
    eg.add_argument("--timeout", type=float, default=10.0)
    eg.add_argument("--json", action="store_true")
    os_.add_parser("prune", help="run the housekeeping pass now (caches, wiki clones, old accounting rows)")
    dc = os_.add_parser("drill-call", help="restore drill: 401 without token, then initialize + one tool call")
    dc.add_argument("--url", default="http://127.0.0.1:8000/mcp")
    dc.add_argument("--token", required=True)
    dc.add_argument("--tool", default="github_get_repo")
    dc.add_argument("--args", default='{"owner": "octocat", "repo": "Hello-World"}')
    dc.add_argument("--expect-tool-error", action="store_true",
                    help="offline drill: the tool must answer with a clean error (no network)")
    research = sub.add_parser("research", help="research jobs (M5)")
    rs = research.add_subparsers(dest="action", required=True)
    rl = rs.add_parser("list", help="recent research jobs: status, progress, budget used, stop reason")
    rl.add_argument("--client", help="only this token's jobs")
    rl.add_argument("--status", choices=["queued", "running", "done", "failed", "cancelled"])
    rl.add_argument("--limit", type=int, default=20)
    rs.add_parser("purge", help="delete finished jobs past their retention (the server also does this itself)")
    cat = ps.add_parser("anysearch-catalog", help="list AnySearch vertical capabilities (free call, needs key)")
    cat.add_argument("domains", nargs="+")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init-db":
            settings = load_settings()
            version = Database(settings.database_path).migrate()
            print(f"database {settings.database_path} at schema version {version}")
            return 0
        if args.command == "admin":
            return _admin(args)
        if args.command == "ops" and args.action in ("backup", "drill-call"):
            return _ops_standalone(args)
        services = _services()
        handler = {
            "client": _client,
            "usage": _usage,
            "providers": _providers,
            "ops": _ops,
            "research": _research,
        }[args.command]
        try:
            return handler(services, args)
        finally:
            services.db.close()
    except (ConfigError, ClientError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _client(services: AppServices, args: argparse.Namespace) -> int:
    registry = services.registry
    if args.action == "add":
        token = registry.create(
            args.client_id,
            owner_name=args.owner,
            device_label=args.device,
            note=args.note,
            daily_quota=args.daily_quota,
            monthly_quota=args.monthly_quota,
            github_repos=args.github_repos,
        )
        print(
            f"client {args.client_id} ({args.owner} / {args.device}) created. "
            "Token (shown once, store it now):",
            file=sys.stderr,
        )
        print(token)
    elif args.action == "list":
        rows = [
            [
                c.owner_name or "(no owner)",
                c.device_label or "-",
                c.client_id,
                "yes" if c.enabled else "revoked",
                _fmt_q(c.daily_quota),
                _fmt_q(c.monthly_quota),
                _fmt_repos(c.github_repos),
                c.created_at,
                c.last_seen or "-",
                c.revoked_at or "-",
            ]
            for c in registry.list(owner_name=args.owner)
        ]
        print(_table(
            ["owner", "device", "client_id", "enabled", "daily", "monthly", "github_private", "created_at",
             "last_seen", "revoked_at"],
            rows,
        ))
    elif args.action == "set":
        changes = {
            k: v
            for k, v in (
                ("owner_name", args.owner if args.owner is not None else UNCHANGED),
                ("device_label", args.device if args.device is not None else UNCHANGED),
                ("daily_quota", args.daily_quota),
                ("monthly_quota", args.monthly_quota),
                ("github_repos", args.github_repos),
            )
            if v is not UNCHANGED
        }
        c = registry.update(args.client_id, **changes)
        print(
            f"client {c.client_id}: owner={c.owner_name} device={c.device_label} "
            f"daily_quota={_fmt_q(c.daily_quota)} monthly_quota={_fmt_q(c.monthly_quota)} "
            f"github_private={_fmt_repos(c.github_repos)}"
        )
    elif args.action == "revoke":
        if args.owner:
            ids = registry.revoke_owner(args.owner)
            print(f"revoked {len(ids)} token(s) of {args.owner}: {', '.join(ids) or '(none active)'}")
        else:
            registry.revoke(args.client_id)
            print(f"client {args.client_id} revoked")
    return 0


def _ops_standalone(args: argparse.Namespace) -> int:
    """ops commands that must not open (or migrate) the live database through the app."""
    from app import ops

    if args.action == "backup":
        out = ops.backup_database(load_settings().database_path, Path(args.out))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["integrity_check"] == "ok" else 1
    try:
        tool_args = json.loads(args.args)
    except ValueError as exc:
        raise ValueError(f"--args is not JSON: {exc}") from None
    out = anyio.run(lambda: ops.drill_call(args.url, args.token, args.tool, tool_args,
                                           expect_tool_error=args.expect_tool_error))
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


def _ops(services: AppServices, args: argparse.Namespace) -> int:
    from app import ops

    if args.action == "check-restore":
        out = ops.check_restore(services)
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else
              "\n".join(f"{k}: {v}" for k, v in out.items()))
        return 0 if out["ok"] else 1
    if args.action == "prune":
        print(json.dumps(services.maintenance.run_once(), ensure_ascii=False, indent=2))
        return 0
    report = anyio.run(lambda: ops.egress_probe(services, proxy=args.proxy, rounds=args.rounds,
                                                timeout=args.timeout))
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else ops.egress_table(report))
    return 0


def _research(services: AppServices, args: argparse.Namespace) -> int:
    store = services.research.store
    if args.action == "purge":
        print(f"deleted {store.purge_expired(services.usage.clock())} expired research job(s)")
        return 0
    rows = [
        [
            j["job_id"], j["client_id"], j["status"], j["mode"], f"{j['queries_done']}/{j['queries_total']}",
            str(j["reads_done"]), f"{j['calls_used']}/{j['limits']['max_calls']}",
            f"{j['credits_used']:g}/{j['limits']['max_credits']:g}", str(j["sources_count"]),
            j["stop_reason"] or "-", j["budget_limit"] or "-", j["created_at"], j["expires_at"] or "-",
        ]
        for j in store.list(client_id=args.client, status=args.status, limit=args.limit)
    ]
    print(_table(
        ["job_id", "client_id", "status", "mode", "queries", "reads", "calls", "credits", "sources", "stop",
         "limit", "created_at", "expires_at"],
        rows,
    ))
    return 0


def _usage(services: AppServices, args: argparse.Namespace) -> int:
    offset = services.settings.quota_utc_offset_hours
    if args.action == "summary":
        rows = services.usage.summary(
            by=args.by,
            period=args.period,
            since=_local_midnight(args.since, offset) if args.since else None,
            until=_local_midnight(args.until, offset) if args.until else None,
            owner_name=args.owner,
            client_id=args.client,
        )
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        table = []
        for r in rows:
            upstream = "; ".join(
                f"{p} {v['calls']}x/{v['units']:g} {v['unit'] or ''}".strip() for p, v in sorted(r["upstream"].items())
            )
            table.append([
                r["period"], r[args.by], str(r["calls"]), str(r["quota_units"]), str(r["errors"]),
                str(r["rejected"]), str(r["cache_hits"]), f"{r['cost_cny']:.4f}", f"{r['cost_usd']:.4f}",
                upstream or "-",
            ])
        tz = "UTC" if not offset else f"UTC{offset:+g}"
        print(f"periods in {tz}; cost is estimated from configured prices (providers without a price count units only)")
        print(_table(
            ["period", args.by, "calls", "quota_units", "errors", "rejected", "cache_hits", "cost_CNY", "cost_USD",
             "upstream calls/billed units"],
            table,
        ))
    elif args.action == "recent":
        rows = services.usage.recent(client_id=args.client, owner_name=args.owner, limit=args.limit)
        print(_table(
            ["id", "created_at", "owner", "client_id", "tool", "status", "providers", "results", "ms", "error"],
            [
                [str(r["id"]), r["created_at"], r["owner_name"] or "-", r["client_id"], r["tool"], r["status"],
                 r["providers"] or "-", _fmt_q(r["result_count"]), _fmt_q(r["latency_ms"]), r["error_code"] or "-"]
                for r in rows
            ],
        ))
    elif args.action == "budget":
        rows = []
        for name, cfg in services.search.config.providers.items():
            if not cfg.budgets:
                rows.append([name, "(no budget configured)", "-", "-", "-"])
            for b in services.usage.budget_status(name, cfg.budgets):
                rows.append([name, b["budget"], f"{b['used']:g}", f"{b['limit']:g}", b["since"]])
        gh = services.github.settings
        for name, budget in (("github", gh.rest_budget), ("github-search", gh.search_budget)):
            for b in services.usage.budget_status(name, (budget,)):
                rows.append([name, b["budget"], f"{b['used']:g}", f"{b['limit']:g}", b["since"]])
        print(_table(["provider", "budget", "used", "limit", "window_start_utc"], rows))
    elif args.action == "clients":
        rows = services.usage.client_activity(services.registry.list())
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        print(_table(
            ["flag", "client_id", "owner", "device", "last_seen", "calls_24h", "errors_24h", "rejected_24h",
             "rate_limited_24h", "errors_7d", "last_error"],
            [[r["flag"], r["client_id"], r["owner_name"] or "-", r["device_label"] or "-", r["last_seen"] or "-",
              str(r["calls_24h"]), str(r["errors_24h"]), str(r["rejected_24h"]), str(r["rate_limited_24h"]),
              str(r["errors_7d"]),
              "-" if not r["last_error"] else
              f"{r['last_error']['at']} {r['last_error']['tool']} {r['last_error']['code']}"] for r in rows],
        ))
    return 0


def _providers(services: AppServices, args: argparse.Namespace) -> int:
    search = services.search
    if args.action == "status":
        configured = search.provider_health()
        print(f"search config: {search.config.source}")
        print(_table(
            ["provider", "key", "key_from", "base_url", "max_qps", "billing"],
            [
                [
                    name,
                    "configured" if configured[name] else "MISSING",
                    search.key_source[name],
                    search.providers[name].settings.base_url,
                    f"{cfg.max_qps:g}" if cfg.max_qps else "-",
                    f"{cfg.billing.unit} @ "
                    + (f"{cfg.billing.price_per_unit:g} {cfg.billing.currency}" if cfg.billing.price_per_unit is not None else "unpriced"),
                ]
                for name, cfg in search.config.providers.items()
            ],
        ))
        print()
        print(_table(
            ["route", "primary", "fallback", "vertical", "needs_authority"],
            [
                [r.name, r.primary, r.fallback or "-", r.vertical or "-", "yes" if r.require_authoritative_source else "no"]
                for r in search.config.routes.values()
            ],
        ))
        c = search.config.cascade
        print()
        print(
            "hard-failure cascade: "
            + (f"{' -> '.join(c.order)}, last resort {c.last_resort or '-'}" if c.enabled else "disabled")
        )
        print(f"read_url chain: {' -> '.join(search.config.reader.chain)}")
        gh = services.github.status()
        print()
        print(
            f"github: {'configured (GITHUB_TOKEN set)' if gh['configured'] else 'NOT CONFIGURED (GITHUB_TOKEN missing)'}; "
            f"api {gh['api_url']} (version {gh['api_version']}); budgets REST {gh['rest_budget']}, "
            f"code search {gh['code_search_budget']}; wiki cache {gh['wiki_cache']}"
        )
    elif args.action == "anysearch-catalog":
        provider = search.providers["anysearch"]

        async def fetch() -> dict:
            out = {}
            for domain in args.domains:
                out[domain] = await provider.fetch_catalog(domain)
            return out

        try:
            catalog = anyio.run(fetch)
        except ProviderError as exc:
            print(f"error: {exc.code} {exc.message}", file=sys.stderr)
            return 1
        print(json.dumps(catalog, ensure_ascii=False, indent=2))
    return 0


def _fmt_repos(rule: str | None) -> str:
    if not rule:
        return "public only"
    return "all" if rule == "*" else rule


def _admin(args: argparse.Namespace) -> int:
    if args.action == "gen-secrets-key":
        from cryptography.fernet import Fernet

        print(f"MCP_SECRETS_KEY={Fernet.generate_key().decode('ascii')}")
        return 0
    import getpass

    from app.admin.passwords import PasswordHashError, hash_password

    first = getpass.getpass("admin password: ")
    second = getpass.getpass("again: ")
    if first != second:
        print("error: the two entries differ", file=sys.stderr)
        return 2
    try:
        print(f"ADMIN_PASSWORD_HASH={hash_password(first)}")
    except PasswordHashError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
