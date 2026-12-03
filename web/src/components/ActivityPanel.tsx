import type { Activity } from "../types";
import { ago, duration, localTime, shortRun } from "../util";

interface Props {
  activity: Activity | null;
  selectedRun: string | null;
  onSelectRun: (runId: string | null) => void;
  onOpenDocument: (id: number) => void;
}

export default function ActivityPanel({ activity, selectedRun, onSelectRun, onOpenDocument }: Props) {
  if (!activity) return <p className="muted pad">Loading…</p>;
  const fileOfRun = new Map<string, string>();
  for (const r of activity.agent_runs) if (r.filename && !fileOfRun.has(r.run_id)) fileOfRun.set(r.run_id, r.filename);

  return (
    <div className="activity">
      <h4 className="section-title">Runs</h4>
      {activity.runs.length === 0 ? <p className="muted">No runs yet. Upload an invoice to start.</p> : null}
      <ul className="run-list">
        {activity.runs.map((r) => (
          <li key={r.run_id}>
            <button
              className={`run ${selectedRun === r.run_id ? "run-selected" : ""}`}
              onClick={() => onSelectRun(selectedRun === r.run_id ? null : r.run_id)}
              title={`Started ${localTime(r.started_at)}`}
            >
              <span className={`run-kind run-kind-${r.run_kind}`}>{r.run_kind === "upload" ? "Upload" : "Review"}</span>
              <span className="run-main">
                <span className="run-title">
                  {r.run_kind === "upload"
                    ? (fileOfRun.get(r.run_id) ?? `run ${shortRun(r.run_id)}`)
                    : `${r.documents} document${r.documents === 1 ? "" : "s"} · run ${shortRun(r.run_id)}`}
                </span>
                <span className="run-meta">
                  {r.steps} steps · {duration(r.started_at, r.finished_at)}
                  {r.errors ? <span className="err-text"> · {r.errors} failed</span> : null}
                </span>
              </span>
              <span className="muted small">{ago(r.finished_at, activity.server_time)}</span>
            </button>
          </li>
        ))}
      </ul>

      <h4 className="section-title">Latest agent steps</h4>
      <ul className="step-feed">
        {activity.agent_runs.slice(0, 40).map((s) => (
          <li key={s.id} className={s.status === "ERROR" ? "step-error" : ""}>
            <span className={s.status === "OK" ? "ok-text" : "err-text"}>{s.status === "OK" ? "✓" : "✗"}</span>
            <span className="step-agent">{s.agent}</span>
            {s.document_id !== null ? (
              <button className="link small" onClick={() => onOpenDocument(s.document_id!)} title={s.filename ?? ""}>
                #{s.document_id}
              </button>
            ) : (
              <span className="muted small">batch</span>
            )}
            <span className="muted small step-when" title={localTime(s.finished_at)}>
              {ago(s.finished_at, activity.server_time)}
            </span>
            {s.error ? <div className="err-text small step-err">{s.error}</div> : null}
          </li>
        ))}
      </ul>
    </div>
  );
}
