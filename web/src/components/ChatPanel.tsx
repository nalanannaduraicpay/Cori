import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { postJSON, streamChat } from "../api";
import type { Proposal } from "../types";
import { decisionLabel } from "../util";

type Part =
  | { kind: "text"; text: string }
  | { kind: "tool"; id: string; name: string; input: unknown; summary?: string; ok?: boolean; result?: unknown }
  | { kind: "proposal"; proposal: Proposal };

type Item =
  | { role: "user"; text: string }
  | { role: "cori"; parts: Part[]; pending: boolean; thinking: boolean; error?: string };

const SUGGESTIONS = [
  "What needs my attention right now?",
  "Why did the invoices that went to AP review get flagged?",
  "Did anything fail? What went wrong?",
  "Walk me through what each agent did on the most recent run.",
];

const TOOL_LABEL: Record<string, string> = {
  get_status: "Checked system status",
  list_documents: "Listed documents",
  find_documents: "Searched documents",
  get_document: "Opened document",
  get_agent_trace: "Read the agent trace",
  describe_agents: "Looked at the agents",
  lookup_vendor: "Looked up vendor",
  propose_action: "Proposed an action",
};

function inputSummary(input: unknown): string {
  if (!input || typeof input !== "object") return "";
  const parts = Object.entries(input as Record<string, unknown>)
    .filter(([k, v]) => v !== null && v !== undefined && k !== "reason")
    .map(([k, v]) => `${k}=${Array.isArray(v) ? v.join(",") : String(v)}`);
  return parts.join(" ");
}

function ToolChip({ part }: { part: Extract<Part, { kind: "tool" }> }) {
  const state = part.ok === undefined ? "running" : part.ok ? "ok" : "error";
  return (
    <details className={`tool-chip tool-${state}`}>
      <summary>
        <span className="tool-dot" aria-hidden />
        {TOOL_LABEL[part.name] ?? part.name}
        <span className="muted"> {inputSummary(part.input)}</span>
        {part.summary ? <span className="tool-summary"> → {part.summary}</span> : <span className="muted"> …</span>}
      </summary>
      <div className="tool-detail">
        <div className="muted small">Tool: {part.name}</div>
        <pre>{JSON.stringify(part.result ?? part.input, null, 2)}</pre>
      </div>
    </details>
  );
}

function ProposalCard({
  proposal,
  conversationId,
  onUpdate,
  onDone,
}: {
  proposal: Proposal;
  conversationId: string | null;
  onUpdate: (p: Proposal) => void;
  onDone: (p: Proposal) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const act = async (what: "confirm" | "dismiss") => {
    if (!conversationId) return;
    setBusy(true);
    setErr(null);
    try {
      const p = await postJSON<Proposal>(`/cori/chat/${conversationId}/proposals/${proposal.id}/${what}`);
      onUpdate(p);
      onDone(p);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const result = proposal.result as
    | { run_id?: string; results?: { document_id: number; decision?: string; status?: string; error?: string | null }[]; error?: string }
    | null;
  return (
    <div className={`proposal proposal-${proposal.status}`}>
      <div className="proposal-title">{proposal.label}</div>
      <div className="small">Documents: {proposal.document_ids.map((d) => `#${d}`).join(", ")}</div>
      <div className="small muted">{proposal.reason}</div>
      {proposal.status === "pending" ? (
        <div className="proposal-actions">
          <button className="btn primary small" disabled={busy} onClick={() => act("confirm")}>
            {busy ? "Running…" : "Confirm"}
          </button>
          <button className="btn ghost small" disabled={busy} onClick={() => act("dismiss")}>
            Dismiss
          </button>
        </div>
      ) : (
        <div className="small proposal-status">
          {proposal.status === "confirmed" ? "Done" : proposal.status === "dismissed" ? "Dismissed — nothing ran" : "Could not run"}
          {result?.error ? <div className="err-text">{result.error}</div> : null}
          {result?.results?.map((r) => (
            <div key={r.document_id}>
              #{r.document_id}: {r.error ? <span className="err-text">{r.error}</span> : r.decision ? decisionLabel(r.decision) : r.status}
            </div>
          ))}
        </div>
      )}
      {err ? <div className="err-text small">{err}</div> : null}
    </div>
  );
}

interface Props {
  ready: boolean;
  onBusyChange: (busy: boolean) => void;
  onActionDone: (runId: string | null) => void;
}

export default function ChatPanel({ ready, onBusyChange, onActionDone }: Props) {
  const [items, setItems] = useState<Item[]>([]);
  const [draft, setDraft] = useState("");
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  const abort = useRef<AbortController | null>(null);

  useEffect(() => {
    scroller.current?.scrollTo({ top: scroller.current.scrollHeight });
  }, [items]);

  useEffect(() => onBusyChange(busy), [busy, onBusyChange]);

  const updateLast = (fn: (it: Extract<Item, { role: "cori" }>) => Extract<Item, { role: "cori" }>) =>
    setItems((all) => {
      const last = all[all.length - 1];
      if (!last || last.role !== "cori") return all;
      return [...all.slice(0, -1), fn(last)];
    });

  const updateProposal = (p: Proposal) =>
    setItems((all) =>
      all.map((it) =>
        it.role !== "cori"
          ? it
          : { ...it, parts: it.parts.map((pt) => (pt.kind === "proposal" && pt.proposal.id === p.id ? { ...pt, proposal: p } : pt)) },
      ),
    );

  async function send(text: string) {
    const message = text.trim();
    if (!message || busy) return;
    setDraft("");
    setBusy(true);
    setItems((all) => [...all, { role: "user", text: message }, { role: "cori", parts: [], pending: true, thinking: true }]);
    const ctrl = new AbortController();
    abort.current = ctrl;
    try {
      for await (const ev of streamChat(message, conversationId, ctrl.signal)) {
        switch (ev.type) {
          case "start":
            setConversationId(ev.conversation_id);
            break;
          case "thinking":
            updateLast((it) => ({ ...it, thinking: true }));
            break;
          case "text":
            updateLast((it) => {
              const parts = [...it.parts];
              const last = parts[parts.length - 1];
              if (last?.kind === "text") parts[parts.length - 1] = { kind: "text", text: last.text + ev.text };
              else parts.push({ kind: "text", text: ev.text });
              return { ...it, parts, thinking: false };
            });
            break;
          case "tool_call":
            updateLast((it) => ({ ...it, thinking: false, parts: [...it.parts, { kind: "tool", id: ev.id, name: ev.name, input: ev.input }] }));
            break;
          case "tool_result":
            updateLast((it) => {
              const exists = it.parts.some((p) => p.kind === "tool" && p.id === ev.id);
              const done = { kind: "tool" as const, id: ev.id, name: ev.name, input: undefined, ok: ev.ok, summary: ev.summary, result: ev.result };
              return {
                ...it,
                parts: exists
                  ? it.parts.map((p) => (p.kind === "tool" && p.id === ev.id ? { ...p, ok: ev.ok, summary: ev.summary, result: ev.result } : p))
                  : [...it.parts, done],
              };
            });
            break;
          case "proposal":
            updateLast((it) => ({ ...it, parts: [...it.parts, { kind: "proposal", proposal: ev.proposal }] }));
            break;
          case "error":
            updateLast((it) => ({ ...it, error: ev.message, thinking: false }));
            break;
          case "done":
            break;
        }
      }
    } catch (e) {
      if ((e as Error).name !== "AbortError") updateLast((it) => ({ ...it, error: (e as Error).message }));
    } finally {
      updateLast((it) => ({ ...it, pending: false, thinking: false }));
      setBusy(false);
      abort.current = null;
    }
  }

  const reset = () => {
    abort.current?.abort();
    setItems([]);
    setConversationId(null);
  };

  return (
    <section className="chat" aria-label="Chat with Cori">
      <header className="chat-head">
        <div className="cori-avatar" aria-hidden>
          C
        </div>
        <div>
          <div className="chat-title">Cori</div>
          <div className={`small ${ready ? "ok-text" : "warn-text"}`}>{busy ? "answering…" : ready ? "online" : "needs ANTHROPIC_API_KEY"}</div>
        </div>
        <button className="btn ghost small push-right" onClick={reset} disabled={!items.length}>
          New chat
        </button>
      </header>

      <div className="chat-scroll" ref={scroller}>
        {!items.length ? (
          <div className="chat-empty">
            <p>
              I'm Cori. Ask me where an invoice is, why it was routed to AP review, what failed, or what the agents do. I answer from the
              database and show you every lookup I make.
            </p>
            {!ready ? (
              <div className="notice notice-warn">
                Chat needs an Anthropic API key. Add <code>ANTHROPIC_API_KEY=…</code> to <code>.env</code> and restart the API. The map,
                activity and documents work without it.
              </div>
            ) : null}
            <div className="suggestions">
              {SUGGESTIONS.map((s) => (
                <button key={s} className="suggestion" onClick={() => void send(s)} disabled={busy}>
                  {s}
                </button>
              ))}
            </div>
          </div>
        ) : null}
        {items.map((it, i) =>
          it.role === "user" ? (
            <div key={i} className="msg msg-user">
              {it.text}
            </div>
          ) : (
            <div key={i} className="msg msg-cori">
              {it.parts.map((p, j) =>
                p.kind === "text" ? (
                  <div key={j} className="md">
                    <ReactMarkdown remarkPlugins={[remarkGfm]}>{p.text}</ReactMarkdown>
                  </div>
                ) : p.kind === "tool" ? (
                  <ToolChip key={j} part={p} />
                ) : (
                  <ProposalCard
                    key={j}
                    proposal={p.proposal}
                    conversationId={conversationId}
                    onUpdate={updateProposal}
                    onDone={(pr) => onActionDone((pr.result as { run_id?: string } | null)?.run_id ?? null)}
                  />
                ),
              )}
              {it.thinking && it.pending ? <div className="typing">Cori is thinking…</div> : null}
              {it.error ? <div className="notice notice-error">{it.error}</div> : null}
            </div>
          ),
        )}
      </div>

      <form
        className="chat-input"
        onSubmit={(e) => {
          e.preventDefault();
          void send(draft);
        }}
      >
        <textarea
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              void send(draft);
            }
          }}
          placeholder="Ask Cori…"
          rows={2}
          aria-label="Message to Cori"
        />
        <button className="btn primary" type="submit" disabled={busy || !draft.trim()}>
          Send
        </button>
      </form>
    </section>
  );
}
