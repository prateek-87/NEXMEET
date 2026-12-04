import asyncio
import os
import sys
import time
import uuid
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings
from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import AuditEvent, IPWhitelistConfig, IPWhitelistEntry, User
from app.services.ip_whitelist_service import invalidate_whitelist_cache, validate_ip_or_cidr
from app.services.rate_limiter import set_redis_client_for_testing
from app.utils.security import create_access_token, get_password_hash


class SharedTestRedis:
    def __init__(self):
        self._data = {}

    async def ping(self):
        return True

    async def eval(self, script, numkeys, key, window_ms):
        now_ms = int(time.time() * 1000)
        entry = self._data.get(key)
        if not entry or entry[1] <= now_ms:
            count = 1
            exp_ms = now_ms + int(window_ms)
        else:
            count = entry[0] + 1
            exp_ms = entry[1]
        self._data[key] = (count, exp_ms)
        return [count, max(1, exp_ms - now_ms)]


def test_ip_validation_ipv4_ipv6_cidr():
    assert validate_ip_or_cidr("192.168.1.5") == "192.168.1.5"
    assert validate_ip_or_cidr("10.0.0.0/8") == "10.0.0.0/8"
    assert validate_ip_or_cidr("2001:db8::1") == "2001:db8::1"
    assert validate_ip_or_cidr("2001:db8::/32") == "2001:db8::/32"


def test_ip_whitelisting_end_to_end():
    async def _run():
        await create_tables()
        set_redis_client_for_testing(SharedTestRedis())

        try:
            async with AsyncSessionLocal() as db:
                # Reset whitelist state cleanly
                await db.execute(delete(IPWhitelistEntry))
                cfg_res = await db.execute(select(IPWhitelistConfig).where(IPWhitelistConfig.id == 1))
                cfg = cfg_res.scalar_one_or_none()
                if cfg:
                    cfg.mode = "DISABLED"
                else:
                    db.add(IPWhitelistConfig(id=1, mode="DISABLED"))

                admin = User(
                    name="Super Admin",
                    email=f"wl_admin_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="admin",
                )
                regular = User(
                    name="Regular User",
                    email=f"wl_user_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="participant",
                )
                db.add_all([admin, regular])
                await db.commit()
                await db.refresh(admin)
                await db.refresh(regular)
                admin_id, regular_id = admin.id, regular.id
                invalidate_whitelist_cache()

            admin_tok = create_access_token({"sub": str(admin_id)})
            reg_tok = create_access_token({"sub": str(regular_id)})

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Non-admin cannot access whitelist management
                non_adm = await client.get(
                    "/api/admin/security/ip-whitelist",
                    headers={"Authorization": f"Bearer {reg_tok}"},
                )
                assert non_adm.status_code == 403

                # 2. Add IPv4, CIDR, and IPv6 entries as superadmin
                e1 = await client.post(
                    "/api/admin/security/ip-whitelist/entries",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"cidr_or_ip": "203.0.113.10", "description": "Admin Workstation"},
                )
                assert e1.status_code == 201
                e1_id = e1.json()["id"]

                e2 = await client.post(
                    "/api/admin/security/ip-whitelist/entries",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"cidr_or_ip": "10.20.0.0/16", "description": "Corp VPN CIDR"},
                )
                assert e2.status_code == 201

                e3 = await client.post(
                    "/api/admin/security/ip-whitelist/entries",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"cidr_or_ip": "2001:db8:abcd::/48", "description": "IPv6 Office"},
                )
                assert e3.status_code == 201

                # 3. Enable ADMIN_ONLY mode
                m_res = await client.put(
                    "/api/admin/security/ip-whitelist/mode",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"mode": "ADMIN_ONLY"},
                )
                assert m_res.status_code == 200
                assert m_res.json()["mode"] == "ADMIN_ONLY"

                # Unapproved IP blocked from admin endpoint (403)
                blk_adm = await client.get(
                    "/api/admin/security/ip-whitelist",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "198.51.100.77"},
                )
                assert blk_adm.status_code == 403
                assert blk_adm.json()["error_code"] == "IP_NOT_WHITELISTED"

                # Regular API still works from non-whitelisted IP in ADMIN_ONLY mode
                ok_user = await client.get(
                    "/api/users/me",
                    headers={"Authorization": f"Bearer {reg_tok}", "X-Forwarded-For": "198.51.100.77"},
                )
                assert ok_user.status_code == 200

                # 4. Prevent removing/disabling the last authorized admin IP
                lock_del = await client.delete(
                    f"/api/admin/security/ip-whitelist/entries/{e1_id}",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                )
                assert lock_del.status_code == 400

                lock_dis = await client.patch(
                    f"/api/admin/security/ip-whitelist/entries/{e1_id}",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"is_enabled": False},
                )
                assert lock_dis.status_code == 400

                # 5. Switch to FULL_SERVER mode
                m_full = await client.put(
                    "/api/admin/security/ip-whitelist/mode",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"mode": "FULL_SERVER"},
                )
                assert m_full.status_code == 200

                # Unapproved IP rejected on regular API in FULL_SERVER mode
                blk_full = await client.get(
                    "/api/users/me",
                    headers={"Authorization": f"Bearer {reg_tok}", "X-Forwarded-For": "198.51.100.77"},
                )
                assert blk_full.status_code == 403

                # Approved CIDR (10.20.5.42) & IPv6 (2001:db8:abcd::42) allowed
                ok_cidr = await client.get(
                    "/api/users/me",
                    headers={"Authorization": f"Bearer {reg_tok}", "X-Forwarded-For": "10.20.5.42"},
                )
                assert ok_cidr.status_code == 200
                assert "X-RateLimit-Limit" in ok_cidr.headers  # Rate limiter still active!

                ok_v6 = await client.get(
                    "/api/users/me",
                    headers={"Authorization": f"Bearer {reg_tok}", "X-Forwarded-For": "2001:db8:abcd::42"},
                )
                assert ok_v6.status_code == 200

                # 6. Spoofed X-Forwarded-For from untrusted proxy is ignored
                with patch.object(settings, "TRUSTED_PROXY_IPS", "10.99.99.99"):
                    # ASGI client peer is 127.0.0.1 (not in 10.99.99.99), so 203.0.113.10 XFF is ignored!
                    spoof = await client.get(
                        "/api/users/me",
                        headers={"Authorization": f"Bearer {reg_tok}", "X-Forwarded-For": "203.0.113.10"},
                    )
                    assert spoof.status_code == 403

                # 7. Public auth (login) & Recall.ai webhooks remain compatible in FULL_SERVER mode
                pub_login = await client.post(
                    "/api/auth/login",
                    headers={"X-Forwarded-For": "198.51.100.77"},
                    json={"email": "nobody@example.com", "password": "wrong"},
                )
                assert pub_login.status_code == 401  # Not 403 IP blocked

                m_create = await client.post(
                    "/api/meetings",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"meeting_url": "https://meet.google.com/wl-wh-123", "title": "WL Webhook", "target_language": "en"},
                )
                assert m_create.status_code == 201
                mid = m_create.json()["id"]

                with patch("app.services.provider_service.verify_recall_webhook_signature", return_value=True):
                    wh = await client.post(
                        f"/api/meetings/{mid}/webhooks/recall",
                        headers={"X-Forwarded-For": "54.1.2.3"},
                        json={"event": "bot.status_change", "data": {"data": {"code": "joining_call"}}},
                    )
                    assert wh.status_code == 200

                # 8. Emergency recovery via IP_WHITELIST_EMERGENCY_IPS and IP_WHITELIST_BYPASS_TOKEN
                with patch.object(settings, "IP_WHITELIST_EMERGENCY_IPS", "192.0.2.50"):
                    rec_ip = await client.get(
                        "/api/admin/security/ip-whitelist",
                        headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "192.0.2.50"},
                    )
                    assert rec_ip.status_code == 200

                with patch.object(settings, "IP_WHITELIST_BYPASS_TOKEN", "emerg-secret-token-999"):
                    rec_tok = await client.get(
                        "/api/admin/security/ip-whitelist",
                        headers={
                            "Authorization": f"Bearer {admin_tok}",
                            "X-Forwarded-For": "198.51.100.77",
                            "X-Nexmeet-Recovery-Token": "emerg-secret-token-999",
                        },
                    )
                    assert rec_tok.status_code == 200

                # 9. Verify blocked attempts & last_used_at are recorded
                blk_list = await client.get(
                    "/api/admin/security/ip-whitelist/blocked",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                )
                assert blk_list.status_code == 200
                assert blk_list.json()["total"] >= 2

                wl_final = await client.get(
                    "/api/admin/security/ip-whitelist",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                )
                assert any(e["last_used_at"] is not None for e in wl_final.json()["entries"])

                # Reset back to DISABLED so dev environment isn't locked
                await client.put(
                    "/api/admin/security/ip-whitelist/mode",
                    headers={"Authorization": f"Bearer {admin_tok}", "X-Forwarded-For": "203.0.113.10"},
                    json={"mode": "DISABLED"},
                )

        finally:
            set_redis_client_for_testing(None)
            invalidate_whitelist_cache()

    asyncio.run(_run())


if __name__ == "__main__":
    test_ip_validation_ipv4_ipv6_cidr()
    test_ip_whitelisting_end_to_end()
    print("ALL IP WHITELIST TESTS PASSED")
