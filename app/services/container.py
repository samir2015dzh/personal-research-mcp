"""Application services shared by the HTTP layer, the tools and the CLI."""

from __future__ import annotations

from dataclasses import dataclass

import httpx2

import logging

from app.admin.secrets import SecretStore
from app.config import Settings
from app.github.client import GitHubClient
from app.github.config import GitHubSettings, load_github_settings
from app.github.github_wiki import WikiCache
from app.github.service import GitHubReader
from app.ratelimit import ClientRateLimiter
from app.reader.service import WebReader
from app.reader.url_security import Resolver, system_resolver
from app.research.engine import ResearchEngine
from app.research.store import ResearchStore
from app.search.config import SearchConfig, load_search_config
from app.search.service import SearchService
from app.services.cache import SearchCache
from app.services.clients import ClientRegistry
from app.services.database import Database
from app.services.maintenance import Maintenance
from app.services.usage import Clock, UsageService, system_clock


@dataclass
class AppServices:
    settings: Settings
    db: Database
    registry: ClientRegistry
    usage: UsageService
    search: SearchService
    reader: WebReader
    secrets: SecretStore
    github: GitHubReader
    maintenance: Maintenance
    research: ResearchEngine
    rate_limiter: ClientRateLimiter


logger = logging.getLogger("app.services")


def apply_stored_secrets(search: SearchService, store: SecretStore) -> None:
    """Overlay keys / base URLs entered in the admin WebUI on the .env values."""
    for stored in store.load_all():
        if stored.provider not in search.providers:
            continue
        search.apply_override(stored.provider, api_key=stored.api_key, base_url=stored.base_url)
        logger.info(
            "provider %s: key from %s, base url from %s", stored.provider,
            search.key_source[stored.provider], search.base_url_source[stored.provider],
        )


def build_services(
    settings: Settings,
    *,
    search_config: SearchConfig | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    clock: Clock = system_clock,
    migrate: bool = True,
    web_transport: httpx2.AsyncBaseTransport | None = None,
    resolver: Resolver = system_resolver,
    github_settings: GitHubSettings | None = None,
    github_transport: httpx2.AsyncBaseTransport | None = None,
) -> AppServices:
    db = Database(settings.database_path)
    if migrate:
        db.migrate()
    search_config = search_config or load_search_config()
    usage = UsageService(db, clock=clock, quota_utc_offset_hours=settings.quota_utc_offset_hours)
    cache_bytes = search_config.cache_max_mb * 1024 * 1024
    cache = SearchCache(db, search_config.cache_ttl_seconds, search_config.cache_max_entries, clock=clock,
                        max_bytes=cache_bytes)
    search = SearchService(search_config, usage, cache, transport=transport)
    page_cache = SearchCache(
        db, search_config.reader.cache_ttl_seconds, search_config.cache_max_entries, clock=clock,
        max_bytes=cache_bytes,
    )
    reader = WebReader(
        search_config.reader, search.gateway, page_cache, transport=web_transport, resolver=resolver
    )
    secrets = SecretStore(db, settings.secrets_key)
    if migrate:
        apply_stored_secrets(search, secrets)
    registry = ClientRegistry(db, settings.token_secret, settings.last_seen_interval_seconds)
    gh_settings = github_settings or load_github_settings(data_dir=settings.data_dir)
    wiki = WikiCache(gh_settings)
    github = GitHubReader(
        gh_settings,
        GitHubClient(gh_settings, usage, transport=github_transport),
        repo_rule=registry.github_repos,
        wiki=wiki,
    )
    maintenance = Maintenance(db, cache, wiki, usage_retention_days=settings.usage_retention_days, clock=clock)
    research = ResearchEngine(search_config.research, search, reader, usage, ResearchStore(db))
    rate_limiter = ClientRateLimiter(
        db, per_minute=settings.client_rate_per_minute, burst=settings.client_rate_burst, clock=clock
    )
    return AppServices(
        settings=settings,
        db=db,
        registry=registry,
        usage=usage,
        search=search,
        reader=reader,
        secrets=secrets,
        github=github,
        maintenance=maintenance,
        research=research,
        rate_limiter=rate_limiter,
    )
