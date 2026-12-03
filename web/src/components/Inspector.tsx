import type { AgentNode, RunDetail } from "../types";
import { ago, decisionLabel, duration, localTime, pct, shortRun } from "../util";
import { KIND_LABEL, modelMismatch } from "./AgentMap";

export function JsonView({ value, label = "Output" }: { value: unknown; label?: string }) {
  if (value === null || value === undefined) return null;
  return (
    <details className="json">
      <summary>{label}</summary>
      <pre>{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}

interface Props {
  node: AgentNode | null;
  run: RunDetail | null;
  serverTime: string | null;
  onOpenDocument: (id: number) => void;
  onSelectRun: (runId: string | null) => void;
}

function RunSteps({ node, run, onOpenDocument }: { node: AgentNode; run: RunDetail; onOpenDocument: (id: number) => void }) {
  const steps = run.steps.filter((s) => s.agent === node.id);
  if (!steps.length) return <p className="muted">{node.label} did not run in this run.</p>;
  return (
    <ul className="step-list">
      {steps.map((s) => (
        <li key={s.id} className={s.status === "ERROR" ? "step-error" : ""}>
          <div className="step-head">
            <span className={s.status === "OK" ? "ok-text" : "err-text"}>{s.status === "OK" ? "✓" : "✗"}</span>
            {s.document_id !== null ? (
              <button className="link" onClick={() => onOpenDocument(s.document_id!)}>
                #{s.document_id} {s.filename}
              </button>
            ) : (
              <span>whole run</span>
            )}
            <span className="muted">{duration(s.started_at, s.finished_at)}</span>
          </div>
          {s.model ? <div className="muted small">model: {s.model}</div> : null}
          {s.error ? <div className="err-text small">{s.error}</div> : null}
          <JsonView value={s.output} />
        </li>
      ))}
    </ul>
  );
}

export default function Inspector({ node, run, serverTime, onOpenDocument, onSelectRun }: Props) {
  if (node) {
    const stats = node.runs;
    return (
      <div className="inspector">
        <div className="inspector-head">
          <h3>{node.label}</h3>
          <span className={`kind kind-${node.kind}`}>{KIND_LABEL[node.kind] ?? node.kind}</span>
        </div>
        <p>{node.summary}</p>
        <dl className="facts">
          <dt>Configured now</dt>
          <dd>{node.engine ?? "–"}</dd>
          {stats ? (
            <>
              <dt>Runs (all time)</dt>
              <dd>
                {stats.ok} ok{stats.error ? <span className="err-text">, {stats.error} failed</span> : null}
              </dd>
              <dt>Last ran</dt>
              <dd title={localTime(stats.last_finished_at)}>
                {stats.last_finished_at ? `${ago(stats.last_finished_at, serverTime)} (${localTime(stats.last_finished_at)})` : "never"}
                {stats.last_status === "ERROR" ? <span className="err-text"> · failed</span> : null}
              </dd>
              {stats.last_model ? (
                <>
                  <dt>Last run used</dt>
                  <dd className={modelMismatch(node) ? "warn-text" : ""}>
                    {stats.last_model}
                    {modelMismatch(node) ? " — not what is configured now; the next upload uses the configured engine" : ""}
                  </dd>
                </>
              ) : null}
              {stats.last_document_id ? (
                <>
                  <dt>Last document</dt>
                  <dd>
                    <button className="link" onClick={() => onOpenDocument(stats.last_document_id!)}>
                      document {stats.last_document_id}
                    </button>
                  </dd>
                </>
              ) : null}
              {stats.last_run_id ? (
                <>
                  <dt>Last run</dt>
                  <dd>
                    <button className="link" onClick={() => onSelectRun(stats.last_run_id!)}>
                      show run {shortRun(stats.last_run_id)} on the map
                    </button>
                  </dd>
                </>
              ) : null}
            </>
          ) : null}
        </dl>
        {node.rules.length ? (
          <>
            <h4>Rules it applies</h4>
            <ul className="rules">
              {node.rules.map((r) => (
                <li key={r}>{r}</li>
              ))}
            </ul>
          </>
        ) : null}
        {run ? (
          <>
            <h4>
              In run {shortRun(run.run_id)} ({run.run_kind})
            </h4>
            <RunSteps node={node} run={run} onOpenDocument={onOpenDocument} />
          </>
        ) : null}
      </div>
    );
  }

  if (run) {
    const first = run.steps[0];
    const last = run.steps[run.steps.length - 1];
    const errors = run.steps.filter((s) => s.status === "ERROR");
    return (
      <div className="inspector">
        <div className="inspector-head">
          <h3>
            {run.run_kind === "upload" ? "Upload" : "Review run"} {shortRun(run.run_id)}
          </h3>
          <button className="btn ghost small" onClick={() => onSelectRun(null)}>
            Back to live view
          </button>
        </div>
        <dl className="facts">
          <dt>Started</dt>
          <dd>{localTime(first?.started_at)}</dd>
          <dt>Took</dt>
          <dd>{duration(first?.started_at, last?.finished_at)}</dd>
          <dt>Steps</dt>
          <dd>
            {run.steps.length}
            {errors.length ? <span className="err-text"> · {errors.length} failed</span> : <span className="ok-text"> · none failed</span>}
          </dd>
        </dl>
        <h4>Documents</h4>
        <ul className="doc-outcomes">
          {run.documents.map((d) => (
            <li key={d.document_id}>
              <button className="link" onClick={() => onOpenDocument(d.document_id)}>
                #{d.document_id} {d.filename}
              </button>
              {d.review ? (
                <span className={`decision decision-${d.review.decision}`}>
                  {decisionLabel(d.review.decision)} · risk {d.review.risk_score} · {pct(d.review.confidence)}
                </span>
              ) : run.run_kind === "review" ? (
                <span className="err-text">no review saved</span>
              ) : null}
            </li>
          ))}
        </ul>
        {errors.length ? (
          <>
            <h4>Errors</h4>
            <ul className="step-list">
              {errors.map((s) => (
                <li key={s.id} className="step-error">
                  <b>{s.agent}</b> {s.document_id !== null ? `on #${s.document_id}` : ""}: {s.error}
                </li>
              ))}
            </ul>
          </>
        ) : null}
        <p className="muted small">Click an agent on the map to see what it produced in this run.</p>
      </div>
    );
  }

  return (
    <div className="inspector">
      <h3>How to read the map</h3>
      <ul className="rules">
        <li>Every box is an agent or step. Counts and times come from the audit table (cori_agent_runs); a box glows for {20} s after it finishes.</li>
        <li>The review section is drawn from the live LangGraph graph, so it always matches the code that runs.</li>
        <li>Flag counts are the flags each agent raised on the current (latest) review of every document.</li>
        <li>Pick a run under Activity to replay it: each agent shows whether it ran, failed, and what it found.</li>
        <li>Click any agent for its rules (with today's thresholds from config.yaml) and its last run.</li>
      </ul>
    </div>
  );
}
