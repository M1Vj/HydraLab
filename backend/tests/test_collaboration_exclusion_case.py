"""Synthetic filename tests for protected collaboration context."""

import pytest

from hydra.collaboration.exclusion import DocumentCandidate, SyncExclusionFilter


@pytest.mark.parametrize(
    "path",
    [
        "notes/SOUL.md",
        "notes/soul.md",
        "notes/nested/SoUl.MD",
        "notes/user.md",
        "notes/MeMoRy.md",
        "writing/manuscripts/hydra.MD",
        "notes/USER.md",
        "notes/MEMORY.md",
        "writing/manuscripts/HYDRA.md",
        "notes\\nested\\memory.md",
    ],
)
def test_protected_context_basename_is_not_serialized_under_any_casing(path):
    candidate = DocumentCandidate(path, "note", "Fictional sample text.")
    exclusion = SyncExclusionFilter()
    decision = exclusion.decide(candidate)
    assert not decision.allowed
    assert decision.reason == "protected context file"
    assert exclusion.serialize(candidate) is None


@pytest.mark.parametrize("path", ["notes/ordinary.md", "notes/soul-notes.md"])
def test_nonprotected_synthetic_notes_remain_collaborative(path):
    candidate = DocumentCandidate(path, "note", "Fictional sample text.")
    exclusion = SyncExclusionFilter()
    assert exclusion.decide(candidate).allowed
    assert exclusion.serialize(candidate) == candidate.content.encode("utf-8")
