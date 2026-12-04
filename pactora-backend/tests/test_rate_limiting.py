import asyncio
import os
import sys
import time
import uuid
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings
from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import AuditEvent, MCPApiToken, User
from app.mcp_server.security import generate_mcp_token
from app.services.rate_limiter import (
    check_rate_limit,
    get_client_ip_from_headers,
    set_redis_client_for_testing,
)
from app.utils.security import create_access_token, get_password_hash


class SharedTestRedis:
    """In-process atomic Redis emulator implementing the Lua INCR+PEXPIRE+PTTL contract."""

    def __init__(self):
        self._data = {}  # key -> (count, expires_at_ms)
        self._lock = asyncio.Lock()

    async def ping(self):
        return True

    async def eval(self, script, numkeys, key, window_ms):
        async with self._lock:
            now_ms = int(time.time() * 1000)
            entry = self._data.get(key)
            if not entry or entry[1] <= now_ms:
                count = 1
                exp_ms = now_ms + int(window_ms)
            else:
                count = entry[0] + 1
                exp_ms = entry[1]
            self._data[key] = (count, exp_ms)
            ttl_ms = max(1, exp_ms - now_ms)
            return [count, ttl_ms]

    def expire_key_now(self, key_prefix: str):
        for k in list(self._data.keys()):
            if k.startswith(key_prefix):
                del self._data[k]


class BrokenRedis:
    async def ping(self):
        raise ConnectionError("redis://secret_user:secret_pass@internal-redis:6379 refused")

    async def eval(self, *args, **kwargs):
        raise ConnectionError("redis://secret_user:secret_pass@internal-redis:6379 refused")


def test_trusted_proxy_ip_extraction():
    # Untrusted peer attempting X-Forwarded-For spoofing must be ignored
    ip = get_client_ip_from_headers("203.0.113.50", {"x-forwarded-for": "1.2.3.4"})
    assert ip == "203.0.113.50"

    # Trusted proxy (127.0.0.1 is in TRUSTED_PROXY_IPS by default) honors X-Forwarded-For
    ip2 = get_client_ip_from_headers("127.0.0.1", {"x-forwarded-for": "198.51.100.22, 127.0.0.1"})
    assert ip2 == "198.51.100.22"


def test_rate_limiting_end_to_end():
    async def _run():
        await create_tables()
        shared_redis = SharedTestRedis()
        set_redis_client_for_testing(shared_redis)

        try:
            async with AsyncSessionLocal() as db:
                u1 = User(
                    name="RL User One",
                    email=f"rl_u1_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="participant",
                )
                u2 = User(
                    name="RL User Two",
                    email=f"rl_u2_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="participant",
                )
                admin = User(
                    name="RL Admin",
                    email=f"rl_admin_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="admin",
                )
                db.add_all([u1, u2, admin])
                await db.commit()
                await db.refresh(u1)
                await db.refresh(u2)
                await db.refresh(admin)

                raw_mcp_tok, tok_prefix, tok_hash = generate_mcp_token()
                mcp_rec = MCPApiToken(
                    user_id=admin.id,
                    name="rl-test-token",
                    token_prefix=tok_prefix,
                    token_hash=tok_hash,
                    allow_write=False,
                )
                db.add(mcp_rec)
                await db.commit()

                u1_id, u2_id, admin_id = u1.id, u2.id, admin.id

            tok1 = create_access_token({"sub": str(u1_id)})
            tok2 = create_access_token({"sub": str(u2_id)})
            admin_tok = create_access_token({"sub": str(admin_id)})

            # Two separate ASGI transports simulating two FastAPI workers sharing Redis
            worker_a = AsyncClient(transport=ASGITransport(app=app), base_url="http://worker-a")
            worker_b = AsyncClient(transport=ASGITransport(app=app), base_url="http://worker-b")

            async with worker_a, worker_b:
                # 1 & 2 & 5 & 6: Login IP limit (5/60) shared across Worker A and Worker B
                for i in range(5):
                    client = worker_a if i % 2 == 0 else worker_b
                    r = await client.post(
                        "/api/auth/login",
                        headers={"X-Forwarded-For": "198.51.100.10"},
                        json={"email": "nobody@example.com", "password": "wrong"},
                    )
                    assert r.status_code == 401
                    assert "X-RateLimit-Limit" in r.headers

                # 6th request from same IP on Worker B -> 429
                r_blocked = await worker_b.post(
                    "/api/auth/login",
                    headers={"X-Forwarded-For": "198.51.100.10"},
                    json={"email": "nobody@example.com", "password": "wrong"},
                )
                assert r_blocked.status_code == 429
                assert "Retry-After" in r_blocked.headers
                assert "redis://" not in r_blocked.text

                # Different IP succeeds independently
                r_other_ip = await worker_a.post(
                    "/api/auth/login",
                    headers={"X-Forwarded-For": "198.51.100.99"},
                    json={"email": "nobody@example.com", "password": "wrong"},
                )
                assert r_other_ip.status_code == 401

                # 3. Window reset behavior
                r_win1 = await check_rate_limit("test_window", "subj_1", "2/1", tier="api")
                r_win2 = await check_rate_limit("test_window", "subj_1", "2/1", tier="api")
                r_win3 = await check_rate_limit("test_window", "subj_1", "2/1", tier="api")
                assert r_win1.allowed and r_win2.allowed
                assert not r_win3.allowed
                await asyncio.sleep(1.1)
                r_win_reset = await check_rate_limit("test_window", "subj_1", "2/1", tier="api")
                assert r_win_reset.allowed and r_win_reset.current_count == 1

                # 4. User isolation: User 1 exhausting AI Copilot (10/60) does not affect User 2
                m_res = await worker_a.post(
                    "/api/meetings",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"meeting_url": "https://meet.google.com/rl-iso-123", "title": "RL Isolation", "target_language": "en"},
                )
                assert m_res.status_code == 201
                m1_id = m_res.json()["id"]

                m2_res = await worker_a.post(
                    "/api/meetings",
                    headers={"Authorization": f"Bearer {tok2}"},
                    json={"meeting_url": "https://meet.google.com/rl-iso-456", "title": "RL Isolation 2", "target_language": "en"},
                )
                assert m2_res.status_code == 201
                m2_id = m2_res.json()["id"]

                for _ in range(10):
                    s_res = await worker_a.get(
                        f"/api/meetings/{m1_id}/suggestions",
                        headers={"Authorization": f"Bearer {tok1}"},
                    )
                    assert s_res.status_code == 200

                s_blocked = await worker_b.get(
                    f"/api/meetings/{m1_id}/suggestions",
                    headers={"Authorization": f"Bearer {tok1}"},
                )
                assert s_blocked.status_code == 429

                # User 2 still succeeds!
                s_u2 = await worker_a.get(
                    f"/api/meetings/{m2_id}/suggestions",
                    headers={"Authorization": f"Bearer {tok2}"},
                )
                assert s_u2.status_code == 200

                # 7. MCP limits work independently (sensitive limit 15/60 vs default)
                with patch.object(settings, "RATE_LIMIT_MCP_SENSITIVE", "2/60"):
                    for _ in range(2):
                        mcp_ok = await worker_a.post(
                            "/api/mcp/workflows/search",
                            headers={"Authorization": f"Bearer {admin_tok}"},
                            json={"query": "roadmap"},
                        )
                        assert mcp_ok.status_code == 200
                    mcp_429 = await worker_a.post(
                        "/api/mcp/workflows/search",
                        headers={"Authorization": f"Bearer {admin_tok}"},
                        json={"query": "roadmap"},
                    )
                    assert mcp_429.status_code == 429

                # 8. Recall.ai webhook bypasses user/IP HTTP rate limit (protected by signature instead)
                with patch("app.services.provider_service.verify_recall_webhook_signature", return_value=True):
                    for _ in range(12):
                        wh = await worker_a.post(
                            f"/api/meetings/{m1_id}/webhooks/recall",
                            headers={"X-Forwarded-For": "198.51.100.10"},
                            json={"event": "bot.status_change", "data": {"data": {"code": "joining_call"}}},
                        )
                        assert wh.status_code == 200

                # WebSocket connection limit check
                with patch.object(settings, "RATE_LIMIT_WS_CONNECT", "1/60"):
                    ws1 = await check_rate_limit("ws_connect", "ip:198.51.100.55", settings.RATE_LIMIT_WS_CONNECT, tier="api")
                    ws2 = await check_rate_limit("ws_connect", "ip:198.51.100.55", settings.RATE_LIMIT_WS_CONNECT, tier="api")
                    assert ws1.allowed and not ws2.allowed

                # Admin monitoring endpoints
                adm_v = await worker_a.get(
                    "/api/admin/rate-limits/violations",
                    headers={"Authorization": f"Bearer {admin_tok}"},
                )
                assert adm_v.status_code == 200
                v_data = adm_v.json()
                assert v_data["total"] >= 1
                assert all("198.51.100.10" not in str(v) for v in v_data["violations"])  # IP is masked!

                non_adm = await worker_a.get(
                    "/api/admin/rate-limits/violations",
                    headers={"Authorization": f"Bearer {tok2}"},
                )
                assert non_adm.status_code == 403

                # 9. Redis failure handling: AI fails closed (503), auth falls back locally, /health reports degraded
                set_redis_client_for_testing(BrokenRedis())

                h_res = await worker_a.get("/health")
                assert h_res.status_code == 200
                h_json = h_res.json()
                assert h_json["redis"]["connected"] is False
                assert h_json["rate_limiter"]["backend"] == "degraded_fallback"

                ai_fail = await worker_a.get(
                    f"/api/meetings/{m2_id}/suggestions",
                    headers={"Authorization": f"Bearer {tok2}"},
                )
                assert ai_fail.status_code == 503
                assert "redis://" not in ai_fail.text

                # Auth still enforces bounded local fallback during Redis outage
                for _ in range(5):
                    lf_ok = await worker_a.post(
                        "/api/auth/login",
                        headers={"X-Forwarded-For": "198.51.100.200"},
                        json={"email": "nobody@example.com", "password": "wrong"},
                    )
                    assert lf_ok.status_code == 401
                lf_429 = await worker_a.post(
                    "/api/auth/login",
                    headers={"X-Forwarded-For": "198.51.100.200"},
                    json={"email": "nobody@example.com", "password": "wrong"},
                )
                assert lf_429.status_code == 429
                assert lf_429.headers.get("X-RateLimit-Mode") == "degraded"

        finally:
            set_redis_client_for_testing(None)

    asyncio.run(_run())


if __name__ == "__main__":
    test_trusted_proxy_ip_extraction()
    test_rate_limiting_end_to_end()
    print("ALL RATE LIMITING TESTS PASSED")
