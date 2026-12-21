"""URL canonicalization and title normalization for deduplication."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
    "spm",
    "ref",
    "source",
    "campaign",
}

_TITLE_STRIP_RE = re.compile(r"[\W_]+", re.UNICODE)
_ARXIV_ID_RE = re.compile(
    r"(?P<id>\d{4}\.\d{4,5}|[a-z][a-z-]*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?",
    re.IGNORECASE,
)
_DOI_RE = re.compile(r"(10\.\d{4,9}/[^\s\"<>]+)", re.IGNORECASE)
_ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org", "huggingface.co", "www.huggingface.co"}


def canonicalize_url(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.scheme or not parts.netloc:
        return text
    query = [
        (key, val)
        for key, val in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS
    ]
    query.sort()
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def title_key(value: str) -> str:
    return _TITLE_STRIP_RE.sub("", value.casefold())


def normalize_arxiv_id(value: object) -> str:
    """Return a version-free arXiv identifier from an id, URL, or label."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"^arxiv:\s*", "", text, flags=re.IGNORECASE)
    match = _ARXIV_ID_RE.search(text)
    return match.group("id").lower() if match else ""


def normalize_doi(value: object) -> str:
    """Return a lower-case DOI without a URL prefix."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", text, flags=re.IGNORECASE)
    match = _DOI_RE.search(text)
    return match.group(1).rstrip(".,;)").lower() if match else ""


def content_identity(url: str, extra: Mapping[str, Any]) -> str:
    """Return a strong cross-source identity key, if the item has one."""
    arxiv = normalize_arxiv_id(extra.get("arxiv_id")) or normalize_arxiv_id(extra.get("arxiv"))
    doi = normalize_doi(extra.get("doi"))
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not arxiv and host in _ARXIV_HOSTS:
        arxiv = normalize_arxiv_id(url)
    if not doi and host in {"doi.org", "www.doi.org", "dx.doi.org"}:
        doi = normalize_doi(url)
    if arxiv:
        return f"arxiv:{arxiv}"
    if doi:
        return f"doi:{doi}"
    return ""
