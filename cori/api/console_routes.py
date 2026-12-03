"""Console API: the agent map, status, live activity, run traces, and the chat with Cori.

The React console (web/) polls these; the existing document and review routes
(cori/api/routes.py) serve its document detail, upload and "Send to Cori".
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from cori.api.routes import JsonResponse
from cori.console import chat, overview
from cori.db import store

router = APIRouter(prefix="/cori", tags=["console"])


class ChatRequest(BaseModel):
    conversation_id: str | None = Field(None, description="Omit to start a new conversation")
    message: str = Field(min_length=1, max_length=8000)


@router.get("/status", response_class=JsonResponse)
def status():
    """Database, model and OCR settings; documents by status; decisions; what is waiting, running or failed."""
    return JsonResponse(overview.system_status())


@router.get("/agents", response_class=JsonResponse)
def agents():
    """The agent map: every agent with its rules (current thresholds) and run counts, and how they connect.
    The review section is read from the compiled LangGraph graph."""
    return JsonResponse(overview.agent_map())


@router.get("/activity", response_class=JsonResponse)
def activity(limit: int = Query(100, ge=1, le=500), after_id: int | None = Query(None, ge=0)):
    """Agent runs across all documents, newest first (only rows after ``after_id`` when given), and recent runs."""
    return JsonResponse(overview.activity(limit=limit, after_id=after_id))


@router.get("/runs/{run_id}", response_class=JsonResponse)
def run(run_id: str):
    """Every agent step of one run, with its output, and the review each document got."""
    detail = overview.run_detail(run_id)
    if detail is None:
        raise HTTPException(404, f"run {run_id} not found")
    return JsonResponse(detail)


@router.post("/chat")
def chat_message(req: ChatRequest):
    """Ask Cori. The answer streams as server-sent events (one JSON object per ``data:`` line)."""
    def events():
        for event in chat.ask(req.conversation_id, req.message):
            yield f"data: {json.dumps(event, default=store.json_default, ensure_ascii=False)}\n\n"
    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/chat/{conversation_id}/proposals/{proposal_id}/confirm", response_class=JsonResponse)
def confirm_proposal(conversation_id: str, proposal_id: str):
    """Run an action Cori proposed. It is checked again first; the outcome is told to Cori on the next message."""
    try:
        return JsonResponse(chat.confirm(conversation_id, proposal_id))
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except (chat.ChatError, store.StatusError) as exc:
        raise HTTPException(409, str(exc))


@router.post("/chat/{conversation_id}/proposals/{proposal_id}/dismiss", response_class=JsonResponse)
def dismiss_proposal(conversation_id: str, proposal_id: str):
    try:
        return JsonResponse(chat.dismiss(conversation_id, proposal_id))
    except LookupError as exc:
        raise HTTPException(404, str(exc))
