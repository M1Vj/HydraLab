from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hydra.services.discovery import cache as cache_module
from hydra.services.discovery.base import DiscoveryResult


HOST = "https://example.test"
PROVIDER = "s2"
NOW = 1700000000.125
TTL = 10


def sample(path, title):
    return DiscoveryResult(
        title=title, authors=[], year=None, venue="", doi=None, arxiv_id=None,
        openalex_id=None, s2_id=None, url=HOST + path, pdf_available=False,
        pdf_url=None, expected_size_bytes=None, provider=PROVIDER, retrieved_at="",
        response_status=200, confidence=1,
    )


def key(path):
    return f"{PROVIDER}:id:{HOST}{path}"


class ExactUrlCacheTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(folder) / "test.sqlite"
        self.clock = SimpleNamespace(time=lambda: NOW)
        self.enterContext(patch.object(cache_module, "time", self.clock))

    def at(self, seconds):
        self.clock.time = lambda: NOW + seconds

    def open(self, *, persist=True):
        return cache_module.DiscoveryCache(TTL, db_path=self.db, persist=persist)

    def test_distinct_path_query_fragment_case_in_both_insertion_orders(self):
        for l, r in (("/PartA", "/parta"), ("/paper?name=A", "/paper?name=a"),
                     ("/paper#PartA", "/paper#parta")):
            for first, second in ((l, r), (r, l)):
                for persist in (False, True):
                    with self.subTest(first=first, second=second, persist=persist):
                        warm = self.open(persist=persist)
                        warm.clear()
                        warm.set_result(PROVIDER, "query", sample(first, "first"))
                        warm.set_result(PROVIDER, "query", sample(second, "second"))
                        readers = (warm, self.open()) if persist else (warm,)
                        for reader in readers:
                            self.assertEqual(reader.get_result(key(first))[0].title, "first")
                            self.assertEqual(reader.get_result(key(second))[0].title, "second")

    def test_fresh_rollback_alias_wins_only_if_exact(self):
        path = "/PartA"
        legacy_key = key(path).lower()
        for legacy in (sample(path, "rollback"), sample(path.lower(), "distinct")):
            with self.subTest(legacy=legacy.url):
                self.at(0)
                warm = self.open()
                warm.clear()
                warm.set_result(PROVIDER, "typed", sample(path, "typed"))
                self.at(1)
                # Recreate the row written by the pre-upgrade cache, without migration.
                warm._store_entry(legacy_key, PROVIDER, "legacy", legacy.url, [legacy], NOW + 1)
                cold = self.open()
                saved = self.db.read_bytes()
                for reader in (warm, cold):
                    self.at(2)
                    exact, _ = reader.get_result(key(path))
                    self.assertEqual(exact.title, "rollback" if legacy.url.endswith(path) else "typed")
                    self.at(10.25)
                    exact, _ = reader.get_result(key(path))
                    self.assertEqual(exact.title if exact else None,
                                     "rollback" if legacy.url.endswith(path) else None)
                    self.assertEqual(self.db.read_bytes(), saved)

    def test_expiry_precision_in_memory_and_after_reopen(self):
        path = "/PartA"
        writer = self.open()
        writer.set_result(PROVIDER, "query", sample(path, "exact"))
        cold = self.open()
        saved = self.db.read_bytes()
        for age in (9.75, 10, 10.000001, 10.25, 10.999):
            self.at(age)
            for reader in (writer, cold):
                with self.subTest(age=age, reader=reader is writer):
                    result, shown_age = reader.get_result(key(path))
                    self.assertEqual(result is not None, age <= TTL)
                    if result:
                        self.assertEqual(shown_age, int(age))
                    self.assertEqual(reader.get_result(key(path.lower())), (None, None))
                    self.assertEqual(self.db.read_bytes(), saved)

    def test_new_url_write_preserves_existing_legacy_row(self):
        prior = sample("/PartA", "legacy")
        legacy_key = key("/PartA").lower()
        cache = self.open()
        cache._store_entry(legacy_key, PROVIDER, "legacy", prior.url, [prior], NOW)
        def row():
            with closing(sqlite3.connect(self.db)) as con:
                return con.execute(
                    "select * from discovery_cache_entries where cache_key = ?", (legacy_key,),
                ).fetchone()
        original = row()
        self.at(1)
        cache.set_result(PROVIDER, "typed", sample("/parta", "typed"))
        self.assertEqual(row(), original)
        self.assertEqual(self.open().get_result(key("/PartA"))[0].title, "legacy")
        self.assertEqual(self.open().get_result(key("/parta"))[0].title, "typed")

    def test_tie_prefers_typed_and_reads_both_aliases_with_one_connection(self):
        path = "/PartA"
        warm = self.open()
        warm.set_result(PROVIDER, "typed", sample(path, "typed"))
        # A roll-back can leave both alias formats for one URL.
        legacy = sample(path, "legacy")
        warm._store_entry(key(path).lower(), PROVIDER, "legacy", legacy.url, [legacy], NOW)
        reopened = self.open()
        for reader in (warm, reopened):
            with self.subTest(reopened=reader is reopened):
                with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                    self.assertEqual(reader.get_result(key(path))[0].title, "typed")
                    connect.assert_called_once_with(self.db)

        # Both instances see the replacement from a different writer.
        self.at(1)
        warm._store_entry(key(path).lower(), PROVIDER, "legacy", legacy.url, [legacy], NOW + 1)
        for reader in (warm, reopened):
            self.assertEqual(reader.get_result(key(path))[0].title, "legacy")
