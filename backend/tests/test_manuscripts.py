"""Phase-3 manuscript publishing pipeline tests."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from hydra.agents.contracts import ApprovalStatus
from hydra.agents.policy import FULL_ACCESS
from hydra.app import create_app
from hydra.database.models import AgentApproval, AgentAuditLedgerEntry
from hydra.manuscripts import (
    EvidenceBindingsError,
    EvidenceDriftError,
    ManuscriptBuilder,
    ManuscriptPackageService,
    PackageRequest,
    TemplateSpec,
    bundled_export_dependencies,
    default_template_registry,
)
from hydra.reproducibility import ManifestVerifier, verify_manuscript_package
from hydra.reproducibility.manifest import canonical_content_hash
from hydra.services.annotations import create_annotation_record, write_sidecar_records


@pytest_asyncio.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def session(engine):
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        yield session


def _write_manuscript(root: Path, *, missing_citation: bool = False, hazards: bool = False) -> Path:
    manuscript = root / "writing" / "manuscripts" / "attention-survey"
    (manuscript / "figures").mkdir(parents=True)
    (manuscript / "figures" / "flow.png").write_bytes(b"fake-png")
    (manuscript / "figures" / "architecture.png").write_bytes(b"fake-png")
    include_paths = ""
    if hazards:
        (root / ".hydralab" / "logs").mkdir(parents=True)
        (root / ".hydralab" / "logs" / "run.log").write_text("internal log\n", encoding="utf-8")
        (root / "work" / "reviews").mkdir(parents=True)
        (root / "work" / "reviews" / "private.md").write_text("private reviewer note\n", encoding="utf-8")
        include_paths = 'include_paths: [".hydralab/logs/run.log", "work/reviews/private.md"]\n'
    (manuscript / "paper.yaml").write_text(
        "citation_style: IEEE\nmanuscript_template: generic-academic\n" + include_paths,
        encoding="utf-8",
    )
    citation = "missingkey" if missing_citation else "attention2017"
    (manuscript / "main.md").write_text(
        "\n".join(
            [
                "# Introduction",
                "Transformers changed sequence modeling [@attention2017].",
                "![System flow](figures/flow.png){#fig:flow}",
                "",
                "# Related Work",
                f"Figure @fig:architecture compares the pipeline [@{citation}].",
                "![Architecture](figures/architecture.png){#fig:architecture}",
                "",
                "Table: Baseline results {#tbl:baseline}",
                "| Metric | Value |",
                "| --- | --- |",
                "| F1 | 0.90 |",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (manuscript / "references.json").write_text(
        json.dumps(
            [
                {
                    "id": "attention2017",
                    "title": "Attention Is All You Need",
                    "authors": "Ashish Vaswani; Noam Shazeer",
                    "year": "2017",
                    "url": "https://arxiv.org/abs/1706.03762",
                }
            ]
        ),
        encoding="utf-8",
    )
    (manuscript / "authorship.yaml").write_text(
        "Introduction: human\nRelated Work: assistant\n",
        encoding="utf-8",
    )
    return manuscript


def _bind_evidence(root: Path, *, quote: str = "A reproducible finding."):
    manuscript = _write_manuscript(root)
    record = create_annotation_record(
        source_id="attention-source", page=3, char_offset=12, text=quote, quad_points=[0.1] * 8,
    )
    sidecar = write_sidecar_records(root, record["source_id"], [record])
    binding = {
        "citation_key": "attention2017",
        "source_id": record["source_id"],
        "annotation_id": record["sidecar_record_id"],
        "page": 3,
        "char_offset": 12,
        "quote_hash": record["quote_hash"],
    }
    bindings_path = manuscript / "evidence-bindings.json"
    bindings_path.write_text(json.dumps([binding]), encoding="utf-8")
    return sidecar, binding, bindings_path


def _edit_sidecar(sidecar: Path, **changes):
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    payload["records"][0].update(changes)
    sidecar.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.asyncio
async def test_evidence_locked_package_verifies_after_copy_without_project_or_database(session, tmp_path):
    _, binding, _ = _bind_evidence(tmp_path)
    approval = await _approved(session, "attention-survey")
    service = ManuscriptPackageService(
        tmp_path, session, latex_detector=lambda: {"available": False},
    )
    result = await service.create_package(
        "attention-survey", PackageRequest(approval_id=approval.id, strict_evidence_lock=True),
    )

    assert result.status == "created"
    assert result.document.public_dict()["evidence"] == [dict(binding, status="verified")]
    manifest = json.loads(Path(result.manifest_path).read_text(encoding="utf-8"))
    appendix = json.loads(Path(result.evidence_appendix_path).read_text(encoding="utf-8"))
    assert appendix["bundle_hash"] == manifest["bundle_hash"]
    assert appendix["citations"][0]["binding"] == binding
    assert set(appendix["citations"][0]["annotation"]) == {"text", "page", "char_offset"}
    assert set(manifest["artifact_hashes"]) == {"manuscript.docx", "manuscript.html", "manuscript.tex"}
    assert Path(result.outputs["pdf"].download_path) == Path(result.package_dir) / "manuscript.tex"
    assert Path(result.outputs["html"].path).is_file()

    portable = tmp_path / "portable-copy"
    shutil.copytree(result.package_dir, portable)
    verified = await ManifestVerifier().verify(portable)
    assert verified.ok
    assert verified.evidence == [dict(binding, status="verified")]
    assert await ManifestVerifier().verify(portable / "reproducibility-manifest.json") == verified

    (portable / "manuscript.html").write_text("tampered export", encoding="utf-8")
    assert verify_manuscript_package(portable).hash_mismatches == ["manuscript.html"]
    shutil.copyfile(Path(result.package_dir) / "manuscript.html", portable / "manuscript.html")
    manifest["template"] = "tampered template"
    (portable / "reproducibility-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_manuscript_package(portable).hash_mismatches == ["reproducibility-manifest.json"]
    shutil.copyfile(result.manifest_path, portable / "reproducibility-manifest.json")
    (portable / "evidence-appendix.json").unlink()
    assert verify_manuscript_package(portable).hash_mismatches == ["evidence-appendix.json"]


@pytest.mark.asyncio
async def test_evidence_text_mutation_blocks_strict_export_and_is_verifiable_offline(session, tmp_path):
    sidecar, binding, _ = _bind_evidence(tmp_path)
    service = ManuscriptPackageService(tmp_path, session)
    approval = await _approved(session, "attention-survey")
    created = await service.create_package(
        "attention-survey", PackageRequest(approval_id=approval.id, targets=["html"], strict_evidence_lock=True),
    )
    _edit_sidecar(sidecar, text="A different finding.")
    drifted = [dict(binding, status="drifted")]

    with pytest.raises(EvidenceDriftError) as build_error:
        ManuscriptBuilder(tmp_path).build("attention-survey", strict_evidence_lock=True)
    assert build_error.value.findings == drifted
    approval = await _approved(session, "attention-survey")
    with pytest.raises(EvidenceDriftError) as export_error:
        await service.create_package(
            "attention-survey", PackageRequest(approval_id=approval.id, targets=["html"], strict_evidence_lock=True),
        )
    assert export_error.value.findings == drifted
    assert list(Path(created.package_dir).parent.iterdir()) == [Path(created.package_dir)]
    await session.refresh(approval)
    assert approval.status == ApprovalStatus.APPROVED.value

    current = await ManifestVerifier().verify(created.package_dir, project_root=tmp_path)
    assert not current.ok
    assert current.evidence == [dict(binding, status="verified")]
    assert current.current_evidence == drifted
    assert (await ManifestVerifier().verify(created.package_dir)).ok

    report_only = await service.create_package(
        "attention-survey", PackageRequest(approval_id=approval.id, targets=["html"]),
    )
    assert report_only.status == "created"
    offline = await ManifestVerifier().verify(report_only.package_dir)
    assert not offline.ok
    assert offline.evidence == drifted
    assert offline.hash_mismatches == []

    # Recompute both integrity markers after editing the snapshot. The verifier
    # must still independently check the locked quote and the recorded status.
    appendix_path = Path(created.evidence_appendix_path)
    manifest_path = Path(created.manifest_path)
    appendix = json.loads(appendix_path.read_bytes())
    manifest = json.loads(manifest_path.read_bytes())
    appendix["citations"][0]["annotation"]["text"] = "A different finding."
    appendix.pop("bundle_hash")
    manifest.pop("bundle_hash")
    manifest["evidence_appendix_hash"] = canonical_content_hash(appendix)
    manifest["bundle_hash"] = canonical_content_hash(manifest)
    appendix["bundle_hash"] = manifest["bundle_hash"]
    appendix_path.write_text(json.dumps(appendix), encoding="utf-8")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    tampered = await ManifestVerifier().verify(created.package_dir)
    assert not tampered.ok
    assert tampered.hash_mismatches == ["evidence-appendix.json"]
    assert tampered.evidence == drifted


@pytest.mark.asyncio
async def test_strict_package_rechecks_sidecar_after_approval_lookup(session, tmp_path, monkeypatch):
    sidecar, binding, _ = _bind_evidence(tmp_path)
    service = ManuscriptPackageService(tmp_path, session)
    approval = await _approved(session, "attention-survey")
    lookup = service._approved_redaction_acks

    async def edit_during_approval(*args, **kwargs):
        _edit_sidecar(sidecar, text="The sidecar changed during approval.")
        return await lookup(*args, **kwargs)

    monkeypatch.setattr(service, "_approved_redaction_acks", edit_during_approval)
    with pytest.raises(EvidenceDriftError) as error:
        await service.create_package(
            "attention-survey", PackageRequest(approval_id=approval.id, targets=["html"], strict_evidence_lock=True),
        )
    assert error.value.findings == [dict(binding, status="drifted")]
    assert not (tmp_path / "outputs").exists()


@pytest.mark.asyncio
async def test_evidence_render_failure_leaves_no_partial_package(session, tmp_path, monkeypatch):
    _bind_evidence(tmp_path)
    approval = await _approved(session, "attention-survey")
    service = ManuscriptPackageService(tmp_path, session)

    def fail_to_write_manifest(*args):
        raise OSError("simulated manuscript manifest write failure")

    monkeypatch.setattr("hydra.manuscripts.package.write_manifest", fail_to_write_manifest)
    with pytest.raises(OSError, match="manifest write failure"):
        await service.create_package(
            "attention-survey", PackageRequest(approval_id=approval.id, targets=["html"], strict_evidence_lock=True),
        )
    assert list((tmp_path / "outputs" / "manuscripts" / "attention-survey").iterdir()) == []


def test_evidence_locators_and_missing_annotations_are_checked(tmp_path):
    sidecar, binding, bindings_path = _bind_evidence(tmp_path)
    builder = ManuscriptBuilder(tmp_path)
    _edit_sidecar(sidecar, char_offset=13)
    assert builder.build("attention-survey").public_dict()["evidence"] == [dict(binding, status="drifted")]
    sidecar.unlink()
    assert builder.build("attention-survey").public_dict()["evidence"] == [dict(binding, status="missing_annotation")]
    bindings_path.write_text(json.dumps([dict(binding, citation_key="not-cited")]), encoding="utf-8")
    with pytest.raises(EvidenceBindingsError, match="absent from the manuscript"):
        builder.build("attention-survey")


def test_evidence_http_preview_strict_failure_and_package_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    sidecar, binding, _ = _bind_evidence(tmp_path)
    client = TestClient(create_app())
    base = "/api/writing/manuscripts/attention-survey"
    _edit_sidecar(sidecar, text="A changed quote.")

    preview = client.get(f"{base}/export-preview")
    assert preview.status_code == 200
    assert preview.json()["document"]["evidence"] == [dict(binding, status="drifted")]
    blocked = client.post(f"{base}/package", json={"strict_evidence_lock": True})
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["citations"] == [dict(binding, status="drifted")]

    directory = tmp_path / "outputs" / "manuscripts" / "attention-survey" / "test-package"
    directory.mkdir(parents=True)
    (directory / "reproducibility-manifest.json").write_text('{"schema":"hydralab.manuscript-reproducibility.v2"}')
    assert not client.get(f"{base}/packages/test-package/verify").json()["ok"]
    assert client.get(f"{base}/packages/missing/verify").status_code == 404


@pytest.mark.asyncio
async def test_evidence_appendix_quote_is_covered_by_export_redaction(session, tmp_path):
    _bind_evidence(tmp_path, quote="Synthetic secret-shaped text: " + "sk-" + "x" * 16)
    service = ManuscriptPackageService(tmp_path, session)
    preview = await service.preview("attention-survey")

    assert preview.redaction.items[0].category == "secrets"
    approval = await _approved(session, "attention-survey")
    result = await service.create_package(
        "attention-survey", PackageRequest(approval_id=approval.id, targets=["html"], strict_evidence_lock=True),
    )
    assert result.status == "redaction_blocked"
    assert not (tmp_path / "outputs").exists()


async def _approved(
    session: AsyncSession,
    target: str,
    *,
    acknowledged_redaction_item_ids: list[str] | None = None,
) -> AgentApproval:
    payload: dict[str, object] = {}
    if acknowledged_redaction_item_ids is not None:
        payload["acknowledged_redaction_item_ids"] = list(acknowledged_redaction_item_ids)
    row = AgentApproval(
        project_id="default",
        mode=FULL_ACCESS,
        action_kind="manuscript_package_create",
        target_kind="manuscript",
        target_ref=target,
        status=ApprovalStatus.APPROVED.value,
        payload_json=json.dumps(payload, sort_keys=True),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


def test_hl_write_31_template_registry_accepts_later_venues_without_builder_changes():
    registry = default_template_registry()
    registry.register(TemplateSpec(id="ieee", label="IEEE", venue_type="conference", citation_style="ieee"))

    assert "generic-academic" in registry.ids()
    assert "ieee" in registry.ids()
    assert registry.get("ieee").citation_style == "ieee"


def test_hl_write_30_hl_write_31_builder_assembles_model_and_does_not_write_sources(tmp_path):
    manuscript_dir = _write_manuscript(tmp_path)
    before = sorted(path.relative_to(manuscript_dir) for path in manuscript_dir.rglob("*"))

    document = ManuscriptBuilder(tmp_path).build("attention-survey")

    after = sorted(path.relative_to(manuscript_dir) for path in manuscript_dir.rglob("*"))
    assert after == before
    assert document.manuscript_id == "attention-survey"
    assert document.format.citation_style == "IEEE"
    assert [section.title for section in document.sections] == ["Introduction", "Related Work"]
    assert len(document.figures) == 2
    assert document.figures[1].number == 2
    assert document.tables[0].number == 1
    assert document.citation_keys == ["attention2017"]
    assert "attention2017" in document.references


@pytest.mark.asyncio
async def test_hl_write_32_exports_without_compiler_keep_tex_download(session, tmp_path):
    _write_manuscript(tmp_path)
    approval = await _approved(session, "attention-survey")
    service = ManuscriptPackageService(
        tmp_path,
        session,
        latex_detector=lambda: {"available": False, "toolchain": "", "path": "", "setup_error": "missing"},
    )

    result = await service.create_package(
        "attention-survey",
        PackageRequest(approval_id=approval.id, targets=["docx", "latex", "html", "pdf"]),
    )

    assert result.status == "created"
    assert result.outputs["docx"].status == "created"
    assert result.outputs["latex"].status == "created"
    assert result.outputs["html"].status == "created"
    assert result.outputs["pdf"].status == "compiler-missing"
    assert result.outputs["pdf"].message == "PDF export needs a LaTeX compiler; download the LaTeX source instead."
    assert result.outputs["pdf"].download_path == result.outputs["latex"].path


@pytest.mark.asyncio
async def test_hl_write_33_cross_references_are_consistent_across_targets(session, tmp_path):
    _write_manuscript(tmp_path)
    approval = await _approved(session, "attention-survey")
    service = ManuscriptPackageService(
        tmp_path,
        session,
        latex_detector=lambda: {"available": False, "toolchain": "", "path": "", "setup_error": "missing"},
    )

    result = await service.create_package("attention-survey", PackageRequest(approval_id=approval.id))

    html = Path(result.outputs["html"].path).read_text(encoding="utf-8")
    tex = Path(result.outputs["latex"].path).read_text(encoding="utf-8")
    docx_text = _docx_text(Path(result.outputs["docx"].path))
    for rendered in (html, tex, docx_text):
        assert "Figure 2" in rendered
        assert "@fig:" not in rendered
        assert "??" not in rendered


@pytest.mark.asyncio
async def test_hl_write_34_unresolved_citations_block_until_acknowledged(session, tmp_path):
    _write_manuscript(tmp_path, missing_citation=True)
    approval = await _approved(session, "attention-survey")
    service = ManuscriptPackageService(
        tmp_path,
        session,
        latex_detector=lambda: {"available": False, "toolchain": "", "path": "", "setup_error": "missing"},
    )

    blocked = await service.create_package("attention-survey", PackageRequest(approval_id=approval.id))
    assert blocked.status == "validation_blocked"
    assert blocked.validation.unresolved_citation_keys == ["missingkey"]

    approval2 = await _approved(session, "attention-survey")
    created = await service.create_package(
        "attention-survey",
        PackageRequest(approval_id=approval2.id, acknowledge_citation_issues=True),
    )
    assert created.status == "created"


@pytest.mark.asyncio
async def test_hl_write_35_hl_write_36_package_embeds_ledger_and_manifest(session, tmp_path):
    _write_manuscript(tmp_path)
    approval = await _approved(session, "attention-survey")
    service = ManuscriptPackageService(
        tmp_path,
        session,
        latex_detector=lambda: {"available": False, "toolchain": "", "path": "", "setup_error": "missing"},
    )

    result = await service.create_package("attention-survey", PackageRequest(approval_id=approval.id, targets=["docx", "html"]))

    assert result.status == "created"
    html = Path(result.outputs["html"].path).read_text(encoding="utf-8")
    assert "Authorship and AI-contribution ledger" in html
    assert "Introduction: human" in html
    assert "Related Work: assistant" in html
    manifest = json.loads(Path(result.manifest_path).read_text(encoding="utf-8"))
    assert manifest["manuscript_id"] == "attention-survey"
    assert manifest["export_targets"] == ["docx", "html"]
    assert manifest["template"] == "generic-academic"
    assert manifest["cited_sources"][0]["title"] == "Attention Is All You Need"
    assert manifest["schema"] == "hydralab.manuscript-reproducibility.v1"
    assert "evidence" not in result.document.public_dict()
    assert "evidence_appendix_path" not in result.public_dict()
    assert not (Path(result.package_dir) / "evidence-appendix.json").exists()


@pytest.mark.asyncio
async def test_hl_write_37_package_and_external_submission_require_approval_and_audit(session, tmp_path):
    _write_manuscript(tmp_path)
    service = ManuscriptPackageService(
        tmp_path,
        session,
        latex_detector=lambda: {"available": False, "toolchain": "", "path": "", "setup_error": "missing"},
    )

    package = await service.create_package("attention-survey", PackageRequest())
    submission = await service.request_external_submission("attention-survey", venue="preprint")

    assert package.status == "approval_required"
    assert package.gate is not None
    assert submission.status == "approval_required"
    audit = (await session.exec(select(AgentAuditLedgerEntry))).all()
    assert {row.action for row in audit} >= {"manuscript_package_create", "external_submission"}
    assert all(row.target == "attention-survey" for row in audit)


@pytest.mark.asyncio
async def test_hl_write_38_redaction_blocks_until_hazards_acknowledged(session, tmp_path):
    _write_manuscript(tmp_path, hazards=True)
    approval = await _approved(session, "attention-survey")
    service = ManuscriptPackageService(
        tmp_path,
        session,
        latex_detector=lambda: {"available": False, "toolchain": "", "path": "", "setup_error": "missing"},
    )

    blocked = await service.create_package("attention-survey", PackageRequest(approval_id=approval.id))

    assert blocked.status == "redaction_blocked"
    categories = {item.category for item in blocked.redaction.items}
    assert {"internal_logs", "private_notes"} <= categories

    acked_ids = [item.id for item in blocked.redaction.items]

    # Acks are only honoured when the human approval itself carries them. An
    # approval WITHOUT the ids in its payload cannot be self-acknowledged from the
    # request alone (03-04: item ids are client-derivable sha256 digests).
    self_ack = await _approved(session, "attention-survey")
    still_blocked = await service.create_package(
        "attention-survey",
        PackageRequest(approval_id=self_ack.id, acknowledged_redaction_item_ids=acked_ids),
    )
    assert still_blocked.status == "redaction_blocked"

    approval2 = await _approved(session, "attention-survey", acknowledged_redaction_item_ids=acked_ids)
    created = await service.create_package(
        "attention-survey",
        PackageRequest(approval_id=approval2.id, acknowledged_redaction_item_ids=acked_ids),
    )
    assert created.status == "created"


@pytest.mark.asyncio
async def test_hl_write_38b_external_submission_enforces_redaction_gate(session, tmp_path):
    # Outbound submission sends bytes off-machine and MUST pass the redaction
    # gate — previously it scanned nothing (03-04 audit CONFIRMED gap).
    _write_manuscript(tmp_path, hazards=True)
    service = ManuscriptPackageService(
        tmp_path,
        session,
        latex_detector=lambda: {"available": False, "toolchain": "", "path": "", "setup_error": "missing"},
    )

    blocked = await service.request_external_submission("attention-survey", venue="preprint")
    assert blocked.status == "redaction_blocked"
    assert blocked.redaction is not None and blocked.redaction.items

    # A request cannot self-ack; only an APPROVED external_submission approval
    # carrying the ids unblocks.
    acked = [item.id for item in blocked.redaction.items]
    self_ack = await _approved(session, "attention-survey")  # action_kind=manuscript_package_create, wrong kind
    still_blocked = await service.request_external_submission(
        "attention-survey", venue="preprint", approval_id=self_ack.id
    )
    assert still_blocked.status == "redaction_blocked"

    approval = AgentApproval(
        project_id="default",
        mode=FULL_ACCESS,
        action_kind="external_submission",
        target_kind="manuscript",
        target_ref="attention-survey",
        status=ApprovalStatus.APPROVED.value,
        payload_json=json.dumps({"acknowledged_redaction_item_ids": acked}, sort_keys=True),
    )
    session.add(approval)
    await session.commit()
    await session.refresh(approval)
    unblocked = await service.request_external_submission(
        "attention-survey", venue="preprint", approval_id=approval.id
    )
    assert unblocked.status != "redaction_blocked"


def test_hl_lic_30_export_path_bundles_no_strong_copyleft_dependency():
    deps = bundled_export_dependencies()
    assert any(dep["name"] == "citeproc-py" and dep["spdx"].startswith("BSD") for dep in deps)
    assert not any("GPL" in dep["spdx"] or "AGPL" in dep["spdx"] for dep in deps if dep["scope"] == "bundled-dependency")


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
    return xml
