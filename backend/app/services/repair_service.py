"""Safe data repair service for broken 0.00 Nabil transactions and cross-source duplicates.

Supports dry-run analysis by default, optional recovery from original statement
PDFs, raw payloads, or uniquely matched Gmail alerts, duplicate consolidation
preserving user-defined metadata, and summary recalculation.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.gmail import GmailMessage
from app.models.statement_import import (
    ImportStatus,
    ReconciliationStatus,
    StatementImport,
    StatementSource,
)
from app.models.transaction import Transaction, TransactionKind
from app.parsers.base import ParsedTransaction
from app.parsers.nabil import NabilStatementParser
from app.services import analytics, classification, internal_transfer
from app.services.cross_source_reconciliation import (
    AUTHORITATIVE_STATEMENT_SOURCES,
    apply_cross_source_reconciliation,
    find_cross_source_match,
    normalize_description,
)
from app.services.deduplication import compute_transaction_hash

logger = logging.getLogger(__name__)


@dataclass
class RepairAction:
    action: str
    transaction_id: str
    account_id: str
    source: str
    transaction_date: str
    description: str
    details: dict = field(default_factory=dict)


@dataclass
class RepairReport:
    dry_run: bool
    affected_zero_amount_count: int = 0
    repaired_from_statement_file: int = 0
    repaired_from_raw_payload: int = 0
    repaired_from_gmail_match: int = 0
    repaired_from_balance_continuity: int = 0
    unrepairable_needs_reimport: int = 0
    duplicates_consolidated: int = 0
    ambiguous_duplicates_skipped: int = 0
    reclassified_count: int = 0
    transfers_matched: int = 0
    imports_recalculated: int = 0
    before_summary: dict = field(default_factory=dict)
    after_summary: dict = field(default_factory=dict)
    actions: list[dict] = field(default_factory=list)
    unrepairable_records: list[dict] = field(default_factory=list)
    ambiguous_records: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _safe_decimal(value) -> Optional[Decimal]:
    if value is None or value == "" or value == "None":
        return None
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _snapshot_summary(db: Session) -> dict:
    summary = analytics.get_analytics_summary(db)
    balances = analytics.get_latest_account_balances(db)
    return {
        "total_income": str(summary["total_income"]),
        "total_spending": str(summary["total_spending"]),
        "net_cash_flow": str(summary["net_cash_flow"]),
        "internal_transfers": str(summary["internal_transfers"]),
        "transaction_count": summary["transaction_count"],
        "account_balances": [
            {
                "account_id": str(b["account_id"]),
                "account_name": b["account_name"],
                "institution": b["institution"],
                "latest_balance": str(b["latest_balance"]) if b["latest_balance"] is not None else None,
            }
            for b in balances
        ],
    }


def _preserve_user_fields(target: Transaction, donor: Transaction) -> None:
    """Copy user-defined classification/notes/tags from donor onto target if target lacks USER override."""
    if donor.classification_source == "USER" and target.classification_source != "USER":
        target.transaction_kind = donor.transaction_kind
        target.category = donor.category
        target.subcategory = donor.subcategory
        target.merchant = donor.merchant
        target.classification_source = donor.classification_source
        target.classification_confidence = donor.classification_confidence
        target.classification_reason = donor.classification_reason
    else:
        if not target.category and donor.category:
            target.category = donor.category
        if not target.subcategory and donor.subcategory:
            target.subcategory = donor.subcategory
        if not target.merchant and donor.merchant:
            target.merchant = donor.merchant

    donor_raw = dict(donor.raw_payload or {})
    target_raw = dict(target.raw_payload or {})
    for key in ("notes", "tags"):
        if key in donor_raw and key not in target_raw:
            target_raw[key] = donor_raw[key]
    target.raw_payload = target_raw or target.raw_payload


def _load_statement_candidates(statement_files: list[str] | None) -> list[tuple[Optional[str], ParsedTransaction]]:
    """Parse any user-supplied Nabil PDF files to recover authoritative row values."""
    if not statement_files:
        return []
    parser = NabilStatementParser()
    items: list[tuple[Optional[str], ParsedTransaction]] = []
    for path_str in statement_files:
        path = Path(path_str)
        if not path.is_file():
            logger.warning("Statement file not found for repair: %s", path_str)
            continue
        parsed = parser.parse(path.read_bytes(), path.name)
        if parsed.errors:
            logger.warning("Could not parse %s for repair: %s", path.name, parsed.errors)
            continue
        for txn in parsed.transactions:
            if not txn.needs_review and txn.amount != 0:
                items.append((parsed.account_number, txn))
    return items


def _match_broken_row_to_statement(
    broken: Transaction,
    account: Optional[Account],
    parsed_pool: list[tuple[Optional[str], ParsedTransaction]],
    used_indices: set[int],
) -> Optional[ParsedTransaction]:
    """Match a broken 0.00 DB row to an authoritative parsed PDF row."""
    acct_num = (account.account_number or "").strip() if account else ""
    matches: list[tuple[int, ParsedTransaction]] = []
    for idx, (stmt_acct, p_txn) in enumerate(parsed_pool):
        if idx in used_indices:
            continue
        if stmt_acct and acct_num and stmt_acct != acct_num:
            continue
        if p_txn.transaction_date != broken.transaction_date:
            continue
        if broken.balance_after is not None and p_txn.balance_after != broken.balance_after:
            continue
        if broken.source_row_number is not None and p_txn.source_row_number != broken.source_row_number:
            # Allow row-number mismatch only if descriptions match closely
            if normalize_description(p_txn.description_raw) != normalize_description(broken.description_raw):
                continue
        matches.append((idx, p_txn))

    if len(matches) == 1:
        used_indices.add(matches[0][0])
        return matches[0][1]
    return None


def _to_parsed_from_db(txn: Transaction) -> ParsedTransaction:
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


def run_data_repair(
    db: Session,
    *,
    apply: bool = False,
    statement_files: list[str] | None = None,
    infer_from_balances: bool = False,
    account_id: Optional[uuid.UUID] = None,
) -> RepairReport:
    """Inspect and optionally repair broken 0.00 Nabil transactions and cross-source duplicates.

    When apply=False (default dry-run), runs inside a rolled-back transaction/savepoint
    so the database is completely untouched while producing an accurate before/after report.
    """
    report = RepairReport(dry_run=not apply)
    report.before_summary = _snapshot_summary(db)

    accounts_by_id: dict[uuid.UUID, Account] = {
        acc.id: acc for acc in db.query(Account).all()
    }
    parsed_pool = _load_statement_candidates(statement_files)
    used_parsed_indices: set[int] = set()

    # 1. Identify zero-amount non-manual transactions
    zero_query = db.query(Transaction).filter(
        Transaction.amount == Decimal("0"),
        Transaction.is_manual == False,  # noqa: E712
    )
    if account_id is not None:
        zero_query = zero_query.filter(Transaction.account_id == account_id)

    broken_txns = zero_query.order_by(
        Transaction.account_id,
        Transaction.transaction_date,
        Transaction.source_row_number.nulls_last(),
    ).all()
    report.affected_zero_amount_count = len(broken_txns)

    # Track statement imports whose rows are touched so we can recalculate metrics
    touched_import_ids: set[uuid.UUID] = set()
    claimed_gmail_ids: set[uuid.UUID] = set()

    # Use a nested savepoint during dry-run so we can simulate after_summary and roll back cleanly
    savepoint = db.begin_nested() if not apply else None

    try:
        # ── Step A: Recover zero-amount records ──────────────────────────────
        for txn in broken_txns:
            src_val = txn.source.value if hasattr(txn.source, "value") else str(txn.source)
            acct = accounts_by_id.get(txn.account_id)
            recovered = False

            # Strategy 1: Original statement file provided
            stmt_match = _match_broken_row_to_statement(
                txn, acct, parsed_pool, used_parsed_indices
            )
            if stmt_match is not None:
                old_amount = str(txn.amount)
                txn.amount = stmt_match.amount
                txn.debit_amount = stmt_match.debit_amount
                txn.credit_amount = stmt_match.credit_amount
                txn.balance_after = stmt_match.balance_after or txn.balance_after
                txn.description_raw = stmt_match.description_raw
                txn.transaction_hash = compute_transaction_hash(
                    stmt_match, str(txn.account_id)
                )
                if txn.statement_import_id:
                    touched_import_ids.add(txn.statement_import_id)
                report.repaired_from_statement_file += 1
                report.actions.append(
                    asdict(
                        RepairAction(
                            action="REPAIR_FROM_STATEMENT_FILE",
                            transaction_id=str(txn.id),
                            account_id=str(txn.account_id),
                            source=src_val,
                            transaction_date=txn.transaction_date.isoformat(),
                            description=txn.description_raw,
                            details={"old_amount": old_amount, "new_amount": str(txn.amount)},
                        )
                    )
                )
                recovered = True

            # Strategy 2: Recover from raw_payload if non-zero withdraw/deposit exists
            if not recovered and txn.raw_payload:
                raw_w = _safe_decimal(txn.raw_payload.get("withdraw") or txn.raw_payload.get("withdraw_raw"))
                raw_d = _safe_decimal(txn.raw_payload.get("deposit") or txn.raw_payload.get("deposit_raw"))
                if raw_w and raw_w > 0 and not (raw_d and raw_d > 0):
                    txn.debit_amount = raw_w
                    txn.credit_amount = None
                    txn.amount = -raw_w
                    recovered = True
                elif raw_d and raw_d > 0 and not (raw_w and raw_w > 0):
                    txn.debit_amount = None
                    txn.credit_amount = raw_d
                    txn.amount = raw_d
                    recovered = True

                if recovered:
                    txn.transaction_hash = compute_transaction_hash(
                        _to_parsed_from_db(txn), str(txn.account_id)
                    )
                    if txn.statement_import_id:
                        touched_import_ids.add(txn.statement_import_id)
                    report.repaired_from_raw_payload += 1
                    report.actions.append(
                        asdict(
                            RepairAction(
                                action="REPAIR_FROM_RAW_PAYLOAD",
                                transaction_id=str(txn.id),
                                account_id=str(txn.account_id),
                                source=src_val,
                                transaction_date=txn.transaction_date.isoformat(),
                                description=txn.description_raw,
                                details={"new_amount": str(txn.amount)},
                            )
                        )
                    )

            # Strategy 3: Unique Gmail alert match on same account + same non-null balance_after (+-1 day)
            if not recovered and txn.balance_after is not None:
                gmail_candidates = (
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
                gmail_candidates = [g for g in gmail_candidates if g.id not in claimed_gmail_ids]
                if len(gmail_candidates) == 1:
                    gmail_txn = gmail_candidates[0]
                    claimed_gmail_ids.add(gmail_txn.id)
                    txn.amount = gmail_txn.amount
                    txn.debit_amount = gmail_txn.debit_amount
                    txn.credit_amount = gmail_txn.credit_amount
                    if txn.transaction_timestamp is None and gmail_txn.transaction_timestamp is not None:
                        txn.transaction_timestamp = gmail_txn.transaction_timestamp
                    _preserve_user_fields(txn, gmail_txn)
                    txn.transaction_hash = compute_transaction_hash(
                        _to_parsed_from_db(txn), str(txn.account_id)
                    )
                    # Consolidate the duplicate Gmail row cleanly onto this statement transaction
                    for msg in db.query(GmailMessage).filter(GmailMessage.transaction_id == gmail_txn.id).all():
                        msg.transaction_id = txn.id
                        msg.status = "MATCHED_EXISTING_TRANSACTION"
                    prov = dict(txn.source_provenance or {})
                    sources = list(prov.get("sources") or [src_val])
                    if StatementSource.GMAIL_TRANSACTION_ALERT.value not in sources:
                        sources.append(StatementSource.GMAIL_TRANSACTION_ALERT.value)
                    prov["sources"] = sources
                    prov["consolidated_gmail_transaction_id"] = str(gmail_txn.id)
                    txn.source_provenance = prov

                    db.delete(gmail_txn)
                    db.flush()
                    if txn.statement_import_id:
                        touched_import_ids.add(txn.statement_import_id)
                    report.repaired_from_gmail_match += 1
                    report.duplicates_consolidated += 1
                    report.actions.append(
                        asdict(
                            RepairAction(
                                action="REPAIR_AND_CONSOLIDATE_FROM_GMAIL",
                                transaction_id=str(txn.id),
                                account_id=str(txn.account_id),
                                source=src_val,
                                transaction_date=txn.transaction_date.isoformat(),
                                description=txn.description_raw,
                                details={
                                    "consolidated_gmail_id": str(gmail_txn.id),
                                    "new_amount": str(txn.amount),
                                },
                            )
                        )
                    )
                    recovered = True

            # Strategy 4 (opt-in): Infer from established running-balance continuity on same StatementImport
            if not recovered and infer_from_balances and txn.statement_import_id and txn.balance_after is not None:
                inferred_delta = _try_infer_from_import_continuity(db, txn)
                if inferred_delta is not None and inferred_delta != Decimal("0"):
                    txn.amount = inferred_delta
                    if inferred_delta < 0:
                        txn.debit_amount = abs(inferred_delta)
                        txn.credit_amount = None
                    else:
                        txn.debit_amount = None
                        txn.credit_amount = inferred_delta
                    raw = dict(txn.raw_payload or {})
                    raw["amount_inferred_from_balance_repair"] = True
                    txn.raw_payload = raw
                    txn.transaction_hash = compute_transaction_hash(
                        _to_parsed_from_db(txn), str(txn.account_id)
                    )
                    touched_import_ids.add(txn.statement_import_id)
                    report.repaired_from_balance_continuity += 1
                    report.actions.append(
                        asdict(
                            RepairAction(
                                action="REPAIR_FROM_BALANCE_CONTINUITY",
                                transaction_id=str(txn.id),
                                account_id=str(txn.account_id),
                                source=src_val,
                                transaction_date=txn.transaction_date.isoformat(),
                                description=txn.description_raw,
                                details={"new_amount": str(txn.amount)},
                            )
                        )
                    )
                    recovered = True

            if not recovered:
                report.unrepairable_needs_reimport += 1
                report.unrepairable_records.append(
                    {
                        "transaction_id": str(txn.id),
                        "account_id": str(txn.account_id),
                        "source": src_val,
                        "transaction_date": txn.transaction_date.isoformat(),
                        "description": txn.description_raw,
                        "balance_after": str(txn.balance_after) if txn.balance_after is not None else None,
                        "reason": "Original statement unavailable and no unique Gmail/balance match; re-import statement PDF",
                    }
                )

        db.flush()

        # ── Step B: Consolidate existing cross-source duplicates (Statement <-> Gmail) ──
        gmail_txns_q = db.query(Transaction).filter(
            Transaction.source == StatementSource.GMAIL_TRANSACTION_ALERT,
            Transaction.amount != Decimal("0"),
        )
        if account_id is not None:
            gmail_txns_q = gmail_txns_q.filter(Transaction.account_id == account_id)

        claimed_stmt_ids: set[uuid.UUID] = set()
        for gmail_txn in gmail_txns_q.order_by(Transaction.transaction_date, Transaction.created_at).all():
            parsed_gmail = _to_parsed_from_db(gmail_txn)
            match_res = find_cross_source_match(
                db,
                parsed_gmail,
                gmail_txn.account_id,
                currency=gmail_txn.currency,
                excluded_ids=claimed_stmt_ids,
            )
            if match_res.is_ambiguous:
                report.ambiguous_duplicates_skipped += 1
                report.ambiguous_records.append(
                    {
                        "gmail_transaction_id": str(gmail_txn.id),
                        "account_id": str(gmail_txn.account_id),
                        "transaction_date": gmail_txn.transaction_date.isoformat(),
                        "amount": str(gmail_txn.amount),
                        "balance_after": str(gmail_txn.balance_after) if gmail_txn.balance_after is not None else None,
                        "reason": match_res.reason,
                    }
                )
                continue

            if match_res.transaction is None:
                continue

            stmt_txn = match_res.transaction
            stmt_src = stmt_txn.source.value if hasattr(stmt_txn.source, "value") else str(stmt_txn.source)
            if stmt_txn.source not in AUTHORITATIVE_STATEMENT_SOURCES:
                continue

            claimed_stmt_ids.add(stmt_txn.id)
            _preserve_user_fields(stmt_txn, gmail_txn)
            apply_cross_source_reconciliation(
                db,
                stmt_txn,
                parsed_gmail,
                incoming_hash=gmail_txn.transaction_hash,
                incoming_import_id=gmail_txn.statement_import_id,
                match_reason=f"repair_consolidation:{match_res.reason}",
            )
            for msg in db.query(GmailMessage).filter(GmailMessage.transaction_id == gmail_txn.id).all():
                msg.transaction_id = stmt_txn.id
                msg.status = "MATCHED_EXISTING_TRANSACTION"
            db.delete(gmail_txn)
            db.flush()

            report.duplicates_consolidated += 1
            report.actions.append(
                asdict(
                    RepairAction(
                        action="CONSOLIDATE_DUPLICATE_GMAIL_TO_STATEMENT",
                        transaction_id=str(stmt_txn.id),
                        account_id=str(stmt_txn.account_id),
                        source=stmt_src,
                        transaction_date=stmt_txn.transaction_date.isoformat(),
                        description=stmt_txn.description_raw,
                        details={
                            "removed_gmail_transaction_id": str(gmail_txn.id),
                            "match_reason": match_res.reason,
                            "amount": str(stmt_txn.amount),
                        },
                    )
                )
            )

        # ── Step C: Re-run deterministic classification and transfer matching ──
        cls_res = classification.run_classification(db, commit=apply)
        report.reclassified_count = cls_res.get("classified", 0)
        transfer_res = internal_transfer.match_internal_transfers(db, commit=apply)
        report.transfers_matched = transfer_res.get("matched_transactions", 0)

        # ── Step D: Recalculate touched StatementImport reconciliation metrics ──
        for imp_id in touched_import_ids:
            stmt_imp = db.query(StatementImport).filter(StatementImport.id == imp_id).first()
            if stmt_imp is None:
                continue
            imp_txns = db.query(Transaction).filter(Transaction.statement_import_id == imp_id).all()
            total_debit = sum((t.debit_amount or Decimal("0") for t in imp_txns), Decimal("0"))
            total_credit = sum((t.credit_amount or Decimal("0") for t in imp_txns), Decimal("0"))
            stmt_imp.total_debit = total_debit
            stmt_imp.total_credit = total_credit
            if stmt_imp.opening_balance is not None and stmt_imp.closing_balance is not None:
                calc_closing = stmt_imp.opening_balance + total_credit - total_debit
                diff = calc_closing - stmt_imp.closing_balance
                stmt_imp.reconciliation_difference = diff
                if abs(diff) < Decimal("0.01") and not any(t.amount == Decimal("0") for t in imp_txns):
                    stmt_imp.reconciliation_status = ReconciliationStatus.PASSED
                    stmt_imp.status = ImportStatus.IMPORTED
                    stmt_imp.error_message = None
                else:
                    stmt_imp.reconciliation_status = ReconciliationStatus.FAILED
                    stmt_imp.status = ImportStatus.NEEDS_REVIEW
            report.imports_recalculated += 1

        db.flush()
        report.after_summary = _snapshot_summary(db)

        if apply:
            db.commit()
        else:
            if savepoint is not None:
                savepoint.rollback()
            db.rollback()
    except Exception:
        if savepoint is not None:
            savepoint.rollback()
        db.rollback()
        raise

    return report


def _try_infer_from_import_continuity(db: Session, txn: Transaction) -> Optional[Decimal]:
    """Infer delta strictly when full StatementImport ordering & opening/closing continuity hold."""
    stmt_imp = (
        db.query(StatementImport)
        .filter(StatementImport.id == txn.statement_import_id)
        .first()
    )
    if stmt_imp is None or stmt_imp.opening_balance is None:
        return None
    rows = (
        db.query(Transaction)
        .filter(Transaction.statement_import_id == stmt_imp.id)
        .order_by(Transaction.source_row_number.asc().nulls_last(), Transaction.transaction_date.asc())
        .all()
    )
    if not rows or any(r.source_row_number is None or r.balance_after is None for r in rows):
        return None
    # Verify contiguous 1..N sequence
    row_nums = [r.source_row_number for r in rows]
    if row_nums != list(range(1, len(rows) + 1)):
        return None

    idx = next((i for i, r in enumerate(rows) if r.id == txn.id), None)
    if idx is None:
        return None
    prev_bal = stmt_imp.opening_balance if idx == 0 else rows[idx - 1].balance_after
    if prev_bal is None or txn.balance_after is None:
        return None
    return txn.balance_after - prev_bal


def export_backup(db: Session, backup_path: Path) -> dict:
    """Export transactions, statement_imports, and gmail_messages to JSON before applying repairs."""
    backup_path.parent.mkdir(parents=True, exist_ok=True)

    def _serialize_row(obj) -> dict:
        data = {}
        for col in obj.__table__.columns:
            val = getattr(obj, col.name)
            if isinstance(val, (uuid.UUID, Decimal)):
                val = str(val)
            elif hasattr(val, "value"):
                val = val.value
            elif hasattr(val, "isoformat"):
                val = val.isoformat()
            data[col.name] = val
        return data

    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "statement_imports": [_serialize_row(r) for r in db.query(StatementImport).all()],
        "transactions": [_serialize_row(r) for r in db.query(Transaction).all()],
        "gmail_messages": [_serialize_row(r) for r in db.query(GmailMessage).all()],
    }
    backup_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {
        "backup_file": str(backup_path),
        "transactions": len(payload["transactions"]),
        "statement_imports": len(payload["statement_imports"]),
        "gmail_messages": len(payload["gmail_messages"]),
    }


def restore_backup(db: Session, backup_path: Path) -> dict:
    """Restore statement_imports, transactions, and gmail_messages from a JSON backup."""
    from datetime import date as date_type

    payload = json.loads(backup_path.read_text(encoding="utf-8"))

    def _coerce(model_cls, row: dict) -> dict:
        coerced = {}
        for col in model_cls.__table__.columns:
            val = row.get(col.name)
            if val is None:
                coerced[col.name] = None
                continue
            type_name = col.type.__class__.__name__.upper()
            if type_name == "UUID":
                coerced[col.name] = uuid.UUID(val)
            elif type_name == "NUMERIC":
                coerced[col.name] = Decimal(val)
            elif type_name == "DATE":
                coerced[col.name] = date_type.fromisoformat(val)
            elif type_name == "DATETIME":
                coerced[col.name] = datetime.fromisoformat(val)
            elif type_name == "ENUM" and hasattr(col.type, "enum_class") and col.type.enum_class:
                coerced[col.name] = col.type.enum_class(val)
            else:
                coerced[col.name] = val
        return coerced

    db.query(GmailMessage).delete(synchronize_session=False)
    db.query(Transaction).delete(synchronize_session=False)
    db.query(StatementImport).delete(synchronize_session=False)
    db.flush()
    db.expunge_all()

    for row in payload.get("statement_imports", []):
        db.add(StatementImport(**_coerce(StatementImport, row)))
    db.flush()
    for row in payload.get("transactions", []):
        db.add(Transaction(**_coerce(Transaction, row)))
    db.flush()
    for row in payload.get("gmail_messages", []):
        db.add(GmailMessage(**_coerce(GmailMessage, row)))
    db.commit()

    return {
        "restored_from": str(backup_path),
        "statement_imports": len(payload.get("statement_imports", [])),
        "transactions": len(payload.get("transactions", [])),
        "gmail_messages": len(payload.get("gmail_messages", [])),
    }
