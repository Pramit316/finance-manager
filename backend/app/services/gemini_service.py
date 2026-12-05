"""Backend-only Gemini client.

This service is the only place that reads the Gemini API key. It calls the
official Google GenAI SDK with an API key, never Vertex or enterprise mode.

Free-tier Gemini can use submitted prompts to improve Google products, so this
service accepts synthetic prompts only. Personal financial data must not be sent.
Paid-only models are rejected and there is no automatic fallback to a paid model.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field

from app.config import settings

_STATE_LOCK = threading.Lock()
_RUNTIME_STATE: dict[str, object] = {
    "region_blocked": False,
    "last_connected_ok": False,
    "unavailable_reason": None,
}


def reset_runtime_state() -> None:
    """Clear cached connectivity state (used by explicit connection checks and tests)."""
    with _STATE_LOCK:
        _RUNTIME_STATE["region_blocked"] = False
        _RUNTIME_STATE["last_connected_ok"] = False
        _RUNTIME_STATE["unavailable_reason"] = None


def get_runtime_connection_info(svc: "GeminiService") -> dict[str, object]:
    if not svc.configured:
        return {
            "connection_state": "not_configured",
            "connected": False,
            "unavailable_reason": "GEMINI_API_KEY is not configured.",
        }
    tier, reason = classify_model_tier(svc.model)
    if tier != "free_tier":
        return {
            "connection_state": "unavailable",
            "connected": False,
            "unavailable_reason": reason,
        }
    with _STATE_LOCK:
        if _RUNTIME_STATE["region_blocked"]:
            return {
                "connection_state": "unavailable",
                "connected": False,
                "unavailable_reason": _RUNTIME_STATE["unavailable_reason"],
            }
        if _RUNTIME_STATE["last_connected_ok"]:
            return {
                "connection_state": "connected",
                "connected": True,
                "unavailable_reason": None,
            }
        if _RUNTIME_STATE["unavailable_reason"]:
            return {
                "connection_state": "unavailable",
                "connected": False,
                "unavailable_reason": _RUNTIME_STATE["unavailable_reason"],
            }
    return {
        "connection_state": "configured",
        "connected": False,
        "unavailable_reason": None,
    }

# Documented on the Gemini API model pages as of December 2026.
# Hydrogen and Flash-Lite are available on the free tier.
# Neon and Carbon require the paid API tier.
# https://aistudio.google.com/docs/choosing-a-model
_FREE_TIER_PREFIXES: tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
)
_PAID_ONLY_PREFIXES: tuple[str, ...] = (
    "gemini-4-neon",
    "gemini-4-carbon",
)
_KEY_QUERY = re.compile(r"(?i)(key=)[^&\s\"']+")

SYNTHETIC_CONNECTION_PROMPT = (
    "Synthetic connectivity check with no personal or financial information. "
    "Reply with exactly PONG."
)


class GeminiServiceError(Exception):
    """Base error. Messages are safe to log; they do not contain API keys."""


class GeminiNotConfigured(GeminiServiceError):
    """Raised when GEMINI_API_KEY is missing."""


class GeminiPrivacyError(GeminiServiceError):
    """Raised when a request would send personal data to unpaid Gemini."""


class GeminiTierError(GeminiServiceError):
    """Raised when the configured model is not an allowed free-tier model."""


class GeminiRequestError(GeminiServiceError):
    """Raised when the Gemini API request fails. The message is redacted."""


class GeminiQuotaError(GeminiRequestError):
    """Raised when the Gemini free-tier quota or rate limit is exceeded."""


class GeminiRegionError(GeminiRequestError):
    """Raised when the Gemini API is unavailable in the current region."""


@dataclass(frozen=True)
class GeminiModelInfo:
    name: str
    model_id: str
    display_name: str
    tier: str
    tier_reason: str
    supported_actions: tuple[str, ...]


@dataclass(frozen=True)
class GeminiTextResult:
    provider: str
    model: str
    text: str
    synthetic: bool
    prompt_token_count: int | None = None
    output_token_count: int | None = None


@dataclass(frozen=True)
class GeminiFunctionCallResult:
    provider: str
    model: str
    function_name: str | None
    arguments: dict
    text: str
    prompt_token_count: int | None = None
    output_token_count: int | None = None
    tool_calls: tuple[dict, ...] = field(default_factory=tuple)


def normalize_model_id(name: str) -> str:
    value = (name or "").strip()
    if value.startswith("models/"):
        value = value.split("/", 1)[1]
    return value


def classify_model_tier(name: str) -> tuple[str, str]:
    """Return (tier, reason). tier is free_tier, paid_only, or unknown."""
    model_id = normalize_model_id(name)
    for prefix in _PAID_ONLY_PREFIXES:
        if model_id == prefix or model_id.startswith(prefix + "-"):
            return (
                "paid_only",
                "Documented as a paid-tier Gemini API model. FinTrack will not call it.",
            )
    for prefix in _FREE_TIER_PREFIXES:
        if model_id == prefix or model_id.startswith(prefix + "-"):
            return (
                "free_tier",
                "Documented as available on the Gemini API free tier. "
                "Free-tier prompts may be used by Google to improve its products.",
            )
    return (
        "unknown",
        "No free-tier eligibility is recorded for this model. FinTrack will not call it.",
    )


def redact_secrets(text: str, *secrets: str) -> str:
    redacted = text or ""
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return _KEY_QUERY.sub(r"\1[REDACTED]", redacted)


class GeminiService:
    """Small wrapper around google-genai for synthetic text generation."""

    provider_name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        client=None,
        max_output_tokens: int = 256,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self.model = normalize_model_id(model) or "gemini-4-hydrogen"
        self.max_output_tokens = max_output_tokens
        self._client = client

    def __repr__(self) -> str:
        return (
            f"GeminiService(provider={self.provider_name!r}, model={self.model!r}, "
            f"configured={self.configured})"
        )

    @classmethod
    def from_settings(cls, settings_obj=None) -> "GeminiService":
        current = settings_obj if settings_obj is not None else settings
        return cls(
            api_key=current.GEMINI_API_KEY.get_secret_value(),
            model=current.GEMINI_MODEL,
            max_output_tokens=current.GEMINI_MAX_OUTPUT_TOKENS,
        )

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def list_models(self) -> list[GeminiModelInfo]:
        client = self._require_client()
        try:
            models = client.models.list()
        except Exception as exc:
            raise self._request_error(exc) from None

        listed: list[GeminiModelInfo] = []
        for model in models:
            name = str(getattr(model, "name", "") or "")
            tier, reason = classify_model_tier(name)
            actions = tuple(str(action) for action in (getattr(model, "supported_actions", None) or []))
            listed.append(
                GeminiModelInfo(
                    name=name,
                    model_id=normalize_model_id(name),
                    display_name=str(getattr(model, "display_name", "") or ""),
                    tier=tier,
                    tier_reason=reason,
                    supported_actions=actions,
                )
            )
        return listed

    def generate_text(
        self,
        prompt: str,
        *,
        synthetic: bool,
        contains_personal_financial_data: bool = False,
    ) -> GeminiTextResult:
        """Generate text. Personal financial data is always refused."""
        if contains_personal_financial_data or not synthetic:
            raise GeminiPrivacyError(
                "Refusing Gemini request. Only synthetic prompts are allowed, and "
                "personal financial data must not be sent to the unpaid Gemini API."
            )
        if self._api_key and self._api_key in prompt:
            raise GeminiPrivacyError("Refusing Gemini request because the prompt contains the API key.")
        cleaned = (prompt or "").strip()
        if not cleaned:
            raise ValueError("Prompt is empty.")

        self._require_free_tier_model()
        client = self._require_client()
        try:
            response = client.models.generate_content(
                model=self.model,
                contents=cleaned,
                config=self._generation_config(),
            )
        except Exception as exc:
            raise self._request_error(exc) from None

        with _STATE_LOCK:
            _RUNTIME_STATE["last_connected_ok"] = True
            _RUNTIME_STATE["unavailable_reason"] = None

        text = str(getattr(response, "text", "") or "").strip()
        if not text:
            raise GeminiRequestError("Gemini returned no text.")
        usage = getattr(response, "usage_metadata", None)
        return GeminiTextResult(
            provider=self.provider_name,
            model=self.model,
            text=text,
            synthetic=True,
            prompt_token_count=_usage_count(usage, "prompt_token_count"),
            output_token_count=_usage_count(usage, "candidates_token_count"),
        )

    def check_connection(self) -> GeminiTextResult:
        """Send one synthetic sentence. This does not include financial data."""
        reset_runtime_state()
        return self.generate_text(SYNTHETIC_CONNECTION_PROMPT, synthetic=True)

    def select_tool_call(
        self,
        *,
        sanitized_prompt: str,
        system_instruction: str,
        declarations: list[dict],
        contains_personal_financial_data: bool = False,
    ) -> GeminiFunctionCallResult:
        """Interpret a privacy-filtered command and return structured function call(s).

        Never receives raw financial records, account numbers, balances, or tool results.
        """
        if contains_personal_financial_data:
            raise GeminiPrivacyError(
                "Refusing Gemini request containing unredacted personal or financial data."
            )
        if self._api_key and self._api_key in sanitized_prompt:
            raise GeminiPrivacyError("Refusing Gemini request because the prompt contains the API key.")
        cleaned = (sanitized_prompt or "").strip()
        if not cleaned:
            raise ValueError("Prompt is empty.")

        with _STATE_LOCK:
            if _RUNTIME_STATE["region_blocked"]:
                raise GeminiRegionError(
                    str(
                        _RUNTIME_STATE["unavailable_reason"]
                        or "Gemini API is unavailable in this server region."
                    )
                )

        self._require_free_tier_model()
        client = self._require_client()

        from google.genai import types

        fn_decls = [
            types.FunctionDeclaration(
                name=d["name"],
                description=d["description"],
                parameters=d["parameters"],
            )
            for d in declarations
        ]
        config = types.GenerateContentConfig(
            temperature=0,
            max_output_tokens=max(self.max_output_tokens, 512),
            system_instruction=system_instruction,
            tools=[types.Tool(function_declarations=fn_decls)],
            tool_config=types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode=types.FunctionCallingConfigMode.AUTO
                )
            ),
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.LOW,
            ),
        )

        try:
            response = client.models.generate_content(
                model=self.model,
                contents=cleaned,
                config=config,
            )
        except Exception as exc:
            raise self._request_error(exc) from None

        with _STATE_LOCK:
            _RUNTIME_STATE["last_connected_ok"] = True
            _RUNTIME_STATE["unavailable_reason"] = None

        usage = getattr(response, "usage_metadata", None)
        fn_calls = getattr(response, "function_calls", None) or []
        parsed_calls: list[dict] = []
        for fc in fn_calls:
            name = str(getattr(fc, "name", "") or "").strip()
            raw_args = getattr(fc, "args", None) or {}
            if name:
                parsed_calls.append(
                    {"name": name, "arguments": dict(raw_args) if isinstance(raw_args, dict) else {}}
                )

        chosen_name: str | None = parsed_calls[0]["name"] if parsed_calls else None
        chosen_args: dict = parsed_calls[0]["arguments"] if parsed_calls else {}

        text = ""
        if not parsed_calls:
            text = str(getattr(response, "text", "") or "").strip()

        return GeminiFunctionCallResult(
            provider=self.provider_name,
            model=self.model,
            function_name=chosen_name,
            arguments=chosen_args,
            text=text,
            prompt_token_count=_usage_count(usage, "prompt_token_count"),
            output_token_count=_usage_count(usage, "candidates_token_count"),
            tool_calls=tuple(parsed_calls),
        )

    def _require_free_tier_model(self) -> None:
        tier, reason = classify_model_tier(self.model)
        if tier != "free_tier":
            raise GeminiTierError(
                f"Model {self.model!r} is {tier} and will not be called. {reason}"
            )

    def _require_client(self):
        if not self.configured:
            raise GeminiNotConfigured(
                "GEMINI_API_KEY is not configured. Add it to the backend environment only."
            )
        if self._client is None:
            from google import genai

            # API-key mode only. Do not enable Vertex or enterprise billing.
            self._client = genai.Client(api_key=self._api_key)
        return self._client

    def _generation_config(self):
        from google.genai import types

        return types.GenerateContentConfig(
            temperature=0,
            max_output_tokens=self.max_output_tokens,
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.LOW,
            ),
        )

    def _request_error(self, exc: Exception) -> GeminiRequestError:
        message = redact_secrets(str(exc), self._api_key)
        lowered = message.lower()
        if "429" in lowered or "resource_exhausted" in lowered or "quota" in lowered or "rate limit" in lowered:
            err_msg = "Gemini free-tier quota is temporarily exhausted."
            with _STATE_LOCK:
                _RUNTIME_STATE["last_connected_ok"] = False
                _RUNTIME_STATE["unavailable_reason"] = err_msg
            return GeminiQuotaError(err_msg)
        if (
            "location is not supported" in lowered
            or "user location" in lowered
            or "not available in your country" in lowered
            or "country is not supported" in lowered
            or ("failed_precondition" in lowered and ("location" in lowered or "country" in lowered or "region" in lowered))
        ):
            err_msg = "Gemini API is unavailable in this server region."
            with _STATE_LOCK:
                _RUNTIME_STATE["region_blocked"] = True
                _RUNTIME_STATE["last_connected_ok"] = False
                _RUNTIME_STATE["unavailable_reason"] = err_msg
            return GeminiRegionError(err_msg)
        with _STATE_LOCK:
            _RUNTIME_STATE["last_connected_ok"] = False
            _RUNTIME_STATE["unavailable_reason"] = message or "Gemini request failed."
        return GeminiRequestError(message or "Gemini request failed.")


def _usage_count(usage, field_name: str) -> int | None:
    if usage is None:
        return None
    value = getattr(usage, field_name, None)
    if value is None and isinstance(usage, dict):
        value = usage.get(field_name)
    if value is None:
        return None
    return int(value)
