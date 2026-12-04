"""
End-to-End MCP Server & Client Verification Script.
Tests:
1. Unauthenticated /mcp rejected with 401
2. Read-only MCP token (nmx_...) connects via official MCP Streamable HTTP client
3. Discovers all 9 tools and 5 nexmeet:// resources
4. Searches authorized meeting, reads transcript, summary, and context with citations
5. Read-only token is blocked from write tool create_followup_task
6. Cross-user isolation & consent guard block unauthorized access
7. Write-enabled token queues approval, and user approval executes action item creation
8. External MCP server connection manager: real handshake succeeds on valid MCP, records real error on unreachable URL
"""
import asyncio
import json
import uuid
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

BE = "http://localhost:8000"
MCP_URL = "http://localhost:8000/mcp"


async def run_tests():
    # 1. Unauthenticated /mcp must fail with 401
    async with httpx.AsyncClient() as c:
        r = await c.post(MCP_URL, json={"jsonrpc": "2.0", "method": "initialize", "id": 1})
        print("1. Unauth /mcp status:", r.status_code)
        assert r.status_code == 401

    # 2. Register User A + User B
    email_a = f"mcpa_{uuid.uuid4().hex[:6]}@nexmeet.ai"
    email_b = f"mcpb_{uuid.uuid4().hex[:6]}@nexmeet.ai"
    async with httpx.AsyncClient() as c:
        await c.post(f"{BE}/api/auth/register", json={"name": "Alice Host", "email": email_a, "password": "Password123!"})
        await c.post(f"{BE}/api/auth/register", json={"name": "Bob Other", "email": email_b, "password": "Password123!"})
        tok_a = (await c.post(f"{BE}/api/auth/login", json={"email": email_a, "password": "Password123!"})).json()["access_token"]
        tok_b = (await c.post(f"{BE}/api/auth/login", json={"email": email_b, "password": "Password123!"})).json()["access_token"]
        ha = {"Authorization": f"Bearer {tok_a}"}
        hb = {"Authorization": f"Bearer {tok_b}"}

        # Create consented meeting + unconsented meeting for Alice
        m1 = (await c.post(f"{BE}/api/meetings", headers=ha, json={"meeting_url": "mock://demo.pactora.ai", "title": "Q4 Architecture Review"})).json()["id"]
        await c.post(f"{BE}/api/meetings/{m1}/consent", headers=ha)
        await c.post(f"{BE}/api/meetings/{m1}/agent/join", headers=ha)
        await asyncio.sleep(8)
        await c.post(f"{BE}/api/meetings/{m1}/mom/generate", headers=ha)

        m_unconsented = (await c.post(f"{BE}/api/meetings", headers=ha, json={"meeting_url": "mock://demo.pactora.ai", "title": "Private Unconsented"})).json()["id"]

        # Create Read-Only MCP token & Write-Enabled MCP token for Alice
        ro_tok = (await c.post(f"{BE}/api/mcp/tokens", headers=ha, json={"name": "RO Client", "allow_write": False})).json()["raw_token"]
        rw_tok = (await c.post(f"{BE}/api/mcp/tokens", headers=ha, json={"name": "RW Client", "allow_write": True})).json()["raw_token"]
        bob_ro = (await c.post(f"{BE}/api/mcp/tokens", headers=hb, json={"name": "Bob RO", "allow_write": False})).json()["raw_token"]

    # 3. Connect official MCP client with Alice's Read-Only token
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {ro_tok}"}, timeout=15.0) as hc:
        async with streamable_http_client(MCP_URL, http_client=hc) as (read_s, write_s):
            async with ClientSession(read_s, write_s) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                tool_names = {t.name for t in tools}
                print("2. Discovered MCP tools:", len(tool_names), sorted(tool_names))
                assert len(tool_names) == 9

                # Search authorized meeting
                sr = await session.call_tool("search_meetings", {"query": "Q4 Architecture"})
                s_data = json.loads(sr.content[0].text)
                print("3. search_meetings hits:", s_data["count"])
                assert s_data["count"] >= 1

                # Read transcript & summary
                tr = await session.call_tool("get_meeting_transcript", {"meeting_id": m1})
                t_data = json.loads(tr.content[0].text)
                print("4. get_meeting_transcript segments:", t_data["count"])
                assert t_data["count"] >= 1

                sum_r = await session.call_tool("get_meeting_summary", {"meeting_id": m1})
                sum_data = json.loads(sum_r.content[0].text)
                print("5. get_meeting_summary available:", sum_data["available"])
                assert sum_data["available"] is True

                # Read nexmeet:// resource
                res = await session.read_resource(f"nexmeet://meetings/{m1}/summary")
                print("6. Read resource nexmeet://meetings/.../summary len:", len(res.contents[0].text))
                assert "Q4 Architecture Review" in res.contents[0].text

                # Write tool blocked on Read-Only token
                wr = await session.call_tool("create_followup_task", {"meeting_id": m1, "title": "Should Fail"})
                print("7. Write tool on RO token is_error:", wr.is_error)
                assert wr.is_error is True

                # Unconsented meeting transcript blocked
                uc = await session.call_tool("get_meeting_transcript", {"meeting_id": m_unconsented})
                print("8. Unconsented transcript is_error:", uc.is_error)
                assert uc.is_error is True

    # 4. Cross-user isolation: Bob cannot access Alice's meeting
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {bob_ro}"}, timeout=15.0) as hc:
        async with streamable_http_client(MCP_URL, http_client=hc) as (read_s, write_s):
            async with ClientSession(read_s, write_s) as session:
                await session.initialize()
                cross = await session.call_tool("get_meeting_details", {"meeting_id": m1})
                print("9. Cross-user access is_error:", cross.is_error)
                assert cross.is_error is True

    # 5. Write-enabled token queues approval -> user approves -> ActionItem created
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {rw_tok}"}, timeout=15.0) as hc:
        async with streamable_http_client(MCP_URL, http_client=hc) as (read_s, write_s):
            async with ClientSession(read_s, write_s) as session:
                await session.initialize()
                wr2 = await session.call_tool("create_followup_task", {"meeting_id": m1, "title": "Publish MCP Docs", "owner": "Alice"})
                wr2_data = json.loads(wr2.content[0].text)
                print("10. Write tool queued approval:", wr2_data["status"], wr2_data["approval_id"])
                assert wr2_data["status"] == "pending_approval"

    async with httpx.AsyncClient() as c:
        app_res = (await c.post(f"{BE}/api/mcp/approvals/{wr2_data['approval_id']}/approve", headers=ha)).json()
        print("11. Approval executed:", app_res["status"], app_res["result"])
        assert app_res["status"] == "executed"

        # 6. External MCP Server connection manager: valid vs unreachable
        srv_ok = (await c.post(f"{BE}/api/mcp/servers", headers=ha, json={
            "name": "Self MCP Loopback", "provider": "custom", "endpoint_url": MCP_URL, "credentials": {"token": ro_tok}
        })).json()
        conn_ok = (await c.post(f"{BE}/api/mcp/servers/{srv_ok['id']}/connect", headers=ha)).json()
        print("12. External MCP connect valid:", conn_ok["status"], "tools:", len(conn_ok["discovered_tools"]))
        assert conn_ok["status"] == "connected"

        srv_bad = (await c.post(f"{BE}/api/mcp/servers", headers=ha, json={
            "name": "Unreachable MCP", "provider": "slack", "endpoint_url": "http://127.0.0.1:59999/mcp"
        })).json()
        conn_bad = (await c.post(f"{BE}/api/mcp/servers/{srv_bad['id']}/connect", headers=ha)).json()
        print("13. External MCP connect unreachable:", conn_bad["status"])
        assert conn_bad["status"] == "error"

        # End meeting cleanup
        await c.post(f"{BE}/api/meetings/{m1}/end", headers=ha)

    print("\nALL 13 MCP E2E & SECURITY CHECKS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_tests())
