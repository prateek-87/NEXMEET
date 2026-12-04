"""
NAXMEET MCP Server — built with the official Python MCP SDK (FastMCP).
Exposes 5 nexmeet:// resources, 9 tools, and 2 prompts over Streamable HTTP and STDIO.
"""
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from mcp.server.mcpserver import MCPServer
from sqlalchemy import desc, select

from app.database import AsyncSessionLocal
from app.mcp_server.context import require_mcp_user, require_write_permission
from app.mcp_server.security import record_mcp_audit, verify_meeting_access
from app.models import ActionItem, AgentSession, MCPApprovalRequest, Meeting, MoM, TranscriptSegment

mcp = MCPServer("NAXMEET MCP Server")


# ============================================================
# MCP RESOURCES (Read-Only, Ownership & Consent Protected)
# ============================================================

@mcp.resource("nexmeet://meetings")
async def resource_list_meetings() -> str:
    """List all authorized meetings owned by the authenticated user."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        res = await db.execute(
            select(Meeting)
            .where(Meeting.host_user_id == user.id)
            .order_by(desc(Meeting.created_at))
            .limit(50)
        )
        meetings = res.scalars().all()
        await record_mcp_audit(db, user.id, "mcp_resource_read", metadata={"uri": "nexmeet://meetings"})
        return json.dumps([
            {
                "id": str(m.id),
                "title": m.title,
                "provider": m.provider,
                "status": m.status,
                "consent_status": m.consent_status,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in meetings
        ], indent=2)


@mcp.resource("nexmeet://meetings/{meeting_id}/transcript")
async def resource_meeting_transcript(meeting_id: str) -> str:
    """Retrieve full transcript for an authorized, consented meeting."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db, require_consent=True)
        res = await db.execute(
            select(TranscriptSegment)
            .where(TranscriptSegment.meeting_id == meeting.id)
            .order_by(TranscriptSegment.sequence_no)
        )
        segments = res.scalars().all()
        await record_mcp_audit(
            db, user.id, "mcp_resource_read", meeting_id=meeting.id,
            metadata={"uri": f"nexmeet://meetings/{meeting_id}/transcript", "count": len(segments)},
        )
        return json.dumps({
            "meeting_id": str(meeting.id),
            "title": meeting.title,
            "segments": [
                {
                    "sequence_no": s.sequence_no,
                    "speaker": s.speaker_name,
                    "timestamp": s.start_time.isoformat() if s.start_time else None,
                    "source_language": s.source_language,
                    "text": s.source_text,
                    "translations": s.translations or {},
                }
                for s in segments
            ],
        }, indent=2)


@mcp.resource("nexmeet://meetings/{meeting_id}/summary")
async def resource_meeting_summary(meeting_id: str) -> str:
    """Retrieve meeting summary and topics."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db, require_consent=True)
        res = await db.execute(select(MoM).where(MoM.meeting_id == meeting.id))
        mom = res.scalar_one_or_none()
        await record_mcp_audit(
            db, user.id, "mcp_resource_read", meeting_id=meeting.id,
            metadata={"uri": f"nexmeet://meetings/{meeting_id}/summary"},
        )
        if not mom:
            return json.dumps({"meeting_id": str(meeting.id), "summary": None, "topics": []})
        return json.dumps({
            "meeting_id": str(meeting.id),
            "title": meeting.title,
            "summary": mom.summary,
            "topics": mom.topics or [],
            "generated_at": mom.generated_at.isoformat() if mom.generated_at else None,
        }, indent=2)


@mcp.resource("nexmeet://meetings/{meeting_id}/action-items")
async def resource_meeting_action_items(meeting_id: str) -> str:
    """Retrieve action items for an authorized meeting."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db)
        res = await db.execute(
            select(ActionItem).where(ActionItem.meeting_id == meeting.id).order_by(ActionItem.created_at)
        )
        items = res.scalars().all()
        await record_mcp_audit(
            db, user.id, "mcp_resource_read", meeting_id=meeting.id,
            metadata={"uri": f"nexmeet://meetings/{meeting_id}/action-items"},
        )
        return json.dumps([
            {
                "id": str(i.id),
                "title": i.title,
                "owner": i.owner,
                "due_date": i.due_date,
                "status": i.status,
            }
            for i in items
        ], indent=2)


@mcp.resource("nexmeet://meetings/{meeting_id}/decisions")
async def resource_meeting_decisions(meeting_id: str) -> str:
    """Retrieve decisions extracted from an authorized meeting."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db, require_consent=True)
        res = await db.execute(select(MoM).where(MoM.meeting_id == meeting.id))
        mom = res.scalar_one_or_none()
        await record_mcp_audit(
            db, user.id, "mcp_resource_read", meeting_id=meeting.id,
            metadata={"uri": f"nexmeet://meetings/{meeting_id}/decisions"},
        )
        return json.dumps({
            "meeting_id": str(meeting.id),
            "decisions": mom.decisions if mom else [],
        }, indent=2)


# ============================================================
# MCP TOOLS (Validated Inputs, Ownership & Consent Guarded)
# ============================================================

@mcp.tool()
async def search_meetings(query: str = "", limit: int = 10) -> Dict[str, Any]:
    """Search authorized NAXMEET meetings by title or provider."""
    user = require_mcp_user()
    limit = max(1, min(limit, 50))
    async with AsyncSessionLocal() as db:
        res = await db.execute(
            select(Meeting)
            .where(Meeting.host_user_id == user.id)
            .order_by(desc(Meeting.created_at))
            .limit(100)
        )
        meetings = res.scalars().all()
        q = query.strip().lower()
        matched = [
            m for m in meetings
            if not q or q in (m.title or "").lower() or q in (m.provider or "").lower()
        ][:limit]
        await record_mcp_audit(db, user.id, "mcp_tool_call", metadata={"tool": "search_meetings", "query": query})
        return {
            "count": len(matched),
            "meetings": [
                {
                    "meeting_id": str(m.id),
                    "title": m.title,
                    "provider": m.provider,
                    "status": m.status,
                    "consent_status": m.consent_status,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in matched
            ],
        }


@mcp.tool()
async def get_meeting_details(meeting_id: str) -> Dict[str, Any]:
    """Get metadata, consent status, and agent session status for an authorized meeting."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db)
        agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting.id))
        agent = agent_res.scalar_one_or_none()
        await record_mcp_audit(db, user.id, "mcp_tool_call", meeting_id=meeting.id, metadata={"tool": "get_meeting_details"})
        return {
            "meeting_id": str(meeting.id),
            "title": meeting.title,
            "provider": meeting.provider,
            "status": meeting.status,
            "consent_status": meeting.consent_status,
            "start_time": meeting.start_time.isoformat() if meeting.start_time else None,
            "end_time": meeting.end_time.isoformat() if meeting.end_time else None,
            "agent": {
                "status": agent.agent_status if agent else "unknown",
                "heartbeat_at": agent.heartbeat_at.isoformat() if agent and agent.heartbeat_at else None,
                "capture_gap": agent.capture_gap if agent else False,
            },
        }


@mcp.tool()
async def get_meeting_transcript(meeting_id: str, after_sequence: int = 0, limit: int = 100) -> Dict[str, Any]:
    """Retrieve timestamped transcript segments for a consented meeting."""
    user = require_mcp_user()
    limit = max(1, min(limit, 500))
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db, require_consent=True)
        res = await db.execute(
            select(TranscriptSegment)
            .where(
                TranscriptSegment.meeting_id == meeting.id,
                TranscriptSegment.sequence_no > after_sequence,
            )
            .order_by(TranscriptSegment.sequence_no)
            .limit(limit)
        )
        segments = res.scalars().all()
        await record_mcp_audit(
            db, user.id, "mcp_tool_call", meeting_id=meeting.id,
            metadata={"tool": "get_meeting_transcript", "returned": len(segments)},
        )
        return {
            "meeting_id": str(meeting.id),
            "title": meeting.title,
            "count": len(segments),
            "segments": [
                {
                    "segment_id": str(s.id),
                    "sequence_no": s.sequence_no,
                    "speaker": s.speaker_name,
                    "timestamp": s.start_time.isoformat() if s.start_time else None,
                    "source_language": s.source_language,
                    "source_text": s.source_text,
                    "translations": s.translations or {},
                }
                for s in segments
            ],
        }


@mcp.tool()
async def get_meeting_summary(meeting_id: str) -> Dict[str, Any]:
    """Retrieve structured Minutes of Meeting (summary, topics, decisions) for a consented meeting."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db, require_consent=True)
        res = await db.execute(select(MoM).where(MoM.meeting_id == meeting.id))
        mom = res.scalar_one_or_none()
        await record_mcp_audit(db, user.id, "mcp_tool_call", meeting_id=meeting.id, metadata={"tool": "get_meeting_summary"})
        if not mom:
            return {"meeting_id": str(meeting.id), "available": False, "message": "MoM has not been generated yet."}
        return {
            "meeting_id": str(meeting.id),
            "title": meeting.title,
            "available": True,
            "summary": mom.summary,
            "topics": mom.topics or [],
            "decisions": mom.decisions or [],
            "is_reviewed": mom.is_reviewed,
            "generated_at": mom.generated_at.isoformat() if mom.generated_at else None,
        }


@mcp.tool()
async def get_action_items(meeting_id: str, status: Optional[str] = None) -> Dict[str, Any]:
    """Retrieve action items for an authorized meeting, optionally filtered by status (open|in_progress|done)."""
    user = require_mcp_user()
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db)
        query = select(ActionItem).where(ActionItem.meeting_id == meeting.id)
        if status:
            query = query.where(ActionItem.status == status)
        res = await db.execute(query.order_by(ActionItem.created_at))
        items = res.scalars().all()
        await record_mcp_audit(db, user.id, "mcp_tool_call", meeting_id=meeting.id, metadata={"tool": "get_action_items"})
        return {
            "meeting_id": str(meeting.id),
            "count": len(items),
            "action_items": [
                {
                    "id": str(i.id),
                    "title": i.title,
                    "owner": i.owner,
                    "due_date": i.due_date,
                    "status": i.status,
                }
                for i in items
            ],
        }


@mcp.tool()
async def search_meeting_context(query: str, meeting_id: Optional[str] = None, limit: int = 10) -> Dict[str, Any]:
    """Search across authorized, consented meeting transcripts and return matching segments with timestamps and meeting references."""
    user = require_mcp_user()
    if not query.strip():
        raise ValueError("query must not be empty")
    limit = max(1, min(limit, 30))
    terms = [t for t in query.lower().split() if len(t) > 1]

    async with AsyncSessionLocal() as db:
        m_query = select(Meeting).where(Meeting.host_user_id == user.id, Meeting.consent_status == "granted")
        if meeting_id:
            meeting = await verify_meeting_access(meeting_id, user.id, db, require_consent=True)
            meetings = [meeting]
        else:
            m_res = await db.execute(m_query.order_by(desc(Meeting.created_at)).limit(50))
            meetings = list(m_res.scalars().all())

        meeting_map = {m.id: m for m in meetings}
        if not meeting_map:
            return {"query": query, "matches": []}

        seg_res = await db.execute(
            select(TranscriptSegment)
            .where(TranscriptSegment.meeting_id.in_(list(meeting_map.keys())))
            .order_by(desc(TranscriptSegment.start_time))
            .limit(500)
        )
        segments = seg_res.scalars().all()

        scored: List[tuple[int, TranscriptSegment]] = []
        for s in segments:
            text_l = s.source_text.lower()
            score = sum(1 for t in terms if t in text_l)
            if score > 0:
                scored.append((score, s))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top = scored[:limit]
        await record_mcp_audit(
            db, user.id, "mcp_tool_call",
            metadata={"tool": "search_meeting_context", "query": query, "hits": len(top)},
        )
        return {
            "query": query,
            "count": len(top),
            "matches": [
                {
                    "meeting_id": str(s.meeting_id),
                    "meeting_title": meeting_map[s.meeting_id].title,
                    "segment_id": str(s.id),
                    "sequence_no": s.sequence_no,
                    "speaker": s.speaker_name,
                    "timestamp": s.start_time.isoformat() if s.start_time else None,
                    "text": s.source_text,
                    "score": score,
                }
                for score, s in top
            ],
        }


@mcp.tool()
async def get_live_meeting_context(meeting_id: str, last_n_segments: int = 20) -> Dict[str, Any]:
    """Get live meeting status, agent heartbeat, and most recent transcript segments."""
    user = require_mcp_user()
    last_n_segments = max(1, min(last_n_segments, 100))
    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db, require_consent=True)
        agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting.id))
        agent = agent_res.scalar_one_or_none()
        seg_res = await db.execute(
            select(TranscriptSegment)
            .where(TranscriptSegment.meeting_id == meeting.id)
            .order_by(desc(TranscriptSegment.sequence_no))
            .limit(last_n_segments)
        )
        segs = list(reversed(seg_res.scalars().all()))
        await record_mcp_audit(db, user.id, "mcp_tool_call", meeting_id=meeting.id, metadata={"tool": "get_live_meeting_context"})
        return {
            "meeting_id": str(meeting.id),
            "title": meeting.title,
            "meeting_status": meeting.status,
            "agent_status": agent.agent_status if agent else "unknown",
            "heartbeat_at": agent.heartbeat_at.isoformat() if agent and agent.heartbeat_at else None,
            "recent_segments": [
                {
                    "sequence_no": s.sequence_no,
                    "speaker": s.speaker_name,
                    "timestamp": s.start_time.isoformat() if s.start_time else None,
                    "text": s.source_text,
                }
                for s in segs
            ],
        }


@mcp.tool()
async def create_followup_task(
    meeting_id: str,
    title: str,
    owner: Optional[str] = None,
    due_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Queue a follow-up task creation for explicit user approval (write-guarded)."""
    user = require_mcp_user()
    require_write_permission()
    if not title.strip():
        raise ValueError("title must not be empty")

    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db)
        approval = MCPApprovalRequest(
            user_id=user.id,
            meeting_id=meeting.id,
            tool_name="create_followup_task",
            arguments={"meeting_id": str(meeting.id), "title": title.strip(), "owner": owner, "due_date": due_date},
            status="pending",
        )
        db.add(approval)
        await db.commit()
        await db.refresh(approval)
        await record_mcp_audit(
            db, user.id, "mcp_write_requested", meeting_id=meeting.id,
            metadata={"tool": "create_followup_task", "approval_id": str(approval.id)},
        )
        return {
            "status": "pending_approval",
            "approval_id": str(approval.id),
            "message": "Follow-up task queued for explicit user approval in NAXMEET Settings > MCP Integrations.",
        }


@mcp.tool()
async def schedule_followup_meeting(
    meeting_id: str,
    title: str,
    proposed_time: str,
    participants: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Queue a follow-up meeting schedule request for explicit user approval before external calendar dispatch."""
    user = require_mcp_user()
    require_write_permission()
    if not title.strip() or not proposed_time.strip():
        raise ValueError("title and proposed_time are required")

    async with AsyncSessionLocal() as db:
        meeting = await verify_meeting_access(meeting_id, user.id, db)
        approval = MCPApprovalRequest(
            user_id=user.id,
            meeting_id=meeting.id,
            tool_name="schedule_followup_meeting",
            arguments={
                "meeting_id": str(meeting.id),
                "title": title.strip(),
                "proposed_time": proposed_time.strip(),
                "participants": participants or [],
            },
            status="pending",
        )
        db.add(approval)
        await db.commit()
        await db.refresh(approval)
        await record_mcp_audit(
            db, user.id, "mcp_write_requested", meeting_id=meeting.id,
            metadata={"tool": "schedule_followup_meeting", "approval_id": str(approval.id)},
        )
        return {
            "status": "pending_approval",
            "approval_id": str(approval.id),
            "message": "Follow-up meeting request queued for explicit user approval before external calendar execution.",
        }


# ============================================================
# MCP PROMPTS
# ============================================================

@mcp.prompt()
def pre_meeting_brief(topic: str) -> str:
    """Prompt template to prepare a pre-meeting brief using NAXMEET search_meeting_context."""
    return (
        f"Search prior NAXMEET meetings for '{topic}' using search_meeting_context, "
        "summarize open action items and past decisions with timestamps, and highlight unresolved blockers."
    )


@mcp.prompt()
def post_meeting_followup(meeting_id: str) -> str:
    """Prompt template to extract decisions & queue follow-up tasks after a meeting."""
    return (
        f"Read nexmeet://meetings/{meeting_id}/summary and nexmeet://meetings/{meeting_id}/action-items, "
        "then propose follow-up tasks using create_followup_task for explicit user approval."
    )
