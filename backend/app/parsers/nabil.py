"""Nabil Bank PDF statement parser.

Geometry-based extraction using pdfplumber.
Dynamically detects column boundaries from the statement table header on each
page (with verified fallback boundaries for legacy layouts), reconstructs
multi-line descriptions, excludes repeated headers/footers and opening/closing
balance rows, validates monetary values with Decimal, and detects ordering.
"""

import io
import logging
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Optional

import pdfplumber

from app.parsers.base import ParsedStatement, ParsedTransaction, StatementParser

logger = logging.getLogger(__name__)

# Verified fallback x-boundary regions for legacy landscape Nabil statements (842x900)
COL_BOUNDARIES: dict[str, tuple[float, float]] = {
    "sn": (40.0, 130.0),
    "date": (130.0, 260.0),
    "description": (260.0, 410.0),
    "withdraw": (410.0, 520.0),
    "deposit": (520.0, 650.0),
    "balance": (650.0, 770.0),
}

_FOOTER_PATTERNS = (
    "the statement reflects account transaction",
    "intended solely for information",
    "intended to be utilized as an official record",
    "for a certified statement",
    "please visit your nearest nabil",
    "this is a computer generated statement",
    "does not require signature",
)

_METADATA_ROW_PHRASES = (
    "opening balance",
    "closing balance",
    "brought forward",
    "carried forward",
    "balance b/f",
    "balance c/f",
)

_HEADER_SYNONYMS: dict[str, tuple[str, ...]] = {
    "sn": ("s.n", "s.n.", "sn", "s.no", "s.no.", "sr.no", "sr.no.", "sl.no"),
    "date": ("transaction date", "txn date", "tran date", "date"),
    "value_date": ("value date", "val date"),
    "reference": ("reference", "ref", "ref no", "ref. no", "cheque no", "chq no", "tran id", "txn id"),
    "description": ("description", "particulars", "details", "narration", "remarks"),
    "withdraw": ("withdraw", "withdrawal", "withdrawals", "debit", "debit amount", "dr", "dr."),
    "deposit": ("deposit", "deposits", "credit", "credit amount", "cr", "cr."),
    "balance": ("balance", "running balance", "available balance"),
}

_NUMERIC_TOKEN_RE = re.compile(r"^(?:-+|(?:\(?[+-]?(?:[\d,]+\.?\d*|\.\d+)\)?))$")
_DATE_PREFIX_RE = re.compile(
    r"^(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|\d{1,2}\s+[A-Za-z]{3}\s+\d{4})"
    r"(?:\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[APap][Mm])?))?"
)


class NabilStatementParser(StatementParser):
    """Parser for Nabil Bank electronic PDF statements."""

    def parse(self, file_bytes: bytes, filename: str) -> ParsedStatement:
        result = ParsedStatement(source="NABIL", currency="NPR")

        try:
            pdf = pdfplumber.open(io.BytesIO(file_bytes))
        except Exception as exc:
            result.errors.append(f"Failed to open PDF: {exc}")
            return result

        all_transactions: list[ParsedTransaction] = []
        last_boundaries: dict[str, tuple[float, float]] | None = None

        try:
            if not pdf.pages:
                result.errors.append("PDF contains no pages")
                return result

            for page_num, page in enumerate(pdf.pages):
                words = page.extract_words(
                    x_tolerance=2,
                    y_tolerance=3,
                    keep_blank_chars=False,
                )

                # Extract metadata from the first page (and fill any missing fields later)
                if page_num == 0 or result.account_number is None or result.opening_balance is None:
                    self._extract_metadata(words, page.extract_text() or "", result)

                page_rows, detected_boundaries = self._extract_transaction_rows(
                    words,
                    page_width=float(page.width or 842.0),
                    page_height=float(page.height or 900.0),
                    fallback_boundaries=last_boundaries,
                )
                if detected_boundaries:
                    last_boundaries = detected_boundaries

                page_txns = self._build_transactions(page_rows, result)
                all_transactions.extend(page_txns)
        finally:
            pdf.close()

        if not all_transactions and not result.invalid_transactions:
            result.errors.append("No Nabil transactions could be extracted from the PDF")
            return result

        # Determine ordering and validate/reconcile running balances
        self._detect_ordering_and_validate_balances(all_transactions, result)

        # Separate valid transactions from unresolved invalid/zero-amount rows
        valid_transactions: list[ParsedTransaction] = []
        for txn in all_transactions:
            if txn.needs_review:
                result.invalid_transactions.append(
                    {
                        "source_row_number": txn.source_row_number,
                        "transaction_date": txn.transaction_date.isoformat() if txn.transaction_date else None,
                        "description": txn.description_raw,
                        "balance_after": str(txn.balance_after) if txn.balance_after is not None else None,
                        "error": txn.validation_error or "Invalid or missing transaction amount",
                        "raw_payload": txn.raw_payload,
                    }
                )
                result.warnings.append(
                    f"Row {txn.source_row_number or '?'}: {txn.validation_error or 'Flagged for review'}"
                )
            else:
                txn.currency = result.currency
                valid_transactions.append(txn)

        result.transactions = valid_transactions

        total_debit = Decimal("0")
        total_credit = Decimal("0")
        for txn in result.transactions:
            if txn.debit_amount:
                total_debit += txn.debit_amount
            if txn.credit_amount:
                total_credit += txn.credit_amount
        result.total_debit = total_debit
        result.total_credit = total_credit

        return result

    def _extract_metadata(self, words: list, page_text: str, result: ParsedStatement) -> None:
        """Extract statement-level metadata from page text and words."""
        # Prefer line-grouped text from words if page_text is empty
        text_content = page_text or " ".join(w["text"] for w in words)
        flat_text = " ".join(text_content.split())

        if result.account_number is None:
            acct_match = re.search(
                r"Account\s*(?:Number|No\.?)\s*[:\-]?\s*([0-9#*xX-]{4,})",
                flat_text,
                re.IGNORECASE,
            )
            if acct_match:
                result.account_number = acct_match.group(1).strip()

        if result.period_from is None:
            from_match = re.search(
                r"From\s*Date\s*[:\-]?\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4})",
                flat_text,
                re.IGNORECASE,
            )
            if from_match:
                result.period_from = self._parse_date_str(from_match.group(1))

        if result.period_to is None:
            to_match = re.search(
                r"To\s*Date\s*[:\-]?\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4})",
                flat_text,
                re.IGNORECASE,
            )
            if to_match:
                result.period_to = self._parse_date_str(to_match.group(1))

        if result.opening_balance is None:
            ob_match = re.search(
                r"Opening\s*Balance\s*[:\-]?\s*(?:NPR|Rs\.?|USD|INR)?\s*([\d,]+\.?\d*)",
                flat_text,
                re.IGNORECASE,
            )
            if ob_match:
                result.opening_balance = self._parse_decimal(ob_match.group(1))

        if result.closing_balance is None:
            cb_match = re.search(
                r"Closing\s*Balance\s*[:\-]?\s*(?:NPR|Rs\.?|USD|INR)?\s*([\d,]+\.?\d*)",
                flat_text,
                re.IGNORECASE,
            )
            if cb_match:
                result.closing_balance = self._parse_decimal(cb_match.group(1))

        currency_match = re.search(
            r"Currency\s*(?:Code)?\s*[:\-]?\s*(NPR|USD|INR|EUR|GBP|AUD)\b",
            flat_text,
            re.IGNORECASE,
        )
        if currency_match:
            result.currency = currency_match.group(1).upper()

    @staticmethod
    def _group_words_into_lines(words: list[dict], y_tolerance: float = 4.5) -> list[list[dict]]:
        """Group extracted pdfplumber words into visual lines sorted top-to-bottom, left-to-right."""
        if not words:
            return []
        sorted_words = sorted(words, key=lambda w: (w["top"], w["x0"]))
        lines: list[list[dict]] = []
        current_line: list[dict] = [sorted_words[0]]
        anchor_top = sorted_words[0]["top"]

        for word in sorted_words[1:]:
            if abs(word["top"] - anchor_top) <= y_tolerance:
                current_line.append(word)
            else:
                current_line.sort(key=lambda w: w["x0"])
                lines.append(current_line)
                current_line = [word]
                anchor_top = word["top"]
        if current_line:
            current_line.sort(key=lambda w: w["x0"])
            lines.append(current_line)
        return lines

    @staticmethod
    def _is_footer_or_disclaimer(line_text: str) -> bool:
        lower = " ".join(line_text.lower().split())
        if any(phrase in lower for phrase in _FOOTER_PATTERNS):
            return True
        if re.match(r"^page\s+\d+(?:\s+of\s+\d+)?$", lower):
            return True
        return False

    def _detect_header_and_boundaries(
        self,
        lines: list[list[dict]],
        page_width: float,
    ) -> tuple[Optional[float], Optional[dict[str, tuple[float, float]]]]:
        """Find the transaction table header line and compute dynamic column x-boundaries."""
        for idx, line in enumerate(lines):
            line_text = " ".join(w["text"] for w in line).lower()
            has_desc = any(tok in line_text for tok in _HEADER_SYNONYMS["description"])
            has_wd = any(tok in line_text for tok in _HEADER_SYNONYMS["withdraw"])
            has_dp = any(tok in line_text for tok in _HEADER_SYNONYMS["deposit"])
            has_bal = any(tok in line_text for tok in _HEADER_SYNONYMS["balance"])
            has_date = "date" in line_text

            if not (has_date and has_desc and (has_wd or has_dp) and has_bal):
                continue

            # Merge words in the same column header that sit close horizontally (e.g. "Transaction" + "Date")
            header_groups: list[dict] = []
            for word in line:
                if (
                    header_groups
                    and word["x0"] - header_groups[-1]["x1"] <= 8.0
                    and not self._matches_single_header_label(header_groups[-1]["text"])
                ):
                    header_groups[-1]["text"] += " " + word["text"]
                    header_groups[-1]["x1"] = max(header_groups[-1]["x1"], word["x1"])
                    header_groups[-1]["bottom"] = max(
                        header_groups[-1]["bottom"], word.get("bottom", word["top"] + 10)
                    )
                else:
                    header_groups.append(
                        {
                            "text": word["text"],
                            "x0": float(word["x0"]),
                            "x1": float(word["x1"]),
                            "top": float(word["top"]),
                            "bottom": float(word.get("bottom", word["top"] + 10)),
                        }
                    )

            # Also check if a second header line sits immediately below (e.g. "Transaction" / "Date")
            header_bottom = max(g["bottom"] for g in header_groups)
            if idx + 1 < len(lines):
                next_line = lines[idx + 1]
                next_top = min(w["top"] for w in next_line)
                next_text = " ".join(w["text"] for w in next_line).lower()
                if 0 < next_top - header_bottom <= 12 and not any(ch.isdigit() for ch in next_text):
                    if any(k in next_text for k in ("date", "amount", "balance", "number", "no")):
                        for word in next_line:
                            w_center = (word["x0"] + word["x1"]) / 2
                            closest = min(
                                header_groups,
                                key=lambda g: abs(((g["x0"] + g["x1"]) / 2) - w_center),
                            )
                            if abs(((closest["x0"] + closest["x1"]) / 2) - w_center) <= 45:
                                closest["text"] += " " + word["text"]
                                closest["x0"] = min(closest["x0"], float(word["x0"]))
                                closest["x1"] = max(closest["x1"], float(word["x1"]))
                                closest["bottom"] = max(
                                    closest["bottom"], float(word.get("bottom", word["top"] + 10))
                                )
                        header_bottom = max(g["bottom"] for g in header_groups)

            matched_cols: list[tuple[str, dict]] = []
            for group in header_groups:
                col_name = self._match_header_column(group["text"])
                if col_name and all(existing != col_name for existing, _ in matched_cols):
                    matched_cols.append((col_name, group))

            if not any(c == "withdraw" for c, _ in matched_cols) and not any(
                c == "deposit" for c, _ in matched_cols
            ):
                continue

            matched_cols.sort(key=lambda item: (item[1]["x0"] + item[1]["x1"]) / 2)

            # Compute initial boundaries between adjacent matched columns
            boundaries: dict[str, tuple[float, float]] = {}
            for pos, (col_name, grp) in enumerate(matched_cols):
                if pos == 0:
                    left = max(0.0, grp["x0"] - 45.0)
                else:
                    prev_name, prev_grp = matched_cols[pos - 1]
                    if prev_name == "description" and col_name in ("withdraw", "deposit", "reference"):
                        # Description text is left-aligned and can run wider than its centered header
                        gap = grp["x0"] - prev_grp["x1"]
                        left = grp["x0"] - max(18.0, min(42.0, gap * 0.4))
                    else:
                        prev_center = (prev_grp["x0"] + prev_grp["x1"]) / 2
                        cur_center = (grp["x0"] + grp["x1"]) / 2
                        left = (prev_center + cur_center) / 2

                if pos == len(matched_cols) - 1:
                    right = min(page_width, max(grp["x1"] + 60.0, page_width - 10.0))
                else:
                    next_name, next_grp = matched_cols[pos + 1]
                    if col_name == "description" and next_name in ("withdraw", "deposit", "reference"):
                        gap = next_grp["x0"] - grp["x1"]
                        right = next_grp["x0"] - max(18.0, min(42.0, gap * 0.4))
                    else:
                        cur_center = (grp["x0"] + grp["x1"]) / 2
                        next_center = (next_grp["x0"] + next_grp["x1"]) / 2
                        right = (cur_center + next_center) / 2

                boundaries[col_name] = (left, right)

            # Refine boundary between description and the first numeric/amount column
            # using actual numeric/dash tokens in the data region.
            if "description" in boundaries:
                desc_idx = [i for i, (name, _) in enumerate(matched_cols) if name == "description"][0]
                if desc_idx + 1 < len(matched_cols):
                    next_col_name, next_grp = matched_cols[desc_idx + 1]
                    if next_col_name in ("withdraw", "deposit"):
                        refined_split = self._refine_description_numeric_split(
                            lines[idx + 1 :],
                            desc_header_x0=matched_cols[desc_idx][1]["x0"],
                            next_header_x0=next_grp["x0"],
                            next_header_x1=next_grp["x1"],
                            current_split=boundaries["description"][1],
                        )
                        d_left, _ = boundaries["description"]
                        _, n_right = boundaries[next_col_name]
                        if d_left < refined_split < n_right:
                            boundaries["description"] = (d_left, refined_split)
                            boundaries[next_col_name] = (refined_split, n_right)

            return header_bottom, boundaries

        return None, None

    @staticmethod
    def _refine_description_numeric_split(
        data_lines: list[list[dict]],
        *,
        desc_header_x0: float,
        next_header_x0: float,
        next_header_x1: float,
        current_split: float,
    ) -> float:
        """Refine the x-split between Description and Withdraw using actual data gutters."""
        desc_right_edges: list[float] = []
        numeric_left_edges: list[float] = []
        for line in data_lines:
            line_text = " ".join(w["text"] for w in line)
            if NabilStatementParser._is_footer_or_disclaimer(line_text):
                continue
            for w in line:
                txt = w["text"].strip()
                x0, x1 = float(w["x0"]), float(w["x1"])
                center = (x0 + x1) / 2
                if _NUMERIC_TOKEN_RE.match(txt) and next_header_x0 - 45.0 <= center <= next_header_x1 + 35.0:
                    numeric_left_edges.append(x0)
                elif desc_header_x0 - 50.0 <= x0 < next_header_x0 - 5.0 and not _NUMERIC_TOKEN_RE.match(txt):
                    if x1 < next_header_x0 + 5.0:
                        desc_right_edges.append(x1)
        if desc_right_edges and numeric_left_edges:
            max_desc = max(desc_right_edges)
            min_num = min(numeric_left_edges)
            if max_desc < min_num:
                return (max_desc + min_num) / 2
        return current_split

    @staticmethod
    def _matches_single_header_label(text: str) -> bool:
        cleaned = " ".join(text.strip().lower().split())
        for synonyms in _HEADER_SYNONYMS.values():
            if cleaned in synonyms:
                return True
        return False

    @staticmethod
    def _match_header_column(text: str) -> Optional[str]:
        cleaned = " ".join(text.strip().lower().split())
        # Check multi-word exact matches first
        for col_name, synonyms in _HEADER_SYNONYMS.items():
            if cleaned in synonyms:
                return col_name
        # Substring fallback for composite header labels
        for col_name in ("value_date", "date", "sn", "reference", "description", "withdraw", "deposit", "balance"):
            for syn in _HEADER_SYNONYMS[col_name]:
                if len(syn) >= 3 and syn in cleaned:
                    return col_name
        return None

    def _extract_transaction_rows(
        self,
        words: list,
        *,
        page_width: float,
        page_height: float,
        fallback_boundaries: Optional[dict[str, tuple[float, float]]],
    ) -> tuple[list[dict], Optional[dict[str, tuple[float, float]]]]:
        """Assign words to columns based on dynamic header boundaries and group by visual line."""
        raw_lines = self._group_words_into_lines(words, y_tolerance=4.5)
        if not raw_lines:
            return [], None

        header_bottom, detected_boundaries = self._detect_header_and_boundaries(raw_lines, page_width)
        boundaries = detected_boundaries or fallback_boundaries or COL_BOUNDARIES
        table_top = header_bottom if header_bottom is not None else 0.0

        # Filter to lines strictly below the header and excluding page footers
        rows: list[dict] = []
        for line in raw_lines:
            line_top = min(float(w["top"]) for w in line)
            if line_top <= table_top + 1.0:
                continue

            full_line_text = " ".join(w["text"] for w in line)
            if self._is_footer_or_disclaimer(full_line_text):
                continue

            # Skip repeated header rows on pages without table_top
            lower_line = full_line_text.lower()
            if (
                "transaction date" in lower_line
                and "description" in lower_line
                and ("withdraw" in lower_line or "debit" in lower_line)
            ):
                continue

            row: dict = {"top": line_top, "raw_line": full_line_text}
            for col_name in boundaries:
                col_words = []
                for w in line:
                    x_center = (float(w["x0"]) + float(w["x1"])) / 2
                    col = self._assign_column(x_center, boundaries)
                    if col == col_name:
                        col_words.append(w)
                if col_words:
                    col_words.sort(key=lambda w: w["x0"])
                    row[col_name] = " ".join(w["text"] for w in col_words)
            if any(k in row for k in boundaries):
                rows.append(row)

        return rows, detected_boundaries

    @staticmethod
    def _assign_column(x: float, boundaries: dict[str, tuple[float, float]]) -> Optional[str]:
        """Map an x-coordinate to a column name."""
        for col_name, (x_min, x_max) in boundaries.items():
            if x_min <= x <= x_max:
                return col_name
        return None

    def _build_transactions(
        self, rows: list[dict], result: ParsedStatement
    ) -> list[ParsedTransaction]:
        """Build logical transactions from raw visual rows, handling multi-line descriptions."""
        if not rows:
            return []

        # Exclude metadata rows (Opening Balance, Closing Balance, etc.) before grouping
        filtered_rows: list[dict] = []
        for row in rows:
            desc_lower = " ".join(row.get("description", "").lower().split())
            raw_lower = " ".join(row.get("raw_line", "").lower().split())
            if any(phrase in desc_lower or phrase in raw_lower for phrase in _METADATA_ROW_PHRASES):
                continue
            sn_lower = row.get("sn", "").strip().lower()
            if sn_lower in ("s.n", "s.n.", "sn", "s.no", "s.no."):
                continue
            filtered_rows.append(row)

        if not filtered_rows:
            return []

        # 1. Identify anchor rows (primary: integer S.N; fallback: date + amount/balance)
        anchors: list[dict] = []
        for idx, row in enumerate(filtered_rows):
            sn_clean = row.get("sn", "").strip().rstrip(".")
            if sn_clean.isdigit():
                anchors.append(
                    {
                        "sn_num": int(sn_clean),
                        "top": row["top"],
                        "anchor_idx": idx,
                        "rows": [],
                    }
                )

        if not anchors:
            # Fallback if S.N column is absent: anchor on lines with a valid transaction date
            seq = 0
            for idx, row in enumerate(filtered_rows):
                date_val = self._parse_date_str(row.get("date", ""))
                if date_val is not None and (
                    row.get("withdraw") or row.get("deposit") or row.get("balance")
                ):
                    seq += 1
                    anchors.append(
                        {
                            "sn_num": seq,
                            "top": row["top"],
                            "anchor_idx": idx,
                            "rows": [],
                        }
                    )

        if not anchors:
            return []

        # 2. Assign every visual row to its logical transaction block without stealing
        #    4+ line descriptions or distant page footers.
        for idx, row in enumerate(filtered_rows):
            row_top = row["top"]
            # Find surrounding anchors
            prev_anchor = None
            next_anchor = None
            for anc in anchors:
                if anc["top"] <= row_top:
                    prev_anchor = anc
                elif next_anchor is None:
                    next_anchor = anc

            if prev_anchor is None and next_anchor is not None:
                # Above the very first anchor (e.g. first line of multi-line description + date)
                if next_anchor["top"] - row_top <= 45.0:
                    next_anchor["rows"].append(row)
                continue

            if next_anchor is None and prev_anchor is not None:
                # Below the last anchor: allow continuation lines within reasonable vertical span
                last_assigned_top = max(
                    [r["top"] for r in prev_anchor["rows"]] + [prev_anchor["top"]]
                )
                if row_top - last_assigned_top <= 30.0 and row_top - prev_anchor["top"] <= 90.0:
                    prev_anchor["rows"].append(row)
                continue

            if prev_anchor is next_anchor:
                prev_anchor["rows"].append(row)
                continue

            # Strictly between prev_anchor and next_anchor
            assert prev_anchor is not None and next_anchor is not None
            if row_top == prev_anchor["top"]:
                prev_anchor["rows"].append(row)
                continue

            # If this row belongs to the next transaction's date or pre-anchor header line
            # (within 20pt above next_anchor, or after a noticeable gap from prev_anchor's lines)
            has_date = bool(row.get("date", "").strip()) and self._parse_date_str(row.get("date", "")) is not None
            if has_date and (next_anchor["top"] - row_top) <= 22.0:
                next_anchor["rows"].append(row)
                continue

            # Find the largest vertical gap among rows strictly between prev_anchor and next_anchor
            between_rows = [
                r for r in filtered_rows
                if prev_anchor["top"] <= r["top"] <= next_anchor["top"]
            ]
            split_top = self._find_transaction_split_y(
                between_rows, prev_anchor["top"], next_anchor["top"]
            )
            if row_top < split_top:
                prev_anchor["rows"].append(row)
            else:
                next_anchor["rows"].append(row)

        # 3. Build ParsedTransaction objects
        transactions: list[ParsedTransaction] = []
        for anc in anchors:
            anc["rows"].sort(key=lambda r: r["top"])

            date_fragments: list[str] = []
            desc_parts: list[str] = []
            ref_parts: list[str] = []
            withdraw_texts: list[str] = []
            deposit_texts: list[str] = []
            balance_texts: list[str] = []

            for r in anc["rows"]:
                d_col = r.get("date", "").strip()
                if d_col:
                    date_fragments.append(d_col)
                desc_col = r.get("description", "").strip()
                if desc_col:
                    desc_parts.append(desc_col)
                ref_col = r.get("reference", "").strip()
                if ref_col:
                    ref_parts.append(ref_col)
                w_col = r.get("withdraw", "").strip()
                if w_col:
                    withdraw_texts.append(w_col)
                dp_col = r.get("deposit", "").strip()
                if dp_col:
                    deposit_texts.append(dp_col)
                b_col = r.get("balance", "").strip()
                if b_col:
                    balance_texts.append(b_col)

            date_text = " ".join(date_fragments).strip()
            if not date_text:
                result.invalid_transactions.append(
                    {
                        "source_row_number": anc["sn_num"],
                        "description": " ".join(desc_parts),
                        "error": "Missing transaction date",
                    }
                )
                result.warnings.append(f"Row {anc['sn_num']}: Missing transaction date")
                continue

            txn_date, txn_timestamp = self._parse_date_and_timestamp(date_text)
            if txn_date is None:
                result.invalid_transactions.append(
                    {
                        "source_row_number": anc["sn_num"],
                        "date_raw": date_text,
                        "description": " ".join(desc_parts),
                        "error": f"Unparseable transaction date: {date_text}",
                    }
                )
                result.warnings.append(f"Row {anc['sn_num']}: Unparseable date '{date_text}'")
                continue

            description_raw = " ".join(desc_parts).strip()
            source_reference = " ".join(ref_parts).strip() or None

            withdraw, w_invalid = self._parse_column_amount(withdraw_texts)
            deposit, d_invalid = self._parse_column_amount(deposit_texts)
            balance, b_invalid = self._parse_column_amount(balance_texts)

            # Treat explicit 0.00 in the inactive column as None when the other column is positive
            if withdraw is not None and withdraw == Decimal("0") and deposit is not None and deposit > 0:
                withdraw = None
            if deposit is not None and deposit == Decimal("0") and withdraw is not None and withdraw > 0:
                deposit = None

            needs_review = False
            validation_error = None
            amount = Decimal("0")

            if w_invalid or d_invalid:
                needs_review = True
                validation_error = (
                    f"Invalid monetary value (withdraw={withdraw_texts}, deposit={deposit_texts})"
                )
            elif withdraw is not None and withdraw > 0 and deposit is not None and deposit > 0:
                needs_review = True
                validation_error = f"Both withdraw ({withdraw}) and deposit ({deposit}) are non-zero"
            elif withdraw is not None and withdraw > 0:
                amount = -withdraw
            elif deposit is not None and deposit > 0:
                amount = deposit
            else:
                # Never silently treat missing/zero debit+credit as valid 0.00!
                needs_review = True
                validation_error = "Missing or zero debit/credit amount"
                withdraw = None
                deposit = None

            if b_invalid and not validation_error:
                validation_error = f"Invalid balance value ({balance_texts})"

            raw_payload = {
                "sn": anc["sn_num"],
                "date": date_text,
                "description": description_raw,
                "withdraw_raw": " ".join(withdraw_texts) if withdraw_texts else None,
                "deposit_raw": " ".join(deposit_texts) if deposit_texts else None,
                "balance_raw": " ".join(balance_texts) if balance_texts else None,
                "withdraw": str(withdraw) if withdraw is not None else None,
                "deposit": str(deposit) if deposit is not None else None,
                "balance": str(balance) if balance is not None else None,
                "reference": source_reference,
            }

            transactions.append(
                ParsedTransaction(
                    source="NABIL",
                    transaction_date=txn_date,
                    transaction_timestamp=txn_timestamp,
                    description_raw=description_raw,
                    debit_amount=withdraw,
                    credit_amount=deposit,
                    amount=amount,
                    balance_after=balance,
                    source_reference=source_reference,
                    source_row_number=anc["sn_num"],
                    raw_payload=raw_payload,
                    needs_review=needs_review,
                    validation_error=validation_error,
                )
            )

        return transactions

    @staticmethod
    def _find_transaction_split_y(
        between_rows: list[dict],
        prev_top: float,
        next_top: float,
    ) -> float:
        """Find the vertical split point between two consecutive transaction anchors."""
        if len(between_rows) <= 2:
            return (prev_top + next_top) / 2.0
        between_sorted = sorted(between_rows, key=lambda r: r["top"])
        max_gap = -1.0
        split_y = next_top - 18.0
        for i in range(len(between_sorted) - 1):
            r_cur = between_sorted[i]
            r_nxt = between_sorted[i + 1]
            # Never split directly before the anchor itself if r_cur is the next_anchor's date line
            if r_nxt["top"] == next_top and r_cur.get("date"):
                continue
            gap = r_nxt["top"] - r_cur["top"]
            if gap > max_gap:
                max_gap = gap
                split_y = (r_cur["top"] + r_nxt["top"]) / 2.0
        return split_y

    def _detect_ordering_and_validate_balances(
        self, transactions: list[ParsedTransaction], result: ParsedStatement
    ) -> None:
        """Establish statement ordering (ascending vs descending), validate running balances,
        and infer missing amounts ONLY when ordering and balance continuity are established.
        """
        if not transactions:
            return

        # Determine ordering via opening/closing balance match and date/SN monotonicity
        is_descending = self._infer_statement_direction(transactions, result)
        result.is_descending = is_descending

        ordered = list(reversed(transactions)) if is_descending else list(transactions)

        # Check whether balance continuity is established across consecutive rows
        prev_balance = result.opening_balance
        for idx, txn in enumerate(ordered):
            if txn.needs_review and txn.validation_error == "Missing or zero debit/credit amount":
                # Attempt inference ONLY if ordering is established (either opening balance known
                # or >=2 consecutive transactions confirm balance progression) and both prev_balance
                # and txn.balance_after are available.
                ordering_confirmed = (
                    result.opening_balance is not None
                    or self._has_confirmed_balance_continuity(ordered)
                )
                if ordering_confirmed and prev_balance is not None and txn.balance_after is not None:
                    delta = txn.balance_after - prev_balance
                    if delta != Decimal("0"):
                        if delta < 0:
                            txn.debit_amount = abs(delta)
                            txn.credit_amount = None
                            txn.amount = delta
                        else:
                            txn.debit_amount = None
                            txn.credit_amount = delta
                            txn.amount = delta
                        txn.needs_review = False
                        txn.validation_error = None
                        if txn.raw_payload is None:
                            txn.raw_payload = {}
                        txn.raw_payload["amount_inferred_from_balance"] = True
                        txn.raw_payload["inferred_from_prev_balance"] = str(prev_balance)
                        result.warnings.append(
                            f"Row {txn.source_row_number or idx + 1}: inferred amount {txn.amount} "
                            f"from verified balance continuity ({prev_balance} -> {txn.balance_after})"
                        )
            if txn.balance_after is not None:
                prev_balance = txn.balance_after

    @staticmethod
    def _infer_statement_direction(
        transactions: list[ParsedTransaction], result: ParsedStatement
    ) -> bool:
        """Return True if transactions are ordered newest-first (descending), False if ascending."""
        if len(transactions) >= 2:
            first_date = transactions[0].transaction_date
            last_date = transactions[-1].transaction_date
            if first_date > last_date:
                return True
            if first_date < last_date:
                return False

        # Same date or single transaction: compare against opening/closing balance if known
        if result.opening_balance is not None and transactions:
            first = transactions[0]
            last = transactions[-1]
            if not first.needs_review and first.balance_after is not None:
                if abs((result.opening_balance + first.amount) - first.balance_after) < Decimal("0.01"):
                    return False
            if not last.needs_review and last.balance_after is not None:
                if abs((result.opening_balance + last.amount) - last.balance_after) < Decimal("0.01"):
                    return True

        # Check adjacent valid pairs for ascending vs descending balance chain
        asc_matches = 0
        desc_matches = 0
        for i in range(len(transactions) - 1):
            a, b = transactions[i], transactions[i + 1]
            if a.balance_after is None or b.balance_after is None:
                continue
            if not b.needs_review and abs((a.balance_after + b.amount) - b.balance_after) < Decimal("0.01"):
                asc_matches += 1
            if not a.needs_review and abs((b.balance_after + a.amount) - a.balance_after) < Decimal("0.01"):
                desc_matches += 1
        return desc_matches > asc_matches

    @staticmethod
    def _has_confirmed_balance_continuity(ordered_txns: list[ParsedTransaction]) -> bool:
        """Verify at least one non-inferred transaction pair satisfies balance continuity."""
        valid_pairs = 0
        for i in range(len(ordered_txns) - 1):
            prev_t, cur_t = ordered_txns[i], ordered_txns[i + 1]
            if (
                not cur_t.needs_review
                and prev_t.balance_after is not None
                and cur_t.balance_after is not None
            ):
                if abs((prev_t.balance_after + cur_t.amount) - cur_t.balance_after) >= Decimal("0.01"):
                    return False
                valid_pairs += 1
        return valid_pairs >= 1

    def _parse_column_amount(self, texts: list[str]) -> tuple[Optional[Decimal], bool]:
        """Parse monetary column fragments. Returns (Decimal | None, is_invalid)."""
        if not texts:
            return None, False
        for text in texts:
            cleaned = text.strip()
            if not cleaned or cleaned in ("-", "--", "—", "–", "nil", "N/A", "n/a"):
                continue
            val = self._parse_decimal(cleaned)
            if val is None:
                return None, True
            return val, False
        return None, False

    def _parse_date_and_timestamp(self, text: str) -> tuple[Optional[date], Optional[datetime]]:
        """Parse date and optional time from a Nabil date cell."""
        if not text:
            return None, None
        cleaned = " ".join(text.strip().split())
        match = _DATE_PREFIX_RE.match(cleaned)
        date_part = match.group(1) if match else cleaned.split(" ")[0]
        time_part = match.group(2) if match else None

        parsed_date = self._parse_date_str(date_part)
        if parsed_date is None:
            return None, None

        if time_part:
            parsed_time = self._parse_time_str(time_part)
            if parsed_time is not None and parsed_time != time(0, 0, 0):
                return parsed_date, datetime.combine(parsed_date, parsed_time)
        return parsed_date, None

    @staticmethod
    def _parse_time_str(text: str) -> Optional[time]:
        for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M:%S %p"):
            try:
                return datetime.strptime(text.strip().upper(), fmt).time()
            except ValueError:
                continue
        return None

    def _parse_date_str(self, text: str) -> Optional[date]:
        """Parse a date string to date object."""
        if not text:
            return None
        cleaned = " ".join(text.strip().split())
        date_token = cleaned.split(" ")[0]
        # Handle month name format like '10 Jul 2026'
        m_alpha = re.match(r"^(\d{1,2}\s+[A-Za-z]{3}\s+\d{4})", cleaned)
        candidates = [date_token]
        if m_alpha:
            candidates.insert(0, m_alpha.group(1))
        for cand in candidates:
            for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y"):
                try:
                    return datetime.strptime(cand, fmt).date()
                except ValueError:
                    continue
        return None

    def _parse_decimal(self, text: str) -> Optional[Decimal]:
        """Parse a monetary string (commas, currency prefix, Dr/Cr suffix, etc.) to Decimal."""
        if not text:
            return None
        cleaned = text.strip()
        if cleaned in ("", "-", "--", "—", "–"):
            return None

        # Strip optional currency labels and Dr/Cr markers
        cleaned = re.sub(r"^(?:NPR|NRs\.?|Rs\.?|USD|INR|EUR|GBP)\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*(?:NPR|NRs\.?|Rs\.?|USD|INR|CR|DR)\.?$", "", cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.replace(" ", "")

        # Handle accounting parentheses e.g. (1,234.56)
        negative = False
        if cleaned.startswith("(") and cleaned.endswith(")"):
            negative = True
            cleaned = cleaned[1:-1]

        # Handle comma-decimal format (e.g. '1234,56') vs thousands-comma format ('1,234.56')
        if "," in cleaned and "." not in cleaned:
            if cleaned.count(",") == 1 and re.match(r"^[+-]?\d+,\d{2}$", cleaned):
                cleaned = cleaned.replace(",", ".")
            else:
                cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(",", "")

        try:
            val = Decimal(cleaned)
            return -abs(val) if negative else val
        except (InvalidOperation, ValueError):
            return None
