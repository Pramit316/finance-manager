"""Conversational AI agent orchestration with Gemini function calling, privacy filtering,
multi-turn conversation context, Financial Health audit integration, deterministic local
fallback, preview/confirmation workflow, and conversation history.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.models.assistant import (
    AssistantConversation,
    AssistantMessage,
    AssistantPendingAction,
)
from app.models.audit import AuditRevision
from app.services import ai_assistant_tools as tools
from app.services import audit_service
from app.services.gemini_service import (
    GeminiNotConfigured,
    GeminiPrivacyError,
    GeminiQuotaError,
    GeminiRegionError,
    GeminiService,
    GeminiServiceError,
    GeminiTierError,
)


SYSTEM_INSTRUCTION = (
    "You are FinTrack's conversational AI financial assistant. Your job is to interpret the user's "
    "intent and call one or more permitted FinTrack tools with structured parameters.\n"
    "Critical rules:\n"
    "1. NEVER invent SQL, Python, shell commands, or user IDs.\n"
    "2. Preserve placeholder tokens such as MERCHANT_1, REF_1, or AMOUNT_1 verbatim inside arguments.\n"
    "3. Anything mentioning Financial Health, checklist, audit findings, detected issues, or recommended changes "
    "MUST call Financial Health tools (get_financial_health_summary, list_open_audit_findings, "
    "get_audit_finding_details, explain_audit_finding, preview_audit_correction, preview_bulk_audit_corrections, "
    "get_correction_history, preview_rollback). NEVER call search_transactions just because the user said 'transactions'.\n"
    "4. For follow-up references like 'fix the first three', 'show the second one', 'why didn't you fix the others?', "
    "'fix those', or 'undo the changes', use ordinal_index / count / explain_skipped / preview_rollback.\n"
    "5. For greetings ('hi', 'hello', 'thanks') or general questions, respond warmly and concisely without calling a tool.\n"
    "6. If a request is ambiguous or unsupported, ask a short clarifying question instead of calling search_transactions."
)

GEMINI_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    # ── Financial Health & Audit Tools ───────────────────────────────────────
    {
        "name": "get_financial_health_summary",
        "description": "Get an overview of Financial Health / audit findings (open, safely auto-fixable, manual-review counts, grouped by issue type).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "list_open_audit_findings",
        "description": "List open Financial Health / audit checklist findings with numbered indices so the user can inspect or choose items.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
                "finding_type": {"type": "STRING"},
                "severity": {"type": "STRING"},
                "auto_fixable_only": {"type": "BOOLEAN"},
                "limit": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "get_audit_finding_details",
        "description": "Show detailed information for one specific audit finding (e.g. 'show me the second one').",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "finding_id": {"type": "STRING"},
                "ordinal_index": {"type": "INTEGER", "description": "1-based index from the previous findings list."},
            },
        },
    },
    {
        "name": "explain_audit_finding",
        "description": "Explain why audit issues were flagged, or why remaining/skipped findings require manual review instead of auto-fixing.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "finding_id": {"type": "STRING"},
                "ordinal_index": {"type": "INTEGER"},
                "explain_skipped": {"type": "BOOLEAN", "description": "Set true when asked why remaining/other items weren't fixed."},
            },
        },
    },
    {
        "name": "preview_audit_correction",
        "description": "Prepare a preview for fixing one specific Financial Health finding by ID or 1-based ordinal_index.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "finding_id": {"type": "STRING"},
                "ordinal_index": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "preview_bulk_audit_corrections",
        "description": "Prepare a combined deterministic preview of all recommended Financial Health corrections (or the first N findings such as count=3).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
                "finding_type": {"type": "STRING"},
                "count": {"type": "INTEGER", "description": "Optional number of findings to fix (e.g. 3 for 'first three')."},
                "indices": {"type": "ARRAY", "items": {"type": "INTEGER"}},
            },
        },
    },
    {
        "name": "get_correction_history",
        "description": "List recent applied and rolled-back corrections in audit history.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "limit": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "preview_rollback",
        "description": "Preview undoing/rolling back the most recent applied correction(s) or batch of changes.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "revision_id": {"type": "STRING"},
            },
        },
    },
    # ── Transaction, Analytics & Cleanup Tools ───────────────────────────────
    {
        "name": "search_transactions",
        "description": "Explicitly search transactions by keyword, merchant, account name, category, transaction kind, or date range.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "search_query": {"type": "STRING"},
                "account_name": {"type": "STRING"},
                "category": {"type": "STRING"},
                "transaction_kind": {"type": "STRING"},
                "period": {"type": "STRING"},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "limit": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "get_uncategorised_transactions",
        "description": "List transactions missing a category or classification.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
                "period": {"type": "STRING"},
                "limit": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "get_unknown_transactions",
        "description": "List transactions marked UNKNOWN, optionally filtered to Rs. 0.00 entries.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "zero_amount_only": {"type": "BOOLEAN"},
                "account_name": {"type": "STRING"},
                "period": {"type": "STRING"},
                "limit": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "find_duplicate_transactions",
        "description": "Find potential duplicate transactions across statements and Gmail alerts.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "run_transaction_audit",
        "description": "Check why an account balance is incorrect or find transactions missing from Gmail sync.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
                "include_gmail_gap_check": {"type": "BOOLEAN"},
            },
        },
    },
    {
        "name": "calculate_income",
        "description": "Calculate deterministic income totals for a period or account.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "period": {"type": "STRING"},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "calculate_expenses",
        "description": "Calculate deterministic expense totals and category breakdown for a period, category, or account.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "period": {"type": "STRING"},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "account_name": {"type": "STRING"},
                "category": {"type": "STRING"},
            },
        },
    },
    {
        "name": "calculate_account_balance",
        "description": "Get latest account balances and note any open balance issues.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
                "as_of_date": {"type": "STRING"},
            },
        },
    },
    {
        "name": "get_category_summary",
        "description": "Summarize spending by category.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "period": {"type": "STRING"},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "preview_delete_transactions",
        "description": "Preview deleting specific filtered transactions (e.g. unknown transactions with zero amounts).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "unknown_only": {"type": "BOOLEAN"},
                "zero_amount_only": {"type": "BOOLEAN"},
                "search_query": {"type": "STRING"},
                "account_name": {"type": "STRING"},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
            },
        },
    },
    {
        "name": "preview_update_category",
        "description": "Preview categorising matching transactions (e.g. all MERCHANT_1 payments as Groceries).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "search_query": {"type": "STRING"},
                "category": {"type": "STRING"},
                "transaction_kind": {"type": "STRING"},
                "only_uncategorised": {"type": "BOOLEAN"},
                "period": {"type": "STRING"},
                "account_name": {"type": "STRING"},
            },
            "required": ["category"],
        },
    },
    {
        "name": "preview_update_transaction",
        "description": "Preview updating a single transaction's category, type, or merchant.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "transaction_id": {"type": "STRING"},
                "search_query": {"type": "STRING"},
                "category": {"type": "STRING"},
                "transaction_kind": {"type": "STRING"},
                "merchant": {"type": "STRING"},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
            },
        },
    },
    {
        "name": "preview_merge_duplicates",
        "description": "Preview safely merging duplicate cross-source transactions.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
            },
        },
    },
]

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")
_CURRENCY_AMT_RE = re.compile(r"(?i)\b(?:rs\.?|npr|usd|\$)\s*\d[\d,]*(?:\.\d+)?\b")
_CREDENTIAL_RE = re.compile(r"(?i)\b(password|pin|cvv|otp|secret|bearer\s+[a-z0-9._-]+|aizasy[a-z0-9_-]+)\b")
_QUOTED_PHRASE_RE = re.compile(r'"([^"]{2,60})"|\'([^\']{2,60})\'')
_CATEGORISE_PHRASE_RE = re.compile(
    r"(?i)\b(?:categorise|categorize|tag|mark|label)\s+(?:all\s+)?(.+?)(?:\s+(?:payments?|transactions?|entries|rows|purchases?|spends?))?(?:\s+for\s+\S+(?:\s+\S+)*?)?\s+(?:as|to|into|under)\s+([A-Za-z &/]+?)\.?$"
)
_CATEGORISE_TARGET_RE = re.compile(
    r"(?i)\b(?:categorise|categorize|tag|mark|label)\s+(?:all\s+)?([A-Za-z0-9_.-]+(?:\s+[A-Za-z0-9_.-]+){0,3}?)\s+(?:payments?|transactions?|entries|rows|purchases?|spends?|as|to|into|under)\b"
)

_SAFE_DOMAIN_WORDS = {
    "nabil", "esewa", "standard", "chartered", "gmail", "income", "expense", "expenses",
    "spending", "groceries", "grocery", "food", "dining", "transport", "utilities",
    "bills", "unknown", "zero", "amount", "amounts", "duplicate", "duplicates",
    "transaction", "transactions", "balance", "balances", "month", "year", "last",
    "correction", "corrections", "audit", "sync", "missing", "uncategorised",
    "uncategorized", "all", "this", "account", "accounts", "payments", "payment",
    "checklist", "health", "recommended", "changes", "fixes", "issues", "findings",
}

_ORDINAL_WORDS = {
    "first": 1, "one": 1, "1st": 1,
    "second": 2, "two": 2, "2nd": 2,
    "third": 3, "three": 3, "3rd": 3,
    "fourth": 4, "four": 4, "4th": 4,
    "fifth": 5, "five": 5, "5th": 5,
    "sixth": 6, "six": 6, "6th": 6,
    "seventh": 7, "seven": 7, "7th": 7,
    "eighth": 8, "eight": 8, "8th": 8,
    "ninth": 9, "nine": 9, "9th": 9,
    "tenth": 10, "ten": 10, "10th": 10,
}


@dataclass
class SanitizedPrompt:
    scrubbed_text: str
    placeholder_map: dict[str, str]
    block_cloud: bool
    block_reason: Optional[str] = None


def sanitize_prompt_for_gemini(prompt: str) -> SanitizedPrompt:
    """Redact personal identifiers, account numbers, and merchant names before cloud intent routing."""
    raw = (prompt or "").strip()
    if not raw:
        return SanitizedPrompt(scrubbed_text="", placeholder_map={}, block_cloud=True, block_reason="Empty prompt")

    non_empty_lines = [ln for ln in raw.splitlines() if ln.strip()]
    if _CREDENTIAL_RE.search(raw):
        return SanitizedPrompt(
            scrubbed_text="",
            placeholder_map={},
            block_cloud=True,
            block_reason="Sensitive credentials detected; kept strictly on your server.",
        )
    if len(non_empty_lines) >= 3 and len(raw) > 220:
        return SanitizedPrompt(
            scrubbed_text="",
            placeholder_map={},
            block_cloud=True,
            block_reason="Multi-line financial data detected; kept strictly on your server.",
        )
    if re.search(r"\b\d{10,}\b", raw):
        return SanitizedPrompt(
            scrubbed_text="",
            placeholder_map={},
            block_cloud=True,
            block_reason="Sensitive account or phone number detected; kept strictly on your server.",
        )

    placeholder_map: dict[str, str] = {}
    scrubbed = raw
    counter = 0

    def _next_token(prefix: str, original: str) -> str:
        nonlocal counter
        counter += 1
        tok = f"{prefix}_{counter}"
        placeholder_map[tok] = original
        return tok

    scrubbed = _EMAIL_RE.sub(lambda m: _next_token("EMAIL", m.group(0)), scrubbed)
    scrubbed = _UUID_RE.sub(lambda m: _next_token("ID", m.group(0)), scrubbed)
    scrubbed = _CURRENCY_AMT_RE.sub(lambda m: _next_token("AMOUNT", m.group(0)), scrubbed)
    scrubbed = _LONG_DIGITS_RE.sub(lambda m: _next_token("REF", m.group(0)), scrubbed)

    def _mask_quote(m: re.Match) -> str:
        inner = m.group(1) or m.group(2) or ""
        if inner.lower() in _SAFE_DOMAIN_WORDS:
            return m.group(0)
        return _next_token("MERCHANT", inner)

    scrubbed = _QUOTED_PHRASE_RE.sub(_mask_quote, scrubbed)

    cat_target_m = _CATEGORISE_TARGET_RE.search(scrubbed)
    if cat_target_m:
        subj = cat_target_m.group(1).strip()
        if subj and subj not in placeholder_map and subj.lower() not in _SAFE_DOMAIN_WORDS:
            tok = _next_token("MERCHANT", subj)
            scrubbed = scrubbed.replace(subj, tok, 1)

    return SanitizedPrompt(scrubbed_text=scrubbed, placeholder_map=placeholder_map, block_cloud=False)


def _restore_placeholders(args: dict[str, Any], placeholder_map: dict[str, str]) -> dict[str, Any]:
    restored: dict[str, Any] = {}
    for k, v in (args or {}).items():
        if isinstance(v, str):
            val = v
            for tok, orig in placeholder_map.items():
                if tok in val:
                    val = val.replace(tok, orig)
            restored[k] = val
        elif isinstance(v, list):
            restored[k] = [
                placeholder_map.get(item, item) if isinstance(item, str) else item
                for item in v
            ]
        else:
            restored[k] = v
    return restored


def _extract_period_and_account(text: str) -> dict[str, Any]:
    low = text.lower()
    args: dict[str, Any] = {}
    if "this month" in low or "current month" in low:
        args["period"] = "this_month"
    elif "last month" in low or "previous month" in low:
        args["period"] = "last_month"
    elif "this year" in low or "current year" in low:
        args["period"] = "this_year"
    elif "last 30 days" in low or "30 days" in low:
        args["period"] = "last_30_days"
    elif "last 7 days" in low or "this week" in low:
        args["period"] = "last_7_days"

    if "nabil" in low:
        args["account_name"] = "Nabil"
    elif "esewa" in low:
        args["account_name"] = "eSewa"
    elif "standard chartered" in low or "scb" in low:
        args["account_name"] = "Standard Chartered"

    dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if len(dates) >= 1:
        args["date_from"] = dates[0]
    if len(dates) >= 2:
        args["date_to"] = dates[1]
    return args


def _parse_ordinal_token(word: str) -> Optional[int]:
    w = word.lower().strip("#.,!?")
    if w in _ORDINAL_WORDS:
        return _ORDINAL_WORDS[w]
    if w.isdigit():
        return int(w)
    m = re.match(r"^(\d+)(?:st|nd|rd|th)$", w)
    return int(m.group(1)) if m else None


def _try_local_ollama_chat(sanitized_prompt: str, context_note: str) -> Optional[str]:
    base_url = settings.OLLAMA_BASE_URL.strip().rstrip("/")
    model = settings.OLLAMA_MODEL.strip()
    if not base_url or not model:
        return None
    prompt = (
        "You are FinTrack's helpful financial assistant running locally. "
        "Reply briefly and conversationally (do not invent financial numbers or SQL). "
        f"{context_note}\nUser: {sanitized_prompt}"
    )
    payload = json.dumps({"model": model, "prompt": prompt, "stream": False}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            txt = str(data.get("response") or "").strip()
            return txt or None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def parse_intent_locally(
    user_prompt: str,
    *,
    context_refs: Optional[dict[str, Any]] = None,
) -> tuple[list[tuple[str, dict[str, Any]]], str]:
    """Deterministic conversational intent router returning ([(tool_name, args), ...], direct_reply)."""
    raw = (user_prompt or "").strip()
    low = raw.lower()
    stripped_alpha = re.sub(r"[^a-z\s]", "", low).strip()
    common = _extract_period_and_account(raw)
    has_ctx_findings = bool((context_refs or {}).get("listed_finding_ids"))

    # 1. Greetings, thanks, and capability questions
    if stripped_alpha in {
        "hi", "hello", "hey", "hii", "yo", "good morning", "good afternoon", "good evening",
        "howdy", "sup", "hola", "namaste",
    }:
        return (
            [],
            "Hi! I'm your **FinTrack Assistant**.\n\n"
            "I can review your **Financial Health checklist**, prepare and explain recommended fixes, "
            "categorise merchants, find duplicates, check missing Gmail sync entries, or summarize your income and expenses. "
            "What would you like to check first?",
        )

    if stripped_alpha in {"thanks", "thank you", "ty", "thx", "awesome", "great", "ok", "okay"}:
        return ([], "You're welcome! Let me know if you'd like to review anything else in your accounts or Financial Health checklist.")

    if any(p in low for p in ("what can you do", "help me", "how do you work", "commands")):
        return (
            [],
            "Here is what I can help you with right now:\n\n"
            "- **Financial Health & Audit:** Review detected issues, explain why items need manual review, and prepare safe bulk or individual fixes.\n"
            "- **Cleanup & Categorisation:** Merge duplicate transactions, delete Rs. 0.00 unknown rows, or categorise merchants like Bhatbhateni.\n"
            "- **Analytics & Search:** Summarize monthly expenses, income, account balances, or search specific payments.\n"
            "- **Safe Rollback:** Every write requires your explicit confirmation and can be undone anytime.",
        )

    # 2. Undo / rollback
    if any(w in low for w in ("undo", "rollback", "roll back", "revert")):
        return ([("preview_rollback", {})], "")

    # 3. Explanation of why other/skipped items weren't fixed
    if (
        any(p in low for p in ("why didn't", "why did not", "why not", "why were", "what about the others", "explain the others", "remaining issues", "skipped"))
        or ("why" in low and any(w in low for w in ("other", "others", "skip", "skipped", "manual", "rest", "left")))
    ):
        return ([("explain_audit_finding", {"explain_skipped": True})], "")

    # 4. Ordinal / contextual references ("fix the first three", "fix those", "show me the second one")
    first_n_m = re.search(r"\b(?:fix|apply|approve|repair|resolve)\s+(?:the\s+)?first\s+([a-z0-9]+)\b", low)
    if first_n_m:
        cnt = _parse_ordinal_token(first_n_m.group(1))
        if cnt:
            return ([("preview_bulk_audit_corrections", {**common, "count": cnt})], "")

    ordinal_fix_m = re.search(r"\b(?:fix|apply|approve|repair|resolve)\s+(?:the\s+)?([a-z0-9]+)(?:\s+one|\s+issue|\s+finding)?\b", low)
    if ordinal_fix_m:
        ord_val = _parse_ordinal_token(ordinal_fix_m.group(1))
        if ord_val and has_ctx_findings:
            return ([("preview_audit_correction", {"ordinal_index": ord_val})], "")

    ordinal_show_m = re.search(
        r"\b(?:show|explain|inspect|check|details?\s+(?:of|for)?|what\s+is)\s+(?:me\s+)?(?:the\s+)?([a-z0-9]+)(?:\s+one|\s+issue|\s+finding)?\b",
        low,
    )
    if ordinal_show_m:
        ord_val = _parse_ordinal_token(ordinal_show_m.group(1))
        if ord_val and has_ctx_findings:
            return ([("get_audit_finding_details", {"ordinal_index": ord_val})], "")

    if re.search(r"\b(?:fix|apply|approve|resolve)\s+(?:those|them|these|all of them)\b", low) and has_ctx_findings:
        return ([("preview_bulk_audit_corrections", common)], "")

    # 5. Financial Health / Checklist / Audit Findings / Recommended Changes (BEFORE any transaction search!)
    is_health_topic = any(
        kw in low
        for kw in (
            "financial health", "health check", "checklist", "check list", "check-list",
            "audit", "recommended changes", "recommended fixes", "recommended corrections",
            "recommendations", "detected issues", "what issues", "open issues", "findings",
            "what's wrong", "whats wrong",
        )
    )
    if is_health_topic:
        wants_apply = any(
            w in low for w in ("apply", "fix", "accept", "approve", "prepare", "resolve", "clean up", "reconcile")
        )
        wants_list = any(w in low for w in ("what issues", "list", "show me", "which issues", "did you find", "found"))
        wants_summary = any(w in low for w in ("summary", "overview", "status", "how is"))
        planned: list[tuple[str, dict[str, Any]]] = []
        if wants_list and wants_apply:
            planned.append(("list_open_audit_findings", common))
            planned.append(("preview_bulk_audit_corrections", common))
        elif wants_apply:
            planned.append(("preview_bulk_audit_corrections", common))
        elif wants_list:
            planned.append(("list_open_audit_findings", common))
        elif wants_summary or "health" in low or "checklist" in low or "check list" in low:
            planned.append(("get_financial_health_summary", common))
        else:
            planned.append(("list_open_audit_findings", common))
        return (planned, "")

    # 6. Correction history
    if any(p in low for p in ("correction history", "change history", "audit history", "what did you fix", "applied corrections")):
        return ([("get_correction_history", {})], "")

    # 7. Delete / remove unknown or zero-amount transactions
    if any(w in low for w in ("delete", "remove", "purge")) and (
        "unknown" in low or "zero" in low or "0.00" in low or "duplicate" in low
    ):
        if "duplicate" in low:
            return ([("preview_merge_duplicates", common)], "")
        return (
            [(
                "preview_delete_transactions",
                {
                    **common,
                    "unknown_only": "unknown" in low,
                    "zero_amount_only": ("zero" in low or "0.00" in low or "rs. 0" in low),
                },
            )],
            "",
        )

    # 8. Categorise / tag X as Y
    cat_match = _CATEGORISE_PHRASE_RE.search(raw)
    if cat_match:
        target = cat_match.group(1).strip().strip("'\"")
        target_cat = cat_match.group(2).strip().strip("'\"")
        return (
            [("preview_update_category", {**common, "search_query": target, "category": target_cat})],
            "",
        )

    # 9. Duplicates & Reconciliation
    if ("merge" in low or "consolidate" in low) and "duplicate" in low:
        return ([("preview_merge_duplicates", common)], "")
    if any(w in low for w in ("reconcile", "auto-fix", "autofix", "apply reconciliation")):
        return ([("preview_bulk_audit_corrections", common)], "")
    if "duplicate" in low:
        return ([("find_duplicate_transactions", common)], "")

    # 10. Gmail sync gaps or incorrect balance diagnostics
    if "gmail" in low:
        return ([("run_transaction_audit", {**common, "include_gmail_gap_check": True})], "")
    if "balance" in low and any(w in low for w in ("incorrect", "wrong", "mismatch", "why", "off", "broken", "doesn't match")):
        return ([("run_transaction_audit", {**common, "include_gmail_gap_check": False})], "")

    # 11. Uncategorised / Unknown listings
    if "uncategorised" in low or "uncategorized" in low or "missing category" in low or "without category" in low:
        return ([("get_uncategorised_transactions", common)], "")
    if "unknown" in low and any(w in low for w in ("show", "find", "list", "get", "what", "which")):
        return ([("get_unknown_transactions", {**common, "zero_amount_only": ("zero" in low or "0.00" in low)})], "")

    # 12. Analytics & Balances
    if "balance" in low:
        return ([("calculate_account_balance", common)], "")
    if "category" in low and any(w in low for w in ("summary", "breakdown", "total", "totals", "by category")):
        return ([("get_category_summary", common)], "")

    multi_analytics: list[tuple[str, dict[str, Any]]] = []
    if any(w in low for w in ("income", "earned", "earnings", "salary received")):
        multi_analytics.append(("calculate_income", common))
    if any(w in low for w in ("expense", "expenses", "spending", "spent")):
        multi_analytics.append(("calculate_expenses", common))
    if multi_analytics:
        return (multi_analytics, "")

    # 13. Explicit transaction search ONLY (never match arbitrary sentences containing "transactions")
    search_match = re.search(
        r"(?i)(?:search|find|show|list|get)\s+(?:me\s+)?(?:all\s+)?(?:transactions?|payments?)\s+(?:for|from|at|to|matching|with|involving)\s+(.+?)\.?$",
        raw,
    )
    if search_match:
        return ([("search_transactions", {**common, "search_query": search_match.group(1).strip().strip("'\"")})], "")

    if re.search(r"(?i)^(?:show|list|view|get)\s+(?:me\s+)?(?:my\s+)?(?:recent|latest|all)\s+transactions\.?$", raw):
        return ([("search_transactions", {**common, "limit": 20})], "")

    # 14. Unsupported or ambiguous request — ask for clarification instead of dumping 445 rows!
    return ([], "")


def _build_safe_context_hint(
    db: Session, conversation_id: uuid.UUID
) -> tuple[str, dict[str, Any]]:
    """Build a non-PII conversational context hint and retrieve stored ID references."""
    recent_msgs = (
        db.query(AssistantMessage)
        .filter(AssistantMessage.conversation_id == conversation_id)
        .order_by(AssistantMessage.created_at.desc())
        .limit(8)
        .all()
    )
    merged_refs: dict[str, Any] = {}
    summary_parts: list[str] = []

    for m in reversed(recent_msgs):
        meta = m.metadata_json or {}
        refs = meta.get("context_refs") or {}
        for k, v in refs.items():
            if v:
                merged_refs[k] = v
        if m.role == "assistant":
            tool_used = meta.get("tool_name")
            act_status = meta.get("action_status")
            if tool_used:
                summary_parts.append(f"assistant_tool={tool_used}")
            if act_status:
                summary_parts.append(f"action_status={act_status}")

    listed_cnt = len(merged_refs.get("listed_finding_ids") or [])
    skipped_cnt = len(merged_refs.get("skipped_finding_ids") or [])
    rev_cnt = len(merged_refs.get("last_revision_ids") or [])
    hint_bits = []
    if summary_parts:
        hint_bits.append("Recent steps: " + ", ".join(summary_parts[-4:]))
    if listed_cnt:
        hint_bits.append(f"{listed_cnt} open Financial Health finding IDs are currently in context (1-based indices 1..{listed_cnt})")
    if skipped_cnt:
        hint_bits.append(f"{skipped_cnt} skipped/manual finding IDs are available for explanation")
    if rev_cnt:
        hint_bits.append(f"{rev_cnt} applied revision(s) from the recent action can be rolled back")

    hint = ("Conversation state (no personal data): " + "; ".join(hint_bits) + ".") if hint_bits else ""
    return hint, merged_refs


def _select_intent(
    user_prompt: str,
    *,
    context_hint: str = "",
    context_refs: Optional[dict[str, Any]] = None,
) -> tuple[list[tuple[str, dict[str, Any]]], str, str, Optional[str]]:
    """Return (tool_calls_list, interpreter_mode, direct_reply, availability_notice)."""
    sanitized = sanitize_prompt_for_gemini(user_prompt)
    if sanitized.block_cloud:
        planned, direct = parse_intent_locally(user_prompt, context_refs=context_refs)
        return planned, "local_privacy_guard", direct, sanitized.block_reason

    # Fast deterministic path for pure greetings so we don't waste Gemini quota on "Hi"
    local_planned, local_direct = parse_intent_locally(user_prompt, context_refs=context_refs)
    stripped_alpha = re.sub(r"[^a-z\s]", "", (user_prompt or "").lower()).strip()
    if not local_planned and local_direct and stripped_alpha in {"hi", "hello", "hey", "thanks", "thank you", "namaste"}:
        return [], "conversational_local", local_direct, None

    svc = GeminiService.from_settings()
    if not svc.configured:
        return _handle_unavailable_fallback(
            user_prompt,
            context_refs=context_refs,
            context_hint=context_hint,
            sanitized=sanitized,
            mode="local_unconfigured",
            notice=None,
        )

    prompt_for_gemini = (
        f"{context_hint}\nUser request: {sanitized.scrubbed_text}"
        if context_hint
        else sanitized.scrubbed_text
    )

    try:
        res = svc.select_tool_call(
            sanitized_prompt=prompt_for_gemini,
            system_instruction=SYSTEM_INSTRUCTION,
            declarations=GEMINI_TOOL_DECLARATIONS,
            contains_personal_financial_data=False,
        )
        raw_calls = list(res.tool_calls) if res.tool_calls else (
            [{"name": res.function_name, "arguments": res.arguments}] if res.function_name else []
        )
        valid_calls: list[tuple[str, dict[str, Any]]] = []
        for c in raw_calls:
            fn_name = c.get("name")
            if fn_name and fn_name in tools.ALLOWED_TOOL_NAMES:
                restored_args = _restore_placeholders(c.get("arguments") or {}, sanitized.placeholder_map)
                valid_calls.append((fn_name, restored_args))

        if valid_calls:
            return valid_calls, f"gemini ({res.model})", "", None

        # If Gemini answered conversationally without calling a tool (e.g. clarification or general Q), honor it!
        if res.text:
            return [], f"gemini ({res.model})", res.text, None

        if local_planned:
            return local_planned, "local_deterministic", "", None
        return [], f"gemini ({res.model})", (
            "Could you clarify what you'd like me to do? For example, I can review your Financial Health findings, prepare recommended fixes, or summarize expenses."
        ), None

    except GeminiQuotaError:
        return _handle_unavailable_fallback(
            user_prompt,
            context_refs=context_refs,
            context_hint=context_hint,
            sanitized=sanitized,
            mode="local_fallback_quota",
            notice="Gemini free-tier quota is temporarily reached, so I'm using FinTrack's built-in assistant for your Financial Health and transaction operations.",
        )
    except GeminiRegionError:
        return _handle_unavailable_fallback(
            user_prompt,
            context_refs=context_refs,
            context_hint=context_hint,
            sanitized=sanitized,
            mode="local_fallback_region",
            notice="Gemini is temporarily unavailable in this server region, but I can still review your Financial Health findings and prepare corrections.",
        )
    except (GeminiNotConfigured, GeminiTierError, GeminiPrivacyError, GeminiServiceError) as exc:
        return _handle_unavailable_fallback(
            user_prompt,
            context_refs=context_refs,
            context_hint=context_hint,
            sanitized=sanitized,
            mode="local_fallback",
            notice=f"Cloud AI is temporarily unavailable ({exc}), using FinTrack's built-in assistant.",
        )


def _handle_unavailable_fallback(
    user_prompt: str,
    *,
    context_refs: Optional[dict[str, Any]],
    context_hint: str,
    sanitized: SanitizedPrompt,
    mode: str,
    notice: Optional[str],
) -> tuple[list[tuple[str, dict[str, Any]]], str, str, Optional[str]]:
    local_planned, local_direct = parse_intent_locally(user_prompt, context_refs=context_refs)
    if local_planned:
        return local_planned, mode, "", notice
    if local_direct:
        return [], mode, local_direct, notice

    # Try local Ollama if configured for broader conversational phrasing
    ollama_reply = _try_local_ollama_chat(sanitized.scrubbed_text or user_prompt, context_hint)
    if ollama_reply:
        return [], "ollama_local", ollama_reply, notice

    # Clear clarification instead of executing unrelated transaction search
    clarify = (
        "I wasn't sure which action you meant. Here's what I can do right away:\n\n"
        "- Review or apply **Financial Health** checklist fixes (`\"What issues did you find?\"` or `\"Apply all recommended changes\"`)\n"
        "- Explain skipped items or undo recent changes (`\"Why didn't you fix the others?\"` or `\"Undo the changes\"`)\n"
        "- Categorise merchants or clean up zero-amount unknown rows (`\"Delete unknown transactions with zero amounts\"`)\n"
        "- Summarize income, expenses, or balances (`\"Show my expenses for this month\"`)\n\n"
        "Could you rephrase what you'd like me to check?"
    )
    return [], mode, clarify, notice


# ── Conversation & Action Service API ────────────────────────────────────────


def list_conversations(db: Session, *, actor_user_id: str) -> list[dict[str, Any]]:
    convs = (
        db.query(AssistantConversation)
        .filter(AssistantConversation.user_id == actor_user_id)
        .order_by(AssistantConversation.updated_at.desc())
        .limit(50)
        .all()
    )
    return [
        {
            "id": str(c.id),
            "title": c.title,
            "created_at": c.created_at.isoformat(),
            "updated_at": c.updated_at.isoformat(),
        }
        for c in convs
    ]


def get_conversation_detail(
    db: Session, *, conversation_id: uuid.UUID, actor_user_id: str
) -> dict[str, Any]:
    conv = db.query(AssistantConversation).filter(AssistantConversation.id == conversation_id).first()
    if not conv or conv.user_id != actor_user_id:
        raise PermissionError("Conversation not found for this user.")

    msgs = (
        db.query(AssistantMessage)
        .filter(AssistantMessage.conversation_id == conv.id)
        .order_by(AssistantMessage.created_at.asc())
        .all()
    )
    pendings = {
        str(p.id): p
        for p in db.query(AssistantPendingAction)
        .filter(AssistantPendingAction.conversation_id == conv.id)
        .all()
    }

    formatted_msgs: list[dict[str, Any]] = []
    for m in msgs:
        meta = dict(m.metadata_json or {})
        pid = meta.get("pending_action_id")
        if pid and pid in pendings:
            p = pendings[pid]
            meta["action_status"] = p.status
            if p.executed_revision_id:
                meta["revision_id"] = str(p.executed_revision_id)
                rev = db.query(AuditRevision).filter(AuditRevision.id == p.executed_revision_id).first()
                if rev:
                    meta["revision_status"] = rev.status
        formatted_msgs.append(
            {
                "id": str(m.id),
                "role": m.role,
                "content": m.content,
                "metadata": meta,
                "created_at": m.created_at.isoformat(),
            }
        )

    return {
        "id": str(conv.id),
        "title": conv.title,
        "created_at": conv.created_at.isoformat(),
        "updated_at": conv.updated_at.isoformat(),
        "messages": formatted_msgs,
    }


def delete_conversation(db: Session, *, conversation_id: uuid.UUID, actor_user_id: str) -> None:
    conv = db.query(AssistantConversation).filter(AssistantConversation.id == conversation_id).first()
    if not conv or conv.user_id != actor_user_id:
        raise PermissionError("Conversation not found for this user.")
    db.delete(conv)
    db.commit()


def process_chat_message(
    db: Session,
    *,
    message: str,
    conversation_id: Optional[uuid.UUID],
    actor_user_id: str,
) -> dict[str, Any]:
    cleaned = (message or "").strip()
    if not cleaned:
        raise ValueError("Message cannot be empty.")

    if conversation_id is not None:
        conv = db.query(AssistantConversation).filter(AssistantConversation.id == conversation_id).first()
        if not conv or conv.user_id != actor_user_id:
            raise PermissionError("Conversation not found for this user.")
    else:
        title = cleaned[:72] + ("..." if len(cleaned) > 72 else "")
        conv = AssistantConversation(user_id=actor_user_id, title=title)
        db.add(conv)
        db.flush()

    context_hint, context_refs = _build_safe_context_hint(db, conv.id)

    user_msg = AssistantMessage(
        conversation_id=conv.id,
        role="user",
        content=cleaned,
        metadata_json={},
    )
    db.add(user_msg)
    conv.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(user_msg)

    planned_calls, interpreter_mode, direct_reply, notice = _select_intent(
        cleaned,
        context_hint=context_hint,
        context_refs=context_refs,
    )

    result_payload: dict[str, Any] = {}
    secondary_results: list[dict[str, Any]] = []
    combined_messages: list[str] = []
    combined_refs: dict[str, Any] = dict(context_refs)
    follow_ups: list[str] = []
    primary_tool: Optional[str] = None

    if planned_calls:
        for tool_name, args in planned_calls:
            try:
                res = tools.dispatch_tool(
                    db,
                    tool_name=tool_name,
                    args=args,
                    conversation_id=conv.id,
                    actor_user_id=actor_user_id,
                    context_refs=combined_refs,
                )
                if res.get("context_refs"):
                    combined_refs.update(res["context_refs"])
                if res.get("follow_up_suggestions"):
                    follow_ups.extend(res["follow_up_suggestions"])
                if res.get("message"):
                    combined_messages.append(res["message"])

                # Prefer write_preview as primary interactive card if multi-tool includes one
                if not result_payload or res.get("kind") == "write_preview":
                    if result_payload:
                        secondary_results.append(result_payload)
                    result_payload = res
                    primary_tool = tool_name
                else:
                    secondary_results.append(res)
            except ValueError as exc:
                combined_messages.append(str(exc))
                if not result_payload:
                    result_payload = {"kind": "error", "error": str(exc)}
                    primary_tool = tool_name

        reply_text = "\n\n".join(combined_messages) if combined_messages else "Done."
    else:
        reply_text = direct_reply
        follow_ups = [
            "What issues did you find?",
            "Apply all recommended changes.",
            "Show my expenses for this month.",
        ]

    # Deduplicate follow-up chips cleanly
    dedup_follow_ups = list(dict.fromkeys(follow_ups))[:4]

    meta: dict[str, Any] = {
        "interpreter_mode": interpreter_mode,
        "notice": notice,
        "tool_name": primary_tool,
        "result": result_payload,
        "secondary_results": secondary_results,
        "context_refs": combined_refs,
        "follow_up_suggestions": dedup_follow_ups,
    }
    if result_payload.get("pending_action_id"):
        meta["pending_action_id"] = result_payload["pending_action_id"]
        meta["action_status"] = "PENDING"

    assistant_msg = AssistantMessage(
        conversation_id=conv.id,
        role="assistant",
        content=reply_text,
        metadata_json=meta,
    )
    db.add(assistant_msg)
    conv.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(assistant_msg)

    return {
        "conversation_id": str(conv.id),
        "conversation_title": conv.title,
        "user_message": {
            "id": str(user_msg.id),
            "role": "user",
            "content": user_msg.content,
            "metadata": {},
            "created_at": user_msg.created_at.isoformat(),
        },
        "assistant_message": {
            "id": str(assistant_msg.id),
            "role": "assistant",
            "content": assistant_msg.content,
            "metadata": meta,
            "created_at": assistant_msg.created_at.isoformat(),
        },
    }


def stream_chat_message(
    db: Session,
    *,
    message: str,
    conversation_id: Optional[uuid.UUID],
    actor_user_id: str,
) -> Iterator[str]:
    """Yield SSE events for progressive loading indicator and streamed response text."""
    yield f"data: {json.dumps({'type': 'status', 'text': 'Reviewing your Financial Health findings and request...'})}\n\n"
    payload = process_chat_message(
        db,
        message=message,
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
    )
    content = payload["assistant_message"]["content"]
    # Stream word-group chunks smoothly for responsive ChatGPT-style UX
    words = content.split(" ")
    chunk_size = 8
    for i in range(0, len(words), chunk_size):
        piece = " ".join(words[i : i + chunk_size])
        if i + chunk_size < len(words):
            piece += " "
        yield f"data: {json.dumps({'type': 'delta', 'text': piece})}\n\n"
    yield f"data: {json.dumps({'type': 'done', 'payload': payload})}\n\n"


def confirm_action(
    db: Session,
    *,
    pending_action_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    pending = (
        db.query(AssistantPendingAction)
        .filter(AssistantPendingAction.id == pending_action_id)
        .first()
    )
    if not pending:
        raise ValueError("Pending action not found.")
    result = tools.execute_confirmed_action(db, pending=pending, actor_user_id=actor_user_id)

    # Carry forward skipped findings from conversation so follow-up "Why didn't you fix the others?" stays accurate
    _, ctx_refs = _build_safe_context_hint(db, pending.conversation_id)
    rev_ids = result.get("revision_ids", [])
    if rev_ids:
        ctx_refs["last_revision_ids"] = rev_ids

    follow_ups = []
    if result.get("can_undo"):
        follow_ups.append("Undo the changes.")
    if ctx_refs.get("skipped_finding_ids"):
        follow_ups.append("Why didn't you fix the others?")
    follow_ups.append("Show my Financial Health summary.")

    msg = AssistantMessage(
        conversation_id=pending.conversation_id,
        role="assistant",
        content=result["message"],
        metadata_json={
            "kind": "action_executed",
            "pending_action_id": str(pending.id),
            "action_status": "CONFIRMED",
            "revision_id": result.get("primary_revision_id"),
            "revision_ids": rev_ids,
            "can_undo": result.get("can_undo", False),
            "context_refs": ctx_refs,
            "follow_up_suggestions": follow_ups,
        },
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return {
        **result,
        "assistant_message": {
            "id": str(msg.id),
            "role": "assistant",
            "content": msg.content,
            "metadata": msg.metadata_json,
            "created_at": msg.created_at.isoformat(),
        },
    }


def cancel_action(
    db: Session,
    *,
    pending_action_id: uuid.UUID,
    actor_user_id: str,
) -> dict[str, Any]:
    pending = (
        db.query(AssistantPendingAction)
        .filter(AssistantPendingAction.id == pending_action_id)
        .first()
    )
    if not pending:
        raise ValueError("Pending action not found.")
    if pending.user_id != actor_user_id:
        raise PermissionError("You do not have permission to cancel this action.")
    if pending.status != "PENDING":
        raise ValueError(f"Action is already {pending.status}.")
    pending.status = "CANCELLED"
    pending.confirmed_at = datetime.now(timezone.utc)
    msg = AssistantMessage(
        conversation_id=pending.conversation_id,
        role="assistant",
        content="Action cancelled. No changes were made to your records.",
        metadata_json={
            "kind": "action_cancelled",
            "pending_action_id": str(pending.id),
            "action_status": "CANCELLED",
            "follow_up_suggestions": ["What issues did you find?", "Show my expenses for this month."],
        },
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return {
        "status": "CANCELLED",
        "pending_action_id": str(pending.id),
        "assistant_message": {
            "id": str(msg.id),
            "role": "assistant",
            "content": msg.content,
            "metadata": msg.metadata_json,
            "created_at": msg.created_at.isoformat(),
        },
    }


def undo_revision_for_user(
    db: Session,
    *,
    revision_id: uuid.UUID,
    actor_user_id: str,
    conversation_id: Optional[uuid.UUID] = None,
) -> dict[str, Any]:
    rev = db.query(AuditRevision).filter(AuditRevision.id == revision_id).first()
    if not rev:
        raise ValueError("Revision not found.")
    if actor_user_id != "local-development-user" and rev.applied_by != actor_user_id:
        raise PermissionError("You do not have permission to undo this revision.")

    rolled_back = audit_service.rollback_revision(db, revision_id)
    out: dict[str, Any] = {
        "status": rolled_back.status,
        "revision_id": str(rolled_back.id),
        "message": "Correction undone. Previous transaction state has been restored.",
    }
    if conversation_id is not None:
        conv = db.query(AssistantConversation).filter(AssistantConversation.id == conversation_id).first()
        if conv and conv.user_id == actor_user_id:
            msg = AssistantMessage(
                conversation_id=conv.id,
                role="assistant",
                content=out["message"],
                metadata_json={
                    "kind": "action_undone",
                    "revision_id": str(rolled_back.id),
                    "revision_status": "ROLLED_BACK",
                    "follow_up_suggestions": ["Show my Financial Health summary."],
                },
            )
            db.add(msg)
            db.commit()
            db.refresh(msg)
            out["assistant_message"] = {
                "id": str(msg.id),
                "role": "assistant",
                "content": msg.content,
                "metadata": msg.metadata_json,
                "created_at": msg.created_at.isoformat(),
            }
    return out
