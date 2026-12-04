# NEXMEET Server-Side Rate Limiting

NEXMEET implements production-grade, Redis-backed atomic rate limiting across all REST APIs, AI Copilot/MoM/Summary endpoints, Recording downloads, WebSocket connections/messages, and MCP Server endpoints.

## Architecture

- **Shared Redis Storage:** Reuses the existing `REDIS_URL` singleton (`app/utils/redis_client.py`).
- **Atomic Counting:** Uses a Redis Lua script (`INCR` + conditional `PEXPIRE` + `PTTL`) so multiple FastAPI/Uvicorn workers and server instances share exact counters without race conditions.
- **Trusted Proxy IP Handling:** Only honors `X-Forwarded-For` / `X-Real-IP` when the direct TCP peer IP matches `TRUSTED_PROXY_IPS` (supports IPs and CIDRs). Untrusted clients cannot spoof `X-Forwarded-For` to bypass IP limits.
- **Provider Callback Protection:** Recall.ai webhooks (`/api/meetings/{id}/webhooks/recall`) are excluded from ordinary user/IP rate limits and are protected by cryptographic webhook signature verification and idempotency (`provider_event_id`).
- **WebSocket Protection:** Limits connection handshake attempts (`RATE_LIMIT_WS_CONNECT`) and client-originated messages (`RATE_LIMIT_WS_MESSAGE` / `RATE_LIMIT_AI_COPILOT` for `chat_query`), without throttling server-pushed live transcript segments.

## Default Policies

All limits use `<count>/<window_seconds>` format and are configurable via environment variables in `app/config.py`:

| Setting | Default | Scope | Protected Endpoints |
| :--- | :--- | :--- | :--- |
| `RATE_LIMIT_LOGIN` | `5/60` | Per IP | `POST /api/auth/login` |
| `RATE_LIMIT_REGISTER` | `3/60` | Per IP | `POST /api/auth/register` |
| `RATE_LIMIT_PASSWORD_RESET` | `3/900` | Per IP | `POST /api/auth/password-reset` |
| `RATE_LIMIT_REFRESH` | `10/60` | Per IP | `POST /api/auth/refresh` |
| `RATE_LIMIT_API_DEFAULT` | `100/60` | Per User (or IP if unauth) | All `/api/*` endpoints |
| `RATE_LIMIT_AI_COPILOT` | `10/60` | Per User | `POST /api/meetings/{id}/chat`, `GET /api/meetings/{id}/suggestions`, WS `chat_query` |
| `RATE_LIMIT_AI_SUMMARY_MOM` | `5/60` | Per User | `POST /api/meetings/{id}/mom/generate`, `POST /api/meetings/{id}/catch-up`, `POST /api/meetings/{id}/retranslate` |
| `RATE_LIMIT_MCP` | `60/60` | Per MCP Token & User | `/mcp` (Streamable HTTP) and `/api/mcp/*` |
| `RATE_LIMIT_MCP_SENSITIVE` | `15/60` | Per User | `/api/mcp/workflows/*`, `/api/mcp/approvals/{id}/approve`, `/api/mcp/servers/{id}/connect` |
| `RATE_LIMIT_RECORDING_DOWNLOAD` | `10/60` | Per User | `GET /api/recordings/{id}/download` |
| `RATE_LIMIT_WS_CONNECT` | `20/60` | Per IP | `WS /ws/meetings/{id}` handshake |
| `RATE_LIMIT_WS_MESSAGE` | `60/60` | Per User + Meeting | Client WebSocket messages |

## HTTP 429 Responses & Headers

All responses include:
- `X-RateLimit-Limit`
- `X-RateLimit-Remaining`
- `X-RateLimit-Reset` (Unix epoch seconds)

When exceeded, NEXMEET returns HTTP `429 Too Many Requests` with `Retry-After` and JSON:
```json
{
  "detail": "Rate limit exceeded. Please try again later.",
  "error_code": "RATE_LIMIT_EXCEEDED",
  "retry_after": 42
}
```
Internal Redis URLs, credentials, and stack traces are never exposed.

## Redis Outage / Failure Handling

Configure per-tier behavior during Redis outages:
- `RATE_LIMIT_REDIS_FAILURE_MODE_AUTH=local_fallback` (or `fail_closed`)
- `RATE_LIMIT_REDIS_FAILURE_MODE_AI=fail_closed` (blocks expensive OpenAI/ElevenLabs calls with HTTP `503` if Redis is down, preventing unbounded spend)
- `RATE_LIMIT_REDIS_FAILURE_MODE_API=local_fallback`

In `APP_ENV=production`, `fail_open` is automatically upgraded to `local_fallback` for `auth` and `ai` tiers so rate limiting is never silently disabled.

## Monitoring & Health Checks

- **Health Check:** `GET /health` reports `redis.connected`, `redis.latency_ms`, and `rate_limiter.backend` (`redis` vs `degraded_fallback`).
- **Admin Audit APIs (Admin role required):**
  - `GET /api/admin/rate-limits/violations` — lists recent violations with masked IPs (`192.168.1.xxx`), IP hashes, user IDs, endpoints, policies, and counts.
  - `GET /api/admin/rate-limits/health` — returns live Redis rate-limiter status and active policy configuration.

## Production Configuration Checklist

1. Point `REDIS_URL` to a managed, TLS-enabled Redis instance (e.g., `rediss://:...`).
2. Set `TRUSTED_PROXY_IPS` to your load balancer / reverse proxy CIDR (e.g., `10.0.0.0/8,172.16.0.0/12`).
3. Keep `RATE_LIMIT_REDIS_FAILURE_MODE_AI=fail_closed` and `RATE_LIMIT_REDIS_FAILURE_MODE_AUTH=local_fallback`.
4. Run multiple Uvicorn/Gunicorn workers (`--workers 4`) — all workers share the same Redis Lua counters automatically.
