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
from app.services import analytics, audit_service, classification, financial_context_service
from app.services.deduplication import compute_transaction_hash
from app.services.filter_service import apply_transaction_filters


# Conversational write mutations are temporarily disabled while keeping all
# implementation intact for future development. Standalone /audit corrections
# remain fully functional.
CONVERSATIONAL_WRITES_ENABLED = False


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
    # Read-only Personal Financial Analyst tools
    "analyze_financial_overview",
    "analyze_financial_plan",
    "compare_spending_periods",
    "analyze_savings_and_cashflow",
    "analyze_recurring_and_fixed_expenses",
    "analyze_spending_opportunities",
    # Write-preview tools (preserved for future use; gated by CONVERSATIONAL_WRITES_ENABLED)
    "preview_delete_transactions",
    "preview_update_category",
    "preview_update_transaction",
    "preview_merge_duplicates",
    "preview_reconciliation",
    "preview_undo_last_correction",
    # Financial Health / Audit integration tools
    "get_financial_health_summary",
    "list_open_audit_findings",
    "get_audit_finding_details",
    "explain_audit_finding",
    "preview_audit_correction",
    "preview_bulk_audit_corrections",
    "get_correction_history",
    "preview_rollback",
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
    "analyze_financial_overview",
    "analyze_financial_plan",
    "compare_spending_periods",
    "analyze_savings_and_cashflow",
    "analyze_recurring_and_fixed_expenses",
    "analyze_spending_opportunities",
    "get_financial_health_summary",
    "list_open_audit_findings",
    "get_audit_finding_details",
    "explain_audit_finding",
    "get_correction_history",
}

WRITE_PREVIEW_TOOLS: set[str] = {
    "preview_delete_transactions",
    "preview_update_category",
    "preview_update_transaction",
    "preview_merge_duplicates",
    "preview_reconciliation",
    "preview_undo_last_correction",
    "preview_audit_correction",
    "preview_bulk_audit_corrections",
    "preview_rollback",
}

_HUMAN_FINDING_LABELS: dict[str, str] = {
    "ZERO_AMOUNT": "Transactions Missing an Amount",
    "CROSS_SOURCE_DUPLICATE": "Possible Duplicate Transactions",
    "AMBIGUOUS_MATCH": "Uncertain Matches Requiring Review",
    "INTERNAL_TRANSFER_CANDIDATE": "Internal Transfers Counted as Income or Spending",
    "TYPE_MISMATCH": "Transaction Direction Mismatches",
    "UNCLASSIFIED_UNKNOWN": "Uncategorised Transactions",
    "RUNNING_BALANCE_MISMATCH": "Running Balance Mismatches",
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
    context_refs: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return tool_preview_rollback(
        db,
        args=args,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        context_refs=context_refs,
    )


# ── Financial Health / Audit Integration Tools ───────────────────────────────


def _human_finding_label(finding_type: str) -> str:
    return _HUMAN_FINDING_LABELS.get(finding_type, finding_type.replace("_", " ").title())


def _is_auto_fixable(f: AuditFinding) -> bool:
    return f.suggested_action not in ("REQUEST_REIMPORT", "REVIEW_MANUALLY")


def _explain_why_manual(f: AuditFinding) -> str:
    if f.finding_type == "AMBIGUOUS_MATCH":
        return "Multiple possible matching alerts were found, so FinTrack requires your manual choice to avoid merging the wrong transaction."
    if f.finding_type == "RUNNING_BALANCE_MISMATCH":
        return "Running balance continuity broke here (likely a missing or out-of-order statement row), which requires checking the original statement."
    if f.finding_type == "ZERO_AMOUNT":
        return "No unique Gmail alert or continuous running-balance difference was available to infer the missing Rs. 0.00 amount safely."
    return f.explanation or "Requires manual investigation before modifying financial records."


def _finding_summary_dict(
    f: AuditFinding,
    *,
    index: int,
    acct_map: dict[uuid.UUID, Account],
    txn_map: dict[uuid.UUID, Transaction],
) -> dict[str, Any]:
    txn = txn_map.get(f.transaction_id) if f.transaction_id else None
    rel = txn_map.get(f.related_transaction_id) if f.related_transaction_id else None
    auto_fix = _is_auto_fixable(f)
    return {
        "index": index,
        "finding_id": str(f.id),
        "finding_type": f.finding_type,
        "human_type": _human_finding_label(f.finding_type),
        "severity": f.severity,
        "can_auto_fix": auto_fix,
        "title": f.title,
        "explanation": f.explanation,
        "manual_reason": None if auto_fix else _explain_why_manual(f),
        "transaction": audit_service.summarize_transaction_for_ui(txn, acct_map),
        "related_transaction": audit_service.summarize_transaction_for_ui(rel, acct_map),
    }


def _load_open_findings(
    db: Session,
    *,
    account_name: Optional[str] = None,
    finding_type: Optional[str] = None,
    severity: Optional[str] = None,
    auto_fixable_only: bool = False,
) -> tuple[list[AuditFinding], dict[uuid.UUID, Account], dict[uuid.UUID, Transaction]]:
    acct_ids = _resolve_account_ids(db, account_name=account_name)
    target_acct = acct_ids[0] if acct_ids and len(acct_ids) == 1 else None
    audit_service.scan_audit_findings(db, account_id=target_acct)

    q = db.query(AuditFinding).filter(AuditFinding.status.in_(("OPEN", "PREVIEWED")))
    if acct_ids is not None:
        if len(acct_ids) == 0:
            return [], _account_map(db), {}
        q = q.filter(AuditFinding.account_id.in_(acct_ids))
    if finding_type:
        q = q.filter(AuditFinding.finding_type == finding_type.upper())
    if severity:
        q = q.filter(AuditFinding.severity == severity.upper())
    if auto_fixable_only:
        q = q.filter(AuditFinding.suggested_action.notin_(("REQUEST_REIMPORT", "REVIEW_MANUALLY")))

    items = q.order_by(AuditFinding.created_at.desc()).all()
    # Deterministic priority sort: auto-fixable & HIGH first so "first three" is intuitive and stable
    sev_rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    items.sort(key=lambda x: (0 if _is_auto_fixable(x) else 1, sev_rank.get(x.severity, 9), x.finding_type, str(x.id)))

    acct_map = _account_map(db)
    needed_ids: set[uuid.UUID] = set()
    for f in items:
        if f.transaction_id:
            needed_ids.add(f.transaction_id)
        if f.related_transaction_id:
            needed_ids.add(f.related_transaction_id)
        for cid in (f.proposed_patch or {}).get("candidate_ids") or []:
            try:
                needed_ids.add(uuid.UUID(str(cid)))
            except ValueError:
                pass
    txn_map = (
        {t.id: t for t in db.query(Transaction).filter(Transaction.id.in_(needed_ids)).all()}
        if needed_ids
        else {}
    )
    return items, acct_map, txn_map


def _resolve_finding_from_args(
    db: Session,
    args: dict[str, Any],
    context_refs: Optional[dict[str, Any]] = None,
) -> Optional[AuditFinding]:
    fid_raw = args.get("finding_id")
    if fid_raw:
        try:
            return db.query(AuditFinding).filter(AuditFinding.id == uuid.UUID(str(fid_raw))).first()
        except ValueError:
            pass

    ord_idx = args.get("ordinal_index") or args.get("index")
    listed_ids = (context_refs or {}).get("listed_finding_ids") or []
    if ord_idx is not None:
        idx = int(ord_idx) - 1
        if 0 <= idx < len(listed_ids):
            return db.query(AuditFinding).filter(AuditFinding.id == uuid.UUID(str(listed_ids[idx]))).first()
        # Fallback to live sorted list
        items, _, _ = _load_open_findings(db)
        if 0 <= idx < len(items):
            return items[idx]

    if listed_ids:
        return db.query(AuditFinding).filter(AuditFinding.id == uuid.UUID(str(listed_ids[0]))).first()
    return None


def tool_get_financial_health_summary(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    items, acct_map, txn_map = _load_open_findings(db, account_name=args.get("account_name"))
    auto_fixable = [f for f in items if _is_auto_fixable(f)]
    manual_review = [f for f in items if not _is_auto_fixable(f)]

    applied_count = db.query(AuditFinding).filter(AuditFinding.status == "APPLIED").count()
    dismissed_count = db.query(AuditFinding).filter(AuditFinding.status == "DISMISSED").count()

    grouped: dict[str, dict[str, Any]] = {}
    for f in items:
        g = grouped.setdefault(
            f.finding_type,
            {
                "finding_type": f.finding_type,
                "label": _human_finding_label(f.finding_type),
                "total": 0,
                "auto_fixable": 0,
                "manual_review": 0,
            },
        )
        g["total"] += 1
        if _is_auto_fixable(f):
            g["auto_fixable"] += 1
        else:
            g["manual_review"] += 1

    preview_items = [
        _finding_summary_dict(f, index=i + 1, acct_map=acct_map, txn_map=txn_map)
        for i, f in enumerate(items[:10])
    ]

    if not items:
        msg = (
            f"### Financial Health Summary\n\n"
            f"Everything looks healthy! You have **0 open issues** "
            f"({applied_count} previously fixed, {dismissed_count} ignored)."
        )
    else:
        lines = [
            "### Financial Health Summary\n",
            f"- **Open issues:** {len(items)} ({len(auto_fixable)} safely auto-fixable, {len(manual_review)} needing manual review)",
            f"- **Fixed so far:** {applied_count} · **Ignored:** {dismissed_count}\n",
            "**Breakdown by issue type:**",
        ]
        for g in grouped.values():
            lines.append(
                f"- **{g['label']}**: {g['total']} ({g['auto_fixable']} auto-fixable, {g['manual_review']} manual check)"
            )
        if auto_fixable:
            lines.append(
                "\nWould you like me to prepare a preview of the recommended fixes or explain the manual items?"
            )
        msg = "\n".join(lines)

    return {
        "tool": "get_financial_health_summary",
        "kind": "financial_health_summary",
        "counts": {
            "open": len(items),
            "auto_fixable": len(auto_fixable),
            "manual_review": len(manual_review),
            "applied": applied_count,
            "dismissed": dismissed_count,
        },
        "groups": list(grouped.values()),
        "findings": preview_items,
        "context_refs": {
            "listed_finding_ids": [str(f.id) for f in items],
            "skipped_finding_ids": [str(f.id) for f in manual_review],
        },
        "follow_up_suggestions": (
            [
                "Apply all recommended changes.",
                "What issues did you find?",
                "Explain why some items need manual review.",
            ]
            if auto_fixable
            else (["What issues did you find?", "Show my expenses for this month."] if items else ["Show my expenses for this month."])
        ),
        "message": msg,
    }


def tool_list_open_audit_findings(db: Session, *, args: dict[str, Any]) -> dict[str, Any]:
    limit = min(max(int(args.get("limit") or 15), 1), 50)
    items, acct_map, txn_map = _load_open_findings(
        db,
        account_name=args.get("account_name"),
        finding_type=args.get("finding_type"),
        severity=args.get("severity"),
        auto_fixable_only=bool(args.get("auto_fixable_only", False)),
    )
    shown = [
        _finding_summary_dict(f, index=i + 1, acct_map=acct_map, txn_map=txn_map)
        for i, f in enumerate(items[:limit])
    ]
    auto_cnt = sum(1 for f in items if _is_auto_fixable(f))
    manual_cnt = len(items) - auto_cnt

    if not items:
        msg = "There are no open Financial Health issues matching your request."
    else:
        lines = [
            f"### Open Financial Health Issues ({len(items)} total)\n",
            f"**{auto_cnt}** can be safely auto-fixed, and **{manual_cnt}** require manual review.\n",
        ]
        for s in shown[:8]:
            badge = "Auto-fixable" if s["can_auto_fix"] else "Manual check"
            amt = f"Rs. {s['transaction']['amount']}" if s.get("transaction") else "—"
            desc = s["transaction"]["description"] if s.get("transaction") else s["title"]
            lines.append(f"{s['index']}. **{s['human_type']}** ({badge}) — {desc} ({amt})")
        if len(items) > 8:
            lines.append(f"\n_Showing top {len(shown)} items below. You can ask to fix specific items (e.g. \"fix the first three\") or apply all recommended changes._")
        msg = "\n".join(lines)

    return {
        "tool": "list_open_audit_findings",
        "kind": "audit_finding_list",
        "total_count": len(items),
        "auto_fixable_count": auto_cnt,
        "manual_review_count": manual_cnt,
        "findings": shown,
        "context_refs": {
            "listed_finding_ids": [str(f.id) for f in items],
            "skipped_finding_ids": [str(f.id) for f in items if not _is_auto_fixable(f)],
        },
        "follow_up_suggestions": (
            ["Apply all recommended changes.", "Fix the first three.", "Why didn't you fix the others?"]
            if auto_cnt
            else ["Explain the first issue."]
        ),
        "message": msg,
    }


def tool_get_audit_finding_details(
    db: Session,
    *,
    args: dict[str, Any],
    context_refs: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    finding = _resolve_finding_from_args(db, args, context_refs=context_refs)
    if not finding:
        return {
            "tool": "get_audit_finding_details",
            "kind": "no_changes",
            "message": "I couldn't identify which Financial Health issue you meant. Would you like me to list your open issues first?",
        }
    acct_map = _account_map(db)
    txn_ids = [tid for tid in (finding.transaction_id, finding.related_transaction_id) if tid]
    for cid in (finding.proposed_patch or {}).get("candidate_ids") or []:
        try:
            txn_ids.append(uuid.UUID(str(cid)))
        except ValueError:
            pass
    txn_map = (
        {t.id: t for t in db.query(Transaction).filter(Transaction.id.in_(txn_ids)).all()}
        if txn_ids
        else {}
    )
    summary = _finding_summary_dict(finding, index=int(args.get("ordinal_index") or 1), acct_map=acct_map, txn_map=txn_map)
    candidates = [
        audit_service.summarize_transaction_for_ui(txn_map[uuid.UUID(str(cid))], acct_map)
        for cid in ((finding.proposed_patch or {}).get("candidate_ids") or [])
        if str(cid) and uuid.UUID(str(cid)) in txn_map
    ]
    candidates = [c for c in candidates if c is not None]

    txn_desc = summary["transaction"]["description"] if summary.get("transaction") else finding.title
    msg_lines = [
        f"### {summary['human_type']}",
        f"- **Affected transaction:** {txn_desc}",
        f"- **Severity:** {finding.severity.title()} · **Auto-fixable:** {'Yes (reversible)' if summary['can_auto_fix'] else 'No (manual check required)'}",
        f"- **Details:** {finding.explanation}",
    ]
    if not summary["can_auto_fix"] and summary["manual_reason"]:
        msg_lines.append(f"- **Why manual review is required:** {summary['manual_reason']}")

    return {
        "tool": "get_audit_finding_details",
        "kind": "audit_finding_detail",
        "finding": summary,
        "candidate_transactions": candidates,
        "follow_up_suggestions": (
            [f"Preview fix for this issue", "Apply all recommended changes."]
            if summary["can_auto_fix"]
            else ["Show open Financial Health issues."]
        ),
        "message": "\n".join(msg_lines),
    }


def tool_explain_audit_finding(
    db: Session,
    *,
    args: dict[str, Any],
    context_refs: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    explain_skipped = bool(args.get("explain_skipped", False)) or bool(args.get("explain_manual_only", False))
    skipped_ids = (context_refs or {}).get("skipped_finding_ids") or []

    if explain_skipped or (not args.get("finding_id") and not args.get("ordinal_index")):
        if skipped_ids:
            uuids = [uuid.UUID(str(x)) for x in skipped_ids]
            findings = db.query(AuditFinding).filter(AuditFinding.id.in_(uuids)).all()
        else:
            all_items, _, _ = _load_open_findings(db)
            findings = [f for f in all_items if not _is_auto_fixable(f)]

        if not findings:
            return {
                "tool": "explain_audit_finding",
                "kind": "explanation",
                "message": "There are no remaining manual-only or skipped issues right now.",
            }

        lines = [
            f"### Why {len(findings)} Item{'s Were' if len(findings) != 1 else ' Was'} Not Auto-Fixed\n",
            "FinTrack refuses to guess when a change could corrupt your balances or merge the wrong transaction:\n",
        ]
        for idx, f in enumerate(findings[:10], start=1):
            lines.append(f"{idx}. **{_human_finding_label(f.finding_type)}** — {f.title}\n   - {_explain_why_manual(f)}")
        return {
            "tool": "explain_audit_finding",
            "kind": "explanation",
            "findings_count": len(findings),
            "follow_up_suggestions": ["What issues did you find?", "Show my Financial Health summary."],
            "message": "\n".join(lines),
        }

    return tool_get_audit_finding_details(db, args=args, context_refs=context_refs)


# ── Read-Only Financial Analyst Tools ────────────────────────────────────────


def _merge_page_ctx_with_args(
    args: dict[str, Any], page_context: Optional[dict[str, Any]]
) -> dict[str, Any]:
    merged = dict(page_context or {})
    if args.get("date_from") or args.get("date_to") or args.get("period"):
        df, dt, _ = _resolve_date_period(args.get("period"), args.get("date_from"), args.get("date_to"))
        if df:
            merged["date_from"] = df.isoformat()
        if dt:
            merged["date_to"] = dt.isoformat()
        merged.pop("year", None)
        merged.pop("month", None)
        merged["all_time"] = False
    if args.get("year"):
        merged["year"] = args["year"]
    if args.get("month"):
        merged["month"] = args["month"]
    if args.get("account_id"):
        merged["account_id"] = args["account_id"]
    if args.get("category"):
        merged["category"] = args["category"]
    return merged


def _reliability_footer(ctx: dict[str, Any]) -> str:
    warnings = ctx["financial_health"]["reliability_warnings"]
    if not warnings:
        return ""
    lines = ["\n**Data Reliability Note:**"]
    for w in warnings:
        lines.append(f"- {w}")
    return "\n".join(lines)


def _fmt_rs(val: Any) -> str:
    return financial_context_service._fmt_rs(val)


def tool_analyze_financial_overview(
    db: Session,
    *,
    args: dict[str, Any],
    page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    merged_ctx = _merge_page_ctx_with_args(args, page_context)
    ctx = financial_context_service.build_financial_context(db, raw_page_context=merged_ctx)
    s = ctx["summary"]
    prev = ctx["previous_period"]
    plan = ctx["plan_comparison"]
    rec = ctx["recurring"]
    cats = ctx["categories"][:4]

    lines = [f"### Financial Summary ({ctx['period_label']})\n"]
    lines.append(
        f"- **Actual Income:** {_fmt_rs(s['total_income'])} · **Actual Expenses:** {_fmt_rs(s['total_spending'])} *(excluding internal transfers)*"
    )
    sav_rate_txt = f"{s['savings_rate']}%" if s["savings_rate"] is not None else "N/A"
    lines.append(f"- **Net Savings:** {_fmt_rs(s['savings'])} (**Savings rate:** {sav_rate_txt})")
    lines.append(f"- **Latest Combined Balance:** {_fmt_rs(ctx['accounts']['total_balance'])}")

    if prev["total_spending"] > 0 and prev["spending_delta_pct"] is not None:
        direction = "up" if prev["spending_delta"] > 0 else "down"
        lines.append(
            f"- **Compared with previous period:** Spending is {direction} **{abs(prev['spending_delta_pct'])}%** ({_fmt_rs(abs(prev['spending_delta']))})."
        )

    if plan.get("available"):
        planned_cons = financial_context_service._d(plan.get("planned_consumption"))
        actual_cons = financial_context_service._d(plan.get("actual_consumption"))
        util = plan.get("budget_utilization")
        util_txt = f"{util:.1f}%" if util is not None else "N/A"
        lines.append(
            f"- **Financial Plan:** Consumed {_fmt_rs(actual_cons)} of {_fmt_rs(planned_cons)} planned ({util_txt} overall utilization)."
        )

    if s.get("projected_month_spending_estimate") is not None:
        lines.append(
            f"- **Estimated Month-End Spending *(projection based on {ctx['days_elapsed']}/{ctx['days_in_month']} days)*:** {_fmt_rs(s['projected_month_spending_estimate'])}"
        )

    if cats:
        top_str = ", ".join(f"{c['category']} ({_fmt_rs(c['amount'])})" for c in cats[:3])
        lines.append(f"- **Top Categories:** {top_str}")

    if rec["estimated_upcoming_total"] > 0:
        lines.append(
            f"- **Estimated Upcoming Recurring Bills:** ~{_fmt_rs(rec['estimated_upcoming_total'])} across {len(rec['upcoming_commitments'])} expected item(s)."
        )

    footer = _reliability_footer(ctx)
    if footer:
        lines.append(footer)

    return {
        "tool": "analyze_financial_overview",
        "kind": "financial_analysis",
        "period_label": ctx["period_label"],
        "metrics": [
            {"label": "Actual Income", "value": f"{s['total_income']:.2f}", "note": "Actual"},
            {"label": "Actual Expenses", "value": f"{s['total_spending']:.2f}", "note": "Actual"},
            {"label": "Net Savings", "value": f"{s['savings']:.2f}", "note": f"Rate: {sav_rate_txt}"},
            {"label": "Latest Balance", "value": f"{ctx['accounts']['total_balance']:.2f}", "note": "Verified"},
        ],
        "categories": [
            {"category": c["category"], "total": f"{c['amount']:.2f}", "percentage": c["percentage"]}
            for c in ctx["categories"][:8]
        ],
        "follow_up_suggestions": [
            "Analyse my financial plan.",
            "Compare my spending this month with last month.",
            "Where am I spending unnecessarily?",
            "What should I focus on next month?",
        ],
        "message": "\n".join(lines),
    }


def tool_analyze_financial_plan(
    db: Session,
    *,
    args: dict[str, Any],
    page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    merged_ctx = _merge_page_ctx_with_args(args, page_context)
    if (
        page_context
        and page_context.get("all_time")
        and not any(args.get(key) for key in ("period", "date_from", "date_to", "year", "month"))
    ):
        today = date.today()
        merged_ctx.update({
            "all_time": False,
            "year": today.year,
            "month": today.month,
            "date_from": today.replace(day=1).isoformat(),
            "date_to": today.isoformat(),
        })
    ctx = financial_context_service.build_financial_context(db, raw_page_context=merged_ctx)
    plan = ctx["plan_comparison"]
    alerts = ctx["budget_alerts"]

    if not plan.get("available"):
        s = ctx["summary"]
        return {
            "tool": "analyze_financial_plan",
            "kind": "financial_analysis",
            "period_label": ctx["period_label"],
            "metrics": [
                {"label": "Actual Income", "value": f"{s['total_income']:.2f}", "note": "Actual"},
                {"label": "Actual Expenses", "value": f"{s['total_spending']:.2f}", "note": "Actual"},
            ],
            "follow_up_suggestions": ["How am I doing financially this month?", "Which spending categories should I review?"],
            "message": (
                f"No saved **Monthly Financial Plan** exists for **{ctx['period_label']}**.\n\n"
                f"Your actual income so far is **{_fmt_rs(s['total_income'])}** and actual spending is **{_fmt_rs(s['total_spending'])}**. "
                "You can create a plan on the **Monthly Plan** page to track category budgets and savings targets."
                + _reliability_footer(ctx)
            ),
        }

    planned_cons = financial_context_service._d(plan["planned_consumption"])
    actual_cons = financial_context_service._d(plan["actual_consumption"])
    remaining = planned_cons - actual_cons
    util = plan.get("budget_utilization")

    lines = [f"### Financial Plan Analysis ({ctx['period_label']})\n"]
    lines.append(
        f"- **Income:** Actual {_fmt_rs(plan['actual_income'])} vs Planned {_fmt_rs(plan['expected_income'])}"
    )
    lines.append(
        f"- **Consumption Spending:** Actual {_fmt_rs(actual_cons)} vs Planned {_fmt_rs(planned_cons)} "
        f"(**Remaining:** {_fmt_rs(remaining)})"
    )
    if util is not None:
        lines.append(f"- **Overall Plan Utilisation:** {util:.1f}%")
    lines.append(
        f"- **Planned Saving:** {_fmt_rs(plan['planned_saving'])} · **Actual Remaining Cash Flow:** {_fmt_rs(plan['actual_remaining'])}"
    )

    if ctx["summary"].get("projected_month_spending_estimate") is not None:
        proj = ctx["summary"]["projected_month_spending_estimate"]
        on_track = "within" if proj <= planned_cons else "above"
        lines.append(
            f"- **Budget Pace *(Estimate)*:** At your current daily pace, projected month-end spending is ~{_fmt_rs(proj)} ({on_track} your {_fmt_rs(planned_cons)} consumption budget)."
        )

    if alerts["over_budget"]:
        over_txt = ", ".join(
            f"{c['category']} (+{_fmt_rs(abs(financial_context_service._d(c['difference'])))})"
            for c in alerts["over_budget"][:4]
        )
        lines.append(f"- **Over Plan:** {over_txt}")
    if alerts["near_limit"]:
        near_txt = ", ".join(f"{c['category']} ({c['utilization']:.0f}%)" for c in alerts["near_limit"][:4])
        lines.append(f"- **Approaching Limit (>=80%):** {near_txt}")
    if alerts["unplanned"]:
        unpl_txt = ", ".join(f"{c['category']} ({_fmt_rs(c['actual'])})" for c in alerts["unplanned"][:4])
        lines.append(f"- **Unplanned Categories:** {unpl_txt}")

    footer = _reliability_footer(ctx)
    if footer:
        lines.append(footer)

    plan_rows = [
        {
            "category": c["category"],
            "planned": f"{financial_context_service._d(c['planned']):.2f}",
            "actual": f"{financial_context_service._d(c['actual']):.2f}",
            "remaining": f"{financial_context_service._d(c['difference']):.2f}",
            "utilization": round(c["utilization"], 1) if c.get("utilization") is not None else None,
            "status": c["status"],
        }
        for c in (plan.get("categories") or [])[:12]
    ]

    return {
        "tool": "analyze_financial_plan",
        "kind": "plan_analysis",
        "period_label": ctx["period_label"],
        "metrics": [
            {"label": "Planned Spending", "value": f"{planned_cons:.2f}", "note": "Plan"},
            {"label": "Actual Spending", "value": f"{actual_cons:.2f}", "note": "Actual"},
            {"label": "Remaining Budget", "value": f"{remaining:.2f}", "note": "Remaining"},
            {"label": "Actual Saving", "value": f"{financial_context_service._d(plan['actual_remaining']):.2f}", "note": "Actual"},
        ],
        "plan_categories": plan_rows,
        "follow_up_suggestions": [
            "Where am I spending unnecessarily?",
            "Compare my spending this month with last month.",
            "What should I focus on next month?",
        ],
        "message": "\n".join(lines),
    }


def tool_compare_spending_periods(
    db: Session,
    *,
    args: dict[str, Any],
    page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    merged_ctx = _merge_page_ctx_with_args(args, page_context)
    if (
        page_context
        and page_context.get("all_time")
        and not any(args.get(key) for key in ("period", "date_from", "date_to"))
    ):
        today = date.today()
        merged_ctx.update({
            "all_time": False,
            "date_from": today.replace(day=1).isoformat(),
            "date_to": today.isoformat(),
        })
    ctx = financial_context_service.build_financial_context(db, raw_page_context=merged_ctx)
    s = ctx["summary"]
    prev = ctx["previous_period"]
    changes = ctx["category_changes"]

    lines = [f"### Period Comparison ({ctx['period_label']})\n"]
    lines.append(f"- **Current Actual Spending:** {_fmt_rs(s['total_spending'])}")
    lines.append(f"- **Previous Equivalent Period Spending:** {_fmt_rs(prev['total_spending'])}")
    if prev["spending_delta_pct"] is not None:
        word = "increased" if prev["spending_delta"] > 0 else "decreased"
        lines.append(
            f"- **Net Change:** Spending {word} by **{_fmt_rs(abs(prev['spending_delta']))}** ({abs(prev['spending_delta_pct'])}%)."
        )

    increases = [c for c in changes if financial_context_service._d(c["difference"]) > 0][:4]
    decreases = [c for c in changes if financial_context_service._d(c["difference"]) < 0][:3]
    if increases:
        lines.append("\n**Main Drivers of Higher Spending:**")
        for c in increases:
            lines.append(
                f"- **{c['category']}**: +{_fmt_rs(c['difference'])} (now {_fmt_rs(c['current'])} vs {_fmt_rs(c['previous'])})"
            )
    if decreases:
        lines.append("\n**Categories Where Spending Dropped:**")
        for c in decreases:
            lines.append(
                f"- **{c['category']}**: -{_fmt_rs(abs(financial_context_service._d(c['difference'])))} (now {_fmt_rs(c['current'])})"
            )

    footer = _reliability_footer(ctx)
    if footer:
        lines.append(footer)

    return {
        "tool": "compare_spending_periods",
        "kind": "financial_analysis",
        "period_label": ctx["period_label"],
        "metrics": [
            {"label": "Current Spending", "value": f"{s['total_spending']:.2f}", "note": "Actual"},
            {"label": "Previous Spending", "value": f"{prev['total_spending']:.2f}", "note": "Actual"},
            {"label": "Difference", "value": f"{prev['spending_delta']:.2f}", "note": f"{prev['spending_delta_pct'] or 0}%"},
        ],
        "follow_up_suggestions": [
            "Which spending categories should I review?",
            "What are my largest recurring expenses?",
            "Analyse my financial plan.",
        ],
        "message": "\n".join(lines),
    }


def tool_analyze_savings_and_cashflow(
    db: Session,
    *,
    args: dict[str, Any],
    page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    merged_ctx = _merge_page_ctx_with_args(args, page_context)
    ctx = financial_context_service.build_financial_context(db, raw_page_context=merged_ctx)
    s = ctx["summary"]
    prev = ctx["previous_period"]
    plan = ctx["plan_comparison"]

    lines = [f"### Savings & Cash Flow ({ctx['period_label']})\n"]
    sav_rate_txt = f"{s['savings_rate']}%" if s["savings_rate"] is not None else "N/A (no recorded income yet)"
    lines.append(f"- **Net Savings / Cash Flow:** **{_fmt_rs(s['savings'])}** (**Savings Rate:** {sav_rate_txt})")
    lines.append(f"- **Actual Income:** {_fmt_rs(s['total_income'])} · **Actual Expenses:** {_fmt_rs(s['total_spending'])}")
    if s["internal_transfers"] > 0:
        lines.append(f"- **Internal Transfers Excluded:** {_fmt_rs(s['internal_transfers'])} *(kept out of income/spending)*")

    if prev["savings_rate"] is not None and prev["savings_rate_delta"] is not None:
        trend_word = "improved" if prev["savings_rate_delta"] >= 0 else "decreased"
        lines.append(
            f"- **Savings Rate Trend:** {trend_word} by {abs(prev['savings_rate_delta'])} percentage points vs previous period ({prev['savings_rate']}%)."
        )

    if plan.get("available"):
        lines.append(f"- **Planned Saving Target:** {_fmt_rs(plan['planned_saving'])}")

    footer = _reliability_footer(ctx)
    if footer:
        lines.append(footer)

    return {
        "tool": "analyze_savings_and_cashflow",
        "kind": "financial_analysis",
        "period_label": ctx["period_label"],
        "metrics": [
            {"label": "Actual Income", "value": f"{s['total_income']:.2f}", "note": "Actual"},
            {"label": "Actual Spending", "value": f"{s['total_spending']:.2f}", "note": "Actual"},
            {"label": "Net Savings", "value": f"{s['savings']:.2f}", "note": f"Rate: {sav_rate_txt}"},
        ],
        "follow_up_suggestions": [
            "How am I doing financially this month?",
            "Where am I spending unnecessarily?",
            "What should I focus on next month?",
        ],
        "message": "\n".join(lines),
    }


def tool_analyze_recurring_and_fixed_expenses(
    db: Session,
    *,
    args: dict[str, Any],
    page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    merged_ctx = _merge_page_ctx_with_args(args, page_context)
    ctx = financial_context_service.build_financial_context(db, raw_page_context=merged_ctx)
    rec = ctx["recurring"]

    lines = [f"### Fixed, Variable & Recurring Expenses ({ctx['period_label']})\n"]
    lines.append(
        f"- **Estimated Fixed / Recurring Spending:** {_fmt_rs(rec['fixed_spending'])} · **Variable Spending:** {_fmt_rs(rec['variable_spending'])}"
    )

    if rec["recurring_items"]:
        lines.append("\n**Largest Detected Recurring Expenses *(from multi-month history)*:**")
        for r in rec["recurring_items"][:6]:
            tag = "Fixed" if r["is_fixed"] else "Recurring Variable"
            lines.append(
                f"- **{r['name']}** ({r['category']}, {tag}): avg **{_fmt_rs(r['average_amount'])}** ({r['months_count']} months, last {_fmt_rs(r['last_amount'])} on {r['last_date']})"
            )
    else:
        lines.append("\nNo multi-month recurring expenses were detected across the past 120 days.")

    if rec["upcoming_commitments"]:
        lines.append("\n**Estimated Upcoming Recurring Commitments *(not yet paid this month)*:**")
        for u in rec["upcoming_commitments"][:5]:
            lines.append(f"- **{u['name']}**: ~{_fmt_rs(u['estimated_amount'])} (last paid {u['last_paid_date']})")

    footer = _reliability_footer(ctx)
    if footer:
        lines.append(footer)

    return {
        "tool": "analyze_recurring_and_fixed_expenses",
        "kind": "financial_analysis",
        "period_label": ctx["period_label"],
        "metrics": [
            {"label": "Fixed Recurring", "value": f"{rec['fixed_spending']:.2f}", "note": "Estimate"},
            {"label": "Variable Spending", "value": f"{rec['variable_spending']:.2f}", "note": "Actual"},
            {"label": "Upcoming Bills (Est.)", "value": f"{rec['estimated_upcoming_total']:.2f}", "note": "Estimate"},
        ],
        "follow_up_suggestions": [
            "Can I stay within my monthly budget?",
            "How am I doing financially this month?",
            "Where am I spending unnecessarily?",
        ],
        "message": "\n".join(lines),
    }


def tool_analyze_spending_opportunities(
    db: Session,
    *,
    args: dict[str, Any],
    page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    merged_ctx = _merge_page_ctx_with_args(args, page_context)
    ctx = financial_context_service.build_financial_context(db, raw_page_context=merged_ctx)
    alerts = ctx["budget_alerts"]
    cats = ctx["categories"]
    changes = [c for c in ctx["category_changes"] if financial_context_service._d(c["difference"]) > 0]
    health = ctx["financial_health"]

    lines = [f"### Categories to Review & Next-Month Focus ({ctx['period_label']})\n"]

    found_any = False
    if alerts["over_budget"]:
        found_any = True
        lines.append("**1. Categories Exceeding Your Financial Plan:**")
        for c in alerts["over_budget"][:4]:
            over_by = abs(financial_context_service._d(c["difference"]))
            lines.append(f"- **{c['category']}**: {_fmt_rs(c['actual'])} spent vs {_fmt_rs(c['planned'])} planned (**+{_fmt_rs(over_by)} over**)")

    if alerts["unplanned"]:
        found_any = True
        lines.append("\n**2. Unplanned Spending Categories:**")
        for c in alerts["unplanned"][:4]:
            lines.append(f"- **{c['category']}**: {_fmt_rs(c['actual'])} spent without a budget allocation")

    if changes:
        found_any = True
        lines.append("\n**3. Largest Increases vs Previous Period:**")
        for c in changes[:3]:
            lines.append(f"- **{c['category']}**: up +{_fmt_rs(c['difference'])} to {_fmt_rs(c['current'])}")

    uncat = next((c for c in cats if c["category"] in ("Uncategorized", "Uncategorised", "Other")), None)
    if uncat or health["unknown_transaction_count"] > 0:
        found_any = True
        lines.append(
            f"\n**4. Uncategorised Spending:** {health['unknown_transaction_count']} unknown transaction(s)"
            + (f" and {_fmt_rs(uncat['amount'])} in {uncat['category']}" if uncat else "")
            + " — reviewing these on the **Transactions** or **Financial Health Check** page will sharpen next month's breakdown."
        )

    if not found_any:
        top3 = cats[:3]
        if top3:
            lines.append("Your spending is currently within planned limits. Your highest-volume discretionary categories to watch are:")
            for c in top3:
                lines.append(f"- **{c['category']}**: {_fmt_rs(c['amount'])} ({c['percentage']}% of total spending)")
        else:
            lines.append("No spending anomalies or overspending patterns were detected in this period.")

    footer = _reliability_footer(ctx)
    if footer:
        lines.append(footer)

    return {
        "tool": "analyze_spending_opportunities",
        "kind": "financial_analysis",
        "period_label": ctx["period_label"],
        "categories": [
            {"category": c["category"], "total": f"{c['amount']:.2f}", "percentage": c["percentage"]}
            for c in cats[:8]
        ],
        "follow_up_suggestions": [
            "Analyse my financial plan.",
            "What are my largest recurring expenses?",
            "Show me all uncategorised transactions.",
        ],
        "message": "\n".join(lines),
    }


def tool_preview_audit_correction(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
    context_refs: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    finding = _resolve_finding_from_args(db, args, context_refs=context_refs)
    if not finding:
        return {
            "tool": "preview_audit_correction",
            "kind": "no_changes",
            "message": "I couldn't find that specific Financial Health issue. Ask me to list open issues first so we can select the right one.",
        }
    if not _is_auto_fixable(finding):
        return {
            "tool": "preview_audit_correction",
            "kind": "explanation",
            "message": f"**{_human_finding_label(finding.finding_type)}** cannot be safely auto-applied:\n\n- {_explain_why_manual(finding)}",
        }

    prev = audit_service.preview_finding(db, finding.id)
    preview_snap = {
        "summary_title": f"Fix {_human_finding_label(finding.finding_type)}: {finding.title}",
        "before_transactions": prev["before_transactions"],
        "after_transactions": prev["after_transactions"],
        "deleted_transaction_ids": prev["deleted_transaction_ids"],
        "human_impacts": prev["human_impacts"],
    }
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="APPLY_RECONCILIATION",
        target_ids=[str(finding.id)],
        params={"finding_ids": [str(finding.id)]},
        preview_snapshot=preview_snap,
    )
    return {
        "tool": "preview_audit_correction",
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": "APPLY_RECONCILIATION",
        "title": preview_snap["summary_title"],
        "before_transactions": prev["before_transactions"][:25],
        "after_transactions": prev["after_transactions"][:25],
        "deleted_transaction_ids": prev["deleted_transaction_ids"],
        "human_impacts": prev["human_impacts"],
        "total_affected": 1,
        "message": f"I prepared a preview for **{_human_finding_label(finding.finding_type)}**. Review the impact below and confirm when ready.",
    }


def tool_preview_bulk_audit_corrections(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
    context_refs: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    all_open, acct_map, txn_map = _load_open_findings(
        db,
        account_name=args.get("account_name"),
        finding_type=args.get("finding_type"),
    )
    if not all_open:
        return {
            "tool": "preview_bulk_audit_corrections",
            "kind": "no_changes",
            "message": "Your Financial Health checklist has **0 open issues** right now — nothing needs fixing.",
        }

    # Resolve target candidate list: explicit IDs, ordinal indices, first_n count, or all recommended
    open_by_id = {str(f.id): f for f in all_open}
    requested_findings: list[AuditFinding] = []
    explicit_ids = args.get("finding_ids") or []
    indices = args.get("indices") or []
    count_limit = args.get("count")
    listed_ids = (context_refs or {}).get("listed_finding_ids") or []

    if explicit_ids:
        for fid in explicit_ids:
            if str(fid) in open_by_id:
                requested_findings.append(open_by_id[str(fid)])
    elif indices:
        source_pool = [open_by_id[str(fid)] for fid in listed_ids if str(fid) in open_by_id] or all_open
        for idx_1 in indices:
            pos = int(idx_1) - 1
            if 0 <= pos < len(source_pool):
                requested_findings.append(source_pool[pos])
    elif count_limit is not None:
        n = max(1, int(count_limit))
        fixable_pool = [
            open_by_id[str(fid)]
            for fid in listed_ids
            if str(fid) in open_by_id and _is_auto_fixable(open_by_id[str(fid)])
        ] or [f for f in all_open if _is_auto_fixable(f)]
        requested_findings = fixable_pool[:n]
    else:
        requested_findings = all_open

    # Separate valid auto-fixable findings from manual-review and conflicting patches
    eligible_ids: list[uuid.UUID] = []
    manual_skipped: list[AuditFinding] = []
    conflict_skipped: list[AuditFinding] = []
    claimed_txns: set[uuid.UUID] = set()

    for f in requested_findings:
        if not _is_auto_fixable(f):
            manual_skipped.append(f)
            continue

        touched: set[uuid.UUID] = set()
        if f.transaction_id:
            touched.add(f.transaction_id)
        if f.related_transaction_id:
            touched.add(f.related_transaction_id)
        patch = f.proposed_patch or {}
        for k in ("consolidate_gmail_id", "remove_duplicate_id", "surviving_transaction_id", "debit_transaction_id", "credit_transaction_id"):
            if patch.get(k):
                try:
                    touched.add(uuid.UUID(str(patch[k])))
                except ValueError:
                    pass

        if touched & claimed_txns:
            conflict_skipped.append(f)
            continue
        claimed_txns.update(touched)
        eligible_ids.append(f.id)

    # Also capture any remaining open manual-only items outside the requested slice for "why didn't you fix the others?"
    all_skipped_ids = [str(f.id) for f in all_open if f.id not in eligible_ids]

    if not eligible_ids:
        lines = [
            f"I checked **{len(all_open)} open Financial Health issue(s)**, and none can be safely auto-applied right now:\n"
        ]
        for f in manual_skipped[:6]:
            lines.append(f"- **{_human_finding_label(f.finding_type)}**: {_explain_why_manual(f)}")
        return {
            "tool": "preview_bulk_audit_corrections",
            "kind": "explanation",
            "context_refs": {
                "listed_finding_ids": [str(f.id) for f in all_open],
                "skipped_finding_ids": all_skipped_ids,
            },
            "follow_up_suggestions": ["What issues did you find?", "Show my Financial Health summary."],
            "message": "\n".join(lines),
        }

    bp = audit_service.bulk_preview_findings(db, eligible_ids)
    valid_ids = bp["finding_ids"]
    if not valid_ids:
        return {
            "tool": "preview_bulk_audit_corrections",
            "kind": "explanation",
            "context_refs": {
                "listed_finding_ids": [str(f.id) for f in all_open],
                "skipped_finding_ids": all_skipped_ids,
            },
            "message": "The matching checklist items require manual investigation before they can be modified.",
        }

    preview_snap = {
        "summary_title": f"Apply {len(valid_ids)} Financial Health correction(s)",
        "before_transactions": bp["before_transactions"],
        "after_transactions": bp["after_transactions"],
        "deleted_transaction_ids": bp["deleted_transaction_ids"],
        "human_impacts": bp["human_impacts"],
    }
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="APPLY_RECONCILIATION",
        target_ids=valid_ids,
        params={"finding_ids": valid_ids},
        preview_snapshot=preview_snap,
    )

    msg_lines = [
        f"### Recommended Financial Health Corrections ({len(valid_ids)} Ready)\n",
        f"I reviewed your **Financial Health Checklist** ({len(all_open)} open issue(s) found) and prepared a validated preview for **{len(valid_ids)} safe correction(s)**:\n",
    ]
    for line in bp["human_impacts"]:
        msg_lines.append(f"- {line}")

    other_count = len(manual_skipped) + len(conflict_skipped) + len(bp.get("skipped") or [])
    if other_count > 0:
        msg_lines.append(
            f"\n**{other_count} other issue(s)** were intentionally left out because they require manual verification or touch the same transaction as an earlier fix. Confirm below to apply these {len(valid_ids)} changes."
        )
    else:
        msg_lines.append("\nAll open issues are covered. Review the affected records below and confirm to apply.")

    return {
        "tool": "preview_bulk_audit_corrections",
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": "APPLY_RECONCILIATION",
        "title": preview_snap["summary_title"],
        "before_transactions": bp["before_transactions"][:25],
        "after_transactions": bp["after_transactions"][:25],
        "deleted_transaction_ids": bp["deleted_transaction_ids"],
        "human_impacts": bp["human_impacts"],
        "total_affected": len(valid_ids),
        "skipped": bp.get("skipped", []),
        "context_refs": {
            "listed_finding_ids": [str(f.id) for f in all_open],
            "skipped_finding_ids": all_skipped_ids,
        },
        "follow_up_suggestions": (
            ["Why didn't you fix the others?"] if other_count > 0 else []
        ),
        "message": "\n".join(msg_lines),
    }


def tool_get_correction_history(
    db: Session, *, args: dict[str, Any], actor_user_id: str
) -> dict[str, Any]:
    limit = min(max(int(args.get("limit") or 10), 1), 30)
    q = db.query(AuditRevision)
    if actor_user_id != "local-development-user":
        q = q.filter(AuditRevision.applied_by == actor_user_id)
    revs = q.order_by(AuditRevision.applied_at.desc()).limit(limit).all()

    if not revs:
        return {
            "tool": "get_correction_history",
            "kind": "correction_history",
            "revisions": [],
            "message": "No corrections have been applied yet.",
        }

    items: list[dict[str, Any]] = []
    lines = ["### Recent Correction History\n"]
    for i, r in enumerate(revs, start=1):
        title = (r.before_snapshot or {}).get("summary_title") or r.action_type.replace("_", " ").title()
        status_label = "Applied" if r.status == "APPLIED" else "Undone"
        lines.append(f"{i}. **{title}** — *{status_label}* ({r.applied_at.strftime('%b %d, %H:%M') if r.applied_at else ''})")
        items.append({
            "index": i,
            "revision_id": str(r.id),
            "title": title,
            "action_type": r.action_type,
            "status": r.status,
            "applied_at": r.applied_at.isoformat() if r.applied_at else None,
        })

    return {
        "tool": "get_correction_history",
        "kind": "correction_history",
        "revisions": items,
        "context_refs": {
            "last_revision_ids": [str(r.id) for r in revs if r.status == "APPLIED"][:1],
        },
        "follow_up_suggestions": (
            ["Undo the changes."] if any(r.status == "APPLIED" for r in revs) else []
        ),
        "message": "\n".join(lines),
    }


def tool_preview_rollback(
    db: Session,
    *,
    args: dict[str, Any],
    conversation_id: uuid.UUID,
    actor_user_id: str,
    context_refs: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    q = db.query(AuditRevision).filter(AuditRevision.status == "APPLIED")
    if actor_user_id != "local-development-user":
        q = q.filter(AuditRevision.applied_by == actor_user_id)

    target_revs: list[AuditRevision] = []
    rev_id_raw = args.get("revision_id")
    ctx_rev_ids = (context_refs or {}).get("last_revision_ids") or []

    if rev_id_raw:
        rev = q.filter(AuditRevision.id == uuid.UUID(str(rev_id_raw))).first()
        if rev:
            target_revs = [rev]
    elif ctx_rev_ids and not args.get("latest_only"):
        uuids = [uuid.UUID(str(rid)) for rid in ctx_rev_ids]
        found = q.filter(AuditRevision.id.in_(uuids)).all()
        by_id = {str(r.id): r for r in found}
        target_revs = [by_id[str(rid)] for rid in reversed(ctx_rev_ids) if str(rid) in by_id]

    if not target_revs:
        latest = q.order_by(AuditRevision.applied_at.desc()).first()
        if latest:
            target_revs = [latest]

    if not target_revs:
        return {
            "tool": "preview_rollback",
            "kind": "no_changes",
            "message": "There are no applied corrections available to undo.",
        }

    acct_map = _account_map(db)
    before_ui: list[dict[str, Any]] = []
    after_ui: list[dict[str, Any]] = []
    titles: list[str] = []
    for rev in target_revs:
        b_raw = (rev.before_snapshot or {}).get("transactions") or []
        a_raw = (rev.after_snapshot or {}).get("transactions") or []
        before_ui.extend(audit_service._enrich_serialized_txns(a_raw, acct_map))
        after_ui.extend(audit_service._enrich_serialized_txns(b_raw, acct_map))
        titles.append((rev.before_snapshot or {}).get("summary_title") or rev.action_type.replace("_", " ").title())

    summary_title = (
        f"Undo {len(target_revs)} recent correction(s)"
        if len(target_revs) > 1
        else f"Undo correction: {titles[0]}"
    )
    human_impacts = [
        f"Restores {len(after_ui)} transaction record(s) across {len(target_revs)} correction(s) to their exact prior state",
        "Marks the revision(s) as Undone in Change History",
    ]
    preview_snap = {
        "summary_title": summary_title,
        "before_transactions": before_ui,
        "after_transactions": after_ui,
        "deleted_transaction_ids": [],
        "human_impacts": human_impacts,
    }
    rev_id_strs = [str(r.id) for r in target_revs]
    pending = _create_pending_action(
        db,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        action_type="UNDO_REVISION",
        target_ids=rev_id_strs,
        params={"revision_id": rev_id_strs[0], "revision_ids": rev_id_strs},
        preview_snapshot=preview_snap,
    )
    return {
        "tool": "preview_rollback",
        "kind": "write_preview",
        "pending_action_id": str(pending.id),
        "action_type": "UNDO_REVISION",
        "title": f"Preview: {summary_title}",
        "before_transactions": before_ui[:25],
        "after_transactions": after_ui[:25],
        "deleted_transaction_ids": [],
        "human_impacts": human_impacts,
        "total_affected": len(after_ui),
        "message": f"Ready to undo **{len(target_revs)} correction(s)**. Confirm below to restore your previous transaction state.",
    }


# ── Revalidation & Atomic Execution ──────────────────────────────────────────


def execute_confirmed_action(
    db: Session,
    *,
    pending: AssistantPendingAction,
    actor_user_id: str,
) -> dict[str, Any]:
    """Revalidate pending targets against current DB state, execute atomically, and record AuditRevision."""
    if not CONVERSATIONAL_WRITES_ENABLED:
        raise ValueError(
            "Conversational transaction edits and deletions are temporarily disabled. "
            "Please apply changes on the Financial Health Check or Transactions page."
        )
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
        open_matches = (
            db.query(AuditFinding)
            .filter(AuditFinding.id.in_(fids), AuditFinding.status.in_(("OPEN", "PREVIEWED")))
            .all()
        )
        if not open_matches:
            pending.status = "EXPIRED"
            db.commit()
            raise ValueError("These Financial Health findings were already resolved or changed. Please scan again.")
        res = audit_service.bulk_approve_findings(
            db, [f.id for f in open_matches], applied_by=actor_user_id
        )
        revision_ids = list(res["revision_ids"])
        if revision_ids:
            pending.executed_revision_id = uuid.UUID(revision_ids[0])
        summary_msg = (
            f"Applied **{res['applied_count']}** validated Financial Health correction{'s' if res['applied_count'] != 1 else ''}."
            + (
                f" ({len(res['skipped'])} item(s) could not be safely applied and remained open.)"
                if res.get("skipped")
                else ""
            )
        )

    elif action_type == "UNDO_REVISION":
        rev_ids_raw = params.get("revision_ids") or ([params["revision_id"]] if params.get("revision_id") else [])
        for rid_s in rev_ids_raw:
            rev_id = uuid.UUID(str(rid_s))
            existing_rev = db.query(AuditRevision).filter(AuditRevision.id == rev_id).first()
            if not existing_rev or (actor_user_id != "local-development-user" and existing_rev.applied_by != actor_user_id):
                raise PermissionError("Correction not found for the current user.")
            if existing_rev.status == "APPLIED":
                rb = audit_service.rollback_revision(db, rev_id)
                revision_ids.append(str(rb.id))
        if revision_ids:
            pending.executed_revision_id = uuid.UUID(revision_ids[0])
        summary_msg = (
            f"Undid **{len(revision_ids)}** correction{'s' if len(revision_ids) != 1 else ''}. Previous transaction values have been restored."
        )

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
    context_refs: Optional[dict[str, Any]] = None,
    page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Validate tool name, strip untrusted user_id args, and execute the controlled tool."""
    if tool_name not in ALLOWED_TOOL_NAMES:
        raise ValueError(f"Tool '{tool_name}' is not permitted.")

    # Never trust any user_id supplied by the LLM
    safe_args = {k: v for k, v in (args or {}).items() if k != "user_id"}

    if not CONVERSATIONAL_WRITES_ENABLED and tool_name in WRITE_PREVIEW_TOOLS:
        return {
            "tool": tool_name,
            "kind": "writes_disabled",
            "follow_up_suggestions": [
                "How am I doing financially this month?",
                "Analyse my financial plan.",
                "What Financial Health issues were found?",
            ],
            "message": (
                "Conversational transaction modifications, deletions, merges, and rollbacks are temporarily disabled in the AI Assistant.\n\n"
                "You can safely review and apply corrections from the **Financial Health Check** page (`/audit`) or edit transactions on the **Transactions** page (`/transactions`). "
                "I can still analyse your spending, budgets, plans, and Financial Health findings in read-only mode!"
            ),
        }

    if tool_name == "analyze_financial_overview":
        return tool_analyze_financial_overview(db, args=safe_args, page_context=page_context)
    if tool_name == "analyze_financial_plan":
        return tool_analyze_financial_plan(db, args=safe_args, page_context=page_context)
    if tool_name == "compare_spending_periods":
        return tool_compare_spending_periods(db, args=safe_args, page_context=page_context)
    if tool_name == "analyze_savings_and_cashflow":
        return tool_analyze_savings_and_cashflow(db, args=safe_args, page_context=page_context)
    if tool_name == "analyze_recurring_and_fixed_expenses":
        return tool_analyze_recurring_and_fixed_expenses(db, args=safe_args, page_context=page_context)
    if tool_name == "analyze_spending_opportunities":
        return tool_analyze_spending_opportunities(db, args=safe_args, page_context=page_context)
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
        return tool_preview_bulk_audit_corrections(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id, context_refs=context_refs
        )
    if tool_name == "preview_undo_last_correction":
        return tool_preview_rollback(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id, context_refs=context_refs
        )
    if tool_name == "get_financial_health_summary":
        return tool_get_financial_health_summary(db, args=safe_args)
    if tool_name == "list_open_audit_findings":
        return tool_list_open_audit_findings(db, args=safe_args)
    if tool_name == "get_audit_finding_details":
        return tool_get_audit_finding_details(db, args=safe_args, context_refs=context_refs)
    if tool_name == "explain_audit_finding":
        return tool_explain_audit_finding(db, args=safe_args, context_refs=context_refs)
    if tool_name == "preview_audit_correction":
        return tool_preview_audit_correction(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id, context_refs=context_refs
        )
    if tool_name == "preview_bulk_audit_corrections":
        return tool_preview_bulk_audit_corrections(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id, context_refs=context_refs
        )
    if tool_name == "get_correction_history":
        return tool_get_correction_history(db, args=safe_args, actor_user_id=actor_user_id)
    if tool_name == "preview_rollback":
        return tool_preview_rollback(
            db, args=safe_args, conversation_id=conversation_id, actor_user_id=actor_user_id, context_refs=context_refs
        )
    raise ValueError(f"Unhandled tool: {tool_name}")
