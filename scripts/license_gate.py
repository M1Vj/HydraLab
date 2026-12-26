#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ATTRIBUTION = ROOT / "ATTRIBUTION.md"
DEFAULT_ALLOWLIST = Path(__file__).with_name("license_allowlist.json")


@dataclass(frozen=True)
class LicenseRow:
    name: str
    spdx: str
    role: str


@dataclass(frozen=True)
class LicenseFinding:
    name: str
    spdx: str
    reason: str


def load_policy(path: Path = DEFAULT_ALLOWLIST) -> tuple[set[str], tuple[str, ...]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return set(payload["allowed_spdx"]), tuple(payload["denied_spdx_patterns"])


def _split_dependency_cells(line: str) -> list[str]:
    # Support a single GFM pipe escape, but fail closed on longer runs
    # rather than guessing the delimiter and shifting the policy columns.
    if re.search(r"\\{2,}\|", line):
        raise ValueError("Malformed dependency register row (ambiguous escaped pipe)")
    content = line[1:]  # One structural leading pipe, already checked by the caller.
    if content.endswith("|") and not content.endswith(r"\|"):
        content = content[:-1]
    return [cell.replace(r"\|", "|").strip() for cell in re.split(r"(?<!\\)\|", content)]


def parse_dependency_register(markdown: str) -> list[LicenseRow]:
    marker = "## Dependency Licensing Register"
    start = markdown.find(marker)
    if start == -1:
        raise ValueError("Dependency Licensing Register heading not found")
    section = markdown[start:]
    next_heading = section.find("\n## ", len(marker))
    if next_heading != -1:
        section = section[:next_heading]

    rows: list[LicenseRow] = []
    header_width: int | None = None
    known_role_labels = {
        "bundled-dependency", "optional-non-bundled", "dev-tool", "reference-only",
        "bundled-dependency (phase 2)", "bundled-dependency (data)",
    }
    for raw_line in section.splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = _split_dependency_cells(line)
        if len(cells) < 4:
            raise ValueError(f"Malformed dependency register row (expected >=4 columns): {raw_line.strip()!r}")
        if not cells[0]:
            raise ValueError("Malformed dependency register row (missing dependency name)")
        if cells in (
            ["Name", "SPDX license", "Provenance", "Role"],
            ["Name", "SPDX license", "Copyleft?", "Role", "Distribution impact", "Review status", "Notes"],
        ):
            header_width = len(cells)
            continue
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        if r"\|" in line:
            if header_width is None:
                raise ValueError("Malformed dependency register row (escaped pipe requires a recognized header)")
            if len(cells) != header_width:
                raise ValueError(
                    f"Malformed dependency register row (expected {header_width} columns with escaped pipe)"
                )
            # Escapes can shift policy columns even when width is preserved.
            # Validate structure here without changing bundled-license evaluation.
            if cells[3].casefold() not in known_role_labels:
                raise ValueError("Malformed dependency register row (unknown role with escaped pipe)")
            if header_width == 7 and cells[2].casefold() in known_role_labels:
                raise ValueError("Malformed dependency register row (role label in Copyleft? column with escaped pipe)")
        rows.append(LicenseRow(name=cells[0], spdx=cells[1], role=cells[3]))
    return rows


def _is_bundled_role(role: str) -> bool:
    return role.strip().casefold() == "bundled-dependency"


def _split_spdx_expression(spdx: str) -> list[str]:
    parts = re.split(r"\s*/\s*|\s+OR\s+|\s+AND\s+|,\s*", spdx)
    return [part.strip(" ()") for part in parts if part.strip(" ()")]


def _matches_pattern(value: str, pattern: str) -> bool:
    if pattern.endswith("*"):
        return value.startswith(pattern[:-1])
    return value == pattern


def evaluate_license_rows(
    rows: list[LicenseRow],
    *,
    allowed_spdx: set[str] | None = None,
    denied_spdx_patterns: tuple[str, ...] | None = None,
) -> list[LicenseFinding]:
    if allowed_spdx is None or denied_spdx_patterns is None:
        allowed_spdx, denied_spdx_patterns = load_policy()

    findings: list[LicenseFinding] = []
    for row in rows:
        if not _is_bundled_role(row.role):
            continue
        if row.spdx in allowed_spdx:
            continue
        tokens = _split_spdx_expression(row.spdx)
        if not tokens:
            findings.append(LicenseFinding(row.name, row.spdx, "missing SPDX license identifier"))
            continue
        denied = [token for token in tokens if any(_matches_pattern(token, pattern) for pattern in denied_spdx_patterns)]
        if denied:
            findings.append(LicenseFinding(row.name, row.spdx, f"denied SPDX id(s): {', '.join(denied)}"))
            continue
        unknown = [token for token in tokens if token not in allowed_spdx]
        if unknown:
            findings.append(LicenseFinding(row.name, row.spdx, f"unrecognized SPDX id(s): {', '.join(unknown)}"))
    return findings


def cleared_bundled_dependencies(rows: list[LicenseRow]) -> list[dict[str, str]]:
    return [asdict(row) for row in rows if _is_bundled_role(row.role)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail if bundled dependencies use denied or unknown SPDX licenses.")
    parser.add_argument("--attribution", type=Path, default=DEFAULT_ATTRIBUTION)
    parser.add_argument("--evidence", type=Path, default=None)
    args = parser.parse_args(argv)

    rows = parse_dependency_register(args.attribution.read_text(encoding="utf-8"))
    findings = evaluate_license_rows(rows)
    if findings:
        for finding in findings:
            print(f"{finding.name}: {finding.spdx} ({finding.reason})", file=sys.stderr)
        return 1
    if args.evidence:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps(cleared_bundled_dependencies(rows), indent=2), encoding="utf-8")
    print(f"license gate passed: {len(cleared_bundled_dependencies(rows))} bundled dependencies cleared")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
