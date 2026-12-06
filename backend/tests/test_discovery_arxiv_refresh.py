"""Exercise the real arXiv adapter with a realistic offline Atom response."""

import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from hydra.services.discovery.base import SourceProviderConfig, result_from_dict
from hydra.services.discovery.cache import DiscoveryCache
from hydra.services.discovery.coordinator import DiscoveryCoordinator
from hydra.services.discovery.providers.adapters import ArxivProvider


def atom_response(paper_id, title):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>http://arxiv.org/abs/{paper_id}</id>
        <title>{title}</title><published>2026-01-01T00:00:00Z</published>
        <author><name>Example Author</name></author><summary>Example abstract</summary>
      </entry>
    </feed>"""


class ArxivRefreshTests(unittest.TestCase):
    def run_case(self, paper, previously_cached=False):
        requested = []
        real_client = httpx.AsyncClient

        def mock_response(request):
            requested.append(request.url)
            candidate = paper + ("v2" if len(requested) == 2 else "v1")
            return httpx.Response(200, text=atom_response(candidate, f"Paper {candidate}"))

        transport = httpx.MockTransport(mock_response)

        def client(**kwargs):
            return real_client(transport=transport, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch("hydra.research.httpx.AsyncClient", side_effect=client):
            path = Path(directory) / "cache.sqlite"
            provider = ArxivProvider()
            cache = DiscoveryCache(db_path=path)
            if previously_cached:
                old = result_from_dict({
                    "arxiv_id": "2601.01234", "url": "http://arxiv.org/abs/2601.01234v1",
                    "title": "Paper 2601.01234v1", "provider": "arxiv",
                })
                cache.set_query(provider.name, "sample", [old])
                asyncio.run(provider.search("sample", SourceProviderConfig()))
                source_id = old.id
            else:
                response = DiscoveryCoordinator(providers=[provider], cache=cache).search_sync("sample")
                source_id = response["results"][0]["id"]
            coordinator = DiscoveryCoordinator(providers=[provider], cache=DiscoveryCache(db_path=path))
            wrong = coordinator.refresh_sync(source_id, "sample")
            after_wrong = DiscoveryCache(db_path=path).get_result(source_id)[0]
            right = coordinator.refresh_sync(source_id, "sample")

        self.assertIsNone(wrong["result"])
        self.assertEqual(after_wrong.title, f"Paper {paper}v1")
        self.assertEqual(right["result"]["arxiv_id"], paper + "v1")
        self.assertEqual(requested[0].params.get("search_query"), "all:sample")
        for request in requested[1:]:
            self.assertEqual(request.params.get("id_list"), paper + "v1")
            self.assertNotIn("search_query", request.params)

    def test_atom_version_survives_cache_and_exact_refresh(self):
        self.run_case("2601.01234")

    def test_legacy_atom_archive_is_kept_in_exact_request(self):
        self.run_case("hep-th/9901001")

    def test_preexisting_versionless_cache_uses_retained_atom_url(self):
        self.run_case("2601.01234", previously_cached=True)

    def test_explicit_arxiv_url_uses_the_same_version_across_http_and_https(self):
        requests = []
        real_client = httpx.AsyncClient

        def mock_response(request):
            requests.append(request.url)
            return httpx.Response(200, text=atom_response("2601.01234v1", "Exact version"))

        with tempfile.TemporaryDirectory() as directory, patch(
            "hydra.research.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(mock_response), **kwargs),
        ):
            cache = DiscoveryCache(db_path=Path(directory) / "cache.sqlite")
            coordinator = DiscoveryCoordinator(providers=[ArxivProvider()], cache=cache)
            response = coordinator.refresh_sync("https://arxiv.org/abs/2601.01234v1", "sample")

        self.assertEqual(response["result"]["title"], "Exact version")
        self.assertEqual(requests[0].params.get("id_list"), "2601.01234v1")
