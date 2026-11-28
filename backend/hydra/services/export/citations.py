"""Adapt stored sources to the canonical CSL-based citation serializers."""
from __future__ import annotations

import json
from typing import Any

from hydra.services.citations.formats import (
    CitationParseError,
    citation_key,
    csl_json_to_bibtex,
    csl_json_to_ris,
    issued_from_year,
    parse_citation_authors,
)

CITATION_FORMATS: tuple[str, ...] = ("bibtex", "csl", "ris")


def _source_to_csl(source: dict[str, Any]) -> dict[str, Any]:
    canonical = source.get("csl_json")
    if isinstance(canonical, dict) and canonical:
        return {**canonical, "id": canonical.get("id") or source.get("id") or citation_key(canonical)}

    item: dict[str, Any] = {
        "type": source.get("source_type") or "article-journal",
        "title": source.get("title") or "Untitled",
    }
    authors = source.get("authors")
    if isinstance(authors, list):
        authors = " and ".join(str(author) for author in authors if author)
    if isinstance(authors, str) and authors.strip():
        item["author"] = parse_citation_authors(authors.replace(";", " and "))
    if issued := issued_from_year(source.get("year")):
        item["issued"] = issued
    for field, csl_field in (
        ("venue", "container-title"),
        ("journal", "container-title"),
        ("publisher", "publisher"),
        ("volume", "volume"),
        ("number", "issue"),
        ("pages", "page"),
        ("abstract", "abstract"),
        ("doi", "DOI"),
        ("url", "URL"),
    ):
        if source.get(field):
            item[csl_field] = source[field]
    item["id"] = source.get("citation_key") or source.get("id") or citation_key(item)
    return item


def to_bibtex(sources: list[dict[str, Any]]) -> str:
    items = []
    for source in sources:
        item = _source_to_csl(source)
        items.append({**item, "id": source.get("citation_key") or citation_key(item)})
    return csl_json_to_bibtex(items)


def to_csl_json(sources: list[dict[str, Any]]) -> str:
    return json.dumps([_source_to_csl(source) for source in sources], sort_keys=True, indent=2)


def to_ris(sources: list[dict[str, Any]]) -> str:
    return csl_json_to_ris([_source_to_csl(source) for source in sources])


def serialize_citations(sources: list[dict[str, Any]], fmt: str) -> str:
    fmt = fmt.lower()
    if fmt in {"bibtex", "bib"}:
        return to_bibtex(sources)
    if fmt == "ris":
        return to_ris(sources)
    if fmt in {"csl", "csl-json", "csl_json", "csljson", "json"}:
        return to_csl_json(sources)
    raise CitationParseError(f"Unsupported export format: {fmt}")
