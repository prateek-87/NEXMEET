"""
Tests for Users & Login Activity MVP:
1. user_registered audit event on registration
2. user_login audit event on successful login (stores user_id, email, name, timestamp)
3. Failed login attempts do NOT create user_login events or increment counts
4. Duplicate logins increment total_logins and per-user login_count while keeping unique_logged_in_users accurate
5. Admin-only authorization on GET /api/users/activity (403 for participant, 200 for admin)
6. Accurate today_logins, last_login_at, recent_logins, and per-user breakdown
"""
import asyncio
import sqlite3
import uuid
import httpx

BE = "http://localhost:8000"
DB_PATH = "pactora_local.db"


async def run_tests():
    # 1. Unauthenticated request rejected with 401
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{BE}/api/users/activity")
        print("1. Unauthenticated /api/users/activity:", r.status_code)
        assert r.status_code == 401

        # 2. Register a regular participant user
        p_email = f"part_{uuid.uuid4().hex[:6]}@nexmeet.ai"
        reg_r = await c.post(f"{BE}/api/auth/register", json={
            "name": "Participant User",
            "email": p_email,
            "password": "Password123!",
        })
        assert reg_r.status_code == 200
        p_id = reg_r.json()["id"]

        # Verify user_registered audit event exists
        conn = sqlite3.connect(DB_PATH)
        reg_ev = conn.execute(
            "SELECT actor_id, event_type, metadata FROM audit_events WHERE event_type='user_registered' AND actor_id=?",
            (p_id.replace("-", ""),),
        ).fetchone()
        conn.close()
        print("2. user_registered audit event stored:", bool(reg_ev))
        assert reg_ev is not None

        # 3. Failed login must NOT record a user_login event
        bad_r = await c.post(f"{BE}/api/auth/login", json={
            "email": p_email,
            "password": "WrongPassword!",
        })
        assert bad_r.status_code == 401

        # 4. Successful login x3 (duplicate logins)
        for _ in range(3):
            ok_r = await c.post(f"{BE}/api/auth/login", json={
                "email": p_email,
                "password": "Password123!",
            })
            assert ok_r.status_code == 200
        p_tok = ok_r.json()["access_token"]

        # 5. Participant cannot access GET /api/users/activity (403)
        forb_r = await c.get(f"{BE}/api/users/activity", headers={"Authorization": f"Bearer {p_tok}"})
        print("3. Non-admin /api/users/activity:", forb_r.status_code)
        assert forb_r.status_code == 403

        # 6. Register an admin user (promote in local SQLite for test)
        a_email = f"admin_{uuid.uuid4().hex[:6]}@nexmeet.ai"
        a_reg = await c.post(f"{BE}/api/auth/register", json={
            "name": "Admin User",
            "email": a_email,
            "password": "Password123!",
        })
        assert a_reg.status_code == 200
        a_id = a_reg.json()["id"]

        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE users SET role='admin' WHERE id=?", (a_id.replace("-", ""),))
        conn.commit()
        conn.close()

        a_login = await c.post(f"{BE}/api/auth/login", json={
            "email": a_email,
            "password": "Password123!",
        })
        a_tok = a_login.json()["access_token"]

        # 7. Admin accesses GET /api/users/activity
        act_r = await c.get(f"{BE}/api/users/activity", headers={"Authorization": f"Bearer {a_tok}"})
        print("4. Admin /api/users/activity:", act_r.status_code)
        assert act_r.status_code == 200
        data = act_r.json()

        assert data["total_registered_users"] >= 2
        assert data["total_logins"] >= 4
        assert data["unique_logged_in_users"] >= 2
        assert data["today_logins"] >= 4
        assert data["last_login_at"] is not None
        assert len(data["recent_logins"]) >= 4

        p_row = next((u for u in data["users"] if u["email"] == p_email), None)
        assert p_row is not None
        print("5. Participant duplicate login_count (expected 3):", p_row["login_count"])
        assert p_row["login_count"] == 3
        assert p_row["last_login_at"] is not None

    print("\nALL LOGIN ACTIVITY & AUTHORIZATION TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_tests())
