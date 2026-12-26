from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.license_gate import (
    LicenseRow,
    _split_dependency_cells,
    cleared_bundled_dependencies,
    evaluate_license_rows,
    parse_dependency_register,
)
from scripts.package_macos import validate_signed_notarized_artifact
from scripts.release import build_channel_metadata, channel_feed_path


def test_license_gate_fails_seeded_agpl_bundled_dependency():
    findings = evaluate_license_rows(
        [
            LicenseRow(name="bad-agpl", spdx="AGPL-3.0-only", role="bundled-dependency"),
            LicenseRow(name="reference-agpl", spdx="AGPL-3.0-only", role="reference-only"),
        ]
    )

    assert len(findings) == 1
    assert findings[0].name == "bad-agpl"
    assert findings[0].spdx == "AGPL-3.0-only"


@pytest.mark.parametrize("role", ["Bundled-Dependency", "BUNDLED-DEPENDENCY", " bundled-dependency "])
def test_license_gate_catches_case_or_whitespace_varied_bundled_role(role):
    findings = evaluate_license_rows(
        [LicenseRow(name="sneaky-agpl", spdx="AGPL-3.0-only", role=role)]
    )

    assert len(findings) == 1
    assert findings[0].name == "sneaky-agpl"


def test_parse_dependency_register_rejects_malformed_row():
    markdown = (
        "## Dependency Licensing Register\n\n"
        "| Name | SPDX license | Provenance | Role |\n"
        "| --- | --- | --- | --- |\n"
        "| broken | MIT |\n"
    )

    with pytest.raises(ValueError, match="Malformed dependency register row"):
        parse_dependency_register(markdown)


@pytest.mark.parametrize(
    "note", ["verify --- required", "SPDX license awaiting correction", "---", ":---:", "SPDX license"]
)
def test_license_gate_preserves_rows_with_header_like_notes(note):
    markdown = (
        "## Dependency Licensing Register\n\n"
        "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |\n"
        "| :--- | ---: | :---: | --- | --- | --- | --- |\n"
        f"| denied | AGPL-3.0-only | yes | bundled-dependency | synthetic | review | {note} |\n"
        f"| unknown | UNKNOWN | ? | bundled-dependency | synthetic | review | {note} |\n"
        f"| blank | | ? | bundled-dependency | synthetic | review | {note} |\n"
        f"| allowed | MIT | no | bundled-dependency | synthetic | review | {note} |\n"
        f"| external | AGPL-3.0-only | yes | reference-only | synthetic | review | {note} |\n"
        "## Next section\n"
        "| ignored | AGPL-3.0-only | yes | bundled-dependency | synthetic | review | ignored |\n"
    )

    rows = parse_dependency_register(markdown)
    assert rows == [
        LicenseRow("denied", "AGPL-3.0-only", "bundled-dependency"),
        LicenseRow("unknown", "UNKNOWN", "bundled-dependency"),
        LicenseRow("blank", "", "bundled-dependency"),
        LicenseRow("allowed", "MIT", "bundled-dependency"),
        LicenseRow("external", "AGPL-3.0-only", "reference-only"),
    ]
    policy = {"allowed_spdx": {"MIT"}, "denied_spdx_patterns": ("AGPL-3.0-*",)}
    findings = evaluate_license_rows(rows, **policy)
    assert [(finding.name, finding.reason) for finding in findings] == [
        ("denied", "denied SPDX id(s): AGPL-3.0-only"),
        ("unknown", "unrecognized SPDX id(s): UNKNOWN"),
        ("blank", "missing SPDX license identifier"),
    ]
    assert evaluate_license_rows(rows[3:], **policy) == []
    assert cleared_bundled_dependencies(rows[3:]) == [
        {"name": "allowed", "spdx": "MIT", "role": "bundled-dependency"}
    ]


@pytest.mark.parametrize(
    ("header", "divider", "row"),
    [
        (
            "| Name | SPDX license | Provenance | Role |",
            "| --- | --- | --- | --- |",
            "| allowed | MIT | synthetic | bundled-dependency |",
        ),
        (
            "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            "| allowed | MIT | no | bundled-dependency | synthetic | review | normal |",
        ),
    ],
)
def test_parse_dependency_register_skips_known_headers_and_dividers(header, divider, row):
    markdown = "\n".join(("## Dependency Licensing Register", header, divider, row))
    assert parse_dependency_register(markdown) == [LicenseRow("allowed", "MIT", "bundled-dependency")]


@pytest.mark.parametrize("row", ["| broken | verify --- required |", "| broken | SPDX license |"])
def test_parse_dependency_register_rejects_malformed_header_like_rows(row):
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Provenance | Role |\n"
        "| --- | --- | --- | --- |\n"
        f"{row}\n"
    )
    with pytest.raises(ValueError, match="Malformed dependency register row"):
        parse_dependency_register(markdown)


def test_parse_dependency_register_retains_header_like_data_cells():
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Provenance | Role |\n"
        "| --- | --- | --- | --- |\n"
        "| Name | SPDX license | synthetic | bundled-dependency |\n"
    )
    rows = parse_dependency_register(markdown)
    assert rows == [LicenseRow("Name", "SPDX license", "bundled-dependency")]
    findings = evaluate_license_rows(rows, allowed_spdx={"MIT"}, denied_spdx_patterns=("AGPL-3.0-*",))
    assert len(findings) == 1
    assert findings[0].reason == "unrecognized SPDX id(s): SPDX license"


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ("||MIT|synthetic|bundled-dependency|", ["", "MIT", "synthetic", "bundled-dependency"]),
        ("|name||synthetic|bundled-dependency||", ["name", "", "synthetic", "bundled-dependency", ""]),
        (r"|name|MIT|synthetic|bundled-dependency|note\||", ["name", "MIT", "synthetic", "bundled-dependency", "note|"]),
        (r"|name|MIT|synthetic|bundled-dependency|note\|", ["name", "MIT", "synthetic", "bundled-dependency", "note|"]),
    ],
)
def test_split_dependency_cells_preserves_empty_and_escaped_boundaries(row, expected):
    assert _split_dependency_cells(row) == expected


@pytest.mark.parametrize(
    ("row", "name", "spdx", "role", "reason"),
    [
        (
            r"|synthetic\|alias|AGPL-3.0-only|yes|bundled-dependency|synthetic|review|verify --- required \| note|",
            "synthetic|alias",
            "AGPL-3.0-only",
            "bundled-dependency",
            "denied SPDX id(s): AGPL-3.0-only",
        ),
        (
            r"|unknown|UNKNOWN||bundled-dependency|synthetic|review|last\|",
            "unknown",
            "UNKNOWN",
            "bundled-dependency",
            "unrecognized SPDX id(s): UNKNOWN",
        ),
        (
            "|blank||yes|bundled-dependency|synthetic|review||",
            "blank",
            "",
            "bundled-dependency",
            "missing SPDX license identifier",
        ),
        (
            "|allowed|MIT||bundled-dependency",
            "allowed",
            "MIT",
            "bundled-dependency",
            None,
        ),
        (
            r"|synthetic\\alias|MIT|no|bundled-dependency|synthetic|review||",
            r"synthetic\\alias",
            "MIT",
            "bundled-dependency",
            None,
        ),
        (
            r"|external\|alias|AGPL-3.0-only||reference-only|synthetic|review||",
            "external|alias",
            "AGPL-3.0-only",
            "reference-only",
            None,
        ),
    ],
)
def test_license_gate_preserves_policy_columns_with_escaped_pipes_and_empty_cells(
    row, name, spdx, role, reason,
):
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        f"{row}\n"
    )
    rows = parse_dependency_register(markdown)
    assert rows == [LicenseRow(name, spdx, role)]
    findings = evaluate_license_rows(rows, allowed_spdx={"MIT"}, denied_spdx_patterns=("AGPL-3.0-*",))
    assert [(finding.name, finding.reason) for finding in findings] == (
        [(name, reason)] if reason is not None else []
    )


@pytest.mark.parametrize(
    "row",
    [
        "||AGPL-3.0-only|yes|bundled-dependency|synthetic|review|fictitious|",
        "| |AGPL-3.0-only|yes|bundled-dependency|synthetic|review|fictitious|",
        "||AGPL-3.0-only|yes|bundled-dependency",
    ],
)
def test_parse_dependency_register_rejects_missing_dependency_name(row):
    markdown = f"## Dependency Licensing Register\n{row}\n"
    with pytest.raises(ValueError, match="Malformed dependency register row.*missing dependency name"):
        parse_dependency_register(markdown)


@pytest.mark.parametrize("count", [2, 3, 4])
@pytest.mark.parametrize("location", ["name", "notes"])
def test_parse_dependency_register_rejects_ambiguous_escaped_pipes(count, location):
    backslashes = "\\" * count
    if location == "name":
        row = f"|synthetic{backslashes}|alias|AGPL-3.0-only|yes|bundled-dependency|synthetic|review|note|"
    else:
        row = f"|synthetic|AGPL-3.0-only|yes|bundled-dependency|synthetic|review|note{backslashes}|"
    markdown = f"## Dependency Licensing Register\n{row}\n"
    with pytest.raises(ValueError, match="Malformed dependency register row.*ambiguous escaped pipe"):
        parse_dependency_register(markdown)


@pytest.mark.parametrize(
    ("header", "divider", "row", "width"),
    [
        (
            "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            r"|pkg\|AGPL-3.0-only|yes|bundled-dependency|synthetic|review|note|",
            7,
        ),
        (
            "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- |",
            r"|pkg\|alias|MIT|no|bundled-dependency|synthetic|review|note|extra|",
            7,
        ),
        (
            "| Name | SPDX license | Provenance | Role |",
            "| --- | --- | --- | --- |",
            r"|pkg\|alias|AGPL-3.0-only|yes|bundled-dependency|synthetic|review|note|",
            4,
        ),
    ],
)
def test_parse_dependency_register_rejects_escaped_rows_with_wrong_header_width(
    header, divider, row, width,
):
    markdown = "\n".join(("## Dependency Licensing Register", header, divider, row))
    with pytest.raises(
        ValueError, match=rf"Malformed dependency register row.*expected {width} columns with escaped pipe",
    ):
        parse_dependency_register(markdown)


def test_license_gate_accepts_escaped_row_under_four_column_header():
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Provenance | Role |\n"
        "| :--- | ---: | --- | :---: |\n"
        r"|pkg\|alias|AGPL-3.0-only|synthetic|bundled-dependency|" "\n"
    )
    rows = parse_dependency_register(markdown)
    assert rows == [LicenseRow("pkg|alias", "AGPL-3.0-only", "bundled-dependency")]
    findings = evaluate_license_rows(
        rows, allowed_spdx={"MIT"}, denied_spdx_patterns=("AGPL-3.0-*",),
    )
    assert [(finding.name, finding.reason) for finding in findings] == [
        ("pkg|alias", "denied SPDX id(s): AGPL-3.0-only"),
    ]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("", ""),
        ("| --- | --- | --- | --- |\n", ""),
        ("", "| Name | SPDX license | Provenance | Role |\n| --- | --- | --- | --- |\n"),
    ],
)
def test_parse_dependency_register_requires_recognized_header_before_escaped_row(before, after):
    markdown = (
        "## Dependency Licensing Register\n"
        f"{before}"
        r"|pkg\|alias|AGPL-3.0-only|synthetic|bundled-dependency|" "\n"
        f"{after}"
    )
    with pytest.raises(
        ValueError, match="Malformed dependency register row.*escaped pipe requires a recognized header",
    ):
        parse_dependency_register(markdown)


def test_parse_dependency_register_keeps_unescaped_headerless_row():
    markdown = (
        "## Dependency Licensing Register\n"
        "|pkg|MIT|synthetic|bundled-dependency|\n"
    )
    assert parse_dependency_register(markdown) == [LicenseRow("pkg", "MIT", "bundled-dependency")]


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (
            r"|pkg\|AGPL-3.0-only|yes|bundled-dependency|synthetic|review|note|padding|",
            "unknown role with escaped pipe",
        ),
        (
            r"|synthetic\|AGPL-3.0-only|strong|bundled-dependency|reference-only|review|note|padding|",
            "role label in Copyleft",
        ),
        (
            r"|pkg\|alias|MIT|Bundled-Dependency (Phase 2)|reference-only|synthetic|review|note|",
            "role label in Copyleft",
        ),
    ],
)
def test_parse_dependency_register_rejects_escaped_rows_with_shifted_role_columns(row, reason):
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        f"{row}\n"
    )
    with pytest.raises(ValueError, match=reason):
        parse_dependency_register(markdown)


@pytest.mark.parametrize(
    "role",
    [
        "bundled-dependency", "optional-non-bundled", "dev-tool", "reference-only",
        "bundled-dependency (Phase 2)", "bundled-dependency (data)", " BUNDLED-DEPENDENCY ",
    ],
)
def test_parse_dependency_register_preserves_known_role_labels_in_escaped_rows(role):
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        rf"|pkg\|alias|MIT|no|{role}|synthetic|review|note|" "\n"
    )
    assert parse_dependency_register(markdown) == [LicenseRow("pkg|alias", "MIT", role.strip())]


def test_parse_dependency_register_rejects_unknown_role_under_four_column_header_if_escaped():
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Provenance | Role |\n"
        "| --- | --- | --- | --- |\n"
        r"|pkg\|alias|MIT|synthetic|unrecognized|" "\n"
    )
    with pytest.raises(ValueError, match="unknown role with escaped pipe"):
        parse_dependency_register(markdown)


def test_parse_dependency_register_preserves_free_text_provenance_in_escaped_four_column_row():
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Provenance | Role |\n"
        "| --- | --- | --- | --- |\n"
        r"|pkg\|alias|MIT|bundled-dependency|reference-only|" "\n"
    )
    assert parse_dependency_register(markdown) == [LicenseRow("pkg|alias", "MIT", "reference-only")]


def test_parse_dependency_register_preserves_unescaped_role_behavior():
    markdown = (
        "## Dependency Licensing Register\n"
        "| Name | SPDX license | Copyleft? | Role | Distribution impact | Review status | Notes |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        "|pkg|MIT|bundled-dependency|unrecognized|synthetic|review|note|\n"
    )
    assert parse_dependency_register(markdown) == [LicenseRow("pkg", "MIT", "unrecognized")]


def test_real_attribution_register_passes_license_gate():
    rows = parse_dependency_register(Path("ATTRIBUTION.md").read_text(encoding="utf-8"))

    findings = evaluate_license_rows(rows)

    assert findings == []


def test_package_gate_rejects_signed_but_unnotarized_artifact(tmp_path):
    artifact = tmp_path / "HydraLab.app"
    artifact.mkdir()
    (artifact / "release-manifest.json").write_text(json.dumps({"signed": True, "notarized": False}))

    result = validate_signed_notarized_artifact(artifact)

    assert result.ok is False
    assert "not notarized" in result.message


def test_package_gate_accepts_signed_and_notarized_artifact(tmp_path):
    artifact = tmp_path / "release-manifest.json"
    artifact.write_text(json.dumps({"signed": True, "notarized": True}))

    result = validate_signed_notarized_artifact(artifact)

    assert result.ok is True


def test_release_channel_metadata_supports_three_channels():
    for channel in ("stable", "preview", "dev"):
        metadata = build_channel_metadata(channel=channel, version="1.4.0", artifact=f"HydraLab-{channel}.dmg")
        assert metadata.channel == channel
        assert channel_feed_path(channel) == f"releases/{channel}/latest.json"


@pytest.mark.parametrize("spdx", ["", "   ", "()", "/", ",", "( / , )"])
def test_license_gate_rejects_bundled_rows_without_license_identifiers(spdx):
    findings = evaluate_license_rows(
        [LicenseRow(name="missing-license", spdx=spdx, role="bundled-dependency")]
    )
    assert len(findings) == 1
    assert findings[0].name == "missing-license"
    assert findings[0].spdx == spdx
    assert "missing SPDX" in findings[0].reason


@pytest.mark.parametrize("role", ["reference-only", "dev-tool", "optional-non-bundled"])
def test_license_gate_preserves_nonbundled_empty_license_exclusions(role):
    assert evaluate_license_rows([LicenseRow(name="external", spdx="", role=role)]) == []


def test_license_gate_blank_license_cli_fails_without_writing_evidence(tmp_path):
    import subprocess

    register = tmp_path / "ATTRIBUTION.md"
    register.write_text(
        "## Dependency Licensing Register\n\n"
        "| Name | SPDX license | Provenance | Role |\n"
        "| --- | --- | --- | --- |\n"
        "| missing-license | | synthetic | bundled-dependency |\n",
        encoding="utf-8",
    )
    evidence = tmp_path / "evidence.json"
    result = subprocess.run(
        [sys.executable, "scripts/license_gate.py", "--attribution", str(register),
         "--evidence", str(evidence)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert "missing-license" in result.stderr
    assert "missing SPDX" in result.stderr
    assert "passed" not in result.stdout
    assert not evidence.exists()


@pytest.mark.parametrize("spdx", ["MIT", "Apache-2.0", "MIT OR Apache-2.0", "LGPLv3 or BSD (dual)"])
def test_license_gate_preserves_known_license_acceptance(spdx):
    assert evaluate_license_rows([LicenseRow(name="known", spdx=spdx, role="bundled-dependency")]) == []


@pytest.mark.parametrize("spdx", ["UNKNOWN", "AGPL-3.0-only", " \t "])
def test_license_gate_preserves_existing_rejections(spdx):
    assert len(evaluate_license_rows([LicenseRow(name="unknown", spdx=spdx, role="bundled-dependency")])) == 1
