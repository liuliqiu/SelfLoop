"""Source registry."""

from __future__ import annotations

from ..models import SOURCE_KEYS, FetchType, SourceMeta
from .ai_index import AiIndexSource
from .base import Source
from .cih_index import CihIndexSource
from .cls import ClsSource
from .cool_papers import CoolPapersSource
from .github_trending import GithubTrendingSource
from .hacker_news import HackerNewsSource
from .huggingface_papers import HuggingFacePapersSource
from .ifeng import IfengSource
from .juejin import JuejinSource
from .modelscope_papers import ModelScopePapersSource
from .product_hunt import ProductHuntSource
from .wallstreetcn import WallstreetcnSource
from .yiche import YicheSource
from .zhihu import ZhihuSource

SOURCES: dict[str, Source] = {
    "github_trending": GithubTrendingSource(),
    "ai_index": AiIndexSource(),
    "cool_papers": CoolPapersSource(),
    "modelscope_papers": ModelScopePapersSource(),
    "huggingface_papers": HuggingFacePapersSource(),
    "juejin": JuejinSource(),
    "hacker_news": HackerNewsSource(),
    "product_hunt": ProductHuntSource(),
    "zhihu": ZhihuSource(),
    "wallstreetcn": WallstreetcnSource(),
    "cls": ClsSource(),
    "ifeng": IfengSource(),
    "cih_index": CihIndexSource(),
    "yiche": YicheSource(),
}

SOURCE_METAS: dict[str, SourceMeta] = {key: source.meta for key, source in SOURCES.items()}


def source_fetch_type(key: str) -> FetchType:
    """Return the declared type for a source, defaulting to list."""

    meta = SOURCE_METAS.get(key)
    return meta.fetch_type if meta is not None else "list"


def get_source(key: str) -> Source:
    try:
        return SOURCES[key]
    except KeyError as exc:
        raise KeyError(f"未知抓取源: {key}") from exc


def validate_source_keys(keys: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    unknown = [key for key in keys if key not in SOURCE_KEYS]
    if unknown:
        raise KeyError(f"未知抓取源: {', '.join(unknown)}")
    return tuple(keys)
