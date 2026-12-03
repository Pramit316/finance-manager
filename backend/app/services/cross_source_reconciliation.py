"""Shared cross-source transaction reconciliation service.

Ensures one real financial transaction corresponds to one canonical Transaction
record regardless of whether Gmail alerts or bank statements are ingested first.

Matching priority (strictly scoped to same account_id and currency, 1-to-1):
1. Reliable bank/payment reference + signed amount + date within +-3 days.
2. Exact transaction_date + signed amount + running balance_after.
3. Near transaction_date (+-1 day) + signed amount + running balance_after.
4. Composite fallback (only when balance_after is missing on at least one side):
   date (+-1 day) + signed amount + corroborating reference or description
   similarity. Uncorroborated or multi-candidate matches are flagged as ambiguous.

Source priority:
- Confirmed bank statement records are authoritative for amount, direction,
  posted date, running balance, description, and bank reference.
- Useful Gmail metadata (exact transaction_timestamp, remarks, message ID)
  and all user-defined categories, tags, notes, and manual overrides are
  preserved.
- Source provenance is recorded on the canonical transaction so both sources
  remain traceable without double-counting.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models.gmail import GmailMessage
from app.models.statement_import import StatementSource
from app.models.transaction import Transaction
from app.parsers.base import ParsedTransaction

logger = logging.getLogger(__name__)

AUTHORITATIVE_STATEMENT_SOURCES = {
    StatementSource.NABIL,
    StatementSource.ESEWA,
    StatementSource.STANDARD_CHARTERED,
}
SECONDARY_ALERT_SOURCES = {StatementSource.GMAIL_TRANSACTION_ALERT}

_REF_PATTERNS = (
    re.compile(r"\b(NQR-\d+)\b", re.IGNORECASE),
    re.compile(r"\bFPQR[,:\s]+([A-Za-z0-9]+)", re.IGNORECASE),
    re.compile(r"\b(PUR/\d+)\b", re.IGNORECASE),
    re.compile(r"\bFON:IBFT:(\d+)", re.IGNORECASE),
    re.compile(r"\beSewa\s+Load\s+\d+[,:\s]+(\d{6,})", re.IGNORECASE),
    re.compile(r"\b[A-Z]{6,}[;:](\d{6,})\b"),
)


@dataclass
class CrossSourceMatchResult:
    transaction: Optional[Transaction]
    reason: Optional[str]
    confidence: Optional[str]
    is_ambiguous: bool = False


def normalize_description(text: str | None) -> str:
    return " ".join((text or "").strip().lower().split())


def description_tokens(text: str | None) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    return {tok for tok in cleaned.split() if len(tok) >= 2}


def extract_payment_references(
    description: str | None,
    explicit_reference: str | None = None,
    source: str | None = None,
) -> set[str]:
    """Extract normalized bank/payment reference tokens without treating Gmail message IDs as bank refs."""
    refs: set[str] = set()
    if explicit_reference and source != StatementSource.GMAIL_TRANSACTION_ALERT.value:
        norm = explicit_reference.strip().upper()
        if norm:
            refs.add(norm)
    text = description or ""
    for pattern in _REF_PATTERNS:
        for match in pattern.findall(text):
            token = match.strip().upper()
            if token:
                refs.add(token)
    return refs


def _description_similarity(a: str | None, b: str | None) -> float:
    na = normalize_description(a)
    nb = normalize_description(b)
    if not na or not nb:
        return 0.0
    if na == nb or na in nb or nb in na:
        return 1.0
    ta = description_tokens(na)
    tb = description_tokens(nb)
    if not ta or not tb:
        return 0.0
    union = ta | tb
    if not union:
        return 0.0
    return len(ta & tb) / len(union)


def _to_source_enum(source: str | StatementSource) -> StatementSource:
    return source if isinstance(source, StatementSource) else StatementSource(source)


def find_cross_source_match(
    db: Session,
    txn: ParsedTransaction,
    account_id: uuid.UUID | str,
    *,
    currency: Optional[str] = None,
    excluded_ids: Optional[set[uuid.UUID]] = None,
    allow_nearby_fallback: bool = True,
) -> CrossSourceMatchResult:
    """Find a unique 1-to-1 cross-source match for an incoming ParsedTransaction."""
    normalized_account_id = (
        account_id if isinstance(account_id, uuid.UUID) else uuid.UUID(str(account_id))
    )
    incoming_source = _to_source_enum(txn.source)
    target_currency = currency or txn.currency

    query = db.query(Transaction).filter(
        Transaction.account_id == normalized_account_id,
        Transaction.source != StatementSource.MANUAL,
        Transaction.source != incoming_source,
        Transaction.amount == txn.amount,
    )
    if target_currency:
        query = query.filter(Transaction.currency == target_currency)
    if excluded_ids:
        query = query.filter(Transaction.id.notin_(excluded_ids))

    # Narrow date window in SQL (+-3 days covers ref matches; +-1 day used for balance/composite)
    min_date = txn.transaction_date - timedelta(days=3)
    max_date = txn.transaction_date + timedelta(days=3)
    candidates = query.filter(
        Transaction.transaction_date >= min_date,
        Transaction.transaction_date <= max_date,
    ).all()

    if not candidates:
        return CrossSourceMatchResult(None, None, None, False)

    # ── Tier 1: Reliable bank/payment reference match ─────────────────────────
    incoming_refs = extract_payment_references(
        txn.description_raw, txn.source_reference, incoming_source.value
    )
    if incoming_refs:
        ref_matches: list[Transaction] = []
        for cand in candidates:
            cand_refs = extract_payment_references(
                cand.description_raw,
                cand.source_reference,
                cand.source.value if hasattr(cand.source, "value") else str(cand.source),
            )
            if not (incoming_refs & cand_refs):
                continue
            # If both carry running balances and they differ, only reject if another candidate matches balance
            if (
                txn.balance_after is not None
                and cand.balance_after is not None
                and cand.balance_after != txn.balance_after
            ):
                continue
            ref_matches.append(cand)

        if len(ref_matches) == 1:
            return CrossSourceMatchResult(
                ref_matches[0], "bank_reference_match", "strong", False
            )
        if len(ref_matches) > 1:
            # Disambiguate by exact date + balance if available
            exact_ref = [
                c for c in ref_matches
                if c.transaction_date == txn.transaction_date
                and (txn.balance_after is None or c.balance_after == txn.balance_after)
            ]
            if len(exact_ref) == 1:
                return CrossSourceMatchResult(
                    exact_ref[0], "bank_reference_exact_date_match", "strong", False
                )
            return CrossSourceMatchResult(
                None, "ambiguous_bank_reference_match", "ambiguous", True
            )

    # ── Tier 2: Exact date + signed amount + running balance ──────────────────
    if txn.balance_after is not None:
        exact_balance_matches = [
            c for c in candidates
            if c.transaction_date == txn.transaction_date
            and c.balance_after == txn.balance_after
        ]
        if len(exact_balance_matches) == 1:
            return CrossSourceMatchResult(
                exact_balance_matches[0],
                "same_account_date_amount_balance",
                "strong",
                False,
            )
        if len(exact_balance_matches) > 1:
            return CrossSourceMatchResult(
                None,
                "ambiguous_same_date_amount_balance",
                "ambiguous",
                True,
            )

        # ── Tier 3: Near date (+-1 day) + signed amount + running balance ─────
        if allow_nearby_fallback:
            nearby_balance_matches = [
                c for c in candidates
                if abs((c.transaction_date - txn.transaction_date).days) <= 1
                and c.balance_after == txn.balance_after
            ]
            if len(nearby_balance_matches) == 1:
                return CrossSourceMatchResult(
                    nearby_balance_matches[0],
                    "same_account_amount_balance_within_one_day",
                    "cautious",
                    False,
                )
            if len(nearby_balance_matches) > 1:
                return CrossSourceMatchResult(
                    None,
                    "ambiguous_nearby_amount_balance",
                    "ambiguous",
                    True,
                )

    # ── Tier 4: Composite fallback when balance_after is missing on at least one side ──
    if allow_nearby_fallback:
        missing_balance_candidates = [
            c for c in candidates
            if abs((c.transaction_date - txn.transaction_date).days) <= 1
            and (txn.balance_after is None or c.balance_after is None)
        ]
        if missing_balance_candidates:
            corroborated = [
                c for c in missing_balance_candidates
                if _description_similarity(c.description_raw, txn.description_raw) >= 0.6
            ]
            if len(corroborated) == 1 and len(missing_balance_candidates) == 1:
                return CrossSourceMatchResult(
                    corroborated[0],
                    "composite_date_amount_description_without_balance",
                    "cautious",
                    False,
                )
            # Never auto-merge solely on date + amount when balance is missing and
            # either multiple candidates exist or descriptions don't corroborate.
            return CrossSourceMatchResult(
                None,
                "ambiguous_missing_balance_match",
                "ambiguous",
                True,
            )

    return CrossSourceMatchResult(None, None, None, False)


def _merge_provenance(
    existing: Transaction,
    *,
    incoming_source: str,
    incoming_import_id: Optional[uuid.UUID],
    incoming_hash: Optional[str],
    incoming_reference: Optional[str],
    incoming_description: Optional[str],
    match_reason: str,
) -> dict:
    prov = dict(existing.source_provenance or {})
    sources = list(prov.get("sources") or [])
    existing_source_val = (
        existing.source.value if hasattr(existing.source, "value") else str(existing.source)
    )
    for src in (existing_source_val, incoming_source):
        if src and src not in sources:
            sources.append(src)
    prov["sources"] = sources

    import_ids = list(prov.get("statement_import_ids") or [])
    if existing.statement_import_id and str(existing.statement_import_id) not in import_ids:
        import_ids.append(str(existing.statement_import_id))
    if incoming_import_id and str(incoming_import_id) not in import_ids:
        import_ids.append(str(incoming_import_id))
    prov["statement_import_ids"] = import_ids

    hashes = list(prov.get("transaction_hashes") or [])
    if existing.transaction_hash and existing.transaction_hash not in hashes:
        hashes.append(existing.transaction_hash)
    if incoming_hash and incoming_hash not in hashes:
        hashes.append(incoming_hash)
    prov["transaction_hashes"] = hashes

    if incoming_source == StatementSource.GMAIL_TRANSACTION_ALERT.value or existing_source_val == StatementSource.GMAIL_TRANSACTION_ALERT.value:
        gmail_ids = list(prov.get("gmail_message_ids") or [])
        if existing_source_val == StatementSource.GMAIL_TRANSACTION_ALERT.value and existing.source_reference:
            if existing.source_reference not in gmail_ids:
                gmail_ids.append(existing.source_reference)
            if not prov.get("gmail_remarks") and existing.description_raw:
                prov["gmail_remarks"] = existing.description_raw
        if incoming_source == StatementSource.GMAIL_TRANSACTION_ALERT.value and incoming_reference:
            if incoming_reference not in gmail_ids:
                gmail_ids.append(incoming_reference)
            if incoming_description:
                prov["gmail_remarks"] = incoming_description
        if gmail_ids:
            prov["gmail_message_ids"] = gmail_ids

    events = list(prov.get("reconciliation_events") or [])
    events.append(
        {
            "incoming_source": incoming_source,
            "match_reason": match_reason,
            "reconciled_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    prov["reconciliation_events"] = events
    return prov


def apply_cross_source_reconciliation(
    db: Session,
    existing: Transaction,
    incoming: ParsedTransaction,
    *,
    incoming_hash: str,
    incoming_import_id: Optional[uuid.UUID],
    match_reason: str,
) -> bool:
    """Reconcile an incoming parsed transaction into an existing canonical transaction.

    Returns True if the existing transaction record was updated/enriched.
    """
    incoming_source = _to_source_enum(incoming.source)
    existing_source = _to_source_enum(existing.source)
    updated = False

    # Always record provenance linking both sources without duplicating the transaction
    existing.source_provenance = _merge_provenance(
        existing,
        incoming_source=incoming_source.value,
        incoming_import_id=incoming_import_id,
        incoming_hash=incoming_hash,
        incoming_reference=incoming.source_reference,
        incoming_description=incoming.description_raw,
        match_reason=match_reason,
    )

    # Case 1: Authoritative bank statement reconciling an existing Gmail alert transaction
    if incoming_source in AUTHORITATIVE_STATEMENT_SOURCES and existing_source in SECONDARY_ALERT_SOURCES:
        existing_raw = dict(existing.raw_payload or {})
        gmail_snapshot = existing_raw.get("gmail_alert") or {
            k: v for k, v in existing_raw.items() if k != "statement"
        }
        new_raw = dict(incoming.raw_payload or {})
        if gmail_snapshot:
            new_raw["gmail_alert"] = gmail_snapshot
        # Preserve any user-attached notes/tags in raw_payload
        for user_key in ("notes", "tags"):
            if user_key in existing_raw and user_key not in new_raw:
                new_raw[user_key] = existing_raw[user_key]

        existing.source = incoming_source
        existing.statement_import_id = incoming_import_id
        existing.transaction_date = incoming.transaction_date
        # Preserve Gmail's finer-grained timestamp when statement only carries date
        if incoming.transaction_timestamp is not None:
            existing.transaction_timestamp = incoming.transaction_timestamp
        existing.description_raw = incoming.description_raw
        existing.amount = incoming.amount
        existing.debit_amount = incoming.debit_amount
        existing.credit_amount = incoming.credit_amount
        if incoming.balance_after is not None:
            existing.balance_after = incoming.balance_after
        if incoming.source_reference:
            existing.source_reference = incoming.source_reference
        existing.source_row_number = incoming.source_row_number
        existing.transaction_hash = incoming_hash
        existing.raw_payload = new_raw

        # Keep GmailMessage ledger rows pointing to this canonical transaction
        linked_messages = (
            db.query(GmailMessage)
            .filter(GmailMessage.transaction_id == existing.id)
            .all()
        )
        for msg in linked_messages:
            if msg.status == "IMPORTED":
                msg.status = "MATCHED_EXISTING_TRANSACTION"

        # Note: USER and MATCHING classifications are strictly preserved untouched.
        existing.updated_at = datetime.now(timezone.utc)
        updated = True

    # Case 2: Gmail alert matching an existing authoritative bank statement transaction
    elif incoming_source in SECONDARY_ALERT_SOURCES and existing_source in AUTHORITATIVE_STATEMENT_SOURCES:
        if existing.transaction_timestamp is None and incoming.transaction_timestamp is not None:
            existing.transaction_timestamp = incoming.transaction_timestamp
            updated = True
        existing_raw = dict(existing.raw_payload or {})
        if incoming.raw_payload and "gmail_alert" not in existing_raw:
            existing_raw["gmail_alert"] = incoming.raw_payload
            existing.raw_payload = existing_raw
            updated = True
        if updated:
            existing.updated_at = datetime.now(timezone.utc)

    # Case 3: Cross-source between two non-Gmail sources (if ever applicable)
    else:
        if existing.transaction_timestamp is None and incoming.transaction_timestamp is not None:
            existing.transaction_timestamp = incoming.transaction_timestamp
            updated = True
        if updated:
            existing.updated_at = datetime.now(timezone.utc)

    db.flush()
    return updated
