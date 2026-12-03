import { useEffect, useState } from "react";
import { getJSON, REVIEW_SCREEN_URL } from "../api";
import type { AgentRunRow, DocumentDetail, ExtractedField } from "../types";
import { decisionLabel, duration, localTime, pct, shortRun } from "../util";
import { JsonView } from "./Inspector";

const FIELDS: [string, string][] = [
  ["vendor_name", "Vendor"],
  ["invoice_number", "Invoice number"],
  ["invoice_date", "Invoice date"],
  ["currency", "Currency"],
  ["your_ref", "Your Ref"],
  ["subtotal", "Subtotal"],
  ["tax", "Tax"],
  ["total", "Total"],
  ["iban", "IBAN"],
  ["swift", "SWIFT/BIC"],
];

interface Props {
  documentId: number;
  refreshKey: number;
  onClose: () => void;
  onSelectRun: (runId: string) => void;
}

export default function DocumentDrawer({ documentId, refreshKey, onClose, onSelectRun }: Props) {
  const [doc, setDoc] = useState<DocumentDetail | null>(null);
  const [runs, setRuns] = useState<AgentRunRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const ctrl = new AbortController();
    Promise.all([
      getJSON<DocumentDetail>(`/documents/${documentId}`, ctrl.signal),
      getJSON<{ runs: (AgentRunRow & { output_json: unknown })[] }>(`/documents/${documentId}/runs`, ctrl.signal),
    ])
      .then(([d, r]) => {
        setDoc(d);
        setRuns(r.runs.map((x) => ({ ...x, output: x.output_json, run_kind: x.run_id.startsWith("upload-") ? "upload" : "review" })));
        setError(null);
      })
      .catch((e) => {
        if ((e as Error).name !== "AbortError") setError((e as Error).message);
      });
    return () => ctrl.abort();
  }, [documentId, refreshKey]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const byRun = new Map<string, AgentRunRow[]>();
  for (const r of runs ?? []) byRun.set(r.run_id, [...(byRun.get(r.run_id) ?? []), r]);
  const review = doc?.review;

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <aside className="drawer" onClick={(e) => e.stopPropagation()} aria-label={`Document ${documentId}`}>
        <div className="drawer-head">
          <div>
            <h3>
              #{documentId} {doc?.filename ?? ""}
            </h3>
            {doc ? (
              <div className="muted small">
                <span className={`status status-${doc.status}`}>{doc.status}</span> · uploaded {localTime(doc.uploaded_at)}
                {doc.ocr_used ? " · OCR used" : ""} · {doc.parse_engine ?? ""}
              </div>
            ) : null}
          </div>
          <div className="drawer-tools">
            <a className="btn ghost small" href={`/documents/${documentId}/file`} target="_blank" rel="noreferrer">
              PDF
            </a>
            <a className="btn ghost small" href={REVIEW_SCREEN_URL} target="_blank" rel="noreferrer" title="Field-by-field review and Correct Cori">
              Review screen
            </a>
            <button className="btn ghost small" onClick={onClose} aria-label="Close">
              ✕
            </button>
          </div>
        </div>

        {error ? <p className="err-text">{error}</p> : null}
        {!doc ? (
          <p className="muted">Loading…</p>
        ) : (
          <>
            {doc.error ? <div className="notice notice-error">{doc.error}</div> : null}

            <section>
              <h4>Latest review</h4>
              {!review ? (
                <p className="muted">Not reviewed yet{doc.status === "EXTRACTED" ? " — select it under Documents and Send to Cori." : "."}</p>
              ) : (
                <>
                  <div className="review-line">
                    <span className={`decision big decision-${review.decision}`}>{decisionLabel(review.decision)}</span>
                    <span>risk {review.risk_score}</span>
                    <span>confidence {pct(review.confidence)}</span>
                    <span className="muted small">{localTime(review.run_at)}</span>
                  </div>
                  {review.vendor_name ? <p className="small">Matched vendor: {review.vendor_name}</p> : <p className="small warn-text">No vendor matched in the vendor master.</p>}
                  {review.reasons_json?.length ? (
                    <ul className="reasons">
                      {review.reasons_json.map((r, i) => (
                        <li key={i}>
                          <span className={`sev sev-${r.severity}`}>{r.severity}</span> <b>{r.agent}</b> · {r.message}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="ok-text small">No flags.</p>
                  )}
                  {review.splits?.length ? (
                    <table className="mini-table">
                      <thead>
                        <tr>
                          <th>Matter</th>
                          <th>Share</th>
                          <th>Amount</th>
                          <th>Attorney</th>
                        </tr>
                      </thead>
                      <tbody>
                        {review.splits.map((s, i) => (
                          <tr key={i}>
                            <td title={s.matter_description ?? ""}>
                              {s.matter_number} <span className="muted small">{s.client_name}</span>
                            </td>
                            <td>{pct(Number(s.share))}</td>
                            <td>
                              {s.amount} {s.currency}
                              {s.fx_required ? <span className="warn-text small"> FX→{s.matter_currency}</span> : null}
                            </td>
                            <td>{s.attorney_name}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : null}
                </>
              )}
            </section>

            {doc.extracted ? (
              <section>
                <h4>Fields read</h4>
                <table className="mini-table">
                  <thead>
                    <tr>
                      <th>Field</th>
                      <th>Value</th>
                      <th>Confidence</th>
                      <th>Line</th>
                    </tr>
                  </thead>
                  <tbody>
                    {FIELDS.map(([key, label]) => {
                      const f = doc.extracted?.[key] as ExtractedField | undefined;
                      return (
                        <tr key={key}>
                          <td>{label}</td>
                          <td>{f?.value ?? <span className="muted">not found</span>}</td>
                          <td className={f && f.value !== null && f.confidence < 0.85 ? "warn-text" : ""}>{f && f.value !== null ? pct(f.confidence) : "–"}</td>
                          <td>{f?.source_line ?? "–"}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
                <JsonView value={doc.extracted.self_checks} label="Self-checks" />
              </section>
            ) : null}

            <section>
              <h4>Agent trace</h4>
              {!runs?.length ? (
                <p className="muted">No agent has run on this document.</p>
              ) : (
                [...byRun.entries()].map(([runId, steps]) => (
                  <div key={runId} className="trace-run">
                    <div className="trace-head">
                      <b>{steps[0].run_kind === "upload" ? "Upload" : "Review"}</b>
                      <span className="muted small">
                        run {shortRun(runId)} · {localTime(steps[0].started_at)}
                      </span>
                      <button className="link small" onClick={() => onSelectRun(runId)}>
                        show on map
                      </button>
                    </div>
                    <ol className="trace-steps">
                      {steps.map((s) => (
                        <li key={s.id} className={s.status === "ERROR" ? "step-error" : ""}>
                          <span className={s.status === "OK" ? "ok-text" : "err-text"}>{s.status === "OK" ? "✓" : "✗"}</span> {s.agent}
                          <span className="muted small"> · {duration(s.started_at, s.finished_at)}{s.model ? ` · ${s.model}` : ""}</span>
                          {s.error ? <div className="err-text small">{s.error}</div> : null}
                          <JsonView value={s.output} />
                        </li>
                      ))}
                    </ol>
                  </div>
                ))
              )}
            </section>
          </>
        )}
      </aside>
    </div>
  );
}
