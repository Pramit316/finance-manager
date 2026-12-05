"""AI & deterministic Audit API endpoints (scan, preview, approve, dismiss, rollback)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import verify_jwt
from app.database import get_db
from app.models.account import Account
from app.models.audit import AuditFinding, AuditRevision
from app.models.transaction import Transaction
from app.services import audit_service

router = APIRouter()


class BulkFindingsRequest(BaseModel):
    finding_ids: list[uuid.UUID]


def _finding_to_dict(
    f: AuditFinding,
    *,
    txn_map: dict[uuid.UUID, Transaction],
    account_map: dict[uuid.UUID, Account],
) -> dict:
    primary_txn = txn_map.get(f.transaction_id) if f.transaction_id else None
    related_txn = txn_map.get(f.related_transaction_id) if f.related_transaction_id else None
    acc = account_map.get(f.account_id) if f.account_id else None

    candidate_txns = []
    for cid_str in (f.proposed_patch or {}).get("candidate_ids") or []:
        try:
            c_txn = txn_map.get(uuid.UUID(str(cid_str)))
            if c_txn:
                summary = audit_service.summarize_transaction_for_ui(c_txn, account_map)
                if summary:
                    candidate_txns.append(summary)
        except ValueError:
            continue

    can_auto_fix = f.suggested_action not in ("REQUEST_REIMPORT", "REVIEW_MANUALLY")
    return {
        "id": str(f.id),
        "account_id": str(f.account_id) if f.account_id else None,
        "account_name": acc.name if acc else None,
        "transaction_id": str(f.transaction_id) if f.transaction_id else None,
        "related_transaction_id": str(f.related_transaction_id) if f.related_transaction_id else None,
        "finding_type": f.finding_type,
        "severity": f.severity,
        "status": f.status,
        "title": f.title,
        "explanation": f.explanation,
        "suggested_action": f.suggested_action,
        "can_auto_fix": can_auto_fix,
        "reversible": can_auto_fix,
        "proposed_patch": f.proposed_patch,
        "confidence": f.confidence,
        "detector_source": f.detector_source,
        "transaction": audit_service.summarize_transaction_for_ui(primary_txn, account_map),
        "related_transaction": audit_service.summarize_transaction_for_ui(related_txn, account_map),
        "candidate_transactions": candidate_txns,
        "created_at": f.created_at.isoformat() if f.created_at else None,
        "updated_at": f.updated_at.isoformat() if f.updated_at else None,
    }


def _revision_to_dict(
    r: AuditRevision,
    *,
    account_map: Optional[dict[uuid.UUID, Account]] = None,
    finding_map: Optional[dict[uuid.UUID, AuditFinding]] = None,
) -> dict:
    before_txns = (r.before_snapshot or {}).get("transactions") or []
    after_txns = (r.after_snapshot or {}).get("transactions") or []
    if account_map is not None:
        before_txns = audit_service._enrich_serialized_txns(before_txns, account_map)
        after_txns = audit_service._enrich_serialized_txns(after_txns, account_map)
    finding = finding_map.get(r.finding_id) if (finding_map and r.finding_id) else None
    fallback_title = (r.before_snapshot or {}).get("summary_title") or r.action_type.replace("_", " ").title()
    return {
        "id": str(r.id),
        "finding_id": str(r.finding_id) if r.finding_id else None,
        "finding_type": finding.finding_type if finding else None,
        "title": finding.title if finding else fallback_title,
        "action_type": r.action_type,
        "status": r.status,
        "before_snapshot": {**(r.before_snapshot or {}), "transactions": before_txns},
        "after_snapshot": {**(r.after_snapshot or {}), "transactions": after_txns},
        "applied_by": r.applied_by,
        "applied_at": r.applied_at.isoformat() if r.applied_at else None,
        "rolled_back_at": r.rolled_back_at.isoformat() if r.rolled_back_at else None,
    }


@router.post("/scan")
def run_audit_scan(
    account_id: Optional[uuid.UUID] = Query(None),
    db: Session = Depends(get_db),
):
    """Scan transactions deterministically for anomalies, duplicates, and transfer candidates."""
    return audit_service.scan_audit_findings(db, account_id=account_id)


@router.get("/findings")
def list_findings(
    status: Optional[str] = Query(None),
    finding_type: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    account_id: Optional[uuid.UUID] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db: Session = Depends(get_db),
):
    q = db.query(AuditFinding)
    if status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        if "OPEN" in statuses and "PREVIEWED" not in statuses:
            statuses.append("PREVIEWED")
        q = q.filter(AuditFinding.status.in_(statuses))
    if finding_type:
        q = q.filter(AuditFinding.finding_type == finding_type)
    if severity:
        q = q.filter(AuditFinding.severity == severity)
    if account_id:
        q = q.filter(AuditFinding.account_id == account_id)

    items = q.order_by(AuditFinding.created_at.desc()).all()

    account_map = {acc.id: acc for acc in db.query(Account).all()}
    needed_txn_ids: set[uuid.UUID] = set()
    for f in items:
        if f.transaction_id:
            needed_txn_ids.add(f.transaction_id)
        if f.related_transaction_id:
            needed_txn_ids.add(f.related_transaction_id)
        for cid_str in (f.proposed_patch or {}).get("candidate_ids") or []:
            try:
                needed_txn_ids.add(uuid.UUID(str(cid_str)))
            except ValueError:
                pass

    txn_map: dict[uuid.UUID, Transaction] = {}
    if needed_txn_ids:
        for t in db.query(Transaction).filter(Transaction.id.in_(needed_txn_ids)).all():
            txn_map[t.id] = t

    if date_from is not None or date_to is not None:
        filtered: list[AuditFinding] = []
        for f in items:
            t = txn_map.get(f.transaction_id) if f.transaction_id else None
            ref_date = t.transaction_date if t else f.created_at.date()
            if date_from is not None and ref_date < date_from:
                continue
            if date_to is not None and ref_date > date_to:
                continue
            filtered.append(f)
        items = filtered

    all_open = db.query(AuditFinding).filter(AuditFinding.status.in_(("OPEN", "PREVIEWED"))).all()
    counts = {
        "open": len(all_open),
        "auto_fixable": sum(
            1 for i in all_open if i.suggested_action not in ("REQUEST_REIMPORT", "REVIEW_MANUALLY")
        ),
        "manual_review": sum(
            1 for i in all_open if i.suggested_action in ("REQUEST_REIMPORT", "REVIEW_MANUALLY")
        ),
        "high": sum(1 for i in all_open if i.severity == "HIGH"),
        "medium": sum(1 for i in all_open if i.severity == "MEDIUM"),
        "low": sum(1 for i in all_open if i.severity == "LOW"),
        "applied": db.query(AuditFinding).filter(AuditFinding.status == "APPLIED").count(),
        "dismissed": db.query(AuditFinding).filter(AuditFinding.status == "DISMISSED").count(),
    }
    return {
        "findings": [
            _finding_to_dict(f, txn_map=txn_map, account_map=account_map) for f in items
        ],
        "counts": counts,
    }


@router.post("/findings/bulk-preview")
def bulk_preview_findings(body: BulkFindingsRequest, db: Session = Depends(get_db)):
    try:
        return audit_service.bulk_preview_findings(db, body.finding_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/findings/bulk-approve")
def bulk_approve_findings(
    body: BulkFindingsRequest,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    applied_by = str(user.get("sub")) if user and user.get("sub") else "local-development-user"
    try:
        return audit_service.bulk_approve_findings(db, body.finding_ids, applied_by=applied_by)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/findings/{finding_id}/preview")
def preview_finding(finding_id: uuid.UUID, db: Session = Depends(get_db)):
    try:
        return audit_service.preview_finding(db, finding_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/findings/{finding_id}/approve")
def approve_finding(
    finding_id: uuid.UUID,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    applied_by = str(user.get("sub")) if user and user.get("sub") else "local-development-user"
    try:
        revision = audit_service.approve_and_apply_finding(db, finding_id, applied_by=applied_by)
        account_map = {acc.id: acc for acc in db.query(Account).all()}
        return _revision_to_dict(revision, account_map=account_map)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/findings/{finding_id}/dismiss")
def dismiss_finding(finding_id: uuid.UUID, db: Session = Depends(get_db)):
    try:
        finding = audit_service.dismiss_finding(db, finding_id)
        account_map = {acc.id: acc for acc in db.query(Account).all()}
        return _finding_to_dict(finding, txn_map={}, account_map=account_map)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/revisions")
def list_revisions(db: Session = Depends(get_db)):
    revisions = db.query(AuditRevision).order_by(AuditRevision.applied_at.desc()).all()
    account_map = {acc.id: acc for acc in db.query(Account).all()}
    finding_ids = [r.finding_id for r in revisions if r.finding_id is not None]
    finding_map = (
        {f.id: f for f in db.query(AuditFinding).filter(AuditFinding.id.in_(finding_ids)).all()}
        if finding_ids
        else {}
    )
    return {
        "revisions": [
            _revision_to_dict(r, account_map=account_map, finding_map=finding_map)
            for r in revisions
        ]
    }


@router.post("/revisions/{revision_id}/rollback")
def rollback_revision(revision_id: uuid.UUID, db: Session = Depends(get_db)):
    try:
        revision = audit_service.rollback_revision(db, revision_id)
        account_map = {acc.id: acc for acc in db.query(Account).all()}
        return _revision_to_dict(revision, account_map=account_map)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
