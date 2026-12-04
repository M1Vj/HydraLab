from __future__ import annotations

import io
import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from hydra.agents.policy import WriteRequest, evaluate_write
from hydra.app import create_app, write_chat_artifact
from hydra.autonomy.audit import AuditLedger
from hydra.autonomy.checkpoints import CheckpointService
from hydra.browser_automation.driver import DriverPage, FakeBrowserResearchDriver
from hydra.browser_automation.policy import BrowserAutomationPolicy
from hydra.browser_automation.runner import (
    AutonomousBrowserResearchRunner,
    BrowserResearchStep,
    BrowserRunRequest,
)
from hydra.browser_bridge import should_capture
from hydra.database.models import ExperimentRun, IngestionJob
from hydra.experiments.runner import ExperimentRunner, RunLifecycleError
from hydra.reproducibility.redaction import ReproducibilityRedactionFilter
from hydra.self_evolution.models import ProposedChange
from hydra.self_evolution.risk_classifier import REVIEW_REQUIRED, classify_diff
from hydra.self_evolution.service import SelfEvolutionError, SelfEvolutionService
from hydra.self_evolution.verification import VerificationOutcome
from hydra.services.assistant.consent import SendScopeItem, resolve_send_scope
from hydra.services.export.bundle import ExportOptions, build_project_zip, should_exclude
from hydra.services.git.service import GitError, GitService
from hydra.services.ingestion.service import IngestionService
from hydra.services.notes import NoteFileService
from hydra.settings.toml_config import default_settings, save_settings
from hydra.skills.registry import load_skill_registry
from hydra.storage.app_data import app_data_root


async def _make_session(db_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


@pytest.mark.asyncio
async def test_h1_self_evolution_classifies_new_content_and_case_insensitive_protected_files(
    tmp_path: Path,
) -> None:
    # Case-insensitive protected file check in both classifier and agent policy
    risk, _ = classify_diff("prompt", "hydra.md", "+benign")
    assert risk == REVIEW_REQUIRED
    decision = evaluate_write(
        WriteRequest(
            action_kind="write_file",
            target_ref=".\\soul.md",
            mode="full_access",
            full_access_enabled=True,
        )
    )
    assert not decision.applied

    # Spoofed benign unified_diff with escalating new_content must be classified REVIEW_REQUIRED
    # even when allowed_capabilities has 4+ existing entries (beyond 3-line diff context)
    skill_path = tmp_path / "skills" / "demo.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    existing_skill = (
        "allowed_capabilities:\n"
        "  - read_only\n"
        "  - list_notes\n"
        "  - search_sources\n"
        "  - summarize\n"
    )
    skill_path.write_text(existing_skill, encoding="utf-8")

    # Symlink alias pointing to protected SOUL.md must be blocked
    soul_path = tmp_path / "SOUL.md"
    soul_path.write_text("# Soul\n", encoding="utf-8")
    alias_dir = tmp_path / "notes"
    alias_dir.mkdir(exist_ok=True)
    alias_link = alias_dir / "alias.md"
    try:
        alias_link.symlink_to(soul_path)
        has_symlink = True
    except OSError:
        has_symlink = False

    engine, factory = await _make_session(tmp_path / "h1.db")
    try:
        async with factory() as session:
            class _PassVerifier:
                def run(self, _plan):
                    return VerificationOutcome(passed=True, results=[])

            svc = SelfEvolutionService(
                session,
                project_root=tmp_path,
                checkpoints=CheckpointService(session, project_root=tmp_path),
                audit=AuditLedger(session),
                verifier=_PassVerifier(),
            )
            rows = await svc.propose(
                project_id="default",
                run_id=None,
                trigger="user",
                changes=[
                    ProposedChange(
                        category="app_code",
                        target_path="skills/demo.md",
                        unified_diff="@@ -1 +1 @@\n-old\n+benign comment\n",
                        new_content=existing_skill + "  - run_shell\n",
                        test_plan=["pytest"],
                    )
                ],
            )
            assert rows[0].risk_class == REVIEW_REQUIRED
            assert rows[0].review_inbox is True
            with pytest.raises(SelfEvolutionError, match="protected target"):
                await svc.approve(rows[0].change_id)

            if has_symlink:
                sym_rows = await svc.propose(
                    project_id="default",
                    run_id=None,
                    trigger="user",
                    changes=[
                        ProposedChange(
                            category="app_code",
                            target_path="notes/alias.md",
                            unified_diff="@@ -1 +1 @@\n-a\n+b\n",
                            new_content="# overwritten\n",
                            test_plan=["pytest"],
                        )
                    ],
                )
                assert sym_rows[0].risk_class == REVIEW_REQUIRED
                with pytest.raises(SelfEvolutionError, match="symlink|protected target"):
                    await svc.approve(sym_rows[0].change_id)

                # Nonexistent directory + `..` traversal into a symlink must also be rejected
                trav_rows = await svc.propose(
                    project_id="default",
                    run_id=None,
                    trigger="user",
                    changes=[
                        ProposedChange(
                            category="app_code",
                            target_path="nonexistent/../notes/alias.md",
                            unified_diff="@@ -1 +1 @@\n-a\n+b\n",
                            new_content="# overwritten via traversal\n",
                            test_plan=["pytest"],
                        )
                    ],
                )
                assert trav_rows[0].risk_class == REVIEW_REQUIRED
                with pytest.raises(SelfEvolutionError, match="symlink|protected target"):
                    await svc.approve(trav_rows[0].change_id)
    finally:
        await engine.dispose()


def test_h2_clean_exports_and_reproducibility_exclude_hydralab_internals(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "paper.md").write_text("# Clean Note\n", encoding="utf-8")
    (tmp_path / ".hydralab" / "browser" / "default").mkdir(parents=True)
    (tmp_path / ".hydralab" / "browser" / "default" / "snap.html").write_text("<html>private</html>", encoding="utf-8")
    (tmp_path / ".hydralab" / "backups").mkdir(parents=True)
    (tmp_path / ".hydralab" / "backups" / "backup-1.db").write_bytes(b"SQLite format 3\x00sk-live-secret12345678")
    (tmp_path / ".hydralab" / "hydralab.db").write_bytes(b"SQLite format 3\x00binary")
    (tmp_path / ".hydralab" / "credentials").mkdir(parents=True)
    (tmp_path / ".hydralab" / "credentials" / "openai.keychain-ref").write_text("ref", encoding="utf-8")
    (tmp_path / ".hydralab" / "checkpoints").mkdir(parents=True)
    (tmp_path / ".hydralab" / "checkpoints" / "c1.json").write_text("{}", encoding="utf-8")

    # Clean ZIP excludes all .hydralab internals by default
    clean_zip = build_project_zip(tmp_path, options=ExportOptions())
    with zipfile.ZipFile(io.BytesIO(clean_zip), "r") as zf:
        names = set(zf.namelist())
    assert "notes/paper.md" in names
    assert not any(name.startswith(".hydralab/") for name in names)

    # Opting into browser_snapshots includes root .hydralab/browser/ but STILL excludes DBs/backups/credentials and nested tricks
    assert should_exclude(".hydralab/browser/default/snap.html", ExportOptions(include_browser_snapshots=True)) is False
    assert should_exclude(".hydralab/backups/backup-1.db", ExportOptions(include_browser_snapshots=True)) is True
    assert should_exclude(".hydralab/backups/.hydralab/browser/dump.db", ExportOptions(include_browser_snapshots=True)) is True
    assert should_exclude(".hydralab/browser/../backups/backup-1.db", ExportOptions(include_browser_snapshots=True)) is True
    assert should_exclude(".HYDRALAB/hydralab.db", ExportOptions(include_browser_snapshots=True)) is True
    assert should_exclude(".hydralab/hydralab.db", ExportOptions(include_browser_snapshots=True)) is True
    assert should_exclude(".hydralab/credentials/openai.keychain-ref", ExportOptions(include_browser_snapshots=True)) is True

    # Reproducibility redaction hard-blocks all .hydralab internals (case-insensitively)
    redaction = ReproducibilityRedactionFilter(tmp_path)
    for path in (
        ".hydralab/browser/default/snap.html",
        ".hydralab/backups/backup-1.db",
        ".HYDRALAB/hydralab.db",
        ".hydralab/checkpoints/c1.json",
        ".hydralab/skill-state/skills_state.json",
    ):
        assert redaction.is_hard_blocked(path) is True


def test_h3_git_service_blocks_flag_injection_and_invalid_refs(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    svc = GitService(tmp_path)
    (tmp_path / "a.txt").write_text("v1\n", encoding="utf-8")
    svc.commit("initial", paths=["a.txt"])

    # Destructive flag injection attempts (including Git abbreviated long options) are rejected before invoking git
    for sub, args in (
        ("rebase", ["--exec=touch pwned", "HEAD"]),
        ("rebase", ["--exe=touch pwned", "HEAD"]),
        ("rebase", ["--ex=touch pwned", "HEAD"]),
        ("rebase", ["-x", "touch pwned", "HEAD"]),
        ("rebase", ["-ix", "HEAD"]),
        ("push", ["--receive-pack=touch pwned", "origin", "main"]),
        ("push", ["--rece=touch pwned", "origin", "main"]),
        ("push", ["--ex=touch pwned", "origin", "main"]),
        ("push", ["--upload-pack=touch pwned", "origin", "main"]),
        ("reset", ["-c", "core.editor=evil", "--hard", "HEAD"]),
    ):
        with pytest.raises(GitError, match="disallowed git option"):
            svc.destructive(sub, args, approved=True)

    # restore_previous_version rejects leading-dash and unknown refs
    with pytest.raises(GitError, match="invalid git ref"):
        svc.restore_previous_version("a.txt", ref="--ours")
    with pytest.raises(GitError, match="unknown git ref|Needed a single revision"):
        svc.restore_previous_version("a.txt", ref="nonexistent-ref-xyz")


@pytest.mark.asyncio
async def test_h4_browser_automation_scheme_allowlist_offline_mode_and_automation_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Browser bridge rejects file:// and data: schemes
    for bad_url in ("file:///etc/passwd", "data:text/html,<p>hi</p>", "javascript:alert(1)"):
        decision = should_capture(
            SimpleNamespace(
                browser_integration_enabled=True,
                g2_local_capture=True,
                host_permission="allow-for-project",
                source_policy="auto-source",
                url=bad_url,
                incognito=False,
                has_credential_fields=False,
                has_payment_fields=False,
                is_project_relevant=True,
                browser_page_text_to_provider=False,
            )
        )
        assert decision.captured is False

    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    with TestClient(create_app()) as client:
        # API schema rejects file:// start_urls with 422 (with valid loopback origin)
        resp = client.post(
            "/api/browser/autonomous-runs",
            headers={"Origin": "http://127.0.0.1:5173"},
            json={
                "project_id": "default",
                "task_id": "t1",
                "task_label": "test",
                "start_urls": ["file:///etc/passwd"],
            },
        )
        assert resp.status_code == 422

        # offline_only=true blocks autonomous browser runs with 403
        cfg = default_settings()
        cfg["privacy"]["offline_only"] = True
        save_settings(app_data_root() / "settings.toml", cfg)
        blocked = client.post(
            "/api/browser/autonomous-runs",
            headers={"Origin": "http://127.0.0.1:5173"},
            json={
                "project_id": "default",
                "task_id": "t1",
                "task_label": "test",
                "start_urls": ["https://arxiv.org/abs/2312.07559"],
            },
        )
        assert blocked.status_code == 403
        assert "offline-only" in json.dumps(blocked.json())

        # /api/orchestrator/runs must NOT return the browser-only 403 error when offline_only=True
        orch_resp = client.post(
            "/api/orchestrator/runs",
            json={
                "project_id": "default",
                "recipe_id": "paper_critique",
                "recipe_inputs": {"claim": "Test claim"},
            },
        )
        assert orch_resp.status_code == 200
        assert orch_resp.json()["run"]["status"] in {"completed", "blocked"}
        assert "autonomous browser" not in json.dumps(orch_resp.json())

    # Runner propagates page.automation_blocked -> official-api-fallback step (zero capture)
    blocked_url = "https://arxiv.org/abs/2312.07559"
    driver = FakeBrowserResearchDriver(
        {
            blocked_url: DriverPage(
                url=blocked_url, title="403", text="", snapshot_bytes=b"", automation_blocked=True
            )
        }
    )

    engine, factory = await _make_session(tmp_path / "h4-runner.db")
    try:
        async with factory() as session:
            policy = BrowserAutomationPolicy(session)
            await policy.permissions.set(
                "default", "arxiv.org", "always_allow_host"
            )
            runner = AutonomousBrowserResearchRunner(
                session, driver=driver, artifact_root=tmp_path
            )
            result = await runner.start(
                BrowserRunRequest(
                    project_id="default",
                    mode="copilot",
                    task_id="t-block",
                    task_label="blocked test",
                    steps=[BrowserResearchStep(url=blocked_url)],
                )
            )
            assert result.state == "succeeded"
            steps = await runner.repo.list_steps(result.run_id)
            kinds = [s.kind for s in steps]
            assert "browser.official-api-fallback" in kinds
            assert "browser.capture" not in kinds
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_h5_review_inbox_handles_real_note_recovery_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    monkeypatch.setenv("HYDRA_PROJECT_ROOT", str(tmp_path))
    engine, factory = await _make_session(tmp_path / "h5-helper.db")
    try:
        async with factory() as session:
            nfs = NoteFileService(session, tmp_path)
            nfs.write_recovery_journal(
                note_id="note-1", relative_path="knowledge/note-1.md", content="unsaved draft"
            )
    finally:
        await engine.dispose()

    with TestClient(create_app()) as client:
        resp = client.get("/api/review-inbox")
        assert resp.status_code == 200
        items = resp.json()["items"]
        recovery = [item for item in items if item["item_type"] == "note-recovery"]
        assert len(recovery) == 1
        assert recovery[0]["target_id"] == "note-1"
        assert recovery[0]["created_at"] != 0


def test_m1_workspace_export_and_chat_artifact_scrub_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-live-supersecret1234567890"
    artifact = write_chat_artifact(
        tmp_path,
        {"id": "c1", "name": f"Chat {secret}"},
        [{"id": "m1", "role": "user", "content": f"my key is {secret}"}],
    )
    assert secret not in artifact.name
    text = artifact.read_text(encoding="utf-8")
    assert secret not in text
    assert "[REDACTED-SECRET]" in text

    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    with TestClient(create_app()) as client:
        create_resp = client.post(
            "/api/notes", json={"title": "Secret Note", "body": f"token={secret}"}
        )
        assert create_resp.status_code == 200
        exp = client.get("/api/export/workspace")
        assert exp.status_code == 200
        dumped = json.dumps(exp.json())
        assert secret not in dumped
        assert "[REDACTED-SECRET]" in dumped


def test_m2_assistant_consent_blocks_dotenv_variants_and_nested_git() -> None:
    for path in (
        ".env.local",
        ".env.production",
        "./.env",
        "./.git/config",
        "subrepo/.git/config",
        "notes/../.env",
        "notes/../.git/HEAD",
    ):
        scope = resolve_send_scope(
            [SendScopeItem(ref_type="active_file", id_or_path=path)],
            g3_enabled=True,
            offline_only=False,
            opt_ins={},
        )
        assert scope.has_hard_block, f"Expected hard block for {path}"
        assert scope.included == []


@pytest.mark.asyncio
async def test_m4_unexpected_exceptions_mark_ingestion_and_experiments_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hydra.compute.sandbox import LocalSandboxRunner
    engine, factory = await _make_session(tmp_path / "m4.db")
    try:
        # 1. IngestionService marks job failed on unexpected RuntimeError
        class _BoomAdapter:
            def convert(self, _source, _out_dir):
                raise RuntimeError("unexpected adapter crash")

        src = tmp_path / "doc.txt"
        src.write_text("hello world", encoding="utf-8")
        async with factory() as session:
            svc = IngestionService(primary_adapter=_BoomAdapter())
            result = await svc.ingest(session, source_id="s1", title="Doc 1", source_path=src, project_root=tmp_path)
            assert result["state"] == "failed"
            job = await session.get(IngestionJob, result["job_id"])
            assert job is not None and job.status == "failed"

        # 2. ExperimentRunner marks run failed & cleans scratch when spawn raises FileNotFoundError
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        (tmp_path / "seed.txt").write_text("seed\n", encoding="utf-8")
        GitService(tmp_path).commit("init", paths=["seed.txt"])
        async with factory() as session:
            runner = ExperimentRunner(session, workspace_root=tmp_path)
            backend = await runner.registry.ensure_seeded()
            await runner.gate.enable_execution("default", True)
            proposal = await runner.create_run(
                project_id="default",
                label="bad-bin",
                backend_id=backend.id,
                config={"argv": ["__nonexistent_hydralab_binary_xyz__"], "accept_unconfined": True},
            )
            run = proposal.run
            await runner.approve_run(run.id)

            def _boom_spawn(_self, _argv):
                raise FileNotFoundError("no such binary")

            monkeypatch.setattr(LocalSandboxRunner, "spawn", _boom_spawn)
            with pytest.raises(RunLifecycleError, match="no such binary"):
                await runner.start_run(run.id)
            refreshed = await session.get(ExperimentRun, run.id)
            assert refreshed is not None
            assert refreshed.status == "failed"
            assert not (tmp_path / ".hydra" / "experiments" / run.id).exists()
    finally:
        await engine.dispose()


def test_m5_skills_registry_survives_malformed_yaml_and_id_change_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    monkeypatch.setenv("HYDRA_PROJECT_ROOT", str(tmp_path))
    project_skills = tmp_path / ".hydralab" / "skills"
    project_skills.mkdir(parents=True)
    (project_skills / "broken.md").write_text("---\nid: [unterminated\n---\n# Purpose\n", encoding="utf-8")

    # Malformed YAML file degrades to disabled skill instead of crashing load_skill_registry()
    reg = load_skill_registry(project_dir=project_skills, state_dir=tmp_path / ".hydralab" / "skill-state")
    broken = reg.get("broken")
    assert broken is not None
    assert broken.enabled is False
    assert broken.disabled_reason and "invalid YAML" in broken.disabled_reason

    with TestClient(create_app()) as client:
        listed = client.get("/api/skills")
        assert listed.status_code == 200
        builtin_id = listed.json()["skills"][0]["id"]

        # Changing `id:` in frontmatter via PUT /api/skills/{id} returns 200 + validation_error (not 500)
        put_resp = client.put(
            f"/api/skills/{builtin_id}",
            json={
                "text": (
                    "---\nid: renamed-skill\nname: X\nversion: 1\nscope: builtin\n"
                    "description: d\nenabled_by_default: false\nallowed_capabilities: []\n"
                    "risk_level: low\nrequires_approval: false\ntags: []\n---\n"
                    "# Purpose\n# When To Use\n# Inputs\n# Workflow\n# Outputs\n# Safety\n# References\n"
                )
            },
        )
        assert put_resp.status_code == 200
        assert put_resp.json()["skill"]["id"] == builtin_id
        assert "id mismatch" in (put_resp.json()["validation_error"] or "")

        # Changing `scope:` on a built-in skill returns validation_error AND keeps it restorable
        scope_resp = client.put(
            f"/api/skills/{builtin_id}",
            json={
                "text": (
                    f"---\nid: {builtin_id}\nname: X\nversion: 1\nscope: project\n"
                    "description: d\nenabled_by_default: false\nallowed_capabilities: []\n"
                    "risk_level: low\nrequires_approval: false\ntags: []\n---\n"
                    "# Purpose\n# When To Use\n# Inputs\n# Workflow\n# Outputs\n# Safety\n# References\n"
                )
            },
        )
        assert scope_resp.status_code == 200
        assert "scope mismatch" in (scope_resp.json()["validation_error"] or "")
        assert scope_resp.json()["skill"]["scope"] == "builtin"

        # Scalar tags/allowed_capabilities degrades cleanly to validation_error (not 500)
        scalar_resp = client.put(
            f"/api/skills/{builtin_id}",
            json={
                "text": (
                    f"---\nid: {builtin_id}\nname: X\nversion: 1\nscope: builtin\n"
                    "description: d\nenabled_by_default: false\nallowed_capabilities: 123\n"
                    "risk_level: low\nrequires_approval: false\ntags: 456\n---\n"
                    "# Purpose\n# When To Use\n# Inputs\n# Workflow\n# Outputs\n# Safety\n# References\n"
                )
            },
        )
        assert scalar_resp.status_code == 200
        assert "expected a list" in (scalar_resp.json()["validation_error"] or "")

        # Empty id or empty text edits report validation_error and persist disabled state
        empty_id_resp = client.put(
            f"/api/skills/{builtin_id}",
            json={
                "text": (
                    "---\nid: \"\"\nname: X\nversion: 1\nscope: builtin\n"
                    "description: d\nenabled_by_default: false\nallowed_capabilities: []\n"
                    "risk_level: low\nrequires_approval: false\ntags: []\n---\n"
                    "# Purpose\n# When To Use\n# Inputs\n# Workflow\n# Outputs\n# Safety\n# References\n"
                )
            },
        )
        assert empty_id_resp.status_code == 200
        assert "id mismatch" in (empty_id_resp.json()["validation_error"] or "")

        empty_text_resp = client.put(f"/api/skills/{builtin_id}", json={"text": ""})
        assert empty_text_resp.status_code == 200
        assert empty_text_resp.json()["validation_error"]
        assert empty_text_resp.json()["skill"]["disabled_reason"]

        # Malformed YAML edit also returns 200 + validation_error (not 500)
        bad_yaml = client.put(f"/api/skills/{builtin_id}", json={"text": "---\nid: [bad\n---\n"})
        assert bad_yaml.status_code == 200
        assert "invalid YAML" in (bad_yaml.json()["validation_error"] or "")

        # Restore still works cleanly even after bad scope / malformed edits
        restored = client.post(f"/api/skills/{builtin_id}/restore")
        assert restored.status_code == 200
        assert restored.json()["id"] == builtin_id


@pytest.mark.asyncio
async def test_m3_collaboration_rooms_buffers_peer_broadcasts_until_replay_flushes() -> None:
    from hydra.collaboration.documents import CollaborationRooms

    class _FakeSocket:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_text(self, message: str) -> None:
            self.sent.append(message)

        async def send_json(self, payload: dict) -> None:
            self.sent.append(json.dumps(payload, sort_keys=True))

    rooms = CollaborationRooms()
    sender = _FakeSocket()
    joiner = _FakeSocket()
    rooms.join("default", "notes/a.md", sender)
    rooms.join("default", "notes/a.md", joiner, buffering=True)

    # Peer broadcasts during joiner replay are buffered instead of sent concurrently
    await rooms.broadcast("default", "notes/a.md", '{"type":"document-update","update":"live1"}', sender=sender)
    assert joiner.sent == []

    # Joiner finishes replay, then flushes buffered live updates in order
    await rooms.send_json(joiner, {"type": "document-update", "update": "replay1"})
    await rooms.flush_buffered(joiner)
    assert len(joiner.sent) == 2
    assert '"replay1"' in joiner.sent[0]
    assert '"live1"' in joiner.sent[1]

    # Subsequent broadcasts deliver immediately
    await rooms.broadcast("default", "notes/a.md", '{"type":"document-update","update":"live2"}', sender=sender)
    assert len(joiner.sent) == 3
    assert '"live2"' in joiner.sent[2]
    rooms.leave("default", "notes/a.md", joiner)
    rooms.leave("default", "notes/a.md", sender)
