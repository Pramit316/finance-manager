"""AI & deterministic Audit API endpoints (scan, preview, approve, dismiss, rollback)."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.auth import verify_jwt
from app.database import get_db
from app.models.audit import AuditFinding, AuditRevision
from app.services import audit_service

router = APIRouter()


def _finding_to_dict(f: AuditFinding) -> dict:
    return {
        "id": str(f.id),
        "account_id": str(f.account_id) if f.account_id else None,
        "transaction_id": str(f.transaction_id) if f.transaction_id else None,
        "related_transaction_id": str(f.related_transaction_id) if f.related_transaction_id else None,
        "finding_type": f.finding_type,
        "severity": f.severity,
        "status": f.status,
        "title": f.title,
        "explanation": f.explanation,
        "suggested_action": f.suggested_action,
        "proposed_patch": f.proposed_patch,
        "confidence": f.confidence,
        "detector_source": f.detector_source,
        "created_at": f.created_at.isoformat() if f.created_at else None,
        "updated_at": f.updated_at.isoformat() if f.updated_at else None,
    }


def _revision_to_dict(r: AuditRevision) -> dict:
    return {
        "id": str(r.id),
        "finding_id": str(r.finding_id),
        "action_type": r.action_type,
        "status": r.status,
        "before_snapshot": r.before_snapshot,
        "after_snapshot": r.after_snapshot,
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
    db: Session = Depends(get_db),
):
    q = db.query(AuditFinding)
    if status:
        statuses = [s.strip() for s in status.split(",") if s.strip()]
        q = q.filter(AuditFinding.status.in_(statuses))
    if finding_type:
        q = q.filter(AuditFinding.finding_type == finding_type)
    if severity:
        q = q.filter(AuditFinding.severity == severity)
    if account_id:
        q = q.filter(AuditFinding.account_id == account_id)

    items = q.order_by(AuditFinding.created_at.desc()).all()
    all_open = db.query(AuditFinding).filter(AuditFinding.status.in_(("OPEN", "PREVIEWED"))).all()
    counts = {
        "open": len(all_open),
        "high": sum(1 for i in all_open if i.severity == "HIGH"),
        "medium": sum(1 for i in all_open if i.severity == "MEDIUM"),
        "low": sum(1 for i in all_open if i.severity == "LOW"),
        "applied": db.query(AuditFinding).filter(AuditFinding.status == "APPLIED").count(),
        "dismissed": db.query(AuditFinding).filter(AuditFinding.status == "DISMISSED").count(),
    }
    return {
        "findings": [_finding_to_dict(f) for f in items],
        "counts": counts,
    }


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
        return _revision_to_dict(revision)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/findings/{finding_id}/dismiss")
def dismiss_finding(finding_id: uuid.UUID, db: Session = Depends(get_db)):
    try:
        finding = audit_service.dismiss_finding(db, finding_id)
        return _finding_to_dict(finding)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/revisions")
def list_revisions(db: Session = Depends(get_db)):
    revisions = db.query(AuditRevision).order_by(AuditRevision.applied_at.desc()).all()
    return {"revisions": [_revision_to_dict(r) for r in revisions]}


@router.post("/revisions/{revision_id}/rollback")
def rollback_revision(revision_id: uuid.UUID, db: Session = Depends(get_db)):
    try:
        revision = audit_service.rollback_revision(db, revision_id)
        return _revision_to_dict(revision)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
