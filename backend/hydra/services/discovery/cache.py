from __future__ import annotations

from contextlib import closing
import time
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from hydra.database.session import get_db_url
from hydra.services.discovery.base import DiscoveryResult, _lookup_key, query_hash, result_from_dict


@dataclass
class CacheEntry:
    results: list[DiscoveryResult]
    created_at: float


class DiscoveryCache:
    def __init__(self, ttl_seconds: int = 24 * 60 * 60, db_path: Path | None = None, persist: bool | None = None):
        self.ttl_seconds = ttl_seconds
        self.db_path = db_path or _db_path_from_url(get_db_url())
        self.persist = (db_path is not None) if persist is None else persist
        self._query_entries: dict[str, CacheEntry] = {}
        self._result_entries: dict[str, CacheEntry] = {}
        if self.persist:
            self._ensure_table()

    def query_key(self, provider: str, query: str) -> str:
        return f"{provider}:query:{query_hash(query)}"

    def get_query(self, provider: str, query: str) -> tuple[list[DiscoveryResult] | None, int | None]:
        entry = self._query_entries.get(self.query_key(provider, query))
        if not entry:
            entry = self._load_query(provider, query)
            if entry is None:
                return None, None
            self._query_entries[self.query_key(provider, query)] = entry
        age = int(time.time() - entry.created_at)
        if age > self.ttl_seconds:
            return None, age
        return entry.results, age

    def set_query(self, provider: str, query: str, results: list[DiscoveryResult]) -> None:
        now = time.time()
        key = self.query_key(provider, query)
        entry = CacheEntry(results=results, created_at=now)
        self._query_entries[key] = entry
        self._store_entry(key, provider, query_hash(query), None, results, now)
        for result in results:
            self._set_result(provider, query, result, now)

    def set_result(self, provider: str, query: str, result: DiscoveryResult) -> None:
        """Cache identifier metadata without replacing a complete query result set."""
        self._set_result(provider, query, result, time.time())

    def _set_result(self, provider: str, query: str, result: DiscoveryResult, now: float) -> None:
        result_entry = CacheEntry(results=[result], created_at=now)
        self._result_entries[result.id] = result_entry
        self._store_entry(result.id, provider, query_hash(query), result.id, [result], now)
        for exact in filter(None, [result.doi, result.arxiv_id, result.openalex_id, result.s2_id]):
            exact_key = f"{provider}:id:{exact}".lower()
            self._result_entries[exact_key] = result_entry
            self._store_entry(exact_key, provider, query_hash(query), str(exact), [result], now)

        if alias := _url_result_alias(provider, result.url):
            self._result_entries[alias] = result_entry
            self._store_entry(alias, provider, query_hash(query), result.url, [result], now)

    def get_result(self, identifier: str) -> tuple[DiscoveryResult | None, int | None]:
        provider, sep, value = identifier.partition(":id:")
        url_request = value if sep and value.lower().startswith(("http://", "https://")) else None
        if url_request:
            return self._get_exact_url_result(provider, identifier, url_request)
        entry = self._result_entries.get(identifier) or self._result_entries.get(identifier.lower())
        if not entry:
            entry = self._load_result(identifier)
            if entry is None:
                return None, None
            self._result_entries[identifier] = entry
        age = int(time.time() - entry.created_at)
        if age > self.ttl_seconds:
            return None, age
        return entry.results[0], age

    def _get_exact_url_result(self, provider: str, legacy: str, url: str) -> tuple[DiscoveryResult | None, int | None]:
        alias = _url_result_alias(provider, url)
        if alias is None:
            return None, None
        now = time.time()
        # Rollback may regenerate a legacy alias after the typed entry was
        # cached. Consider both fresh, exact records without modifying SQLite.
        legacy_key = legacy.lower()
        persisted = self._load_url_keys(alias, legacy_key)
        candidates = (
            self._result_entries.get(alias),
            persisted.get(alias),
            self._result_entries.get(legacy_key),
            persisted.get(legacy_key),
        )
        match = max(
            (
                entry for entry in candidates
                if entry is not None
                and entry.results
                and now - entry.created_at <= self.ttl_seconds
                and _url_result_alias(provider, entry.results[0].url) == alias
            ),
            key=lambda entry: entry.created_at,
            default=None,
        )
        if match is None:
            return None, None
        return match.results[0], int(now - match.created_at)

    def clear(self) -> None:
        self._query_entries.clear()
        self._result_entries.clear()
        if self.persist:
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute("delete from discovery_cache_entries")
                conn.commit()

    def _ensure_table(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                create table if not exists discovery_cache_entries (
                    cache_key text primary key,
                    provider text not null,
                    query_hash text not null,
                    identifier text,
                    payload_json text not null,
                    created_at datetime not null,
                    expires_at datetime not null
                )
                """
            )
            conn.execute("create index if not exists ix_discovery_cache_provider on discovery_cache_entries(provider)")
            conn.execute("create index if not exists ix_discovery_cache_query_hash on discovery_cache_entries(query_hash)")
            conn.execute("create index if not exists ix_discovery_cache_identifier on discovery_cache_entries(identifier)")
            conn.commit()

    def _store_entry(
        self,
        cache_key: str,
        provider: str,
        qhash: str,
        identifier: str | None,
        results: list[DiscoveryResult],
        created_at: float,
    ) -> None:
        if not self.persist:
            return
        expires_at = created_at + self.ttl_seconds
        payload = json.dumps([result.to_dict() for result in results], sort_keys=True)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                insert or replace into discovery_cache_entries
                (cache_key, provider, query_hash, identifier, payload_json, created_at, expires_at)
                values (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    provider,
                    qhash,
                    identifier,
                    payload,
                    datetime.fromtimestamp(created_at, timezone.utc).isoformat(),
                    datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
                ),
            )
            conn.commit()

    def _load_query(self, provider: str, query: str) -> CacheEntry | None:
        return self._load_key(self.query_key(provider, query))

    def _load_result(self, identifier: str) -> CacheEntry | None:
        return self._load_key(identifier) or self._load_key(identifier.lower())

    def _load_key(self, cache_key: str) -> CacheEntry | None:
        if not self.persist or not self.db_path.exists():
            return None
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                "select payload_json, created_at, expires_at from discovery_cache_entries where cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        expires_at = datetime.fromisoformat(row[2]).timestamp()
        if time.time() > expires_at:
            return None
        created_at = datetime.fromisoformat(row[1]).timestamp()
        return CacheEntry(results=[result_from_dict(item) for item in json.loads(row[0])], created_at=created_at)

    def _load_url_keys(self, alias: str, legacy: str) -> dict[str, CacheEntry]:
        if not self.persist or not self.db_path.exists():
            return {}
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute(
                "select cache_key, payload_json, created_at, expires_at "
                "from discovery_cache_entries where cache_key in (?, ?)",
                (alias, legacy),
            ).fetchall()
        now = time.time()
        return {
            key: CacheEntry(
                results=[result_from_dict(item) for item in json.loads(payload)],
                created_at=datetime.fromisoformat(created).timestamp(),
            )
            for key, payload, created, expires in rows
            if now <= datetime.fromisoformat(expires).timestamp()
        }


def _url_result_alias(provider: str, url: str | None) -> str | None:
    key = _lookup_key(url, "url")
    return f"{provider.lower()}:url-id-v2:{key[1]}" if key else None


def _db_path_from_url(db_url: str) -> Path:
    prefix = "sqlite+aiosqlite:///"
    if db_url.startswith(prefix):
        return Path(db_url.removeprefix(prefix))
    return Path(".hydra") / "hydra.db"
