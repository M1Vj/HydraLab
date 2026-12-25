import asyncio
import hashlib
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hydra.app import create_app, hydra_project_root
from hydra.database.session import get_session_maker
from hydra.services.ingestion.worker import process_next_job


def _drain_one() -> object:
    async def drain():
        maker = get_session_maker()
        async with maker() as session:
            return await process_next_job(session, project_root=hydra_project_root())

    return asyncio.run(drain())


def test_background_ingest_enqueues_then_worker_completes(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())

    body = b"# Queued Paper\n\nRetrieval augmented generation notes for the queue.\n"
    resp = client.post(
        "/api/sources/ingest",
        files={"file": ("queued.md", body, "text/markdown")},
        data={"background": "true"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["ingestion"]["state"] == "queued"
    job_id = payload["ingestion"]["job_id"]
    source_id = payload["source"]["id"]

    queued = client.get("/api/ingestion/jobs").json()["jobs"]
    assert any(job["id"] == job_id and job["status"] == "queued" for job in queued)

    # The background loop is not started for a bare TestClient, so drive the
    # worker directly against the same database.
    result = _drain_one()
    assert result is not None
    assert result["state"] == "done"

    done = client.get("/api/ingestion/jobs").json()["jobs"]
    assert any(job["id"] == job_id and job["status"] == "done" for job in done)

    late_cancel = client.post(f"/api/ingestion/jobs/{job_id}/cancel")
    assert late_cancel.status_code == 200
    assert late_cancel.json()["job"]["status"] == "done"
    assert late_cancel.json()["job"]["failure_reason"] == ""

    # The queued conversion actually indexed the source: retrieval now finds it.
    retrieved = client.get("/api/sources/retrieve", params={"query": "retrieval augmented generation"}).json()
    assert any(hit["source_id"] == source_id for hit in retrieved["hits"])

    # An empty queue is a no-op.
    assert _drain_one() is None


def test_ingestion_job_lifecycle_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())

    body = b"# Paper\n\nContent to convert.\n"
    resp = client.post(
        "/api/sources/ingest",
        files={"file": ("paper.md", body, "text/markdown")},
        data={"background": "true"},
    )
    job_id = resp.json()["ingestion"]["job_id"]

    assert client.post(f"/api/ingestion/jobs/{job_id}/pause").json()["job"]["status"] == "paused"
    assert client.post(f"/api/ingestion/jobs/{job_id}/resume").json()["job"]["status"] == "queued"
    assert client.patch(f"/api/ingestion/jobs/{job_id}/priority", params={"priority": 5}).json()["job"]["priority"] == 5
    cancelled = client.post(f"/api/ingestion/jobs/{job_id}/cancel").json()["job"]
    assert cancelled["status"] == "failed"
    assert cancelled["failure_reason"] == "cancelled"
    # Retry revives a cancelled job back into the queue.
    retried = client.post(f"/api/ingestion/jobs/{job_id}/retry").json()["job"]
    assert retried["status"] == "queued"
    assert retried["retry_count"] == 1

    assert client.post("/api/ingestion/jobs/does-not-exist/pause").status_code == 404
    assert client.post("/api/ingestion/jobs/does-not-exist/cancel").status_code == 404


def test_resume_after_restart_requeues_interrupted_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())
    body = b"# Paper\n\nContent.\n"
    job_id = client.post(
        "/api/sources/ingest",
        files={"file": ("paper.md", body, "text/markdown")},
        data={"background": "true"},
    ).json()["ingestion"]["job_id"]

    from hydra.database.models import IngestionJob
    from hydra.services.ingestion.queue import IngestionQueue

    async def crash_then_recover():
        maker = get_session_maker()
        async with maker() as session:
            job = await session.get(IngestionJob, job_id)
            job.status = "running"  # simulate a crash mid-conversion
            session.add(job)
            await session.commit()
        async with maker() as session:
            await IngestionQueue(session).resume_after_restart()

    asyncio.run(crash_then_recover())

    jobs = client.get("/api/ingestion/jobs").json()["jobs"]
    assert next(job for job in jobs if job["id"] == job_id)["status"] == "queued"


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_unreadable_queue_head_does_not_block_following_job(tmp_path, monkeypatch, kind):
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("POSIX named pipes unavailable")
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())

    def enqueue(name, body):
        response = client.post(
            "/api/sources/ingest",
            files={"file": (name, body, "text/markdown")},
            data={"background": "true"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["ingestion"]["state"] == "queued"
        return payload["ingestion"]["job_id"]

    def jobs():
        return {job["id"]: job for job in client.get("/api/ingestion/jobs").json()["jobs"]}

    first_body = b"# First\n\nFirst fixture text.\n"
    first = enqueue("first.md", first_body)
    second = enqueue("second.md", b"# Second\n\nSecond fixture text.\n")
    assert first != second
    assert client.patch(f"/api/ingestion/jobs/{first}/priority", params={"priority": 5}).status_code == 200
    original = Path(jobs()[first]["source_path"])
    assert original.read_bytes() == first_body
    original.unlink()
    if kind == "fifo":
        os.mkfifo(original)
    else:
        original.mkdir()

    # Fail safely on regression instead of blocking the test process in open().
    open_path = Path.open

    def guard_open(path, *args, **kwargs):
        if path == original:
            pytest.fail("attempted to open a nonregular source")
        return open_path(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", guard_open)
        failed = _drain_one()
    assert failed["job_id"] == first
    assert failed["state"] == "failed"
    assert jobs()[first]["status"] == "failed"
    assert jobs()[first]["progress"] == 0
    assert jobs()[first]["failure_reason"]
    assert jobs()[second]["status"] == "queued"
    assert failed["artifacts"] == []

    completed = _drain_one()
    assert completed["job_id"] == second
    assert completed["state"] == "done"
    assert jobs()[second]["status"] == "done"

    if kind == "fifo":
        original.unlink()
    else:
        original.rmdir()
    original.write_bytes(first_body)
    response = client.post(f"/api/ingestion/jobs/{first}/retry")
    assert response.status_code == 200
    assert response.json()["job"]["retry_count"] == 1
    assert response.json()["job"]["status"] == "queued"
    retried = _drain_one()
    assert retried["job_id"] == first
    assert retried["state"] == "done"
    assert jobs()[first]["status"] == jobs()[second]["status"] == "done"
    assert _drain_one() is None

def test_unreadable_retry_does_not_retain_previous_attempt_hash(tmp_path, monkeypatch):
    from sqlmodel import select

    from hydra.database.models import IngestionArtifact, IngestionJob
    from hydra.services.ingestion.service import IngestionService
    from hydra.services.ingestion.types import IngestionError

    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())
    body = b"# Prior attempt\n\nFictional source.\n"
    response = client.post(
        "/api/sources/ingest",
        files={"file": ("retry.md", body, "text/markdown")},
        data={"background": "true"},
    )
    assert response.status_code == 200, response.text
    job_id = response.json()["ingestion"]["job_id"]

    async def read_job():
        maker = get_session_maker()
        async with maker() as session:
            job = await session.get(IngestionJob, job_id)
            rows = (await session.exec(
                select(IngestionArtifact).where(IngestionArtifact.job_id == job_id)
            )).all()
            return job.original_content_hash, job.status, job.source_path, len(rows)

    def fail_conversion(self, source):
        raise IngestionError("synthetic prior conversion failure")

    with monkeypatch.context() as patch:
        patch.setattr(IngestionService, "_convert", fail_conversion)
        assert _drain_one()["state"] == "failed"

    old_hash, status, source_path, artifacts = asyncio.run(read_job())
    assert (old_hash, status, artifacts) == (hashlib.sha256(body).hexdigest(), "failed", 0)

    original = Path(source_path)
    original.unlink()
    original.mkdir()
    assert client.post(f"/api/ingestion/jobs/{job_id}/retry").json()["job"]["retry_count"] == 1
    assert _drain_one()["state"] == "failed"
    assert asyncio.run(read_job()) == ("", "failed", source_path, 0)

    original.rmdir()
    replacement = b"# Restored attempt\n\nDifferent fictional bytes.\n"
    original.write_bytes(replacement)
    assert client.post(f"/api/ingestion/jobs/{job_id}/retry").json()["job"]["retry_count"] == 2
    assert _drain_one()["state"] == "done"
    digest, status, stored_path, artifacts = asyncio.run(read_job())
    assert (digest, status, stored_path) == (hashlib.sha256(replacement).hexdigest(), "done", source_path)
    assert artifacts > 0
    assert _drain_one() is None


@pytest.mark.parametrize("phase", ["preflight", "final", "preflight_retry"])
def test_committed_cancel_wins_before_ingestion_failure_or_publication(tmp_path, monkeypatch, phase):
    from sqlmodel import select
    from hydra.database.models import IngestionArtifact, IngestionJob, LexicalIndexEntry
    from hydra.services.ingestion import service as ingestion_module
    from hydra.services.ingestion.service import IngestionService
    from hydra.services.ingestion.types import ArtifactPayload, ArtifactSet

    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())
    original_bytes = b"# Fictional cancellation probe\n\nLocal fixture.\n"
    response = client.post(
        "/api/sources/ingest",
        files={"file": ("cancel.md", original_bytes, "text/markdown")},
        data={"background": "true"},
    )
    assert response.status_code == 200
    payload = response.json()
    job_id, source_id = payload["ingestion"]["job_id"], payload["source"]["id"]
    queued = next(job for job in client.get("/api/ingestion/jobs").json()["jobs"] if job["id"] == job_id)
    original = Path(queued["source_path"])
    cancel_calls = []

    def cancel():
        before = next(job for job in client.get("/api/ingestion/jobs").json()["jobs"] if job["id"] == job_id)
        assert before["status"] == "running"
        receipt = client.post(f"/api/ingestion/jobs/{job_id}/cancel")
        assert receipt.status_code == 200
        assert receipt.json()["job"]["failure_reason"] == "cancelled"
        cancel_calls.append(job_id)
        if phase == "preflight_retry":
            retry = client.post(f"/api/ingestion/jobs/{job_id}/retry")
            assert retry.status_code == 200
            assert retry.json()["job"]["status"] == "queued"
            assert retry.json()["job"]["retry_count"] == 1

    def cancel_then_hash_error(path):
        assert path == original.resolve()
        cancel()
        raise OSError("synthetic preflight fault after committed cancel")

    def cancel_then_convert(self, source):
        cancel()
        return ArtifactSet(
            engine="synthetic",
            artifacts=[ArtifactPayload(
                kind="markdown", engine="synthetic",
                relative_path=f"sources/derived/{source_id}/cancel-probe.md",
                content=b"# Synthetic extracted text", extraction_confidence=1.0,
            )],
        )

    with monkeypatch.context() as patch:
        if phase.startswith("preflight"):
            patch.setattr(ingestion_module, "_sha256_file", cancel_then_hash_error)
        else:
            patch.setattr(IngestionService, "_convert", cancel_then_convert)
        result = _drain_one()
    assert cancel_calls == [job_id]
    assert result["job_id"] == job_id
    assert result["state"] == "failed"
    if phase == "preflight_retry":
        assert result["stored_status"] == "queued"
        assert result["reason"] == "ingestion attempt no longer current"
    else:
        assert result["reason"] == "cancelled"
    assert result["artifacts"] == []

    async def verify():
        async with get_session_maker()() as session:
            job = await session.get(IngestionJob, job_id)
            rows = (await session.exec(select(IngestionArtifact).where(IngestionArtifact.job_id == job_id))).all()
            index = (await session.exec(select(LexicalIndexEntry).where(LexicalIndexEntry.source_id == source_id))).all()
            if phase == "preflight_retry":
                assert (job.status, job.retry_count, job.failure_reason) == ("queued", 1, "")
            else:
                assert (job.status, job.failure_reason) == ("failed", "cancelled")
            assert not rows and not index
    asyncio.run(verify())
    assert original.read_bytes() == original_bytes
    derived = tmp_path / "sources" / "derived" / source_id
    assert not any(p.is_file() for p in derived.rglob("*"))
    if phase == "preflight_retry":
        retried = _drain_one()
        assert retried["job_id"] == job_id and retried["state"] == "done"
    assert _drain_one() is None


def test_running_transition_rejects_superseded_start_token(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from hydra.database.models import IngestionJob
    from hydra.services.ingestion.queue import IngestionQueue
    from hydra.services.ingestion.service import IngestionService

    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())
    response = client.post(
        "/api/sources/ingest",
        files={"file": ("token.md", b"# Fictional attempt\n", "text/markdown")},
        data={"background": "true"},
    )
    assert response.status_code == 200
    job_id = response.json()["ingestion"]["job_id"]
    old_start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new_start = datetime(2026, 1, 2, tzinfo=timezone.utc)

    async def exercise():
        maker = get_session_maker()
        service = IngestionService()
        async with maker() as old:
            job = await old.get(IngestionJob, job_id)
            retry = job.retry_count
            await old.rollback()
            assert await service._update_attempt(old, job_id, retry, "queued", values={"status": "running", "started_at": old_start})
            await old.commit()
            job = await old.get(IngestionJob, job_id, populate_existing=True)
            token = job.started_at
            assert token is not None
            await old.rollback()
            async with maker() as successor:
                await IngestionQueue(successor).resume_after_restart()
                await successor.rollback()
                assert await service._update_attempt(successor, job_id, retry, "queued", values={"status": "running", "started_at": new_start})
                await successor.commit()
                current = await successor.get(IngestionJob, job_id, populate_existing=True)
                successor_token = current.started_at
                assert successor_token is not None and successor_token != token
                assert current.retry_count == retry
            assert not await service._update_attempt(old, job_id, retry, "running", started_at=token, values={"status": "done"})
            stopped = await service._stopped_result(old, job_id)
            assert stopped["state"] == "failed" and stopped["stored_status"] == "running"
            assert stopped["artifacts"] == []
            assert await service._update_attempt(old, job_id, retry, "running", started_at=successor_token, values={"progress": 17})
            await old.commit()
        async with maker() as fresh:
            current = await fresh.get(IngestionJob, job_id)
            assert (current.status, current.progress, current.retry_count) == ("running", 17, retry)
            assert current.started_at == successor_token
    asyncio.run(exercise())


@pytest.mark.parametrize("state, expected_kind", [("done", "source.ingested"), ("failed", "source.ingest.incomplete")])
def test_foreground_ingest_event_matches_outcome(tmp_path, monkeypatch, state, expected_kind):
    from hydra.services.ingestion.service import IngestionService

    monkeypatch.setenv("HYDRA_HOME", str(tmp_path))
    client = TestClient(create_app())

    async def result(self, session, **kwargs):
        if state == "failed":
            return {"state": "failed", "job_id": "synthetic-job", "artifacts": [], "reason": "cancelled"}
        return {"state": "done", "job_id": "synthetic-job", "artifacts": [{"id": "synthetic-artifact"}]}
    monkeypatch.setattr(IngestionService, "ingest", result)
    response = client.post("/api/sources/ingest", files={"file": ("event.md", b"# Fictional event\n", "text/markdown")})
    assert response.status_code == 200
    assert response.json()["ingestion"]["state"] == state
    events = client.get("/api/events").json()["events"]
    relevant = [event for event in events if event["kind"] in {"source.ingested", "source.ingest.incomplete"}]
    assert [event["kind"] for event in relevant] == [expected_kind]
    if state == "failed":
        assert "did not complete" in relevant[0]["message"]
    else:
        assert relevant[0]["message"].startswith("Ingested ")
