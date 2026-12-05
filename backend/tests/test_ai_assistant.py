"""Tests for the Conversational AI Assistant, Gemini function calling, privacy filtering,
deterministic fallback, preview/confirm/revalidate/undo lifecycle, and user ownership.
"""

from __future__ import annotations

import uuid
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
from app.models.assistant import AssistantConversation, AssistantPendingAction
from app.models.audit import AuditRevision
from app.models.statement_import import ImportStatus, StatementImport, StatementSource
from app.models.transaction import Transaction, TransactionKind
from app.services import ai_assistant_service, ai_assistant_tools, financial_context_service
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


def test_financial_context_reuses_verified_totals_and_validates_filters():
    SessionLocal = _setup_test_db()
    db = SessionLocal()
    try:
        nabil, _, _, _, _, _ = _seed_sample_data(db)
        today = date.today()
        context = financial_context_service.build_financial_context(
            db,
            raw_page_context={
                "page": "transactions",
                "account_id": str(nabil.id),
                "date_from": today.isoformat(),
                "date_to": today.isoformat(),
            },
        )
        assert context["summary"]["total_spending"] == Decimal("3250.00")
        assert context["summary"]["internal_transfers"] == Decimal("5000.00")
        assert context["financial_health"]["unknown_transaction_count"] == 1
        assert not context["financial_health"]["is_reliable"]
        assert any("unknown classification" in warning for warning in context["financial_health"]["reliability_warnings"])

        all_time_context = financial_context_service.build_financial_context(
            db, raw_page_context={"page": "dashboard", "all_time": True}
        )
        assert all_time_context["period_label"] == "All time"
        assert all_time_context["summary"]["total_spending"] == Decimal("3250.00")
        monthly_comparison = ai_assistant_tools.tool_compare_spending_periods(
            db, args={}, page_context={"page": "dashboard", "all_time": True}
        )
        assert monthly_comparison["period_label"] != "All time"

        expense_context = financial_context_service.build_financial_context(
            db,
            raw_page_context={
                "account_id": str(nabil.id),
                "date_from": today.isoformat(),
                "date_to": today.isoformat(),
                "transaction_kind": "EXPENSE",
                "min_amount": "1000",
            },
        )
        assert expense_context["summary"]["total_spending"] == Decimal("2500.00")

        income_context = financial_context_service.build_financial_context(
            db,
            raw_page_context={
                "account_id": str(nabil.id),
                "date_from": today.isoformat(),
                "date_to": today.isoformat(),
                "transaction_kind": "INCOME",
            },
        )
        assert income_context["summary"]["total_spending"] == Decimal("0.00")

        for invalid_context in (
            {"account_id": "not-a-uuid"},
            {"transaction_kind": "NOT_A_KIND"},
            {"date_from": "2026-02-30"},
        ):
            try:
                financial_context_service.build_financial_context(
                    db, raw_page_context=invalid_context
                )
                assert False, "Expected invalid page context to be rejected"
            except ValueError:
                pass

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            TestClient(app) as client,
        ):
            response = client.post(
                "/api/ai/assistant/context-insights",
                json={"page_context": {"account_id": "not-a-uuid"}},
            )
            assert response.status_code == 400
    finally:
        db.close()
        app.dependency_overrides.clear()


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
                # 1. Gemini receives only the question, never database summaries.
                res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Review my spending trends."},
                )
                assert res.status_code == 200
                body = res.json()
                assert len(captured_prompts) == 1
                assert "3250" not in captured_prompts[0]
                meta = body["assistant_message"]["metadata"]
                assert meta["result"]["kind"] == "writes_disabled"
                assert "pending_action_id" not in meta
                assert db.query(AssistantPendingAction).count() == 0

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
                assert "quota" in q_meta["notice"].lower()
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


def test_read_only_chat_rejects_mutations_and_preserves_conversation_history():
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
                # Financial questions use deterministic data-backed analysis.
                overview = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "How am I doing financially this month?"},
                )
                assert overview.status_code == 200
                overview_body = overview.json()
                conv_id = overview_body["conversation_id"]
                assert overview_body["assistant_message"]["metadata"]["result"]["kind"] == "financial_analysis"
                assert overview_body["assistant_message"]["metadata"]["result"]["metrics"][1]["value"] == "3250.00"

                # Write requests are rejected and do not produce pending actions.
                mutate = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Categorise all Bhatbhateni payments as groceries.", "conversation_id": conv_id},
                )
                assert mutate.status_code == 200
                assert "temporarily disabled" in mutate.json()["assistant_message"]["content"].lower()
                assert db.query(AssistantPendingAction).count() == 0

                # A legacy pending action cannot be confirmed through the API.
                conv = db.query(AssistantConversation).filter(AssistantConversation.id == uuid.UUID(conv_id)).one()
                pending = AssistantPendingAction(
                    conversation_id=conv.id,
                    user_id="local-development-user",
                    action_type="DELETE_TRANSACTIONS",
                    status="PENDING",
                    target_ids=[str(zero_id)],
                    params={},
                    preview_snapshot={},
                )
                db.add(pending)
                db.commit()
                confirm = client.post(f"/api/ai/assistant/actions/{pending.id}/confirm")
                assert confirm.status_code == 400
                db.expire_all()
                assert db.query(Transaction).filter(Transaction.id == bhat1_id).one().category is None
                assert db.query(Transaction).filter(Transaction.id == zero_id).one().amount == Decimal("0.00")

                # Read-only audit inspection and stored chat history still work.
                audit_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Find transactions missing from Gmail sync.", "conversation_id": conv_id},
                ).json()
                assert audit_res["assistant_message"]["metadata"]["result"]["kind"] == "audit_report"
                assert audit_res["assistant_message"]["metadata"]["result"]["missing_from_gmail_count"] >= 1

                hist = client.get("/api/ai/assistant/conversations").json()["conversations"]
                assert any(c["id"] == conv_id for c in hist)
                detail = client.get(f"/api/ai/assistant/conversations/{conv_id}").json()
                assert len(detail["messages"]) >= 6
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
            # User A owns a conversation and a legacy pending action.
            from app.auth import verify_jwt

            app.dependency_overrides[verify_jwt] = lambda: {"sub": "user-a"}
            conv = AssistantConversation(user_id="user-a", title="Legacy action")
            db.add(conv)
            db.flush()
            pending = AssistantPendingAction(
                conversation_id=conv.id,
                user_id="user-a",
                action_type="DELETE_TRANSACTIONS",
                status="PENDING",
                target_ids=[],
                params={},
                preview_snapshot={},
            )
            db.add(pending)
            db.commit()
            conv_id = conv.id
            pending_id = pending.id

            with TestClient(app) as client:
                assert client.get(f"/api/ai/assistant/conversations/{conv_id}").status_code == 200

            # User B tries to read User A's conversation or confirm User A's action -> 403
            app.dependency_overrides[verify_jwt] = lambda: {"sub": "user-b"}
            with TestClient(app) as client:
                assert client.get(f"/api/ai/assistant/conversations/{conv_id}").status_code == 403
                assert client.post(f"/api/ai/assistant/actions/{pending_id}/confirm").status_code == 400
                assert client.get("/api/ai/assistant/conversations").json()["conversations"] == []
    finally:
        db.close()
        app.dependency_overrides.clear()


def test_financial_health_conversation_flow_and_non_retryable_region_cache():
    """Verify audit checklist routing, multi-turn references, greetings, clarifications, and region caching."""
    from app.services import gemini_service

    gemini_service.reset_runtime_state()
    SessionLocal = _setup_test_db()
    db = SessionLocal()
    try:
        nabil, _, _, _, _, _ = _seed_sample_data(db)
        # Add 3 more auto-fixable UNKNOWN/duplicate/type-mismatch rows so "fix the first three" has >= 3 items
        today = date.today()
        imp = db.query(StatementImport).first()
        extra_rows = [
            Transaction(
                account_id=nabil.id,
                statement_import_id=imp.id,
                source=StatementSource.NABIL,
                transaction_date=today,
                description_raw="UNKNOWN ROW 2",
                amount=Decimal("-200.00"),
                debit_amount=Decimal("200.00"),
                currency="NPR",
                balance_after=Decimal("12800.00"),
                source_row_number=5,
                transaction_hash="extra-u1",
                transaction_kind=TransactionKind.UNKNOWN,
            ),
            Transaction(
                account_id=nabil.id,
                statement_import_id=imp.id,
                source=StatementSource.NABIL,
                transaction_date=today,
                description_raw="UNKNOWN ROW 3",
                amount=Decimal("-300.00"),
                debit_amount=Decimal("300.00"),
                currency="NPR",
                balance_after=Decimal("12500.00"),
                source_row_number=6,
                transaction_hash="extra-u2",
                transaction_kind=TransactionKind.UNKNOWN,
            ),
            # Ambiguous zero-amount row requiring manual review
            Transaction(
                account_id=nabil.id,
                statement_import_id=imp.id,
                source=StatementSource.NABIL,
                transaction_date=today,
                description_raw="UNRECOVERABLE ZERO ROW",
                amount=Decimal("0.00"),
                currency="NPR",
                balance_after=Decimal("12500.00"),
                source_row_number=7,
                transaction_hash="extra-z1",
                transaction_kind=TransactionKind.UNKNOWN,
            ),
        ]
        db.add_all(extra_rows)
        db.commit()

        # Part A: Gemini unavailable (local deterministic fallback)
        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("")),
        ):
            with TestClient(app) as client:
                # 1. Greeting ("Hi.") -> conversational greeting, NEVER search_transactions
                hi_res = client.post("/api/ai/assistant/chat", json={"message": "Hi."}).json()
                conv_id = hi_res["conversation_id"]
                assert hi_res["assistant_message"]["metadata"]["tool_name"] is None
                assert "FinTrack" in hi_res["assistant_message"]["content"]

                # 2. Apply requests are refused without creating conversational changes.
                bug_res = client.post(
                    "/api/ai/assistant/chat",
                    json={
                        "message": "All the transactions in the financial check list, can you apply the recommended changes?",
                        "conversation_id": conv_id,
                    },
                ).json()
                bug_meta = bug_res["assistant_message"]["metadata"]
                assert bug_meta["tool_name"] == "get_financial_health_summary"
                assert "temporarily disabled" in bug_res["assistant_message"]["content"].lower()

                # 3. Alternative wording is also rejected.
                rec_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Apply all recommended changes in my financial checklist.", "conversation_id": conv_id},
                ).json()
                assert rec_res["assistant_message"]["metadata"]["tool_name"] is None
                assert "temporarily disabled" in rec_res["assistant_message"]["content"].lower()

                # 4. "What issues did you find?" -> list_open_audit_findings
                list_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "What issues did you find?", "conversation_id": conv_id},
                ).json()
                list_meta = list_res["assistant_message"]["metadata"]
                assert list_meta["tool_name"] == "list_open_audit_findings"
                assert list_meta["result"]["total_count"] >= 4

                # 5. Contextual write commands stay read-only as well.
                first3_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Fix the first three.", "conversation_id": conv_id},
                ).json()
                f3_meta = first3_res["assistant_message"]["metadata"]
                assert f3_meta["tool_name"] is None
                assert "temporarily disabled" in first3_res["assistant_message"]["content"].lower()
                assert db.query(AuditRevision).count() == 0

                # 6. "Why didn't you fix the others?" -> explain_audit_finding(explain_skipped=True)
                why_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Why didn't you fix the others?", "conversation_id": conv_id},
                ).json()
                assert why_res["assistant_message"]["metadata"]["tool_name"] == "explain_audit_finding"

                # 7. Conversational rollback is refused.
                undo_prev = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Undo the changes.", "conversation_id": conv_id},
                ).json()
                assert undo_prev["assistant_message"]["metadata"]["tool_name"] is None
                assert "temporarily disabled" in undo_prev["assistant_message"]["content"].lower()

                # 8. Transaction deletes are also refused.
                del_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Delete unknown transactions with zero amounts.", "conversation_id": conv_id},
                ).json()
                assert del_res["assistant_message"]["metadata"]["tool_name"] is None
                assert "temporarily disabled" in del_res["assistant_message"]["content"].lower()

                # 9. Ambiguous / unsupported request -> asks for clarification, NEVER search_transactions
                unk_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "Book me a flight to Pokhara tomorrow.", "conversation_id": conv_id},
                ).json()
                assert unk_res["assistant_message"]["metadata"]["tool_name"] is None
                assert "try asking" in unk_res["assistant_message"]["content"].lower()

                # 10. Streaming endpoint returns SSE status, delta, and done frames
                stream_res = client.post(
                    "/api/ai/assistant/chat/stream",
                    json={"message": "Show my Financial Health summary.", "conversation_id": conv_id},
                )
                assert stream_res.status_code == 200
                assert "text/event-stream" in stream_res.headers["content-type"]
                assert '"type": "done"' in stream_res.text

        # Part B: Gemini-enabled + non-retryable regional error circuit breaker
        gemini_service.reset_runtime_state()
        call_count = {"n": 0}

        class FakeRegionModels:
            def generate_content(self, **kwargs):
                call_count["n"] += 1
                raise RuntimeError("400 FAILED_PRECONDITION: User location is not supported for the API use.")

        class FakeClient:
            models = FakeRegionModels()

        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("fake-key")),
            patch("app.services.gemini_service.GeminiService._require_client", return_value=FakeClient()),
        ):
            with TestClient(app) as client:
                # First call hits fake region error once
                r1 = client.post("/api/ai/assistant/chat", json={"message": "What issues did you find?"})
                assert r1.status_code == 200
                assert call_count["n"] == 1
                assert r1.json()["assistant_message"]["metadata"]["tool_name"] == "list_open_audit_findings"

                # Second call MUST NOT retry Gemini because regional block is cached
                r2 = client.post("/api/ai/assistant/chat", json={"message": "Apply all recommended changes in my financial checklist."})
                assert r2.status_code == 200
                assert call_count["n"] == 1
                assert r2.json()["assistant_message"]["metadata"]["tool_name"] == "get_financial_health_summary"

                # /api/ai/status reports connection_state == "unavailable"
                st = client.get("/api/ai/status").json()
                assert st["gemini"]["connection_state"] == "unavailable"
                assert st["gemini"]["connected"] is False

        # Part C: Gemini-enabled happy path (structured function call to Financial Health)
        gemini_service.reset_runtime_state()
        with (
            patch.object(settings, "SUPABASE_URL", ""),
            patch.object(settings, "SUPABASE_JWKS_URL", ""),
            patch.object(settings, "SUPABASE_JWT_SECRET", ""),
            patch.object(settings, "GEMINI_API_KEY", settings.GEMINI_API_KEY.__class__("fake-key")),
            patch(
                "app.services.gemini_service.GeminiService.select_tool_call",
                return_value=GeminiFunctionCallResult(
                    provider="gemini",
                    model="gemini-4-hydrogen",
                    function_name="preview_bulk_audit_corrections",
                    arguments={},
                    text="",
                    tool_calls=({"name": "preview_bulk_audit_corrections", "arguments": {}},),
                ),
            ),
        ):
            with TestClient(app) as client:
                g_res = client.post(
                    "/api/ai/assistant/chat",
                    json={"message": "All the transactions in the financial check list, can you apply the recommended changes?"},
                ).json()
                assert g_res["assistant_message"]["metadata"]["tool_name"] == "preview_bulk_audit_corrections"
                assert g_res["assistant_message"]["metadata"]["interpreter_mode"] == "gemini (gemini-4-hydrogen)"
                assert g_res["assistant_message"]["metadata"]["result"]["kind"] == "writes_disabled"
    finally:
        gemini_service.reset_runtime_state()
        db.close()
        app.dependency_overrides.clear()
