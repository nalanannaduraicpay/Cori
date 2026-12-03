import { useMemo } from "react";
import type { AgentEdge, AgentMap as AgentMapData, AgentNode, RunDetail, Severity } from "../types";
import { ago, secondsBetween } from "../util";

const NODE_W = 166;
const NODE_H = 78;
const GAP_X = 14;
const ROW_H = 114;
const PAD = 20;
const CORI_W = 250;
const CORI_H = 76;
const RAIL = 46;
const RECENT_SECONDS = 20;

export const KIND_LABEL: Record<string, string> = {
  conversation: "Claude chat",
  llm: "LLM",
  mock: "mock LLM",
  ocr: "parser + OCR",
  orchestrator: "orchestrator",
  rules: "rules",
  step: "step",
};

interface Props {
  map: AgentMapData;
  run: RunDetail | null;
  serverTime: string | null;
  selected: string | null;
  onSelect: (id: string | null) => void;
  coriBusy: boolean;
}

interface Pos {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Ranks by longest path from the sources, so parallel agents share a row. */
function layout(nodes: AgentNode[], edges: AgentEdge[]) {
  const pipeline = nodes.filter((n) => n.stage !== "contact");
  const ids = new Set(pipeline.map((n) => n.id));
  const inner = edges.filter((e) => ids.has(e.source) && ids.has(e.target));
  const rank: Record<string, number> = Object.fromEntries(pipeline.map((n) => [n.id, 0]));
  for (let i = 0; i < pipeline.length; i++) {
    for (const e of inner) rank[e.target] = Math.max(rank[e.target], rank[e.source] + 1);
  }
  const rows: string[][] = [];
  for (const n of pipeline) (rows[rank[n.id]] ??= []).push(n.id);
  const widest = Math.max(...rows.map((r) => r.length), 1);
  const contentW = Math.max(widest * NODE_W + (widest - 1) * GAP_X, CORI_W);
  const width = PAD * 2 + contentW + RAIL;
  const cx = PAD + contentW / 2;
  const pos: Record<string, Pos> = {};
  const cori = nodes.find((n) => n.stage === "contact");
  if (cori) pos[cori.id] = { x: cx - CORI_W / 2, y: PAD, w: CORI_W, h: CORI_H };
  const top = PAD + CORI_H + 50;
  rows.forEach((row, r) => {
    const rowW = row.length * NODE_W + (row.length - 1) * GAP_X;
    row.forEach((id, i) => {
      pos[id] = { x: cx - rowW / 2 + i * (NODE_W + GAP_X), y: top + r * ROW_H, w: NODE_W, h: NODE_H };
    });
  });
  const height = top + rows.length * ROW_H - (ROW_H - NODE_H) + PAD;
  const bands = (["upload", "review"] as const)
    .map((stage) => {
      const ys = pipeline.filter((n) => n.stage === stage).map((n) => pos[n.id].y);
      if (!ys.length) return null;
      return { stage, y: Math.min(...ys) - 26, h: Math.max(...ys) - Math.min(...ys) + NODE_H + 34 };
    })
    .filter(Boolean) as { stage: string; y: number; h: number }[];
  return { pos, width, height, contentW, bands };
}

function roundedPath(points: [number, number][], r: number): string {
  let d = `M ${points[0][0]} ${points[0][1]}`;
  for (let i = 1; i < points.length - 1; i++) {
    const [px, py] = points[i - 1];
    const [x, y] = points[i];
    const [nx, ny] = points[i + 1];
    const inLen = Math.hypot(x - px, y - py);
    const outLen = Math.hypot(nx - x, ny - y);
    const a = Math.min(r, inLen / 2, outLen / 2);
    d += ` L ${x - ((x - px) / inLen) * a} ${y - ((y - py) / inLen) * a}`;
    d += ` Q ${x} ${y} ${x + ((nx - x) / outLen) * a} ${y + ((ny - y) / outLen) * a}`;
  }
  const last = points[points.length - 1];
  return `${d} L ${last[0]} ${last[1]}`;
}

function edgePath(e: AgentEdge, pos: Record<string, Pos>, railX: number) {
  const s = pos[e.source];
  const t = pos[e.target];
  if (!s || !t) return null;
  if (e.kind === "confirmed") {
    // Cori sits above the pipeline; its edge runs down the right-hand rail so it never crosses an agent.
    const sy = s.y + s.h / 2;
    const ty = t.y + t.h / 2;
    const d = roundedPath(
      [
        [s.x + s.w, sy],
        [railX, sy],
        [railX, ty],
        [t.x + t.w + 2, ty],
      ],
      14,
    );
    return { d, lx: railX, ly: (sy + ty) / 2 };
  }
  const sx = s.x + s.w / 2;
  const sy = s.y + s.h;
  const tx = t.x + t.w / 2;
  const ty = t.y - 2;
  const dy = (ty - sy) / 2;
  return { d: `M ${sx} ${sy} C ${sx} ${sy + dy} ${tx} ${ty - dy} ${tx} ${ty}`, lx: (sx + tx) / 2, ly: (sy + ty) / 2 };
}

interface RunState {
  ok: number;
  error: number;
  flags: Partial<Record<Severity, number>>;
}

function runStates(run: RunDetail | null): Record<string, RunState> {
  const out: Record<string, RunState> = {};
  if (!run) return out;
  for (const step of run.steps) {
    const s = (out[step.agent] ??= { ok: 0, error: 0, flags: {} });
    if (step.status === "OK") s.ok++;
    else s.error++;
    const flags = (step.output as { flags?: { severity: Severity }[] } | null)?.flags;
    if (Array.isArray(flags)) for (const f of flags) s.flags[f.severity] = (s.flags[f.severity] ?? 0) + 1;
  }
  return out;
}

/** The extraction agent's provider can change in .env; say so when its last run used a different one. */
export function modelMismatch(node: AgentNode): boolean {
  const last = node.runs?.last_model;
  if (!last || node.id !== "extraction") return false;
  const lastProvider = last.split(":")[0];
  return (node.kind === "llm" && lastProvider !== "anthropic") || (node.kind === "mock" && lastProvider !== "mock");
}

function FlagChips({ flags }: { flags: Partial<Record<Severity, number>> }) {
  const order: Severity[] = ["high", "medium", "low"];
  const shown = order.filter((s) => flags[s]);
  if (!shown.length) return null;
  return (
    <span className="flag-chips">
      {shown.map((s) => (
        <span key={s} className={`sev sev-${s}`}>
          {flags[s]} {s}
        </span>
      ))}
    </span>
  );
}

function NodeBody({
  node,
  run,
  state,
  serverTime,
  coriBusy,
}: {
  node: AgentNode;
  run: RunDetail | null;
  state: RunState | undefined;
  serverTime: string | null;
  coriBusy: boolean;
}) {
  if (node.stage === "contact") {
    return (
      <div className="node-body cori-body">
        <div className="cori-avatar" aria-hidden>
          C
        </div>
        <div className="cori-text">
          <div className="node-title">{node.label}</div>
          <div className="node-line">Your contact for the agents</div>
          <div className={`node-line ${node.ready ? "ok-text" : "warn-text"}`}>
            {coriBusy ? "answering…" : node.ready ? "ready to chat" : "needs ANTHROPIC_API_KEY"}
          </div>
        </div>
      </div>
    );
  }
  const stats = node.runs ?? { ok: 0, error: 0 };
  return (
    <div className="node-body">
      <div className="node-head">
        <span className="node-title">{node.label}</span>
        <span className={`kind kind-${node.kind}`}>{KIND_LABEL[node.kind] ?? node.kind}</span>
      </div>
      {run ? (
        <div className="node-line">
          {!state ? (
            <span className="muted">not in this run</span>
          ) : state.error ? (
            <span className="err-text">
              ✗ {state.error} error{state.error > 1 ? "s" : ""}
              {state.ok ? `, ${state.ok} ok` : ""}
            </span>
          ) : (
            <span className="ok-text">✓ ran ×{state.ok}</span>
          )}
        </div>
      ) : (
        <div className="node-line">
          {stats.ok + stats.error === 0 ? (
            <span className="muted">never run</span>
          ) : (
            <>
              {stats.ok + stats.error} run{stats.ok + stats.error === 1 ? "" : "s"}
              {stats.error ? <span className="err-text"> · {stats.error} failed</span> : null}
              <span className="muted"> · {ago(stats.last_finished_at, serverTime)}</span>
            </>
          )}
        </div>
      )}
      <div className="node-line">
        {!run && modelMismatch(node) ? (
          <span className="warn-text" title={`Configured now: ${node.engine}. Last run used: ${stats.last_model}.`}>
            last run used {stats.last_model?.split(":")[0]}
          </span>
        ) : (
          <FlagChips flags={run ? (state?.flags ?? {}) : node.flags_on_current_reviews} />
        )}
      </div>
    </div>
  );
}

export default function AgentMap({ map, run, serverTime, selected, onSelect, coriBusy }: Props) {
  const { pos, width, height, contentW, bands } = useMemo(() => layout(map.nodes, map.edges), [map]);
  const states = useMemo(() => runStates(run), [run]);
  const railX = PAD + contentW + RAIL / 2 + 4;

  return (
    <svg
      className="agent-map"
      viewBox={`0 0 ${width} ${height}`}
      style={{ maxWidth: width }}
      role="img"
      aria-label="Cori and the agents it runs"
      onClick={() => onSelect(null)}
    >
      <defs>
        {["flow", "handoff", "fanout", "confirmed"].map((k) => (
          <marker key={k} id={`arrow-${k}`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M 0 0 L 10 5 L 0 10 z" className={`arrow arrow-${k}`} />
          </marker>
        ))}
      </defs>

      {bands.map((b) => (
        <g key={b.stage}>
          <rect className="band" x={PAD - 10} y={b.y} width={contentW + 20} height={b.h} rx={12} />
          <text className="band-label" x={PAD} y={b.y + 15}>
            {b.stage === "upload" ? "UPLOAD · each file, when it is uploaded" : "REVIEW · when documents are sent to Cori"}
          </text>
        </g>
      ))}

      {map.edges.map((e) => {
        const p = edgePath(e, pos, railX);
        if (!p) return null;
        const active = run ? Boolean(states[e.source] && states[e.target]) : true;
        return (
          <g key={`${e.source}-${e.target}`} className={`edge edge-${e.kind} ${active ? "" : "edge-dim"}`}>
            <path d={p.d} markerEnd={`url(#arrow-${e.kind})`} />
            {e.label ? (
              <text
                x={p.lx + (e.kind === "confirmed" ? -8 : 10)}
                y={p.ly + 4}
                textAnchor={e.kind === "confirmed" ? "end" : "start"}
                className="edge-label"
              >
                {e.label}
              </text>
            ) : null}
          </g>
        );
      })}

      {map.nodes.map((n) => {
        const p = pos[n.id];
        if (!p) return null;
        const state = states[n.id];
        const since = secondsBetween(n.runs?.last_finished_at, serverTime);
        const recent = !run && since !== null && since <= RECENT_SECONDS;
        const cls = [
          "node",
          `node-${n.stage}`,
          selected === n.id ? "node-selected" : "",
          run && !state && n.stage !== "contact" ? "node-dim" : "",
          run && state?.error ? "node-error" : "",
          run && state && !state.error ? "node-ok" : "",
          recent ? "node-recent" : "",
          n.stage === "contact" && coriBusy ? "node-busy" : "",
        ].join(" ");
        return (
          <foreignObject key={n.id} x={p.x} y={p.y} width={p.w} height={p.h}>
            <button
              type="button"
              className={cls}
              onClick={(ev) => {
                ev.stopPropagation();
                onSelect(selected === n.id ? null : n.id);
              }}
              title={n.summary}
            >
              <NodeBody node={n} run={run} state={state} serverTime={serverTime} coriBusy={coriBusy} />
            </button>
          </foreignObject>
        );
      })}
    </svg>
  );
}
