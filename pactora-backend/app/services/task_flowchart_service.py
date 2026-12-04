"""
Interactive AI Task Flowchart Service:
- Fetches actual assigned ActionItems for the authenticated user (never fabricates tasks)
- Computes real-time progress dashboard metrics (total, completed, pending, in_progress, overdue, %)
- Attaches strictly private per-user TaskPersonalNote records
- Handles natural-language task commands (show, filter, complete, reopen, add note, next priority)
"""
from datetime import date, datetime
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActionItem, Meeting, TaskPersonalNote, User

VALID_TASK_STATUSES = {"open", "in_progress", "completed"}


def normalize_task_status(raw: Optional[str]) -> str:
    s = (raw or "open").strip().lower()
    if s in ("done", "complete", "completed"):
        return "completed"
    if s in ("in_progress", "in-progress", "progress", "working"):
        return "in_progress"
    return "open"


def _parse_due_date(due_str: Optional[str]) -> Optional[date]:
    if not due_str:
        return None
    s = due_str.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%m/%d/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s[:20], fmt).date()
        except Exception:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except Exception:
        return None


def _owner_matches_user(owner: Optional[str], user: User) -> bool:
    if not owner:
        return False
    o = owner.strip().lower()
    uname = (user.name or "").strip().lower()
    uemail = (user.email or "").strip().lower()
    if o == uname or o == uemail:
        return True
    first = uname.split()[0] if uname else ""
    if first and len(first) >= 3 and re.search(rf"\b{re.escape(first)}\b", o):
        return True
    return False


def is_user_authorized_for_task(task: ActionItem, meeting: Optional[Meeting], user: User) -> bool:
    if user.role == "admin":
        return True
    if task.assignee_user_id and task.assignee_user_id == user.id:
        return True
    if _owner_matches_user(task.owner, user):
        return True
    if meeting and meeting.host_user_id == user.id:
        return True
    return False


def is_user_assigned_to_task(task: ActionItem, user: User) -> bool:
    if task.assignee_user_id and task.assignee_user_id == user.id:
        return True
    return _owner_matches_user(task.owner, user)


def compute_progress_summary(tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(tasks)
    completed = sum(1 for t in tasks if t["status"] == "completed")
    in_progress = sum(1 for t in tasks if t["status"] == "in_progress")
    pending = sum(1 for t in tasks if t["status"] == "open")
    overdue = sum(1 for t in tasks if t.get("is_overdue"))
    pct = round((completed / total) * 100) if total > 0 else 0
    return {
        "total": total,
        "completed": completed,
        "pending": pending,
        "in_progress": in_progress,
        "overdue": overdue,
        "completion_percentage": pct,
    }


async def get_user_task_flowchart(
    user: User,
    db: AsyncSession,
    meeting_id: Optional[uuid.UUID] = None,
    status_filter: str = "all",
    last_meeting_only: bool = False,
    meeting_title_query: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Retrieve actual assigned ActionItems for `user` with private personal notes and progress summary.
    Never exposes another user's tasks or private notes.
    """
    stmt = (
        select(ActionItem, Meeting)
        .join(Meeting, ActionItem.meeting_id == Meeting.id)
        .order_by(desc(Meeting.created_at), ActionItem.created_at)
    )
    if meeting_id:
        stmt = stmt.where(ActionItem.meeting_id == meeting_id)

    res = await db.execute(stmt)
    rows = res.all()

    assigned_rows: List[Tuple[ActionItem, Meeting]] = []
    for task, meeting in rows:
        if meeting_title_query and meeting_title_query.lower() not in (meeting.title or "").lower():
            continue
        if is_user_assigned_to_task(task, user):
            assigned_rows.append((task, meeting))

    if last_meeting_only and assigned_rows:
        latest_mid = assigned_rows[0][1].id
        assigned_rows = [(t, m) for t, m in assigned_rows if m.id == latest_mid]

    # Fetch private personal notes ONLY for current user
    task_ids = [t.id for t, _ in assigned_rows]
    notes_map: Dict[uuid.UUID, TaskPersonalNote] = {}
    if task_ids:
        n_res = await db.execute(
            select(TaskPersonalNote).where(
                TaskPersonalNote.user_id == user.id,
                TaskPersonalNote.task_id.in_(task_ids),
            )
        )
        for n in n_res.scalars().all():
            notes_map[n.task_id] = n

    today = date.today()
    all_tasks: List[Dict[str, Any]] = []
    for task, meeting in assigned_rows:
        norm_status = normalize_task_status(task.status)
        parsed_due = _parse_due_date(task.due_date)
        is_overdue = bool(parsed_due and parsed_due < today and norm_status != "completed")
        note_obj = notes_map.get(task.id)
        all_tasks.append({
            "id": str(task.id),
            "meeting_id": str(meeting.id),
            "meeting_title": meeting.title,
            "title": task.title,
            "description": task.description or "",
            "owner": task.owner or user.name,
            "assigned_by": task.assigned_by or "Meeting Host",
            "due_date": task.due_date,
            "priority": (task.priority or "medium").lower(),
            "status": norm_status,
            "completed_at": task.completed_at.isoformat() if task.completed_at else None,
            "is_overdue": is_overdue,
            "personal_note": note_obj.content if note_obj else "",
            "note_updated_at": note_obj.updated_at.isoformat() if note_obj and note_obj.updated_at else None,
            "created_at": task.created_at.isoformat() if task.created_at else None,
        })

    # Summary reflects full assigned set for the requested scope before status filtering
    summary = compute_progress_summary(all_tasks)

    sf = (status_filter or "all").lower()
    if sf == "pending":
        filtered = [t for t in all_tasks if t["status"] == "open"]
    elif sf == "in_progress":
        filtered = [t for t in all_tasks if t["status"] == "in_progress"]
    elif sf == "completed":
        filtered = [t for t in all_tasks if t["status"] == "completed"]
    elif sf == "overdue":
        filtered = [t for t in all_tasks if t["is_overdue"]]
    else:
        filtered = all_tasks

    return {
        "summary": summary,
        "filter": sf,
        "tasks": filtered,
    }


async def handle_chatbot_task_command(
    question: str,
    user: User,
    meeting_id: uuid.UUID,
    db: AsyncSession,
) -> Optional[Dict[str, Any]]:
    """
    Detect and execute natural-language task flowchart queries & safe write commands.
    Returns ChatResponse-compatible dict if handled, or None for normal AI Copilot Q&A.
    """
    q = (question or "").strip()
    low = q.lower()

    # 1. Write Command: Mark task X as completed / reopen
    m_complete = re.match(
        r"^(?:mark|set|complete|finish|reopen)\s+(?:task\s+)?['\"]?(.+?)['\"]?(?:\s+as\s+(completed?|done|open|pending|in[_ ]progress))?$",
        low,
    )
    if m_complete and any(k in low for k in ("mark ", "complete", "reopen", "finish")):
        target_phrase = m_complete.group(1).strip()
        target_phrase = re.sub(r"\s+as\s+(completed?|done|open|pending|in[_ ]progress)$", "", target_phrase).strip()
        new_status = "open" if "reopen" in low else normalize_task_status(m_complete.group(2) or "completed")

        flow = await get_user_task_flowchart(user, db)
        matches = [t for t in flow["tasks"] if target_phrase in t["title"].lower()]
        if not matches:
            return {
                "answer": f"I couldn't find an assigned task matching \"{target_phrase}\". Here are your actual assigned tasks:",
                "source_segments": [],
                "has_context": bool(flow["tasks"]),
                "structured": {"kind": "task_flowchart", **flow},
            }
        if len(matches) > 1:
            names = "\n".join(f"- {m['title']} ({m['meeting_title']})" for m in matches[:5])
            return {
                "answer": f"Multiple tasks match \"{target_phrase}\". Please confirm the exact task title before updating:\n{names}",
                "source_segments": [],
                "has_context": True,
                "structured": {"kind": "task_flowchart", "summary": flow["summary"], "filter": "all", "tasks": matches},
            }

        target = matches[0]
        res = await db.execute(select(ActionItem).where(ActionItem.id == uuid.UUID(target["id"])))
        item = res.scalar_one_or_none()
        if item:
            item.status = new_status
            item.completed_at = datetime.utcnow() if new_status == "completed" else None
            await db.commit()

        updated_flow = await get_user_task_flowchart(user, db)
        return {
            "answer": f"Updated \"{target['title']}\" to **{new_status.replace('_', ' ')}** in your **My Task Journey** ({updated_flow['summary']['completed']}/{updated_flow['summary']['total']} completed · {updated_flow['summary']['completion_percentage']}%).",
            "source_segments": [],
            "has_context": True,
            "structured": {"kind": "task_flowchart", **updated_flow},
        }

    # 2. Write Command: Add note to task X: <note>
    m_note = re.match(
        r"^add\s+(?:a\s+)?note\s+to\s+(?:task\s+)?['\"]?(.+?)['\"]?\s*[:\-]\s*(.+)$",
        q,
        re.I,
    )
    if m_note:
        target_phrase = m_note.group(1).strip().lower()
        note_text = m_note.group(2).strip()
        flow = await get_user_task_flowchart(user, db)
        matches = [t for t in flow["tasks"] if target_phrase in t["title"].lower()]
        if not matches:
            return {
                "answer": f"I couldn't find an assigned task matching \"{target_phrase}\" to attach your note.",
                "source_segments": [],
                "has_context": bool(flow["tasks"]),
                "structured": {"kind": "task_flowchart", **flow},
            }
        if len(matches) > 1:
            names = "\n".join(f"- {m['title']} ({m['meeting_title']})" for m in matches[:5])
            return {
                "answer": f"Multiple tasks match \"{target_phrase}\". Please specify the exact task title before adding a note:\n{names}",
                "source_segments": [],
                "has_context": True,
                "structured": {"kind": "task_flowchart", "summary": flow["summary"], "filter": "all", "tasks": matches},
            }

        target = matches[0]
        tid = uuid.UUID(target["id"])
        n_res = await db.execute(
            select(TaskPersonalNote).where(TaskPersonalNote.task_id == tid, TaskPersonalNote.user_id == user.id)
        )
        note_obj = n_res.scalar_one_or_none()
        if not note_obj:
            note_obj = TaskPersonalNote(task_id=tid, user_id=user.id, content=note_text)
            db.add(note_obj)
        else:
            note_obj.content = note_text
            note_obj.updated_at = datetime.utcnow()
        await db.commit()

        updated_flow = await get_user_task_flowchart(user, db)
        return {
            "answer": f"Saved your private personal note on \"{target['title']}\".",
            "source_segments": [],
            "has_context": True,
            "structured": {"kind": "task_flowchart", **updated_flow},
        }

    # 3. Read / Filter Queries -> Interactive Task Flowchart
    is_task_query = any(p in low for p in (
        "my task journey",
        "task journey",
        "my assigned tasks",
        "assigned to me",
        "my pending tasks",
        "need to complete",
        "my tasks",
        "overdue tasks",
        "next priority",
        "tasks have i completed",
        "show tasks from",
        "task flowchart",
    ))
    if not is_task_query:
        return None

    status_filter = "all"
    last_meeting_only = "last meeting" in low
    meeting_title_query = None

    if "pending" in low or "need to complete" in low:
        status_filter = "pending"
    elif "overdue" in low:
        status_filter = "overdue"
    elif "in progress" in low or "in-progress" in low:
        status_filter = "in_progress"
    elif "completed" in low and "how many" not in low:
        status_filter = "completed"

    m_from = re.search(r"tasks?\s+from\s+(?:the\s+)?(.+?)(?:\s+meeting)?$", low)
    if m_from and "last meeting" not in low:
        meeting_title_query = m_from.group(1).strip(" .?\"'")

    flow = await get_user_task_flowchart(
        user=user,
        db=db,
        status_filter=status_filter,
        last_meeting_only=last_meeting_only,
        meeting_title_query=meeting_title_query,
    )
    s = flow["summary"]

    if "how many tasks have i completed" in low:
        ans = f"You have completed {s['completed']} of {s['total']} assigned tasks ({s['completion_percentage']}%)."
    elif "next priority" in low:
        open_tasks = [t for t in flow["tasks"] if t["status"] != "completed"]
        prio_rank = {"urgent": 0, "high": 1, "medium": 2, "low": 3}
        open_tasks.sort(key=lambda t: (0 if t["is_overdue"] else 1, prio_rank.get(t["priority"], 2)))
        if open_tasks:
            top = open_tasks[0]
            ans = f"Your top priority is **{top['title']}** ({top['priority']} priority, due {top['due_date'] or 'unscheduled'}) from {top['meeting_title']}."
        else:
            ans = "All of your assigned tasks are completed!"
    elif not flow["tasks"]:
        ans = "Your **My Task Journey** has no matching tasks right now."
    else:
        ans = (
            f"Here is your **My Task Journey** ({s['completed']}/{s['total']} completed · {s['completion_percentage']}%). "
            "Check off tasks directly below, add private notes, or tell me to mark a task complete:"
        )

    return {
        "answer": ans,
        "source_segments": [],
        "has_context": bool(flow["tasks"]),
        "structured": {"kind": "task_flowchart", **flow},
    }
