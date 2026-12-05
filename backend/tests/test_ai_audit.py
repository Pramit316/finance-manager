"""Tests for AI statement parsing fallback, privacy guards, AI API, and Audit workflow."""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.account import Account, AccountType
from app.models.audit import AuditFinding, AuditRevision
from app.models.gmail import GmailConnection, GmailMessage
from app.models.statement_import import ImportStatus, StatementImport, StatementSource
from app.models.transaction import Transaction, TransactionKind
from app.services.gemini_service import GeminiPrivacyError, GeminiTextResult
from app.services.statement_ai_parser import (
    assist_statement_parse,
    redact_financial_pii,
    validate_ai_row,
)


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(UUID, "sqlite")
def _compile_uuid_sqlite(type_, compiler, **kw):
    return "TEXT"


def _setup_client():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    return SessionLocal


# ── 1. Statement AI Parser & Privacy Guard Tests ─────────────────────────────


def test_redact_financial_pii_strips_sensitive_identifiers():
    raw = (
        "Account Holder's Name: PRAMIT BHATTARAI\n"
        "Account Number: 3410017508963\n"
        "Email: user@example.com\n"
        "POS PUR/50009142/STORE 500.00"
    )
    redacted = redact_financial_pii(raw)
    assert "PRAMIT BHATTARAI" not in redacted
    assert "3410017508963" not in redacted
    assert "user@example.com" not in redacted
    assert "[REDACTED_NAME]" in redacted
    assert "[REDACTED_EMAIL]" in redacted
    assert "500.00" in redacted


def test_assist_statement_parse_prefers_deterministic_for_valid_nabil(nabil_file_bytes):
    res = assist_statement_parse(
        source="NABIL",
        file_bytes=nabil_file_bytes,
        filename="sample_nabil.pdf",
        synthetic=False,
        allow_gemini_synthetic=False,
    )
    assert res.used_ai_fallback is False
    assert res.extracted_count == 24
    assert res.invalid_count == 0
    assert res.reconciliation_passed is True


def test_assist_statement_parse_blocks_real_data_on_unpaid_gemini():
    with pytest.raises(GeminiPrivacyError):
        assist_statement_parse(
            source="NABIL",
            raw_text="Account Number: 3410017508963\n2026-09-01 POS 500.00",
            synthetic=False,
            allow_gemini_synthetic=True,
        )


def test_assist_statement_parse_ollama_fallback_validates_rows_deterministically():
    fake_ollama_resp = json.dumps({
        "notes": "Parsed 2 rows",
        "rows": [
            {
                "row_number": 1,
                "transaction_date": "2026-09-02",
                "description": "POS CAFE",
                "debit_amount": "250.50",
                "credit_amount": None,
                "balance_after": "9749.50",
            },
            {
                "row_number": 2,
                "transaction_date": "bad-date",
                "description": "BROKEN ROW",
                "debit_amount": "0",
                "credit_amount": None,
            },
        ],
    })
    res = assist_statement_parse(
        source="NABIL",
        raw_text="2026-09-02 POS CAFE 250.50 9749.50",
        synthetic=False,
        allow_gemini_synthetic=False,
        ollama_client=lambda _prompt: fake_ollama_resp,
    )
    assert res.used_ai_fallback is True
    assert res.ai_provider == "ollama"
    assert len(res.ai_validated_rows) == 2
    assert res.ai_validated_rows[0]["valid"] is True
    assert res.ai_validated_rows[0]["amount"] == "-250.50"
    assert res.ai_validated_rows[1]["valid"] is False

    txn, err = validate_ai_row({"transaction_date": "2026-09-02", "description": "x", "debit_amount": "10", "credit_amount": "5"}, "NABIL")
    assert txn is None and "Both" in err


# ── 2. AI Status & Connection API Tests ──────────────────────────────────────


def test_ai_status_and_connection_endpoints_never_expose_secret():
    _setup_client()
    try:
        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_MODEL", "gemini-4-hydrogen"),
        ):
            with patch(
                "app.api.ai.GeminiService.check_connection",
                return_value=GeminiTextResult(
                    provider="gemini",
                    model="gemini-4-hydrogen",
                    text="PONG",
                    synthetic=True,
                    prompt_token_count=40,
                    output_token_count=2,
                ),
            ):
                with TestClient(app) as client:
                    status_res = client.get("/api/ai/status")
                    assert status_res.status_code == 200
                    body = status_res.json()
                    assert body["gemini"]["model"] == "gemini-4-hydrogen"
                    assert body["gemini"]["tier"] == "free_tier"
                    assert body["guards"]["personal_data_blocked"] if "personal_data_blocked" in body["guards"] else body["gemini"]["personal_data_blocked"] is True
                    assert "GEMINI_API_KEY" not in json.dumps(body)

                    ping_res = client.post("/api/ai/test-connection")
                    assert ping_res.status_code == 200
                    assert ping_res.json()["reply"] == "PONG"
                    assert ping_res.json()["synthetic"] is True

                    privacy_res = client.post(
                        "/api/ai/parse-assist-text",
                        json={
                            "source": "NABIL",
                            "raw_text": "real account data",
                            "synthetic": False,
                            "use_gemini_synthetic": True,
                        },
                    )
                    assert privacy_res.status_code == 403
    finally:
        app.dependency_overrides.clear()


# ── 3. Audit Scan, Preview, Approval & Rollback End-to-End ───────────────────


def test_audit_scan_preview_approve_rollback_and_dismiss():
    SessionLocal = _setup_client()
    db = SessionLocal()
    try:
        nabil = Account(name="Nabil", institution="NABIL", account_type=AccountType.BANK, account_number="341001")
        esewa = Account(name="eSewa", institution="ESEWA", account_type=AccountType.WALLET, account_number="9800000001")
        db.add_all([nabil, esewa])
        db.commit()

        conn = GmailConnection(user_id="local-development-user", email="u@example.com", encrypted_refresh_token="ref")
        db.add(conn)
        imp = StatementImport(
            account_id=nabil.id, source=StatementSource.NABIL, filename="nabil.pdf",
            file_hash="h", opening_balance=Decimal("10000.00"), status=ImportStatus.NEEDS_REVIEW,
        )
        imp_e = StatementImport(
            account_id=esewa.id, source=StatementSource.ESEWA, filename="esewa.xls",
            file_hash="he", status=ImportStatus.IMPORTED,
        )
        db.add_all([imp, imp_e])
        db.commit()

        # 1) Zero-amount Nabil row + matching Gmail duplicate (user category preserved)
        broken_nabil = Transaction(
            account_id=nabil.id, statement_import_id=imp.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 2), description_raw="POS PUR/1/CAFE",
            amount=Decimal("0.00"), currency="NPR", balance_after=Decimal("9500.00"),
            source_row_number=1, transaction_hash="broken-n1", transaction_kind=TransactionKind.UNKNOWN,
        )
        dup_gmail = Transaction(
            account_id=nabil.id, source=StatementSource.GMAIL_TRANSACTION_ALERT,
            transaction_date=date(2026, 9, 2), description_raw="CAFE ALERT",
            amount=Decimal("-500.00"), debit_amount=Decimal("500.00"), currency="NPR",
            balance_after=Decimal("9500.00"), transaction_hash="gm-h1",
            category="Food & Dining", classification_source="USER",
        )
        # 2) Unlinked internal transfer pair
        xfer_out = Transaction(
            account_id=nabil.id, statement_import_id=imp.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 3), description_raw="eSewa Load 9800000001, 777",
            amount=Decimal("-1000.00"), debit_amount=Decimal("1000.00"), currency="NPR",
            balance_after=Decimal("8500.00"), source_row_number=2, transaction_hash="xfer-1",
            transaction_kind=TransactionKind.EXPENSE,
        )
        xfer_in = Transaction(
            account_id=esewa.id, statement_import_id=imp_e.id, source=StatementSource.ESEWA,
            transaction_date=date(2026, 9, 3), description_raw="Money transferred from NABIL BANK LTD.",
            amount=Decimal("1000.00"), credit_amount=Decimal("1000.00"), currency="NPR",
            balance_after=Decimal("1500.00"), source_row_number=1, transaction_hash="xfer-2",
            transaction_kind=TransactionKind.INCOME,
        )
        db.add_all([broken_nabil, dup_gmail, xfer_out, xfer_in])
        db.commit()
        db.add(GmailMessage(
            connection_id=conn.id, gmail_message_id="msg-1", sender="txn-alert@nabilbank.com",
            status="IMPORTED", transaction_id=dup_gmail.id,
        ))
        db.commit()

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
        ):
            with TestClient(app) as client:
                scan_res = client.post("/api/audit/scan")
                assert scan_res.status_code == 200
                assert scan_res.json()["new_findings_created"] >= 2

                findings_res = client.get("/api/audit/findings?status=OPEN,PREVIEWED")
                assert findings_res.status_code == 200
                findings = findings_res.json()["findings"]
                zero_finding = next(f for f in findings if f["finding_type"] == "ZERO_AMOUNT")
                xfer_finding = next(f for f in findings if f["finding_type"] == "INTERNAL_TRANSFER_CANDIDATE")

                # Preview does NOT mutate DB
                prev_res = client.post(f"/api/audit/findings/{zero_finding['id']}/preview")
                assert prev_res.status_code == 200
                prev_body = prev_res.json()
                assert prev_body["after_transactions"][0]["amount"] == "-500.00"
                assert len(prev_body["deleted_transaction_ids"]) == 1
                assert db.query(Transaction).count() == 4

                # Approve applies patch and creates revision
                app_res = client.post(f"/api/audit/findings/{zero_finding['id']}/approve")
                assert app_res.status_code == 200
                rev_id = app_res.json()["id"]
                assert db.query(Transaction).count() == 3
                db.expire_all()
                repaired = db.query(Transaction).filter(Transaction.id == broken_nabil.id).one()
                assert repaired.amount == Decimal("-500.00")
                assert repaired.category == "Food & Dining"
                assert repaired.classification_source == "USER"
                msg = db.query(GmailMessage).one()
                assert msg.transaction_id == broken_nabil.id

                # Rollback restores exact pre-approval state
                rb_res = client.post(f"/api/audit/revisions/{rev_id}/rollback")
                assert rb_res.status_code == 200
                assert rb_res.json()["status"] == "ROLLED_BACK"
                db.expire_all()
                assert db.query(Transaction).count() == 4
                restored_broken = db.query(Transaction).filter(Transaction.id == broken_nabil.id).one()
                assert restored_broken.amount == Decimal("0.00")
                assert db.query(GmailMessage).one().transaction_id == dup_gmail.id

                # Dismiss finding persists across rescan
                dis_res = client.post(f"/api/audit/findings/{xfer_finding['id']}/dismiss")
                assert dis_res.status_code == 200
                assert dis_res.json()["status"] == "DISMISSED"
                client.post("/api/audit/scan")
                open_after = client.get("/api/audit/findings?status=OPEN,PREVIEWED").json()["findings"]
                assert all(f["id"] != xfer_finding["id"] for f in open_after)
    finally:
        db.close()
        app.dependency_overrides.clear()


def test_audit_ambiguous_match_date_filters_and_bulk_apply():
    SessionLocal = _setup_client()
    db = SessionLocal()
    try:
        nabil = Account(name="Nabil Main", institution="NABIL", account_type=AccountType.BANK, account_number="341002", currency="NPR")
        esewa = Account(name="eSewa Wallet", institution="ESEWA", account_type=AccountType.WALLET, account_number="9800000002", currency="NPR")
        db.add_all([nabil, esewa])
        db.commit()

        imp_n = StatementImport(
            account_id=nabil.id, source=StatementSource.NABIL,
            filename="nabil.pdf", file_hash="h_amb_n", status=ImportStatus.IMPORTED,
        )
        imp_e = StatementImport(
            account_id=esewa.id, source=StatementSource.ESEWA,
            filename="esewa.xls", file_hash="h_amb_e", status=ImportStatus.IMPORTED,
        )
        db.add_all([imp_n, imp_e])
        db.commit()

        # Ambiguous zero-amount Nabil row matching TWO same-day Gmail alerts sharing balance_after
        ambig_zero = Transaction(
            account_id=nabil.id, statement_import_id=imp_n.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 10), description_raw="QR MERCHANT PAYMENT",
            amount=Decimal("0.00"), currency="NPR", balance_after=Decimal("5000.00"),
            source_row_number=1, transaction_hash="amb-zero-1",
            transaction_kind=TransactionKind.UNKNOWN,
        )
        gm_a = Transaction(
            account_id=nabil.id, source=StatementSource.GMAIL_TRANSACTION_ALERT,
            transaction_date=date(2026, 9, 10), description_raw="ALERT 1",
            amount=Decimal("-250.00"), debit_amount=Decimal("250.00"), currency="NPR",
            balance_after=Decimal("5000.00"), transaction_hash="amb-gm-1",
        )
        gm_b = Transaction(
            account_id=nabil.id, source=StatementSource.GMAIL_TRANSACTION_ALERT,
            transaction_date=date(2026, 9, 10), description_raw="ALERT 2",
            amount=Decimal("-400.00"), debit_amount=Decimal("400.00"), currency="NPR",
            balance_after=Decimal("5000.00"), transaction_hash="amb-gm-2",
        )

        # Safely auto-fixable internal transfer pair on a different date
        tx_out = Transaction(
            account_id=nabil.id, statement_import_id=imp_n.id, source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 15), description_raw="eSewa Load 9800000001",
            amount=Decimal("-600.00"), debit_amount=Decimal("600.00"), currency="NPR",
            source_row_number=2, transaction_hash="bulk-x1",
            transaction_kind=TransactionKind.EXPENSE,
        )
        tx_in = Transaction(
            account_id=esewa.id, statement_import_id=imp_e.id, source=StatementSource.ESEWA,
            transaction_date=date(2026, 9, 15), description_raw="Money transferred from NABIL BANK LTD.",
            amount=Decimal("600.00"), credit_amount=Decimal("600.00"), currency="NPR",
            source_row_number=1, transaction_hash="bulk-x2",
            transaction_kind=TransactionKind.INCOME,
        )
        db.add_all([ambig_zero, gm_a, gm_b, tx_out, tx_in])
        db.commit()

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
        ):
            with TestClient(app) as client:
                scan_res = client.post("/api/audit/scan")
                assert scan_res.status_code == 200

                all_res = client.get("/api/audit/findings?status=OPEN").json()
                findings = all_res["findings"]
                assert all_res["counts"]["manual_review"] >= 1
                assert all_res["counts"]["auto_fixable"] >= 1

                ambig_finding = next(f for f in findings if f["finding_type"] == "AMBIGUOUS_MATCH")
                assert ambig_finding["can_auto_fix"] is False
                assert ambig_finding["reversible"] is False
                assert len(ambig_finding["candidate_transactions"]) == 2
                assert all(c["source_label"] == "Gmail Bank Alert" for c in ambig_finding["candidate_transactions"])

                xfer_finding = next(f for f in findings if f["finding_type"] == "INTERNAL_TRANSFER_CANDIDATE")
                assert xfer_finding["can_auto_fix"] is True
                assert xfer_finding["transaction"]["source_label"] == "Nabil Bank Statement"

                # Date filtering excludes 2026-09-10 ambiguous finding when date_from=2026-09-14
                filtered = client.get("/api/audit/findings?status=OPEN&date_from=2026-09-14&date_to=2026-09-16").json()["findings"]
                assert all(f["id"] != ambig_finding["id"] for f in filtered)
                assert any(f["id"] == xfer_finding["id"] for f in filtered)

                # Single preview contains plain-English human_impacts
                single_prev = client.post(f"/api/audit/findings/{xfer_finding['id']}/preview").json()
                assert len(single_prev["human_impacts"]) >= 1

                # Bulk preview & bulk approve apply compatible fixes and skip manual-review items
                bulk_prev = client.post(
                    "/api/audit/findings/bulk-preview",
                    json={"finding_ids": [ambig_finding["id"], xfer_finding["id"]]},
                )
                assert bulk_prev.status_code == 200
                bp = bulk_prev.json()
                assert xfer_finding["id"] in bp["finding_ids"]
                assert any(s["id"] == ambig_finding["id"] for s in bp["skipped"])
                assert len(bp["human_impacts"]) >= 1

                bulk_app = client.post(
                    "/api/audit/findings/bulk-approve",
                    json={"finding_ids": [ambig_finding["id"], xfer_finding["id"]]},
                )
                assert bulk_app.status_code == 200
                ba = bulk_app.json()
                assert ba["applied_count"] == 1
                assert len(ba["skipped"]) == 1
    finally:
        db.close()
        app.dependency_overrides.clear()


def test_repair_amount_hash_collision_consolidates_without_unique_violation():
    """Verify legacy REPAIR_AMOUNT findings never fail with uq_account_transaction_hash."""
    from app.models.audit import AuditFinding
    from app.parsers.base import ParsedTransaction
    from app.services.deduplication import compute_transaction_hash

    SessionLocal = _setup_client()
    db = SessionLocal()
    try:
        nabil = Account(
            name="Nabil Main",
            institution="NABIL",
            account_type=AccountType.BANK,
            account_number="341009",
            currency="NPR",
        )
        db.add(nabil)
        db.commit()

        imp_broken = StatementImport(
            account_id=nabil.id,
            source=StatementSource.NABIL,
            filename="broken.pdf",
            file_hash="h_col_1",
            status=ImportStatus.NEEDS_REVIEW,
        )
        imp_valid = StatementImport(
            account_id=nabil.id,
            source=StatementSource.NABIL,
            filename="valid.pdf",
            file_hash="h_col_2",
            status=ImportStatus.IMPORTED,
        )
        db.add_all([imp_broken, imp_valid])
        db.commit()

        existing_hash = compute_transaction_hash(
            ParsedTransaction(
                source="NABIL",
                transaction_date=date(2026, 9, 20),
                transaction_timestamp=None,
                description_raw="QR/MART PAYMENT",
                debit_amount=Decimal("1413.00"),
                credit_amount=None,
                amount=Decimal("-1413.00"),
                balance_after=Decimal("8587.00"),
                source_reference=None,
                source_row_number=1,
                currency="NPR",
            ),
            str(nabil.id),
        )
        valid_existing = Transaction(
            account_id=nabil.id,
            statement_import_id=imp_valid.id,
            source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 20),
            description_raw="QR/MART PAYMENT",
            amount=Decimal("-1413.00"),
            debit_amount=Decimal("1413.00"),
            currency="NPR",
            balance_after=Decimal("8587.00"),
            source_row_number=1,
            transaction_hash=existing_hash,
            transaction_kind=TransactionKind.EXPENSE,
            category="Food & Dining",
            classification_source="USER",
        )
        broken_zero = Transaction(
            account_id=nabil.id,
            statement_import_id=imp_broken.id,
            source=StatementSource.NABIL,
            transaction_date=date(2026, 9, 20),
            description_raw="QR/MART PAYMENT",
            amount=Decimal("0.00"),
            currency="NPR",
            balance_after=Decimal("8587.00"),
            source_row_number=1,
            transaction_hash="broken-zero-hash",
            transaction_kind=TransactionKind.UNKNOWN,
        )
        db.add_all([valid_existing, broken_zero])
        db.commit()

        # Simulate an already-stored REPAIR_AMOUNT finding that targets the colliding amount
        legacy_finding = AuditFinding(
            account_id=nabil.id,
            transaction_id=broken_zero.id,
            finding_type="ZERO_AMOUNT",
            severity="HIGH",
            status="OPEN",
            title="Zero-amount transaction on 2026-09-20",
            explanation="Zero amount from earlier broken parse.",
            suggested_action="REPAIR_AMOUNT",
            proposed_patch={
                "new_amount": "-1413.00",
                "debit_amount": "1413.00",
                "credit_amount": None,
            },
            confidence=0.95,
            detector_source="DETERMINISTIC",
        )
        db.add(legacy_finding)
        db.commit()

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
        ):
            with TestClient(app) as client:
                # 1. Preview succeeds without UniqueViolation and shows broken row removed
                prev_res = client.post(f"/api/audit/findings/{legacy_finding.id}/preview")
                assert prev_res.status_code == 200
                prev_body = prev_res.json()
                assert str(broken_zero.id) in prev_body["deleted_transaction_ids"]
                assert any("duplicate" in line.lower() for line in prev_body["human_impacts"])

                # 2. Previewed finding remains visible under ?status=OPEN
                open_list = client.get("/api/audit/findings?status=OPEN").json()["findings"]
                assert any(f["id"] == str(legacy_finding.id) for f in open_list)

                # 3. Approve succeeds and keeps the existing complete record intact
                app_res = client.post(f"/api/audit/findings/{legacy_finding.id}/approve")
                assert app_res.status_code == 200
                rev_id = app_res.json()["id"]
                assert db.query(Transaction).count() == 1
                surviving = db.query(Transaction).one()
                assert surviving.id == valid_existing.id
                assert surviving.category == "Food & Dining"

                # 4. Rollback restores both rows cleanly
                rb_res = client.post(f"/api/audit/revisions/{rev_id}/rollback")
                assert rb_res.status_code == 200
                assert db.query(Transaction).count() == 2
    finally:
        db.close()
        app.dependency_overrides.clear()
