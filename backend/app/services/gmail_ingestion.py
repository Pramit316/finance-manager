"""Manual Gmail ingestion for Nabil transaction alerts."""

import base64
import hashlib
import logging
import re
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from email.utils import parseaddr

from googleapiclient.errors import HttpError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models.account import Account
from app.models.gmail import GmailConnection, GmailMessage
from app.models.statement_import import (
    ImportStatus,
    ReconciliationStatus,
    StatementImport,
    StatementSource,
)
from app.models.transaction import Transaction
from app.parsers.base import ParsedTransaction
from app.parsers.nabil_email import NabilEmailParser
from app.services.cross_source_reconciliation import (
    apply_cross_source_reconciliation,
    find_cross_source_match,
)
from app.services.deduplication import compute_transaction_hash
from app.services.gmail_client import gmail_service

logger = logging.getLogger(__name__)
MAX_GMAIL_RETRIES = 3
MAX_SYNC_PAGES = 20


class QuotaDeferred(Exception):
    """Gmail quota prevented this sync from safely continuing."""


def _is_quota_error(error: HttpError) -> bool:
    status = getattr(error.resp, "status", None)
    detail = str(error).lower()
    return status == 429 or (
        status == 403
        and any(code in detail for code in ("quotaexceeded", "userratelimitexceeded", "ratelimitexceeded"))
    )


def _execute_gmail_request(request_factory, operation: str):
    for attempt in range(MAX_GMAIL_RETRIES):
        try:
            return request_factory().execute()
        except HttpError as exc:
            if not _is_quota_error(exc):
                raise
            if attempt == MAX_GMAIL_RETRIES - 1:
                raise QuotaDeferred(operation) from exc
            delay = 2 ** attempt
            logger.warning("Gmail %s quota/rate limit; retrying in %ss", operation, delay)
            time.sleep(delay)


def _decode(data: str | None) -> str:
    if not data:
        return ""
    return base64.urlsafe_b64decode(data.encode() + b"=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _body(payload: dict) -> tuple[str, bool]:
    """Traverse MIME tree in document order and return primary HTML or plain text body."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _walk(part: dict) -> None:
        mime = (part.get("mimeType") or "").lower()
        disposition = ""
        for h in part.get("headers", []):
            if h.get("name", "").lower() == "content-disposition":
                disposition = (h.get("value") or "").lower()
        if "attachment" in disposition:
            return
        data = _decode(part.get("body", {}).get("data"))
        if mime == "text/html" and data:
            html_parts.append(data)
        elif mime == "text/plain" and data:
            plain_parts.append(data)
        for child in part.get("parts", []):
            _walk(child)

    _walk(payload)
    if html_parts:
        return html_parts[0], True
    if plain_parts:
        return plain_parts[0], False
    return "", False


def _mime_types(payload: dict) -> list[str]:
    types: list[str] = []
    stack = [payload]
    while stack:
        part = stack.pop()
        mime = part.get("mimeType")
        if mime:
            types.append(mime)
        stack.extend(part.get("parts", []))
    return types


def _headers(payload: dict) -> dict[str, str]:
    return {h.get("name", "").lower(): h.get("value", "") for h in payload.get("headers", [])}


def _allowed_senders() -> list[str]:
    senders = [s.strip().lower() for s in settings.GMAIL_ALLOWED_SENDER.split(",") if s.strip()]
    return senders or ["txn-alert@nabilbank.com"]


def _build_sender_query(senders: list[str]) -> str:
    if len(senders) == 1:
        return f"from:{senders[0]}"
    return "(" + " OR ".join(f"from:{s}" for s in senders) + ")"


def _account_for_alert(db: Session, account_number: str | None) -> Account:
    accounts = db.query(Account).filter(Account.institution == "NABIL", Account.is_active == True).all()
    if not accounts:
        raise ValueError("No active NABIL account exists")
    logger.info(
        "Mapping NABIL account: alert=%s candidates=%s",
        _masked_account_for_log(account_number),
        [_masked_account_for_log(account.account_number) for account in accounts],
    )
    if account_number:
        normalized_alert = _normalize_account_number(account_number)
        if not normalized_alert:
            raise ValueError("NABIL alert account number is invalid")

        full_accounts = {
            account: _normalize_account_number(account.account_number)
            for account in accounts
            if account.account_number
        }
        logger.info(
            "NABIL normalized candidates=%s",
            [_masked_account_for_log(value) for value in full_accounts.values()],
        )
        normalized_counts = Counter(full_accounts.values())
        duplicate_records = [value for value, count in normalized_counts.items() if value and count > 1]
        if duplicate_records:
            logger.warning(
                "Duplicate active NABIL account records represent the same normalized account: %s",
                [_masked_account_for_log(value) for value in duplicate_records],
            )
        if not _contains_mask(normalized_alert):
            exact_matches = [
                account for account, normalized in full_accounts.items() if normalized == normalized_alert
            ]
            logger.info("NABIL exact matching candidates=%d", len(exact_matches))
            if len(exact_matches) == 1:
                return exact_matches[0]
            if len(exact_matches) > 1:
                raise ValueError("NABIL account mapping is ambiguous")

        pattern = _masked_account_pattern(normalized_alert)
        masked_matches = [
            account
            for account, normalized in full_accounts.items()
            if pattern.fullmatch(normalized)
        ]
        logger.info("NABIL prefix/suffix mask matching candidates=%d", len(masked_matches))
        if len(masked_matches) == 1:
            return masked_matches[0]
        if len(masked_matches) > 1:
            raise ValueError("NABIL account mapping is ambiguous")
        raise ValueError("NABIL alert account does not match an existing account")
    if len(accounts) != 1:
        raise ValueError("NABIL account mapping is ambiguous")
    return accounts[0]


def _masked_account_for_log(value: str | None) -> str:
    normalized = _normalize_account_number(value)
    if not normalized:
        return "<none>"
    if len(normalized) <= 6:
        return "*" * len(normalized)
    return f"{normalized[:3]}{'*' * max(len(normalized) - 6, 1)}{normalized[-3:]}"


def reset_gmail_transactions(db: Session, connection: GmailConnection) -> dict:
    """Remove Gmail-owned rows and processing records, preserving the OAuth connection."""
    gmail_message_query = db.query(GmailMessage).filter(GmailMessage.connection_id == connection.id)
    message_records_reset = gmail_message_query.count()
    gmail_message_query.delete(synchronize_session=False)
    transactions_deleted = db.query(Transaction).filter(
        Transaction.source == StatementSource.GMAIL_TRANSACTION_ALERT,
    ).delete(synchronize_session=False)
    db.commit()
    logger.info(
        "Reset Gmail data for connection %s: transactions_deleted=%d message_records_reset=%d",
        connection.id,
        transactions_deleted,
        message_records_reset,
    )
    return {
        "gmail_transactions_deleted": transactions_deleted,
        "gmail_message_records_reset": message_records_reset,
    }


def _normalize_account_number(value: str | None) -> str:
    """Remove display formatting while retaining generic account mask characters."""
    return re.sub(r"[^0-9#*xX]", "", value or "").lower().replace("x", "#")


def _contains_mask(value: str) -> bool:
    return "#" in value or "*" in value


def _masked_account_pattern(value: str) -> re.Pattern[str]:
    parts: list[str] = []
    index = 0
    while index < len(value):
        if value[index] in "#*":
            end = index
            while end < len(value) and value[end] in "#*":
                end += 1
            parts.append(rf"\d{{{end - index}}}")
            index = end
        elif value[index].isdigit():
            parts.append(value[index])
            index += 1
        else:
            raise ValueError("NABIL alert account number is invalid")
    return re.compile("".join(parts))


def sync_nabil_alerts(
    db: Session,
    connection: GmailConnection,
    *,
    backfill: bool = False,
    page_token: str | None = None,
    batch_size: int | None = None,
) -> dict:
    service = gmail_service(connection)
    allowed_senders = _allowed_senders()
    query = _build_sender_query(allowed_senders)
    batch_size = max(1, min(batch_size or settings.GMAIL_SYNC_BATCH_SIZE, 50))
    logger.info("Searching Gmail for Nabil alerts with sender filter %s", allowed_senders)

    result = {
        "total_records_processed": 0,
        "emails_found": 0,
        "emails_already_processed": 0,
        "emails_fetched": 0,
        "emails_parsed": 0,
        "transactions_imported": 0,
        "matched_existing_transactions": 0,
        "reconciled_rows": 0,
        "updated_transactions": 0,
        "transaction_duplicates": 0,
        "ambiguous": 0,
        "ambiguous_records": [],
        "failed": 0,
        "quota_deferred": 0,
        "failure_reasons": [],
        "bodies_read": 0,
        "parsed": 0,
        "imported": 0,
        "duplicates": 0,
        "new_transactions": 0,
        "duplicates_skipped": 0,
        "failures": [],
        "next_page_token": None,
    }

    listed: list[dict] = []
    current_token = page_token
    manual_single_page = page_token is not None
    next_page_token: str | None = None
    parser = NabilEmailParser()
    stmt: StatementImport | None = None
    claimed_ids: set[uuid.UUID] = set()
    quota_stopped = False

    # Collect pages of message IDs while respecting quota and incremental stop criteria
    max_pages = 1 if manual_single_page else MAX_SYNC_PAGES
    pages_fetched = 0

    while pages_fetched < max_pages:
        try:
            page = _execute_gmail_request(
                lambda tok=current_token: service.users().messages().list(
                    userId="me",
                    q=query,
                    maxResults=batch_size,
                    **({"pageToken": tok} if tok else {}),
                ),
                "message list",
            )
        except QuotaDeferred:
            result["quota_deferred"] += 1
            next_page_token = current_token
            quota_stopped = True
            logger.warning("Gmail quota exhausted while listing messages; deferring sync")
            break

        pages_fetched += 1
        page_messages = page.get("messages", [])
        listed.extend(page_messages)
        next_page_token = page.get("nextPageToken")

        if not next_page_token or manual_single_page:
            break

        # In incremental mode (already synced before, not explicit backfill), stop paginating
        # once an entire page is already processed and needs no retry.
        if not backfill and connection.last_successful_sync_at is not None and page_messages:
            page_ids = [m.get("id", "") for m in page_messages]
            processed_ids = {
                row[0]
                for row in db.query(GmailMessage.gmail_message_id)
                .filter(
                    GmailMessage.connection_id == connection.id,
                    GmailMessage.gmail_message_id.in_(page_ids),
                    GmailMessage.status.in_(
                        ("IMPORTED", "DUPLICATE", "MATCHED_EXISTING_TRANSACTION")
                    ),
                )
                .all()
            }
            if len(processed_ids) == len(page_ids):
                next_page_token = None
                break

        current_token = next_page_token

    if not backfill and not manual_single_page and not quota_stopped:
        # Normal full-sync completed without hitting page cap or quota
        if pages_fetched < max_pages:
            next_page_token = None

    result["emails_found"] = len(listed)
    result["total_records_processed"] = len(listed)
    logger.info("Gmail search found %d messages across %d page(s)", len(listed), pages_fetched)

    for message_index, listed_message in enumerate(listed):
        message_id = listed_message.get("id", "")
        existing_message = (
            db.query(GmailMessage)
            .filter(
                GmailMessage.connection_id == connection.id,
                GmailMessage.gmail_message_id == message_id,
            )
            .first()
        )
        if existing_message and existing_message.status in {
            "IMPORTED",
            "DUPLICATE",
            "MATCHED_EXISTING_TRANSACTION",
        }:
            result["emails_already_processed"] += 1
            logger.info(
                "Gmail message %s already processed with status=%s",
                message_id,
                existing_message.status,
            )
            continue

        try:
            message = _execute_gmail_request(
                lambda mid=message_id: service.users().messages().get(
                    userId="me", id=mid, format="full"
                ),
                "message body",
            )
        except QuotaDeferred:
            result["quota_deferred"] += len(listed) - message_index
            quota_stopped = True
            logger.warning("Gmail quota exhausted while fetching message bodies; deferring remaining batch")
            break
        except Exception as exc:
            record = existing_message or GmailMessage(
                connection_id=connection.id,
                gmail_message_id=message_id,
                sender=allowed_senders[0],
                status="FAILED",
            )
            record.status = "FAILED"
            record.failure_reason = str(exc)[:500]
            db.add(record)
            result["failed"] += 1
            err_entry = {"message_id": message_id, "reason": record.failure_reason}
            result["failures"].append(err_entry)
            result["failure_reasons"].append(err_entry)
            db.commit()
            logger.warning("Failed to fetch Gmail message %s: %s", message_id, type(exc).__name__)
            continue

        result["emails_fetched"] += 1
        record = existing_message or GmailMessage(
            connection_id=connection.id,
            gmail_message_id=message_id,
            sender=allowed_senders[0],
            status="PROCESSING",
        )
        record.status = "PROCESSING"
        record.failure_reason = None
        db.add(record)

        try:
            payload = message.get("payload", {})
            headers = _headers(payload)
            sender = parseaddr(headers.get("from", ""))[1].lower()
            if sender not in allowed_senders:
                raise ValueError("Unsupported sender")
            record.sender = sender

            body, is_html = _body(payload)
            mime_types = _mime_types(payload)
            logger.info(
                "Gmail message %s: sender=%s mime_types=%s html_body=%s plain_body=%s",
                message_id,
                sender,
                mime_types,
                "text/html" in mime_types,
                "text/plain" in mime_types,
            )
            if not body:
                raise ValueError("No HTML/text body")
            result["bodies_read"] += 1

            received_at = datetime.fromtimestamp(
                int(message.get("internalDate", "0")) / 1000, tz=timezone.utc
            )
            alert = parser.parse(body, sender=sender, received_at=received_at, is_html=is_html)
            result["parsed"] += 1
            result["emails_parsed"] += 1
            logger.info(
                "Parsed Gmail message %s: date=%s type=%s amount=%s balance=%s remarks_found=%s",
                message_id,
                alert.transaction_timestamp.isoformat(),
                "Credit" if alert.is_credit else "Debit",
                alert.amount,
                alert.balance_after,
                bool(alert.remarks),
            )

            account = _account_for_alert(db, alert.account_number)
            logger.info("Mapped Gmail message %s to NABIL account %s", message_id, account.id)

            if stmt is None:
                stmt = StatementImport(
                    source=StatementSource.GMAIL_TRANSACTION_ALERT,
                    account_id=account.id,
                    filename=f"gmail-sync-{datetime.now(timezone.utc).isoformat()}",
                    file_hash=hashlib.sha256("|".join(m["id"] for m in listed).encode()).hexdigest(),
                    status=ImportStatus.PARSING,
                    reconciliation_status=ReconciliationStatus.NOT_AVAILABLE,
                )
                db.add(stmt)
                db.flush()

            parsed = ParsedTransaction(
                source="GMAIL_TRANSACTION_ALERT",
                transaction_date=alert.transaction_timestamp.date(),
                transaction_timestamp=alert.transaction_timestamp,
                description_raw=alert.remarks or "Nabil transaction alert",
                debit_amount=None if alert.is_credit else alert.amount,
                credit_amount=alert.amount if alert.is_credit else None,
                amount=alert.amount if alert.is_credit else -alert.amount,
                balance_after=alert.balance_after,
                source_reference=message_id,
                source_row_number=None,
                currency=account.currency,
                raw_payload={
                    "gmail_message_id": message_id,
                    "sender": sender,
                    "received_at": received_at.isoformat(),
                    "remarks": alert.remarks,
                },
            )
            txn_hash = compute_transaction_hash(parsed, str(account.id))

            existing = (
                db.query(Transaction)
                .filter(
                    Transaction.account_id == account.id,
                    Transaction.transaction_hash == txn_hash,
                )
                .first()
            )
            if existing:
                record.status = "DUPLICATE"
                record.transaction_id = existing.id
                result["transaction_duplicates"] += 1
                result["duplicates"] += 1
                result["duplicates_skipped"] += 1
                logger.info("Skipped duplicate Gmail transaction for message %s", message_id)
            else:
                match_res = find_cross_source_match(
                    db,
                    parsed,
                    account.id,
                    currency=account.currency,
                    excluded_ids=claimed_ids,
                )
                if match_res.transaction is not None:
                    matched = match_res.transaction
                    claimed_ids.add(matched.id)
                    was_updated = apply_cross_source_reconciliation(
                        db,
                        matched,
                        parsed,
                        incoming_hash=txn_hash,
                        incoming_import_id=stmt.id,
                        match_reason=match_res.reason or "matched",
                    )
                    record.transaction_id = matched.id
                    record.status = "MATCHED_EXISTING_TRANSACTION"
                    result["matched_existing_transactions"] += 1
                    result["reconciled_rows"] += 1
                    if was_updated:
                        result["updated_transactions"] += 1
                    logger.info(
                        "Matched Gmail message %s to existing transaction %s (%s)",
                        message_id,
                        matched.id,
                        match_res.reason,
                    )
                elif match_res.is_ambiguous:
                    record.status = "AMBIGUOUS"
                    record.failure_reason = match_res.reason
                    result["ambiguous"] += 1
                    result["ambiguous_records"].append(
                        {
                            "message_id": message_id,
                            "transaction_date": parsed.transaction_date.isoformat(),
                            "amount": str(parsed.amount),
                            "balance_after": str(parsed.balance_after) if parsed.balance_after is not None else None,
                            "reason": match_res.reason,
                        }
                    )
                    logger.warning(
                        "Ambiguous cross-source match for Gmail message %s: %s",
                        message_id,
                        match_res.reason,
                    )
                else:
                    txn = Transaction(
                        source=StatementSource.GMAIL_TRANSACTION_ALERT,
                        account_id=account.id,
                        statement_import_id=stmt.id,
                        transaction_date=parsed.transaction_date,
                        transaction_timestamp=parsed.transaction_timestamp,
                        description_raw=parsed.description_raw,
                        amount=parsed.amount,
                        debit_amount=parsed.debit_amount,
                        credit_amount=parsed.credit_amount,
                        currency=account.currency,
                        balance_after=parsed.balance_after,
                        source_reference=message_id,
                        transaction_hash=txn_hash,
                        raw_payload=parsed.raw_payload,
                        source_provenance={
                            "sources": [StatementSource.GMAIL_TRANSACTION_ALERT.value],
                            "statement_import_ids": [str(stmt.id)],
                            "transaction_hashes": [txn_hash],
                            "gmail_message_ids": [message_id],
                        },
                    )
                    try:
                        with db.begin_nested():
                            db.add(txn)
                            db.flush()
                        record.transaction_id = txn.id
                        record.status = "IMPORTED"
                        result["new_transactions"] += 1
                        result["imported"] += 1
                        result["transactions_imported"] += 1
                        stmt.rows_inserted = (stmt.rows_inserted or 0) + 1
                        logger.info("Imported transaction from Gmail message %s", message_id)
                    except IntegrityError:
                        # Concurrent insert created the same transaction hash
                        concurrent = (
                            db.query(Transaction)
                            .filter(
                                Transaction.account_id == account.id,
                                Transaction.transaction_hash == txn_hash,
                            )
                            .first()
                        )
                        record.status = "DUPLICATE"
                        if concurrent:
                            record.transaction_id = concurrent.id
                        result["transaction_duplicates"] += 1
                        result["duplicates"] += 1
                        result["duplicates_skipped"] += 1
            db.flush()
        except Exception as exc:
            record.status = "FAILED"
            record.failure_reason = str(exc)[:500]
            result["failed"] += 1
            err_entry = {"message_id": message_id, "reason": record.failure_reason}
            result["failures"].append(err_entry)
            result["failure_reasons"].append(err_entry)
            logger.warning("Failed to process Gmail message %s: %s", message_id, record.failure_reason)
        db.commit()

    # Ensure even completely failed/ambiguous batches create an audit import record when a NABIL account exists
    if stmt is None and (result["failed"] > 0 or result["ambiguous"] > 0):
        default_account = (
            db.query(Account)
            .filter(Account.institution == "NABIL", Account.is_active == True)
            .first()
        )
        if default_account is not None:
            stmt = StatementImport(
                source=StatementSource.GMAIL_TRANSACTION_ALERT,
                account_id=default_account.id,
                filename=f"gmail-sync-{datetime.now(timezone.utc).isoformat()}",
                file_hash=hashlib.sha256("|".join(m["id"] for m in listed).encode()).hexdigest(),
                status=ImportStatus.NEEDS_REVIEW,
                reconciliation_status=ReconciliationStatus.NOT_AVAILABLE,
            )
            db.add(stmt)
            db.flush()

    if stmt:
        stmt.rows_read = len(listed)
        stmt.rows_parsed = result["emails_parsed"]
        stmt.reconciled_rows = result["reconciled_rows"]
        stmt.updated_rows = result["updated_transactions"]
        stmt.duplicate_rows = result["transaction_duplicates"]
        stmt.invalid_rows = result["failed"]
        stmt.ambiguous_rows = result["ambiguous"]
        row_errors: dict = {}
        if result["failures"]:
            row_errors["failures"] = result["failures"]
        if result["ambiguous_records"]:
            row_errors["ambiguous_records"] = result["ambiguous_records"]
        if row_errors:
            stmt.row_errors = row_errors

        has_issues = bool(result["failed"] or result["ambiguous"])
        stmt.status = ImportStatus.NEEDS_REVIEW if has_issues else ImportStatus.IMPORTED
        if has_issues:
            parts = []
            if result["failed"]:
                parts.append(f"{result['failed']} Gmail alert(s) failed")
            if result["ambiguous"]:
                parts.append(f"{result['ambiguous']} Gmail alert(s) ambiguous")
            stmt.error_message = "; ".join(parts)

        stmt.completed_at = datetime.now(timezone.utc)
        db.commit()

        if result["transactions_imported"] or result["reconciled_rows"]:
            from app.services.classification import classify_import_transactions
            from app.services.internal_transfer import match_internal_transfers

            classify_import_transactions(db, stmt.id)
            match_internal_transfers(db)

    if not result["quota_deferred"]:
        connection.last_successful_sync_at = datetime.now(timezone.utc)
    db.commit()
    result["next_page_token"] = next_page_token
    logger.info(
        "Gmail sync complete: found=%d bodies=%d parsed=%d imported=%d reconciled=%d duplicates=%d ambiguous=%d failed=%d",
        result["emails_found"],
        result["bodies_read"],
        result["emails_parsed"],
        result["transactions_imported"],
        result["reconciled_rows"],
        result["transaction_duplicates"],
        result["ambiguous"],
        result["failed"],
    )
    return result
