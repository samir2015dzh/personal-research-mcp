"""Search provider adapters (plan-original 3.5)."""

from __future__ import annotations

from app.providers.anysearch import AnySearchProvider
from app.providers.base import BaseSearchProvider
from app.providers.bocha import BochaProvider
from app.providers.deepseek import DeepSeekProvider
from app.providers.exa import ExaProvider
from app.providers.tavily import TavilyProvider

PROVIDER_CLASSES: dict[str, type[BaseSearchProvider]] = {
    "tavily": TavilyProvider,
    "anysearch": AnySearchProvider,
    "bocha": BochaProvider,
    "deepseek": DeepSeekProvider,
    # Round 8: on-demand only -- in no route, cascade, topic fan-out or default read chain.
    "exa": ExaProvider,
}

PROVIDER_NAMES: tuple[str, ...] = tuple(PROVIDER_CLASSES)
# The original four: the blind-test default. (Topic fan-out has its own list,
# [research] topic_providers -- without DeepSeek since round 9.)
DEFAULT_PROVIDER_NAMES: tuple[str, ...] = ("tavily", "anysearch", "bocha", "deepseek")
# Keys for these are accepted only through the admin WebUI (Fernet-encrypted in
# the DB), never from the environment (round 8 work order: Exa).
WEBUI_ONLY_KEYS: frozenset[str] = frozenset({"exa"})
