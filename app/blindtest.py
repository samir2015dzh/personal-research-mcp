"""Search blind-test harness (plan-original 3.10).

Three steps, so humans (or a client model) judge results without knowing which
provider returned them:

    python -m app.blindtest run   --questions Q.json --out DIR [--providers ...] [--dry-run]
    python -m app.blindtest sheet --run DIR/run-*.json [--seed N]
    python -m app.blindtest score --run DIR/run-*.json --sheet DIR/run-*.sheet.csv

`run` sends every question unchanged to every provider (no router, no fallback,
cache off) through the provider gateway, so provider budgets, QPS limits and
cost accounting apply exactly as in production (usage rows under client_id
`blindtest`). `sheet` writes an anonymised annotation CSV (providers shuffled to
labels A-D per question) plus a separate key file. Annotators fill:

    relevance  0 = irrelevant, 1 = partly relevant, 2 = relevant
    authority  0 = low, 1 = medium, 2 = high (official / primary / peer-reviewed)
    fresh      1 / 0, only for time-sensitive questions

`score` computes per provider (overall and per category): Recall@10 (pooled:
relevant = any URL graded >= 1 by any provider for that question), Precision@5,
mean graded relevance of the top 5 (missing positions count 0), mean authority,
freshness, content-extraction success (provider-supplied page content when
asked; Bocha has none), latency median / p90, error rate and estimated cost.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio

from app.config import load_settings
from app.providers import DEFAULT_PROVIDER_NAMES, PROVIDER_NAMES
from app.providers.base import ProviderError, SearchRequest
from app.search.config import SearchConfig, load_search_config
from app.search.normalize import normalize_url
from app.search.service import SearchService
from app.services.cache import SearchCache
from app.services.database import Database
from app.services.usage import UsageService

CLIENT_ID = "blindtest"
CATEGORIES = ("general", "english_tech", "github", "chinese_news_policy", "academic")
SHEET_FIELDS = [
    "qid", "category", "query", "time_sensitive", "judging_hint", "label", "rank", "title", "url",
    "snippet", "published_at", "relevance", "authority", "fresh",
]


def load_questions(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    questions = data["questions"]
    ids = [q["id"] for q in questions]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate question ids")
    for q in questions:
        if q["category"] not in CATEGORIES:
            raise ValueError(f"{q['id']}: unknown category {q['category']!r}")
        if not q.get("query", "").strip():
            raise ValueError(f"{q['id']}: empty query")
    return questions


def request_for(question: dict[str, Any], max_results: int) -> SearchRequest:
    return SearchRequest(
        query=question["query"],
        max_results=max_results,
        time_range=question.get("time_range"),
        language=question.get("language"),
        include_content=True,
    )


# ---- run ---------------------------------------------------------------------

async def run_questions(
    search: SearchService,
    questions: list[dict[str, Any]],
    providers: list[str],
    max_results: int = 10,
) -> list[dict[str, Any]]:
    out = []
    for q in questions:
        req = request_for(q, max_results)
        responses: dict[str, Any] = {}
        for name in providers:
            try:
                g = await search.gateway.search(name, req, usage_id=None, client_id=CLIENT_ID)
            except ProviderError as exc:
                responses[name] = {"ok": False, "error": exc.to_dict()}
                continue
            responses[name] = {
                "ok": True,
                "latency_ms": g.latency_ms,
                "billed_units": g.billed_units,
                "unit": search.config.providers[name].billing.unit,
                "estimated_cost": g.estimated_cost,
                "currency": g.currency,
                "notes": g.result.notes,
                "request_id": g.result.request_id,
                "results": [
                    {
                        "rank": i + 1,
                        "title": r.title,
                        "url": r.url,
                        "snippet": r.snippet,
                        "published_at": r.published_at,
                        "source": r.source,
                        "score": r.score,
                        "has_content": bool(r.content and r.content.strip()),
                        "content_chars": len(r.content or ""),
                    }
                    for i, r in enumerate(g.result.results[:max_results])
                ],
            }
        out.append({**q, "responses": responses})
    return out


def build_run_service(config: SearchConfig, db: Database, transport: Any = None) -> SearchService:
    usage = UsageService(db)
    no_cache = SearchCache(db, ttl_seconds=0, max_entries=0)  # every question hits the provider
    return SearchService(config, usage, no_cache, transport=transport)


def estimate(questions: list[dict[str, Any]], providers: list[str], config: SearchConfig) -> list[str]:
    lines = []
    n = len(questions)
    for name in providers:
        b = config.providers[name].billing
        cost = f"~{n * b.price_per_unit:.3f} {b.currency}" if b.price_per_unit is not None else "unpriced"
        lines.append(f"{name}: {n} calls, up to {n} {b.unit}(s) billed, {cost}")
    return lines


# ---- sheet -------------------------------------------------------------------

def make_sheet(run: dict[str, Any], seed: int) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    key: dict[str, dict[str, str]] = {}
    for q in run["questions"]:
        providers = sorted(q["responses"])
        rng.shuffle(providers)
        labels = {p: chr(ord("A") + i) for i, p in enumerate(providers)}
        key[q["id"]] = {label: p for p, label in labels.items()}
        for p in sorted(providers, key=lambda x: labels[x]):
            resp = q["responses"][p]
            for r in resp.get("results", []) if resp.get("ok") else []:
                rows.append({
                    "qid": q["id"],
                    "category": q["category"],
                    "query": q["query"],
                    "time_sensitive": int(bool(q.get("time_sensitive"))),
                    "judging_hint": q.get("judging_hint", ""),
                    "label": labels[p],
                    "rank": r["rank"],
                    "title": r["title"],
                    "url": r["url"],
                    "snippet": (r.get("snippet") or "")[:300],
                    "published_at": r.get("published_at") or "",
                    "relevance": "",
                    "authority": "",
                    "fresh": "",
                })
    return rows, key


# ---- score -------------------------------------------------------------------

def _grade(value: str, allowed: tuple[int, ...], where: str) -> int:
    try:
        g = int(value)
    except ValueError as exc:
        raise ValueError(f"{where}: {value!r} is not one of {allowed}") from exc
    if g not in allowed:
        raise ValueError(f"{where}: {g} is not one of {allowed}")
    return g


def score(run: dict[str, Any], sheet: list[dict[str, str]], key: dict[str, dict[str, str]]) -> dict[str, Any]:
    questions = {q["id"]: q for q in run["questions"]}
    # judgements[(qid, provider, rank)] = (relevance, authority, fresh|None)
    judgements: dict[tuple[str, str, int], tuple[int, int, int | None]] = {}
    pooled: dict[tuple[str, str], int] = {}  # (qid, normalised url) -> best relevance
    missing = 0
    for i, row in enumerate(sheet, start=2):
        where = f"sheet line {i}"
        if row["relevance"].strip() == "" or row["authority"].strip() == "":
            missing += 1
            continue
        provider = key[row["qid"]][row["label"]]
        rel = _grade(row["relevance"], (0, 1, 2), where)
        auth = _grade(row["authority"], (0, 1, 2), where)
        fresh = _grade(row["fresh"], (0, 1), where) if row.get("fresh", "").strip() else None
        judgements[(row["qid"], provider, int(row["rank"]))] = (rel, auth, fresh)
        u = (row["qid"], normalize_url(row["url"]))
        pooled[u] = max(pooled.get(u, 0), rel)
    if missing:
        raise ValueError(f"{missing} sheet rows have no relevance/authority grade yet")

    def metrics(qids: list[str], provider: str) -> dict[str, Any]:
        recalls, p5s, rels, auths, freshes, contents, latencies = [], [], [], [], [], [], []
        errors = calls = 0
        cost: dict[str, float] = {}
        units = 0.0
        for qid in qids:
            q = questions[qid]
            resp = q["responses"].get(provider)
            if resp is None:
                continue
            calls += 1
            if not resp["ok"]:
                errors += 1
                results = []
            else:
                results = resp["results"]
                latencies.append(resp["latency_ms"])
                units += resp.get("billed_units") or 0
                if resp.get("estimated_cost") is not None and resp.get("currency"):
                    cost[resp["currency"]] = cost.get(resp["currency"], 0.0) + resp["estimated_cost"]
            relevant_pool = {u for (qq, u), g in pooled.items() if qq == qid and g >= 1}
            top10 = {normalize_url(r["url"]) for r in results[:10]}
            if relevant_pool:
                recalls.append(len(top10 & relevant_pool) / len(relevant_pool))
            grades = [pooled.get((qid, normalize_url(r["url"])), 0) for r in results[:5]]
            p5s.append(sum(1 for g in grades if g >= 1) / 5)
            rels.append(sum(grades) / 5)  # missing positions count as 0
            for r in results[:5]:
                j = judgements.get((qid, provider, r["rank"]))
                if j:
                    auths.append(j[1])
                    if q.get("time_sensitive") and j[2] is not None:
                        freshes.append(j[2])
            contents.extend(1 if r["has_content"] else 0 for r in results[:10])

        def mean(xs: list[float]) -> float | None:
            return round(statistics.fmean(xs), 3) if xs else None

        return {
            "questions": calls,
            "recall_at_10": mean(recalls),
            "precision_at_5": mean(p5s),
            "relevance_top5": mean(rels),
            "authority_top5": mean(auths),
            "freshness_top5": mean(freshes),
            "content_success": mean(contents) if provider != "bocha" else None,
            "latency_ms_median": round(statistics.median(latencies)) if latencies else None,
            "latency_ms_p90": sorted(latencies)[math.ceil(0.9 * len(latencies)) - 1] if latencies else None,
            "error_rate": round(errors / calls, 3) if calls else None,
            "billed_units": units,
            "estimated_cost": {k: round(v, 4) for k, v in cost.items()},
        }

    providers = sorted({p for q in run["questions"] for p in q["responses"]})
    all_ids = list(questions)
    report: dict[str, Any] = {"run_id": run["run_id"], "overall": {}, "by_category": {}}
    for p in providers:
        report["overall"][p] = metrics(all_ids, p)
    for cat in CATEGORIES:
        ids = [qid for qid, q in questions.items() if q["category"] == cat]
        if ids:
            report["by_category"][cat] = {p: metrics(ids, p) for p in providers}
    return report


def report_markdown(report: dict[str, Any]) -> str:
    def fmt(v: Any) -> str:
        if v is None:
            return "n/a"
        if isinstance(v, dict):
            return ", ".join(f"{a:g} {c}" for c, a in v.items()) or "-"
        return f"{v:g}" if isinstance(v, int | float) else str(v)

    cols = ["recall_at_10", "precision_at_5", "relevance_top5", "authority_top5", "freshness_top5",
            "content_success", "latency_ms_median", "latency_ms_p90", "error_rate", "billed_units", "estimated_cost"]
    lines = [f"# Search blind test — run {report['run_id']}", "", "## Overall", "",
             "| provider | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for p, m in report["overall"].items():
        lines.append(f"| {p} | " + " | ".join(fmt(m[c]) for c in cols) + " |")
    for cat, per in report["by_category"].items():
        lines += ["", f"## {cat}", "", "| provider | recall_at_10 | precision_at_5 | relevance_top5 | authority_top5 | freshness_top5 |",
                  "|---|---|---|---|---|---|"]
        for p, m in per.items():
            lines.append(f"| {p} | {fmt(m['recall_at_10'])} | {fmt(m['precision_at_5'])} | {fmt(m['relevance_top5'])} | "
                         f"{fmt(m['authority_top5'])} | {fmt(m['freshness_top5'])} |")
    return "\n".join(lines) + "\n"


# ---- CLI -----------------------------------------------------------------------

def main(argv: list[str] | None = None, transport: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.blindtest")
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--questions", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--providers", nargs="+", choices=PROVIDER_NAMES, default=list(DEFAULT_PROVIDER_NAMES))
    r.add_argument("--max-results", type=int, default=10)
    r.add_argument("--only", nargs="+", help="question ids to run (default all)")
    r.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("sheet")
    s.add_argument("--run", type=Path, required=True)
    s.add_argument("--seed", type=int, default=20261114)
    c = sub.add_parser("score")
    c.add_argument("--run", type=Path, required=True)
    c.add_argument("--sheet", type=Path, required=True)
    c.add_argument("--key", type=Path)
    args = parser.parse_args(argv)

    try:
        if args.cmd == "run":
            questions = load_questions(args.questions)
            if args.only:
                questions = [q for q in questions if q["id"] in set(args.only)]
            config = load_search_config()
            missing = [p for p in args.providers if not config.providers[p].settings.api_key]
            for line in estimate(questions, args.providers, config):
                print(line, file=sys.stderr)
            if args.dry_run:
                print(f"dry run: {len(questions)} questions x {len(args.providers)} providers; nothing sent", file=sys.stderr)
                if missing:
                    print(f"missing keys: {', '.join(missing)}", file=sys.stderr)
                return 0
            if missing:
                print(f"error: missing API keys for {', '.join(missing)}", file=sys.stderr)
                return 2
            settings = load_settings()
            db = Database(settings.database_path)
            db.migrate()
            search = build_run_service(config, db, transport)
            started = datetime.now(UTC)
            results = anyio.run(lambda: run_questions(search, questions, args.providers, args.max_results))
            run_id = started.strftime("%Y%m%dT%H%M%SZ")
            args.out.mkdir(parents=True, exist_ok=True)
            path = args.out / f"run-{run_id}.json"
            path.write_text(json.dumps({
                "run_id": run_id,
                "started_at": started.isoformat(timespec="seconds"),
                "search_config": config.source,
                "providers": args.providers,
                "max_results": args.max_results,
                "questions": results,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            print(path)
        elif args.cmd == "sheet":
            run = json.loads(args.run.read_text(encoding="utf-8"))
            rows, key = make_sheet(run, args.seed)
            base = args.run.with_suffix("")
            sheet_path = base.with_name(base.name + ".sheet.csv")
            key_path = base.with_name(base.name + ".key.json")
            with sheet_path.open("w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=SHEET_FIELDS)
                w.writeheader()
                w.writerows(rows)
            key_path.write_text(json.dumps({"seed": args.seed, "labels": key}, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"{sheet_path}\n{key_path}  (keep the key away from annotators)")
        elif args.cmd == "score":
            run = json.loads(args.run.read_text(encoding="utf-8"))
            base = args.run.with_suffix("")
            key_path = args.key or base.with_name(base.name + ".key.json")
            key = json.loads(key_path.read_text(encoding="utf-8"))["labels"]
            with args.sheet.open(encoding="utf-8-sig", newline="") as fh:
                sheet = list(csv.DictReader(fh))
            report = score(run, sheet, key)
            (base.with_name(base.name + ".scores.json")).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            md = report_markdown(report)
            (base.with_name(base.name + ".scores.md")).write_text(md, encoding="utf-8")
            print(md)
        return 0
    except (ValueError, KeyError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
