"""Offline tests for the Gemini service. These tests do not call the network."""

from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.services.gemini_service import (
    GeminiNotConfigured,
    GeminiPrivacyError,
    GeminiRequestError,
    GeminiService,
    GeminiTierError,
    classify_model_tier,
    redact_secrets,
)


class _ExplodingModels:
    def __init__(self):
        self.calls = 0

    def generate_content(self, **kwargs):
        self.calls += 1
        raise AssertionError("generate_content should not have been called")

    def list(self, **kwargs):
        self.calls += 1
        raise AssertionError("models.list should not have been called")


def test_settings_default_to_free_tier_model_and_hide_the_key():
    assert Settings.model_fields["GEMINI_MODEL"].default == "gemini-4-hydrogen"
    assert Settings.model_fields["GEMINI_MAX_OUTPUT_TOKENS"].default == 256
    rendered = repr(SecretStr("test-key-value"))
    assert "test-key-value" not in rendered


def test_classify_known_free_and_paid_models():
    assert classify_model_tier("models/gemini-4-hydrogen")[0] == "free_tier"
    assert classify_model_tier("gemini-3.5-flash-lite")[0] == "free_tier"
    assert classify_model_tier("gemini-4-neon")[0] == "paid_only"
    assert classify_model_tier("gemini-4-carbon-preview")[0] == "paid_only"
    assert classify_model_tier("gemini-unknown-model")[0] == "unknown"


def test_redact_secrets_removes_key_and_query_parameter():
    redacted = redact_secrets(
        "failed for key=AIzaRealSecret&model=gemini-4-hydrogen token=AIzaRealSecret",
        "AIzaRealSecret",
    )
    assert "AIzaRealSecret" not in redacted
    assert "key=[REDACTED]" in redacted


def test_service_repr_does_not_include_the_api_key():
    service = GeminiService(api_key="super-secret-key", model="gemini-4-hydrogen")
    assert "super-secret-key" not in repr(service)
    assert service.configured is True


def test_missing_key_does_not_call_the_client():
    models = _ExplodingModels()
    service = GeminiService(api_key="", model="gemini-4-hydrogen", client=SimpleNamespace(models=models))
    with pytest.raises(GeminiNotConfigured):
        service.check_connection()
    assert models.calls == 0


def test_personal_and_non_synthetic_prompts_are_refused_before_any_call():
    models = _ExplodingModels()
    service = GeminiService(
        api_key="super-secret-key",
        model="gemini-4-hydrogen",
        client=SimpleNamespace(models=models),
    )
    with pytest.raises(GeminiPrivacyError):
        service.generate_text("hello", synthetic=False)
    with pytest.raises(GeminiPrivacyError):
        service.generate_text("hello", synthetic=True, contains_personal_financial_data=True)
    with pytest.raises(GeminiPrivacyError):
        service.generate_text("the key is super-secret-key", synthetic=True)
    assert models.calls == 0


@pytest.mark.parametrize("model", ["gemini-4-neon", "gemini-4-carbon", "some-other-model"])
def test_paid_and_unknown_models_are_not_called(model):
    models = _ExplodingModels()
    service = GeminiService(api_key="super-secret-key", model=model, client=SimpleNamespace(models=models))
    with pytest.raises(GeminiTierError):
        service.generate_text("Synthetic ping.", synthetic=True)
    assert models.calls == 0


def test_generate_text_uses_configured_free_model_and_returns_usage():
    captured = {}

    class Models:
        def generate_content(self, *, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            captured["max_output_tokens"] = config.max_output_tokens
            return SimpleNamespace(
                text="PONG",
                usage_metadata=SimpleNamespace(prompt_token_count=11, candidates_token_count=2),
            )

    service = GeminiService(
        api_key="super-secret-key",
        model="models/gemini-4-hydrogen",
        client=SimpleNamespace(models=Models()),
        max_output_tokens=64,
    )
    result = service.check_connection()
    assert captured["model"] == "gemini-4-hydrogen"
    assert "no personal or financial information" in captured["contents"]
    assert captured["max_output_tokens"] == 64
    assert result.text == "PONG"
    assert result.synthetic is True
    assert result.prompt_token_count == 11
    assert result.output_token_count == 2
    assert result.provider == "gemini"


def test_api_errors_are_redacted():
    class Models:
        def generate_content(self, **kwargs):
            raise RuntimeError("GET https://example.test?key=super-secret-key failed")

    service = GeminiService(
        api_key="super-secret-key",
        model="gemini-4-hydrogen",
        client=SimpleNamespace(models=Models()),
    )
    with pytest.raises(GeminiRequestError) as caught:
        service.generate_text("Synthetic ping.", synthetic=True)
    assert "super-secret-key" not in str(caught.value)


def test_list_models_classifies_free_and_paid_entries():
    class Models:
        def list(self, **kwargs):
            return [
                SimpleNamespace(
                    name="models/gemini-4-hydrogen",
                    display_name="Gemini 4 Hydrogen",
                    supported_actions=["generateContent"],
                ),
                SimpleNamespace(
                    name="models/gemini-4-neon",
                    display_name="Gemini 4 Neon",
                    supported_actions=["generateContent"],
                ),
            ]

    service = GeminiService(
        api_key="super-secret-key",
        model="gemini-4-hydrogen",
        client=SimpleNamespace(models=Models()),
    )
    listed = service.list_models()
    assert [item.tier for item in listed] == ["free_tier", "paid_only"]
    assert listed[0].model_id == "gemini-4-hydrogen"


def test_from_settings_reads_secret_without_embedding_it_in_repr():
    configured = Settings(
        GEMINI_API_KEY=SecretStr("settings-secret"),
        GEMINI_MODEL="gemini-3.5-flash-lite",
        GEMINI_MAX_OUTPUT_TOKENS=32,
    )
    service = GeminiService.from_settings(configured)
    assert service.model == "gemini-3.5-flash-lite"
    assert service.max_output_tokens == 32
    assert service.configured is True
    assert "settings-secret" not in repr(service)
