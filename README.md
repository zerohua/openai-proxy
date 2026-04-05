# OpenAI Proxy

FastAPI-based OpenAI-compatible proxy with primary-to-secondary fallback.

## Features

- OpenAI-compatible endpoints:
  - `GET /v1/models`
  - `POST /v1/chat/completions`
  - `POST /v1/responses`
- Supports standard JSON responses and streaming responses
- Reads the latest OpenCode OAuth access token from `auth.json` on each request
- Tries the primary upstream first on every request
- Falls back to the secondary upstream when the primary returns quota or rate-limit style failures
- Applies a cooldown after primary quota exhaustion to avoid repeated failed attempts

## Project files

- `app.py` - FastAPI application
- `requirements.txt` - Python dependencies
- `Dockerfile` - Container image definition
- `docker-compose.yml` - Local Docker deployment example
- `.env.example` - Environment variable template

## Environment variables

Do not commit your real `.env` file. Copy the template and fill in your actual values locally.

```powershell
Copy-Item .env.example .env
```

Required settings:

- `PRIMARY_BASE_URL` - Base URL for the primary upstream
- `PRIMARY_AUTH_JSON_PATH` - Path to the OpenCode auth file used by the primary upstream
- `PRIMARY_AUTH_PROVIDER` - Provider key inside the auth file, default `openai`
- `SECONDARY_BASE_URL` - Base URL for the secondary upstream
- `SECONDARY_API_KEY` - API key for the secondary upstream

Optional settings:

- `PRIMARY_TOKEN` - Fallback bearer token if no auth file is mounted
- `REQUEST_TIMEOUT` - Request timeout in seconds
- `PRIMARY_COOLDOWN_SECONDS` - Cooldown applied after primary quota exhaustion when `PRIMARY_CHECK_EVERY_REQUEST=false`
- `PRIMARY_CHECK_EVERY_REQUEST` - When `true`, always try OAuth first before falling back to the API key
- `LOG_LEVEL` - Application log level, default `INFO`

## Direct deployment

### 1. Install dependencies

Using `uv`:

```powershell
uv venv
uv pip install -r requirements.txt
```

Or using standard Python tooling:

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Start the server

```powershell
uv run uvicorn app:app --host 127.0.0.1 --port 8080
```

If you deploy behind a reverse proxy or want LAN access, change the host to `0.0.0.0`.

### 3. Health check

```powershell
Invoke-RestMethod http://127.0.0.1:8080/healthz
```

## Docker deployment

### 1. Prepare environment files

```powershell
Copy-Item .env.example .env
```

If you want the container to read an OpenCode OAuth token file, place that file on the host and set:

- `PRIMARY_AUTH_SOURCE_PATH` in your shell or compose environment to the host-side auth file path
- `PRIMARY_AUTH_JSON_PATH` in `.env` to the in-container path, for example `/auth/opencode-auth.json`

If you do not mount an auth file, set `PRIMARY_TOKEN` in `.env` instead.

### 2. Build and run with Docker Compose

```powershell
docker compose up --build -d
```

### 3. Verify the container

```powershell
Invoke-RestMethod http://127.0.0.1:8080/healthz
docker compose logs --tail=100
```

### 4. Build and run with plain Docker

```powershell
docker build -t openai-proxy .
docker run --rm -p 8080:8080 --env-file .env openai-proxy
```

If you need the OAuth auth file inside the container, also mount it explicitly:

```powershell
docker run --rm -p 8080:8080 --env-file .env -v C:\path\to\auth.json:/auth/opencode-auth.json:ro openai-proxy
```

## OpenCode example

Use an OpenAI-compatible provider that points to the proxy:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "my-openai": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "My OpenAI Proxy",
      "options": {
        "baseURL": "http://127.0.0.1:8080/v1"
      },
      "models": {
        "gpt-5": {},
        "gpt-4.1": {}
      }
    }
  },
  "model": "my-openai/gpt-5"
}
```

## Notes

- The proxy reads `.env` automatically when started directly with Uvicorn.
- The proxy reads and updates the latest OpenCode-managed OAuth token at `PRIMARY_AUTH_JSON_PATH` when a refresh token is available.
- Fallback only happens before a streaming response begins. Once a stream starts, the proxy does not switch upstreams mid-stream.
- For production exposure, place the app behind a reverse proxy and restrict access as needed.
