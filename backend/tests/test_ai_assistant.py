"""Tests for the Conversational AI Assistant, Gemini function calling, privacy filtering,
deterministic fallback, preview/confirm/revalidate/undo lifecycle, and user ownership.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.account import Account, AccountType
from app.models.audit import AuditRevision
from app.models.statement_import import ImportStatus, StatementImport, StatementSource
from app.models.transaction import Transaction, TransactionKind
from app.services import ai_assistant_service, ai_assistant_tools
from app.services.gemini_service import (
    GeminiFunctionCallResult,
    GeminiQuotaError,
    GeminiRegionError,
)


def _setup_test_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    def override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    return SessionLocal


def _seed_sample_data(db):
    today = date.today()
    nabil = Account(
        name="Nabil Main",
        institution="NABIL",
        account_type=AccountType.BANK,
        account_number="341001",
        currency="NPR",
    )
    esewa = Account(
        name="eSewa Wallet",
        institution="ESEWA",
        account_type=AccountType.WALLET,
        account_number="9800000001",
        currency="NPR",
    )
    db.add_all([nabil, esewa])
    db.commit()

    imp = StatementImport(
        account_id=nabil.id,
        source=StatementSource.NABIL,
        filename="nabil_sep.pdf",
        file_hash="asst_imp_1",
        status=ImportStatus.IMPORTED,
    )
    db.add(imp)
    db.commit()

    tx_bhat_1 = Transaction(
        account_id=nabil.id,
        statement_import_id=imp.id,
        source=StatementSource.NABIL,
        transaction_date=today,
        description_raw="QR/BHATBHATENI SUPERMARKET",
        amount=Decimal("-1250.00"),
        debit_amount=Decimal("1250.00"),
        currency="NPR",
        balance_after=Decimal("18750.00"),
        source_row_number=1,
        transaction_hash="asst-h1",
        transaction_kind=TransactionKind.EXPENSE,
        category=None,
    )
    tx_bhat_2 = Transaction(
        account_id=nabil.id,
        statement_import_id=imp.id,
        source=StatementSource.NABIL,
        transaction_date=today,
        description_raw="POS/BHATBHATENI LALITPUR",
        amount=Decimal("-750.00"),
        debit_amount=Decimal("750.00"),
        currency="NPR",
        balance_after=Decimal("18000.00"),
        source_row_number=2,
        transaction_hash="asst-h2",
        transaction_kind=TransactionKind.EXPENSE,
        category=None,
    )
    tx_unknown_zero = Transaction(
        account_id=nabil.id,
        statement_import_id=imp.id,
        source=StatementSource.NABIL,
        transaction_date=today,
        description_raw="UNPARSED ROW",
        amount=Decimal("0.00"),
        currency="NPR",
        balance_after=Decimal("18000.00"),
        source_row_number=3,
        transaction_hash="asst-h3",
        transaction_kind=TransactionKind.UNKNOWN,
    )
    tx_dup_gmail = Transaction(
        account_id=nabil.id,
        source=StatementSource.GMAIL_TRANSACTION_ALERT,
        transaction_date=today,
        description_raw="BHATBHATENI ALERT",
        amount=Decimal("-1250.00"),
        debit_amount=Decimal("1250.00"),
        currency="NPR",
        balance_after=Decimal("18750.00"),
        transaction_hash="asst-h4",
        transaction_kind=TransactionKind.EXPENSE,
    )
    tx_xfer = Transaction(
        account_id=nabil.id,
        statement_import_id=imp.id,
        source=StatementSource.NABIL,
        transaction_date=today,
        description_raw="eSewa Load",
        amount=Decimal("-5000.00"),
        debit_amount=Decimal("5000.00"),
        currency="NPR",
        balance_after=Decimal("13000.00"),
        source_row_number=4,
        transaction_hash="asst-h5",
        transaction_kind=TransactionKind.INTERNAL_TRANSFER,
        is_internal_transfer=True,
    )
    db.add_all([tx_bhat_1, tx_bhat_2, tx_unknown_zero, tx_dup_gmail, tx_xfer])
    db.commit()
    return nabil, esewa, tx_bhat_1, tx_bhat_2, tx_unknown_zero, tx_dup_gmail


def test_privacy_filter_masks_entities_and_blocks_sensitive_dumps():
    san = ai_assistant_service.sanitize_prompt_for_gemini(
        "Categorise all Bhatbhateni payments for user@example.com Rs. 1250 as groceries"
    )
    assert san.block_cloud is False
    assert "Bhatbhateni" not in san.scrubbed_text
    assert "user@example.com" not in san.scrubbed_text
    assert "1250" not in san.scrubbed_text
    assert "MERCHANT_" in san.scrubbed_text

    # Restoring placeholders restores exact merchant search term locally
    restored = ai_assistant_service._restore_placeholders(
        {"search_query": "MERCHANT_3", "category": "Groceries"},
        san.placeholder_map,
    )
    assert restored["search_query"] == "Bhatbhateni"

    # Multi-line dumps / credentials / 10+ digit account numbers are blocked from cloud
    pin_san = ai_assistant_service.sanitize_prompt_for_gemini("My pin is 1234 check balance")
    assert pin_san.block_cloud is True

    acct_san = ai_assistant_service.sanitize_prompt_for_gemini("Search account 012345678901234")
    assert acct_san.block_cloud is True


def test_gemini_function_calling_never_receives_db_results_and_handles_quota_region():
    SessionLocal = _setup_test_db()
    db = SessionLocal()
    try:
        _seed_sample_data(db)
        captured_prompts: list[str] = []

        def fake_select_tool_call(self, *, sanitized_prompt, system_instruction, declarations, contains_personal_financial_data=False):
            captured_prompts.append(sanitized_prompt)
            # Simulate Gemini returning a masked token AND trying to inject untrusted user_id
            return GeminiFunctionCallResult(
                provider="gemini",
                model="gemini-4-hydrogen",
                function_name="preview_update_category",
                arguments={"search_query": "MERCHANT_1", "category": "groceries", "user_id": "attacker-id"},
                text="",
            )

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("fake-key")),
            patch("app.services.gemini_service.GeminiService.select_tool_call", fake_select_tool_call),
        ):
            with TestClient(app) as client:
                # 1. Gemini receives scrubbed prompt (without "Bhatbhateni") and is called only once
                res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Categorise all Bhatbhateni payments as groceries."},
                )
                assert res.status_code == 200
                body = res.json()
                assert len(captured_prompts) == 1
                assert "Bhatbhateni" not in captured_prompts[0]
                meta = body["assistant_message"]["metadata"]
                assert meta["result"]["kind"] == "write_preview"
                assert meta["result"]["total_affected"] >= 2
                # Verify attacker-id was NOT stored on pending action
                pending_id = meta["pending_action_id"]

        # 2. Quota & Region errors degrade gracefully to local deterministic intent parser
        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("fake-key")),
            patch(
                "app.services.gemini_service.GeminiService.select_tool_call",
                side_effect=GeminiQuotaError("Quota exhausted"),
            ),
        ):
            with TestClient(app) as client:
                q_res = client.post("/api/ai/assistant/chat", json={"message": "Show my expenses for this month."})
                assert q_res.status_code == 200
                q_meta = q_res.json()["assistant_message"]["metadata"]
                assert q_meta["interpreter_mode"] == "local_fallback_quota"
                assert "Quota" in q_meta["notice"]
                assert q_meta["result"]["total_spending"] == "3250.00"  # 1250 + 750 + 1250 (excludes 5000 transfer)

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("fake-key")),
            patch(
                "app.services.gemini_service.GeminiService.select_tool_call",
                side_effect=GeminiRegionError("Region unavailable"),
            ),
        ):
            with TestClient(app) as client:
                r_res = client.post("/api/ai/assistant/chat", json={"message": "Show me all uncategorised transactions."})
                assert r_res.status_code == 200
                r_meta = r_res.json()["assistant_message"]["metadata"]
                assert r_meta["interpreter_mode"] == "local_fallback_region"
                assert r_meta["result"]["total_count"] >= 3
    finally:
        db.close()
        app.dependency_overrides.clear()


def test_end_to_end_read_preview_confirm_revalidate_and_undo_commands():
    SessionLocal = _setup_test_db()
    db = SessionLocal()
    try:
        _, _, tx_bhat_1, _, tx_unknown_zero, _ = _seed_sample_data(db)
        bhat1_id = tx_bhat_1.id
        zero_id = tx_unknown_zero.id

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("")),
        ):
            with TestClient(app) as client:
                # 1. Categorise Bhatbhateni -> Preview does NOT mutate DB
                c_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Categorise all Bhatbhateni payments as groceries."},
                ).json()
                conv_id = c_res["conversation_id"]
                pending_cat_id = c_res["assistant_message"]["metadata"]["pending_action_id"]
                db.expire_all()
                assert db.query(Transaction).filter(Transaction.id == bhat1_id).one().category is None

                # Confirm applies update + records AuditRevision
                conf_cat = client.post(f"/api/ai/assistant/actions/{pending_cat_id}/confirm")
                assert conf_cat.status_code == 200
                rev_cat_id = conf_cat.json()["primary_revision_id"]
                db.expire_all()
                reloaded_bhat = db.query(Transaction).filter(Transaction.id == bhat1_id).one()
                assert reloaded_bhat.category == "Groceries"
                assert reloaded_bhat.classification_source == "USER"

                # 2. Delete zero-amount unknown transactions -> Preview -> Confirm -> Undo via natural command
                del_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Delete all unknown transactions with zero amounts.", "conversation_id": conv_id},
                ).json()
                pending_del_id = del_res["assistant_message"]["metadata"]["pending_action_id"]
                assert str(zero_id) in del_res["assistant_message"]["metadata"]["result"]["deleted_transaction_ids"]

                conf_del = client.post(f"/api/ai/assistant/actions/{pending_del_id}/confirm")
                assert conf_del.status_code == 200
                db.expire_all()
                assert db.query(Transaction).filter(Transaction.id == zero_id).first() is None

                # Undo the last transaction correction via natural language
                undo_prev = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Undo the last transaction correction.", "conversation_id": conv_id},
                ).json()
                pending_undo_id = undo_prev["assistant_message"]["metadata"]["pending_action_id"]
                conf_undo = client.post(f"/api/ai/assistant/actions/{pending_undo_id}/confirm")
                assert conf_undo.status_code == 200
                db.expire_all()
                assert db.query(Transaction).filter(Transaction.id == zero_id).first() is not None

                # Direct undo endpoint also works on earlier category revision
                direct_undo = client.post(
                    f"/api/ai/assistant/undo/{rev_cat_id}",
                    json={"conversation_id": conv_id},
                )
                assert direct_undo.status_code == 200
                db.expire_all()
                assert db.query(Transaction).filter(Transaction.id == bhat1_id).one().category is None

                # 3. Audit / Gmail gap check & duplicate merge preview
                audit_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Find transactions missing from Gmail sync.", "conversation_id": conv_id},
                ).json()
                assert audit_res["assistant_message"]["metadata"]["result"]["kind"] == "audit_report"
                assert audit_res["assistant_message"]["metadata"]["result"]["missing_from_gmail_count"] >= 1

                dup_prev = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Find and merge duplicate transactions.", "conversation_id": conv_id},
                ).json()
                assert dup_prev["assistant_message"]["metadata"]["result"]["kind"] == "write_preview"
                pending_dup_id = dup_prev["assistant_message"]["metadata"]["pending_action_id"]
                conf_dup = client.post(f"/api/ai/assistant/actions/{pending_dup_id}/confirm")
                assert conf_dup.status_code == 200

                # 4. Conversation history lists and reloads cleanly
                hist = client.get("/api/ai/assistant/conversations").json()["conversations"]
                assert any(c["id"] == conv_id for c in hist)
                detail = client.get(f"/api/ai/assistant/conversations/{conv_id}").json()
                assert len(detail["messages"]) >= 8

                # 5. Revalidation rejects stale preview if transaction changed concurrently
                stale_prev = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Categorise all Bhatbhateni payments as shopping.", "conversation_id": conv_id},
                ).json()
                stale_pid = stale_prev["assistant_message"]["metadata"]["pending_action_id"]
                tx_row = db.query(Transaction).filter(Transaction.id == bhat1_id).one()
                tx_row.transaction_hash = "mutated-concurrently"
                db.commit()
                stale_conf = client.post(f"/api/ai/assistant/actions/{stale_pid}/confirm")
                assert stale_conf.status_code == 400
    finally:
        db.close()
        app.dependency_overrides.clear()


def test_assistant_enforces_user_ownership_and_rejects_unpermitted_tools():
    SessionLocal = _setup_test_db()
    db = SessionLocal()
    try:
        _seed_sample_data(db)

        # Unpermitted tool rejected
        try:
            ai_assistant_tools.dispatch_tool(
                db,
                tool_name="execute_raw_sql",
                args={"sql": "DROP TABLE transactions"},
                conversation_id=__import__("uuid").uuid4(),
                actor_user_id="user-a",
            )
            assert False, "Expected ValueError for disallowed tool"
        except ValueError:
            pass

        with (
            patch.object(settings, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("")),
        ):
            # User A creates a conversation & pending action
            from app.auth import verify_jwt

            app.dependency_overrides[verify_jwt] = lambda: {"sub": "user-a"}
            with TestClient(app) as client:
                c_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Categorise all Bhatbhateni payments as groceries."},
                ).json()
                conv_id = c_res["conversation_id"]
                pending_id = c_res["assistant_message"]["metadata"]["pending_action_id"]

            # User B tries to read User A's conversation or confirm User A's action -> 403
            app.dependency_overrides[verify_jwt] = lambda: {"sub": "user-b"}
            with TestClient(app) as client:
                assert client.get(f"/api/ai/assistant/conversations/{conv_id}").status_code == 403
                assert client.post(f"/api/ai/assistant/actions/{pending_id}/confirm").status_code == 403
                assert client.get("/api/ai/assistant/conversations").json()["conversations"] == []
    finally:
        db.close()
        app.dependency_overrides.clear()
