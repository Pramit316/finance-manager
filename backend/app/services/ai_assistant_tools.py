"""Controlled, deterministic backend tools exposed to the FinTrack AI Assistant.

Every tool runs strictly inside Python/SQLAlchemy on behalf of the verified
authenticated user (`actor_user_id`), never accepts raw SQL/Python/shell, never
trusts model-supplied user IDs, and ensures all writes go through deterministic
preview -> explicit confirmation -> revalidation -> atomic AuditRevision execution.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.assistant import AssistantPendingAction
from app.models.audit import AuditFinding, AuditRevision
from app.models.gmail import GmailConnection, GmailMessage
from app.models.statement_import import ReconciliationStatus, StatementImport, StatementSource
from app.models.transaction import Transaction, TransactionKind
from app.services import analytics, audit_service, classification
from app.services.deduplication import compute_transaction_hash
from app.services.filter_service import apply_transaction_filters


ALLOWED_TOOL_NAMES: tuple[str, ...] = (
    "search_transactions",
    "get_uncategorised_transactions",
    "get_unknown_transactions",
    "find_duplicate_transactions",
    "run_transaction_audit",
    "calculate_income",
    "calculate_expenses",
    "calculate_account_balance",
    "get_category_summary",
    "preview_delete_transactions",
    "preview_update_category",
    "preview_update_transaction",
    "preview_merge_duplicates",
    "preview_reconciliation",
    "preview_undo_last_correction",
)

READ_ONLY_TOOLS: set[str] = {
    "search_transactions",
    "get_uncategorised_transactions",
    "get_unknown_transactions",
    "find_duplicate_transactions",
    "run_transaction_audit",
    "calculate_income",
    "calculate_expenses",
    "calculate_account_balance",
    "get_category_summary",
}

WRITE_PREVIEW_TOOLS: set[str] = {
    "preview_delete_transactions",
    "preview_update_category",
    "preview_update_transaction",
    "preview_merge_duplicates",
    "preview_reconciliation",
    "preview_undo_last_correction",
}

_CATEGORY_CANONICAL = {c.lower(): c for c in classification.CATEGORIES}
_CATEGORY_ALIASES = {
    "grocery": "Groceries",
    "groceries": "Groceries",
    "food": "Food & Dining",
    "dining": "Food & Dining",
    "restaurant": "Food & Dining",
    "fuel": "Petrol / Gas",
    "petrol": "Petrol / Gas",
    "gas": "Petrol / Gas",
    "utilities": "Bills & Utilities",
    "bills": "Bills & Utilities",
    "medical": "Health",
    "healthcare": "Health",
    "transfer": "Transfers",
    "fee": "Fees & Charges",
    "fees": "Fees & Charges",
}


def normalize_category_name(raw: str | None) -> str | None:
    if not raw or not str(raw).strip():
        return None
    cleaned = str(raw).strip()
    low = cleaned.lower()
    if low in _CATEGORY_CANONICAL:
        return _CATEGORY_CANONICAL[low]
    if low in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[low]
    return cleaned.title() if cleaned.islower() else cleaned


def _parse_date(val: Any) -> Optional[date]:
    if val is None or val == "":
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    try:
        return date.fromisoformat(str(val).strip()[:10])
    except ValueError:
        return None


def _parse_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _resolve_date_period(
    period: Optional[str], date_from: Any, date_to: Any
) -> tuple[Optional[date], Optional[date], str]:
    df = _parse_date(date_from)
    dt = _parse_date(date_to)
    if df or dt:
        label = f"{df.isoformat() if df else 'beginning'} to {dt.isoformat() if dt else 'today'}"
        return df, dt, label

    today = date.today()
    p = (period or "").strip().lower().replace(" ", "_")
    if p in ("this_month", "current_month", "month"):
        start = today.replace(day=1)
        return start, today, today.strftime("%B %Y")
    if p in ("last_month", "previous_month"):
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        start_prev = last_prev.replace(day=1)
        return start_prev, last_prev, last_prev.strftime("%B %Y")
    if p in ("this_year", "current_year", "year"):
        start = today.replace(month=1, day=1)
        return start, today, str(today.year)
    if p in ("last_30_days", "30_days"):
        return today - timedelta(days=30), today, "Last 30 days"
    if p in ("last_7_days", "7_days", "this_week"):
        return today - timedelta(days=7), today, "Last 7 days"
    return None, None, "All time"


def _resolve_account_ids(
    db: Session,
    *,
    account_id: Any = None,
    account_name: Optional[str] = None,
) -> Optional[list[uuid.UUID]]:
    if account_id:
        try:
            return [uuid.UUID(str(account_id))]
        except ValueError:
            pass
    if account_name and account_name.strip():
        needle = f"%{account_name.strip()}%"
        matches = (
            db.query(Account)
            .filter(
                Account.is_active == True,
                or_(Account.name.ilike(needle), Account.institution.ilike(needle)),
            )
            .all()
        )
        return [m.id for m in matches] if matches else []
    return None


def _account_map(db: Session) -> dict[uuid.UUID, Account]:
    return {a.id: a for a in db.query(Account).all()}


def _summarize_list(
    db: Session, txns: list[Transaction], limit: int = 25
) -> tuple[list[dict[str, Any]], int]:
    acct_map = _account_map(db)
    total = len(txns)
    shown = [audit_service.summarize_transaction_for_ui(t, acct_map) for t in txns[:limit]]
    return [s for s in shown if s is not None], total


def _apply_common_filters(
    db: Session,
    *,
    search_query: Optional[str] = None,
    account_id: Any = None,
    account_name: Optional[str] = None,
    source: Optional[str] = None,
    transaction_kind: Optional[str] = None,
    category: Optional[str] = None,
    date_from: Any = None,
    date_to: Any = None,
    min_amount: Any = None,
    max_amount: Any = None,
):
    acct_ids = _resolve_account_ids(db, account_id=account_id, account_name=account_name)
    if acct_ids is not None and len(acct_ids) == 0:
        return db.query(Transaction).filter(Transaction.id.is_(None))

    df = _parse_date(date_from)
    dt = _parse_date(date_to)
    min_amt = _parse_decimal(min_amount)
    max_amt = _parse_decimal(max_amount)

    kind_enum = None
    if transaction_kind:
        try:
            kind_enum = [TransactionKind(str(transaction_kind).upper())]
        except ValueError:
            kind_enum = None

    q = db.query(Transaction)
    q = apply_transaction_filters(
        q,
        date_from=df,
        date_to=dt,
        account_id=acct_ids,
        source=source,
        transaction_kind=kind_enum,
        category=category,
        min_amount=min_amt,
        max_amount=max_amt,
        search=search_query,
    )
    return q.order_by(Transaction.transaction_date.desc(), Transaction.created_at.desc())


# ── Read-Only Tools ──────────────────────────────────────────────────────────


def tool_search_transactions(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    limit = min(max(int(args.get("limit") or 25), 1), 50)
    df, dt, period_label = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
    q = _apply_common_filters(
        db,
        search_query=args.get("search_query") or args.get("search"),
        account_id=args.get("account_id"),
        account_name=args.get("account_name"),
        source=args.get("source"),
        transaction_kind=args.get("transaction_kind"),
        category=args.get("category"),
        date_from=df,
        date_to=dt,
        min_amount=args.get("min_amount"),
        max_amount=args.get("max_amount"),
    )
    rows = q.all()
    summaries, total = _summarize_list(db, rows, limit=limit)
    net_sum = sum((t.amount for t in rows), Decimal("0.00"))
    return {
        "tool": "search_transactions",
        "kind": "transaction_list",
        "period_label": period_label,
        "total_count": total,
        "net_amount": f"{net_sum:.2f}",
        "transactions": summaries,
        "message": (
            f"Found {total} matching transaction{'s' if total != 1 else ''}"
            + (f" (showing top {len(summaries)})." if total > len(summaries) else ".")
        ),
    }


def tool_get_uncategorised_transactions(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    limit = min(max(int(args.get("limit") or 25), 1), 50)
    df, dt, period_label = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
    q = _apply_common_filters(
        db,
        account_id=args.get("account_id"),
        account_name=args.get("account_name"),
        date_from=df,
        date_to=dt,
    )
    q = q.filter(
        or_(
            Transaction.category.is_(None),
            Transaction.category == "",
            Transaction.transaction_kind == TransactionKind.UNKNOWN,
        )
    )
    rows = q.all()
    summaries, total = _summarize_list(db, rows, limit=limit)
    return {
        "tool": "get_uncategorised_transactions",
        "kind": "transaction_list",
        "period_label": period_label,
        "total_count": total,
        "transactions": summaries,
        "message": (
            f"Found {total} uncategorised transaction{'s' if total != 1 else ''}."
            if total
            else "Great news — all matching transactions are categorised."
        ),
    }


def tool_get_unknown_transactions(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    limit = min(max(int(args.get("limit") or 25), 1), 50)
    zero_only = bool(args.get("zero_amount_only", False))
    df, dt, period_label = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
    q = _apply_common_filters(
        db,
        account_id=args.get("account_id"),
        account_name=args.get("account_name"),
        date_from=df,
        date_to=dt,
    ).filter(Transaction.transaction_kind == TransactionKind.UNKNOWN)
    if zero_only:
        q = q.filter(Transaction.amount == Decimal("0.00"))
    rows = q.all()
    summaries, total = _summarize_list(db, rows, limit=limit)
    return {
        "tool": "get_unknown_transactions",
        "kind": "transaction_list",
        "period_label": period_label,
        "total_count": total,
        "transactions": summaries,
        "message": (
            f"Found {total} unknown{' zero-amount' if zero_only else ''} transaction{'s' if total != 1 else ''}."
            if total
            else f"No unknown{' zero-amount' if zero_only else ''} transactions found."
        ),
    }


def tool_find_duplicate_transactions(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    acct_ids = _resolve_account_ids(
        db, account_id=args.get("account_id"), account_name=args.get("account_name")
    )
    target_acct = acct_ids[0] if acct_ids and len(acct_ids) == 1 else None
    audit_service.scan_audit_findings(db, account_id=target_acct)

    q = db.query(AuditFinding).filter(
        AuditFinding.status.in_(("OPEN", "PREVIEWED")),
        AuditFinding.finding_type.in_(("CROSS_SOURCE_DUPLICATE", "AMBIGUOUS_MATCH", "ZERO_AMOUNT")),
    )
    if target_acct:
        q = q.filter(AuditFinding.account_id == target_acct)
    findings = q.order_by(AuditFinding.created_at.desc()).all()

    acct_map = _account_map(db)
    dup_items: list[dict[str, Any]] = []
    auto_mergeable_count = 0
    for f in findings:
        if f.finding_type == "ZERO_AMOUNT" and f.suggested_action != "CONSOLIDATE_DUPLICATE" and not (f.proposed_patch or {}).get("consolidate_gmail_id"):
            continue
        t1 = db.query(Transaction).filter(Transaction.id == f.transaction_id).first() if f.transaction_id else None
        t2 = db.query(Transaction).filter(Transaction.id == f.related_transaction_id).first() if f.related_transaction_id else None
        can_auto = f.suggested_action in ("CONSOLIDATE_DUPLICATE", "REPAIR_AMOUNT")
        if can_auto:
            auto_mergeable_count += 1
        dup_items.append({
            "finding_id": str(f.id),
            "title": f.title,
            "explanation": f.explanation,
            "can_auto_merge": can_auto,
            "primary_transaction": audit_service.summarize_transaction_for_ui(t1, acct_map),
            "duplicate_transaction": audit_service.summarize_transaction_for_ui(t2, acct_map),
        })

    return {
        "tool": "find_duplicate_transactions",
        "kind": "duplicate_list",
        "total_count": len(dup_items),
        "auto_mergeable_count": auto_mergeable_count,
        "duplicates": dup_items[:25],
        "message": (
            f"Found {len(dup_items)} potential duplicate{'s' if len(dup_items) != 1 else ''} "
            f"({auto_mergeable_count} safely auto-mergeable)."
            if dup_items
            else "No duplicate transactions detected across your accounts."
        ),
    }


def tool_run_transaction_audit(
    db: Session, *, args: dict[str, Any], actor_user_id: str
) -> dict[str, Any]:
    acct_ids = _resolve_account_ids(
        db, account_id=args.get("account_id"), account_name=args.get("account_name")
    )
    target_acct = acct_ids[0] if acct_ids and len(acct_ids) == 1 else None
    scan_res = audit_service.scan_audit_findings(db, account_id=target_acct)

    open_q = db.query(AuditFinding).filter(AuditFinding.status.in_(("OPEN", "PREVIEWED")))
    if target_acct:
        open_q = open_q.filter(AuditFinding.account_id == target_acct)
    open_findings = open_q.order_by(AuditFinding.severity.asc(), AuditFinding.created_at.desc()).all()

    acct_map = _account_map(db)
    by_type: dict[str, int] = {}
    issue_summaries: list[dict[str, Any]] = []
    for f in open_findings:
        by_type[f.finding_type] = by_type.get(f.finding_type, 0) + 1
        if len(issue_summaries) < 20:
            txn = db.query(Transaction).filter(Transaction.id == f.transaction_id).first() if f.transaction_id else None
            issue_summaries.append({
                "finding_id": str(f.id),
                "finding_type": f.finding_type,
                "severity": f.severity,
                "title": f.title,
                "explanation": f.explanation,
                "can_auto_fix": f.suggested_action not in ("REQUEST_REIMPORT", "REVIEW_MANUALLY"),
                "transaction": audit_service.summarize_transaction_for_ui(txn, acct_map),
            })

    # Check unbalanced statement imports
    imp_q = db.query(StatementImport).filter(
        StatementImport.reconciliation_status == ReconciliationStatus.FAILED
    )
    if target_acct:
        imp_q = imp_q.filter(StatementImport.account_id == target_acct)
    failed_imports = [
        {
            "filename": imp.filename,
            "source": imp.source.value,
            "expected_closing": str(imp.closing_balance) if imp.closing_balance is not None else None,
            "difference": str(imp.reconciliation_diff) if imp.reconciliation_diff is not None else None,
            "error": imp.error_message,
        }
        for imp in imp_q.all()
    ]

    # Gmail sync gap check (authoritative statement transactions not linked to any Gmail alert)
    gmail_missing_rows: list[dict[str, Any]] = []
    gmail_connected = (
        db.query(GmailConnection)
        .filter(GmailConnection.user_id == actor_user_id)
        .first()
        is not None
    )
    if args.get("include_gmail_gap_check") or True:
        stmt_q = db.query(Transaction).filter(
            Transaction.source.in_(
                [StatementSource.NABIL, StatementSource.ESEWA, StatementSource.STANDARD_CHARTERED]
            )
        )
        if target_acct:
            stmt_q = stmt_q.filter(Transaction.account_id == target_acct)
        stmt_rows = stmt_q.order_by(Transaction.transaction_date.desc()).all()
        for row in stmt_rows:
            prov = row.source_provenance or {}
            sources_seen = set(prov.get("sources") or [])
            has_gmail_link = "GMAIL_TRANSACTION_ALERT" in sources_seen or bool(prov.get("gmail_alert"))
            if not has_gmail_link:
                raw = row.raw_payload or {}
                if not raw.get("gmail_alert"):
                    s = audit_service.summarize_transaction_for_ui(row, acct_map)
                    if s:
                        gmail_missing_rows.append(s)

    balances = analytics.get_latest_account_balances(db, account_id=target_acct)
    balances_clean = [
        {
            "account_name": b["account_name"],
            "institution": b["institution"],
            "currency": b["currency"],
            "latest_balance": str(b["latest_balance"]) if b["latest_balance"] is not None else None,
            "latest_balance_date": b["latest_balance_date"].isoformat() if b["latest_balance_date"] else None,
        }
        for b in balances
    ]

    parts = [
        f"Audit found {scan_res['open_findings_total']} open issue(s)"
    ]
    if failed_imports:
        parts.append(f"{len(failed_imports)} statement reconciliation mismatch(es)")
    if args.get("include_gmail_gap_check"):
        parts.append(f"{len(gmail_missing_rows)} statement transaction(s) without a Gmail alert match")

    return {
        "tool": "run_transaction_audit",
        "kind": "audit_report",
        "scan_summary": scan_res,
        "issue_counts_by_type": by_type,
        "issues": issue_summaries,
        "failed_statement_reconciliations": failed_imports,
        "gmail_connected": gmail_connected,
        "missing_from_gmail_count": len(gmail_missing_rows),
        "missing_from_gmail_transactions": gmail_missing_rows[:25],
        "account_balances": balances_clean,
        "message": "; ".join(parts) + ".",
    }


def tool_calculate_income(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    df, dt, period_label = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
    acct_ids = _resolve_account_ids(
        db, account_id=args.get("account_id"), account_name=args.get("account_name")
    )
    if acct_ids is not None and len(acct_ids) == 0:
        return {
            "tool": "calculate_income",
            "kind": "analytics_summary",
            "period_label": period_label,
            "total_income": "0.00",
            "refunds": "0.00",
            "transaction_count": 0,
            "message": "No matching account was found.",
        }
    summary = analytics.get_analytics_summary(db, date_from=df, date_to=dt, account_id=acct_ids)
    return {
        "tool": "calculate_income",
        "kind": "analytics_summary",
        "period_label": period_label,
        "total_income": f"{summary['total_income']:.2f}",
        "refunds": f"{summary['refunds']:.2f}",
        "net_cash_flow": f"{summary['net_cash_flow']:.2f}",
        "transaction_count": summary["transaction_count"],
        "message": f"Total income for {period_label} is Rs. {summary['total_income']:,.2f} (excluding internal transfers).",
    }


def tool_calculate_expenses(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    df, dt, period_label = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
    acct_ids = _resolve_account_ids(
        db, account_id=args.get("account_id"), account_name=args.get("account_name")
    )
    if acct_ids is not None and len(acct_ids) == 0:
        return {
            "tool": "calculate_expenses",
            "kind": "analytics_summary",
            "period_label": period_label,
            "total_spending": "0.00",
            "transaction_count": 0,
            "categories": [],
            "message": "No matching account was found.",
        }
    cat = normalize_category_name(args.get("category"))
    summary = analytics.get_analytics_summary(
        db, date_from=df, date_to=dt, account_id=acct_ids, category=cat
    )
    cats, total_cat = analytics.get_category_totals(
        db, date_from=df, date_to=dt, account_id=acct_ids, category=cat
    )
    clean_cats = [
        {
            "category": c["category"],
            "total": f"{c['amount']:.2f}",
            "percentage": c["percentage"],
        }
        for c in cats[:10]
    ]
    return {
        "tool": "calculate_expenses",
        "kind": "analytics_summary",
        "period_label": period_label,
        "total_spending": f"{summary['total_spending']:.2f}",
        "bank_fees": f"{summary['bank_fees']:.2f}",
        "tax": f"{summary['tax']:.2f}",
        "internal_transfers": f"{summary['internal_transfers']:.2f}",
        "transaction_count": summary["transaction_count"],
        "categories": clean_cats,
        "message": (
            f"Total expenses for {period_label}"
            + (f" in {cat}" if cat else "")
            + f": Rs. {summary['total_spending']:,.2f} across {summary['transaction_count']} transactions (internal transfers excluded)."
        ),
    }


def tool_calculate_account_balance(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    as_of = _parse_date(args.get("as_of_date") or args.get("date_to"))
    acct_ids = _resolve_account_ids(
        db, account_id=args.get("account_id"), account_name=args.get("account_name")
    )
    if acct_ids is not None and len(acct_ids) == 0:
        return {
            "tool": "calculate_account_balance",
            "kind": "balance_summary",
            "accounts": [],
            "message": "No matching account was found.",
        }
    target_acct = acct_ids[0] if acct_ids and len(acct_ids) == 1 else None
    balances = analytics.get_latest_account_balances(db, account_id=target_acct, date_to=as_of)

    # Check open balance-related findings
    audit_service.scan_audit_findings(db, account_id=target_acct)
    issues_q = db.query(AuditFinding).filter(
        AuditFinding.status.in_(("OPEN", "PREVIEWED")),
        AuditFinding.finding_type.in_(("ZERO_AMOUNT", "RUNNING_BALANCE_MISMATCH", "CROSS_SOURCE_DUPLICATE")),
    )
    if target_acct:
        issues_q = issues_q.filter(AuditFinding.account_id == target_acct)
    balance_issues = [
        {"finding_type": f.finding_type, "title": f.title, "explanation": f.explanation}
        for f in issues_q.limit(10).all()
    ]

    clean_accounts = [
        {
            "account_id": str(b["account_id"]),
            "account_name": b["account_name"],
            "institution": b["institution"],
            "currency": b["currency"],
            "latest_balance": f"{b['latest_balance']:.2f}" if b["latest_balance"] is not None else None,
            "latest_balance_date": b["latest_balance_date"].isoformat() if b["latest_balance_date"] else None,
        }
        for b in balances
    ]
    total_bal = sum(
        (b["latest_balance"] for b in balances if b["latest_balance"] is not None),
        Decimal("0.00"),
    )
    return {
        "tool": "calculate_account_balance",
        "kind": "balance_summary",
        "accounts": clean_accounts,
        "total_balance": f"{total_bal:.2f}",
        "balance_issues": balance_issues,
        "message": (
            f"Combined latest balance across {len(clean_accounts)} account(s): Rs. {total_bal:,.2f}."
            + (f" Note: {len(balance_issues)} balance-related audit issue(s) detected." if balance_issues else "")
        ),
    }


def tool_get_category_summary(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    df, dt, period_label = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
    acct_ids = _resolve_account_ids(
        db, account_id=args.get("account_id"), account_name=args.get("account_name")
    )
    if acct_ids is not None and len(acct_ids) == 0:
        return {
            "tool": "get_category_summary",
            "kind": "category_summary",
            "period_label": period_label,
            "total_spending": "0.00",
            "categories": [],
            "message": "No matching account was found.",
        }
    cats, total_spending = analytics.get_category_totals(
        db, date_from=df, date_to=dt, account_id=acct_ids
    )
    clean_cats = [
        {
            "category": c["category"],
            "total": f"{c['amount']:.2f}",
            "percentage": c["percentage"],
        }
        for c in cats
    ]
    return {
        "tool": "get_category_summary",
        "kind": "category_summary",
        "period_label": period_label,
        "total_spending": f"{total_spending:.2f}",
        "categories": clean_cats,
        "message": f"Category breakdown for {period_label} (Rs. {total_spending:,.2f} total spending across {len(clean_cats)} categories).",
    }


# ── Write Preview Tools ──────────────────────────────────────────────────────


def _build_impact_from_transactions(
    before_txns: list[dict[str, Any]],
    after_txns: list[dict[str, Any]],
    deleted_ids: list[str],
) -> list[str]:
    def _totals(rows: list[dict[str, Any]], excluded: set[str]) -> tuple[Decimal, Decimal]:
        inc = Decimal("0.00")
        exp = Decimal("0.00")
        for r in rows:
            if r["id"] in excluded:
                continue
            amt = Decimal(str(r["amount"]))
            kind = r.get("transaction_kind")
            if kind == "INCOME" and amt > 0:
                inc += amt
            elif kind in ("EXPENSE", "BANK_FEE", "TAX") and amt < 0:
                exp += abs(amt)
        return inc, exp

    inc_b, exp_b = _totals(before_txns, set())
    inc_a, exp_a = _totals(after_txns, set(deleted_ids))
    inc_delta = inc_a - inc_b
    exp_delta = exp_a - exp_b
    currency = (before_txns[0].get("currency") if before_txns else None) or "NPR"

    impacts: list[str] = []
    if deleted_ids:
        impacts.append(
            f"{len(deleted_ids)} transaction{'s' if len(deleted_ids) != 1 else ''} will be removed (reversible via Undo)"
        )
    if inc_delta > 0:
        impacts.append(f"Income increases by {currency} {inc_delta:,.2f}")
    elif inc_delta < 0:
        impacts.append(f"Income decreases by {currency} {abs(inc_delta):,.2f}")
    if exp_delta > 0:
        impacts.append(f"Expenses increase by {currency} {exp_delta:,.2f}")
    elif exp_delta < 0:
        impacts.append(f"Expenses decrease by {currency} {abs(exp_delta):,.2f}")
    if not impacts:
        impacts.append("Categories or classification updated with no change to monetary totals")
    impacts.append("Every change is recorded in audit history and can be undone")
    return impacts


def _create_pending_action(
    db: Session,
    *,
    conversation_id: uuid.UUID,
    actor_user_id: str,
    action_type: str,
    target_ids: list[str],
    params: dict[str, Any],
    preview_snapshot: dict[str, Any],
) -> AssistantPendingAction:
    pending = AssistantPendingAction(
        conversation_id=conversation_id,
        user_id=actor_user_id,
        action_type=action_type,
        status="PENDING",
        target_ids=target_ids,
        params=params,
        preview_snapshot=preview_snapshot,
    )
    db.add(pending)
    db.commit()
    db.refresh(pending)
    return pending


def tool_preview_delete_transactions(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    raw_ids = args.get("transaction_ids") or []
    unknown_only = bool(args.get("unknown_only", False))
    zero_only = bool(args.get("zero_amount_only", False))
    search_q = args.get("search_query")
    account_id = args.get("account_id")
    account_name = args.get("account_name")
    df, dt, _ = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))

    if not any([raw_ids, unknown_only, zero_only, search_q, account_id, account_name, df, dt]):
        raise ValueError(
            "Refusing to delete all transactions without a specific filter (for example: zero-amount unknown transactions, a date range, or a search query)."
        )

    if raw_ids:
        uuids = [uuid.UUID(str(i)) for i in raw_ids]
        txns = db.query(Transaction).filter(Transaction.id.in_(uuids)).all()
    else:
        q = _apply_common_filters(
            db,
            search_query=search_q,
            account_id=account_id,
            account_name=account_name,
            date_from=df,
            date_to=dt,
        )
        if unknown_only:
            q = q.filter(Transaction.transaction_kind == TransactionKind.UNKNOWN)
        if zero_only:
            q = q.filter(Transaction.amount == Decimal("0.00"))
        txns = q.all()

    if not txns:
        return {
            "tool": "preview_delete_transactions",
            "kind": "no_changes",
            "message": "No matching transactions were found to delete.",
        }

    acct_map = _account_map(db)
    before_ui = [audit_service.summarize_transaction_for_ui(t, acct_map) for t in txns]
    before_ui = [b for b in before_ui if b is not None]
    deleted_ids = [str(t.id) for t in txns]
    expected_hashes = {str(t.id): t.transaction_hash for t in txns}
    human_impacts = _build_impact_from_transactions(before_ui, [], deleted_ids)

    non_zero = sum(1 for t in txns if t.amount != Decimal("0.00"))
    if non_zero > 0:
        human_impacts.insert(
            0,
            f"Warning: {non_zero} selected transaction(s) have non-zero amounts and may affect balance continuity",
        )

    preview_snap = {
        "summary_title": f"Delete {len(txns)} transaction(s) via AI Assistant",
        "before_transactions": before_ui,
        "after_transactions": [],
        "deleted_transaction_ids": deleted_ids,
        "expected_hashes": expected_hashes,
        "human_impacts": human_impacts,
    }
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="DELETE_TRANSACTIONS",
        target_ids=deleted_ids,
        params={"unknown_only": unknown_only, "zero_amount_only": zero_only},
        preview_snapshot=preview_snap,
    )
    return {
        "tool": "preview_delete_transactions",
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": "DELETE_TRANSACTIONS",
        "title": f"Preview: Remove {len(txns)} transaction{'s' if len(txns) != 1 else ''}",
        "before_transactions": before_ui[:25],
        "after_transactions": [],
        "deleted_transaction_ids": deleted_ids,
        "human_impacts": human_impacts,
        "total_affected": len(txns),
        "message": f"Ready to remove {len(txns)} matching transaction{'s' if len(txns) != 1 else ''}. Review the preview below and confirm to apply.",
    }


def tool_preview_update_category(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    raw_cat = args.get("category")
    new_category = normalize_category_name(raw_cat)
    if not new_category:
        raise ValueError("Please specify the target category (e.g. Groceries, Food & Dining, Transport).")

    new_kind_raw = args.get("transaction_kind")
    new_kind: Optional[TransactionKind] = None
    if new_kind_raw:
        try:
            new_kind = TransactionKind(str(new_kind_raw).upper())
        except ValueError:
            new_kind = None

    new_merchant = args.get("merchant")
    raw_ids = args.get("transaction_ids") or []
    search_q = args.get("search_query") or args.get("merchant_query")
    only_uncat = bool(args.get("only_uncategorised", False))
    df, dt, _ = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))

    if not any([raw_ids, search_q, args.get("account_id"), args.get("account_name"), df, dt, only_uncat]):
        raise ValueError(
            "Please specify which transactions to categorise (for example, a merchant name like 'Bhatbhateni' or a date range)."
        )

    if raw_ids:
        txns = db.query(Transaction).filter(Transaction.id.in_([uuid.UUID(str(i)) for i in raw_ids])).all()
    else:
        q = _apply_common_filters(
            db,
            search_query=search_q,
            account_id=args.get("account_id"),
            account_name=args.get("account_name"),
            date_from=df,
            date_to=dt,
        )
        if only_uncat:
            q = q.filter(
                or_(
                    Transaction.category.is_(None),
                    Transaction.category == "",
                    Transaction.transaction_kind == TransactionKind.UNKNOWN,
                )
            )
        txns = q.all()

    if not txns:
        return {
            "tool": "preview_update_category",
            "kind": "no_changes",
            "message": f"No matching transactions found for '{search_q or 'your filter'}'.",
        }

    acct_map = _account_map(db)
    before_ui: list[dict[str, Any]] = []
    after_ui: list[dict[str, Any]] = []
    target_ids: list[str] = []
    expected_hashes: dict[str, str] = {}

    for t in txns:
        b = audit_service.summarize_transaction_for_ui(t, acct_map)
        if not b:
            continue
        a = dict(b)
        a["category"] = new_category
        if new_kind is not None:
            a["transaction_kind"] = new_kind.value
        elif t.transaction_kind == TransactionKind.UNKNOWN:
            inferred_kind = TransactionKind.EXPENSE if t.amount < 0 else (TransactionKind.INCOME if t.amount > 0 else TransactionKind.UNKNOWN)
            a["transaction_kind"] = inferred_kind.value
        if new_merchant:
            a["merchant"] = new_merchant
        before_ui.append(b)
        after_ui.append(a)
        target_ids.append(str(t.id))
        expected_hashes[str(t.id)] = t.transaction_hash

    human_impacts = [
        f"{len(target_ids)} transaction{'s' if len(target_ids) != 1 else ''} will be categorised as \"{new_category}\"",
        "Account balances remain unchanged",
        "Marked as user-verified category so future auto-scans preserve your choice",
    ]
    preview_snap = {
        "summary_title": f"Categorise {len(target_ids)} transaction(s) as {new_category}",
        "before_transactions": before_ui,
        "after_transactions": after_ui,
        "deleted_transaction_ids": [],
        "expected_hashes": expected_hashes,
        "human_impacts": human_impacts,
    }
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="UPDATE_CATEGORY",
        target_ids=target_ids,
        params={
            "category": new_category,
            "transaction_kind": new_kind.value if new_kind else None,
            "merchant": new_merchant,
        },
        preview_snapshot=preview_snap,
    )
    return {
        "tool": "preview_update_category",
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": "UPDATE_CATEGORY",
        "title": f"Preview: Categorise {len(target_ids)} transaction{'s' if len(target_ids) != 1 else ''} as {new_category}",
        "before_transactions": before_ui[:25],
        "after_transactions": after_ui[:25],
        "deleted_transaction_ids": [],
        "human_impacts": human_impacts,
        "total_affected": len(target_ids),
        "message": f"Found {len(target_ids)} matching transaction{'s' if len(target_ids) != 1 else ''}. Confirm below to set category to \"{new_category}\".",
    }


def tool_preview_update_transaction(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    tx_id_raw = args.get("transaction_id")
    txn: Optional[Transaction] = None
    if tx_id_raw:
        txn = db.query(Transaction).filter(Transaction.id == uuid.UUID(str(tx_id_raw))).first()
    else:
        df, dt, _ = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
        matches = _apply_common_filters(
            db,
            search_query=args.get("search_query"),
            account_id=args.get("account_id"),
            account_name=args.get("account_name"),
            date_from=df,
            date_to=dt,
        ).all()
        if len(matches) == 1:
            txn = matches[0]
        elif len(matches) > 1:
            summaries, total = _summarize_list(db, matches, limit=10)
            return {
                "tool": "preview_update_transaction",
                "kind": "transaction_list",
                "total_count": total,
                "transactions": summaries,
                "message": f"Found {total} matching transactions. Please specify the exact transaction or date before updating a single entry.",
            }

    if not txn:
        return {
            "tool": "preview_update_transaction",
            "kind": "no_changes",
            "message": "Could not find a matching transaction to update.",
        }

    new_cat = normalize_category_name(args.get("category"))
    new_kind_raw = args.get("transaction_kind")
    new_kind = TransactionKind(str(new_kind_raw).upper()) if new_kind_raw else None
    new_merchant = args.get("merchant")
    new_amt = _parse_decimal(args.get("amount"))

    if new_cat is None and new_kind is None and new_merchant is None and new_amt is None:
        raise ValueError("Specify at least one field to update (category, transaction_kind, merchant, or amount).")

    acct_map = _account_map(db)
    b = audit_service.summarize_transaction_for_ui(txn, acct_map)
    assert b is not None
    a = dict(b)
    if new_cat is not None:
        a["category"] = new_cat
    if new_kind is not None:
        a["transaction_kind"] = new_kind.value
    if new_merchant is not None:
        a["merchant"] = new_merchant
    if new_amt is not None:
        cand_parsed = audit_service._to_parsed(txn)
        cand_parsed.amount = new_amt
        cand_parsed.debit_amount = abs(new_amt) if new_amt < 0 else None
        cand_parsed.credit_amount = new_amt if new_amt > 0 else None
        target_hash = compute_transaction_hash(cand_parsed, str(txn.account_id))
        collision = (
            db.query(Transaction)
            .filter(
                Transaction.account_id == txn.account_id,
                Transaction.transaction_hash == target_hash,
                Transaction.id != txn.id,
            )
            .first()
        )
        if collision is not None:
            raise ValueError(
                "Changing the amount to this value would create a duplicate of an existing transaction on the same account."
            )
        a["amount"] = f"{new_amt:.2f}"

    human_impacts = _build_impact_from_transactions([b], [a], [])
    preview_snap = {
        "summary_title": f"Update transaction '{txn.description_raw[:60]}'",
        "before_transactions": [b],
        "after_transactions": [a],
        "deleted_transaction_ids": [],
        "expected_hashes": {str(txn.id): txn.transaction_hash},
        "human_impacts": human_impacts,
    }
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="UPDATE_TRANSACTION",
        target_ids=[str(txn.id)],
        params={
            "category": new_cat,
            "transaction_kind": new_kind.value if new_kind else None,
            "merchant": new_merchant,
            "amount": str(new_amt) if new_amt is not None else None,
        },
        preview_snapshot=preview_snap,
    )
    return {
        "tool": "preview_update_transaction",
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": "UPDATE_TRANSACTION",
        "title": "Preview: Update Transaction",
        "before_transactions": [b],
        "after_transactions": [a],
        "deleted_transaction_ids": [],
        "human_impacts": human_impacts,
        "total_affected": 1,
        "message": "Review the proposed transaction update and confirm to apply.",
    }


def _preview_audit_findings_action(
    db: Session,
    *,
    conversation_id: uuid.UUID,
    actor_user_id: str,
    action_type: str,
    tool_name: str,
    finding_types: tuple[str, ...],
    explicit_finding_ids: Optional[list[str]] = None,
    account_id: Any = None,
    account_name: Optional[str] = None,
) -> dict[str, Any]:
    acct_ids = _resolve_account_ids(db, account_id=account_id, account_name=account_name)
    target_acct = acct_ids[0] if acct_ids and len(acct_ids) == 1 else None
    audit_service.scan_audit_findings(db, account_id=target_acct)

    if explicit_finding_ids:
        fids = [uuid.UUID(str(x)) for x in explicit_finding_ids]
    else:
        q = db.query(AuditFinding).filter(
            AuditFinding.status.in_(("OPEN", "PREVIEWED")),
            AuditFinding.finding_type.in_(finding_types),
            AuditFinding.suggested_action.notin_(("REQUEST_REIMPORT", "REVIEW_MANUALLY")),
        )
        if target_acct:
            q = q.filter(AuditFinding.account_id == target_acct)
        fids = [f.id for f in q.all()]

    if not fids:
        return {
            "tool": tool_name,
            "kind": "no_changes",
            "message": (
                "No safely auto-mergeable duplicate transactions were found."
                if tool_name == "preview_merge_duplicates"
                else "No safely auto-fixable reconciliation issues were found."
            ),
        }

    bp = audit_service.bulk_preview_findings(db, fids)
    valid_ids = bp["finding_ids"]
    if not valid_ids:
        return {
            "tool": tool_name,
            "kind": "no_changes",
            "message": "The matching items require manual review in Financial Health Check.",
        }

    preview_snap = {
        "summary_title": (
            f"Merge {len(valid_ids)} duplicate finding(s)"
            if tool_name == "preview_merge_duplicates"
            else f"Apply {len(valid_ids)} reconciliation correction(s)"
        ),
        "before_transactions": bp["before_transactions"],
        "after_transactions": bp["after_transactions"],
        "deleted_transaction_ids": bp["deleted_transaction_ids"],
        "human_impacts": bp["human_impacts"],
    }
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type=action_type,
        target_ids=valid_ids,
        params={"finding_ids": valid_ids},
        preview_snapshot=preview_snap,
    )
    return {
        "tool": tool_name,
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": action_type,
        "title": preview_snap["summary_title"],
        "before_transactions": bp["before_transactions"][:25],
        "after_transactions": bp["after_transactions"][:25],
        "deleted_transaction_ids": bp["deleted_transaction_ids"],
        "human_impacts": bp["human_impacts"],
        "total_affected": len(valid_ids),
        "skipped": bp.get("skipped", []),
        "message": f"Prepared deterministic preview for {len(valid_ids)} item{'s' if len(valid_ids) != 1 else ''}. Confirm below to execute.",
    }


def tool_preview_merge_duplicates(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    return _preview_audit_findings_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="MERGE_DUPLICATES",
        tool_name="preview_merge_duplicates",
        finding_types=("CROSS_SOURCE_DUPLICATE", "ZERO_AMOUNT"),
        explicit_finding_ids=args.get("finding_ids"),
        account_id=args.get("account_id"),
        account_name=args.get("account_name"),
    )


def tool_preview_reconciliation(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    return _preview_audit_findings_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="APPLY_RECONCILIATION",
        tool_name="preview_reconciliation",
        finding_types=(
            "ZERO_AMOUNT",
            "CROSS_SOURCE_DUPLICATE",
            "INTERNAL_TRANSFER_CANDIDATE",
            "TYPE_MISMATCH",
        ),
        explicit_finding_ids=args.get("finding_ids"),
        account_id=args.get("account_id"),
        account_name=args.get("account_name"),
    )


def tool_preview_undo_last_correction(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    rev_id_raw = args.get("revision_id")
    q = db.query(AuditRevision).filter(AuditRevision.status == "APPLIED")
    if actor_user_id != "local-development-user":
        q = q.filter(AuditRevision.applied_by == actor_user_id)
    if rev_id_raw:
        rev = q.filter(AuditRevision.id == uuid.UUID(str(rev_id_raw))).first()
    else:
        rev = q.order_by(AuditRevision.applied_at.desc()).first()

    if not rev:
        return {
            "tool": "preview_undo_last_correction",
            "kind": "no_changes",
            "message": "There are no applied corrections available to undo.",
        }

    acct_map = _account_map(db)
    before_raw = (rev.before_snapshot or {}).get("transactions") or []
    after_raw = (rev.after_snapshot or {}).get("transactions") or []
    # When undoing, "before" of undo is current (`after_raw`) and "after" of undo is restored (`before_raw`)
    before_ui = audit_service._enrich_serialized_txns(after_raw, acct_map)
    after_ui = audit_service._enrich_serialized_txns(before_raw, acct_map)
    title = (rev.before_snapshot or {}).get("summary_title") or rev.action_type.replace("_", " ").title()
    human_impacts = [
        f"Restores {len(after_ui)} transaction record(s) to their exact state before \"{title}\"",
        "Marks that revision as Undone in Change History",
    ]
    preview_snap = {
        "summary_title": f"Undo correction: {title}",
        "before_transactions": before_ui,
        "after_transactions": after_ui,
        "deleted_transaction_ids": [],
        "human_impacts": human_impacts,
    }
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="UNDO_REVISION",
        target_ids=[str(rev.id)],
        params={"revision_id": str(rev.id)},
        preview_snapshot=preview_snap,
    )
    return {
        "tool": "preview_undo_last_correction",
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": "UNDO_REVISION",
        "title": f"Preview: Undo \"{title}\"",
        "before_transactions": before_ui[:25],
        "after_transactions": after_ui[:25],
        "deleted_transaction_ids": [],
        "human_impacts": human_impacts,
        "total_affected": len(after_ui),
        "message": f"Ready to undo \"{title}\". Confirm below to restore the previous transaction state.",
    }


# ── Revalidation & Atomic Execution ──────────────────────────────────────────


def execute_confirmed_action(
    db: Session,
    *,
    pending: AssistantPendingAction,
    actor_user_id: str,
) -> dict[str, Any]:
    """Revalidate pending targets against current DB state, execute atomically, and record AuditRevision."""
    if pending.user_id != actor_user_id:
        raise PermissionError("You do not have permission to confirm this action.")
    if pending.status != "PENDING":
        raise ValueError(f"Action cannot be confirmed from status={pending.status}.")

    action_type = pending.action_type
    snap = pending.preview_snapshot or {}
    expected_hashes: dict[str, str] = snap.get("expected_hashes") or {}
    params = pending.params or {}
    revision_ids: list[str] = []

    if action_type == "DELETE_TRANSACTIONS":
        uuids = [uuid.UUID(str(i)) for i in pending.target_ids]
        txns = db.query(Transaction).filter(Transaction.id.in_(uuids)).all()
        if len(txns) != len(uuids):
            pending.status = "EXPIRED"
            db.commit()
            raise ValueError("One or more transactions changed since preview. Please run the command again.")
        for t in txns:
            if expected_hashes.get(str(t.id)) != t.transaction_hash:
                pending.status = "EXPIRED"
                db.commit()
                raise ValueError("Transaction data changed since preview. Please run the command again.")

        before_rows = [audit_service._serialize_transaction(t) for t in txns]
        before_msgs: list[dict[str, Any]] = []
        deleted_ids: list[str] = []
        for t in txns:
            for msg in db.query(GmailMessage).filter(GmailMessage.transaction_id == t.id).all():
                before_msgs.append(audit_service._serialize_gmail_msg(msg))
                msg.transaction_id = None
                msg.status = "IGNORED"
            deleted_ids.append(str(t.id))
            db.delete(t)

        rev = AuditRevision(
            finding_id=None,
            action_type="AI_DELETE_TRANSACTIONS",
            status="APPLIED",
            before_snapshot={
                "summary_title": snap.get("summary_title") or f"Delete {len(deleted_ids)} transaction(s)",
                "transactions": before_rows,
                "gmail_messages": before_msgs,
            },
            after_snapshot={"transactions": [], "deleted_transaction_ids": deleted_ids},
            applied_by=actor_user_id,
        )
        db.add(rev)
        db.flush()
        revision_ids.append(str(rev.id))
        pending.executed_revision_id = rev.id
        summary_msg = f"Deleted {len(deleted_ids)} transaction{'s' if len(deleted_ids) != 1 else ''} safely. You can undo anytime."

    elif action_type == "UPDATE_CATEGORY":
        uuids = [uuid.UUID(str(i)) for i in pending.target_ids]
        txns = db.query(Transaction).filter(Transaction.id.in_(uuids)).all()
        if len(txns) != len(uuids):
            pending.status = "EXPIRED"
            db.commit()
            raise ValueError("One or more target transactions changed since preview. Please try again.")
        for t in txns:
            if expected_hashes.get(str(t.id)) != t.transaction_hash:
                pending.status = "EXPIRED"
                db.commit()
                raise ValueError("Transaction data changed since preview. Please try again.")

        before_rows = [audit_service._serialize_transaction(t) for t in txns]
        after_rows: list[dict[str, Any]] = []
        new_cat = params.get("category")
        new_kind_str = params.get("transaction_kind")
        new_merchant = params.get("merchant")
        for t in txns:
            t.category = new_cat
            if new_kind_str:
                t.transaction_kind = TransactionKind(new_kind_str)
            elif t.transaction_kind == TransactionKind.UNKNOWN:
                t.transaction_kind = (
                    TransactionKind.EXPENSE if t.amount < 0 else (TransactionKind.INCOME if t.amount > 0 else TransactionKind.UNKNOWN)
                )
            if new_merchant:
                t.merchant = new_merchant
            t.classification_source = "USER"
            t.classification_confidence = 1.0
            t.classification_reason = "Confirmed via AI Assistant"
            t.updated_at = datetime.now(timezone.utc)
            db.flush()
            after_rows.append(audit_service._serialize_transaction(t))

        rev = AuditRevision(
            finding_id=None,
            action_type="AI_UPDATE_CATEGORY",
            status="APPLIED",
            before_snapshot={
                "summary_title": snap.get("summary_title") or f"Categorise {len(txns)} transaction(s) as {new_cat}",
                "transactions": before_rows,
                "gmail_messages": [],
            },
            after_snapshot={"transactions": after_rows, "deleted_transaction_ids": []},
            applied_by=actor_user_id,
        )
        db.add(rev)
        db.flush()
        revision_ids.append(str(rev.id))
        pending.executed_revision_id = rev.id
        summary_msg = f"Updated category to \"{new_cat}\" for {len(txns)} transaction{'s' if len(txns) != 1 else ''}."

    elif action_type == "UPDATE_TRANSACTION":
        tid = uuid.UUID(str(pending.target_ids[0]))
        txn = db.query(Transaction).filter(Transaction.id == tid).first()
        if not txn or expected_hashes.get(str(tid)) != txn.transaction_hash:
            pending.status = "EXPIRED"
            db.commit()
            raise ValueError("Target transaction changed since preview. Please try again.")

        before_rows = [audit_service._serialize_transaction(txn)]
        if params.get("category") is not None:
            txn.category = params["category"]
        if params.get("transaction_kind") is not None:
            txn.transaction_kind = TransactionKind(params["transaction_kind"])
        if params.get("merchant") is not None:
            txn.merchant = params["merchant"]
        if params.get("amount") is not None:
            new_amt = Decimal(str(params["amount"]))
            txn.amount = new_amt
            txn.debit_amount = abs(new_amt) if new_amt < 0 else None
            txn.credit_amount = new_amt if new_amt > 0 else None
            new_hash = compute_transaction_hash(audit_service._to_parsed(txn), str(txn.account_id))
            collision = (
                db.query(Transaction)
                .filter(
                    Transaction.account_id == txn.account_id,
                    Transaction.transaction_hash == new_hash,
                    Transaction.id != txn.id,
                )
                .first()
            )
            if collision is not None:
                raise ValueError("Updated amount conflicts with an existing transaction on the same account.")
            txn.transaction_hash = new_hash
        txn.classification_source = "USER"
        txn.classification_reason = "Confirmed via AI Assistant"
        txn.updated_at = datetime.now(timezone.utc)
        db.flush()
        after_rows = [audit_service._serialize_transaction(txn)]

        rev = AuditRevision(
            finding_id=None,
            action_type="AI_UPDATE_TRANSACTION",
            status="APPLIED",
            before_snapshot={
                "summary_title": snap.get("summary_title") or "Update transaction",
                "transactions": before_rows,
                "gmail_messages": [],
            },
            after_snapshot={"transactions": after_rows, "deleted_transaction_ids": []},
            applied_by=actor_user_id,
        )
        db.add(rev)
        db.flush()
        revision_ids.append(str(rev.id))
        pending.executed_revision_id = rev.id
        summary_msg = "Updated transaction safely and recorded in audit history."

    elif action_type in ("MERGE_DUPLICATES", "APPLY_RECONCILIATION"):
        fids = [uuid.UUID(str(i)) for i in pending.target_ids]
        res = audit_service.bulk_approve_findings(db, fids, applied_by=actor_user_id)
        revision_ids = list(res["revision_ids"])
        if revision_ids:
            pending.executed_revision_id = uuid.UUID(revision_ids[0])
        summary_msg = (
            f"Applied {res['applied_count']} validated correction{'s' if res['applied_count'] != 1 else ''}."
        )

    elif action_type == "UNDO_REVISION":
        rev_id = uuid.UUID(str(params["revision_id"]))
        existing_rev = db.query(AuditRevision).filter(AuditRevision.id == rev_id).first()
        if not existing_rev or (actor_user_id != "local-development-user" and existing_rev.applied_by != actor_user_id):
            raise PermissionError("Correction not found for the current user.")
        rb = audit_service.rollback_revision(db, rev_id)
        revision_ids = [str(rb.id)]
        pending.executed_revision_id = rb.id
        summary_msg = "Correction undone. Previous transaction state has been restored."

    else:
        raise ValueError(f"Unsupported pending action type: {action_type}")

    pending.status = "CONFIRMED"
    pending.confirmed_at = datetime.now(timezone.utc)
    db.commit()
    return {
        "status": "CONFIRMED",
        "action_type": action_type,
        "revision_ids": revision_ids,
        "primary_revision_id": revision_ids[0] if revision_ids else None,
        "can_undo": action_type != "UNDO_REVISION" and bool(revision_ids),
        "message": summary_msg,
    }


def dispatch_tool(
    db: Session,
    *,
    tool_name: str,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    """Validate tool name, strip untrusted user_id args, and execute the controlled tool."""
    if tool_name not in ALLOWED_TOOL_NAMES:
        raise ValueError(f"Tool '{tool_name}' is not permitted.")

    # Never trust any user_id supplied by the LLM
    safe_args = {k: v for k, v in (args or {}).items() if k != "user_id"}

    if tool_name == "search_transactions":
        return tool_search_transactions(db, args=safe_args)
    if tool_name == "get_uncategorised_transactions":
        return tool_get_uncategorised_transactions(db, args=safe_args)
    if tool_name == "get_unknown_transactions":
        return tool_get_unknown_transactions(db, args=safe_args)
    if tool_name == "find_duplicate_transactions":
        return tool_find_duplicate_transactions(db, args=safe_args)
    if tool_name == "run_transaction_audit":
        return tool_run_transaction_audit(db, args=safe_args, actor_user_id=actor_user_id)
    if tool_name == "calculate_income":
        return tool_calculate_income(db, args=safe_args)
    if tool_name == "calculate_expenses":
        return tool_calculate_expenses(db, args=safe_args)
    if tool_name == "calculate_account_balance":
        return tool_calculate_account_balance(db, args=safe_args)
    if tool_name == "get_category_summary":
        return tool_get_category_summary(db, args=safe_args)
    if tool_name == "preview_delete_transactions":
        return tool_preview_delete_transactions(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id
        )
    if tool_name == "preview_update_category":
        return tool_preview_update_category(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id
        )
    if tool_name == "preview_update_transaction":
        return tool_preview_update_transaction(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id
        )
    if tool_name == "preview_merge_duplicates":
        return tool_preview_merge_duplicates(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id
        )
    if tool_name == "preview_reconciliation":
        return tool_preview_reconciliation(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id
        )
    if tool_name == "preview_undo_last_correction":
        return tool_preview_undo_last_correction(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id
        )
    raise ValueError(f"Unhandled tool: {tool_name}")
