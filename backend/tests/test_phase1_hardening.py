import json
import os
import sqlite3
import tomllib
from pathlib import Path

import keyring.core
import pytest
from fastapi.testclient import TestClient
from keyring.backends.fail import Keyring as FailingKeyring

from hydra.app import create_app
from hydra.research import _safe_parse_xml, normalize_arxiv_entry, normalize_openalex_work, normalize_unpaywall_work
from hydra.settings.consent import ConsentGates
from hydra.settings.indexing import resolve_indexing_policy
from hydra.settings.secrets import InMemorySecretStore, KeyringSecretStore, ProviderSecretService
from hydra.settings.toml_config import REQUIRED_SETTINGS_SECTIONS, SettingsValidationError, default_settings, load_settings, save_settings
from hydra.storage.project import create_project
from hydra.storage.runtime import BackendRuntime, choose_bind_host


def test_normalizes_openalex_arxiv_and_unpaywall_sources():
    openalex = normalize_openalex_work(
        {
            "id": "https://openalex.org/W123",
            "title": "PaperQA",
            "publication_year": 2023,
            "doi": "https://doi.org/10.48550/arxiv.2312.07559",
            "authorships": [{"author": {"display_name": "A. Author"}}],
            "abstract_inverted_index": {"retrieval": [0], "works": [1]},
        }
    )
    arxiv = normalize_arxiv_entry(
        {
            "id": "2312.07559v1",
            "title": "PaperQA: Retrieval-Augmented Generative Agent",
            "authors": ["Jakub Lala", "Sam Cox"],
            "published": "2023-12-12T00:00:00Z",
            "summary": "Agentic retrieval over papers.",
            "url": "https://arxiv.org/abs/2312.07559",
        }
    )
    unpaywall = normalize_unpaywall_work(
        {
            "doi": "10.1038/example",
            "title": "Open access work",
            "year": 2024,
            "z_authors": [{"given": "Ada", "family": "Lovelace"}],
            "best_oa_location": {"url_for_pdf": "https://example.test/paper.pdf"},
        }
    )

    assert openalex["id"] == "openalex_W123"
    assert openalex["abstract"] == "retrieval works"
    assert arxiv["id"] == "arxiv_2312.07559"
    assert arxiv["kind"] == "preprint"
    assert unpaywall["id"] == "unpaywall_10_1038_example"
    assert unpaywall["url"] == "https://example.test/paper.pdf"


def test_safe_parse_xml_rejects_entity_bomb_and_oversized_but_parses_atom():
    billion_laughs = (
        '<?xml version="1.0"?>\n'
        '<!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
        "<feed>&lol2;</feed>"
    )
    with pytest.raises(ValueError):
        _safe_parse_xml(billion_laughs)

    with pytest.raises(ValueError):
        _safe_parse_xml("<feed>" + ("a" * 5_000_001) + "</feed>")

    root = _safe_parse_xml(
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>ok</title></entry></feed>'
    )
    assert root.tag.endswith("feed")


def test_evidence_records_claim_support_and_review_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())

    source = client.post("/api/sources/search", json={"query": "paperqa"}).json()["sources"][0]
    claim = client.post("/api/claims", json={"text": "PaperQA supports cited scientific answers."}).json()
    response = client.post(
        "/api/evidence",
        json={
            "claim_id": claim["id"],
            "source_id": source["id"],
            "passage": "PaperQA is a retrieval-augmented agent for scientific research.",
            "support": "supported",
            "confidence": 0.86,
        },
    )

    assert response.status_code == 200
    evidence = response.json()
    assert evidence["support"] == "supported"
    assert evidence["review_status"] == "needs_review"

    listed = client.get("/api/evidence").json()["evidence"]
    assert listed[0]["claim_id"] == claim["id"]
    assert listed[0]["source_title"]


def test_settings_persist_without_storing_secret_values_and_export_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())

    saved = client.put(
        "/api/settings/provider",
        json={
            "provider": "openai",
            "model": "gpt-5.1",
            "api_key": "sk-secret-value",
            "api_key_ref": "env:OPENAI_API_KEY",
        },
    ).json()

    assert saved["provider"] == "openai"
    assert saved["api_key_ref"] == "env:OPENAI_API_KEY"
    assert "sk-secret-value" not in json.dumps(saved)

    settings = client.get("/api/settings").json()["provider_settings"]
    assert settings[0]["model"] == "gpt-5.1"
    assert "sk-secret-value" not in json.dumps(settings)

    client.post("/api/tasks", json={"title": "Trace task", "column": "review"})
    export = client.get("/api/export/workspace").json()
    assert export["provider_settings"][0]["api_key_ref"] == "env:OPENAI_API_KEY"
    assert export["tasks"][0]["title"] == "Trace task"


def test_hl_core_05_settings_round_trip_preserves_unknown_keys_and_requires_tables(tmp_path):
    settings_path = tmp_path / "settings.toml"
    settings = {section: {} for section in REQUIRED_SETTINGS_SECTIONS}
    settings["schema"] = {"version": 1, "hydralab_version": "0.1.0"}
    settings["workspace"]["experimental_panels"] = ["graph", "timeline"]
    save_settings(settings_path, settings)

    loaded = load_settings(settings_path)
    save_settings(settings_path, loaded.data)
    reloaded = load_settings(settings_path)

    assert set(REQUIRED_SETTINGS_SECTIONS).issubset(reloaded.data)
    assert reloaded.data["workspace"]["experimental_panels"] == ["graph", "timeline"]

    invalid = tmp_path / "invalid.toml"
    invalid.write_text('privacy = "disabled"\n')

    with pytest.raises(SettingsValidationError, match=r"\[privacy\]"):
        load_settings(invalid)


def test_settings_api_migrates_and_persists_missing_updater(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path / "db"))
    monkeypatch.setenv("HYDRALAB_APP_DATA_ROOT", str(tmp_path))
    settings_path = tmp_path / "settings.toml"
    older = default_settings()
    del older["updater"]
    older["workspace"]["experimental_panels"] = ["graph"]
    save_settings(settings_path, older, validate=False)

    response = TestClient(create_app()).get("/api/settings")

    assert response.status_code == 200
    assert response.json()["global_settings"]["updater"] == default_settings()["updater"]
    assert tomllib.loads(settings_path.read_text())["workspace"]["experimental_panels"] == ["graph"]
    assert tomllib.loads(settings_path.read_text())["updater"] == default_settings()["updater"]


def test_settings_api_preserves_corrupt_toml_and_recovers_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path / "db"))
    monkeypatch.setenv("HYDRALAB_APP_DATA_ROOT", str(tmp_path))
    settings_path = tmp_path / "settings.toml"
    corrupt = b'[workspace]\ntheme = "truncated'
    settings_path.write_bytes(corrupt)

    client = TestClient(create_app())
    response = client.get("/api/settings")

    assert response.status_code == 200
    assert response.json()["global_settings"] == default_settings()
    assert tomllib.loads(settings_path.read_text()) == default_settings()
    assert client.get("/api/settings").status_code == 200
    [backup] = tmp_path.glob("settings.toml.corrupt-*")
    assert backup.name.endswith("Z")
    assert backup.read_bytes() == corrupt


def test_settings_save_syncs_temp_and_preserves_previous_file_if_replace_fails(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.toml"
    previous = default_settings()
    save_settings(settings_path, previous)
    new_settings = {**previous, "workspace": {"theme": "dark"}}
    real_fsync = os.fsync
    real_replace = os.replace
    calls = []

    def fsync(fd):
        calls.append("fsync")
        real_fsync(fd)

    def replace(source, destination):
        calls.append("replace")
        assert Path(source).parent == Path(destination).parent == tmp_path
        assert tomllib.loads(Path(source).read_text()) == new_settings
        assert tomllib.loads(settings_path.read_text()) == previous
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        save_settings(settings_path, new_settings)
    assert calls == ["fsync", "replace"]
    assert tomllib.loads(settings_path.read_text()) == previous
    assert list(tmp_path.iterdir()) == [settings_path]

    monkeypatch.setattr(os, "replace", real_replace)
    save_settings(settings_path, new_settings)
    assert tomllib.loads(settings_path.read_text()) == new_settings
    assert list(tmp_path.iterdir()) == [settings_path]


@pytest.fixture
def failed_keyring(monkeypatch):
    monkeypatch.setattr(keyring.core, "_keyring_backend", FailingKeyring())
    return KeyringSecretStore()


def test_unavailable_keyring_has_no_secret_and_rejects_mutations(failed_keyring):
    from hydra.settings.secrets import SecretStoreError

    store = failed_keyring
    assert store.get_password("hydralab/openai", "api_key") is None
    assert not ProviderSecretService(store).has_provider_secret("openai")
    with pytest.raises(SecretStoreError, match="System keyring"):
        store.set_password("hydralab/openai", "api_key", "test-only-value")
    with pytest.raises(SecretStoreError, match="System keyring"):
        store.delete_password("hydralab/openai", "api_key")


def test_settings_api_degrades_cleanly_when_keyring_is_unavailable(tmp_path, monkeypatch, failed_keyring):
    import hydra.app as app_module

    monkeypatch.setenv("HYDRA_HOME", str(tmp_path / "db"))
    monkeypatch.setenv("HYDRALAB_APP_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(app_module, "_secret_store", lambda: failed_keyring)
    client = TestClient(create_app())
    ref = "keychain:hydralab/openai"
    configured = client.put("/api/settings/provider", json={"provider": "openai", "model": "gpt-4o", "api_key_ref": ref})
    assert configured.status_code == 200

    response = client.get("/api/settings")
    assert response.status_code == 200
    [provider] = response.json()["provider_settings"]
    assert provider["secret_ref"] == ref
    assert provider["resolved"] is False

    raw = "test-only-value"
    rejected = client.post("/api/settings/provider/secret", json={"provider": "openai", "secret": raw})
    assert rejected.status_code == 503
    assert "System keyring" in rejected.json()["detail"]
    assert raw not in rejected.text
    assert not load_settings(tmp_path / "settings.toml").data["providers"]["accounts"]


def test_hl_core_08_single_instance_runtime_lock_reclaims_stale_and_never_binds_non_loopback(tmp_path):
    runtime = BackendRuntime(app_data_root=tmp_path, pid=123456789, port=8765)
    first = runtime.acquire()
    assert first.acquired is True
    assert first.reclaimed_stale is False
    assert json.loads((tmp_path / "runtime" / "hydralab-backend.lock").read_text())["pid"] == 123456789

    second = BackendRuntime(app_data_root=tmp_path, pid=123456789, port=8766)
    blocked = second.acquire()
    assert blocked.acquired is False
    assert blocked.running_pid == 123456789

    runtime.release()
    stale_lock = tmp_path / "runtime" / "hydralab-backend.lock"
    stale_lock.write_text(json.dumps({"pid": 123456789, "host": "127.0.0.1", "port": 8765}))
    reclaimed = BackendRuntime(app_data_root=tmp_path, pid=234567890, port=8765).acquire()
    assert reclaimed.acquired is True
    assert reclaimed.reclaimed_stale is True
    assert choose_bind_host() == "127.0.0.1"


def test_hl_consent_01_gates_are_independent_and_offline_blocks_provider_send():
    gates = ConsentGates.defaults()

    assert gates.g1.local_research_indexing == "on"
    assert gates.g1.high_risk_indexing == "ask"
    assert gates.g2.local_browser_capture is False
    assert gates.g3.provider_send is False
    assert gates.can_send_to_provider(["active_file"]).allowed is False

    gates.g1.local_research_indexing = "on"
    gates.g2.local_browser_capture = True
    assert gates.g3.provider_send is False

    gates.g3.provider_send = True
    assert gates.can_send_to_provider(["active_file"]).allowed is True
    gates.offline_only = True
    decision = gates.can_send_to_provider(["active_file"])
    assert decision.allowed is False
    assert "offline-only" in decision.reason
    assert decision.status == "offline-locked"


@pytest.mark.parametrize(
    ("category", "status"),
    [
        ("sources", "indexed"),
        ("knowledge", "indexed"),
        ("code-folder", "needs-consent"),
        ("browser-history", "needs-consent"),
        (".git", "excluded"),
        ("credential-files", "excluded"),
    ],
)
def test_hl_consent_02_indexing_policy_classifies_by_consent(category, status):
    assert resolve_indexing_policy(category).status == status


def test_hl_lic_01_provider_secrets_store_only_references(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRALAB_APP_DATA_ROOT", str(tmp_path / "app-data"))
    project = create_project(tmp_path / "project", "Secret Test", git_enabled=False)
    secret_store = InMemorySecretStore()
    service = ProviderSecretService(secret_store)
    settings_path = tmp_path / "app-data" / "settings.toml"
    raw_secret = "sk-raw-secret-value"

    settings = service.save_provider_secret(
        settings_path=settings_path,
        provider_id="openai",
        secret_name="api_key",
        secret_value=raw_secret,
    )

    assert settings["providers"]["accounts"]["openai"]["secret_ref"] != raw_secret
    assert service.get_provider_secret(settings_path, "openai", "api_key") == raw_secret
    assert raw_secret not in settings_path.read_text()
    assert raw_secret not in (project.root / "project.yaml").read_text()

    conn = sqlite3.connect(project.root / ".hydralab" / "hydralab.db")
    try:
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()
    assert raw_secret not in dump

    runtime = BackendRuntime(app_data_root=tmp_path / "app-data", pid=123456789, port=8765)
    runtime.acquire()
    assert raw_secret not in (tmp_path / "app-data" / "runtime" / "hydralab-backend.lock").read_text()
