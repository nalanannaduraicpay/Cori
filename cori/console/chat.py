"""Cori, the conversation agent: Claude with the read-only tools in ``cori.console.tools``.

One question -> a manual tool loop, streamed to the console as events:

    start, thinking, text (deltas), tool_call, tool_result, proposal, done | error

Conversations live in memory (``chat.max_conversations``, oldest dropped
first) and are append-only: the assistant's content, thinking blocks included,
goes back to the API unchanged on the next turn. Actions Cori proposes run only
through ``confirm`` (the person's click); the outcome is added to the
conversation as a note at the start of the person's next message.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from cori import service
from cori.config import Settings, get_settings
from cori.console import tools
from cori.console.overview import chat_ready
from cori.db import store
from cori.prompts.registry import load_prompt

log = logging.getLogger(__name__)
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class Proposal:
    id: str
    action: str
    document_ids: list[int]
    reason: str
    status: str = "pending"  # pending -> confirmed | failed | dismissed
    result: Any = None

    def public(self) -> dict:
        return {"id": self.id, "action": self.action, "label": tools.ACTIONS[self.action],
                "document_ids": self.document_ids, "reason": self.reason, "status": self.status,
                "result": self.result}


@dataclass
class Conversation:
    id: str
    messages: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # added to the person's next message
    proposals: dict[str, Proposal] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


class ChatError(RuntimeError):
    pass


_conversations: OrderedDict[str, Conversation] = OrderedDict()
_registry_lock = threading.Lock()


def conversation(conversation_id: str | None, settings: Settings) -> Conversation:
    with _registry_lock:
        if conversation_id and conversation_id in _conversations:
            _conversations.move_to_end(conversation_id)
            return _conversations[conversation_id]
        conv = Conversation(id=conversation_id or uuid.uuid4().hex)
        _conversations[conv.id] = conv
        while len(_conversations) > settings.chat.max_conversations:
            _conversations.popitem(last=False)
        return conv


def find_conversation(conversation_id: str) -> Conversation | None:
    with _registry_lock:
        return _conversations.get(conversation_id)


def _dump(obj: Any) -> str:
    return json.dumps(obj, default=store.json_default, ensure_ascii=False)


def summarize(name: str, result: dict) -> str:
    """One line for the console's tool chip."""
    if "error" in result and len(result) == 1:
        return result["error"]
    if name == "list_documents":
        return f"{len(result['documents'])} of {result['total_matching']} documents"
    if name == "find_documents":
        return f"{len(result['documents'])} matching documents"
    if name == "get_document":
        review = result.get("latest_review")
        return f"document {result['document_id']}: {result['status']}" + (f", {review['decision']}" if review else "")
    if name == "get_agent_trace":
        return f"{len(result['steps'])} agent steps"
    if name == "describe_agents":
        return f"{len(result['nodes'])} agents"
    if name == "lookup_vendor":
        return f"{len(result['matches'])} vendor matches"
    if name == "get_status":
        docs = result.get("documents") or {}
        return ", ".join(f"{n} {s}" for s, n in sorted(docs.items())) or "no documents"
    if name == "propose_action":
        return "waiting for your confirmation" if result.get("proposal_id") else result.get("error", "")
    return "done"


def _propose(conv: Conversation, args: dict) -> tuple[dict, Proposal | None]:
    ids = list(dict.fromkeys(args["document_ids"]))
    problems = tools.check_proposal(args["action"], ids)
    if problems:
        return {"error": "Cannot propose this: " + "; ".join(problems)}, None
    p = Proposal(id=uuid.uuid4().hex[:12], action=args["action"], document_ids=ids, reason=args["reason"].strip())
    conv.proposals[p.id] = p
    return {"proposal_id": p.id, "status": "shown to the person with a Confirm button; nothing has run yet"}, p


def _run_tool(conv: Conversation, block, settings: Settings) -> tuple[dict, bool, Proposal | None]:
    """(result, is_error, proposal) for one tool_use block."""
    if block.name not in tools.TOOL_NAMES:
        return {"error": f"There is no tool named {block.name}."}, True, None
    try:
        args = tools.validate(block.name, block.input)
    except tools.ToolInputError as exc:
        return {"error": f"Invalid input: {exc}"}, True, None
    try:
        if block.name == "propose_action":
            result, proposal = _propose(conv, args)
            return result, proposal is None, proposal
        result = tools.read_tool(block.name, args, settings)
        return result, "error" in result and len(result) == 1, None
    except Exception as exc:  # noqa: BLE001 - the model gets the error and can tell the person
        log.exception("tool %s failed", block.name)
        return {"error": f"The tool failed: {type(exc).__name__}: {exc}"}, True, None


def _client():
    import anthropic
    return anthropic.Anthropic(timeout=180.0, max_retries=2)


def _api_error(exc: Exception) -> str:
    import anthropic
    if isinstance(exc, anthropic.AuthenticationError):
        return "The Anthropic API key in .env was rejected (ANTHROPIC_API_KEY)."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "The Anthropic API key is not allowed to use this model."
    if isinstance(exc, anthropic.RateLimitError):
        return "The Anthropic API rate limit was reached; ask again in a moment."
    if isinstance(exc, anthropic.APIStatusError):
        return f"The Anthropic API returned an error ({exc.status_code}): {exc.message}"
    if isinstance(exc, anthropic.APIConnectionError):
        return "Could not reach the Anthropic API (network or proxy problem)."
    return f"Cori could not answer ({type(exc).__name__}: {exc})."


def ask(conversation_id: str | None, text: str, settings: Settings | None = None,
        client_factory: Callable[[], Any] = _client) -> Iterator[dict]:
    """Answer one message; yields console events."""
    settings = settings or get_settings()
    conv = conversation(conversation_id, settings)
    yield {"type": "start", "conversation_id": conv.id}
    if not conv.lock.acquire(blocking=False):
        yield {"type": "error", "message": "Cori is still answering your previous message."}
        return
    try:
        yield from _answer(conv, text, settings, client_factory)
    finally:
        conv.lock.release()


def _answer(conv: Conversation, text: str, settings: Settings, client_factory) -> Iterator[dict]:
    import anthropic

    if client_factory is _client and not chat_ready():
        yield {"type": "error", "message": "Cori's chat needs an Anthropic API key: add ANTHROPIC_API_KEY=... to .env "
                                           "and restart the server. Everything else in the console works without it."}
        return
    cfg = settings.chat
    content = [{"type": "text", "text": note} for note in conv.notes]
    content.append({"type": "text", "text": f"[Sent {store.now():%Y-%m-%d %H:%M} UTC]\n{text}"})
    conv.messages.append({"role": "user", "content": content})
    conv.notes.clear()
    system = load_prompt(cfg.prompt).text
    api_tools = [{**t, "eager_input_streaming": True} for t in tools.TOOLS]
    try:
        client = client_factory()
    except anthropic.AnthropicError as exc:
        yield {"type": "error", "message": _api_error(exc)}
        return

    for _ in range(cfg.max_tool_rounds):
        yield {"type": "thinking"}
        try:
            with client.beta.messages.stream(
                model=cfg.model, max_tokens=cfg.max_tokens, system=system, tools=api_tools,
                messages=conv.messages, output_config={"effort": cfg.effort},
                betas=[FALLBACK_BETA], fallbacks="default",  # a declined turn is re-run on the fallback model
            ) as stream:
                for event in stream:
                    if event.type == "text":
                        yield {"type": "text", "text": event.text}
                response = stream.get_final_message()
        except ValueError:
            yield {"type": "error", "message": "Cori's tool request could not be read; ask again."}
            return
        except anthropic.AnthropicError as exc:
            yield {"type": "error", "message": _api_error(exc)}
            return
        conv.messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "refusal":
            yield {"type": "error", "message": "The model declined to answer this message."}
            return
        if response.stop_reason == "pause_turn":
            continue
        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if not tool_uses:
            yield {"type": "done", "stop_reason": response.stop_reason}
            return

        results = []
        for block in tool_uses:
            if response.stop_reason == "max_tokens":  # a cut-off input parses as a partial object: never run it
                result, is_error, proposal = {"error": "The request was cut off; nothing was run."}, True, None
            else:
                yield {"type": "tool_call", "id": block.id, "name": block.name, "input": block.input}
                result, is_error, proposal = _run_tool(conv, block, settings)
            yield {"type": "tool_result", "id": block.id, "name": block.name, "ok": not is_error,
                   "summary": summarize(block.name, result), "result": json.loads(_dump(result))}
            if proposal is not None:
                yield {"type": "proposal", "proposal": proposal.public()}
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": _dump(result),
                            **({"is_error": True} if is_error else {})})
        conv.messages.append({"role": "user", "content": results})
    yield {"type": "error", "message": f"Cori stopped after {cfg.max_tool_rounds} rounds of looking things up "
                                       f"without finishing; try a narrower question."}


def confirm(conversation_id: str, proposal_id: str, settings: Settings | None = None) -> dict:
    """The person clicked Confirm: re-check and run the proposed action."""
    conv = find_conversation(conversation_id)
    proposal = conv.proposals.get(proposal_id) if conv else None
    if proposal is None:
        raise LookupError("That proposal no longer exists (the server may have restarted).")
    if proposal.status != "pending":
        raise ChatError(f"That proposal is already {proposal.status}.")
    problems = tools.check_proposal(proposal.action, proposal.document_ids)
    if problems:
        proposal.status, proposal.result = "failed", {"error": "; ".join(problems)}
    elif proposal.action == "send_to_cori":
        proposal.status, proposal.result = "confirmed", service.run_cori(proposal.document_ids, settings)
    else:
        proposal.result = {"results": [service.retry(d, settings) for d in proposal.document_ids]}
        proposal.status = "confirmed"
    conv.notes.append(f"[The person confirmed your proposal {proposal.id} ({proposal.action} on documents "
                      f"{proposal.document_ids}). Outcome: {_dump(proposal.result)}]")
    return proposal.public()


def dismiss(conversation_id: str, proposal_id: str) -> dict:
    conv = find_conversation(conversation_id)
    proposal = conv.proposals.get(proposal_id) if conv else None
    if proposal is None:
        raise LookupError("That proposal no longer exists (the server may have restarted).")
    if proposal.status == "pending":
        proposal.status = "dismissed"
        conv.notes.append(f"[The person dismissed your proposal {proposal.id} ({proposal.action}); nothing ran.]")
    return proposal.public()
