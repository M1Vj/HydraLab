import asyncio
import hashlib
from pathlib import Path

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

def test_unreadable_queue_head_does_not_block_following_job(tmp_path, monkeypatch):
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
    original.mkdir()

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
