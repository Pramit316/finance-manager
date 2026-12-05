"""AI provider status, synthetic connection test, and AI-assisted parse validation endpoints."""

from __future__ import annotations

from dataclasses import asdict
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from app.config import settings
from app.services.gemini_service import (
    GeminiNotConfigured,
    GeminiPrivacyError,
    GeminiService,
    GeminiServiceError,
    GeminiTierError,
    classify_model_tier,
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
    ollama_configured = bool(settings.OLLAMA_BASE_URL.strip() and settings.OLLAMA_MODEL.strip())
    return {
        "gemini": {
            "configured": svc.configured,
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
