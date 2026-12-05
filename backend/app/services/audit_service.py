"""Deterministic + AI-assisted financial audit service.

Scans transactions for zero-amount anomalies, cross-source duplicates,
running-balance mismatches, type/sign mismatches, and internal transfer
candidates. Supports non-mutating correction previews, atomic user-approved
application, full before/after revision snapshots, and one-click rollback.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.audit import AuditFinding, AuditRevision
from app.models.gmail import GmailMessage
from app.models.statement_import import StatementImport, StatementSource
from app.models.transaction import Transaction, TransactionKind
from app.parsers.base import ParsedTransaction
from app.services import analytics, classification, internal_transfer
from app.services.cross_source_reconciliation import (
    AUTHORITATIVE_STATEMENT_SOURCES,
    apply_cross_source_reconciliation,
    find_cross_source_match,
)
from app.services.deduplication import compute_transaction_hash
from app.services.repair_service import _preserve_user_fields, _safe_decimal, _try_infer_from_import_continuity

logger = logging.getLogger(__name__)


_SOURCE_LABELS = {
    "NABIL": "Nabil Bank Statement",
    "ESEWA": "eSewa Statement",
    "STANDARD_CHARTERED": "Standard Chartered Statement",
    "GMAIL_TRANSACTION_ALERT": "Gmail Bank Alert",
    "MANUAL": "Manual Entry",
}


def format_source_label(source: Any) -> str:
    val = source.value if hasattr(source, "value") else str(source or "")
    return _SOURCE_LABELS.get(val, val or "Unknown Source")


def summarize_transaction_for_ui(
    txn: Optional[Transaction],
    account_map: Optional[dict[uuid.UUID, Account]] = None,
) -> Optional[dict[str, Any]]:
    if txn is None:
        return None
    acc = account_map.get(txn.account_id) if account_map else None
    src_val = txn.source.value if hasattr(txn.source, "value") else str(txn.source)
    kind_val = (
        txn.transaction_kind.value
        if hasattr(txn.transaction_kind, "value")
        else (str(txn.transaction_kind) if txn.transaction_kind else None)
    )
    return {
        "id": str(txn.id),
        "description": txn.description_raw,
        "date": txn.transaction_date.isoformat() if txn.transaction_date else None,
        "amount": str(txn.amount),
        "debit_amount": str(txn.debit_amount) if txn.debit_amount is not None else None,
        "credit_amount": str(txn.credit_amount) if txn.credit_amount is not None else None,
        "currency": txn.currency,
        "balance_after": str(txn.balance_after) if txn.balance_after is not None else None,
        "source": src_val,
        "source_label": format_source_label(src_val),
        "transaction_kind": kind_val,
        "category": txn.category,
        "merchant": txn.merchant,
        "account_id": str(txn.account_id),
        "account_name": acc.name if acc else "Bank Account",
        "institution": acc.institution if acc else None,
        "is_manual": bool(txn.is_manual),
        "classification_source": txn.classification_source,
    }


def _serialize_transaction(txn: Transaction) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for col in txn.__table__.columns:
        val = getattr(txn, col.name)
        if isinstance(val, (uuid.UUID, Decimal)):
            val = str(val)
        elif hasattr(val, "value"):
            val = val.value
        elif hasattr(val, "isoformat"):
            val = val.isoformat()
        data[col.name] = val
    return data


def _serialize_gmail_msg(msg: GmailMessage) -> dict[str, Any]:
    return {
        "id": str(msg.id),
        "connection_id": str(msg.connection_id),
        "gmail_message_id": msg.gmail_message_id,
        "sender": msg.sender,
        "status": msg.status,
        "failure_reason": msg.failure_reason,
        "transaction_id": str(msg.transaction_id) if msg.transaction_id else None,
        "processed_at": msg.processed_at.isoformat() if msg.processed_at else None,
    }


def _coerce_transaction_row(row: dict[str, Any]) -> dict[str, Any]:
    coerced: dict[str, Any] = {}
    for col in Transaction.__table__.columns:
        val = row.get(col.name)
        if val is None:
            coerced[col.name] = None
            continue
        t_name = col.type.__class__.__name__.upper()
        if t_name == "UUID":
            coerced[col.name] = uuid.UUID(val)
        elif t_name == "NUMERIC":
            coerced[col.name] = Decimal(val)
        elif t_name == "DATE":
            coerced[col.name] = date.fromisoformat(val)
        elif t_name == "DATETIME":
            coerced[col.name] = datetime.fromisoformat(val)
        elif t_name == "ENUM" and hasattr(col.type, "enum_class") and col.type.enum_class:
            coerced[col.name] = col.type.enum_class(val)
        else:
            coerced[col.name] = val
    return coerced


def _to_parsed(txn: Transaction) -> ParsedTransaction:
    src = txn.source.value if hasattr(txn.source, "value") else str(txn.source)
    return ParsedTransaction(
        source=src,
        transaction_date=txn.transaction_date,
        transaction_timestamp=txn.transaction_timestamp,
        description_raw=txn.description_raw,
        debit_amount=txn.debit_amount,
        credit_amount=txn.credit_amount,
        amount=txn.amount,
        balance_after=txn.balance_after,
        source_reference=txn.source_reference,
        source_row_number=txn.source_row_number,
        raw_payload=txn.raw_payload,
        currency=txn.currency,
    )


def _summary_dict(db: Session) -> dict[str, str | int]:
    s = analytics.get_analytics_summary(db)
    return {
        "total_income": str(s["total_income"]),
        "total_spending": str(s["total_spending"]),
        "net_cash_flow": str(s["net_cash_flow"]),
        "internal_transfers": str(s["internal_transfers"]),
        "transaction_count": s["transaction_count"],
    }


def _upsert_open_finding(
    db: Session,
    *,
    account_id: Optional[uuid.UUID],
    transaction_id: Optional[uuid.UUID],
    related_transaction_id: Optional[uuid.UUID],
    finding_type: str,
    severity: str,
    title: str,
    explanation: str,
    suggested_action: str,
    proposed_patch: Optional[dict],
    confidence: float,
    detector_source: str = "DETERMINISTIC",
) -> tuple[AuditFinding, bool]:
    """Create or update an OPEN finding; skip if already DISMISSED."""
    q = db.query(AuditFinding).filter(
        AuditFinding.finding_type == finding_type,
        AuditFinding.transaction_id == transaction_id,
    )
    if related_transaction_id is not None:
        q = q.filter(AuditFinding.related_transaction_id == related_transaction_id)
    else:
        q = q.filter(AuditFinding.related_transaction_id.is_(None))

    existing = q.order_by(AuditFinding.created_at.desc()).first()
    if existing and existing.status == "DISMISSED":
        return existing, False
    if existing and existing.status in ("OPEN", "PREVIEWED"):
        existing.severity = severity
        existing.title = title
        existing.explanation = explanation
        existing.suggested_action = suggested_action
        existing.proposed_patch = proposed_patch
        existing.confidence = confidence
        existing.detector_source = detector_source
        existing.updated_at = datetime.now(timezone.utc)
        return existing, False

    finding = AuditFinding(
        account_id=account_id,
        transaction_id=transaction_id,
        related_transaction_id=related_transaction_id,
        finding_type=finding_type,
        severity=severity,
        status="OPEN",
        title=title,
        explanation=explanation,
        suggested_action=suggested_action,
        proposed_patch=proposed_patch,
        confidence=confidence,
        detector_source=detector_source,
    )
    db.add(finding)
    return finding, True


def scan_audit_findings(
    db: Session,
    *,
    account_id: Optional[uuid.UUID] = None,
) -> dict[str, Any]:
    """Run deterministic audit checks and materialize actionable findings."""
    txn_q = db.query(Transaction)
    if account_id is not None:
        txn_q = txn_q.filter(Transaction.account_id == account_id)
    txns = txn_q.order_by(
        Transaction.account_id,
        Transaction.transaction_date,
        Transaction.source_row_number.nulls_last(),
        Transaction.created_at,
    ).all()

    user_esewa_numbers = {
        acc.account_number
        for acc in db.query(Account)
        .filter(Account.institution == "ESEWA", Account.account_number.isnot(None))
        .all()
    }

    active_keys: set[tuple[str, Optional[uuid.UUID], Optional[uuid.UUID]]] = set()
    created_count = 0

    # 1. Zero-amount transactions
    for txn in txns:
        if txn.is_manual or txn.amount != Decimal("0"):
            continue
        patch: dict[str, Any] = {}
        suggested_action = "REQUEST_REIMPORT"
        explanation = "Imported transaction has amount 0.00 and requires recovery from source statement."
        confidence = 0.7

        raw_w = _safe_decimal((txn.raw_payload or {}).get("withdraw") or (txn.raw_payload or {}).get("withdraw_raw"))
        raw_d = _safe_decimal((txn.raw_payload or {}).get("deposit") or (txn.raw_payload or {}).get("deposit_raw"))
        if raw_w and raw_w > 0 and not (raw_d and raw_d > 0):
            patch = {"new_amount": str(-raw_w), "debit_amount": str(raw_w), "credit_amount": None, "recovery_source": "raw_payload"}
            suggested_action = "REPAIR_AMOUNT"
            explanation = f"Recovered debit amount {raw_w} from preserved raw_payload."
            confidence = 0.98
        elif raw_d and raw_d > 0 and not (raw_w and raw_w > 0):
            patch = {"new_amount": str(raw_d), "debit_amount": None, "credit_amount": str(raw_d), "recovery_source": "raw_payload"}
            suggested_action = "REPAIR_AMOUNT"
            explanation = f"Recovered credit amount {raw_d} from preserved raw_payload."
            confidence = 0.98
        elif txn.balance_after is not None:
            gmail_matches = (
                db.query(Transaction)
                .filter(
                    Transaction.account_id == txn.account_id,
                    Transaction.source == StatementSource.GMAIL_TRANSACTION_ALERT,
                    Transaction.balance_after == txn.balance_after,
                    Transaction.amount != Decimal("0"),
                    Transaction.transaction_date >= txn.transaction_date - timedelta(days=1),
                    Transaction.transaction_date <= txn.transaction_date + timedelta(days=1),
                )
                .all()
            )
            if len(gmail_matches) == 1:
                gm = gmail_matches[0]
                patch = {
                    "new_amount": str(gm.amount),
                    "debit_amount": str(gm.debit_amount) if gm.debit_amount is not None else None,
                    "credit_amount": str(gm.credit_amount) if gm.credit_amount is not None else None,
                    "consolidate_gmail_id": str(gm.id),
                    "recovery_source": "gmail_balance_match",
                }
                suggested_action = "REPAIR_AMOUNT"
                explanation = (
                    f"Matched unique Gmail alert with identical post-transaction balance {txn.balance_after}; "
                    f"will recover amount {gm.amount} and consolidate duplicate Gmail record."
                )
                confidence = 0.96
            elif len(gmail_matches) > 1:
                patch = {
                    "candidate_ids": [str(g.id) for g in gmail_matches],
                    "recovery_source": "ambiguous_gmail_balance_match",
                }
                key = ("AMBIGUOUS_MATCH", txn.id, None)
                active_keys.add(key)
                _, created = _upsert_open_finding(
                    db,
                    account_id=txn.account_id,
                    transaction_id=txn.id,
                    related_transaction_id=None,
                    finding_type="AMBIGUOUS_MATCH",
                    severity="HIGH",
                    title=f"Multiple possible matches for zero-amount entry on {txn.transaction_date}",
                    explanation=(
                        f"Found {len(gmail_matches)} Gmail alerts with the same ending balance ({txn.balance_after}). "
                        "Compare the candidates side by side before choosing how to update or ignore."
                    ),
                    suggested_action="REVIEW_MANUALLY",
                    proposed_patch=patch,
                    confidence=0.6,
                )
                if created:
                    created_count += 1
                continue
            else:
                inferred = _try_infer_from_import_continuity(db, txn)
                if inferred is not None and inferred != Decimal("0"):
                    patch = {
                        "new_amount": str(inferred),
                        "debit_amount": str(abs(inferred)) if inferred < 0 else None,
                        "credit_amount": str(inferred) if inferred > 0 else None,
                        "recovery_source": "balance_continuity",
                    }
                    suggested_action = "REPAIR_AMOUNT"
                    explanation = f"Derived amount {inferred} from verified contiguous running balance progression."
                    confidence = 0.9

        if suggested_action == "REPAIR_AMOUNT" and patch.get("new_amount"):
            new_amt = Decimal(str(patch["new_amount"]))
            cand_parsed = _to_parsed(txn)
            cand_parsed.amount = new_amt
            cand_parsed.debit_amount = (
                Decimal(str(patch["debit_amount"])) if patch.get("debit_amount") is not None else None
            )
            cand_parsed.credit_amount = (
                Decimal(str(patch["credit_amount"])) if patch.get("credit_amount") is not None else None
            )
            target_hash = compute_transaction_hash(cand_parsed, str(txn.account_id))
            gm_uuid_str = patch.get("consolidate_gmail_id")
            existing_dup = (
                db.query(Transaction)
                .filter(
                    Transaction.account_id == txn.account_id,
                    Transaction.transaction_hash == target_hash,
                    Transaction.id != txn.id,
                )
                .first()
            )
            if existing_dup is not None:
                key = ("ZERO_AMOUNT", txn.id, existing_dup.id)
                active_keys.add(key)
                _, created = _upsert_open_finding(
                    db,
                    account_id=txn.account_id,
                    transaction_id=txn.id,
                    related_transaction_id=existing_dup.id,
                    finding_type="ZERO_AMOUNT",
                    severity="HIGH",
                    title=f"Zero-amount duplicate on {txn.transaction_date}",
                    explanation=(
                        f"A complete record for {existing_dup.amount} on {existing_dup.transaction_date} "
                        "already exists on this account. Removing this incomplete Rs. 0.00 entry "
                        "prevents double-counting."
                    ),
                    suggested_action="CONSOLIDATE_DUPLICATE",
                    proposed_patch={
                        "surviving_transaction_id": str(existing_dup.id),
                        "remove_duplicate_id": str(txn.id),
                        "match_reason": "zero_amount_target_hash_exists",
                        **({"consolidate_gmail_id": gm_uuid_str} if gm_uuid_str else {}),
                    },
                    confidence=0.98,
                )
                if created:
                    created_count += 1
                continue

        key = ("ZERO_AMOUNT", txn.id, None)
        active_keys.add(key)
        _, created = _upsert_open_finding(
            db,
            account_id=txn.account_id,
            transaction_id=txn.id,
            related_transaction_id=None,
            finding_type="ZERO_AMOUNT",
            severity="HIGH",
            title=f"Zero-amount transaction on {txn.transaction_date}",
            explanation=explanation,
            suggested_action=suggested_action,
            proposed_patch=patch,
            confidence=confidence,
        )
        if created:
            created_count += 1

    # 2. Cross-source duplicates (Gmail <-> Statement) and ambiguous cross-source candidates
    claimed_stmt_ids: set[uuid.UUID] = set()
    for txn in txns:
        if txn.source != StatementSource.GMAIL_TRANSACTION_ALERT or txn.amount == Decimal("0"):
            continue
        match_res = find_cross_source_match(
            db, _to_parsed(txn), txn.account_id, currency=txn.currency, excluded_ids=claimed_stmt_ids
        )
        if match_res.is_ambiguous:
            candidates = (
                db.query(Transaction)
                .filter(
                    Transaction.account_id == txn.account_id,
                    Transaction.source != StatementSource.GMAIL_TRANSACTION_ALERT,
                    Transaction.source != StatementSource.MANUAL,
                    Transaction.amount == txn.amount,
                    Transaction.transaction_date >= txn.transaction_date - timedelta(days=1),
                    Transaction.transaction_date <= txn.transaction_date + timedelta(days=1),
                )
                .all()
            )
            key = ("AMBIGUOUS_MATCH", txn.id, None)
            active_keys.add(key)
            _, created = _upsert_open_finding(
                db,
                account_id=txn.account_id,
                transaction_id=txn.id,
                related_transaction_id=candidates[0].id if candidates else None,
                finding_type="AMBIGUOUS_MATCH",
                severity="MEDIUM",
                title=f"Possible duplicate alert ({txn.amount} on {txn.transaction_date})",
                explanation=(
                    "This Gmail alert matches more than one statement entry or lacks a unique ending balance. "
                    "Review the candidate entries side by side before merging."
                ),
                suggested_action="REVIEW_MANUALLY",
                proposed_patch={"candidate_ids": [str(c.id) for c in candidates], "reason": match_res.reason},
                confidence=0.6,
            )
            if created:
                created_count += 1
            continue
        if match_res.transaction is not None and match_res.transaction.source in AUTHORITATIVE_STATEMENT_SOURCES:
            stmt_txn = match_res.transaction
            claimed_stmt_ids.add(stmt_txn.id)
            key = ("CROSS_SOURCE_DUPLICATE", stmt_txn.id, txn.id)
            active_keys.add(key)
            _, created = _upsert_open_finding(
                db,
                account_id=stmt_txn.account_id,
                transaction_id=stmt_txn.id,
                related_transaction_id=txn.id,
                finding_type="CROSS_SOURCE_DUPLICATE",
                severity="HIGH",
                title=f"Duplicate Gmail & statement transaction ({stmt_txn.amount} on {stmt_txn.transaction_date})",
                explanation=(
                    f"Matched via {match_res.reason}. Consolidating keeps the authoritative statement row, "
                    "preserves Gmail timestamp/remarks and any user category, and removes the duplicate row."
                ),
                suggested_action="CONSOLIDATE_DUPLICATE",
                proposed_patch={
                    "surviving_transaction_id": str(stmt_txn.id),
                    "remove_duplicate_id": str(txn.id),
                    "match_reason": match_res.reason,
                },
                confidence=0.98 if match_res.confidence == "strong" else 0.85,
            )
            if created:
                created_count += 1

    # 3. Running-balance continuity mismatches within statement imports
    by_import: dict[uuid.UUID, list[Transaction]] = {}
    for txn in txns:
        if txn.statement_import_id and txn.source != StatementSource.GMAIL_TRANSACTION_ALERT and txn.balance_after is not None:
            by_import.setdefault(txn.statement_import_id, []).append(txn)

    for imp_id, imp_txns in by_import.items():
        stmt_imp = db.query(StatementImport).filter(StatementImport.id == imp_id).first()
        if stmt_imp is None:
            continue
        # Order chronologically (eSewa is newest-first by row number; Nabil/SC ascending)
        if stmt_imp.source == StatementSource.ESEWA:
            ordered = sorted(imp_txns, key=lambda t: t.source_row_number or 0, reverse=True)
        else:
            ordered = sorted(
                imp_txns,
                key=lambda t: (t.transaction_date, t.source_row_number or 0),
            )
        prev_bal = stmt_imp.opening_balance if stmt_imp.source != StatementSource.ESEWA else None
        for cur in ordered:
            if cur.amount == Decimal("0"):
                prev_bal = cur.balance_after
                continue
            if prev_bal is not None and cur.balance_after is not None:
                expected = prev_bal + cur.amount
                diff = cur.balance_after - expected
                if abs(diff) >= Decimal("0.01"):
                    key = ("RUNNING_BALANCE_MISMATCH", cur.id, None)
                    active_keys.add(key)
                    _, created = _upsert_open_finding(
                        db,
                        account_id=cur.account_id,
                        transaction_id=cur.id,
                        related_transaction_id=None,
                        finding_type="RUNNING_BALANCE_MISMATCH",
                        severity="MEDIUM",
                        title=f"Running balance discrepancy of {diff} on {cur.transaction_date}",
                        explanation=(
                            f"Previous balance {prev_bal} + amount {cur.amount} = {expected}, "
                            f"but statement reports {cur.balance_after}. A transaction may be missing or misparsed."
                        ),
                        suggested_action="REQUEST_REIMPORT",
                        proposed_patch={"expected_balance": str(expected), "reported_balance": str(cur.balance_after), "difference": str(diff)},
                        confidence=0.95,
                    )
                    if created:
                        created_count += 1
            prev_bal = cur.balance_after

    # 4. Type / sign mismatches & UNKNOWN non-zero rows
    for txn in txns:
        if txn.amount == Decimal("0") or txn.classification_source in ("USER", "MATCHING"):
            continue
        is_unknown = txn.transaction_kind in (None, TransactionKind.UNKNOWN)
        sign_mismatch = (
            (txn.transaction_kind == TransactionKind.EXPENSE and txn.amount > 0)
            or (txn.transaction_kind == TransactionKind.INCOME and txn.amount < 0)
        )
        if not (is_unknown or sign_mismatch):
            continue
        proposed = classification.classify_transaction(txn, user_esewa_numbers=user_esewa_numbers)
        new_kind = proposed["transaction_kind"].value
        finding_type = "TYPE_MISMATCH" if sign_mismatch else "UNCLASSIFIED_UNKNOWN"
        key = (finding_type, txn.id, None)
        active_keys.add(key)
        _, created = _upsert_open_finding(
            db,
            account_id=txn.account_id,
            transaction_id=txn.id,
            related_transaction_id=None,
            finding_type=finding_type,
            severity="MEDIUM" if sign_mismatch else "LOW",
            title=f"{'Sign/type mismatch' if sign_mismatch else 'Unclassified transaction'} ({txn.amount} on {txn.transaction_date})",
            explanation=f"Deterministic classifier recommends {new_kind} ({proposed.get('category') or 'Uncategorized'}): {proposed['classification_reason']}.",
            suggested_action="RECLASSIFY",
            proposed_patch={
                "transaction_kind": new_kind,
                "category": proposed.get("category"),
                "merchant": proposed.get("merchant"),
                "classification_reason": proposed["classification_reason"],
            },
            confidence=float(proposed.get("classification_confidence") or 0.7),
        )
        if created:
            created_count += 1

    # 5. Unlinked internal transfer candidates across owned accounts
    unlinked = [
        t for t in txns
        if t.transfer_group_id is None
        and t.classification_source != "USER"
        and t.amount != Decimal("0")
    ]
    paired_ids: set[uuid.UUID] = set()
    for debit in (t for t in unlinked if t.amount < 0):
        if debit.id in paired_ids:
            continue
        debit_ev = bool(internal_transfer._TRANSFER_DESCRIPTION_RE.search(debit.description_raw or "")) or bool(
            internal_transfer._ESEWA_LOAD_RE.search(debit.description_raw or "")
        )
        matches = [
            c for c in unlinked
            if c.id not in paired_ids
            and c.amount > 0
            and c.account_id != debit.account_id
            and c.amount == abs(debit.amount)
            and abs((c.transaction_date - debit.transaction_date).days) <= 2
            and (
                debit_ev
                or bool(internal_transfer._TRANSFER_DESCRIPTION_RE.search(c.description_raw or ""))
                or bool(internal_transfer._ESEWA_FROM_NABIL_RE.search(c.description_raw or ""))
            )
        ]
        if len(matches) == 1:
            credit = matches[0]
            paired_ids.add(debit.id)
            paired_ids.add(credit.id)
            key = ("INTERNAL_TRANSFER_CANDIDATE", debit.id, credit.id)
            active_keys.add(key)
            _, created = _upsert_open_finding(
                db,
                account_id=debit.account_id,
                transaction_id=debit.id,
                related_transaction_id=credit.id,
                finding_type="INTERNAL_TRANSFER_CANDIDATE",
                severity="MEDIUM",
                title=f"Unlinked internal transfer pair ({credit.amount} on {debit.transaction_date})",
                explanation=(
                    f"Outgoing {debit.amount} matches incoming +{credit.amount} in another owned account within 2 days. "
                    "Linking excludes both sides from income/expense totals while preserving account balances."
                ),
                suggested_action="LINK_INTERNAL_TRANSFER",
                proposed_patch={"debit_transaction_id": str(debit.id), "credit_transaction_id": str(credit.id)},
                confidence=0.92,
            )
            if created:
                created_count += 1

    # Auto-close stale OPEN/PREVIEWED findings that are no longer active
    stale_q = db.query(AuditFinding).filter(AuditFinding.status.in_(("OPEN", "PREVIEWED")))
    if account_id is not None:
        stale_q = stale_q.filter(AuditFinding.account_id == account_id)
    resolved_stale = 0
    for f in stale_q.all():
        key = (f.finding_type, f.transaction_id, f.related_transaction_id)
        if key not in active_keys:
            f.status = "APPLIED"
            f.updated_at = datetime.now(timezone.utc)
            resolved_stale += 1

    db.commit()

    open_total = db.query(AuditFinding).filter(AuditFinding.status.in_(("OPEN", "PREVIEWED"))).count()
    return {
        "new_findings_created": created_count,
        "stale_findings_resolved": resolved_stale,
        "open_findings_total": open_total,
    }


def _apply_patch_in_session(
    db: Session,
    finding: AuditFinding,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply a finding's deterministic patch inside the current transaction.

    Returns (before_snapshot, after_snapshot).
    """
    patch = dict(finding.proposed_patch or {})
    action = finding.suggested_action
    if action in ("REQUEST_REIMPORT", "REVIEW_MANUALLY"):
        raise ValueError(
            f"Finding requires manual action ({action}) and cannot be auto-applied without a source statement."
        )

    before_txns: list[dict[str, Any]] = []
    before_msgs: list[dict[str, Any]] = []
    after_txns: list[dict[str, Any]] = []
    deleted_ids: list[str] = []

    if action == "REPAIR_AMOUNT":
        txn = db.query(Transaction).filter(Transaction.id == finding.transaction_id).first()
        if not txn:
            raise ValueError("Target transaction not found")
        before_txns.append(_serialize_transaction(txn))
        new_amt = Decimal(str(patch["new_amount"]))
        new_debit = Decimal(str(patch["debit_amount"])) if patch.get("debit_amount") is not None else None
        new_credit = Decimal(str(patch["credit_amount"])) if patch.get("credit_amount") is not None else None

        # Pre-compute target hash before mutating/flushing to avoid UniqueViolation on (account_id, transaction_hash)
        candidate_parsed = _to_parsed(txn)
        candidate_parsed.amount = new_amt
        candidate_parsed.debit_amount = new_debit
        candidate_parsed.credit_amount = new_credit
        new_hash = compute_transaction_hash(candidate_parsed, str(txn.account_id))

        gmail_id = patch.get("consolidate_gmail_id")
        gm_uuid = uuid.UUID(gmail_id) if gmail_id else None
        collision_q = db.query(Transaction).filter(
            Transaction.account_id == txn.account_id,
            Transaction.transaction_hash == new_hash,
            Transaction.id != txn.id,
        )
        if gm_uuid is not None:
            collision_q = collision_q.filter(Transaction.id != gm_uuid)
        existing_collision = collision_q.first()

        if existing_collision is not None:
            before_txns.append(_serialize_transaction(existing_collision))
            if gm_uuid is not None:
                gm = db.query(Transaction).filter(Transaction.id == gm_uuid).first()
                if gm:
                    before_txns.append(_serialize_transaction(gm))
                    for msg in db.query(GmailMessage).filter(GmailMessage.transaction_id == gm.id).all():
                        before_msgs.append(_serialize_gmail_msg(msg))
                        msg.transaction_id = existing_collision.id
                        msg.status = "MATCHED_EXISTING_TRANSACTION"
                    _preserve_user_fields(existing_collision, gm)
                    if existing_collision.transaction_timestamp is None and gm.transaction_timestamp is not None:
                        existing_collision.transaction_timestamp = gm.transaction_timestamp
                    deleted_ids.append(str(gm.id))
                    db.delete(gm)

            for msg in db.query(GmailMessage).filter(GmailMessage.transaction_id == txn.id).all():
                before_msgs.append(_serialize_gmail_msg(msg))
                msg.transaction_id = existing_collision.id
                msg.status = "MATCHED_EXISTING_TRANSACTION"
            _preserve_user_fields(existing_collision, txn)
            deleted_ids.append(str(txn.id))
            db.delete(txn)
            db.flush()
            after_txns.append(_serialize_transaction(existing_collision))
        else:
            txn.amount = new_amt
            txn.debit_amount = new_debit
            txn.credit_amount = new_credit

            if gm_uuid is not None:
                gm = db.query(Transaction).filter(Transaction.id == gm_uuid).first()
                if gm:
                    before_txns.append(_serialize_transaction(gm))
                    for msg in db.query(GmailMessage).filter(GmailMessage.transaction_id == gm.id).all():
                        before_msgs.append(_serialize_gmail_msg(msg))
                        msg.transaction_id = txn.id
                        msg.status = "MATCHED_EXISTING_TRANSACTION"
                    _preserve_user_fields(txn, gm)
                    if txn.transaction_timestamp is None and gm.transaction_timestamp is not None:
                        txn.transaction_timestamp = gm.transaction_timestamp
                    deleted_ids.append(str(gm.id))
                    db.delete(gm)
                    db.flush()

            txn.transaction_hash = new_hash
            if txn.classification_source not in ("USER", "MATCHING"):
                user_esewa = {
                    acc.account_number
                    for acc in db.query(Account)
                    .filter(Account.institution == "ESEWA", Account.account_number.isnot(None))
                    .all()
                }
                cls = classification.classify_transaction(txn, user_esewa_numbers=user_esewa)
                classification._apply_classification(txn, cls)
            db.flush()
            after_txns.append(_serialize_transaction(txn))

    elif action == "CONSOLIDATE_DUPLICATE":
        surviving = db.query(Transaction).filter(Transaction.id == uuid.UUID(patch["surviving_transaction_id"])).first()
        duplicate = db.query(Transaction).filter(Transaction.id == uuid.UUID(patch["remove_duplicate_id"])).first()
        if not surviving or not duplicate:
            raise ValueError("Both surviving and duplicate transactions must exist")
        before_txns.extend([_serialize_transaction(surviving), _serialize_transaction(duplicate)])
        for msg in db.query(GmailMessage).filter(GmailMessage.transaction_id == duplicate.id).all():
            before_msgs.append(_serialize_gmail_msg(msg))
            msg.transaction_id = surviving.id
            msg.status = "MATCHED_EXISTING_TRANSACTION"
        _preserve_user_fields(surviving, duplicate)
        apply_cross_source_reconciliation(
            db,
            surviving,
            _to_parsed(duplicate),
            incoming_hash=duplicate.transaction_hash,
            incoming_import_id=duplicate.statement_import_id,
            match_reason=f"audit_approval:{patch.get('match_reason', 'cross_source')}",
        )
        deleted_ids.append(str(duplicate.id))
        db.delete(duplicate)
        db.flush()
        after_txns.append(_serialize_transaction(surviving))

    elif action == "RECLASSIFY":
        txn = db.query(Transaction).filter(Transaction.id == finding.transaction_id).first()
        if not txn:
            raise ValueError("Target transaction not found")
        if txn.classification_source == "USER":
            raise ValueError("Cannot overwrite USER classification override")
        before_txns.append(_serialize_transaction(txn))
        txn.transaction_kind = TransactionKind(patch["transaction_kind"])
        if patch.get("category") is not None:
            txn.category = patch["category"]
        if patch.get("merchant") is not None:
            txn.merchant = patch["merchant"]
        txn.classification_source = "RULE"
        txn.classification_reason = patch.get("classification_reason") or "Approved audit reclassification"
        txn.updated_at = datetime.now(timezone.utc)
        db.flush()
        after_txns.append(_serialize_transaction(txn))

    elif action == "LINK_INTERNAL_TRANSFER":
        debit = db.query(Transaction).filter(Transaction.id == uuid.UUID(patch["debit_transaction_id"])).first()
        credit = db.query(Transaction).filter(Transaction.id == uuid.UUID(patch["credit_transaction_id"])).first()
        if not debit or not credit:
            raise ValueError("Transfer pair transactions not found")
        before_txns.extend([_serialize_transaction(debit), _serialize_transaction(credit)])
        internal_transfer._confirm_pair(debit, credit, uuid.uuid4())
        db.flush()
        after_txns.extend([_serialize_transaction(debit), _serialize_transaction(credit)])

    else:
        raise ValueError(f"Unsupported suggested_action: {action}")

    return (
        {"transactions": before_txns, "gmail_messages": before_msgs},
        {"transactions": after_txns, "deleted_transaction_ids": deleted_ids},
    )


def _enrich_serialized_txns(
    rows: list[dict[str, Any]], account_map: dict[uuid.UUID, Account]
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        acc_id_raw = item.get("account_id")
        acc = None
        if acc_id_raw:
            try:
                acc = account_map.get(uuid.UUID(str(acc_id_raw)))
            except ValueError:
                acc = None
        item["account_name"] = acc.name if acc else "Bank Account"
        item["source_label"] = format_source_label(item.get("source"))
        enriched.append(item)
    return enriched


def _compute_human_impacts(
    before_summary: dict[str, Any],
    after_summary: dict[str, Any],
    deleted_count: int,
    before_txns: list[dict[str, Any]],
    after_txns: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    income_delta = Decimal(str(after_summary["total_income"])) - Decimal(str(before_summary["total_income"]))
    spending_delta = Decimal(str(after_summary["total_spending"])) - Decimal(str(before_summary["total_spending"]))
    transfers_delta = Decimal(str(after_summary["internal_transfers"])) - Decimal(str(before_summary["internal_transfers"]))

    before_bals = {t.get("id"): t.get("balance_after") for t in before_txns}
    after_bals = {t.get("id"): t.get("balance_after") for t in after_txns}
    balance_changed = any(
        before_bals.get(tid) != bal for tid, bal in after_bals.items()
    )

    currency = "NPR"
    if after_txns:
        currency = after_txns[0].get("currency") or "NPR"
    elif before_txns:
        currency = before_txns[0].get("currency") or "NPR"

    impacts: list[str] = []
    if income_delta > 0:
        impacts.append(f"Income increases by {currency} {income_delta:,.2f}")
    elif income_delta < 0:
        impacts.append(f"Income decreases by {currency} {abs(income_delta):,.2f}")

    if spending_delta > 0:
        impacts.append(f"Expenses increase by {currency} {spending_delta:,.2f}")
    elif spending_delta < 0:
        impacts.append(f"Expenses decrease by {currency} {abs(spending_delta):,.2f}")

    if transfers_delta > 0:
        impacts.append(f"Internal transfers increase by {currency} {transfers_delta:,.2f}")
    elif transfers_delta < 0:
        impacts.append(f"Internal transfers decrease by {currency} {abs(transfers_delta):,.2f}")

    if deleted_count > 0:
        impacts.append(
            f"{deleted_count} duplicate transaction{'s' if deleted_count > 1 else ''} will be removed"
        )

    if not balance_changed:
        impacts.append("No impact on account balance")
    else:
        impacts.append("Account ending balance will update to match the statement")

    impact_dict = {
        "currency": currency,
        "income_delta": str(income_delta),
        "spending_delta": str(spending_delta),
        "transfers_delta": str(transfers_delta),
        "duplicates_removed": deleted_count,
        "balance_changed": balance_changed,
    }
    return impact_dict, impacts


def preview_finding(db: Session, finding_id: uuid.UUID) -> dict[str, Any]:
    """Compute a non-mutating before/after preview and financial impact delta."""
    finding = db.query(AuditFinding).filter(AuditFinding.id == finding_id).first()
    if not finding:
        raise ValueError("Audit finding not found")

    account_map = {acc.id: acc for acc in db.query(Account).all()}
    before_summary = _summary_dict(db)
    savepoint = db.begin_nested()
    try:
        before_snap, after_snap = _apply_patch_in_session(db, finding)
        after_summary = _summary_dict(db)
        savepoint.rollback()
    except Exception:
        savepoint.rollback()
        raise

    if finding.status == "OPEN":
        finding.status = "PREVIEWED"
        finding.updated_at = datetime.now(timezone.utc)
        db.commit()

    before_txns = _enrich_serialized_txns(before_snap["transactions"], account_map)
    after_txns = _enrich_serialized_txns(after_snap["transactions"], account_map)
    deleted_ids = after_snap["deleted_transaction_ids"]
    impact, human_impacts = _compute_human_impacts(
        before_summary, after_summary, len(deleted_ids), before_txns, after_txns
    )

    return {
        "finding_id": str(finding.id),
        "finding_type": finding.finding_type,
        "suggested_action": finding.suggested_action,
        "can_auto_apply": True,
        "reversible": True,
        "before_transactions": before_txns,
        "after_transactions": after_txns,
        "deleted_transaction_ids": deleted_ids,
        "impact": impact,
        "human_impacts": human_impacts,
        "before_summary": before_summary,
        "after_summary": after_summary,
    }


def bulk_preview_findings(db: Session, finding_ids: list[uuid.UUID]) -> dict[str, Any]:
    """Preview multiple compatible audit findings together inside one rolled-back savepoint."""
    if not finding_ids:
        raise ValueError("No findings selected")

    findings = db.query(AuditFinding).filter(AuditFinding.id.in_(finding_ids)).all()
    if not findings:
        raise ValueError("Selected findings not found")

    account_map = {acc.id: acc for acc in db.query(Account).all()}
    before_summary = _summary_dict(db)
    all_before: list[dict[str, Any]] = []
    all_after: list[dict[str, Any]] = []
    all_deleted: list[str] = []
    previewed_ids: list[str] = []
    skipped: list[dict[str, str]] = []

    savepoint = db.begin_nested()
    try:
        for finding in findings:
            if finding.status not in ("OPEN", "PREVIEWED"):
                skipped.append({"id": str(finding.id), "reason": f"Status is {finding.status}"})
                continue
            try:
                b_snap, a_snap = _apply_patch_in_session(db, finding)
                all_before.extend(b_snap["transactions"])
                all_after.extend(a_snap["transactions"])
                all_deleted.extend(a_snap["deleted_transaction_ids"])
                previewed_ids.append(str(finding.id))
            except ValueError as exc:
                skipped.append({"id": str(finding.id), "reason": str(exc)})
        after_summary = _summary_dict(db)
        savepoint.rollback()
    except Exception:
        savepoint.rollback()
        raise

    before_txns = _enrich_serialized_txns(all_before, account_map)
    after_txns = _enrich_serialized_txns(all_after, account_map)
    impact, human_impacts = _compute_human_impacts(
        before_summary, after_summary, len(all_deleted), before_txns, after_txns
    )
    return {
        "finding_ids": previewed_ids,
        "skipped": skipped,
        "reversible": True,
        "before_transactions": before_txns,
        "after_transactions": after_txns,
        "deleted_transaction_ids": all_deleted,
        "impact": impact,
        "human_impacts": human_impacts,
    }


def bulk_approve_findings(
    db: Session,
    finding_ids: list[uuid.UUID],
    *,
    applied_by: str = "local-development-user",
) -> dict[str, Any]:
    """Approve and apply multiple compatible findings, recording individual rollback revisions."""
    if not finding_ids:
        raise ValueError("No findings selected")
    applied_revisions: list[AuditRevision] = []
    skipped: list[dict[str, str]] = []
    for fid in finding_ids:
        try:
            rev = approve_and_apply_finding(db, fid, applied_by=applied_by)
            applied_revisions.append(rev)
        except ValueError as exc:
            skipped.append({"id": str(fid), "reason": str(exc)})
    return {
        "applied_count": len(applied_revisions),
        "revision_ids": [str(r.id) for r in applied_revisions],
        "skipped": skipped,
    }


def approve_and_apply_finding(
    db: Session,
    finding_id: uuid.UUID,
    *,
    applied_by: str = "local-development-user",
) -> AuditRevision:
    """Atomically apply an approved audit correction and record a rollback snapshot."""
    finding = db.query(AuditFinding).filter(AuditFinding.id == finding_id).first()
    if not finding:
        raise ValueError("Audit finding not found")
    if finding.status not in ("OPEN", "PREVIEWED"):
        raise ValueError(f"Finding cannot be applied from status={finding.status}")

    before_snap, after_snap = _apply_patch_in_session(db, finding)
    revision = AuditRevision(
        finding_id=finding.id,
        action_type=finding.suggested_action,
        status="APPLIED",
        before_snapshot=before_snap,
        after_snapshot=after_snap,
        applied_by=applied_by,
    )
    db.add(revision)
    finding.status = "APPLIED"
    finding.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(revision)
    return revision


def dismiss_finding(db: Session, finding_id: uuid.UUID) -> AuditFinding:
    finding = db.query(AuditFinding).filter(AuditFinding.id == finding_id).first()
    if not finding:
        raise ValueError("Audit finding not found")
    finding.status = "DISMISSED"
    finding.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(finding)
    return finding


def rollback_revision(db: Session, revision_id: uuid.UUID) -> AuditRevision:
    """Roll back an applied audit revision using its stored before_snapshot."""
    revision = db.query(AuditRevision).filter(AuditRevision.id == revision_id).first()
    if not revision:
        raise ValueError("Audit revision not found")
    if revision.status != "APPLIED":
        raise ValueError(f"Revision is already {revision.status}")

    before_snap = revision.before_snapshot or {}
    after_snap = revision.after_snapshot or {}
    deleted_ids = set(after_snap.get("deleted_transaction_ids") or [])

    # 1. Restore any transaction rows that were updated or deleted
    for row in before_snap.get("transactions", []):
        coerced = _coerce_transaction_row(row)
        txn_id = coerced["id"]
        if str(txn_id) in deleted_ids:
            db.add(Transaction(**coerced))
        else:
            existing = db.query(Transaction).filter(Transaction.id == txn_id).first()
            if existing is None:
                db.add(Transaction(**coerced))
            else:
                for k, v in coerced.items():
                    if k != "id":
                        setattr(existing, k, v)
    db.flush()

    # 2. Restore any GmailMessage links modified during consolidation
    for msg_row in before_snap.get("gmail_messages", []):
        msg = db.query(GmailMessage).filter(GmailMessage.id == uuid.UUID(msg_row["id"])).first()
        if msg:
            msg.transaction_id = uuid.UUID(msg_row["transaction_id"]) if msg_row.get("transaction_id") else None
            msg.status = msg_row["status"]

    revision.status = "ROLLED_BACK"
    revision.rolled_back_at = datetime.now(timezone.utc)
    finding = (
        db.query(AuditFinding).filter(AuditFinding.id == revision.finding_id).first()
        if revision.finding_id is not None
        else None
    )
    if finding:
        finding.status = "OPEN"
        finding.updated_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(revision)
    return revision
