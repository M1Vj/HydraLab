"""Feature 01-11 (11d) — clean handoff exports + safe SQLite backup.

Covers @HL-EXPORT-01..06.
"""
import io
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hydra.app import create_app
from hydra.services.citations import bibtex_to_csl_json, ris_to_csl_json
from hydra.services.export import (
    build_project_zip,
    export_options,
    safe_sqlite_backup,
    to_bibtex,
    to_csl_json,
    to_ris,
)
from hydra.services.export.bundle import ExportOptions, scrub_secret_text, should_exclude


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    return TestClient(create_app())


_ATTENTION = {
    "id": "src1",
    "title": "Attention Is All You Need",
    "authors": ["Ashish Vaswani", "Noam Shazeer"],
    "year": "2017",
    "doi": "10.48550/arXiv.1706.03762",
    "url": "https://arxiv.org/abs/1706.03762",
}


# @HL-EXPORT-01 -------------------------------------------------------------
def test_hl_export_01_bibtex_includes_title_and_doi():
    bibtex = to_bibtex([_ATTENTION])
    assert "Attention Is All You Need" in bibtex
    assert "10.48550/arXiv.1706.03762" in bibtex
    assert bibtex.startswith("@article{")


def test_hl_export_01_csl_and_ris_are_valid():
    csl = json.loads(to_csl_json([_ATTENTION]))
    assert csl[0]["title"] == "Attention Is All You Need"
    assert csl[0]["DOI"] == "10.48550/arXiv.1706.03762"
    assert csl[0]["issued"]["date-parts"] == [[2017]]

    ris = to_ris([_ATTENTION])
    assert "TY  - JOUR" in ris
    assert "TI  - Attention Is All You Need" in ris
    assert "DO  - 10.48550/arXiv.1706.03762" in ris
    assert ris.strip().endswith("ER  -")


@pytest.mark.parametrize(("fmt", "parse"), [("csl", json.loads), ("bibtex", bibtex_to_csl_json), ("ris", ris_to_csl_json)])
def test_export_panel_round_trip_preserves_distinct_sources_and_metadata(tmp_path, monkeypatch, fmt, parse):
    client = _client(tmp_path, monkeypatch)
    bibtex = """@article{first,
  title = {Shared topic, first paper},
  author = {Doe, Jane and Smith, John},
  year = {2024}, journal = {Journal of Examples}, volume = {15}, number = {2},
  pages = {101-119}, abstract = {Two examples.}, doi = {10.1234/example.1},
  url = {https://example.org/first}
}
"""
    first = client.post("/api/sources/import", json={"format": "bibtex", "content": bibtex})
    assert first.status_code == 200
    original = first.json()["imported"][0]["csl_json"]
    other = {**original, "title": "Shared topic with } a stray brace", "DOI": "10.1234/example.2", "URL": "https://example.org/second"}
    second = client.post("/api/sources/import", json={"format": "csl-json", "content": json.dumps([other])})
    assert second.status_code == 200

    exported = client.post("/api/export/citations", json={"format": fmt, "source_ids": []})
    assert exported.status_code == 200
    exported_items = parse(exported.text)
    assert len({item["id"] for item in exported_items}) == 2
    if fmt == "bibtex":
        assert all(item["id"].startswith("doe2024shared") for item in exported_items)
    assert all(item["id"] for item in exported_items)

    reimported = client.post("/api/sources/import", json={"format": "csl-json" if fmt == "csl" else fmt, "content": exported.text})
    assert reimported.status_code == 200
    records = {row["doi"]: row["csl_json"] for row in reimported.json()["imported"]}
    assert len(records) == 2
    for expected in (original, other):
        actual = records[expected["DOI"]]
        for field in ("title", "author", "issued", "container-title", "volume", "issue", "page", "abstract", "DOI", "URL"):
            assert actual[field] == expected[field], field
        assert actual["author"] == [{"family": "Doe", "given": "Jane"}, {"family": "Smith", "given": "John"}]

    selected = client.post("/api/export/citations", json={"format": fmt, "source_ids": [original["id"]]})
    assert [item["DOI"] for item in parse(selected.text)] == [original["DOI"]]


def test_legacy_source_export_parses_names_and_keeps_available_metadata():
    legacy = {
        **_ATTENTION,
        "authors": "Doe, Jane and Smith, John; Marie Curie",
        "venue": "Journal of Examples",
        "volume": "3",
        "number": "2",
        "pages": "101-119",
        "abstract": "An example.",
    }

    item = json.loads(to_csl_json([legacy]))[0]

    assert item["author"] == [
        {"family": "Doe", "given": "Jane"},
        {"family": "Smith", "given": "John"},
        {"family": "Curie", "given": "Marie"},
    ]
    for field, source_field in (("container-title", "venue"), ("volume", "volume"), ("issue", "number"), ("page", "pages"), ("abstract", "abstract"), ("DOI", "doi"), ("URL", "url")):
        assert item[field] == legacy[source_field]


# @HL-EXPORT-02 -------------------------------------------------------------
def test_hl_export_02_project_zip_contains_only_selected_files(tmp_path):
    (tmp_path / "knowledge").mkdir()
    (tmp_path / "drafts").mkdir()
    (tmp_path / "knowledge" / "index.md").write_text("# Index\n")
    (tmp_path / "drafts" / "intro.md").write_text("# Intro\n")
    (tmp_path / "drafts" / "scratch.md").write_text("scratch\n")

    data = build_project_zip(tmp_path, selected_files=["knowledge/index.md", "drafts/intro.md"])
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert "knowledge/index.md" in names
    assert "drafts/intro.md" in names
    assert "drafts/scratch.md" not in names


# @HL-EXPORT-03 -------------------------------------------------------------
def test_hl_export_03_docx_slot_shows_setup_required(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    options = client.get("/api/export/options").json()
    docx = next(f for f in options["bundle_formats"] if f["id"] == "docx")
    assert docx["available"] is False
    assert docx["state"] == "setup required"


# @HL-EXPORT-04 -------------------------------------------------------------
def test_hl_export_04_clean_zip_excludes_caches_and_secrets(tmp_path, monkeypatch):
    (tmp_path / ".hydralab" / "cache").mkdir(parents=True)
    (tmp_path / ".hydralab" / "cache" / "vectors.bin").write_text("cache")
    (tmp_path / "knowledge").mkdir()
    (tmp_path / "knowledge" / "index.md").write_text("# Index\n")
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-livesecretkey1234567890\n")

    client = _client(tmp_path, monkeypatch)
    response = client.post("/api/export/project-zip", json={})
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    names = archive.namelist()
    assert "knowledge/index.md" in names
    assert not any(name.startswith(".hydralab/cache") for name in names)
    assert ".env" not in names
    blob = b"".join(archive.read(name) for name in names)
    assert b"sk-livesecretkey1234567890" not in blob


def test_hl_export_04_should_exclude_rules():
    assert should_exclude(".hydralab/cache/x.bin") is True
    assert should_exclude(".env") is True
    assert should_exclude(".git/config") is True
    assert should_exclude("work/chats/session.md") is True  # opt-in default off
    assert should_exclude("work/chats/session.md", ExportOptions(include_chats=True)) is False
    assert should_exclude("knowledge/index.md") is False


def test_hl_export_04_should_exclude_matches_nested_excluded_dirs():
    # Privacy audit H2: nested/submodule .git and vendored node_modules must be
    # excluded at ANY depth, not only when they are the first path segment.
    assert should_exclude("apps/web/.git/config") is True
    assert should_exclude("vendor/lib/node_modules/pkg/index.js") is True
    assert should_exclude("sub/proj/.venv/pyvenv.cfg") is True
    assert should_exclude("deep/nested/.hydralab/cache/x.bin") is True


def test_hl_export_04_scrub_secret_text_catches_quoted_embedded_and_pem():
    # Privacy audit H3: quoted, URL-embedded, Google and PEM-block secrets must be
    # redacted, not only bare whitespace-delimited tokens.
    samples = [
        '{"api_key":"sk-proj-abcdefgh1234567890"}',
        "url = https://x-access-token:ghp_abcdefghij0123456789abcd@github.com/o/r.git",
        "export KEY=AIzaSyA1234567890abcdefghij1234567890ABCDE",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nMIIabc123secretbody\n-----END OPENSSH PRIVATE KEY-----",
    ]
    for sample in samples:
        scrubbed = scrub_secret_text(sample)
        assert "[REDACTED-SECRET]" in scrubbed
    joined = scrub_secret_text("\n".join(samples))
    for leaked in ("sk-proj-abcdefgh", "ghp_abcdefghij", "AIzaSyA1234567890", "MIIabc123secretbody"):
        assert leaked not in joined


# @HL-EXPORT-06 -------------------------------------------------------------
def test_hl_export_06_sqlite_backup_during_write_opens_without_corruption(tmp_path):
    src = tmp_path / "hydra.db"
    conn = sqlite3.connect(str(src))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO t (v) VALUES ('a')")
    conn.commit()

    # Simulate a concurrent indexing write holding an open transaction.
    writer = sqlite3.connect(str(src))
    writer.execute("BEGIN")
    writer.execute("INSERT INTO t (v) VALUES ('mid-write')")

    dest = tmp_path / "backups" / "backup.db"
    result = safe_sqlite_backup(src, dest)
    writer.rollback()
    writer.close()
    conn.close()

    assert result["integrity_ok"] is True
    assert result["live_file_copied"] is False
    assert result["method"] == "sqlite-online-backup"
    verify = sqlite3.connect(str(dest))
    assert verify.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    verify.close()


# @HL-EXPORT-05 -------------------------------------------------------------
def test_hl_export_05_restore_reopens_and_rebuilds_index(tmp_path, monkeypatch):
    (tmp_path / "knowledge").mkdir()
    (tmp_path / "knowledge" / "note.md").write_text(
        "---\nnote_id: note-restore-1\ntitle: Restored Note\n---\n\n# Restored Note\n\nScaling laws.\n"
    )
    client = _client(tmp_path, monkeypatch)
    result = client.post("/api/restore", json={"reindex": True}).json()
    assert result["reopened"] is True
    assert any(step["step"] == "reindex" and step["status"] == "done" for step in result["progress"])
    assert "note-restore-1" in result["reindexed"]

    notes = client.get("/api/notes").json()["notes"]
    assert any(n["id"] == "note-restore-1" for n in notes)


def test_export_options_lists_citation_formats():
    options = export_options()
    assert set(options["citation_formats"]) == {"bibtex", "csl", "ris"}


def test_api_export_zip_scrubs_secrets_from_notes_and_metadata(tmp_path, monkeypatch):
    secret = "sk-proj-testsecret1234567890abcdef"
    client = _client(tmp_path, monkeypatch)
    created = client.post(
        "/api/notes",
        json={"title": "API Key Note", "body": f"Do not leak {secret} in exports."},
    )
    assert created.status_code == 200

    response = client.post("/api/export")
    assert response.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    note_files = [name for name in archive.namelist() if name.startswith("notes/")]
    assert note_files
    note_text = archive.read(note_files[0]).decode("utf-8")
    metadata_text = archive.read("metadata.json").decode("utf-8")
    assert secret not in note_text
    assert secret not in metadata_text
    assert "[REDACTED-SECRET]" in note_text
    assert "[REDACTED-SECRET]" in metadata_text

@pytest.mark.parametrize(("authors", "display", "bib", "ris"), [
    ([{"literal": "Example Research and Review Council"}],
     "Example Research and Review Council", "{Example Research and Review Council}",
     ["Example Research and Review Council"]),
    ([{"family": "Doe", "given": "Jane"}, {"literal": "Example Research and Review Council"}],
     "Doe, Jane; Example Research and Review Council", "Doe, Jane and {Example Research and Review Council}",
     ["Doe, Jane", "Example Research and Review Council"]),
    ([{"family": "Doe", "given": "Jane"}], "Doe, Jane", "Doe, Jane", ["Doe, Jane"]),
])
def test_csl_author_export_preserves_institutional_attribution(tmp_path, monkeypatch, authors, display, bib, ris):
    import bibtexparser
    import rispy

    client = _client(tmp_path, monkeypatch)
    item = {"id": "fictional", "type": "report", "title": "Fictional report", "author": authors,
            "issued": {"date-parts": [[2024]]}}
    result = client.post("/api/sources/import", json={"format": "csl-json", "content": json.dumps([item])})
    assert result.status_code == 200
    imported = result.json()["imported"][0]
    assert imported["authors"] == display
    assert imported["csl_json"]["author"] == authors

    for fmt in ("csl", "bibtex", "ris"):
        exported = client.post("/api/export/citations", json={"format": fmt, "source_ids": [imported["id"]]})
        assert exported.status_code == 200
        if fmt == "csl":
            assert json.loads(exported.text)[0]["author"] == authors
        elif fmt == "bibtex":
            assert bibtexparser.loads(exported.text).entries[0]["author"] == bib
        else:
            assert rispy.loads(exported.text)[0]["authors"] == ris
