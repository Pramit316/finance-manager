"""Import orchestration service.

Coordinates the full import pipeline:
upload → hash → create import → parse → validate → reconcile → dedup & cross-source reconcile → insert/update → classify → result
"""

import hashlib
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.statement_import import (
    ImportStatus,
    ReconciliationStatus,
    StatementImport,
    StatementSource,
)
from app.models.transaction import Transaction
from app.parsers.base import ParsedTransaction, StatementParser
from app.parsers.esewa import EsewaStatementParser
from app.parsers.nabil import NabilStatementParser
from app.parsers.standard_chartered import StandardCharteredStatementParser
from app.services.cross_source_reconciliation import (
    apply_cross_source_reconciliation,
    find_cross_source_match,
)
from app.services.deduplication import compute_transaction_hash
from app.services.reconciliation import (
    reconcile_statement,
    validate_running_balance,
)

logger = logging.getLogger(__name__)

# Parser registry
PARSERS: dict[str, StatementParser] = {
    "ESEWA": EsewaStatementParser(),
    "NABIL": NabilStatementParser(),
    "STANDARD_CHARTERED": StandardCharteredStatementParser(),
}


def compute_file_hash(file_bytes: bytes) -> str:
    """Compute SHA-256 hash of uploaded file."""
    return hashlib.sha256(file_bytes).hexdigest()


def _build_initial_provenance(source: str, stmt_import_id: uuid.UUID, txn_hash: str) -> dict:
    return {
        "sources": [source],
        "statement_import_ids": [str(stmt_import_id)],
        "transaction_hashes": [txn_hash],
    }


def _reclassify_single_transaction(db: Session, txn: Transaction, user_esewa_numbers: set[str]) -> None:
    """Re-evaluate classification on a reconciled transaction unless USER or MATCHING owns it."""
    if txn.classification_source in ("USER", "MATCHING"):
        return
    from app.services.classification import _apply_classification, classify_transaction

    result = classify_transaction(txn, user_esewa_numbers=user_esewa_numbers)
    _apply_classification(txn, result)


def import_statement(
    db: Session,
    account_id: uuid.UUID,
    source: str,
    filename: str,
    file_bytes: bytes,
) -> StatementImport:
    """Execute the full statement import pipeline.

    Returns the completed StatementImport record with metrics.
    """
    file_hash = compute_file_hash(file_bytes)

    stmt_import = StatementImport(
        source=StatementSource(source),
        account_id=account_id,
        filename=filename,
        file_hash=file_hash,
        status=ImportStatus.PARSING,
    )
    db.add(stmt_import)
    db.flush()

    try:
        parser = PARSERS.get(source)
        if parser is None:
            stmt_import.status = ImportStatus.FAILED
            stmt_import.error_message = f"Unsupported source: {source}"
            stmt_import.completed_at = datetime.now(timezone.utc)
            db.commit()
            return stmt_import

        parsed = parser.parse(file_bytes, filename)

        if parsed.errors:
            stmt_import.status = ImportStatus.FAILED
            stmt_import.error_message = "; ".join(parsed.errors[:5])
            stmt_import.row_errors = {"errors": parsed.errors}
            stmt_import.completed_at = datetime.now(timezone.utc)
            db.commit()
            return stmt_import

        invalid_records = list(parsed.invalid_transactions or [])
        stmt_import.period_from = parsed.period_from
        stmt_import.period_to = parsed.period_to
        stmt_import.opening_balance = parsed.opening_balance
        stmt_import.closing_balance = parsed.closing_balance
        stmt_import.currency = parsed.currency
        stmt_import.total_debit = parsed.total_debit
        stmt_import.total_credit = parsed.total_credit
        stmt_import.rows_read = len(parsed.transactions) + len(invalid_records)
        stmt_import.rows_parsed = len(parsed.transactions)

        # Persist wallet/account number extracted from statement metadata
        if parsed.account_number:
            account = db.query(Account).filter(Account.id == account_id).first()
            if account is not None:
                current = account.account_number or ""
                is_placeholder = not current or current.upper() in (
                    "ESEWA_DEFAULT",
                    "NABIL_DEFAULT",
                    "DEFAULT",
                    "UNKNOWN",
                )
                if is_placeholder or (parsed.account_number.isdigit() and not current.isdigit()):
                    account.account_number = parsed.account_number
                    db.flush()
                    logger.info(
                        "Updated account %s account_number to %s",
                        account_id,
                        parsed.account_number,
                    )

        stmt_import.status = ImportStatus.VALIDATING
        row_errors_payload: dict = {}
        if parsed.warnings:
            row_errors_payload["warnings"] = list(parsed.warnings)
        if invalid_records:
            row_errors_payload["invalid_transactions"] = invalid_records

        # Statement-level reconciliation
        recon_result = reconcile_statement(parsed)
        if recon_result.opening_balance is not None:
            stmt_import.reconciliation_difference = recon_result.difference
            if recon_result.passed:
                stmt_import.reconciliation_status = ReconciliationStatus.PASSED
            else:
                stmt_import.reconciliation_status = ReconciliationStatus.FAILED
                stmt_import.status = ImportStatus.NEEDS_REVIEW
                stmt_import.error_message = (
                    f"Reconciliation failed: difference = {recon_result.difference}"
                )
        else:
            stmt_import.reconciliation_status = ReconciliationStatus.NOT_AVAILABLE

        # Running balance validation
        if source == "NABIL" and parsed.opening_balance is not None:
            rb_errors = validate_running_balance(
                parsed.transactions,
                opening_balance=parsed.opening_balance,
                reverse_order=bool(parsed.is_descending),
            )
            if rb_errors:
                row_errors_payload["running_balance_errors"] = rb_errors
                if stmt_import.reconciliation_status != ReconciliationStatus.FAILED:
                    stmt_import.reconciliation_status = ReconciliationStatus.FAILED
                    stmt_import.status = ImportStatus.NEEDS_REVIEW
                    stmt_import.error_message = (
                        f"Running balance validation failed: {len(rb_errors)} errors"
                    )
        elif source == "ESEWA" and parsed.transactions:
            oldest_txn = parsed.transactions[-1]
            if oldest_txn.balance_after is not None:
                esewa_opening = oldest_txn.balance_after
                if oldest_txn.debit_amount and oldest_txn.debit_amount > 0:
                    esewa_opening += oldest_txn.debit_amount
                if oldest_txn.credit_amount and oldest_txn.credit_amount > 0:
                    esewa_opening -= oldest_txn.credit_amount

                rb_errors = validate_running_balance(
                    parsed.transactions,
                    opening_balance=esewa_opening,
                    reverse_order=True,
                )
                if rb_errors:
                    row_errors_payload["running_balance_errors"] = rb_errors

        account_id_str = str(account_id)
        existing_hashes = {
            row[0]
            for row in db.query(Transaction.transaction_hash)
            .filter(Transaction.account_id == account_id)
            .all()
        }

        rows_inserted = 0
        reconciled_rows = 0
        updated_rows = 0
        duplicate_rows = 0
        invalid_rows = len(invalid_records)
        ambiguous_rows = 0
        ambiguous_records: list[dict] = []
        claimed_ids: set[uuid.UUID] = set()
        reconciled_txn_ids: list[uuid.UUID] = []

        # Precompute hashes and separate same-source exact duplicates first
        candidates: list[tuple[ParsedTransaction, str]] = []
        for txn in parsed.transactions:
            if txn.needs_review:
                invalid_rows += 1
                invalid_records.append(
                    {
                        "source_row_number": txn.source_row_number,
                        "transaction_date": txn.transaction_date.isoformat(),
                        "description": txn.description_raw,
                        "error": txn.validation_error or "Flagged for review",
                    }
                )
                continue

            txn_hash = compute_transaction_hash(txn, account_id_str)
            if txn_hash in existing_hashes:
                duplicate_rows += 1
                continue
            candidates.append((txn, txn_hash))

        # Pass 1: exact cross-source matches (bank reference / exact date+amount+balance)
        pass1_results: dict[int, tuple[object, str]] = {}
        pass1_ambiguous: dict[int, str] = {}
        remaining_indices: list[int] = []

        for idx, (txn, _) in enumerate(candidates):
            match_res = find_cross_source_match(
                db,
                txn,
                account_id,
                currency=parsed.currency,
                excluded_ids=claimed_ids,
                allow_nearby_fallback=False,
            )
            if match_res.transaction is not None:
                claimed_ids.add(match_res.transaction.id)
                pass1_results[idx] = (match_res.transaction, match_res.reason or "matched")
            elif match_res.is_ambiguous:
                pass1_ambiguous[idx] = match_res.reason or "ambiguous"
            else:
                remaining_indices.append(idx)

        # Pass 2: +-1 day balance or composite fallback for remaining unmatched rows
        pass2_results: dict[int, tuple[object, str]] = {}
        pass2_ambiguous: dict[int, str] = {}
        for idx in remaining_indices:
            txn, _ = candidates[idx]
            match_res = find_cross_source_match(
                db,
                txn,
                account_id,
                currency=parsed.currency,
                excluded_ids=claimed_ids,
                allow_nearby_fallback=True,
            )
            if match_res.transaction is not None:
                claimed_ids.add(match_res.transaction.id)
                pass2_results[idx] = (match_res.transaction, match_res.reason or "matched")
            elif match_res.is_ambiguous:
                pass2_ambiguous[idx] = match_res.reason or "ambiguous"

        # Apply reconciliations, flag ambiguous rows, and insert genuinely new rows
        for idx, (txn, txn_hash) in enumerate(candidates):
            if idx in pass1_results or idx in pass2_results:
                matched_txn, match_reason = pass1_results.get(idx) or pass2_results[idx]
                try:
                    with db.begin_nested():
                        was_updated = apply_cross_source_reconciliation(
                            db,
                            matched_txn,
                            txn,
                            incoming_hash=txn_hash,
                            incoming_import_id=stmt_import.id,
                            match_reason=match_reason,
                        )
                    existing_hashes.add(txn_hash)
                    reconciled_rows += 1
                    reconciled_txn_ids.append(matched_txn.id)
                    if was_updated:
                        updated_rows += 1
                except IntegrityError:
                    # Another row/concurrent transaction already holds the target hash
                    duplicate_rows += 1
                continue

            if idx in pass1_ambiguous or idx in pass2_ambiguous:
                reason = pass1_ambiguous.get(idx) or pass2_ambiguous[idx]
                ambiguous_rows += 1
                ambiguous_records.append(
                    {
                        "source_row_number": txn.source_row_number,
                        "transaction_date": txn.transaction_date.isoformat(),
                        "amount": str(txn.amount),
                        "balance_after": str(txn.balance_after) if txn.balance_after is not None else None,
                        "description": txn.description_raw,
                        "reason": reason,
                    }
                )
                continue

            if txn_hash in existing_hashes:
                duplicate_rows += 1
                continue

            db_txn = Transaction(
                source=StatementSource(source),
                account_id=account_id,
                statement_import_id=stmt_import.id,
                transaction_date=txn.transaction_date,
                transaction_timestamp=txn.transaction_timestamp,
                description_raw=txn.description_raw,
                amount=txn.amount,
                debit_amount=txn.debit_amount,
                credit_amount=txn.credit_amount,
                currency=parsed.currency,
                balance_after=txn.balance_after,
                source_reference=txn.source_reference,
                source_row_number=txn.source_row_number,
                transaction_hash=txn_hash,
                raw_payload=txn.raw_payload,
                source_provenance=_build_initial_provenance(source, stmt_import.id, txn_hash),
            )

            try:
                with db.begin_nested():
                    db.add(db_txn)
                    db.flush()
                rows_inserted += 1
                existing_hashes.add(txn_hash)
            except IntegrityError:
                duplicate_rows += 1

        if ambiguous_records:
            row_errors_payload["ambiguous_records"] = ambiguous_records

        if row_errors_payload:
            stmt_import.row_errors = row_errors_payload

        stmt_import.rows_inserted = rows_inserted
        stmt_import.reconciled_rows = reconciled_rows
        stmt_import.updated_rows = updated_rows
        stmt_import.duplicate_rows = duplicate_rows
        stmt_import.invalid_rows = invalid_rows
        stmt_import.ambiguous_rows = ambiguous_rows

        if invalid_rows > 0 or ambiguous_rows > 0:
            stmt_import.status = ImportStatus.NEEDS_REVIEW
            parts = []
            if stmt_import.error_message:
                parts.append(stmt_import.error_message)
            if invalid_rows > 0:
                parts.append(f"{invalid_rows} invalid row(s) flagged for review")
            if ambiguous_rows > 0:
                parts.append(f"{ambiguous_rows} ambiguous match(es) require review")
            stmt_import.error_message = "; ".join(parts)

        if stmt_import.status == ImportStatus.VALIDATING:
            stmt_import.status = ImportStatus.IMPORTED

        stmt_import.completed_at = datetime.now(timezone.utc)
        db.commit()

        # Auto-classify newly imported and newly reconciled non-user transactions
        if rows_inserted > 0 or reconciled_rows > 0:
            try:
                from app.services.classification import classify_import_transactions
                from app.services.internal_transfer import match_internal_transfers

                classify_import_transactions(db, stmt_import.id)
                if reconciled_txn_ids:
                    user_esewa_numbers = {
                        acc.account_number
                        for acc in db.query(Account)
                        .filter(Account.institution == "ESEWA", Account.account_number.isnot(None))
                        .all()
                    }
                    reconciled_txns = (
                        db.query(Transaction).filter(Transaction.id.in_(reconciled_txn_ids)).all()
                    )
                    for r_txn in reconciled_txns:
                        _reclassify_single_transaction(db, r_txn, user_esewa_numbers)
                    db.commit()
                match_internal_transfers(db)
            except Exception as exc:
                logger.warning(
                    "Auto-classification/transfer matching failed for import %s: %s",
                    stmt_import.id,
                    exc,
                )

        return stmt_import

    except Exception as exc:
        db.rollback()
        stmt_import_failed = StatementImport(
            id=stmt_import.id,
            source=StatementSource(source),
            account_id=account_id,
            filename=filename,
            file_hash=file_hash,
            status=ImportStatus.FAILED,
            error_message=str(exc)[:1000],
            completed_at=datetime.now(timezone.utc),
        )
        db.merge(stmt_import_failed)
        db.commit()
        logger.error("Import failed for %s: %s", filename, exc, exc_info=True)
        return stmt_import_failed
