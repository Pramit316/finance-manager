"""AI provider status, synthetic connection test, and AI-assisted parse validation endpoints."""

from __future__ import annotations

from dataclasses import asdict
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import verify_jwt
from app.config import settings
from app.database import get_db
from app.services import ai_assistant_service
from app.services.gemini_service import (
    GeminiNotConfigured,
    GeminiPrivacyError,
    GeminiService,
    GeminiServiceError,
    GeminiTierError,
    classify_model_tier,
    get_runtime_connection_info,
)
from app.services.statement_ai_parser import assist_statement_parse

router = APIRouter()


class SyntheticParseAssistRequest(BaseModel):
    source: str = "NABIL"
    raw_text: str
    synthetic: bool = False
    use_gemini_synthetic: bool = False


@router.get("/status")
def get_ai_status():
    """Return backend-only AI provider status and privacy guards without exposing secrets."""
    svc = GeminiService.from_settings()
    tier, reason = classify_model_tier(svc.model)
    conn_info = get_runtime_connection_info(svc)
    ollama_configured = bool(settings.OLLAMA_BASE_URL.strip() and settings.OLLAMA_MODEL.strip())
    return {
        "gemini": {
            "configured": svc.configured,
            "connected": conn_info["connected"],
            "connection_state": conn_info["connection_state"],
            "unavailable_reason": conn_info["unavailable_reason"],
            "model": svc.model,
            "tier": tier,
            "tier_reason": reason,
            "max_output_tokens": svc.max_output_tokens,
            "synthetic_only": True,
            "personal_data_blocked": True,
        },
        "ollama": {
            "configured": ollama_configured,
            "base_url": settings.OLLAMA_BASE_URL.strip() or None,
            "model": settings.OLLAMA_MODEL.strip() or None,
            "local_only": True,
        },
        "guards": {
            "ai_db_writes_blocked": True,
            "deterministic_validation_required": True,
            "paid_models_blocked": True,
        },
    }


@router.post("/test-connection")
def test_gemini_connection():
    """Run a synthetic-only Gemini ping (no personal or financial data transmitted)."""
    svc = GeminiService.from_settings()
    tier, _ = classify_model_tier(svc.model)
    try:
        res = svc.check_connection()
        return {
            "ok": True,
            "provider": res.provider,
            "model": res.model,
            "tier": tier,
            "reply": res.text,
            "synthetic": res.synthetic,
            "prompt_token_count": res.prompt_token_count,
            "output_token_count": res.output_token_count,
        }
    except GeminiNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except (GeminiTierError, GeminiPrivacyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except GeminiServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/models")
def list_gemini_models():
    """List Gemini models visible to the backend API key with free/paid tier classification."""
    svc = GeminiService.from_settings()
    try:
        models = svc.list_models()
        return {
            "models": [
                {
                    "name": m.name,
                    "model_id": m.model_id,
                    "display_name": m.display_name,
                    "tier": m.tier,
                    "tier_reason": m.tier_reason,
                    "supported_actions": list(m.supported_actions),
                }
                for m in models
            ]
        }
    except GeminiNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except GeminiServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/parse-assist")
async def parse_assist_upload(
    source: str = Form("NABIL"),
    file: UploadFile = File(...),
):
    """Run deterministic statement parsing + validation, with local Ollama fallback if configured.

    Never sends uploaded personal statements to unpaid Gemini.
    """
    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Empty file")
    try:
        res = assist_statement_parse(
            source=source,
            file_bytes=file_bytes,
            filename=file.filename or "statement.pdf",
            synthetic=False,
            allow_gemini_synthetic=False,
        )
        return asdict(res)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/parse-assist-text")
def parse_assist_text(req: SyntheticParseAssistRequest):
    """Validate synthetic or local redacted statement text. Refuses personal data on unpaid Gemini."""
    try:
        res = assist_statement_parse(
            source=req.source,
            raw_text=req.raw_text,
            synthetic=req.synthetic,
            allow_gemini_synthetic=req.use_gemini_synthetic,
        )
        return asdict(res)
    except GeminiPrivacyError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except GeminiServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ── Conversational AI Assistant Endpoints ────────────────────────────────────


class AssistantChatRequest(BaseModel):
    message: str
    conversation_id: Optional[uuid.UUID] = None
    page_context: Optional[dict] = None


class AssistantContextRequest(BaseModel):
    page_context: Optional[dict] = None


class AssistantUndoRequest(BaseModel):
    conversation_id: Optional[uuid.UUID] = None


def _actor_user_id(user: dict | None) -> str:
    if user and user.get("sub"):
        return str(user["sub"])
    return "local-development-user"


@router.get("/assistant/conversations")
def list_assistant_conversations(
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    return {
        "conversations": ai_assistant_service.list_conversations(
            db, actor_user_id=_actor_user_id(user)
        )
    }


@router.get("/assistant/conversations/{conversation_id}")
def get_assistant_conversation(
    conversation_id: uuid.UUID,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    try:
        return ai_assistant_service.get_conversation_detail(
            db, conversation_id=conversation_id, actor_user_id=_actor_user_id(user)
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


@router.delete("/assistant/conversations/{conversation_id}")
def delete_assistant_conversation(
    conversation_id: uuid.UUID,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    try:
        ai_assistant_service.delete_conversation(
            db, conversation_id=conversation_id, actor_user_id=_actor_user_id(user)
        )
        return {"deleted": True}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))


@router.post("/assistant/context-insights")
def get_assistant_context_insights(
    req: AssistantContextRequest,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    _ = _actor_user_id(user)
    try:
        return ai_assistant_service.get_context_insights(
            db, raw_page_context=req.page_context
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/assistant/chat")
def assistant_chat(
    req: AssistantChatRequest,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    try:
        return ai_assistant_service.process_chat_message(
            db,
            message=req.message,
            conversation_id=req.conversation_id,
            actor_user_id=_actor_user_id(user),
            page_context=req.page_context,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/assistant/chat/stream")
def assistant_chat_stream(
    req: AssistantChatRequest,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    actor_id = _actor_user_id(user)
    try:
        gen = ai_assistant_service.stream_chat_message(
            db,
            message=req.message,
            conversation_id=req.conversation_id,
            actor_user_id=actor_id,
            page_context=req.page_context,
        )
        return StreamingResponse(gen, media_type="text/event-stream")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/assistant/actions/{pending_action_id}/confirm")
def confirm_assistant_action(
    pending_action_id: uuid.UUID,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    try:
        return ai_assistant_service.confirm_action(
            db,
            pending_action_id=pending_action_id,
            actor_user_id=_actor_user_id(user),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/assistant/actions/{pending_action_id}/cancel")
def cancel_assistant_action(
    pending_action_id: uuid.UUID,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    try:
        return ai_assistant_service.cancel_action(
            db,
            pending_action_id=pending_action_id,
            actor_user_id=_actor_user_id(user),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/assistant/undo/{revision_id}")
def undo_assistant_revision(
    revision_id: uuid.UUID,
    body: Optional[AssistantUndoRequest] = None,
    user: dict | None = Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    try:
        return ai_assistant_service.undo_revision_for_user(
            db,
            revision_id=revision_id,
            actor_user_id=_actor_user_id(user),
            conversation_id=body.conversation_id if body else None,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
