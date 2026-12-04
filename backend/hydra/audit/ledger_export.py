"""Read-only reproducibility export over the append-only autonomy ledger."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from hydra.autonomy.audit import AuditLedger
from hydra.database.models import (
    AgentApproval,
    AgentAuditLedgerEntry,
    AgentCheckpoint,
    AgentRun,
    ExperimentRun,
)


@dataclass(frozen=True)
class RunLedgerExport:
    run_id: str
    entries: list[dict[str, Any]] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    trust_decisions: list[dict[str, Any]] = field(default_factory=list)

    def public_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "entries": [dict(item) for item in self.entries],
            "approvals": [dict(item) for item in self.approvals],
            "checkpoints": [dict(item) for item in self.checkpoints],
            "trust_decisions": [dict(item) for item in self.trust_decisions],
        }


@dataclass(frozen=True)
class LedgerExport:
    project_id: str
    runs: list[RunLedgerExport] = field(default_factory=list)

    def public_dict(self) -> dict[str, Any]:
        return {"project_id": self.project_id, "runs": [run.public_dict() for run in self.runs]}


async def export_run_ledger(session: AsyncSession, *, project_id: str, run_ids: list[str]) -> LedgerExport:
    runs: list[RunLedgerExport] = []
    ledger = AuditLedger(session)
    for run_id in run_ids:
        exp_run = await session.get(ExperimentRun, run_id)
        if exp_run is not None and exp_run.project_id != project_id:
            exp_run = None
        entries = await _entries(session, ledger, project_id=project_id, run_id=run_id, exp_run=exp_run)
        approvals = await _approvals(session, project_id=project_id, run_id=run_id, exp_run=exp_run)
        checkpoints = await _checkpoints(session, project_id=project_id, run_id=run_id, exp_run=exp_run)
        run = await session.get(AgentRun, run_id)
        runs.append(
            RunLedgerExport(
                run_id=run_id,
                entries=entries,
                approvals=approvals,
                checkpoints=checkpoints,
                trust_decisions=_parse_json_list(run.trust_decisions if run else "[]"),
            )
        )
    return LedgerExport(project_id=project_id, runs=runs)


async def _entries(
    session: AsyncSession,
    ledger: AuditLedger,
    *,
    project_id: str,
    run_id: str,
    exp_run: ExperimentRun | None = None,
) -> list[dict[str, Any]]:
    rows = list(await ledger.list(project_id=project_id, run_id=run_id))
    if exp_run is not None:
        exp_entries = (
            await session.exec(
                select(AgentAuditLedgerEntry)
                .where(AgentAuditLedgerEntry.project_id == project_id)
                .where(AgentAuditLedgerEntry.run_id.is_(None))
                .where(AgentAuditLedgerEntry.target == run_id)
                .order_by(AgentAuditLedgerEntry.created_at.asc(), AgentAuditLedgerEntry.id.asc())
            )
        ).all()
        seen = {row.id for row in rows}
        for row in exp_entries:
            if row.id not in seen:
                rows.append(row)
                seen.add(row.id)
        rows.sort(key=lambda row: (row.created_at, row.id))
    return [_entry(row) for row in rows]


def _entry(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "project_id": row.project_id,
        "run_id": row.run_id,
        "actor": row.actor,
        "action": row.action,
        "risk_level": row.risk_level,
        "target": row.target,
        "approval_state": row.approval_state,
        "created_at": row.created_at.isoformat(),
    }


async def _approvals(
    session: AsyncSession,
    *,
    project_id: str,
    run_id: str,
    exp_run: ExperimentRun | None = None,
) -> list[dict[str, Any]]:
    conditions = [AgentApproval.run_id == run_id]
    if exp_run is not None:
        conditions.append(and_(AgentApproval.target_kind == "experiment_run", AgentApproval.target_ref == run_id))
        if exp_run.approval_id:
            conditions.append(AgentApproval.id == exp_run.approval_id)
    result = await session.exec(
        select(AgentApproval)
        .where(AgentApproval.project_id == project_id)
        .where(or_(*conditions))
        .order_by(AgentApproval.created_at.asc(), AgentApproval.id.asc())
    )
    seen: set[str] = set()
    rows = []
    for row in result.all():
        if row.id not in seen:
            rows.append(row)
            seen.add(row.id)
    return [
        {
            "id": row.id,
            "mode": row.mode,
            "action_kind": row.action_kind,
            "target_kind": row.target_kind,
            "target_ref": row.target_ref,
            "summary": row.summary,
            "status": row.status,
            "decision": row.decision,
            "reason": row.reason,
            "trust_origin": row.trust_origin,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


async def _checkpoints(
    session: AsyncSession,
    *,
    project_id: str,
    run_id: str,
    exp_run: ExperimentRun | None = None,
) -> list[dict[str, Any]]:
    conditions = [AgentCheckpoint.run_id == run_id]
    if exp_run is not None and exp_run.checkpoint_ref:
        conditions.append(AgentCheckpoint.id == exp_run.checkpoint_ref)
    result = await session.exec(
        select(AgentCheckpoint)
        .where(AgentCheckpoint.project_id == project_id)
        .where(or_(*conditions))
        .order_by(AgentCheckpoint.created_at.asc(), AgentCheckpoint.id.asc())
    )
    seen: set[str] = set()
    rows = []
    for row in result.all():
        if row.id not in seen:
            rows.append(row)
            seen.add(row.id)
    return [
        {
            "id": row.id,
            "git_ref": row.git_ref,
            "commit": row.commit,
            "label": row.label,
            "target": row.target,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


def _parse_json_list(value: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(value or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, dict)]
