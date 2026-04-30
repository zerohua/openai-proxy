import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from dotenv import load_dotenv


load_dotenv(Path(__file__).with_name(".env"))


app = FastAPI(title="openai-proxy", version="0.1.0")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logger = logging.getLogger("openai-proxy")
logger.setLevel(LOG_LEVEL)

if not logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    logger.addHandler(handler)

logger.propagate = False

PRIMARY_BASE_URL = os.getenv("PRIMARY_BASE_URL", "https://api.openai.com/v1").rstrip(
    "/"
)
SECONDARY_BASE_URL = os.getenv(
    "SECONDARY_BASE_URL", "https://api.openai.com/v1"
).rstrip("/")
PRIMARY_CODEX_ENDPOINT = os.getenv(
    "PRIMARY_CODEX_ENDPOINT", "https://chatgpt.com/backend-api/codex/responses"
)
OPENAI_OAUTH_ISSUER = os.getenv("OPENAI_OAUTH_ISSUER", "https://auth.openai.com")
OPENAI_OAUTH_CLIENT_ID = os.getenv(
    "OPENAI_OAUTH_CLIENT_ID", "app_EMoamEEZ73f0CkXaXp7hrann"
)

PRIMARY_AUTH_JSON_PATH = os.getenv("PRIMARY_AUTH_JSON_PATH", "")
PRIMARY_AUTH_PROVIDER = os.getenv("PRIMARY_AUTH_PROVIDER", "openai")
PRIMARY_TOKEN = os.getenv("PRIMARY_TOKEN", "")
SECONDARY_API_KEY = os.getenv("SECONDARY_API_KEY", "")

REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "120"))
PRIMARY_COOLDOWN_SECONDS = int(os.getenv("PRIMARY_COOLDOWN_SECONDS", "900"))
PRIMARY_CHECK_EVERY_REQUEST = (
    os.getenv("PRIMARY_CHECK_EVERY_REQUEST", "true").lower() == "true"
)
CODEX_OAUTH_MODELS = {
    "gpt-5-codex",
    "gpt-5.1-codex",
    "gpt-5.1-codex-max",
    "gpt-5.1-codex-mini",
    "gpt-5.2",
    "gpt-5.2-codex",
    "gpt-5.3-codex",
    "gpt-5.4",
    "gpt-5.4-fast",
    "gpt-5.4-mini",
    "gpt-5.4-mini-fast",
    "gpt-5.5",
    "gpt-5.5-fast",
}

_primary_cooldown_until = 0.0


def load_primary_token(include_provider_auth: bool = True) -> str:
    path = PRIMARY_AUTH_JSON_PATH.strip()
    if path:
        try:
            auth_data = json.loads(Path(path).read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            auth_data = None

        if isinstance(auth_data, dict):
            provider_data = auth_data.get(PRIMARY_AUTH_PROVIDER)
            if include_provider_auth and isinstance(provider_data, dict):
                token = provider_data.get("access")
                if isinstance(token, str) and token:
                    return token

            tokens = auth_data.get("tokens")
            if isinstance(tokens, dict):
                token = tokens.get("access_token")
                if isinstance(token, str) and token:
                    return token

    return PRIMARY_TOKEN


def get_primary_token_source(include_provider_auth: bool = True) -> str:
    path = PRIMARY_AUTH_JSON_PATH.strip()
    if path:
        try:
            auth_data = json.loads(Path(path).read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            auth_data = None

        if isinstance(auth_data, dict):
            provider_data = auth_data.get(PRIMARY_AUTH_PROVIDER)
            if include_provider_auth and isinstance(provider_data, dict):
                token = provider_data.get("access")
                if isinstance(token, str) and token:
                    return "auth_json"

            tokens = auth_data.get("tokens")
            if isinstance(tokens, dict):
                token = tokens.get("access_token")
                if isinstance(token, str) and token:
                    return "auth_json_tokens"

    return "env" if PRIMARY_TOKEN else "none"


def load_primary_auth() -> Dict[str, Any]:
    path = PRIMARY_AUTH_JSON_PATH.strip()
    if not path:
        return {}

    try:
        auth_data = json.loads(Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}

    if not isinstance(auth_data, dict):
        return {}

    provider_data = auth_data.get(PRIMARY_AUTH_PROVIDER)
    return provider_data if isinstance(provider_data, dict) else {}


def save_primary_auth(auth: Dict[str, Any]) -> None:
    path = PRIMARY_AUTH_JSON_PATH.strip()
    if not path:
        return

    file_path = Path(path)
    try:
        auth_data = json.loads(file_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        auth_data = {}

    if not isinstance(auth_data, dict):
        auth_data = {}

    auth_data[PRIMARY_AUTH_PROVIDER] = auth
    try:
        file_path.write_text(json.dumps(auth_data, indent=2) + "\n")
    except OSError:
        pass


def parse_jwt_claims(token: str) -> Optional[Dict[str, Any]]:
    parts = token.split(".")
    if len(parts) != 3:
        return None

    try:
        payload = parts[1]
        padding = "=" * (-len(payload) % 4)
        decoded = json.loads(
            __import__("base64").urlsafe_b64decode(payload + padding).decode("utf-8")
        )
    except Exception:
        return None

    return decoded if isinstance(decoded, dict) else None


def extract_account_id(claims: Dict[str, Any]) -> Optional[str]:
    if isinstance(claims.get("chatgpt_account_id"), str):
        return claims["chatgpt_account_id"]

    auth_claims = claims.get("https://api.openai.com/auth")
    if isinstance(auth_claims, dict) and isinstance(
        auth_claims.get("chatgpt_account_id"), str
    ):
        return auth_claims["chatgpt_account_id"]

    organizations = claims.get("organizations")
    if isinstance(organizations, list) and organizations:
        first = organizations[0]
        if isinstance(first, dict) and isinstance(first.get("id"), str):
            return first["id"]

    return None


async def refresh_primary_oauth(auth: Dict[str, Any]) -> Dict[str, Any]:
    refresh_token = auth.get("refresh")
    if not isinstance(refresh_token, str) or not refresh_token:
        return auth

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        response = await client.post(
            f"{OPENAI_OAUTH_ISSUER}/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": OPENAI_OAUTH_CLIENT_ID,
            },
        )

    response.raise_for_status()
    tokens = response.json()
    if not isinstance(tokens, dict):
        return auth

    access_token = tokens.get("access_token")
    new_refresh = tokens.get("refresh_token", refresh_token)
    expires_in = tokens.get("expires_in", 3600)
    account_id = auth.get("accountId")

    if isinstance(access_token, str) and access_token:
        claims = parse_jwt_claims(access_token)
        extracted = extract_account_id(claims) if claims else None
        updated = {
            **auth,
            "type": "oauth",
            "access": access_token,
            "refresh": new_refresh if isinstance(new_refresh, str) else refresh_token,
            "expires": int(time.time() * 1000 + int(expires_in) * 1000),
        }
        if extracted:
            updated["accountId"] = extracted
        elif isinstance(account_id, str) and account_id:
            updated["accountId"] = account_id
        save_primary_auth(updated)
        return updated

    return auth


def primary_available(token: str) -> bool:
    if not token:
        return False
    if PRIMARY_CHECK_EVERY_REQUEST:
        return True
    return time.time() >= _primary_cooldown_until


def trigger_primary_cooldown() -> None:
    global _primary_cooldown_until
    _primary_cooldown_until = time.time() + PRIMARY_COOLDOWN_SECONDS


def format_log_value(value: Any, max_length: int = 180) -> str:
    if isinstance(value, dict):
        message = value.get("message")
        code = value.get("code")
        if isinstance(message, str) and message:
            text = message if not code else f"{code}: {message}"
        else:
            text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)

    text = " ".join(text.split())
    if len(text) <= max_length:
        return text
    return text[: max_length - 3] + "..."


def log_proxy_event(event: str, **fields: Any) -> None:
    details = " ".join(
        f"{key}={format_log_value(value)}" for key, value in fields.items()
    )
    logger.info("%s %s", event, details)


def fallback_reason_fields(attempts: list[Dict[str, Any]]) -> Dict[str, Any]:
    if not attempts:
        return {"reason": "primary_unavailable"}

    latest = attempts[-1]
    reason = "primary_failed"
    status_code = latest.get("status_code")
    error = latest.get("error")

    if status_code == 401:
        reason = "primary_401"
    elif status_code == 429:
        reason = "primary_429"
    elif status_code == 403:
        reason = "primary_403"
    elif status_code == 0:
        reason = "primary_request_error"

    fields: Dict[str, Any] = {"reason": reason}
    if isinstance(status_code, int):
        fields["status_code"] = status_code
    if error is not None:
        fields["error"] = error
    return fields


def secondary_route_reason_fields(
    attempts: list[Dict[str, Any]],
    *,
    primary_is_available: bool,
    primary_is_supported: bool,
    primary_token_source: Optional[str] = None,
) -> Dict[str, Any]:
    if attempts:
        return fallback_reason_fields(attempts)

    if not primary_is_available:
        fields: Dict[str, Any] = {"reason": "primary_unavailable"}
    elif not primary_is_supported:
        fields = {"reason": "primary_unsupported_request"}
    else:
        fields = {"reason": "secondary_selected"}

    if primary_token_source:
        fields["primary_token_source"] = primary_token_source
    return fields


def response_error_fields(data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {}

    err = data.get("error")
    if isinstance(err, dict):
        fields: Dict[str, Any] = {}
        code = err.get("code")
        err_type = err.get("type")
        message = err.get("message")

        if code is not None:
            fields["error_code"] = code
        if isinstance(err_type, str) and err_type:
            fields["error_type"] = err_type
        if isinstance(message, str) and message:
            fields["error_message"] = message
        return fields

    if isinstance(err, str) and err:
        return {"error_message": err}

    return {}


def response_metadata_fields(response: httpx.Response) -> Dict[str, Any]:
    fields: Dict[str, Any] = {}
    request_id = response.headers.get("x-request-id") or response.headers.get(
        "openai-request-id"
    )
    processing_ms = response.headers.get("openai-processing-ms")

    if isinstance(request_id, str) and request_id:
        fields["upstream_request_id"] = request_id
    if isinstance(processing_ms, str) and processing_ms:
        fields["upstream_processing_ms"] = processing_ms

    return fields


def summarize_payload(body: Dict[str, Any]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {"keys": sorted(body.keys())}

    instructions = body.get("instructions")
    if instructions is not None:
        summary["instructions_type"] = type(instructions).__name__

    input_value = body.get("input")
    if isinstance(input_value, list):
        summary["input_type"] = "list"
        summary["input_length"] = len(input_value)
        roles: list[str] = []
        if input_value:
            first = input_value[0]
            summary["first_input_type"] = type(first).__name__
            if isinstance(first, dict):
                summary["first_input_keys"] = sorted(first.keys())
                first_item_type = first.get("type")
                if isinstance(first_item_type, str):
                    summary["first_item_type"] = first_item_type
                first_role = first.get("role")
                if isinstance(first_role, str):
                    summary["first_role"] = first_role
                first_content = first.get("content")
                summary["first_content_type"] = type(first_content).__name__
                if isinstance(first_content, list) and first_content:
                    first_content_item = first_content[0]
                    summary["first_content_item_type"] = type(
                        first_content_item
                    ).__name__
                    if isinstance(first_content_item, dict):
                        summary["first_content_item_keys"] = sorted(
                            first_content_item.keys()
                        )
                        content_item_type = first_content_item.get("type")
                        if isinstance(content_item_type, str):
                            summary["first_content_part_type"] = content_item_type
        for item in input_value[:5]:
            if isinstance(item, dict) and isinstance(item.get("role"), str):
                roles.append(item["role"])
        if roles:
            summary["input_roles"] = ",".join(roles)
    elif input_value is not None:
        summary["input_type"] = type(input_value).__name__

    text = body.get("text")
    if isinstance(text, dict):
        summary["text_keys"] = sorted(text.keys())

    tools = body.get("tools")
    if isinstance(tools, list):
        summary["tools_count"] = len(tools)
        if tools:
            first_tool = tools[0]
            summary["first_tool_type"] = type(first_tool).__name__
            if isinstance(first_tool, dict):
                summary["first_tool_keys"] = sorted(first_tool.keys())

    for key in (
        "model",
        "stream",
        "max_output_tokens",
        "tool_choice",
        "parallel_tool_calls",
    ):
        if key in body:
            value = body[key]
            summary[key] = (
                value
                if isinstance(value, (str, int, float, bool))
                else type(value).__name__
            )

    return summary


def extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()

    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    parts.append(text)
                continue

            if not isinstance(item, dict):
                continue

            for key in ("text", "input_text", "content"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    parts.append(value.strip())
                    break

        return "\n\n".join(parts).strip()

    return ""


def normalize_codex_body(body: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(body, dict):
        return body

    normalized = dict(body)
    raw_input = normalized.get("input")
    if not isinstance(raw_input, list):
        return normalized

    instructions_parts: list[str] = []
    filtered_input: list[Any] = []

    for item in raw_input:
        if not isinstance(item, dict):
            filtered_input.append(item)
            continue

        role = item.get("role")
        if role in {"system", "developer"}:
            extracted = extract_text_content(item.get("content"))
            if extracted:
                instructions_parts.append(extracted)
            continue

        filtered_input.append(item)

    if instructions_parts and not normalized.get("instructions"):
        normalized["instructions"] = "\n\n".join(
            part for part in instructions_parts if part
        ).strip()

    normalized["input"] = filtered_input

    normalized["store"] = False

    for key in (
        "max_output_tokens",
        "include",
        "prompt_cache_key",
        "text",
        "reasoning",
    ):
        normalized.pop(key, None)

    normalized["store"] = False

    return normalized


def normalize_secondary_chat_body(path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    if path != "/chat/completions":
        return body

    normalized = dict(body)
    normalized.pop("reasoningSummary", None)
    tools = normalized.get("tools")
    if isinstance(tools, list) and tools:
        normalized.pop("reasoning_effort", None)
    return normalized


def upstream_headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def codex_headers(token: str, account_id: Optional[str]) -> Dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "originator": "opencode",
        "User-Agent": "openai-proxy/0.1.0",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    return headers


def error_payload(message: str, attempts: list[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": "proxy_error",
            "attempts": attempts,
        }
    }


def append_attempt(
    attempts: list[Dict[str, Any]],
    upstream: str,
    status_code: int,
    data: Optional[Dict[str, Any]],
) -> None:
    attempts.append(
        {
            "upstream": upstream,
            "status_code": status_code,
            "error": data.get("error") if isinstance(data, dict) else data,
        }
    )


def should_fallback(status_code: int, data: Optional[Dict[str, Any]]) -> bool:
    if status_code in {401, 429}:
        return True

    if 500 <= status_code <= 599:
        return True

    if not isinstance(data, dict):
        return False

    err = data.get("error")
    if isinstance(err, str):
        message = err.lower()
        if status_code == 403 and "missing scopes" in message:
            return True
        return any(
            phrase in message
            for phrase in (
                "insufficient quota",
                "quota exceeded",
                "credits exhausted",
                "rate limit",
                "usage limit reached",
                "missing scopes",
            )
        )

    if not isinstance(err, dict):
        return False

    code = str(err.get("code", "")).lower()
    err_type = str(err.get("type", "")).lower()
    message = str(err.get("message", "")).lower()

    if code in {"insufficient_quota", "rate_limit_exceeded", "quota_exceeded"}:
        return True

    if err_type in {"insufficient_quota", "rate_limit_exceeded"}:
        return True

    phrases = (
        "insufficient quota",
        "quota exceeded",
        "credits exhausted",
        "rate limit",
        "usage limit reached",
        "missing scopes",
    )

    if status_code == 403 and "missing scopes" in message:
        return True

    return any(phrase in message for phrase in phrases)


async def call_json(
    base_url: str,
    token: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[httpx.Response, Optional[Dict[str, Any]]]:
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        response = await client.request(
            method,
            f"{base_url}{path}",
            headers=upstream_headers(token),
            json=body,
        )

    try:
        data = response.json()
    except Exception:
        data = None

    return response, data


async def call_codex_json(
    token: str,
    account_id: Optional[str],
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[httpx.Response, Optional[Dict[str, Any]]]:
    codex_body = normalize_codex_body(body)
    if isinstance(codex_body, dict):
        log_proxy_event("normalized_codex_payload", **summarize_payload(codex_body))
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        response = await client.post(
            PRIMARY_CODEX_ENDPOINT,
            headers=codex_headers(token, account_id),
            json=codex_body,
        )

    try:
        data = response.json()
    except Exception:
        data = None

    return response, data


async def open_stream(
    base_url: str,
    token: str,
    path: str,
    body: Dict[str, Any],
) -> Tuple[httpx.AsyncClient, httpx.Response, Optional[Dict[str, Any]]]:
    client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
    request = client.build_request(
        "POST",
        f"{base_url}{path}",
        headers=upstream_headers(token),
        json=body,
    )
    response = await client.send(request, stream=True)

    if response.is_success:
        return client, response, None

    raw = await response.aread()
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        data = {"error": {"message": raw.decode("utf-8", errors="replace")}}

    await response.aclose()
    await client.aclose()
    return client, response, data


async def open_codex_stream(
    token: str,
    account_id: Optional[str],
    body: Dict[str, Any],
) -> Tuple[httpx.AsyncClient, httpx.Response, Optional[Dict[str, Any]]]:
    codex_body = normalize_codex_body(body)
    if isinstance(codex_body, dict):
        log_proxy_event("normalized_codex_payload", **summarize_payload(codex_body))
    client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
    request = client.build_request(
        "POST",
        PRIMARY_CODEX_ENDPOINT,
        headers=codex_headers(token, account_id),
        json=codex_body,
    )
    response = await client.send(request, stream=True)

    if response.is_success:
        return client, response, None

    raw = await response.aread()
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        data = {"error": {"message": raw.decode("utf-8", errors="replace")}}

    await response.aclose()
    await client.aclose()
    return client, response, data


def uses_codex_primary(path: str, body: Optional[Dict[str, Any]] = None) -> bool:
    if path != "/responses":
        return False
    if not isinstance(body, dict):
        return False
    model = body.get("model")
    return isinstance(model, str) and model in CODEX_OAUTH_MODELS


def primary_supports_request(
    path: str, body: Optional[Dict[str, Any]] = None, method: str = "POST"
) -> bool:
    if method != "POST":
        return False
    return uses_codex_primary(path, body)


def should_fallback_for_model_mismatch(
    path: str, status_code: int, data: Optional[Dict[str, Any]]
) -> bool:
    if path not in {"/responses", "/chat/completions"}:
        return False

    if status_code not in {400, 404, 422}:
        return False

    if not isinstance(data, dict):
        return False

    err = data.get("error")
    if isinstance(err, str):
        message = err.lower()
        return any(
            phrase in message
            for phrase in (
                "unsupported model",
                "model not found",
                "unknown model",
                "does not support",
                "not supported",
            )
        )

    if not isinstance(err, dict):
        return False

    code = str(err.get("code", "")).lower()
    err_type = str(err.get("type", "")).lower()
    message = str(err.get("message", "")).lower()

    if code in {"model_not_found", "unsupported_model", "invalid_model"}:
        return True

    if err_type in {"model_not_found", "unsupported_model", "invalid_request_error"}:
        return any(
            phrase in message
            for phrase in (
                "unsupported model",
                "model not found",
                "unknown model",
                "does not support",
                "not supported",
            )
        )

    return any(
        phrase in message
        for phrase in (
            "unsupported model",
            "model not found",
            "unknown model",
            "does not support",
            "not supported",
        )
    )


async def get_primary_oauth_state() -> Tuple[str, Optional[str], str]:
    now_ms = int(time.time() * 1000)
    auth = load_primary_auth()
    access_value = auth.get("access")
    token = access_value if isinstance(access_value, str) else ""
    expires = (
        auth.get("expires") if isinstance(auth.get("expires"), (int, float)) else 0
    )
    account_value = auth.get("accountId")
    account_id = account_value if isinstance(account_value, str) else None

    if token and expires and expires <= now_ms:
        try:
            auth = await refresh_primary_oauth(auth)
        except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logger.warning("primary_oauth_refresh_failed error=%s", exc)
            fallback_token = load_primary_token(include_provider_auth=False)
            return (
                fallback_token,
                None,
                get_primary_token_source(include_provider_auth=False),
            )

        refreshed_access = auth.get("access")
        refreshed_account = auth.get("accountId")
        token = refreshed_access if isinstance(refreshed_access, str) else ""
        account_id = (
            refreshed_account if isinstance(refreshed_account, str) else account_id
        )
        expires = (
            auth.get("expires") if isinstance(auth.get("expires"), (int, float)) else 0
        )

        if not token or (expires and expires <= now_ms):
            fallback_token = load_primary_token(include_provider_auth=False)
            return (
                fallback_token,
                None,
                get_primary_token_source(include_provider_auth=False),
            )

    if token and not account_id:
        claims = parse_jwt_claims(token)
        extracted = extract_account_id(claims) if claims else None
        if extracted:
            account_id = extracted

    if token:
        return token, account_id, "auth_json"

    fallback_token = load_primary_token(include_provider_auth=False)
    return fallback_token, None, get_primary_token_source(include_provider_auth=False)


async def json_proxy(
    path: str, method: str, body: Optional[Dict[str, Any]] = None
) -> JSONResponse:
    attempts: list[Dict[str, Any]] = []
    (
        primary_token,
        primary_account_id,
        primary_token_source,
    ) = await get_primary_oauth_state()
    primary_is_available = primary_available(primary_token)
    primary_is_supported = primary_supports_request(path, body, method)

    if not primary_is_available:
        log_proxy_event(
            "primary_unavailable",
            method=method,
            path=path,
            route="secondary_api_key",
            reason="primary_unavailable",
        )
    elif not primary_is_supported:
        log_proxy_event(
            "primary_skipped",
            method=method,
            path=path,
            route="secondary_api_key",
            reason="primary_unsupported_request",
            primary_token_source=primary_token_source,
        )

    if primary_is_available and primary_is_supported:
        try:
            if uses_codex_primary(path, body):
                response, data = await call_codex_json(
                    primary_token, primary_account_id, body
                )
            else:
                response, data = await call_json(
                    PRIMARY_BASE_URL, primary_token, method, path, body
                )
            if response.is_success:
                log_proxy_event(
                    "request_succeeded",
                    method=method,
                    path=path,
                    upstream="primary",
                    route="primary_oauth",
                    status=response.status_code,
                )
                return JSONResponse(data, status_code=response.status_code)

            append_attempt(attempts, "primary", response.status_code, data)
            fallback_for_primary_failure = should_fallback(response.status_code, data)
            fallback_for_model_mismatch = should_fallback_for_model_mismatch(
                path, response.status_code, data
            )
            if fallback_for_primary_failure or fallback_for_model_mismatch:
                log_proxy_event(
                    "fallback_triggered",
                    method=method,
                    path=path,
                    from_upstream="primary",
                    route="secondary_api_key",
                    primary_token_source=primary_token_source,
                    **response_metadata_fields(response),
                    **fallback_reason_fields(attempts),
                )
                if fallback_for_primary_failure:
                    trigger_primary_cooldown()
            else:
                log_proxy_event(
                    "request_failed",
                    method=method,
                    path=path,
                    upstream="primary",
                    route="primary_oauth",
                    primary_token_source=primary_token_source,
                    status=response.status_code,
                    **response_metadata_fields(response),
                    **response_error_fields(data),
                )
                return JSONResponse(
                    data
                    if data is not None
                    else error_payload(response.text, attempts),
                    status_code=response.status_code,
                )
        except httpx.RequestError as exc:
            append_attempt(attempts, "primary", 0, {"error": {"message": str(exc)}})
            log_proxy_event(
                "fallback_triggered",
                method=method,
                path=path,
                from_upstream="primary",
                route="secondary_api_key",
                **fallback_reason_fields(attempts),
            )
            trigger_primary_cooldown()

    if not SECONDARY_API_KEY:
        raise HTTPException(
            status_code=502,
            detail=error_payload("No secondary API key configured", attempts),
        )

    log_proxy_event(
        "using_secondary_api_key",
        method=method,
        path=path,
        route="secondary_api_key",
        **secondary_route_reason_fields(
            attempts,
            primary_is_available=primary_is_available,
            primary_is_supported=primary_is_supported,
            primary_token_source=primary_token_source,
        ),
    )
    secondary_body = (
        normalize_secondary_chat_body(path, body) if isinstance(body, dict) else body
    )

    try:
        response, data = await call_json(
            SECONDARY_BASE_URL, SECONDARY_API_KEY, method, path, secondary_body
        )
        if response.is_success:
            log_proxy_event(
                "request_succeeded",
                method=method,
                path=path,
                upstream="secondary",
                route="secondary_api_key",
                status=response.status_code,
            )
            return JSONResponse(data, status_code=response.status_code)

        append_attempt(attempts, "secondary", response.status_code, data)
        log_proxy_event(
            "request_failed",
            method=method,
            path=path,
            upstream="secondary",
            route="secondary_api_key",
            status=response.status_code,
            **response_error_fields(data),
        )
        return JSONResponse(
            data
            if data is not None
            else error_payload("Both upstreams failed", attempts),
            status_code=response.status_code,
        )
    except httpx.RequestError as exc:
        append_attempt(attempts, "secondary", 0, {"error": {"message": str(exc)}})
        log_proxy_event(
            "request_failed",
            method=method,
            path=path,
            upstream="secondary",
            route="secondary_api_key",
            error="request_error",
        )
        raise HTTPException(
            status_code=502, detail=error_payload("Both upstreams failed", attempts)
        )


def stream_error_response(
    status_code: int, payload: Dict[str, Any]
) -> StreamingResponse:
    body = json.dumps(payload).encode("utf-8")
    return StreamingResponse(
        iter([body]), status_code=status_code, media_type="application/json"
    )


async def stream_iterator(
    client: httpx.AsyncClient, response: httpx.Response
) -> AsyncIterator[bytes]:
    try:
        async for chunk in response.aiter_raw():
            yield chunk
    finally:
        await response.aclose()
        await client.aclose()


async def stream_proxy(path: str, body: Dict[str, Any]) -> StreamingResponse:
    attempts: list[Dict[str, Any]] = []
    (
        primary_token,
        primary_account_id,
        primary_token_source,
    ) = await get_primary_oauth_state()
    primary_is_available = primary_available(primary_token)
    primary_is_supported = primary_supports_request(path, body)

    if not primary_is_available:
        log_proxy_event(
            "primary_unavailable",
            method="POST",
            path=path,
            stream=True,
            route="secondary_api_key",
            reason="primary_unavailable",
        )
    elif not primary_is_supported:
        log_proxy_event(
            "primary_skipped",
            method="POST",
            path=path,
            stream=True,
            route="secondary_api_key",
            reason="primary_unsupported_request",
            primary_token_source=primary_token_source,
        )

    if primary_is_available and primary_is_supported:
        try:
            if uses_codex_primary(path, body):
                client, response, data = await open_codex_stream(
                    primary_token, primary_account_id, body
                )
            else:
                client, response, data = await open_stream(
                    PRIMARY_BASE_URL, primary_token, path, body
                )
            if response.is_success:
                log_proxy_event(
                    "request_succeeded",
                    method="POST",
                    path=path,
                    upstream="primary",
                    route="primary_oauth",
                    status=response.status_code,
                    stream=True,
                )
                return StreamingResponse(
                    stream_iterator(client, response),
                    status_code=response.status_code,
                    media_type=response.headers.get(
                        "content-type", "text/event-stream"
                    ),
                )

            append_attempt(attempts, "primary", response.status_code, data)
            fallback_for_primary_failure = should_fallback(response.status_code, data)
            fallback_for_model_mismatch = should_fallback_for_model_mismatch(
                path, response.status_code, data
            )
            if fallback_for_primary_failure or fallback_for_model_mismatch:
                log_proxy_event(
                    "fallback_triggered",
                    method="POST",
                    path=path,
                    from_upstream="primary",
                    route="secondary_api_key",
                    stream=True,
                    primary_token_source=primary_token_source,
                    **response_metadata_fields(response),
                    **fallback_reason_fields(attempts),
                )
                if fallback_for_primary_failure:
                    trigger_primary_cooldown()
            else:
                log_proxy_event(
                    "request_failed",
                    method="POST",
                    path=path,
                    upstream="primary",
                    route="primary_oauth",
                    status=response.status_code,
                    stream=True,
                    primary_token_source=primary_token_source,
                    **response_metadata_fields(response),
                    **response_error_fields(data),
                )
                return stream_error_response(
                    response.status_code,
                    data
                    if data is not None
                    else error_payload("Primary upstream failed", attempts),
                )
        except httpx.RequestError as exc:
            append_attempt(attempts, "primary", 0, {"error": {"message": str(exc)}})
            log_proxy_event(
                "fallback_triggered",
                method="POST",
                path=path,
                from_upstream="primary",
                route="secondary_api_key",
                stream=True,
                **fallback_reason_fields(attempts),
            )
            trigger_primary_cooldown()

    if not SECONDARY_API_KEY:
        raise HTTPException(
            status_code=502,
            detail=error_payload("No secondary API key configured", attempts),
        )

    log_proxy_event(
        "using_secondary_api_key",
        method="POST",
        path=path,
        route="secondary_api_key",
        stream=True,
        **secondary_route_reason_fields(
            attempts,
            primary_is_available=primary_is_available,
            primary_is_supported=primary_is_supported,
            primary_token_source=primary_token_source,
        ),
    )
    secondary_body = normalize_secondary_chat_body(path, body)

    try:
        client, response, data = await open_stream(
            SECONDARY_BASE_URL, SECONDARY_API_KEY, path, secondary_body
        )
        if response.is_success:
            log_proxy_event(
                "request_succeeded",
                method="POST",
                path=path,
                upstream="secondary",
                route="secondary_api_key",
                status=response.status_code,
                stream=True,
            )
            return StreamingResponse(
                stream_iterator(client, response),
                status_code=response.status_code,
                media_type=response.headers.get("content-type", "text/event-stream"),
            )

        append_attempt(attempts, "secondary", response.status_code, data)
        log_proxy_event(
            "request_failed",
            method="POST",
            path=path,
            upstream="secondary",
            route="secondary_api_key",
            status=response.status_code,
            stream=True,
            **response_error_fields(data),
        )
        return stream_error_response(
            response.status_code,
            data
            if data is not None
            else error_payload("Both upstreams failed", attempts),
        )
    except httpx.RequestError as exc:
        append_attempt(attempts, "secondary", 0, {"error": {"message": str(exc)}})
        log_proxy_event(
            "request_failed",
            method="POST",
            path=path,
            upstream="secondary",
            route="secondary_api_key",
            error="request_error",
            stream=True,
        )
        raise HTTPException(
            status_code=502, detail=error_payload("Both upstreams failed", attempts)
        )


@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    primary_token, _, primary_token_source = await get_primary_oauth_state()
    log_proxy_event(
        "healthz_request",
        route="healthz",
        primary_available=primary_available(primary_token),
        primary_token_source=primary_token_source,
    )
    return {
        "ok": True,
        "primary_available": primary_available(primary_token),
        "primary_token_source": primary_token_source,
        "primary_cooldown_until": _primary_cooldown_until,
        "primary_base_url": PRIMARY_BASE_URL,
        "secondary_base_url": SECONDARY_BASE_URL,
    }


@app.on_event("startup")
async def startup_event() -> None:
    log_proxy_event(
        "proxy_started",
        host="127.0.0.1",
        primary_base_url=PRIMARY_BASE_URL,
        secondary_base_url=SECONDARY_BASE_URL,
        primary_auth_path=PRIMARY_AUTH_JSON_PATH or "unset",
        primary_check_every_request=PRIMARY_CHECK_EVERY_REQUEST,
    )


@app.get("/v1/models")
async def list_models() -> JSONResponse:
    log_proxy_event("models_request", method="GET", path="/v1/models")
    return await json_proxy("/models", "GET")


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    log_proxy_event("incoming_chat_completions_payload", **summarize_payload(body))
    if "max_tokens" in body and "max_completion_tokens" not in body:
        body["max_completion_tokens"] = body.pop("max_tokens")
    if body.get("stream"):
        return await stream_proxy("/chat/completions", body)
    return await json_proxy("/chat/completions", "POST", body)


@app.post("/v1/responses")
async def responses(request: Request):
    body = await request.json()
    log_proxy_event("incoming_responses_payload", **summarize_payload(body))
    if body.get("stream"):
        return await stream_proxy("/responses", body)
    return await json_proxy("/responses", "POST", body)
