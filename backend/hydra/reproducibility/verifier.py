"""Manifest verifier for bundle hashes and references (HL-QUAL-36)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from hydra.database.models import AgentRun, Citation, ExperimentRun, Source, SourceTombstone
from hydra.reproducibility.evidence import EVIDENCE_APPENDIX_NAME, EvidenceAppendix, check_binding, check_project_evidence
from hydra.reproducibility.manifest import (
    EVIDENCE_MANIFEST_SCHEMA,
    MANUSCRIPT_MANIFEST_NAME,
    MANUSCRIPT_MANIFEST_SCHEMA,
    canonical_content_hash,
    file_content_hash,
)


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    hash_mismatches: list[str] = field(default_factory=list)
    dangling_ids: list[str] = field(default_factory=list)
    resolved_soft_deleted_or_merged: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[dict[str, object]] = field(default_factory=list)
    current_evidence: list[dict[str, object]] = field(default_factory=list)

    def public_dict(self) -> dict[str, Any]:
        payload = {
            "ok": self.ok,
            "hash_mismatches": list(self.hash_mismatches),
            "dangling_ids": list(self.dangling_ids),
            "resolved_soft_deleted_or_merged": [dict(item) for item in self.resolved_soft_deleted_or_merged],
        }
        if self.evidence:
            payload["evidence"] = self.evidence
        if self.current_evidence:
            payload["current_evidence"] = self.current_evidence
        return payload


class ManifestVerifier:
    def __init__(self, session: AsyncSession | None = None) -> None:
        self.session = session

    async def verify(
        self, bundle_path_or_manifest: str | Path | dict[str, Any], *, project_root: Path | None = None,
    ) -> VerificationResult:
        if not isinstance(bundle_path_or_manifest, dict):
            path = Path(bundle_path_or_manifest)
            manuscript_path = path / MANUSCRIPT_MANIFEST_NAME if path.is_dir() else path
            if manuscript_path.name == MANUSCRIPT_MANIFEST_NAME and (
                not path.is_dir()
                or manuscript_path.exists()
                or (path / EVIDENCE_APPENDIX_NAME).exists()
            ):
                # Resolve the manifest exactly once inside the package helper.
                return verify_manuscript_package(path, project_root=project_root)
        bundle_dir, manifest = _load_manifest(bundle_path_or_manifest)
        if manifest.get("schema") in (MANUSCRIPT_MANIFEST_SCHEMA, EVIDENCE_MANIFEST_SCHEMA):
            return _verify_manuscript_manifest(bundle_dir, manifest, project_root=project_root)
        if self.session is None:
            raise ValueError("Experiment bundle verification requires a database session.")
        mismatches = _hash_mismatches(bundle_dir, manifest)
        dangling: list[str] = []
        resolved: list[dict[str, Any]] = []
        for source_id in manifest.get("source_ids", []):
            resolved_id, note = await self._resolve_source(str(source_id))
            if resolved_id is None:
                dangling.append(str(source_id))
            elif note is not None:
                resolved.append(note)
        for source in manifest.get("sources", []):
            for citation in source.get("citations", []):
                citation_id = str(citation.get("citation_id") or "")
                if citation_id and await self.session.get(Citation, citation_id) is None:
                    dangling.append(citation_id)
        for run_id in manifest.get("run_ids", []):
            if await self.session.get(AgentRun, str(run_id)) is None and await self.session.get(ExperimentRun, str(run_id)) is None:
                dangling.append(str(run_id))
        dangling = sorted(dict.fromkeys(dangling))
        return VerificationResult(ok=not mismatches and not dangling, hash_mismatches=mismatches, dangling_ids=dangling, resolved_soft_deleted_or_merged=resolved)

    async def _resolve_source(self, source_id: str) -> tuple[str | None, dict[str, Any] | None]:
        current = source_id
        seen: set[str] = set()
        note: dict[str, Any] | None = None
        while current not in seen:
            seen.add(current)
            source = await self.session.get(Source, current)
            if source is not None:
                if source.trashed:
                    note = {"id": source_id, "resolved_id": source.id, "state": "soft-deleted"}
                elif current != source_id:
                    note = {"id": source_id, "resolved_id": source.id, "state": "merged"}
                return source.id, note
            tombstone = await self.session.get(SourceTombstone, current)
            if tombstone is None:
                return None, None
            current = tombstone.survivor_id
            note = {"id": source_id, "resolved_id": current, "state": "merged"}
        return None, None


def verify_manuscript_package(path: Path, *, project_root: Path | None = None) -> VerificationResult:
    """Verify a package's exported snapshot using only files alongside its manifest."""
    manifest_path = path / MANUSCRIPT_MANIFEST_NAME if path.is_dir() else path
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            return VerificationResult(ok=False, hash_mismatches=[MANUSCRIPT_MANIFEST_NAME])
        manifest = json.loads(manifest_path.read_bytes())
    except (ValueError, OSError):
        return VerificationResult(ok=False, hash_mismatches=[MANUSCRIPT_MANIFEST_NAME])
    return _verify_manuscript_manifest(manifest_path.parent, manifest, project_root=project_root)


def _verify_manuscript_manifest(
    bundle_dir: Path, manifest: Any, *, project_root: Path | None,
) -> VerificationResult:
    appendix_path = bundle_dir / EVIDENCE_APPENDIX_NAME
    if not isinstance(manifest, dict):
        return VerificationResult(ok=False, hash_mismatches=[MANUSCRIPT_MANIFEST_NAME])
    if manifest.get("schema") == MANUSCRIPT_MANIFEST_SCHEMA:
        if appendix_path.exists() or "evidence_appendix_hash" in manifest or "bundle_hash" in manifest:
            return VerificationResult(ok=False, hash_mismatches=[MANUSCRIPT_MANIFEST_NAME])
        return VerificationResult(ok=True)
    if manifest.get("schema") != EVIDENCE_MANIFEST_SCHEMA:
        return VerificationResult(ok=False, hash_mismatches=[MANUSCRIPT_MANIFEST_NAME])

    bundle_hash = manifest.get("bundle_hash")
    unsigned_manifest = {key: value for key, value in manifest.items() if key != "bundle_hash"}
    mismatches = []
    if bundle_hash != canonical_content_hash(unsigned_manifest):
        mismatches.append(MANUSCRIPT_MANIFEST_NAME)
    mismatches.extend(_manuscript_artifact_mismatches(bundle_dir, manifest.get("artifact_hashes")))

    try:
        if appendix_path.is_symlink() or not appendix_path.is_file():
            raise ValueError("evidence appendix must be a regular file in the package")
        appendix = EvidenceAppendix.model_validate_json(appendix_path.read_bytes())
    except (ValueError, OSError):
        return VerificationResult(ok=False, hash_mismatches=[*mismatches, EVIDENCE_APPENDIX_NAME])

    findings = [check_binding(entry.binding, entry.annotation) for entry in appendix.citations]
    citation_keys = manifest.get("citation_keys")
    if (
        appendix.manuscript_id != manifest.get("manuscript_id")
        or appendix.bundle_hash != bundle_hash
        or canonical_content_hash(appendix.model_dump(exclude={"bundle_hash"})) != manifest.get("evidence_appendix_hash")
        or findings != appendix.citations
        or not isinstance(citation_keys, list)
        or any(finding.binding.citation_key not in citation_keys for finding in findings)
    ):
        mismatches.append(EVIDENCE_APPENDIX_NAME)

    current = []
    if project_root is not None:
        try:
            current = check_project_evidence(project_root, [finding.binding for finding in findings])
        except (ValueError, OSError, RuntimeError):
            mismatches.append("annotation_sidecars")
    return VerificationResult(
        ok=not mismatches and all(finding.status == "verified" for finding in [*findings, *current]),
        hash_mismatches=mismatches,
        evidence=[finding.report() for finding in findings],
        current_evidence=[finding.report() for finding in current],
    )


def _manuscript_artifact_mismatches(bundle_dir: Path, hashes: Any) -> list[str]:
    if not isinstance(hashes, dict):
        return [MANUSCRIPT_MANIFEST_NAME]
    allowed_names = {"manuscript.docx", "manuscript.tex", "manuscript.html", "manuscript.pdf"}
    mismatches = []
    for name, expected in hashes.items():
        if name not in allowed_names:
            return [MANUSCRIPT_MANIFEST_NAME]
        path = bundle_dir / name
        try:
            if path.is_symlink() or not path.is_file() or file_content_hash(path) != expected:
                mismatches.append(name)
        except OSError:
            mismatches.append(name)
    return mismatches


def _load_manifest(value: str | Path | dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    if isinstance(value, dict):
        return Path("."), value
    path = Path(value)
    if path.is_dir():
        return path, json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    return path.parent, json.loads(path.read_text(encoding="utf-8"))


def _hash_mismatches(bundle_dir: Path, manifest: dict[str, Any]) -> list[str]:
    mismatches = []
    artifacts_root = (bundle_dir / "artifacts").resolve()
    for artifact in manifest.get("artifacts", []):
        relpath = str(artifact.get("path") or "")
        expected = str(artifact.get("content_hash") or "")
        if not relpath or "\x00" in relpath:
            mismatches.append(relpath)
            continue
        rel = Path(relpath)
        if rel.is_absolute() or ".." in rel.parts:
            mismatches.append(relpath)
            continue
        path = bundle_dir / "artifacts" / rel
        try:
            current = bundle_dir / "artifacts"
            symlink_found = current.is_symlink()
            if not symlink_found:
                for part in rel.parts:
                    current = current / part
                    if current.is_symlink():
                        symlink_found = True
                        break
            if symlink_found or path.is_symlink():
                mismatches.append(relpath)
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(artifacts_root) or resolved == artifacts_root:
                mismatches.append(relpath)
                continue
            if not path.is_file() or file_content_hash(path) != expected:
                mismatches.append(relpath)
        except OSError:
            mismatches.append(relpath)
    return mismatches
