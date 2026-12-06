"""An identifier refresh must choose matching metadata, not a top search hit."""

import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hydra.services.discovery.base import SourceProviderConfig, result_from_dict
from hydra.services.discovery.cache import DiscoveryCache
from hydra.services.discovery.coordinator import DiscoveryCoordinator
from hydra.services.discovery.providers.adapters import HttpJsonProvider


class RankedProvider(HttpJsonProvider):
    name = "synthetic"

    def __init__(self, candidates):
        self.candidates = candidates

    async def search(self, query, config):
        return self.candidates


def lookup(identifier, *results):
    return asyncio.run(RankedProvider(results).fetch_by_id(identifier, SourceProviderConfig()))


class DiscoveryIdMatchTests(unittest.TestCase):
    def test_lookup_selects_exact_doi_after_wrong_top_hit(self):
        wrong = result_from_dict({"title": "different", "doi": "10.5555/other"})
        right = result_from_dict({"title": "matching", "doi": "10.5555/example"})
        self.assertIs(lookup("https://doi.org/10.5555/EXAMPLE", wrong, right), right)
        self.assertIs(lookup("doi:10.5555/example", wrong, right), right)

    def test_lookup_without_matching_id_returns_nothing(self):
        wrong = result_from_dict({"title": "matching words", "doi": "10.5555/other"})
        self.assertIsNone(lookup("10.5555/missing", wrong))
        self.assertIsNone(lookup("matching words", wrong))
        self.assertIsNone(lookup(" ", wrong))

    def test_lookup_preserves_versioned_arxiv_identity(self):
        v2 = result_from_dict({"arxiv_id": "2601.01234v2"})
        v1 = result_from_dict({"arxiv_id": "2601.01234v1"})
        self.assertIs(lookup("arXiv:2601.01234v1", v2, v1), v1)
        self.assertIsNone(lookup("arXiv:2601.01234v1", v2))

    def test_lookup_matches_provider_and_internal_ids(self):
        wrong = result_from_dict({"doi": "10.5555/wrong", "openalex_id": "W111"})
        right = result_from_dict({"doi": "10.5555/right", "openalex_id": "W222", "s2_id": "example-id"})
        self.assertIs(lookup("https://openalex.org/W222", wrong, right), right)
        self.assertIs(lookup("s2:example-id", wrong, right), right)
        self.assertIs(lookup(right.id, wrong, right), right)

    def test_lookups_never_match_across_namespaces(self):
        s2 = result_from_dict({"s2_id": "W222"})
        oa = result_from_dict({"openalex_id": "W222"})
        for order in ((s2, oa), (oa, s2)):
            self.assertIs(lookup("https://openalex.org/W222", *order), oa)
            self.assertIs(lookup("openalex:W222", *order), oa)
            self.assertIs(lookup("s2:W222", *order), s2)
        self.assertIsNone(lookup("https://openalex.org/W222", s2))

    def test_urls_and_opaque_ids_preserve_case(self):
        low = result_from_dict({"url": "https://example.org/papera", "s2_id": "handle"})
        high = result_from_dict({"url": "https://example.org/PaperA", "s2_id": "Handle"})
        self.assertIs(lookup("HTTPS://EXAMPLE.ORG/PaperA", low, high), high)
        self.assertIs(lookup("s2:Handle", low, high), high)
        self.assertIsNone(lookup("https://example.org/PaperA", low))

    def test_doi_only_folds_ascii_and_decodes_resolver_path_once(self):
        low = result_from_dict({"doi": "10.5555/å#foo"})
        high = result_from_dict({"doi": "10.5555/Å#FOO"})
        self.assertIs(lookup("https://doi.org/10.5555/%C3%85%23foo", low, high), high)
        self.assertIsNone(lookup("10.5555/Å#FOO", low))
        self.assertIsNone(lookup("https://doi.org/10.5555/%C3%85%ZZfoo", high))
        self.assertIsNone(lookup("https://doi.org/10.5555/%C3%85%2523foo", high))

    def test_internal_arxiv_id_stays_unresolved_when_versions_collide(self):
        v1 = result_from_dict({"arxiv_id": "2601.01234v1"})
        v2 = result_from_dict({"arxiv_id": "2601.01234v2"})
        self.assertEqual(v1.id, v2.id)
        self.assertIsNone(lookup(v1.id, v1, v2))
        self.assertIsNone(lookup(v1.id, v2, v1))
        self.assertIs(lookup("arXiv:2601.01234v1", v2, v1), v1)

    def test_ambiguous_result_does_not_update_refresh_cache(self):
        v1 = result_from_dict({"title": "saved v1", "arxiv_id": "2601.01234v1", "provider": "synthetic"})
        v2 = result_from_dict({"title": "unwanted v2", "arxiv_id": "2601.01234v2", "provider": "synthetic"})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.sqlite"
            cache = DiscoveryCache(db_path=path)
            cache.set_query("synthetic", "query", [v1, v2])
            coordinator = DiscoveryCoordinator(providers=[RankedProvider([v2, v1])], cache=cache)
            response = asyncio.run(coordinator.refresh(v1.id, "query"))
            self.assertIsNone(response["result"])
            reopened = DiscoveryCache(db_path=path)
            self.assertEqual(reopened.get_result(v1.id)[0].title, "unwanted v2")
            self.assertEqual([r.title for r in reopened.get_query("synthetic", "query")[0]], ["saved v1", "unwanted v2"])

    def test_saved_version_controls_refresh_regardless_of_provider_order(self):
        v1 = result_from_dict({"title": "saved v1", "arxiv_id": "2601.01234v1", "doi": "10.5555/shared"})
        v2 = result_from_dict({"title": "incoming v2", "arxiv_id": "2601.01234v2", "doi": "10.5555/shared"})
        fresh_v1 = result_from_dict({"title": "fresh v1", "arxiv_id": "2601.01234v1", "doi": "10.5555/shared"})
        for order in ((v2,), (v2, fresh_v1), (fresh_v1, v2)):
            with self.subTest(order=[item.title for item in order]), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "cache.sqlite"
                providers = [RankedProvider([result]) for result in order]
                for i, provider in enumerate(providers):
                    provider.name = f"synthetic-{i}"
                DiscoveryCache(db_path=path).set_query(providers[0].name, "query", [v1])
                cache = DiscoveryCache(db_path=path)
                coordinator = DiscoveryCoordinator(providers=providers, cache=cache)
                response = asyncio.run(coordinator.refresh(v1.id, "query"))
                reopened = DiscoveryCache(db_path=path)
                if fresh_v1 in order:
                    self.assertEqual(response["result"]["title"], "fresh v1")
                    self.assertEqual(reopened.get_result(v1.id)[0].title, "fresh v1")
                else:
                    self.assertIsNone(response["result"])
                    self.assertEqual(reopened.get_result(v1.id)[0].title, "saved v1")
                self.assertEqual([r.title for r in reopened.get_query(providers[0].name, "query")[0]], ["saved v1"])

    def test_internal_refresh_without_query_identity_does_not_contact_provider(self):
        candidate = result_from_dict({"arxiv_id": "2601.01234v2"})
        provider = RankedProvider([candidate])
        with tempfile.TemporaryDirectory() as directory:
            cache = DiscoveryCache(db_path=Path(directory) / "cache.sqlite")
            cache.set_query(provider.name, "another query", [candidate])
            coordinator = DiscoveryCoordinator(providers=[provider], cache=cache)
            with patch.object(provider, "search", wraps=provider.search) as search:
                response = asyncio.run(coordinator.refresh(f"record:{candidate.id}", "query"))
                search.assert_not_awaited()
            self.assertIsNone(response["result"])

    def test_expired_persisted_query_can_anchor_refresh_without_becoming_fresh(self):
        original = result_from_dict({"arxiv_id": "2601.01234v1"})
        provider = RankedProvider([original])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.sqlite"
            with patch("hydra.services.discovery.cache.time.time", return_value=1000):
                DiscoveryCache(db_path=path, ttl_seconds=10).set_query(provider.name, "query", [original])
            cache = DiscoveryCache(db_path=path, ttl_seconds=10)
            with patch("hydra.services.discovery.cache.time.time", return_value=1020):
                self.assertIsNone(cache.get_query(provider.name, "query")[0])
                result = asyncio.run(DiscoveryCoordinator(providers=[provider], cache=cache).refresh(original.id, "query"))
                self.assertEqual(result["result"]["arxiv_id"], "2601.01234v1")
                self.assertIsNone(cache.get_query(provider.name, "query")[0])
