"""Parser for Nabil transaction alert email bodies."""

import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser


@dataclass
class NabilEmailAlert:
    transaction_timestamp: datetime
    is_credit: bool
    amount: Decimal
    balance_after: Decimal | None
    remarks: str
    account_number: str | None
    sender: str
    received_at: datetime | None


class _BodyTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if text:
            self.parts.append(text)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"td", "th", "tr", "br", "p", "div"}:
            self.parts.append("\n")

    def text(self) -> str:
        return "\n".join(self.parts)


class _TableParser(HTMLParser):
    """Collect normalized rows and cells without depending on visual layout."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell_parts: list[str] = []
        self._in_cell = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell_parts = []
            self._in_cell = True

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"td", "th"} and self._in_cell and self._row is not None:
            value = " ".join("".join(self._cell_parts).split())
            self._row.append(html.unescape(value))
            self._cell_parts = []
            self._in_cell = False
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None


class NabilEmailParser:
    """Parse labelled Nabil alerts from HTML, with plain-text fallback."""

    _LABELS = {
        "transaction_date": r"Transaction\s+Date|Txn\s+Date|Date",
        "transaction_type": r"Transaction\s+Type|Txn\s+Type|Dr/?Cr",
        "transaction_amount": r"Transaction\s+Amount|Txn\s+Amount|Amount",
        "available_balance": r"Available\s+Balance|Balance",
        "remarks": r"Remarks?|Description|Particulars",
        "account_number": r"(?:Account\s+(?:Number|No\.?|#)|A/C\s*(?:No\.?|Number))",
    }

    _TABLE_KEY_ALIASES = {
        "transactiondate": "transaction_date",
        "txndate": "transaction_date",
        "date": "transaction_date",
        "transactiontype": "transaction_type",
        "txntype": "transaction_type",
        "type": "transaction_type",
        "drcr": "transaction_type",
        "transactionamount": "transaction_amount",
        "txnamount": "transaction_amount",
        "amount": "transaction_amount",
        "availablebalance": "available_balance",
        "balance": "available_balance",
        "remarks": "remarks",
        "remark": "remarks",
        "description": "remarks",
        "particulars": "remarks",
        "accountnumber": "account_number",
        "accountno": "account_number",
        "acno": "account_number",
    }

    def parse(
        self,
        body: str,
        *,
        sender: str,
        received_at: datetime | None = None,
        is_html: bool = False,
    ) -> NabilEmailAlert:
        text = self._to_text(body) if is_html else body
        text = html.unescape(text)
        values = self._extract_table_values(body) if is_html else None
        if not values or not values.get("transaction_date"):
            values = {name: self._extract_value(text, label) for name, label in self._LABELS.items()}
        elif not values.get("account_number"):
            account_match = re.search(
                r"(?:account\s+(?:number|no\.?|#)|a/c\s*(?:no\.?|number))\s*:?[ \t]*([0-9#*xX-]{4,})",
                text,
                re.IGNORECASE,
            )
            values["account_number"] = account_match.group(1) if account_match else None

        timestamp = self._parse_datetime(self._required(values, "transaction_date"))
        raw_type = self._required(values, "transaction_type").strip().lower()
        if raw_type in {"credit", "cr", "deposit", "deposited"}:
            is_credit = True
        elif raw_type in {"debit", "dr", "withdraw", "withdrawal", "withdrawn"}:
            is_credit = False
        else:
            raise ValueError(f"Unsupported transaction type: {raw_type}")

        amount = self._parse_decimal(self._required(values, "transaction_amount"))
        if amount <= 0:
            raise ValueError(f"Invalid non-positive transaction amount: {amount}")
        balance_text = values.get("available_balance")
        balance = self._parse_decimal(balance_text) if balance_text else None
        remarks = (values.get("remarks") or "").strip()
        account_number = (values.get("account_number") or "").strip() or None

        return NabilEmailAlert(
            transaction_timestamp=timestamp,
            is_credit=is_credit,
            amount=amount,
            balance_after=balance,
            remarks=remarks,
            account_number=account_number,
            sender=sender,
            received_at=received_at,
        )

    @staticmethod
    def _to_text(body: str) -> str:
        parser = _BodyTextParser()
        parser.feed(body)
        return parser.text()

    @classmethod
    def _extract_table_values(cls, body: str) -> dict[str, str | None] | None:
        parser = _TableParser()
        parser.feed(body)

        # 1. Horizontal header + value row layout
        for index, row in enumerate(parser.rows):
            row_keys = [
                cls._TABLE_KEY_ALIASES.get(re.sub(r"[^a-z]", "", cell.lower()))
                for cell in row
            ]
            if all(
                key in row_keys
                for key in ("transaction_date", "transaction_type", "transaction_amount")
            ):
                if index + 1 >= len(parser.rows):
                    continue
                values_row = parser.rows[index + 1]
                values = {key: None for key in cls._LABELS}
                for position, key in enumerate(row_keys):
                    if key and position < len(values_row):
                        values[key] = values_row[position]
                return values

        # 2. Vertical 2-column key-value table layout
        kv_values: dict[str, str | None] = {key: None for key in cls._LABELS}
        matched_kv = False
        for row in parser.rows:
            if len(row) >= 2:
                norm_key = cls._TABLE_KEY_ALIASES.get(re.sub(r"[^a-z]", "", row[0].lower()))
                if norm_key and kv_values.get(norm_key) is None:
                    kv_values[norm_key] = row[1]
                    matched_kv = True
        if matched_kv and kv_values.get("transaction_date") and kv_values.get("transaction_amount"):
            return kv_values

        return None

    @classmethod
    def _extract_value(cls, text: str, label: str) -> str | None:
        all_labels = "|".join(cls._LABELS.values())
        pattern = rf"(?:^|\n|\r|>)\s*(?:{label})\s*:?\s*(.*?)\s*(?=(?:{all_labels})\s*:?\s*|$)"
        match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        if match:
            return " ".join(match.group(1).split())
        return None

    @staticmethod
    def _required(values: dict[str, str | None], key: str) -> str:
        value = values.get(key)
        if not value:
            raise ValueError(f"Missing required field: {key}")
        return value

    @staticmethod
    def _parse_datetime(value: str) -> datetime:
        cleaned = " ".join(value.strip().split())
        normalized = cleaned.replace("Z", "+00:00")
        for candidate in (normalized, normalized.replace("/", "-")):
            try:
                result = datetime.fromisoformat(candidate)
                return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        for fmt in (
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y/%m/%d %H:%M:%S",
            "%d-%m-%Y %H:%M",
            "%d-%m-%Y %H:%M:%S",
            "%d/%m/%Y %H:%M",
            "%d/%m/%Y %H:%M:%S",
            "%Y-%m-%d %I:%M %p",
            "%d-%m-%Y %I:%M %p",
            "%d %b %Y %H:%M",
            "%d %b %Y %H:%M:%S",
            "%d %b %Y %I:%M %p",
        ):
            try:
                return datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        raise ValueError(f"Invalid transaction date: {value}")

    @staticmethod
    def _parse_decimal(value: str) -> Decimal:
        try:
            cleaned = re.sub(r"^(?:NPR|NRs\.?|Rs\.?|USD|INR)\s*", "", value.strip(), flags=re.IGNORECASE)
            cleaned = re.sub(r"\s*(?:NPR|NRs\.?|Rs\.?|USD|INR)\.?$", "", cleaned, flags=re.IGNORECASE)
            return Decimal(cleaned.replace(",", "").strip())
        except (InvalidOperation, AttributeError) as exc:
            raise ValueError(f"Invalid monetary value: {value}") from exc

    @staticmethod
    def parse_received_at(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            result = parsedate_to_datetime(value)
            return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None
