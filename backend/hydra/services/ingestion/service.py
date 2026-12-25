from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import update

from sqlmodel.ext.asyncio.session import AsyncSession

from hydra.database.models import (
    ConversionWarning,
    ExtractedImage,
    IngestionArtifact,
    IngestionJob,
    LexicalIndexEntry,
)
from hydra.services.ingestion.adapters import DoclingAdapter, LightExtractorAdapter, OptionalGrobidAdapter
from hydra.services.ingestion.safety import IngestionLimits, safe_artifact_path, validate_source_file
from hydra.services.ingestion.types import (
    CONNECT_ONCE_STATE,
    TRUST_LEVEL_UNTRUSTED,
    ArtifactPayload,
    ArtifactSet,
    EngineAdapter,
    IncompleteExtractionError,
    IngestionError,
    IngestionSource,
    MissingModelError,
    QuarantineError,
)

# Retrieval chunking: index the whole extracted document as overlapping windows
# rather than a single truncated prefix, so passages past the first page are
# still findable. Windows align to whitespace to avoid cutting mid-word, and the
# small overlap keeps a passage that straddles a boundary intact in one chunk.
_CHUNK_TARGET_CHARS = 1200
_CHUNK_OVERLAP_CHARS = 150


def chunk_document_text(
    text: str,
    *,
    target: int = _CHUNK_TARGET_CHARS,
    overlap: int = _CHUNK_OVERLAP_CHARS,
) -> list[tuple[int, str]]:
    """Split text into overlapping (char_offset, chunk_text) windows."""
    text = text.strip()
    if not text:
        return []
    chunks: list[tuple[int, str]] = []
    length = len(text)
    start = 0
    while start < length:
        end = min(start + target, length)
        if end < length:
            # Prefer a newline break, else a space, within the tail of the window.
            floor = start + overlap
            boundary = max(text.rfind("\n", floor, end), text.rfind(" ", floor, end))
            if boundary > start:
                end = boundary
        chunk = text[start:end].strip()
        if chunk:
            chunks.append((start, chunk))
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


class IngestionService:
    def __init__(
        self,
        *,
        primary_adapter: EngineAdapter | None = None,
        fallback_adapter: EngineAdapter | None = None,
        reference_adapter: OptionalGrobidAdapter | None = None,
        limits: IngestionLimits | None = None,
    ):
        self.limits = limits or IngestionLimits()
        self.primary_adapter = primary_adapter or DoclingAdapter(limits=self.limits)
        self.fallback_adapter = fallback_adapter or LightExtractorAdapter(limits=self.limits)
        self.reference_adapter = reference_adapter or OptionalGrobidAdapter(enabled=False)

    async def ingest(
        self,
        session: AsyncSession,
        *,
        source_id: str,
        title: str,
        source_path: Path,
        project_root: Path,
        declared_mime: str = "",
        job: IngestionJob | None = None,
    ) -> dict[str, object]:
        new_job = job is None
        attempted_start = _now()
        if new_job:
            job = IngestionJob(
                source_id=source_id, source_path=str(source_path), status="running",
                progress=5, original_content_hash="", started_at=attempted_start,
            )
            job_id, retry_count = job.id, job.retry_count
            session.add(job)
            await session.commit()
        else:
            assert job is not None
            job_id, retry_count = job.id, job.retry_count
            await session.rollback()  # worker session only selected the queued job/source
            if not await self._update_attempt(
                session, job_id, retry_count, "queued",
                values={"status": "running", "progress": 5, "original_content_hash": "", "started_at": attempted_start},
            ):
                return await self._stopped_result(session, job_id)
            await session.commit()

        # Read the persisted attempt token, not an unrefreshed ORM snapshot.
        current = await session.get(IngestionJob, job_id, populate_existing=True)
        if (
            current is None or current.status != "running" or current.retry_count != retry_count
            or current.started_at is None or _utc(current.started_at) != _utc(attempted_start)
        ):
            return await self._stopped_result(session, job_id)
        started_at = current.started_at
        await session.rollback()  # discard the read transaction; keep scalar token

        written_paths: list[Path] = []
        try:
            project_root = project_root.resolve()
            source_path = source_path.resolve()
            source = IngestionSource(
                source_id=source_id, title=title, path=source_path,
                project_root=project_root, declared_mime=declared_mime,
            )
            original_hash = _sha256_file(source_path) if source_path.exists() else ""
            hash_values = {"original_content_hash": original_hash}
            if new_job:
                hash_values["source_path"] = str(source_path)
            if not await self._update_attempt(
                session, job_id, retry_count, "running", started_at=started_at, values=hash_values,
            ):
                return await self._stopped_result(session, job_id)
            await session.commit()
            validate_source_file(source_path, declared_mime=declared_mime, limits=self.limits)
            artifact_set = self._convert(source)
            if _sha256_file(source_path) != original_hash:
                raise IngestionError("original source changed during ingestion")
            notes = list(artifact_set.notes)
            reference_result = self.reference_adapter.resolve(source)
            notes.extend(reference_result.notes)
            artifact_set = _append_reference_artifact(artifact_set, source, reference_result.engine, reference_result.metadata, reference_result.notes)

            # SQLite conditional DML takes the writer lock before artifact writes.
            # Done remains invisible until the same transaction commits its rows.
            finished = _now()
            if not await self._update_attempt(
                session, job_id, retry_count, "running", started_at=started_at,
                values={"status": "done", "progress": 100, "failure_reason": "", "notes_json": json.dumps(notes, sort_keys=True), "completed_at": finished, "updated_at": finished},
            ):
                return await self._stopped_result(session, job_id)
            artifact_rows = await self._persist_artifacts(session, source, job_id, artifact_set, written_paths)
            result = {
                "state": "done", "job_id": job_id, "engine": artifact_set.engine,
                "artifacts": [row.model_dump() for row in artifact_rows], "notes": notes,
            }
            await session.commit()
            return result
        except MissingModelError as exc:
            return await self._finish_failure(session, job_id, retry_count, started_at, written_paths, "failed", str(exc), connect_once=True)
        except QuarantineError as exc:
            return await self._finish_failure(session, job_id, retry_count, started_at, written_paths, "quarantined", str(exc))
        except IngestionError as exc:
            return await self._finish_failure(session, job_id, retry_count, started_at, written_paths, "failed", str(exc))
        except Exception as exc:
            return await self._finish_failure(session, job_id, retry_count, started_at, written_paths, "failed", str(exc) or exc.__class__.__name__)

    def _convert(self, source: IngestionSource) -> ArtifactSet:
        try:
            artifact_set = self.primary_adapter.convert(source, source.project_root / "sources" / "derived" / source.source_id)
            if not artifact_set.has_text():
                raise IncompleteExtractionError("primary adapter produced no text")
            return artifact_set
        except IncompleteExtractionError:
            return self.fallback_adapter.convert(source, source.project_root / "sources" / "derived" / source.source_id)

    async def _persist_artifacts(
        self,
        session: AsyncSession,
        source: IngestionSource,
        job_id: str,
        artifact_set: ArtifactSet,
        written_paths: list[Path],
    ) -> list[IngestionArtifact]:
        rows: list[IngestionArtifact] = []
        image_parent: IngestionArtifact | None = None
        for artifact in artifact_set.artifacts:
            path = _write_artifact(source.project_root, artifact)
            written_paths.append(path)
            row = IngestionArtifact(
                source_id=source.source_id,
                job_id=job_id,
                engine=artifact.engine,
                kind=artifact.kind,
                path=str(path.relative_to(source.project_root)),
                content_hash=hashlib.sha256(artifact.content).hexdigest(),
                extraction_confidence=artifact.extraction_confidence,
                trust_level=TRUST_LEVEL_UNTRUSTED,
                warnings_json=json.dumps([*artifact_set.warnings, *artifact.warnings], sort_keys=True),
                metadata_json=json.dumps(artifact.metadata, sort_keys=True),
            )
            session.add(row)
            await session.flush()
            rows.append(row)
            if artifact.kind == "markdown" and artifact.content.strip():
                image_parent = row
                full_text = artifact.content.decode("utf-8", errors="ignore")
                for chunk_index, (char_offset, chunk_text) in enumerate(chunk_document_text(full_text)):
                    session.add(
                        LexicalIndexEntry(
                            source_id=source.source_id,
                            chunk_id=f"{row.id}:{chunk_index}",
                            locator=json.dumps(
                                {
                                    "artifact_id": row.id,
                                    "path": row.path,
                                    "chunk_index": chunk_index,
                                    "char_offset": char_offset,
                                }
                            ),
                            text=chunk_text,
                            trust_level=TRUST_LEVEL_UNTRUSTED,
                        )
                    )
            for warning in [*artifact_set.warnings, *artifact.warnings]:
                session.add(
                    ConversionWarning(
                        source_id=source.source_id,
                        job_id=job_id,
                        artifact_id=row.id,
                        code=_warning_code(warning),
                        message=warning,
                    )
                )

        for image in artifact_set.images:
            path = safe_artifact_path(source.project_root, image.relative_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image.content)
            written_paths.append(path)
            session.add(
                ExtractedImage(
                    source_id=source.source_id,
                    artifact_id=image_parent.id if image_parent else None,
                    path=str(path.relative_to(source.project_root)),
                    page=image.page,
                    bbox=json.dumps(image.bbox, sort_keys=True),
                    caption=image.caption,
                    trust_level=TRUST_LEVEL_UNTRUSTED,
                )
            )

        return rows

    async def _rollback_artifacts(self, session: AsyncSession, written_paths: list[Path]) -> None:
        await session.rollback()
        for path in reversed(written_paths):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass

    async def _update_attempt(
        self, session: AsyncSession, job_id: str, retry_count: int, expected_status: str,
        *, values: dict[str, object], started_at: datetime | None = None,
    ) -> bool:
        stmt = update(IngestionJob).where(
            IngestionJob.id == job_id, IngestionJob.status == expected_status,
            IngestionJob.retry_count == retry_count,
        )
        if expected_status == "running":
            if started_at is None:
                raise RuntimeError("missing ingestion attempt token")
            stmt = stmt.where(IngestionJob.started_at == started_at)
        # No unconditional ORM status write or autoflush before the fence.
        result = await session.exec(stmt.values(**values).execution_options(synchronize_session=False, autoflush=False))
        return getattr(result, "rowcount", -1) == 1

    async def _stopped_result(self, session: AsyncSession, job_id: str) -> dict[str, object]:
        await session.rollback()
        current = await session.get(IngestionJob, job_id, populate_existing=True)
        stored_status = current.status if current is not None else None
        reason = current.failure_reason if current is not None and current.status == "failed" and current.failure_reason else "ingestion attempt no longer current"
        # A different attempt's done state is not success for this invocation.
        result = {"state": "failed", "job_id": job_id, "artifacts": [], "reason": reason, "stored_status": stored_status}
        await session.rollback()
        return result

    async def _finish_failure(
        self, session: AsyncSession, job_id: str, retry_count: int, started_at: datetime,
        written_paths: list[Path], status: str, reason: str, *, connect_once: bool = False,
    ) -> dict[str, object]:
        await self._rollback_artifacts(session, written_paths)
        finished = _now()
        if not await self._update_attempt(
            session, job_id, retry_count, "running", started_at=started_at,
            values={"status": status, "failure_reason": reason, "progress": 0, "completed_at": finished, "updated_at": finished},
        ):
            return await self._stopped_result(session, job_id)
        await session.commit()
        if connect_once:
            return {"state": CONNECT_ONCE_STATE, "job_id": job_id, "artifacts": [], "notes": [reason]}
        return {"state": status, "job_id": job_id, "artifacts": [], "reason": reason}



def _append_reference_artifact(
    artifact_set: ArtifactSet,
    source: IngestionSource,
    engine: str,
    metadata: dict[str, object],
    notes: list[str],
) -> ArtifactSet:
    base = f"sources/derived/{source.source_id}"
    artifact = ArtifactPayload(
        kind="reference_metadata",
        engine=engine,
        relative_path=f"{base}/reference-metadata.json",
        content=json.dumps({"metadata": metadata, "notes": notes}, sort_keys=True, indent=2).encode("utf-8"),
        extraction_confidence=0.75,
        warnings=notes,
        metadata=metadata,
    )
    return ArtifactSet(
        engine=artifact_set.engine,
        artifacts=[*artifact_set.artifacts, artifact],
        images=artifact_set.images,
        warnings=artifact_set.warnings,
        notes=[*artifact_set.notes, *notes],
    )


def _write_artifact(project_root: Path, artifact: ArtifactPayload) -> Path:
    path = safe_artifact_path(project_root, artifact.relative_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(artifact.content)
    return path


def _sha256_file(path: Path) -> str:
    if not path.is_file():
        raise IngestionError("ingestion source is not a regular file")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _warning_code(warning: str) -> str:
    return warning.split(":", 1)[0].strip().lower().replace(" ", "-")[:80] or "warning"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)
