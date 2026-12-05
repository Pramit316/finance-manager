"""Central deterministic Financial Context Service.

Retrieves authoritative financial summaries, plan/budget comparisons, period
comparisons, recurring/fixed-vs-variable expenses, account balances, Financial
Health reliability warnings, and proactive insights exclusively from existing
Python/SQLAlchemy application services (`analytics`, `audit_service`, `MonthlyBudget`,
`Account`, `Transaction`).
"""

from __future__ import annotations

import re
import uuid
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.audit import AuditFinding
from app.models.budget import MonthlyBudget
from app.models.statement_import import ReconciliationStatus, StatementImport
from app.models.transaction import Transaction, TransactionKind
from app.services import analytics


_DIGITS_REF_RE = re.compile(r"\b\d+\b")
_WS_RE = re.compile(r"\s+")


def _d(val: Any) -> Decimal:
    if val is None:
        return Decimal("0.00")
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def _fmt_rs(val: Decimal | float | int | str | None, currency: str = "NPR") -> str:
    num = _d(val)
    prefix = "Rs." if currency in ("NPR", "", None) else currency
    if num < 0:
        return f"-{prefix} {abs(num):,.2f}"
    return f"{prefix} {num:,.2f}"


def _percentage(numerator: Decimal, denominator: Decimal) -> Optional[Decimal]:
    if denominator <= 0:
        return None
    return (numerator * Decimal("100") / denominator).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP
    )


def _parse_date_safe(val: Any) -> Optional[date]:
    if not val:
        return None
    if isinstance(val, date):
        return val
    try:
        return date.fromisoformat(str(val).strip()[:10])
    except ValueError:
        return None


def _parse_decimal_safe(val: Any, label: str) -> Optional[Decimal]:
    if val is None or str(val).strip() == "":
        return None
    try:
        result = Decimal(str(val).replace(",", "").strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid {label} in page context.") from exc
    if not result.is_finite():
        raise ValueError(f"Invalid {label} in page context.")
    return result


def _normalize_recurring_key(txn: Transaction) -> tuple[str, str]:
    """Return (stable_key, display_label) for recurring expense grouping."""
    if txn.merchant and txn.merchant.strip():
        label = txn.merchant.strip()
        return label.casefold(), label

    raw = (txn.description_clean or txn.description_raw or "").strip()
    cleaned = raw.split(",")[0].split("/")[0] if "/" in raw and len(raw.split("/")[0]) >= 4 else raw
    cleaned = _DIGITS_REF_RE.sub("", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip(" -_:/")
    if len(cleaned) < 3:
        cleaned = _WS_RE.sub(" ", raw)[:40].strip()
    return cleaned.casefold(), cleaned[:55] or "Recurring Charge"


def resolve_page_context(
    db: Session, raw_context: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """Validate and resolve page-aware context securely on the backend."""
    ctx = dict(raw_context or {})
    page = str(ctx.get("page") or "dashboard").strip().lower()
    if page not in {"dashboard", "budget", "transactions", "audit", "accounts", "imports", "assistant"}:
        page = "dashboard"

    today = date.today()
    year = ctx.get("year")
    month = ctx.get("month")
    try:
        year_int = int(year) if year is not None and str(year).strip() else None
        month_int = int(month) if month is not None and str(month).strip() else None
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid year or month in page context.") from exc
    if year_int is not None and not (1 <= year_int <= 9999):
        raise ValueError("Year must be between 1 and 9999.")
    if month_int is not None and not (1 <= month_int <= 12):
        raise ValueError("Month must be between 1 and 12.")

    df = _parse_date_safe(ctx.get("date_from"))
    dt = _parse_date_safe(ctx.get("date_to"))
    if ctx.get("date_from") and df is None:
        raise ValueError("Invalid start date in page context.")
    if ctx.get("date_to") and dt is None:
        raise ValueError("Invalid end date in page context.")

    all_time = bool(ctx.get("all_time")) and not (df or dt)

    # Match the dashboards' unbounded date-filter semantics rather than silently
    # narrowing an unfiltered Dashboard or Transactions view to the current month.
    if all_time:
        first_transaction_date = db.query(func.min(Transaction.transaction_date)).scalar()
        df = first_transaction_date or today
        dt = today
    elif year_int and month_int and not (df or dt):
        df = date(year_int, month_int, 1)
        dt = date(year_int, month_int, monthrange(year_int, month_int)[1])
    elif not df and not dt:
        df = date(today.year, today.month, 1)
        dt = today

    if df and not dt:
        dt = today
    if dt and not df:
        df = date(dt.year, dt.month, 1)

    assert df is not None and dt is not None
    if dt < df:
        raise ValueError("The page context end date must not precede its start date.")

    min_amount = _parse_decimal_safe(ctx.get("min_amount"), "minimum amount")
    max_amount = _parse_decimal_safe(ctx.get("max_amount"), "maximum amount")
    if min_amount is not None and max_amount is not None and min_amount > max_amount:
        raise ValueError("The page context minimum amount must not exceed its maximum amount.")

    # Validate account_id strictly against an active account in the application.
    validated_account_id: Optional[uuid.UUID] = None
    validated_account_name: Optional[str] = None
    raw_acct_id = ctx.get("account_id")
    if raw_acct_id:
        try:
            cand_uuid = uuid.UUID(str(raw_acct_id))
        except (ValueError, TypeError) as exc:
            raise ValueError("Invalid account identifier in page context.") from exc
        acc = db.query(Account).filter(Account.id == cand_uuid, Account.is_active == True).first()
        if not acc:
            raise ValueError("The selected account does not exist or is inactive.")
        validated_account_id = acc.id
        validated_account_name = acc.name

    source = str(ctx.get("source") or "").strip() or None
    category = str(ctx.get("category") or "").strip() or None
    search = str(ctx.get("search") or "").strip() or None

    kind_enum = None
    raw_kind = str(ctx.get("transaction_kind") or "").strip().upper()
    if raw_kind:
        try:
            kind_enum = TransactionKind(raw_kind)
        except ValueError as exc:
            raise ValueError("Invalid transaction classification in page context.") from exc
    if source and len(source) > 80:
        raise ValueError("Source filter is too long.")
    if category and len(category) > 120:
        raise ValueError("Category filter is too long.")
    if search and len(search) > 200:
        raise ValueError("Search filter is too long.")

    plan_year = today.year if all_time else (year_int or df.year)
    plan_month = today.month if all_time else (month_int or df.month)

    return {
        "page": page,
        "all_time": all_time,
        "date_from": df,
        "date_to": dt,
        "plan_year": plan_year,
        "plan_month": plan_month,
        "account_id": validated_account_id,
        "account_name": validated_account_name,
        "source": source,
        "transaction_kind": kind_enum,
        "category": category,
        "search": search,
        "min_amount": min_amount,
        "max_amount": max_amount,
    }


def _detect_recurring_and_fixed(
    db: Session,
    *,
    window_from: date,
    window_to: date,
    account_id: Optional[uuid.UUID] = None,
    source: Optional[str] = None,
    transaction_kind: Optional[TransactionKind] = None,
    category: Optional[str] = None,
    search: Optional[str] = None,
    min_amount: Optional[Decimal] = None,
    max_amount: Optional[Decimal] = None,
) -> dict[str, Any]:
    """Identify recurring expenses, fixed vs variable split, and estimated upcoming bills."""
    lookback_start = window_to - timedelta(days=120)
    q = analytics._base_filtered_query(
        db,
        date_from=lookback_start,
        date_to=window_to,
        account_id=account_id,
        source=source,
        transaction_kind=transaction_kind,
        category=category,
        search=search,
        min_amount=min_amount,
        max_amount=max_amount,
    ).filter(
        Transaction.transaction_kind.in_(
            [TransactionKind.EXPENSE, TransactionKind.BANK_FEE, TransactionKind.TAX]
        ),
        Transaction.is_internal_transfer.isnot(True),
        Transaction.amount < 0,
    )

    txns = q.order_by(Transaction.transaction_date.desc()).all()

    prev_month_anchor = window_from.replace(day=1) - timedelta(days=1)
    prev_yr, prev_mo = prev_month_anchor.year, prev_month_anchor.month
    cur_yr, cur_mo = window_from.year, window_from.month

    groups: dict[str, dict[str, Any]] = {}
    for t in txns:
        key, label = _normalize_recurring_key(t)
        amt = abs(t.amount)
        g = groups.setdefault(
            key,
            {
                "label": label,
                "category": t.category or "Uncategorized",
                "months": set(),
                "amounts": [],
                "dates": [],
                "current_window_total": Decimal("0.00"),
                "prev_month_total": Decimal("0.00"),
                "in_current_month": False,
                "in_prev_month": False,
            },
        )
        g["months"].add((t.transaction_date.year, t.transaction_date.month))
        g["amounts"].append(amt)
        g["dates"].append(t.transaction_date)
        if t.category and g["category"] == "Uncategorized":
            g["category"] = t.category
        if window_from <= t.transaction_date <= window_to:
            g["current_window_total"] += amt
        if (t.transaction_date.year, t.transaction_date.month) == (cur_yr, cur_mo):
            g["in_current_month"] = True
        if (t.transaction_date.year, t.transaction_date.month) == (prev_yr, prev_mo):
            g["in_prev_month"] = True
            g["prev_month_total"] += amt

    recurring_items: list[dict[str, Any]] = []
    upcoming_commitments: list[dict[str, Any]] = []
    fixed_current_total = Decimal("0.00")
    fixed_prev_total = Decimal("0.00")

    for g in groups.values():
        if len(g["months"]) < 2:
            continue
        amounts: list[Decimal] = g["amounts"]
        avg_amt = sum(amounts, Decimal("0.00")) / len(amounts)
        max_amt = max(amounts)
        min_amt = min(amounts)
        is_fixed = (max_amt - min_amt) <= (avg_amt * Decimal("0.25")) or g["category"] in {
            "Bills & Utilities", "Rent & Housing", "Education", "Fees & Charges"
        }

        if is_fixed:
            fixed_current_total += g["current_window_total"]
            fixed_prev_total += g["prev_month_total"]

        last_date = max(g["dates"])
        recurring_items.append(
            {
                "name": g["label"],
                "category": g["category"],
                "occurrences": len(amounts),
                "months_count": len(g["months"]),
                "average_amount": avg_amt.quantize(Decimal("0.01")),
                "last_amount": amounts[0],
                "last_date": last_date.isoformat(),
                "current_window_total": g["current_window_total"],
                "prev_month_total": g["prev_month_total"],
                "is_fixed": is_fixed,
            }
        )

        # Seen in previous month (and >= 2 months total) but not yet recorded in current month -> estimated upcoming commitment
        if g["in_prev_month"] and not g["in_current_month"]:
            upcoming_commitments.append(
                {
                    "name": g["label"],
                    "category": g["category"],
                    "estimated_amount": g["prev_month_total"],
                    "last_paid_date": last_date.isoformat(),
                }
            )

    recurring_items.sort(key=lambda r: r["average_amount"], reverse=True)
    upcoming_commitments.sort(key=lambda u: u["estimated_amount"], reverse=True)

    return {
        "recurring_items": recurring_items[:12],
        "recurring_count": len(recurring_items),
        "fixed_current_total": fixed_current_total,
        "fixed_prev_total": fixed_prev_total,
        "upcoming_commitments": upcoming_commitments[:8],
        "estimated_upcoming_total": sum((u["estimated_amount"] for u in upcoming_commitments), Decimal("0.00")),
    }


def build_financial_context(
    db: Session,
    *,
    raw_page_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build a complete, verified financial context snapshot using existing application services."""
    resolved = resolve_page_context(db, raw_page_context)
    df: date = resolved["date_from"]
    dt: date = resolved["date_to"]
    acct_id: Optional[uuid.UUID] = resolved["account_id"]

    filter_kwargs: dict[str, Any] = {
        "account_id": acct_id,
        "source": resolved["source"],
        "transaction_kind": resolved["transaction_kind"],
        "category": resolved["category"],
        "search": resolved["search"],
        "min_amount": resolved["min_amount"],
        "max_amount": resolved["max_amount"],
    }

    # 1. Authoritative current-period totals (internal transfers excluded)
    current_summary = analytics.get_analytics_summary(db, date_from=df, date_to=dt, **filter_kwargs)
    current_income = _d(current_summary["total_income"])
    current_spending = _d(current_summary["total_spending"])
    current_savings = current_income - current_spending
    savings_rate = _percentage(current_savings, current_income)

    # 2. Previous period comparison (and previous calendar month when comparing current month)
    period_comp = (
        {"previous": None, "previous_period": None, "category_changes": []}
        if resolved["all_time"]
        else analytics.get_period_comparison(db, date_from=df, date_to=dt, **filter_kwargs)
    )
    prev_summary = period_comp.get("previous") or {}
    prev_income = _d(prev_summary.get("total_income"))
    prev_spending = _d(prev_summary.get("total_spending"))
    prev_savings = prev_income - prev_spending
    prev_savings_rate = _percentage(prev_savings, prev_income)

    spending_delta = current_spending - prev_spending
    spending_delta_pct = _percentage(spending_delta, prev_spending)
    income_delta = current_income - prev_income
    savings_rate_delta = (
        (savings_rate - prev_savings_rate).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        if savings_rate is not None and prev_savings_rate is not None
        else None
    )

    # 3. Category totals & category drivers
    current_categories, _ = analytics.get_category_totals(db, date_from=df, date_to=dt, **filter_kwargs)
    category_changes = period_comp.get("category_changes") or []

    # 4. Financial Plan & Budget comparison (reuse existing analytics formulas)
    budget_comp = analytics.get_budget_comparison(
        db, resolved["plan_year"], resolved["plan_month"], **filter_kwargs
    )
    plan_comp = analytics.get_plan_comparison(db, date_from=df, date_to=dt, **filter_kwargs)

    over_budget_cats: list[dict[str, Any]] = []
    near_limit_cats: list[dict[str, Any]] = []
    unplanned_cats: list[dict[str, Any]] = []
    if plan_comp.get("available"):
        for c in plan_comp.get("categories") or []:
            st = c.get("status")
            if st == "OVER_BUDGET":
                over_budget_cats.append(c)
            elif st == "NEAR_LIMIT":
                near_limit_cats.append(c)
            elif st == "UNPLANNED" and _d(c.get("actual")) > 0:
                unplanned_cats.append(c)

    # Projection estimate for current active calendar month (explicitly labelled estimate)
    today = date.today()
    is_active_month = df.year == today.year and df.month == today.month and df.day == 1 and dt <= today
    days_elapsed = max(1, (dt - df).days + 1)
    days_in_month = monthrange(df.year, df.month)[1]
    projected_month_spending = (
        (current_spending / Decimal(days_elapsed) * Decimal(days_in_month)).quantize(Decimal("0.01"))
        if is_active_month and current_spending > 0
        else None
    )

    # 5. Fixed vs Variable & Recurring expenses + estimated upcoming commitments
    recurring_info = _detect_recurring_and_fixed(
        db,
        window_from=df,
        window_to=dt,
        account_id=acct_id,
        source=resolved["source"],
        transaction_kind=resolved["transaction_kind"],
        category=resolved["category"],
        search=resolved["search"],
        min_amount=resolved["min_amount"],
        max_amount=resolved["max_amount"],
    )
    fixed_spending = min(recurring_info["fixed_current_total"], current_spending)
    variable_spending = max(Decimal("0.00"), current_spending - fixed_spending)

    # 6. Accounts & latest balances
    balances = analytics.get_latest_account_balances(
        db, account_id=acct_id, source=resolved["source"], date_to=dt
    )
    spending_by_account, _ = analytics.get_spending_by_account(db, date_from=df, date_to=dt, **filter_kwargs)
    total_balance = sum((_d(b["latest_balance"]) for b in balances if b["latest_balance"] is not None), Decimal("0.00"))

    # 7. Financial Health reliability signals (do unresolved issues distort numbers?)
    open_q = db.query(AuditFinding).filter(AuditFinding.status.in_(("OPEN", "PREVIEWED")))
    if acct_id is not None:
        open_q = open_q.filter(AuditFinding.account_id == acct_id)
    open_findings = open_q.all()

    zero_count = sum(1 for f in open_findings if f.finding_type == "ZERO_AMOUNT")
    dup_count = sum(1 for f in open_findings if f.finding_type in ("CROSS_SOURCE_DUPLICATE", "AMBIGUOUS_MATCH"))
    transfer_mismatch_count = sum(1 for f in open_findings if f.finding_type == "INTERNAL_TRANSFER_CANDIDATE")
    balance_mismatch_count = sum(1 for f in open_findings if f.finding_type == "RUNNING_BALANCE_MISMATCH")
    auto_fixable_count = sum(
        1 for f in open_findings if f.suggested_action not in ("REQUEST_REIMPORT", "REVIEW_MANUALLY")
    )

    unknown_txn_count = analytics.get_unknown_transaction_count(db, date_from=df, date_to=dt, **filter_kwargs)
    failed_imports_q = db.query(StatementImport).filter(
        StatementImport.reconciliation_status == ReconciliationStatus.FAILED
    )
    if acct_id is not None:
        failed_imports_q = failed_imports_q.filter(StatementImport.account_id == acct_id)
    failed_imports_count = failed_imports_q.count()

    reliability_warnings: list[str] = []
    if zero_count > 0:
        reliability_warnings.append(
            f"{zero_count} transaction(s) currently have Rs. 0.00, so spending/income totals may be understated until repaired."
        )
    if dup_count > 0:
        reliability_warnings.append(
            f"{dup_count} potential duplicate transaction(s) are unresolved across sources and could overstate totals."
        )
    if transfer_mismatch_count > 0:
        reliability_warnings.append(
            f"{transfer_mismatch_count} unlinked internal transfer candidate(s) may still be counted in spending/income."
        )
    if unknown_txn_count > 0:
        reliability_warnings.append(
            f"{unknown_txn_count} transaction(s) in this period have an unknown classification and may be missing from income or expense totals."
        )
    if failed_imports_count > 0 or balance_mismatch_count > 0:
        reliability_warnings.append(
            "One or more statement balance checks do not reconcile completely; inspect Financial Health Check for details."
        )

    return {
        "page_context": resolved,
        "period_label": (
            "All time"
            if resolved["all_time"]
            else f"{df.strftime('%b %d, %Y')} – {dt.strftime('%b %d, %Y')}"
        ),
        "is_active_month": is_active_month,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "summary": {
            "total_income": current_income,
            "total_spending": current_spending,
            "net_cash_flow": _d(current_summary["net_cash_flow"]),
            "savings": current_savings,
            "savings_rate": savings_rate,
            "internal_transfers": _d(current_summary["internal_transfers"]),
            "refunds": _d(current_summary["refunds"]),
            "bank_fees": _d(current_summary["bank_fees"]),
            "tax": _d(current_summary["tax"]),
            "transaction_count": current_summary["transaction_count"],
            "projected_month_spending_estimate": projected_month_spending,
        },
        "previous_period": {
            "period": period_comp.get("previous_period"),
            "total_income": prev_income,
            "total_spending": prev_spending,
            "savings": prev_savings,
            "savings_rate": prev_savings_rate,
            "income_delta": income_delta,
            "spending_delta": spending_delta,
            "spending_delta_pct": spending_delta_pct,
            "savings_rate_delta": savings_rate_delta,
        },
        "categories": current_categories,
        "category_changes": category_changes,
        "plan_comparison": plan_comp,
        "budget_comparison": budget_comp,
        "budget_alerts": {
            "over_budget": over_budget_cats,
            "near_limit": near_limit_cats,
            "unplanned": unplanned_cats,
        },
        "recurring": {
            **recurring_info,
            "fixed_spending": fixed_spending,
            "variable_spending": variable_spending,
        },
        "accounts": {
            "balances": balances,
            "total_balance": total_balance,
            "spending_by_account": spending_by_account,
        },
        "financial_health": {
            "open_count": len(open_findings),
            "auto_fixable_count": auto_fixable_count,
            "zero_amount_count": zero_count,
            "duplicate_count": dup_count,
            "transfer_mismatch_count": transfer_mismatch_count,
            "balance_mismatch_count": balance_mismatch_count,
            "unknown_transaction_count": unknown_txn_count,
            "failed_imports_count": failed_imports_count,
            "is_reliable": len(reliability_warnings) == 0,
            "reliability_warnings": reliability_warnings,
        },
    }


def build_proactive_insights(ctx: dict[str, Any]) -> dict[str, Any]:
    """Generate strictly verified proactive insights and page-aware suggested questions."""
    insights: list[dict[str, str]] = []
    s = ctx["summary"]
    prev = ctx["previous_period"]
    alerts = ctx["budget_alerts"]
    plan = ctx["plan_comparison"]
    rec = ctx["recurring"]
    health = ctx["financial_health"]
    page = ctx["page_context"]["page"]

    # 1. Spending increase vs previous period
    if prev["spending_delta_pct"] is not None and prev["spending_delta_pct"] >= 10.0 and prev["total_spending"] > 0:
        top_inc = next(
            (c for c in ctx["category_changes"] if _d(c.get("difference")) > 0),
            None,
        )
        driver_note = (
            f" (led by {top_inc['category']}, up {_fmt_rs(_d(top_inc['difference']))})"
            if top_inc
            else ""
        )
        insights.append({
            "id": "spending_increased",
            "severity": "warning",
            "title": f"Spending is up {prev['spending_delta_pct']}% vs previous period",
            "detail": f"Actual spending is {_fmt_rs(s['total_spending'])}, up {_fmt_rs(prev['spending_delta'])}{driver_note}.",
            "suggested_question": "Why have my expenses increased?",
        })

    # 2. Approaching / exceeding category budget limits
    if alerts["over_budget"]:
        names = ", ".join(c["category"] for c in alerts["over_budget"][:2])
        insights.append({
            "id": "budget_exceeded",
            "severity": "warning",
            "title": f"Over planned budget in {names}",
            "detail": f"{len(alerts['over_budget'])} category allocation(s) have exceeded their planned limit.",
            "suggested_question": "Am I spending more than I planned?",
        })
    elif alerts["near_limit"]:
        c0 = alerts["near_limit"][0]
        insights.append({
            "id": "budget_near_limit",
            "severity": "warning",
            "title": f"Approaching budget limit in {c0['category']} ({round(c0['utilization'], 0):.0f}%)",
            "detail": f"Spent {_fmt_rs(_d(c0['actual']))} of {_fmt_rs(_d(c0['planned']))} planned.",
            "suggested_question": "Can I stay within my monthly budget?",
        })

    # 3. Financial plan variance
    if plan.get("available"):
        planned_cons = _d(plan.get("planned_consumption"))
        actual_cons = _d(plan.get("actual_consumption"))
        if planned_cons > 0 and actual_cons > planned_cons:
            insights.append({
                "id": "plan_variance",
                "severity": "warning",
                "title": "Actual consumption exceeds your Financial Plan",
                "detail": f"Actual consumption ({_fmt_rs(actual_cons)}) is {_fmt_rs(actual_cons - planned_cons)} over your {_fmt_rs(planned_cons)} plan.",
                "suggested_question": "Analyse my financial plan.",
            })

    # 4. Savings rate decrease
    if prev["savings_rate_delta"] is not None and prev["savings_rate_delta"] <= -3.0:
        insights.append({
            "id": "savings_rate_dropped",
            "severity": "info",
            "title": f"Savings rate decreased by {abs(prev['savings_rate_delta'])} percentage points",
            "detail": f"Current savings rate is {s['savings_rate']}% ({_fmt_rs(s['savings'])}) vs {prev['savings_rate']}% previously.",
            "suggested_question": "How much money am I saving?",
        })

    # 5. Recurring expenses increased
    if rec["fixed_prev_total"] > 0 and rec["fixed_current_total"] > rec["fixed_prev_total"]:
        diff_rec = rec["fixed_current_total"] - rec["fixed_prev_total"]
        insights.append({
            "id": "recurring_increased",
            "severity": "info",
            "title": "Recurring / fixed expenses increased",
            "detail": f"Fixed recurring charges rose by {_fmt_rs(diff_rec)} compared with last month.",
            "suggested_question": "What are my largest recurring expenses?",
        })

    # 6. Financial Health reliability warning
    if not health["is_reliable"]:
        insights.append({
            "id": "audit_reliability",
            "severity": "warning",
            "title": f"{health['open_count']} unresolved Financial Health issue(s) may affect totals",
            "detail": health["reliability_warnings"][0],
            "suggested_question": "Check why my financial figures might be unreliable.",
        })

    # Page-tailored suggested questions
    page_questions: dict[str, list[str]] = {
        "dashboard": [
            "How am I doing financially this month?",
            "Compare my spending this month with last month.",
            "How much money am I saving?",
            "Where am I spending unnecessarily?",
        ],
        "budget": [
            "Analyse my financial plan.",
            "Am I spending more than I planned?",
            "Can I stay within my monthly budget?",
            "Which spending categories should I review?",
        ],
        "transactions": [
            "Summarize my current filtered spending.",
            "Show me all uncategorised transactions.",
            "What are my largest recurring expenses?",
            "Which spending categories should I review?",
        ],
        "audit": [
            "What Financial Health issues were found?",
            "Why might my account balance or totals be off?",
            "Find transactions missing from Gmail sync.",
            "How reliable are my current monthly figures?",
        ],
        "imports": [
            "Check if any statement reconciliations failed.",
            "How am I doing financially this month?",
            "Find duplicate transactions.",
        ],
    }

    return {
        "page": page,
        "period_label": ctx["period_label"],
        "account_name": ctx["page_context"]["account_name"],
        "is_reliable": health["is_reliable"],
        "reliability_warnings": health["reliability_warnings"],
        "insights": insights[:5],
        "suggested_questions": page_questions.get(page, page_questions["dashboard"]),
    }
