"""Citation bindings and the minimal annotation snapshots used to verify them."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from hydra.services.annotations.sidecar import annotation_sidecar_path, compute_quote_hash, read_sidecar_records


EVIDENCE_BINDINGS_NAME = "evidence-bindings.json"
EVIDENCE_APPENDIX_NAME = "evidence-appendix.json"
EVIDENCE_APPENDIX_SCHEMA = "hydralab.manuscript-evidence.v1"
EvidenceStatus = Literal["verified", "drifted", "missing_annotation"]


class EvidenceBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    citation_key: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    annotation_id: str = Field(min_length=1)
    page: int = Field(ge=1)
    char_offset: int | None = Field(default=None, ge=0)
    quote_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


EVIDENCE_BINDINGS = TypeAdapter(list[EvidenceBinding])


class AnnotationSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    page: int = Field(ge=1)
    char_offset: int | None = Field(ge=0)
    text: str


class EvidenceFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    binding: EvidenceBinding
    status: EvidenceStatus
    annotation: AnnotationSnapshot | None

    def report(self) -> dict[str, object]:
        """Return the finding without disclosing the annotation text."""
        return {**self.binding.model_dump(), "status": self.status}


class EvidenceAppendix(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["hydralab.manuscript-evidence.v1"]
    manuscript_id: str = Field(min_length=1)
    citations: list[EvidenceFinding] = Field(min_length=1)
    bundle_hash: str


def check_binding(binding: EvidenceBinding, annotation: AnnotationSnapshot | None) -> EvidenceFinding:
    if annotation is None:
        status = "missing_annotation"
    elif (
        binding.quote_hash != compute_quote_hash(annotation.text)
        or binding.page != annotation.page
        or (binding.char_offset is not None and binding.char_offset != annotation.char_offset)
    ):
        status = "drifted"
    else:
        status = "verified"
    return EvidenceFinding(binding=binding, status=status, annotation=annotation)


def check_project_evidence(project_root: Path, bindings: list[EvidenceBinding]) -> list[EvidenceFinding]:
    # Capture one version of each source's sidecar for the whole build.
    ids_by_source: dict[str, set[str]] = {}
    for binding in bindings:
        ids_by_source.setdefault(binding.source_id, set()).add(binding.annotation_id)
    records_by_source = {
        source_id: _source_snapshots(project_root, source_id, annotation_ids)
        for source_id, annotation_ids in ids_by_source.items()
    }
    return [
        check_binding(binding, records_by_source[binding.source_id].get(binding.annotation_id))
        for binding in bindings
    ]


def _source_snapshots(
    project_root: Path, source_id: str, annotation_ids: set[str],
) -> dict[str, AnnotationSnapshot]:
    path = annotation_sidecar_path(project_root, source_id)
    if not path.resolve().is_relative_to(project_root.resolve()):
        raise ValueError("annotation sidecar is outside the project")
    snapshots: dict[str, AnnotationSnapshot] = {}
    for record in read_sidecar_records(project_root, source_id):
        annotation_id = record.get("sidecar_record_id")
        if not isinstance(annotation_id, str) or annotation_id not in annotation_ids or record.get("source_id") != source_id:
            continue
        if annotation_id in snapshots:
            raise ValueError("annotation sidecar contains a duplicate bound annotation ID")
        snapshots[annotation_id] = AnnotationSnapshot(
            page=record.get("page"),
            char_offset=record.get("char_offset"),
            text=record.get("text"),
        )
    return snapshots
