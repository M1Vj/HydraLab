"""An identifier refresh must choose matching metadata, not a top search hit."""

import asyncio
import unittest

from hydra.services.discovery.base import SourceProviderConfig, result_from_dict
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
