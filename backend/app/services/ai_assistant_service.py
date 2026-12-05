"""Conversational AI agent orchestration with Gemini function calling, privacy filtering,
deterministic local fallback, preview/confirmation workflow, and conversation history.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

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
    "You are FinTrack's intent interpreter. Your ONLY job is to select one permitted "
    "FinTrack tool and extract structured arguments from the user's privacy-scrubbed request. "
    "Never invent SQL, Python, shell commands, or user IDs. Preserve placeholder tokens "
    "such as MERCHANT_1, REF_1, or AMOUNT_1 verbatim inside tool arguments when present. "
    "For write intents (delete, categorise, update, merge, reconcile, undo), ALWAYS pick the "
    "corresponding preview_* tool. Never perform unconfirmed writes."
)

# Standard JSON-schema declarations compatible with google.genai FunctionDeclaration
GEMINI_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "search_transactions",
        "description": "Search transactions by keyword, merchant, account name, category, transaction kind, or date range.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "search_query": {"type": "STRING", "description": "Keyword, payee, or placeholder token such as MERCHANT_1."},
                "account_name": {"type": "STRING", "description": "Account or bank name such as Nabil or eSewa."},
                "category": {"type": "STRING"},
                "transaction_kind": {"type": "STRING", "description": "EXPENSE, INCOME, INTERNAL_TRANSFER, REFUND, BANK_FEE, TAX, or UNKNOWN."},
                "period": {"type": "STRING", "description": "this_month, last_month, this_year, last_30_days, or all_time."},
                "date_from": {"type": "STRING", "description": "YYYY-MM-DD"},
                "date_to": {"type": "STRING", "description": "YYYY-MM-DD"},
                "limit": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "get_uncategorised_transactions",
        "description": "List transactions that do not have a spending category or clear classification yet.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
                "period": {"type": "STRING"},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "limit": {"type": "INTEGER"},
            },
        },
    },
    {
        "name": "get_unknown_transactions",
        "description": "List transactions marked with transaction kind UNKNOWN, optionally restricted to Rs. 0.00 entries.",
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
        "description": "Find potential duplicate transactions across bank statements, wallets, and Gmail alerts (read-only).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "run_transaction_audit",
        "description": "Run a deterministic financial audit to check why an account balance is incorrect, detect anomalies, or find transactions missing from Gmail sync.",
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
        "description": "Calculate deterministic income totals for a period or account, excluding internal transfers.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "period": {"type": "STRING", "description": "this_month, last_month, this_year, last_30_days, or all_time."},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "calculate_expenses",
        "description": "Calculate deterministic expense/spending totals and category breakdown for a period, category, or account.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "period": {"type": "STRING", "description": "this_month, last_month, this_year, last_30_days, or all_time."},
                "date_from": {"type": "STRING"},
                "date_to": {"type": "STRING"},
                "account_name": {"type": "STRING"},
                "category": {"type": "STRING"},
            },
        },
    },
    {
        "name": "calculate_account_balance",
        "description": "Get latest deterministic account balances and flag any open balance issues.",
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
        "description": "Summarize spending by category for a period or account.",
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
        "description": "Preview deleting specific filtered transactions (for example all unknown transactions with zero amounts). Never executes without explicit confirmation.",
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
        "description": "Preview categorising matching transactions (for example all MERCHANT_1 payments as Groceries). Requires user confirmation.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "search_query": {"type": "STRING", "description": "Merchant or keyword or placeholder token like MERCHANT_1."},
                "category": {"type": "STRING", "description": "Target category name such as Groceries, Food & Dining, Transport."},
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
        "description": "Preview updating a single matched transaction's category, type, merchant, or amount. Requires confirmation.",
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
        "description": "Preview safely merging duplicate cross-source transactions. Requires confirmation.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "preview_reconciliation",
        "description": "Preview applying deterministic audit and reconciliation fixes across accounts. Requires confirmation.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "account_name": {"type": "STRING"},
            },
        },
    },
    {
        "name": "preview_undo_last_correction",
        "description": "Preview undoing the most recent applied transaction correction or audit revision. Requires confirmation.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "revision_id": {"type": "STRING"},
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

    # Block multi-line financial dumps or credentials from ever reaching unpaid cloud models
    non_empty_lines = [ln for ln in raw.splitlines() if ln.strip()]
    if _CREDENTIAL_RE.search(raw):
        return SanitizedPrompt(
            scrubbed_text="",
            placeholder_map={},
            block_cloud=True,
            block_reason="Sensitive credentials detected; processed locally only.",
        )
    if len(non_empty_lines) >= 3 and len(raw) > 220:
        return SanitizedPrompt(
            scrubbed_text="",
            placeholder_map={},
            block_cloud=True,
            block_reason="Multi-line financial data detected; processed locally only.",
        )
    if re.search(r"\b\d{10,}\b", raw):
        return SanitizedPrompt(
            scrubbed_text="",
            placeholder_map={},
            block_cloud=True,
            block_reason="Sensitive account/phone number detected; processed locally only.",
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

    # Mask quoted search phrases
    def _mask_quote(m: re.Match) -> str:
        inner = m.group(1) or m.group(2) or ""
        if inner.lower() in _SAFE_DOMAIN_WORDS:
            return m.group(0)
        return _next_token("MERCHANT", inner)

    scrubbed = _QUOTED_PHRASE_RE.sub(_mask_quote, scrubbed)

    # Mask merchant target inside categorise command so payee names stay off unpaid Gemini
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


def parse_intent_locally(user_prompt: str) -> tuple[str | None, dict[str, Any], str]:
    """Deterministic local natural-language command parser (privacy-safe & offline fallback)."""
    raw = (user_prompt or "").strip()
    low = raw.lower()
    common = _extract_period_and_account(raw)

    # 1. Undo / rollback
    if any(w in low for w in ("undo", "rollback", "roll back", "revert")):
        return "preview_undo_last_correction", {}, ""

    # 2. Delete / remove unknown or zero-amount transactions
    if any(w in low for w in ("delete", "remove", "clean up", "cleanup", "purge")):
        if "duplicate" in low:
            return "preview_merge_duplicates", common, ""
        unknown_only = "unknown" in low
        zero_only = "zero" in low or "0.00" in low or "rs. 0" in low or "zero-amount" in low
        args = {**common, "unknown_only": unknown_only, "zero_amount_only": zero_only}
        if not unknown_only and not zero_only:
            m = re.search(r'(?i)(?:delete|remove)\s+(?:all\s+)?(?:transactions?\s+(?:for|matching)\s+)?"?([a-z0-9 &_-]{2,40})"?', raw)
            if m:
                args["search_query"] = m.group(1).strip()
        return "preview_delete_transactions", args, ""

    # 3. Categorise / tag X as Y
    cat_match = _CATEGORISE_PHRASE_RE.search(raw)
    if cat_match:
        target = cat_match.group(1).strip().strip("'\"")
        target_cat = cat_match.group(2).strip().strip("'\"")
        return (
            "preview_update_category",
            {**common, "search_query": target, "category": target_cat},
            "",
        )

    # 4. Merge duplicates / apply reconciliation
    if ("merge" in low or "consolidate" in low) and "duplicate" in low:
        return "preview_merge_duplicates", common, ""
    if any(w in low for w in ("reconcile", "auto-fix", "autofix", "fix audit", "apply reconciliation")):
        return "preview_reconciliation", common, ""

    # 5. Find / show duplicates
    if "duplicate" in low:
        return "find_duplicate_transactions", common, ""

    # 6. Gmail sync missing or account balance incorrect or audit check
    if "gmail" in low:
        return "run_transaction_audit", {**common, "include_gmail_gap_check": True}, ""
    if ("balance" in low and any(w in low for w in ("incorrect", "wrong", "mismatch", "why", "off", "broken"))) or any(
        w in low for w in ("audit", "health check", "issues", "anomalies")
    ):
        return "run_transaction_audit", {**common, "include_gmail_gap_check": False}, ""

    # 7. Uncategorised / unknown listings
    if "uncategorised" in low or "uncategorized" in low or "missing category" in low or "without category" in low:
        return "get_uncategorised_transactions", common, ""
    if "unknown" in low:
        zero_only = "zero" in low or "0.00" in low
        return "get_unknown_transactions", {**common, "zero_amount_only": zero_only}, ""

    # 8. Account balances & analytics
    if "balance" in low:
        return "calculate_account_balance", common, ""
    if "category" in low and any(w in low for w in ("summary", "breakdown", "total", "totals", "by category")):
        return "get_category_summary", common, ""
    if any(w in low for w in ("income", "earned", "earnings", "salary received")):
        return "calculate_income", common, ""
    if any(w in low for w in ("expense", "expenses", "spending", "spent")):
        return "calculate_expenses", common, ""

    # 9. General transaction search
    search_match = re.search(
        r"(?i)(?:search|find|show|list|get)\s+(?:me\s+)?(?:all\s+)?(?:transactions?|payments?)\s+(?:for|from|at|to|matching|with)\s+(.+?)\.?$",
        raw,
    )
    if search_match:
        return "search_transactions", {**common, "search_query": search_match.group(1).strip().strip("'\"")}, ""
    if any(w in low for w in ("transactions", "recent payments", "recent spending")):
        return "search_transactions", common, ""

    return (
        None,
        {},
        "I didn't recognise a supported financial command there. Try asking to show expenses for this month, find uncategorised transactions, check why your balance is incorrect, find duplicates, or categorise a merchant.",
    )


def _select_intent(
    user_prompt: str,
) -> tuple[str | None, dict[str, Any], str, str, Optional[str]]:
    """Return (tool_name, args, interpreter_mode, direct_reply, notice)."""
    sanitized = sanitize_prompt_for_gemini(user_prompt)
    if sanitized.block_cloud:
        tool_name, args, direct = parse_intent_locally(user_prompt)
        return tool_name, args, "local_privacy_guard", direct, sanitized.block_reason

    svc = GeminiService.from_settings()
    if not svc.configured:
        tool_name, args, direct = parse_intent_locally(user_prompt)
        return (
            tool_name,
            args,
            "local_deterministic",
            direct,
            "Gemini API key not configured — handled locally with deterministic intent parsing.",
        )

    try:
        res = svc.select_tool_call(
            sanitized_prompt=sanitized.scrubbed_text,
            system_instruction=SYSTEM_INSTRUCTION,
            declarations=GEMINI_TOOL_DECLARATIONS,
            contains_personal_financial_data=False,
        )
        if res.function_name and res.function_name in tools.ALLOWED_TOOL_NAMES:
            restored_args = _restore_placeholders(res.arguments, sanitized.placeholder_map)
            return res.function_name, restored_args, f"gemini ({res.model})", "", None

        # Gemini returned text without a tool call — verify with local parser if obvious command
        local_tool, local_args, local_msg = parse_intent_locally(user_prompt)
        if local_tool:
            return local_tool, local_args, "local_deterministic", "", None
        return None, {}, f"gemini ({res.model})", res.text or local_msg, None

    except GeminiQuotaError as exc:
        tool_name, args, direct = parse_intent_locally(user_prompt)
        return tool_name, args, "local_fallback_quota", direct, str(exc)
    except GeminiRegionError as exc:
        tool_name, args, direct = parse_intent_locally(user_prompt)
        return tool_name, args, "local_fallback_region", direct, str(exc)
    except (GeminiNotConfigured, GeminiTierError, GeminiPrivacyError, GeminiServiceError) as exc:
        tool_name, args, direct = parse_intent_locally(user_prompt)
        return tool_name, args, "local_fallback", direct, str(exc)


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

    tool_name, args, interpreter_mode, direct_reply, notice = _select_intent(cleaned)

    result_payload: dict[str, Any] = {}
    reply_text = direct_reply
    if tool_name is not None:
        try:
            result_payload = tools.dispatch_tool(
                db,
                tool_name=tool_name,
                args=args,
                conversation_id=conv.id,
                actor_user_id=actor_user_id,
            )
            reply_text = result_payload.get("message") or "Completed."
        except ValueError as exc:
            reply_text = str(exc)
            result_payload = {"kind": "error", "error": str(exc)}

    meta: dict[str, Any] = {
        "interpreter_mode": interpreter_mode,
        "notice": notice,
        "tool_name": tool_name,
        "result": result_payload,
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

    # Append confirmation message into conversation history
    msg = AssistantMessage(
        conversation_id=pending.conversation_id,
        role="assistant",
        content=result["message"],
        metadata_json={
            "kind": "action_executed",
            "pending_action_id": str(pending.id),
            "action_status": "CONFIRMED",
            "revision_id": result.get("primary_revision_id"),
            "revision_ids": result.get("revision_ids", []),
            "can_undo": result.get("can_undo", False),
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
        content="Action cancelled. No changes were made to your transactions.",
        metadata_json={
            "kind": "action_cancelled",
            "pending_action_id": str(pending.id),
            "action_status": "CANCELLED",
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
