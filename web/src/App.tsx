import { useCallback, useEffect, useState } from "react";
import { getJSON } from "./api";
import ActivityPanel from "./components/ActivityPanel";
import AgentMap from "./components/AgentMap";
import ChatPanel from "./components/ChatPanel";
import DocumentDrawer from "./components/DocumentDrawer";
import DocumentsPanel from "./components/DocumentsPanel";
import Inspector from "./components/Inspector";
import type { Activity, AgentMap as AgentMapData, DocumentRow, RunDetail, Status } from "./types";
import { decisionLabel, shortRun, usePolling } from "./util";

const POLL_MS = 3000;

/** #run=<run id>&node=<agent>&doc=<document id>: what is selected, so a view can be linked to. */
function readHash() {
  const p = new URLSearchParams(window.location.hash.slice(1));
  const doc = Number(p.get("doc"));
  return { run: p.get("run"), node: p.get("node"), doc: Number.isInteger(doc) && doc > 0 ? doc : null };
}

function writeHash(run: string | null, node: string | null, doc: number | null) {
  const p = new URLSearchParams();
  if (run) p.set("run", run);
  if (node) p.set("node", node);
  if (doc !== null) p.set("doc", String(doc));
  const next = p.toString();
  if (next !== window.location.hash.slice(1)) history.replaceState(null, "", next ? `#${next}` : window.location.pathname);
}

function Header({ status, offline }: { status: Status | null; offline: string | null }) {
  const docs = status?.documents ?? {};
  const total = Object.values(docs).reduce((a, b) => a + (b ?? 0), 0);
  return (
    <header className="topbar">
      <div className="brand">
        <span className="brand-mark" aria-hidden>
          C
        </span>
        <span>Cori Console</span>
      </div>
      {status ? (
        <div className="chips">
          <span className={`chip ${status.database.ok ? "" : "chip-bad"}`} title={status.database.error ?? ""}>
            DB {status.database.backend} {status.database.ok ? "✓" : "✗"}
          </span>
          <span className="chip" title="Extraction agent provider (LLM_PROVIDER)">
            Extraction: {status.extraction.provider}
            {status.extraction.model ? ` · ${status.extraction.model}` : ""}
          </span>
          <span className="chip">OCR: {status.ocr_engine}</span>
          <span className={`chip ${status.chat.ready ? "" : "chip-warn"}`}>Chat: {status.chat.ready ? "ready" : "no API key"}</span>
          <span className="chip chip-quiet">
            {total} documents
            {(["EXTRACTED", "FAILED"] as const).map((s) =>
              docs[s] ? (
                <span key={s} className={s === "FAILED" ? "err-text" : "warn-text"}>
                  {" "}
                  · {docs[s]} {s === "EXTRACTED" ? "waiting" : "failed"}
                </span>
              ) : null,
            )}
          </span>
          {(["AUTO_APPROVE", "AP_REVIEW"] as const).map((d) => (
            <span key={d} className={`chip decision-chip decision-${d}`}>
              {decisionLabel(d)}: {status.decisions[d] ?? 0}
            </span>
          ))}
        </div>
      ) : null}
      {offline ? <div className="banner banner-error">Cannot reach the Cori API: {offline}. Is uvicorn running on port 8000?</div> : null}
      {status?.warnings.length ? (
        <div className="banner banner-warn">
          {status.warnings.map((w) => (
            <div key={w}>{w}</div>
          ))}
        </div>
      ) : null}
    </header>
  );
}

export default function App() {
  const [status, setStatus] = useState<Status | null>(null);
  const [map, setMap] = useState<AgentMapData | null>(null);
  const [activity, setActivity] = useState<Activity | null>(null);
  const [documents, setDocuments] = useState<DocumentRow[] | null>(null);
  const [offline, setOffline] = useState<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<string | null>(() => readHash().run);
  const [runDetail, setRunDetail] = useState<RunDetail | null>(null);
  const [selectedNode, setSelectedNode] = useState<string | null>(() => readHash().node);
  const [tab, setTab] = useState<"activity" | "documents">("activity");
  const [openDoc, setOpenDoc] = useState<number | null>(() => readHash().doc);
  const [coriBusy, setCoriBusy] = useState(false);
  const [tick, setTick] = useState(0);

  const refresh = useCallback(async () => {
    try {
      const [s, m, a, d] = await Promise.all([
        getJSON<Status>("/cori/status"),
        getJSON<AgentMapData>("/cori/agents"),
        getJSON<Activity>("/cori/activity?limit=150"),
        getJSON<{ documents: DocumentRow[] }>("/documents"),
      ]);
      setStatus(s);
      setMap(m);
      setActivity(a);
      setDocuments(d.documents);
      setOffline(null);
      setTick((t) => t + 1);
    } catch (e) {
      setOffline((e as Error).message);
    }
  }, []);

  usePolling(refresh, POLL_MS);

  useEffect(() => writeHash(selectedRun, selectedNode, openDoc), [selectedRun, selectedNode, openDoc]);

  // The selected run is fetched again on every refresh, so a run that is still going fills in as agents finish.
  useEffect(() => {
    if (!selectedRun) {
      setRunDetail(null);
      return;
    }
    const ctrl = new AbortController();
    getJSON<RunDetail>(`/cori/runs/${selectedRun}`, ctrl.signal)
      .then(setRunDetail)
      .catch((e) => {
        if ((e as Error).name !== "AbortError") setRunDetail(null);
      });
    return () => ctrl.abort();
  }, [selectedRun, tick]);

  const selectRun = useCallback((runId: string | null) => {
    setSelectedRun(runId);
  }, []);

  const onActionDone = useCallback(
    (runId: string | null) => {
      if (runId) setSelectedRun(runId);
      void refresh();
    },
    [refresh],
  );

  const node = map?.nodes.find((n) => n.id === selectedNode) ?? null;

  return (
    <div className="app">
      <Header status={status} offline={offline} />
      <main className="layout">
        <ChatPanel ready={status?.chat.ready ?? false} onBusyChange={setCoriBusy} onActionDone={onActionDone} />

        <section className="center" aria-label="Agent map">
          <div className="panel-head">
            <h2>Cori and its agents</h2>
            {selectedRun ? (
              <span className="run-badge">
                Replaying {runDetail?.run_kind ?? ""} run {shortRun(selectedRun)}
                <button className="link small" onClick={() => setSelectedRun(null)}>
                  back to live
                </button>
              </span>
            ) : (
              <span className="live-badge">
                <span className="live-dot" aria-hidden /> Live · all runs
              </span>
            )}
          </div>
          <div className="center-body">
          <div className="map-col">
          <div className="map-wrap">
            {map ? (
              <AgentMap
                map={map}
                run={selectedRun ? runDetail : null}
                serverTime={activity?.server_time ?? null}
                selected={selectedNode}
                onSelect={setSelectedNode}
                coriBusy={coriBusy}
              />
            ) : (
              <p className="muted pad">Loading the agent map…</p>
            )}
          </div>
          <div className="legend">
            <span><i className="lg lg-flow" /> runs next</span>
            <span><i className="lg lg-handoff" /> waits for Send to Cori</span>
            <span><i className="lg lg-confirmed" /> Cori proposes, you confirm</span>
            <span className="sev sev-high">high</span>
            <span className="sev sev-medium">medium</span>
            <span className="sev sev-low">low</span>
            <span className="muted">flags on current reviews</span>
          </div>
          </div>
          <Inspector
            node={node}
            run={selectedRun ? runDetail : null}
            serverTime={activity?.server_time ?? null}
            onOpenDocument={setOpenDoc}
            onSelectRun={selectRun}
          />
          </div>
        </section>

        <aside className="side">
          <div className="tabs" role="tablist">
            <button role="tab" aria-selected={tab === "activity"} className={tab === "activity" ? "tab active" : "tab"} onClick={() => setTab("activity")}>
              Activity
            </button>
            <button role="tab" aria-selected={tab === "documents"} className={tab === "documents" ? "tab active" : "tab"} onClick={() => setTab("documents")}>
              Documents{documents ? ` (${documents.length})` : ""}
            </button>
          </div>
          <div className="side-body">
            {tab === "activity" ? (
              <ActivityPanel activity={activity} selectedRun={selectedRun} onSelectRun={selectRun} onOpenDocument={setOpenDoc} />
            ) : (
              <DocumentsPanel
                documents={documents}
                status={status}
                onOpenDocument={setOpenDoc}
                onRunStarted={(id) => setSelectedRun(id)}
                onChanged={() => void refresh()}
              />
            )}
          </div>
        </aside>
      </main>
      {openDoc !== null ? (
        <DocumentDrawer
          documentId={openDoc}
          refreshKey={tick}
          onClose={() => setOpenDoc(null)}
          onSelectRun={(id) => {
            setSelectedRun(id);
            setOpenDoc(null);
          }}
        />
      ) : null}
    </div>
  );
}
