"""
Meeting Intelligence Workflows powered by MCP Server & Client.
- Workflow A: Post-meeting decisions & action-items -> approval-gated tasks
- Workflow B: Pre-meeting context from previous meetings + connected external MCPs
- Workflow C/D: Cross-meeting natural-language search with meeting references & timestamps
"""
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp_client.manager import call_external_tool
from app.mcp_server.security import record_mcp_audit, verify_meeting_access
from app.models import ActionItem, MCPApprovalRequest, MCPExternalServer, Meeting, MoM, TranscriptSegment
from app.services.ai_service import ask_ai_chat


async def workflow_post_meeting_prepare_tasks(
    meeting_id: uuid.UUID,
    user_id: uuid.UUID,
    db: AsyncSession,
    target_server_id: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    """Retrieve decisions & action items after a meeting and queue tasks for user approval."""
    meeting = await verify_meeting_access(str(meeting_id), user_id, db, require_consent=True)
    mom_res = await db.execute(select(MoM).where(MoM.meeting_id == meeting.id))
    mom = mom_res.scalar_one_or_none()
    act_res = await db.execute(select(ActionItem).where(ActionItem.meeting_id == meeting.id))
    items = list(act_res.scalars().all())

    queued: List[Dict[str, Any]] = []
    for item in items:
        if item.status == "done":
            continue
        approval = MCPApprovalRequest(
            user_id=user_id,
            meeting_id=meeting.id,
            server_id=target_server_id,
            tool_name="external_sync_task" if target_server_id else "create_followup_task",
            arguments={
                "meeting_id": str(meeting.id),
                "action_item_id": str(item.id),
                "title": item.title,
                "owner": item.owner,
                "due_date": item.due_date,
            },
            status="pending",
        )
        db.add(approval)
        await db.flush()
        queued.append({"approval_id": str(approval.id), "title": item.title, "owner": item.owner})

    await db.commit()
    await record_mcp_audit(
        db, user_id, "mcp_workflow_post_meeting", meeting_id=meeting.id,
        metadata={"queued_count": len(queued)},
    )
    return {
        "meeting_id": str(meeting.id),
        "title": meeting.title,
        "decisions": mom.decisions if mom else [],
        "queued_approvals": queued,
    }


async def workflow_pre_meeting_brief(
    topic: str,
    user_id: uuid.UUID,
    db: AsyncSession,
) -> Dict[str, Any]:
    """Gather pre-meeting context from authorized prior meetings and connected external MCP servers."""
    m_res = await db.execute(
        select(Meeting)
        .where(Meeting.host_user_id == user_id, Meeting.consent_status == "granted")
        .order_by(desc(Meeting.created_at))
        .limit(20)
    )
    meetings = list(m_res.scalars().all())
    terms = [t for t in topic.lower().split() if len(t) > 1]

    prior_matches: List[Dict[str, Any]] = []
    if meetings and terms:
        seg_res = await db.execute(
            select(TranscriptSegment)
            .where(TranscriptSegment.meeting_id.in_([m.id for m in meetings]))
            .order_by(desc(TranscriptSegment.start_time))
            .limit(200)
        )
        m_map = {m.id: m for m in meetings}
        for s in seg_res.scalars().all():
            if any(t in s.source_text.lower() for t in terms):
                prior_matches.append({
                    "meeting_id": str(s.meeting_id),
                    "meeting_title": m_map[s.meeting_id].title,
                    "speaker": s.speaker_name,
                    "timestamp": s.start_time.isoformat() if s.start_time else None,
                    "text": s.source_text,
                })
                if len(prior_matches) >= 10:
                    break

    # Query connected external MCP servers (read-only) if any
    srv_res = await db.execute(
        select(MCPExternalServer).where(
            MCPExternalServer.user_id == user_id,
            MCPExternalServer.status == "connected",
        )
    )
    external_context: List[Dict[str, Any]] = []
    for srv in srv_res.scalars().all():
        external_context.append({
            "server": srv.name,
            "provider": srv.provider,
            "tools_available": [t.get("name") for t in (srv.discovered_tools or [])],
            "note": "Connected via MCP; read tools available for pre-meeting enrichment.",
        })

    await record_mcp_audit(db, user_id, "mcp_workflow_pre_meeting", metadata={"topic": topic})
    return {
        "topic": topic,
        "prior_meeting_references": prior_matches,
        "connected_external_systems": external_context,
    }


async def workflow_search_across_meetings(
    query: str,
    user_id: uuid.UUID,
    db: AsyncSession,
) -> Dict[str, Any]:
    """Natural-language search across authorized meetings with grounded answer + timestamps."""
    m_res = await db.execute(
        select(Meeting)
        .where(Meeting.host_user_id == user_id, Meeting.consent_status == "granted")
        .order_by(desc(Meeting.created_at))
        .limit(30)
    )
    meetings = list(m_res.scalars().all())
    if not meetings:
        return {"query": query, "answer": "No consented meetings found.", "references": []}

    m_map = {m.id: m for m in meetings}
    seg_res = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id.in_(list(m_map.keys())))
        .order_by(desc(TranscriptSegment.start_time))
        .limit(300)
    )
    all_segs = list(seg_res.scalars().all())
    terms = [t for t in query.lower().split() if len(t) > 1]

    matched = [s for s in all_segs if any(t in s.source_text.lower() for t in terms)][:12]
    seg_dicts = [
        {
            "speaker_name": f"{s.speaker_name} ({m_map[s.meeting_id].title})",
            "source_text": s.source_text,
            "start_time": s.start_time.isoformat() if s.start_time else "",
        }
        for s in matched
    ]
    ai_resp = await ask_ai_chat(query, seg_dicts)
    await record_mcp_audit(db, user_id, "mcp_workflow_search", metadata={"query": query, "hits": len(matched)})
    return {
        "query": query,
        "answer": ai_resp["answer"],
        "has_context": ai_resp["has_context"],
        "references": [
            {
                "meeting_id": str(s.meeting_id),
                "meeting_title": m_map[s.meeting_id].title,
                "sequence_no": s.sequence_no,
                "speaker": s.speaker_name,
                "timestamp": s.start_time.isoformat() if s.start_time else None,
                "text": s.source_text,
            }
            for s in matched
        ],
    }
