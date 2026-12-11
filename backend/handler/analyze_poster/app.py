"""
H-DCN Poster Analysis Lambda Handler

Accepts a poster image (base64 or S3 key) and calls the OpenRouter API
(OpenAI-compatible chat completions) to extract event metadata:
name, start_date, end_date, location, info.

NO authentication required — public endpoint for event creation workflow.

The OpenRouter API key is supplied PER ENVIRONMENT as the Lambda environment
variable ``OPENROUTER_API_KEY`` (a ``NoEcho`` CloudFormation parameter wired in
``backend/template.yaml``; the real value comes from the GitHub Actions secret
and is never committed). It is read fail-fast (no default) so a missing key
fails loudly instead of silently degrading — mirroring the myAdmin deployment
model.

The model is configurable via ``OPENROUTER_MODEL`` but enforced fail-closed
against a free-model allow-list (:data:`FREE_MODEL_ALLOW_LIST`), so a costly
model can never be selected by accident.
"""

import base64
import json
import os
from typing import Any, TypedDict

import boto3
import requests

# Import shared utilities (CORS helpers only — no auth for this endpoint)
try:
    from shared.auth_utils import (
        cors_headers,
        handle_options_request,
        create_error_response,
        create_success_response,
    )
except ImportError:
    from shared.maintenance_fallback import create_smart_fallback_handler
    lambda_handler = create_smart_fallback_handler("analyze_poster")
    import sys
    sys.exit(0)


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

class AnalysisResult(TypedDict):
    name: str
    start_date: str
    end_date: str
    location: str
    info: str


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

OPENROUTER_MODEL_URL: str = "https://openrouter.ai/api/v1/chat/completions"

# Free-model allow-list (fail-closed cost guard, mirrors myAdmin's `ai_improve`
# adapter). Only zero-price OpenRouter ids are permitted; any other model is
# REFUSED before a network call, so a costly model can never be selected by
# accident. This is an ALLOW-list (not a deny-list) precisely so it fails CLOSED —
# a new costly id nobody listed would slip through a deny-list.
FREE_MODEL_ALLOW_LIST: frozenset[str] = frozenset(
    {
        # OpenRouter free router — picks a free model automatically.
        "openrouter/free",
        # Add explicit zero-price (`:free`) ids here ONLY when verified present on
        # OpenRouter (/api/v1/models). The set only ever holds free-tier ids.
    }
)

#: The model used when OPENROUTER_MODEL is unset — the free router (zero price).
DEFAULT_OPENROUTER_MODEL: str = "openrouter/free"

#: Config env var naming the model (config-selects-strategy): the model is config,
#: never hardcoded at the call site.
MODEL_ENV_VAR: str = "OPENROUTER_MODEL"

# The env var carrying the OpenRouter API key. Read fail-fast, NO default — a
# missing/blank key must fail loudly (no dangerous fallback).
API_KEY_ENV_VAR: str = "OPENROUTER_API_KEY"

DATA_BUCKET: str = os.environ.get('DATA_BUCKET', 'h-dcn-data-506221081911')

# Module-level cache for the API key (persists across warm starts)
_cached_api_key: str | None = None


s3_client = boto3.client('s3')


# ---------------------------------------------------------------------------
# Config helpers (fail-fast, no dangerous fallback)
# ---------------------------------------------------------------------------

def _get_openrouter_api_key() -> str:
    """Return the OpenRouter API key from the environment (cached for warm starts).

    The value is supplied per environment via the ``OpenRouterApiKey``
    CloudFormation parameter (wired from the GitHub Actions secret) as the
    ``OPENROUTER_API_KEY`` Lambda env var. No default is substituted — a
    missing/blank key raises :class:`RuntimeError` so it fails loudly rather
    than silently degrading.
    """
    global _cached_api_key
    if _cached_api_key is not None:
        return _cached_api_key

    value = os.environ.get(API_KEY_ENV_VAR)
    if value is None or value.strip() == "":
        raise RuntimeError(
            f"Required config env var '{API_KEY_ENV_VAR}' is missing or blank. "
            "There is no default fallback: the OpenRouter API key must be "
            "supplied per environment (CloudFormation 'OpenRouterApiKey' "
            "parameter — wired from the GitHub Actions secret)."
        )
    _cached_api_key = value.strip()
    return _cached_api_key


def _resolve_model() -> str:
    """Resolve the configured OpenRouter model, enforcing the free-model allow-list.

    The model is config (``OPENROUTER_MODEL``), defaulting to the free router
    (:data:`DEFAULT_OPENROUTER_MODEL`). A model not on
    :data:`FREE_MODEL_ALLOW_LIST` raises :class:`RuntimeError` — fail-closed,
    BEFORE any network call — so a costly model can never be selected by accident.
    """
    model = (os.environ.get(MODEL_ENV_VAR) or DEFAULT_OPENROUTER_MODEL).strip()
    if model not in FREE_MODEL_ALLOW_LIST:
        raise RuntimeError(
            f"Model '{model}' is not on the free-model allow-list and is REFUSED "
            f"(fail-closed cost guard). Allowed: {sorted(FREE_MODEL_ALLOW_LIST)}. "
            f"Set {MODEL_ENV_VAR} to a free-tier id to enable poster analysis."
        )
    return model


# ---------------------------------------------------------------------------
# Image retrieval
# ---------------------------------------------------------------------------

def _get_image_from_s3(s3_key: str) -> tuple[str, str]:
    """
    Download image from S3 and return (base64_data, mime_type).

    Raises ValueError if the S3 object cannot be retrieved.
    """
    try:
        response = s3_client.get_object(Bucket=DATA_BUCKET, Key=s3_key)
        image_bytes: bytes = response['Body'].read()
        content_type: str = response.get('ContentType', 'image/jpeg')
        base64_data: str = base64.b64encode(image_bytes).decode('utf-8')
        return base64_data, content_type
    except Exception as e:
        raise ValueError(f"Failed to retrieve image from S3: {str(e)}")


# ---------------------------------------------------------------------------
# OpenRouter API
# ---------------------------------------------------------------------------

ANALYSIS_PROMPT: str = """Analyze this event poster image and extract the following information.
Return ONLY a valid JSON object with these fields:
- "name": the event name/title
- "start_date": start date in YYYY-MM-DD format (if visible)
- "end_date": end date in YYYY-MM-DD format (if visible, same as start_date if single day event)
- "location": the event location/venue
- "info": a comprehensive summary of ALL information found on the poster (description, organizer, price, schedule, activities, dress code, contact info, sponsors, special notes — include everything visible)

If a field cannot be determined from the poster, use an empty string "".
Do NOT include any markdown formatting, code fences, or extra text — only the JSON object.
"""


def _call_openrouter_api(base64_image: str, mime_type: str) -> AnalysisResult:
    """
    Call OpenRouter chat completions API with the poster image and return
    structured analysis.

    Order matters for the cost guard: the model is validated (fail-closed) BEFORE
    the key is read and the request is sent.

    Raises RuntimeError on API failure or a disallowed/costly model.
    """
    # 1. Fail-closed model check FIRST — a disallowed/costly model is refused
    #    before the secret is read or any network call is made.
    model: str = _resolve_model()

    # 2. Only now read the secret (fail-fast).
    api_key: str = _get_openrouter_api_key()

    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": ANALYSIS_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{mime_type};base64,{base64_image}"
                        },
                    },
                ],
            }
        ],
        "temperature": 0.2,
    }

    headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://h-dcn.nl",
        "X-Title": "H-DCN Poster Analysis",
    }

    try:
        response = requests.post(
            OPENROUTER_MODEL_URL,
            json=payload,
            headers=headers,
            timeout=30,
        )
    except requests.RequestException as e:
        raise RuntimeError(f"Failed to connect to OpenRouter API: {str(e)}")

    if response.status_code != 200:
        raise RuntimeError(
            f"OpenRouter API returned status {response.status_code}: "
            f"{response.text[:500]}"
        )

    # Parse OpenRouter response
    try:
        openrouter_data: dict[str, Any] = response.json()
        text_content: str = (
            openrouter_data["choices"][0]["message"]["content"]
        )
    except (KeyError, IndexError, json.JSONDecodeError) as e:
        raise RuntimeError(f"Unexpected OpenRouter response format: {str(e)}")

    # Parse the JSON from OpenRouter's text response
    try:
        # Strip any markdown code fences if present
        cleaned: str = text_content.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
            cleaned = cleaned.strip()

        result: dict[str, str] = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"OpenRouter returned invalid JSON: {str(e)}. Raw: {text_content[:200]}"
        )

    # Normalize to expected fields
    return AnalysisResult(
        name=result.get("name", ""),
        start_date=result.get("start_date", ""),
        end_date=result.get("end_date", ""),
        location=result.get("location", ""),
        info=result.get("info", ""),
    )


# ---------------------------------------------------------------------------
# Lambda Handler
# ---------------------------------------------------------------------------

def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """
    Analyze a poster image and extract event metadata.

    POST /analyze-poster

    Body (JSON):
        - image_data: base64-encoded image string
        - mime_type: MIME type of the image (default: image/jpeg)
        - s3_key: S3 object key (alternative to image_data)

    Returns:
        JSON with name, start_date, end_date, location, info
    """
    try:
        # Handle CORS preflight
        if event.get('httpMethod') == 'OPTIONS':
            return handle_options_request()

        # Parse request body
        body_str: str | None = event.get('body')
        if not body_str:
            return create_error_response(400, 'Request body is required')

        try:
            body: dict[str, Any] = json.loads(body_str)
        except json.JSONDecodeError:
            return create_error_response(400, 'Invalid JSON in request body')

        # Get image data — either from base64 or S3 key
        image_data: str | None = body.get('image_data')
        s3_key: str | None = body.get('s3_key')
        mime_type: str = body.get('mime_type', 'image/jpeg')

        if not image_data and not s3_key:
            return create_error_response(
                400, 'Either image_data (base64) or s3_key is required'
            )

        if s3_key:
            try:
                image_data, mime_type = _get_image_from_s3(s3_key)
            except ValueError as e:
                return create_error_response(400, str(e))

        # Validate base64 data is not empty
        if not image_data:
            return create_error_response(400, 'Image data is empty')

        # Call OpenRouter API for analysis
        try:
            result: AnalysisResult = _call_openrouter_api(image_data, mime_type)
        except RuntimeError as e:
            return create_error_response(502, f'Poster analysis failed: {str(e)}')

        return create_success_response(result)

    except Exception as e:
        print(f"Error in analyze_poster handler: {str(e)}")
        return create_error_response(500, f'Internal server error: {str(e)}')
