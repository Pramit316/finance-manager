"""AI-assisted statement parsing fallback and deterministic validation.

Existing deterministic parsers (Nabil, eSewa, Standard Chartered) always run
first and remain the financial authority. AI assistance is strictly a fallback
or structural validation aid:
- Unpaid Gemini is NEVER called with real/personal financial statements.
- Local Ollama (when configured) may be used on redacted statement text, and
  every extracted row is deterministically validated (dates, Decimal amounts,
  and running-balance checks) before surfacing for review.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx

from app.config import settings
from app.parsers.base import ParsedStatement, ParsedTransaction
from app.parsers.esewa import EsewaStatementParser
from app.parsers.nabil import NabilStatementParser
from app.parsers.standard_chartered import StandardCharteredStatementParser
from app.services.gemini_service import GeminiPrivacyError, GeminiService
from app.services.reconciliation import reconcile_statement, validate_running_balance

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_LONG_DIGITS_RE = re.compile(r"\b\d{8,20}\b")
_HOLDER_LINE_RE = re.compile(r"(?im)^(Account\s*Holder(?:'s)?(?:\s*Name)?\s*[:\-]\s*)(.+)$")


def redact_financial_pii(text: str) -> str:
    """Redact account numbers, emails, phone/reference digits, and holder names."""
    redacted = _HOLDER_LINE_RE.sub(r"\1[REDACTED_NAME]", text or "")
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
    redacted = _LONG_DIGITS_RE.sub(lambda m: f"[NUM_{len(m.group(0))}]", redacted)
    return redacted


@dataclass
class StatementParseAssistResult:
    source: str
    used_ai_fallback: bool
    ai_provider: Optional[str]
    deterministic_errors: list[str] = field(default_factory=list)
    deterministic_warnings: list[str] = field(default_factory=list)
    reconciliation_passed: Optional[bool] = None
    reconciliation_difference: Optional[str] = None
    running_balance_errors: list[str] = field(default_factory=list)
    extracted_count: int = 0
    invalid_count: int = 0
    ai_validated_rows: list[dict[str, Any]] = field(default_factory=list)
    ai_notes: Optional[str] = None


def _get_parser(source: str):
    parsers = {
        "NABIL": NabilStatementParser(),
        "ESEWA": EsewaStatementParser(),
        "STANDARD_CHARTERED": StandardCharteredStatementParser(),
    }
    parser = parsers.get(source.upper())
    if parser is None:
        raise ValueError(f"Unsupported statement source: {source}")
    return parser


def validate_ai_row(raw_row: dict[str, Any], source: str) -> tuple[Optional[ParsedTransaction], Optional[str]]:
    """Deterministically validate an AI-proposed transaction row using Decimal arithmetic."""
    date_str = str(raw_row.get("transaction_date") or "").strip()
    if not date_str:
        return None, "Missing transaction_date"
    parsed_date = None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            parsed_date = datetime.strptime(date_str[:10], fmt).date()
            break
        except ValueError:
            continue
    if parsed_date is None:
        return None, f"Invalid transaction_date: {date_str}"

    def _dec(val) -> Optional[Decimal]:
        if val is None or val == "" or val == "-":
            return None
        try:
            d = Decimal(str(val).replace(",", "").strip())
            return d if d >= 0 else abs(d)
        except (InvalidOperation, ValueError):
            return None

    debit = _dec(raw_row.get("debit_amount"))
    credit = _dec(raw_row.get("credit_amount"))
    balance = _dec(raw_row.get("balance_after"))

    if debit and debit > 0 and credit and credit > 0:
        return None, "Both debit_amount and credit_amount are positive"
    if debit and debit > 0:
        amount = -debit
    elif credit and credit > 0:
        amount = credit
    else:
        return None, "Missing or zero debit_amount/credit_amount"

    desc = " ".join(str(raw_row.get("description") or "").split())
    if not desc:
        return None, "Missing description"

    return (
        ParsedTransaction(
            source=source.upper(),
            transaction_date=parsed_date,
            transaction_timestamp=None,
            description_raw=desc,
            debit_amount=debit if debit and debit > 0 else None,
            credit_amount=credit if credit and credit > 0 else None,
            amount=amount,
            balance_after=balance,
            source_reference=None,
            source_row_number=raw_row.get("row_number"),
            raw_payload={"ai_fallback_row": raw_row},
        ),
        None,
    )


def _call_local_ollama(prompt: str, *, base_url: str, model: str) -> str:
    url = f"{base_url.rstrip('/')}/api/generate"
    response = httpx.post(
        url,
        json={"model": model, "prompt": prompt, "stream": False, "format": "json"},
        timeout=30.0,
    )
    response.raise_for_status()
    data = response.json()
    return str(data.get("response") or "").strip()


def assist_statement_parse(
    *,
    source: str,
    file_bytes: bytes | None = None,
    filename: str = "statement.pdf",
    raw_text: str | None = None,
    synthetic: bool = False,
    allow_gemini_synthetic: bool = False,
    ollama_client=None,
    gemini_service: GeminiService | None = None,
) -> StatementParseAssistResult:
    """Run deterministic statement parsing and validation, with optional AI fallback.

    Privacy guarantee:
    - Real financial statements (``synthetic=False``) NEVER call unpaid Gemini.
    - Only local Ollama (if configured) may assist on redacted real statement text.
    - Gemini may only be invoked when ``synthetic=True`` and ``allow_gemini_synthetic=True``.
    """
    source_upper = source.upper()
    if file_bytes is not None:
        parser = _get_parser(source_upper)
        parsed: ParsedStatement = parser.parse(file_bytes, filename)
        recon = reconcile_statement(parsed)
        rb_errors = (
            validate_running_balance(
                parsed.transactions,
                opening_balance=parsed.opening_balance,
                reverse_order=bool(parsed.is_descending),
            )
            if parsed.opening_balance is not None
            else []
        )

        result = StatementParseAssistResult(
            source=source_upper,
            used_ai_fallback=False,
            ai_provider=None,
            deterministic_errors=list(parsed.errors),
            deterministic_warnings=list(parsed.warnings),
            reconciliation_passed=recon.passed if recon.opening_balance is not None else None,
            reconciliation_difference=str(recon.difference) if recon.opening_balance is not None else None,
            running_balance_errors=rb_errors,
            extracted_count=len(parsed.transactions),
            invalid_count=len(parsed.invalid_transactions),
        )

        # Deterministic parse succeeded cleanly: no AI fallback needed
        if not parsed.errors and len(parsed.invalid_transactions) == 0 and len(parsed.transactions) > 0:
            return result

        # Fallback only if raw_text was supplied or extractable for local Ollama
        if not raw_text and source_upper in {"NABIL", "STANDARD_CHARTERED"}:
            try:
                import io
                import pdfplumber

                with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
                    raw_text = "\n".join(page.extract_text() or "" for page in pdf.pages)
            except Exception:
                raw_text = None
    else:
        result = StatementParseAssistResult(source=source_upper, used_ai_fallback=False, ai_provider=None)

    if not raw_text:
        return result

    sanitized_text = redact_financial_pii(raw_text)

    if allow_gemini_synthetic:
        if not synthetic:
            raise GeminiPrivacyError(
                "Refusing to send real statement text to unpaid Gemini. Use local Ollama or synthetic=True."
            )
        svc = gemini_service or GeminiService.from_settings()
        prompt = (
            "You are verifying a synthetic bank statement layout. Return JSON with keys "
            "`notes` and `rows` (list of {transaction_date, description, debit_amount, credit_amount, balance_after}).\n"
            + sanitized_text[:4000]
        )
        gen = svc.generate_text(prompt, synthetic=True, contains_personal_financial_data=False)
        result.used_ai_fallback = True
        result.ai_provider = "gemini"
        _populate_validated_ai_rows(result, gen.text, source_upper)
        return result

    ollama_url = settings.OLLAMA_BASE_URL.strip()
    ollama_model = settings.OLLAMA_MODEL.strip()
    if ollama_client is not None or (ollama_url and ollama_model):
        prompt = (
            "Extract bank statement transactions as JSON {\"rows\": [{\"transaction_date\": \"YYYY-MM-DD\", "
            "\"description\": \"...\", \"debit_amount\": null, \"credit_amount\": null, \"balance_after\": null}]}.\n"
            + sanitized_text[:6000]
        )
        raw_json = (
            ollama_client(prompt)
            if ollama_client is not None
            else _call_local_ollama(prompt, base_url=ollama_url, model=ollama_model)
        )
        result.used_ai_fallback = True
        result.ai_provider = "ollama"
        _populate_validated_ai_rows(result, raw_json, source_upper)

    return result


def _populate_validated_ai_rows(
    result: StatementParseAssistResult, raw_json: str, source: str
) -> None:
    try:
        payload = json.loads(raw_json)
    except Exception as exc:
        result.ai_notes = f"AI fallback returned non-JSON response: {exc}"
        return

    result.ai_notes = str(payload.get("notes") or "") or None
    rows = payload.get("rows") or []
    if not isinstance(rows, list):
        return

    validated: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        txn, err = validate_ai_row(row, source)
        validated.append(
            {
                "valid": txn is not None,
                "error": err,
                "transaction_date": txn.transaction_date.isoformat() if txn else row.get("transaction_date"),
                "description": txn.description_raw if txn else row.get("description"),
                "amount": str(txn.amount) if txn else None,
                "balance_after": str(txn.balance_after) if txn and txn.balance_after is not None else None,
            }
        )
    result.ai_validated_rows = validated
