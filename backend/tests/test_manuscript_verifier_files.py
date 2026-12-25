"""Offline manuscript verifier checks for nonregular package metadata."""

import json
import os
from pathlib import Path

import pytest

from hydra.reproducibility.evidence import EVIDENCE_APPENDIX_NAME
from hydra.reproducibility.manifest import (
    EVIDENCE_MANIFEST_SCHEMA,
    MANUSCRIPT_MANIFEST_NAME,
    MANUSCRIPT_MANIFEST_SCHEMA,
    canonical_content_hash,
)
from hydra.reproducibility.verifier import ManifestVerifier, verify_manuscript_package


@pytest.mark.parametrize("filename", [MANUSCRIPT_MANIFEST_NAME, EVIDENCE_APPENDIX_NAME])
@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_nonregular_package_metadata_is_rejected_without_read(tmp_path, monkeypatch, filename, kind):
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("POSIX named pipes unavailable")
    if filename == EVIDENCE_APPENDIX_NAME:
        manifest = {"schema": EVIDENCE_MANIFEST_SCHEMA, "artifact_hashes": {}}
        manifest["bundle_hash"] = canonical_content_hash(manifest)
        (tmp_path / MANUSCRIPT_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    target = tmp_path / filename
    if kind == "fifo":
        os.mkfifo(target)
    else:
        target.mkdir()
    read_bytes = Path.read_bytes

    def guarded_read(path):
        if path == target:
            raise AssertionError("nonregular package metadata reached read")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    result = verify_manuscript_package(tmp_path)
    assert not result.ok
    assert result.hash_mismatches == [filename]
    assert target.exists()


@pytest.mark.asyncio
async def test_verifier_rejects_directory_with_nested_valid_manifest(tmp_path):
    directory = tmp_path / MANUSCRIPT_MANIFEST_NAME
    directory.mkdir()
    (directory / MANUSCRIPT_MANIFEST_NAME).write_text(
        json.dumps({"schema": MANUSCRIPT_MANIFEST_SCHEMA}), encoding="utf-8",
    )
    result = await ManifestVerifier().verify(tmp_path)
    assert not result.ok
    assert result.hash_mismatches == [MANUSCRIPT_MANIFEST_NAME]


def test_regular_v1_manifest_still_verifies(tmp_path):
    manifest = {"schema": MANUSCRIPT_MANIFEST_SCHEMA}
    (tmp_path / MANUSCRIPT_MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_manuscript_package(tmp_path).ok
