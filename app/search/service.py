"""Search service: wires adapters, gateway and router from configuration."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import anyio
import httpx2

from app.providers import PROVIDER_CLASSES
from app.providers.base import BaseSearchProvider, SearchRequest
from app.search.config import SearchConfig
from app.search.gateway import ProviderGateway
from app.search.router import RoutedSearch, SearchFailed, SearchRouter
from app.services.cache import SearchCache
from app.services.usage import UsageService


class SearchService:
    def __init__(
        self,
        config: SearchConfig,
        usage: UsageService,
        cache: SearchCache,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        self.config = config
        self.transport = transport
        self.providers: dict[str, BaseSearchProvider] = {
            name: cls(config.providers[name].settings, transport=transport)
            for name, cls in PROVIDER_CLASSES.items()
        }
        # Where each provider's key / base URL currently comes from: env | webui | none / default
        self.key_source: dict[str, str] = {
            n: ("env" if config.providers[n].settings.api_key else "none") for n in PROVIDER_CLASSES
        }
        self.base_url_source: dict[str, str] = {n: "config" for n in PROVIDER_CLASSES}
        self.gateway = ProviderGateway(
            self.providers,
            config.providers,
            usage,
            cache,
            config.rate_limit_max_wait_seconds,
            extract_qps=config.reader.extract_qps,
        )
        self.router = SearchRouter(config, self.gateway)

    def apply_override(self, name: str, *, api_key: str | None, base_url: str | None) -> None:
        """Swap in a provider adapter built from .env settings overridden by the
        values stored through the admin WebUI (None = use the .env value). The
        gateway and the Web Reader share `self.providers`, so the change is
        live for the next call."""
        env = self.config.providers[name].settings
        settings = replace(
            env,
            api_key=api_key if api_key else env.api_key,
            base_url=base_url if base_url else env.base_url,
        )
        replaced = self.providers[name]
        self.providers[name] = PROVIDER_CLASSES[name](settings, transport=self.transport)
        self.providers[name].adopt_connections(replaced)
        self.key_source[name] = "webui" if api_key else ("env" if env.api_key else "none")
        self.base_url_source[name] = "webui" if base_url else "config"

    async def aclose(self) -> None:
        """Close every adapter's pooled upstream connections (server shutdown)."""
        for provider in self.providers.values():
            await provider.aclose()

    def provider_health(self) -> dict[str, Any]:
        return {name: p.health_check()["configured"] for name, p in self.providers.items()}

    async def search(self, route: str, request: SearchRequest, **kwargs: Any) -> RoutedSearch:
        return await self.router.search(route, request, **kwargs)

    async def search_many(
        self, route: str, requests: list[SearchRequest], **kwargs: Any
    ) -> list[RoutedSearch | SearchFailed]:
        """Run several queries with bounded concurrency; failures stay per query."""
        out: list[RoutedSearch | SearchFailed | None] = [None] * len(requests)
        limiter = anyio.CapacityLimiter(self.config.multi_concurrency)

        async def one(i: int, req: SearchRequest) -> None:
            async with limiter:
                try:
                    out[i] = await self.router.search(route, req, **kwargs)
                except SearchFailed as exc:
                    out[i] = exc

        async with anyio.create_task_group() as tg:
            for i, req in enumerate(requests):
                tg.start_soon(one, i, req)
        return [r for r in out if r is not None]
