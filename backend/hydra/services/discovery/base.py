from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import unquote, urlparse, urlsplit

TRUST_LEVEL_UNTRUSTED = "untrusted-external"
USER_AGENT = "HydraLab/0.1 (local-first research workbench; mailto:{email})"
LARGE_FILE_THRESHOLD_BYTES = 25 * 1024 * 1024


@dataclass(frozen=True)
class SourceProviderConfig:
    contact_email: str = "research@hydralab.local"
    api_keys: dict[str, str] = field(default_factory=dict)
    secret_refs: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = 8.0


@dataclass(frozen=True)
class DiscoveryResult:
    title: str
    authors: list[str]
    year: int | None
    venue: str
    doi: str | None
    arxiv_id: str | None
    openalex_id: str | None
    s2_id: str | None
    url: str | None
    pdf_available: bool
    pdf_url: str | None
    expected_size_bytes: int | None
    provider: str
    retrieved_at: str
    response_status: int
    confidence: float
    trust_level: str = TRUST_LEVEL_UNTRUSTED
    query: str = ""
    source_id: str | None = None
    duplicate_state: str = "unique"
    metadata_sources: tuple["DiscoveryResult", ...] = field(default_factory=tuple, compare=False)
    abstract: str = ""

    def __post_init__(self) -> None:
        if self.trust_level != TRUST_LEVEL_UNTRUSTED:
            raise ValueError("discovery metadata must be untrusted-external until user save")
        if not 0 <= self.confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")

    @property
    def id(self) -> str:
        if self.source_id:
            return self.source_id
        key = self.exact_key() or self.url or f"{self.provider}:{self.title}:{self.year or ''}"
        return "disc_" + hashlib.sha256(key.lower().encode("utf-8")).hexdigest()[:16]

    def with_query(self, query: str) -> "DiscoveryResult":
        return replace(self, query=query)

    def exact_key(self) -> str | None:
        for prefix, value in (
            ("doi", self.doi),
            ("arxiv", self.arxiv_id),
            ("openalex", self.openalex_id),
            ("s2", self.s2_id),
            ("url", self.url),
        ):
            normalized = normalize_identifier(value, strip_arxiv_version=prefix == "arxiv")
            if normalized:
                return f"{prefix}:{normalized}"
        return None

    def refresh_identity(self) -> str | None:
        # A specific arXiv version is more precise than the work's DOI.
        arxiv_id = (arxiv_lookup_id(self.url) if self.provider == "arxiv" else None) or self.arxiv_id
        for kind, value in (
            ("arxiv", arxiv_id),
            ("doi", self.doi),
            ("openalex", self.openalex_id),
            ("s2", self.s2_id),
            (None, self.url),
        ):
            key = _lookup_key(value, kind)
            if key and key[0] != "record":
                return f"{key[0]}:{key[1]}"
        return None

    def matches_identifier(self, identifier: str) -> bool:
        requested = _lookup_key(identifier)
        if requested is None:
            return False
        return requested in (
            ("record", self.id),
            _lookup_key(self.doi, "doi"),
            _lookup_key(self.arxiv_id, "arxiv"),
            _lookup_key(self.openalex_id, "openalex"),
            _lookup_key(self.s2_id, "s2"),
            _lookup_key(self.url) if isinstance(self.url, str) and self.url.lower().startswith(("http://", "https://")) else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "authors": list(self.authors),
            "year": self.year,
            "venue": self.venue,
            "doi": self.doi,
            "arxiv_id": self.arxiv_id,
            "openalex_id": self.openalex_id,
            "s2_id": self.s2_id,
            "url": self.url,
            "pdf_available": self.pdf_available,
            "pdf_url": self.pdf_url,
            "expected_size_bytes": self.expected_size_bytes,
            "provider": self.provider,
            "retrieved_at": self.retrieved_at,
            "response_status": self.response_status,
            "confidence": self.confidence,
            "trust_level": self.trust_level,
            "query": self.query,
            "duplicate_state": self.duplicate_state,
            "metadata_sources": [
                source.to_provenance_dict(query=self.query)
                for source in (self.metadata_sources or (self,))
            ],
            "abstract": self.abstract,
        }

    def to_provenance_dict(self, query: str | None = None) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "query": query if query is not None else self.query,
            "retrieved_at": self.retrieved_at,
            "response_status": self.response_status,
            "confidence": self.confidence,
        }


class SourceProvider(Protocol):
    name: str

    async def search(self, query: str, config: SourceProviderConfig) -> list[DiscoveryResult]:
        ...

    async def fetch_by_id(self, identifier: str, config: SourceProviderConfig) -> DiscoveryResult | None:
        ...


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_identifier(value: str | None, *, strip_arxiv_version: bool = False) -> str | None:
    if not value:
        return None
    normalized = value.strip()
    normalized = re.sub(r"^https?://(dx\.)?doi\.org/", "", normalized, flags=re.I)
    normalized = re.sub(r"^https?://openalex\.org/", "", normalized, flags=re.I)
    normalized = normalized.removeprefix("arXiv:")
    # Version suffixes belong to arXiv IDs, not opaque DOI/provider IDs or URLs.
    if strip_arxiv_version:
        normalized = re.sub(r"v\d+$", "", normalized)
    normalized = normalized.strip().lower()
    return normalized or None


_DOI_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_DOI = re.compile(r"10\.\d+/\S+")
_ARXIV = re.compile(r"(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z.\-]*/\d{7})(?:v[1-9]\d*)?")
_OPENALEX = re.compile(r"[Ww]\d+")
_S2 = re.compile(r"[0-9A-Fa-f]{40}")
_ID_TYPES = {"doi", "arxiv", "openalex", "s2", "url", "record"}


def arxiv_lookup_id(value: str | None) -> str | None:
    if not value:
        return None
    if value.lower().startswith(("https://", "http://")):
        try:
            parts = urlsplit(value)
        except ValueError:
            return None
        if (
            parts.netloc.lower() not in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}
            or parts.query or parts.fragment or not parts.path.startswith("/abs/")
        ):
            return None
        value = parts.path.removeprefix("/abs/")
    elif value[:6].lower() == "arxiv:":
        value = value[6:]
    return value if _ARXIV.fullmatch(value) else None


def _lookup_key(value: str | None, kind: str | None = None) -> tuple[str, str] | None:
    """Strict lookup identity, separate from the more forgiving dedupe key."""
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return None

    if kind is None:
        prefix, sep, ident = value.partition(":")
        if sep and prefix.lower() in _ID_TYPES:
            return _lookup_key(ident, prefix.lower())

    if value.lower().startswith(("http://", "https://")):
        try:
            parts = urlsplit(value)
            if parts.hostname is None or parts.username is not None:
                return None
            _ = parts.port
        except ValueError:
            return None
        host = parts.netloc.lower()
        if kind in (None, "doi") and host in {"doi.org", "dx.doi.org"}:
            if parts.query or parts.fragment or re.search(r"%(?![0-9a-fA-F]{2})", parts.path):
                return None
            try:
                decoded = unquote(parts.path[1:], errors="strict")
            except UnicodeDecodeError:
                return None
            if any(ord(c) < 32 or ord(c) == 127 for c in decoded):
                return None
            return ("doi", decoded.translate(_DOI_ASCII_LOWER)) if _DOI.fullmatch(decoded) else None
        if kind in (None, "arxiv") and (arxiv_id := arxiv_lookup_id(value)):
            return "arxiv", arxiv_id
        if kind in (None, "openalex") and host == "openalex.org":
            source_id = parts.path[1:]
            if parts.query or parts.fragment or not _OPENALEX.fullmatch(source_id):
                return None
            return "openalex", source_id
        if kind not in (None, "url"):
            return None
        # Fold the host and scheme only; preserve the original path/query/fragment.
        return "url", parts.scheme.lower() + "://" + host + value[len(parts.scheme) + 3 + len(parts.netloc):]

    if kind == "doi" or (kind is None and _DOI.fullmatch(value)):
        return ("doi", value.translate(_DOI_ASCII_LOWER)) if _DOI.fullmatch(value) else None
    if kind == "arxiv" or (kind is None and _ARXIV.fullmatch(value)):
        return ("arxiv", value) if _ARXIV.fullmatch(value) else None
    if kind == "openalex" or (kind is None and _OPENALEX.fullmatch(value)):
        return ("openalex", value) if _OPENALEX.fullmatch(value) else None
    if kind == "s2" or (kind is None and _S2.fullmatch(value)):
        return "s2", value
    if kind in (None, "record"):
        return "record", value
    return None


def query_hash(query: str) -> str:
    return hashlib.sha256(" ".join(query.lower().split()).encode("utf-8")).hexdigest()


def author_string(authors: list[str]) -> str:
    return "; ".join(author.strip() for author in authors if author.strip())


def provider_headers(provider: str, config: SourceProviderConfig) -> dict[str, str]:
    email = config.contact_email or "research@hydralab.local"
    headers = {"User-Agent": USER_AGENT.format(email=email)}
    if provider == "crossref":
        headers["mailto"] = email
    key = config.api_keys.get(provider)
    if key:
        if provider == "semantic_scholar":
            headers["x-api-key"] = key
        elif provider == "core":
            headers["Authorization"] = f"Bearer {key}"
        else:
            headers["Authorization"] = f"Bearer {key}"
    return headers


def evaluate_pdf_download_policy(
    *,
    pdf_url: str | None,
    expected_size_bytes: int | None,
    automatic_download: bool,
    explicit_save_with_pdf: bool,
    allowed_domains: list[str],
    size_limit_bytes: int = LARGE_FILE_THRESHOLD_BYTES,
    storage_remaining_bytes: int | None = None,
) -> dict[str, Any]:
    if not pdf_url:
        return {"download": False, "reason": "no-open-access-pdf"}
    host = urlparse(pdf_url).hostname or ""
    if allowed_domains and not any(host == domain or host.endswith(f".{domain}") for domain in allowed_domains):
        return {"download": False, "reason": "domain-not-allowlisted"}
    if expected_size_bytes is not None and expected_size_bytes > size_limit_bytes:
        return {"download": False, "reason": "over-size-limit"}
    if storage_remaining_bytes is not None and expected_size_bytes is not None and expected_size_bytes > storage_remaining_bytes:
        return {"download": False, "reason": "storage-limit"}
    if explicit_save_with_pdf:
        return {"download": True, "reason": "explicit-save"}
    if automatic_download:
        return {"download": True, "reason": "automatic-open-access"}
    return {"download": False, "reason": "explicit-save-required"}


def result_from_dict(data: dict[str, Any]) -> DiscoveryResult:
    return DiscoveryResult(
        title=str(data.get("title") or "Untitled source"),
        authors=list(data.get("authors") or []),
        year=data.get("year"),
        venue=str(data.get("venue") or ""),
        doi=data.get("doi"),
        arxiv_id=data.get("arxiv_id"),
        openalex_id=data.get("openalex_id"),
        s2_id=data.get("s2_id"),
        url=data.get("url"),
        pdf_available=bool(data.get("pdf_available")),
        pdf_url=data.get("pdf_url"),
        expected_size_bytes=data.get("expected_size_bytes"),
        provider=str(data.get("provider") or "unknown"),
        retrieved_at=str(data.get("retrieved_at") or now_iso()),
        response_status=int(data.get("response_status") or 200),
        confidence=float(0.5 if data.get("confidence") in (None, "") else data["confidence"]),
        trust_level=str(data.get("trust_level") or TRUST_LEVEL_UNTRUSTED),
        query=str(data.get("query") or ""),
        duplicate_state=str(data.get("duplicate_state") or "unique"),
        abstract=str(data.get("abstract") or ""),
    )
