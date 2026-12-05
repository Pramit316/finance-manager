"""Comprehensive regression tests for Nabil parsing, cross-source reconciliation,
Gmail pagination/templates, internal transfers, concurrency, isolation, and data repair.

Uses synthetic/redacted financial data only.
"""

from __future__ import annotations

import base64
import threading
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.account import Account, AccountType
from app.models.gmail import GmailConnection, GmailMessage
from app.models.statement_import import (
    ImportStatus,
    ReconciliationStatus,
    StatementImport,
    StatementSource,
)
from app.models.transaction import Transaction, TransactionKind
from app.parsers.nabil import NabilStatementParser
from app.parsers.nabil_email import NabilEmailParser
from app.services import analytics, classification, gmail_ingestion, import_service, internal_transfer
from app.services.repair_service import export_backup, restore_backup, run_data_repair


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(UUID, "sqlite")
def _compile_uuid_sqlite(type_, compiler, **kw):
    return "TEXT"


def _build_synthetic_pdf(
    pages_ops: list[str],
    *,
    width: int = 595,
    height: int = 842,
) -> bytes:
    """Build a valid multi-page embedded-text PDF using standard PDF 1.4 primitives."""
    objects: list[bytes] = []

    # 1: Catalog, 2: Pages, 3: Font
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    page_ids: list[int] = []
    # Reserve slot 2 for Pages, slot 3 for Font
    objects.append(b"")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    for ops in pages_ops:
        content_bytes = ops.encode("latin-1")
        content_obj_num = len(objects) + 1
        objects.append(
            f"<< /Length {len(content_bytes)} >>\nstream\n".encode("latin-1")
            + content_bytes
            + b"\nendstream"
        )
        page_obj_num = len(objects) + 1
        page_ids.append(page_obj_num)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj_num} 0 R >>".encode("latin-1")
        )

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")

    pdf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{idx} 0 obj\n".encode("latin-1"))
        pdf.extend(body)
        pdf.extend(b"\nendobj\n")

    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(pdf)


def _pdf_text(x: float, y_from_top: float, text: str, *, page_height: int = 842) -> str:
    pdf_y = page_height - y_from_top
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"BT /F1 9 Tf {x:.2f} {pdf_y:.2f} Td ({escaped}) Tj ET"


def _portrait_nabil_pdf(
    *,
    account_number: str = "9990011223344",
    opening_balance: str = "10,000.00",
    closing_balance: str = "11,200.00",
    rows: list[tuple[str, str, str, str, str, str]],
    descending: bool = False,
) -> bytes:
    """Create a synthetic A4-portrait Nabil PDF (completely different x-coords from sample_nabil.pdf)."""
    ops = [
        _pdf_text(35, 60, f"Account Number : {account_number}"),
        _pdf_text(320, 60, "From Date : 2026-09-01"),
        _pdf_text(320, 76, "To Date : 2026-09-10"),
        _pdf_text(35, 76, "Currency Code : NPR"),
        _pdf_text(320, 92, f"Opening Balance : {opening_balance}"),
        _pdf_text(320, 108, f"Closing Balance : {closing_balance}"),
        # Shifted portrait header columns
        _pdf_text(35, 140, "S.N."),
        _pdf_text(75, 140, "Transaction Date"),
        _pdf_text(175, 140, "Description"),
        _pdf_text(355, 140, "Debit"),
        _pdf_text(430, 140, "Credit"),
        _pdf_text(505, 140, "Balance"),
        # Opening balance metadata row
        _pdf_text(75, 165, "2026-09-01"),
        _pdf_text(175, 165, "Opening Balance"),
        _pdf_text(365, 165, "-"),
        _pdf_text(440, 165, "-"),
        _pdf_text(505, 165, opening_balance),
    ]
    y = 195
    iter_rows = list(reversed(rows)) if descending else list(rows)
    for sn, dt_str, desc_lines, wd, dp, bal in iter_rows:
        lines = desc_lines.split("\n")
        ops.append(_pdf_text(38, y, sn))
        ops.append(_pdf_text(75, y, dt_str))
        ops.append(_pdf_text(175, y, lines[0]))
        ops.append(_pdf_text(355, y, wd))
        ops.append(_pdf_text(430, y, dp))
        ops.append(_pdf_text(505, y, bal))
        for cont in lines[1:]:
            y += 12
            ops.append(_pdf_text(175, y, cont))
        y += 22
    ops.append(_pdf_text(35, 790, "The statement reflects account transaction upto 2026-09-10 and is intended solely for information purposes."))
    return _build_synthetic_pdf(["\n".join(ops)], width=595, height=842)


def _memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionLocal


def _encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _gmail_msg(msg_id: str, body: str, *, sender: str = "txn-alert@nabilbank.com") -> dict:
    return {
        "id": msg_id,
        "internalDate": "1788698220000",
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "From", "value": sender}],
            "body": {"data": _encode(body)},
        },
    }


class _PagedCall:
    def __init__(self, payload):
        self.payload = payload

    def execute(self):
        return self.payload


class _PagedMessages:
    def __init__(self, pages: dict[str | None, dict], bodies: dict[str, dict]):
        self.pages = pages
        self.bodies = bodies
        self.list_calls = 0
        self.get_calls = 0

    def list(self, *, pageToken=None, **kwargs):
        self.list_calls += 1
        return _PagedCall(self.pages.get(pageToken, {"messages": []}))

    def get(self, *, id, **kwargs):
        self.get_calls += 1
        return _PagedCall(self.bodies[id])


class _PagedService:
    def __init__(self, pages: dict[str | None, dict], bodies: dict[str, dict]):
        self._messages = _PagedMessages(pages, bodies)

    def users(self):
        return self

    def messages(self):
        return self._messages


# ── 1. Nabil PDF Parser Tests (Dynamic layout, 0.00 unused cell, missing/invalid, ordering) ──


def test_nabil_parser_handles_portrait_shifted_columns_and_zero_unused_cells():
    pdf_bytes = _portrait_nabil_pdf(
        opening_balance="10,000.00",
        closing_balance="11,200.00",
        rows=[
            ("1", "2026-09-02 10:15:00", "POS PUR/1001/CAFE\nKATHMANDU", "500.00", "0.00", "9,500.00"),
            ("2", "2026-09-03 00:00:00", "SALARY DEPOSIT\nACME CORP", "0.00", "2,000.00", "11,500.00"),
            ("3", "2026-09-04 00:00:00", "BANK TRANSFER CHARGES", "300.00", "-", "11,200.00"),
        ],
    )
    parsed = NabilStatementParser().parse(pdf_bytes, "portrait.pdf")
    assert not parsed.errors
    assert parsed.account_number == "9990011223344"
    assert len(parsed.transactions) == 3
    assert parsed.transactions[0].amount == Decimal("-500.00")
    assert parsed.transactions[0].debit_amount == Decimal("500.00")
    assert parsed.transactions[0].credit_amount is None
    assert parsed.transactions[0].transaction_timestamp == datetime(2026, 9, 2, 10, 15, 0)
    assert "KATHMANDU" in parsed.transactions[0].description_raw
    assert parsed.transactions[1].amount == Decimal("2000.00")
    assert parsed.transactions[1].credit_amount == Decimal("2000.00")
    assert parsed.transactions[1].debit_amount is None
    assert parsed.transactions[2].amount == Decimal("-300.00")
    assert parsed.total_debit == Decimal("800.00")
    assert parsed.total_credit == Decimal("2000.00")


def test_nabil_parser_handles_descending_statement_and_balance_inference_only_when_continuous():
    # Descending statement where row 2 has missing debit/credit, inferred safely from verified continuity
    pdf_bytes = _portrait_nabil_pdf(
        opening_balance="10,000.00",
        closing_balance="11,200.00",
        rows=[
            ("1", "2026-09-02", "FIRST EXPENSE", "500.00", "-", "9,500.00"),
            ("2", "2026-09-03", "MISSING AMOUNT CELL", "-", "-", "11,500.00"),
            ("3", "2026-09-04", "FEE", "300.00", "-", "11,200.00"),
        ],
        descending=True,
    )
    parsed = NabilStatementParser().parse(pdf_bytes, "descending.pdf")
    assert not parsed.errors
    assert parsed.is_descending is True
    assert len(parsed.transactions) == 3
    by_sn = {t.source_row_number: t for t in parsed.transactions}
    assert by_sn[2].amount == Decimal("2000.00")
    assert by_sn[2].credit_amount == Decimal("2000.00")
    assert by_sn[2].raw_payload["amount_inferred_from_balance"] is True


def test_nabil_parser_flags_invalid_or_missing_monetary_values_without_silent_zero():
    # Invalid garbage text in withdraw AND missing opening/previous balance continuity
    pdf_bytes = _portrait_nabil_pdf(
        opening_balance="10,000.00",
        closing_balance="10,000.00",
        rows=[
            ("1", "2026-09-02", "GARBAGE AMOUNT", "ERR_VAL", "-", "9,500.00"),
            ("2", "2026-09-03", "NO BALANCE NO AMOUNT", "-", "-", "-"),
        ],
    )
    _, SessionLocal = _memory_db()
    db = SessionLocal()
    try:
        acc = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="9990011223344")
        db.add(acc)
        db.commit()

        stmt = import_service.import_statement(db, acc.id, "NABIL", "broken.pdf", pdf_bytes)
        assert stmt.status == ImportStatus.NEEDS_REVIEW
        assert stmt.invalid_rows == 2
        assert stmt.rows_inserted == 0
        assert db.query(Transaction).count() == 0
    finally:
        db.close()


# ── 2. Cross-Source Reconciliation (Gmail-first vs Statement-first, Scenarios A-E) ──


def test_gmail_first_and_statement_first_produce_identical_canonical_state(monkeypatch):
    pdf_bytes = _portrait_nabil_pdf(
        account_number="9990011223344",
        opening_balance="10,000.00",
        closing_balance="11,200.00",
        rows=[
            ("1", "2026-09-02", "POS PUR/1001/CAFE", "500.00", "-", "9,500.00"),
            ("2", "2026-09-03", "SALARY ACME", "-", "2,000.00", "11,500.00"),
            # Row 3 has NO Gmail notification (Scenario B: missing notification)
            ("3", "2026-09-04", "NABIL SMS FEE", "300.00", "-", "11,200.00"),
        ],
    )
    pages = {
        None: {"messages": [{"id": "g1"}, {"id": "g2"}]},
    }
    bodies = {
        "g1": _gmail_msg(
            "g1",
            "Account Number: 999#####23344\nTransaction Date: 2026-09-02 14:22\n"
            "Transaction Type: Debit\nTransaction Amount: 500.00\nAvailable Balance: 9,500.00\n"
            "Remarks: DIFFERENT ALERT TEXT FOR CAFE",
        ),
        "g2": _gmail_msg(
            "g2",
            "Account Number: 999#####23344\nTransaction Date: 2026-09-03 09:05\n"
            "Transaction Type: Credit\nTransaction Amount: 2,000.00\nAvailable Balance: 11,500.00\n"
            "Remarks: FON:ACME PAYROLL",
        ),
    }

    def run_flow(order: str):
        _, SessionLocal = _memory_db()
        db = SessionLocal()
        try:
            acc = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="9990011223344")
            db.add(acc)
            db.commit()
            conn = GmailConnection(user_id=f"u-{order}", email="u@example.com", encrypted_refresh_token="ref")
            db.add(conn)
            db.commit()
            monkeypatch.setattr(gmail_ingestion, "gmail_service", lambda _: _PagedService(pages, bodies))

            if order == "gmail_first":
                g_res = gmail_ingestion.sync_nabil_alerts(db, conn)
                assert g_res["transactions_imported"] == 2
                # User manually overrides category on Gmail row before statement arrives
                cafe = db.query(Transaction).filter(Transaction.amount == Decimal("-500.00")).one()
                cafe.category = "Food & Dining"
                cafe.classification_source = "USER"
                db.commit()

                s_res = import_service.import_statement(db, acc.id, "NABIL", "nabil.pdf", pdf_bytes)
                assert s_res.rows_inserted == 1  # Only missing fee row 3
                assert s_res.reconciled_rows == 2
                assert s_res.updated_rows == 2
            else:
                s_res = import_service.import_statement(db, acc.id, "NABIL", "nabil.pdf", pdf_bytes)
                assert s_res.rows_inserted == 3
                cafe = db.query(Transaction).filter(Transaction.amount == Decimal("-500.00")).one()
                cafe.category = "Food & Dining"
                cafe.classification_source = "USER"
                db.commit()

                g_res = gmail_ingestion.sync_nabil_alerts(db, conn)
                assert g_res["transactions_imported"] == 0
                assert g_res["matched_existing_transactions"] == 2

            # Scenario D: Re-importing same statement and re-syncing Gmail creates zero new rows
            s_repeat = import_service.import_statement(db, acc.id, "NABIL", "nabil.pdf", pdf_bytes)
            g_repeat = gmail_ingestion.sync_nabil_alerts(db, conn)
            assert s_repeat.rows_inserted == 0
            assert s_repeat.duplicate_rows == 3
            assert g_repeat["transactions_imported"] == 0
            assert g_repeat["emails_already_processed"] == 2

            txns = db.query(Transaction).order_by(Transaction.transaction_date).all()
            assert len(txns) == 3
            cafe_final = [t for t in txns if t.amount == Decimal("-500.00")][0]
            # User manual category AND Gmail timestamp preserved alongside Nabil statement authority
            assert cafe_final.category == "Food & Dining"
            assert cafe_final.classification_source == "USER"
            assert cafe_final.source == StatementSource.NABIL
            assert cafe_final.transaction_timestamp is not None
            assert cafe_final.transaction_timestamp.hour == 14
            assert "NABIL" in cafe_final.source_provenance["sources"]
            assert "GMAIL_TRANSACTION_ALERT" in cafe_final.source_provenance["sources"]

            summary = analytics.get_analytics_summary(db)
            balances = analytics.get_latest_account_balances(db)
            return {
                "income": summary["total_income"],
                "spending": summary["total_spending"],
                "balance": balances[0]["latest_balance"],
                "count": len(txns),
            }
        finally:
            db.close()

    res_gmail_first = run_flow("gmail_first")
    res_stmt_first = run_flow("stmt_first")
    assert res_gmail_first == res_stmt_first == {
        "income": Decimal("2000.00"),
        "spending": Decimal("800.00"),
        "balance": Decimal("11200.00"),
        "count": 3,
    }


def test_identical_amount_same_day_distinct_balances_reconcile_one_to_one(monkeypatch):
    pdf_bytes = _portrait_nabil_pdf(
        opening_balance="1,000.00",
        closing_balance="800.00",
        rows=[
            ("1", "2026-09-05", "POS PUR/1/SHOP", "100.00", "-", "900.00"),
            ("2", "2026-09-05", "POS PUR/2/SHOP", "100.00", "-", "800.00"),
        ],
    )
    pages = {None: {"messages": [{"id": "m1"}, {"id": "m2"}]}}
    bodies = {
        "m1": _gmail_msg(
            "m1",
            "Transaction Date: 2026-09-05 10:00\nTransaction Type: Debit\nTransaction Amount: 100.00\nAvailable Balance: 900.00\nRemarks: Shop A",
        ),
        "m2": _gmail_msg(
            "m2",
            "Transaction Date: 2026-09-05 11:00\nTransaction Type: Debit\nTransaction Amount: 100.00\nAvailable Balance: 800.00\nRemarks: Shop B",
        ),
    }

    _, SessionLocal = _memory_db()
    db = SessionLocal()
    try:
        acc = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="9990011223344")
        db.add(acc)
        db.commit()
        conn = GmailConnection(user_id="u-same-amt", email="u@example.com", encrypted_refresh_token="ref")
        db.add(conn)
        db.commit()
        monkeypatch.setattr(gmail_ingestion, "gmail_service", lambda _: _PagedService(pages, bodies))

        gmail_ingestion.sync_nabil_alerts(db, conn)
        stmt = import_service.import_statement(db, acc.id, "NABIL", "same.pdf", pdf_bytes)
        assert stmt.reconciled_rows == 2
        assert stmt.rows_inserted == 0
        assert db.query(Transaction).count() == 2
    finally:
        db.close()


def test_ambiguous_match_without_balance_is_flagged_and_not_merged(monkeypatch):
    _, SessionLocal = _memory_db()
    db = SessionLocal()
    try:
        acc = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="9990011223344")
        db.add(acc)
        db.commit()
        imp = StatementImport(
            account_id=acc.id, source=StatementSource.NABIL, filename="prev.pdf",
            file_hash="prev", status=ImportStatus.IMPORTED,
        )
        db.add(imp)
        db.commit()
        # Two identical-amount same-day rows missing balance_after
        db.add_all([
            Transaction(
                account_id=acc.id, statement_import_id=imp.id, source=StatementSource.NABIL,
                transaction_date=date(2026, 9, 5), description_raw="COFFEE", amount=Decimal("-250.00"),
                debit_amount=Decimal("250.00"), currency="NPR", balance_after=None, transaction_hash="h1",
            ),
            Transaction(
                account_id=acc.id, statement_import_id=imp.id, source=StatementSource.NABIL,
                transaction_date=date(2026, 9, 5), description_raw="COFFEE", amount=Decimal("-250.00"),
                debit_amount=Decimal("250.00"), currency="NPR", balance_after=None, transaction_hash="h2",
            ),
        ])
        conn = GmailConnection(user_id="u-ambig", email="u@example.com", encrypted_refresh_token="ref")
        db.add(conn)
        db.commit()

        pages = {None: {"messages": [{"id": "amb1"}]}}
        bodies = {
            "amb1": _gmail_msg(
                "amb1",
                "Transaction Date: 2026-09-05 12:00\nTransaction Type: Debit\nTransaction Amount: 250.00\nRemarks: COFFEE",
            )
        }
        monkeypatch.setattr(gmail_ingestion, "gmail_service", lambda _: _PagedService(pages, bodies))

        res = gmail_ingestion.sync_nabil_alerts(db, conn)
        assert res["ambiguous"] == 1
        assert res["transactions_imported"] == 0
        assert db.query(Transaction).count() == 2
        msg = db.query(GmailMessage).one()
        assert msg.status == "AMBIGUOUS"
    finally:
        db.close()


# ── 3. Gmail Pagination & Template Variants ──────────────────────────────────


def test_gmail_sync_paginates_across_multiple_pages_and_parses_variants(monkeypatch):
    pages = {
        None: {"messages": [{"id": "p1"}], "nextPageToken": "tok-2"},
        "tok-2": {"messages": [{"id": "p2"}]},
    }
    bodies = {
        "p1": _gmail_msg(
            "p1",
            "Account No: 999*****23344\nTxn Date: 05/09/2026 09:15:30\nTransaction Type: Dr\n"
            "Transaction Amount: NPR 150.00\nAvailable Balance: NPR 9,850.00\nRemarks: Coffee",
        ),
        "p2": {
            "id": "p2",
            "internalDate": "1788698220000",
            "payload": {
                "mimeType": "text/html",
                "headers": [{"name": "From", "value": "txn-alert@nabilbank.com"}],
                "body": {
                    "data": _encode(
                        "<table>"
                        "<tr><td>Account Number</td><td>9990011223344</td></tr>"
                        "<tr><td>Transaction Date</td><td>2026-09-06 11:00</td></tr>"
                        "<tr><td>Transaction Type</td><td>Cr</td></tr>"
                        "<tr><td>Transaction Amount</td><td>500.00</td></tr>"
                        "<tr><td>Available Balance</td><td>10,350.00</td></tr>"
                        "<tr><td>Remarks</td><td>Refund</td></tr>"
                        "</table>"
                    )
                },
            },
        },
    }
    _, SessionLocal = _memory_db()
    db = SessionLocal()
    try:
        acc = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="9990011223344")
        db.add(acc)
        conn = GmailConnection(user_id="u-page", email="u@example.com", encrypted_refresh_token="ref")
        db.add(conn)
        db.commit()
        monkeypatch.setattr(gmail_ingestion, "gmail_service", lambda _: _PagedService(pages, bodies))

        res = gmail_ingestion.sync_nabil_alerts(db, conn, batch_size=1)
        assert res["emails_found"] == 2
        assert res["transactions_imported"] == 2
        assert res["failed"] == 0
        assert db.query(Transaction).count() == 2
    finally:
        db.close()


# ── 4. Internal Transfers & Account/User Isolation ───────────────────────────


def test_account_isolation_and_internal_transfer_exclusion():
    _, SessionLocal = _memory_db()
    db = SessionLocal()
    try:
        nabil_a = Account(name="Nabil A", institution="NABIL", account_type=AccountType.BANK, account_number="111")
        nabil_b = Account(name="Nabil B", institution="NABIL", account_type=AccountType.BANK, account_number="222")
        esewa = Account(name="eSewa", institution="ESEWA", account_type=AccountType.WALLET, account_number="9800000001")
        db.add_all([nabil_a, nabil_b, esewa])
        db.commit()

        imp_a = StatementImport(account_id=nabil_a.id, source=StatementSource.NABIL, filename="a.pdf", file_hash="a", status=ImportStatus.IMPORTED)
        imp_b = StatementImport(account_id=nabil_b.id, source=StatementSource.NABIL, filename="b.pdf", file_hash="b", status=ImportStatus.IMPORTED)
        imp_e = StatementImport(account_id=esewa.id, source=StatementSource.ESEWA, filename="e.xls", file_hash="e", status=ImportStatus.IMPORTED)
        db.add_all([imp_a, imp_b, imp_e])
        db.commit()

        # Internal transfer Nabil A -> eSewa (must NOT count as income or expense)
        db.add_all([
            Transaction(
                account_id=nabil_a.id, statement_import_id=imp_a.id, source=StatementSource.NABIL,
                transaction_date=date(2026, 9, 1), description_raw="eSewa Load 9800000001, 555",
                amount=Decimal("-1000.00"), debit_amount=Decimal("1000.00"), currency="NPR",
                balance_after=Decimal("9000.00"), transaction_hash="t1",
            ),
            Transaction(
                account_id=esewa.id, statement_import_id=imp_e.id, source=StatementSource.ESEWA,
                transaction_date=date(2026, 9, 1), description_raw="Money transferred from NABIL BANK LTD.",
                amount=Decimal("1000.00"), credit_amount=Decimal("1000.00"), currency="NPR",
                balance_after=Decimal("1500.00"), transaction_hash="t2",
            ),
            # Account B has same amount/balance on same date — must stay isolated from Account A
            Transaction(
                account_id=nabil_b.id, statement_import_id=imp_b.id, source=StatementSource.NABIL,
                transaction_date=date(2026, 9, 1), description_raw="POS PUR/1/STORE",
                amount=Decimal("-1000.00"), debit_amount=Decimal("1000.00"), currency="NPR",
                balance_after=Decimal("9000.00"), transaction_hash="t3",
            ),
        ])
        db.commit()

        classification.run_classification(db)
        internal_transfer.match_internal_transfers(db)

        summary = analytics.get_analytics_summary(db)
        assert summary["total_income"] == Decimal("0")
        assert summary["total_spending"] == Decimal("1000.00")
        assert summary["internal_transfers"] == Decimal("1000.00")
        balances = {b["account_id"]: b["latest_balance"] for b in analytics.get_latest_account_balances(db)}
        assert balances[nabil_a.id] == Decimal("9000.00")
        assert balances[esewa.id] == Decimal("1500.00")
        assert balances[nabil_b.id] == Decimal("9000.00")
    finally:
        db.close()


# ── 5. Data Repair Script (Dry-Run, Recovery, Consolidation, Backup/Rollback) ──


def test_data_repair_dry_run_recovery_consolidation_and_rollback(tmp_path: Path):
    pdf_bytes = _portrait_nabil_pdf(
        account_number="9990011223344",
        opening_balance="10,000.00",
        closing_balance="11,200.00",
        rows=[
            ("1", "2026-09-02", "POS PUR/1001/CAFE", "500.00", "-", "9,500.00"),
            ("2", "2026-09-03", "SALARY ACME", "-", "2,000.00", "11,500.00"),
            ("3", "2026-09-04", "NABIL SMS FEE", "300.00", "-", "11,200.00"),
        ],
    )
    pdf_path = tmp_path / "nabil_orig.pdf"
    pdf_path.write_bytes(pdf_bytes)
    backup_path = tmp_path / "backup.json"

    _, SessionLocal = _memory_db()
    db = SessionLocal()
    try:
        acc = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="9990011223344")
        db.add(acc)
        db.commit()
        conn = GmailConnection(user_id="u-repair", email="u@example.com", encrypted_refresh_token="ref")
        db.add(conn)
        db.commit()
        imp = StatementImport(
            account_id=acc.id, source=StatementSource.NABIL, filename="nabil.pdf", file_hash="bad",
            opening_balance=Decimal("10000.00"), closing_balance=Decimal("11200.00"),
            status=ImportStatus.NEEDS_REVIEW, reconciliation_status=ReconciliationStatus.FAILED,
        )
        db.add(imp)
        db.commit()

        # Broken 0.00 Nabil rows (like pre-fix production state) + a duplicate Gmail row + an unrepairable 0.00 row
        broken_1 = Transaction(
            account_id=acc.id, statement_import_id=imp.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 2), description_raw="POS PUR/1001/CAFE",
            amount=Decimal("0.00"), currency="NPR", balance_after=Decimal("9500.00"),
            source_row_number=1, transaction_hash="broken-1", transaction_kind=TransactionKind.UNKNOWN,
        )
        broken_2 = Transaction(
            account_id=acc.id, statement_import_id=imp.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 3), description_raw="SALARY ACME",
            amount=Decimal("0.00"), currency="NPR", balance_after=Decimal("11500.00"),
            source_row_number=2, transaction_hash="broken-2", transaction_kind=TransactionKind.UNKNOWN,
        )
        broken_3 = Transaction(
            account_id=acc.id, statement_import_id=imp.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 4), description_raw="NABIL SMS FEE",
            amount=Decimal("0.00"), currency="NPR", balance_after=Decimal("11200.00"),
            source_row_number=3, transaction_hash="broken-3", transaction_kind=TransactionKind.UNKNOWN,
        )
        unrepairable = Transaction(
            account_id=acc.id, statement_import_id=imp.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 9), description_raw="UNAVAILABLE STATEMENT ROW",
            amount=Decimal("0.00"), currency="NPR", balance_after=None,
            source_row_number=99, transaction_hash="broken-99", transaction_kind=TransactionKind.UNKNOWN,
        )
        gmail_dup = Transaction(
            account_id=acc.id, source=StatementSource.GMAIL_TRANSACTION_ALERT,
            transaction_date=date(2026, 9, 2), description_raw="CAFE ALERT",
            amount=Decimal("-500.00"), debit_amount=Decimal("500.00"), currency="NPR",
            balance_after=Decimal("9500.00"), transaction_hash="gmail-dup-1",
            category="Food & Dining", classification_source="USER",
        )
        db.add_all([broken_1, broken_2, broken_3, unrepairable, gmail_dup])
        db.commit()

        gmail_msg = GmailMessage(
            connection_id=conn.id, gmail_message_id="gm-1", sender="txn-alert@nabilbank.com",
            status="IMPORTED", transaction_id=gmail_dup.id,
        )
        db.add(gmail_msg)
        db.commit()

        # 1. Dry-run MUST NOT mutate database
        dry_report = run_data_repair(db, apply=False, statement_files=[str(pdf_path)])
        assert dry_report.dry_run is True
        assert dry_report.affected_zero_amount_count == 4
        assert dry_report.repaired_from_statement_file == 3
        assert dry_report.unrepairable_needs_reimport == 1
        assert dry_report.duplicates_consolidated == 1
        assert db.query(Transaction).filter(Transaction.amount == Decimal("0")).count() == 4
        assert db.query(Transaction).count() == 5

        # 2. Export backup and apply repairs
        export_backup(db, backup_path)
        apply_report = run_data_repair(db, apply=True, statement_files=[str(pdf_path)])
        assert apply_report.dry_run is False
        assert db.query(Transaction).count() == 4  # 5 minus 1 consolidated Gmail duplicate
        assert db.query(Transaction).filter(Transaction.amount == Decimal("0")).count() == 1  # only unrepairable

        repaired_cafe = db.query(Transaction).filter(Transaction.id == broken_1.id).one()
        assert repaired_cafe.amount == Decimal("-500.00")
        assert repaired_cafe.category == "Food & Dining"
        assert repaired_cafe.classification_source == "USER"
        db.refresh(gmail_msg)
        assert gmail_msg.transaction_id == broken_1.id
        assert gmail_msg.status == "MATCHED_EXISTING_TRANSACTION"

        # 3. Restore backup rolls back to exact original state
        restore_backup(db, backup_path)
        assert db.query(Transaction).count() == 5
        assert db.query(Transaction).filter(Transaction.amount == Decimal("0")).count() == 4
    finally:
        db.close()


# ── 6. Concurrent Statement Import Safety ────────────────────────────────────


def test_concurrent_statement_imports_do_not_create_duplicates():
    pdf_bytes = _portrait_nabil_pdf(
        opening_balance="10,000.00",
        closing_balance="11,500.00",
        rows=[
            ("1", "2026-09-02", "POS PUR/1001/CAFE", "500.00", "-", "9,500.00"),
            ("2", "2026-09-03", "SALARY ACME", "-", "2,000.00", "11,500.00"),
        ],
    )
    _, SessionLocal = _memory_db()
    setup_db = SessionLocal()
    acc = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="9990011223344")
    setup_db.add(acc)
    setup_db.commit()
    acc_id = acc.id
    setup_db.close()

    errors: list[Exception] = []

    def worker():
        s = SessionLocal()
        try:
            import_service.import_statement(s, acc_id, "NABIL", "concurrent.pdf", pdf_bytes)
        except Exception as exc:
            errors.append(exc)
        finally:
            s.close()

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    check_db = SessionLocal()
    try:
        assert check_db.query(Transaction).count() == 2
    finally:
        check_db.close()


# ── 7. Startup Schema Auto-Migration & CORS 500 Error Headers ────────────────


def test_ensure_schema_columns_upgrades_pre_migration_schema():
    from sqlalchemy import inspect, text
    from app.database import ensure_schema_columns

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT NOT NULL, account_number TEXT, "
            "institution TEXT NOT NULL, account_type TEXT NOT NULL, currency TEXT NOT NULL, "
            "is_active BOOLEAN NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "CREATE TABLE statement_imports (id TEXT PRIMARY KEY, source TEXT NOT NULL, account_id TEXT NOT NULL, "
            "filename TEXT NOT NULL, file_hash TEXT NOT NULL, period_from DATE, period_to DATE, "
            "opening_balance NUMERIC, closing_balance NUMERIC, currency TEXT, "
            "rows_read INTEGER NOT NULL DEFAULT 0, rows_parsed INTEGER NOT NULL DEFAULT 0, "
            "rows_inserted INTEGER NOT NULL DEFAULT 0, duplicate_rows INTEGER NOT NULL DEFAULT 0, "
            "invalid_rows INTEGER NOT NULL DEFAULT 0, total_debit NUMERIC, total_credit NUMERIC, "
            "reconciliation_difference NUMERIC, reconciliation_status TEXT NOT NULL, status TEXT NOT NULL, "
            "error_message TEXT, row_errors JSON, created_at DATETIME NOT NULL, completed_at DATETIME)"
        ))
        conn.execute(text(
            "CREATE TABLE transactions (id TEXT PRIMARY KEY, source TEXT NOT NULL, account_id TEXT NOT NULL, "
            "statement_import_id TEXT, transaction_date DATE NOT NULL, transaction_timestamp DATETIME, "
            "description_raw TEXT NOT NULL, description_clean TEXT, amount NUMERIC NOT NULL, "
            "debit_amount NUMERIC, credit_amount NUMERIC, currency TEXT NOT NULL, balance_after NUMERIC, "
            "source_reference TEXT, source_row_number INTEGER, transaction_hash TEXT NOT NULL, "
            "transaction_kind TEXT, merchant TEXT, category TEXT, subcategory TEXT, "
            "is_internal_transfer BOOLEAN, transfer_group_id TEXT, classification_source TEXT, "
            "classification_confidence FLOAT, classification_reason TEXT, raw_payload JSON, "
            "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"
        ))

    ensure_schema_columns(engine)
    inspector = inspect(engine)
    txn_cols = {c["name"] for c in inspector.get_columns("transactions")}
    imp_cols = {c["name"] for c in inspector.get_columns("statement_imports")}
    assert "source_provenance" in txn_cols
    assert "is_manual" in txn_cols
    assert {"reconciled_rows", "updated_rows", "ambiguous_rows"}.issubset(imp_cols)

    # Running again is idempotent
    ensure_schema_columns(engine)

    # ORM queries against upgraded tables succeed
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    try:
        assert db.query(Transaction).all() == []
        assert db.query(StatementImport).all() == []
    finally:
        db.close()


def test_unhandled_500_includes_cors_headers_for_allowed_origin():
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app

    @app.get("/_test_boom_cors")
    def _boom():
        raise RuntimeError("boom")

    with patch.object(settings, "CORS_ORIGINS", "https://fintrack.pramitbhattarai.com.np"):
        client = TestClient(app, raise_server_exceptions=False)
        res = client.get(
            "/_test_boom_cors",
            headers={"Origin": "https://fintrack.pramitbhattarai.com.np"},
        )
        assert res.status_code == 500
        assert res.headers.get("access-control-allow-origin") == "https://fintrack.pramitbhattarai.com.np"
        assert "Internal Server Error" in res.json()["detail"]

