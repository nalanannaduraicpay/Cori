import { useRef, useState } from "react";
import { postJSON, uploadFiles } from "../api";
import type { DocumentRow, Status } from "../types";
import { decisionLabel, localTime, pct } from "../util";

interface Props {
  documents: DocumentRow[] | null;
  status: Status | null;
  onOpenDocument: (id: number) => void;
  onRunStarted: (runId: string) => void;
  onChanged: () => void;
}

const REVIEWABLE = new Set(["EXTRACTED", "REVIEWED"]);

export default function DocumentsPanel({ documents, status, onOpenDocument, onRunStarted, onChanged }: Props) {
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<{ text: string; error?: boolean } | null>(null);
  const [firmId, setFirmId] = useState<number | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  const firms = status?.firms ?? [];
  const firm = firmId ?? firms[0]?.id ?? null;
  const rows = documents ?? [];
  const pickedRows = rows.filter((d) => picked.has(d.id));
  const sendable = pickedRows.filter((d) => REVIEWABLE.has(d.status));
  const retryable = pickedRows.filter((d) => d.status === "FAILED");

  const toggle = (id: number) =>
    setPicked((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });

  async function run<T>(label: string, fn: () => Promise<T>, done: (r: T) => string) {
    setBusy(label);
    setMessage(null);
    try {
      setMessage({ text: done(await fn()) });
      setPicked(new Set());
    } catch (e) {
      setMessage({ text: (e as Error).message, error: true });
    } finally {
      setBusy(null);
      onChanged();
    }
  }

  const upload = (files: FileList | null) => {
    if (!files?.length || firm === null) return;
    void run(
      "Uploading and reading",
      () => uploadFiles(Array.from(files), firm),
      (r) =>
        r.documents
          .map((d) => `${d.filename}: ${d.status}${d.error ? ` (${d.error})` : ""}`)
          .join("\n"),
    );
    if (fileInput.current) fileInput.current.value = "";
  };

  const send = () =>
    run(
      "Cori is reviewing",
      () =>
        postJSON<{ run_id: string; results: { document_id: number; decision?: string; error?: string }[] }>("/cori/run", {
          document_ids: sendable.map((d) => d.id),
        }),
      (r) => {
        onRunStarted(r.run_id);
        return r.results
          .map((x) => `#${x.document_id}: ${x.error ? `error: ${x.error}` : decisionLabel(x.decision)}`)
          .join("\n");
      },
    );

  const retry = () =>
    run(
      "Retrying",
      async () => Promise.all(retryable.map((d) => postJSON<{ document_id: number; status: string; error: string | null }>(`/documents/${d.id}/retry`))),
      (r) => r.map((x) => `#${x.document_id}: ${x.status}${x.error ? ` (${x.error})` : ""}`).join("\n"),
    );

  return (
    <div className="documents">
      <div className="doc-actions">
        <label className="firm-pick">
          Firm
          <select value={firm ?? ""} onChange={(e) => setFirmId(Number(e.target.value))} disabled={!firms.length}>
            {firms.map((f) => (
              <option key={f.id} value={f.id}>
                {f.name}
              </option>
            ))}
          </select>
        </label>
        <input ref={fileInput} type="file" accept="application/pdf,.pdf" multiple hidden onChange={(e) => upload(e.target.files)} />
        <button className="btn" disabled={!!busy || firm === null} onClick={() => fileInput.current?.click()}>
          Upload PDFs
        </button>
        <button className="btn primary" disabled={!!busy || !sendable.length} onClick={send}>
          Send to Cori{sendable.length ? ` (${sendable.length})` : ""}
        </button>
        {retryable.length ? (
          <button className="btn" disabled={!!busy} onClick={retry}>
            Retry ({retryable.length})
          </button>
        ) : null}
      </div>
      {busy ? <div className="notice">{busy}…</div> : null}
      {message ? <pre className={`notice ${message.error ? "notice-error" : ""}`}>{message.text}</pre> : null}
      {!documents ? (
        <p className="muted pad">Loading…</p>
      ) : !rows.length ? (
        <p className="muted pad">No documents yet.</p>
      ) : (
        <table className="doc-table">
          <thead>
            <tr>
              <th aria-label="select" />
              <th>#</th>
              <th>File</th>
              <th>Status</th>
              <th>Decision</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((d) => (
              <tr key={d.id} className={picked.has(d.id) ? "row-picked" : ""}>
                <td>
                  <input type="checkbox" checked={picked.has(d.id)} onChange={() => toggle(d.id)} aria-label={`select ${d.filename}`} />
                </td>
                <td>{d.id}</td>
                <td>
                  <button className="link" onClick={() => onOpenDocument(d.id)} title={`Uploaded ${localTime(d.uploaded_at)}`}>
                    {d.filename}
                  </button>
                  {d.error ? <div className="err-text small">{d.error}</div> : null}
                </td>
                <td>
                  <span className={`status status-${d.status}`}>{d.status}</span>
                </td>
                <td>
                  {d.review ? (
                    <span className={`decision decision-${d.review.decision}`} title={`risk ${d.review.risk_score}, confidence ${pct(d.review.confidence)}`}>
                      {decisionLabel(d.review.decision)}
                      <span className="muted small"> · {d.review.risk_score}</span>
                    </span>
                  ) : (
                    <span className="muted">–</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
