"""List models available to this API key and send one synthetic ping.

Prints model names, free-tier classification, and the synthetic reply.
Never prints the API key or the .env file.

Run from the backend directory:
    python scripts/test_gemini_connection.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
os.chdir(BACKEND_ROOT)
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.gemini_service import (  # noqa: E402
    GeminiService,
    GeminiServiceError,
    classify_model_tier,
)


def main() -> int:
    service = GeminiService.from_settings()
    tier, reason = classify_model_tier(service.model)
    print(f"configured={str(service.configured).lower()}")
    print(f"model={service.model}")
    print(f"configured_model_tier={tier}")
    print(f"configured_model_reason={reason}")
    if not service.configured:
        print("GEMINI_API_KEY is not set in the backend environment. No request was sent.")
        return 2

    try:
        models = service.list_models()
    except GeminiServiceError as exc:
        print(f"model_list=failed error={exc}")
        print("No generation request was sent.")
        return 1

    print(f"model_count={len(models)}")
    available_ids = set()
    for model in models:
        available_ids.add(model.model_id)
        actions = ",".join(model.supported_actions) or "-"
        print(
            f"available model_id={model.model_id} tier={model.tier} "
            f"display_name={model.display_name or '-'} actions={actions}"
        )

    if service.model not in available_ids:
        print("configured model is not in the model list for this API key. No generation request was sent.")
        return 1
    if tier != "free_tier":
        print("configured model is not an allowed free-tier model. No generation request was sent.")
        return 1

    try:
        result = service.check_connection()
    except GeminiServiceError as exc:
        print(f"connection=failed error={exc}")
        return 1

    print("connection=ok")
    print(f"reply={result.text}")
    print(f"prompt_token_count={result.prompt_token_count}")
    print(f"output_token_count={result.output_token_count}")
    print("request_type=synthetic")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
