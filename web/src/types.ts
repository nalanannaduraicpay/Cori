// Shapes returned by the Cori API (cori/api/console_routes.py and cori/api/routes.py).
// Timestamps are UTC without a zone ("2026-11-30T14:05:09"); amounts are strings.

export type Severity = "high" | "medium" | "low";
export type DocStatus = "UPLOADED" | "PARSED" | "EXTRACTED" | "REVIEWED" | "FAILED";
export type Decision = "AUTO_APPROVE" | "AP_REVIEW";

export interface Status {
  database: { backend: string; ok: boolean; error: string | null };
  extraction: { provider: string; model: string | null };
  ocr_engine: string;
  chat: { ready: boolean; model: string };
  warnings: string[];
  firms: { id: number; name: string }[];
  documents: Partial<Record<DocStatus, number>>;
  decisions: Partial<Record<Decision, number>>;
  waiting_for_review: { id: number; filename: string; uploaded_at: string }[];
  in_progress: { id: number; filename: string; uploaded_at: string; status: DocStatus }[];
  failed: { id: number; filename: string; uploaded_at: string; error: string | null }[];
}

export interface AgentRunStats {
  ok: number;
  error: number;
  last_finished_at?: string | null;
  last_status?: string | null;
  last_model?: string | null;
  last_document_id?: number | null;
  last_run_id?: string | null;
}

export interface AgentNode {
  id: string;
  label: string;
  stage: "contact" | "upload" | "review";
  kind: string;
  engine: string | null;
  summary: string;
  rules: string[];
  runs: AgentRunStats | null;
  flags_on_current_reviews: Partial<Record<Severity, number>>;
  ready: boolean | null;
}

export interface AgentEdge {
  source: string;
  target: string;
  kind: "flow" | "handoff" | "fanout" | "confirmed";
  label: string | null;
}

export interface AgentMap {
  nodes: AgentNode[];
  edges: AgentEdge[];
}

export interface AgentRunRow {
  id: number;
  run_id: string;
  run_kind: "upload" | "review";
  document_id: number | null;
  filename: string | null;
  agent: string;
  model: string | null;
  prompt_version: string | null;
  status: "OK" | "ERROR";
  error: string | null;
  started_at: string;
  finished_at: string | null;
  output?: unknown;
}

export interface RunSummary {
  run_id: string;
  run_kind: "upload" | "review";
  started_at: string;
  finished_at: string;
  last_id: number;
  documents: number;
  steps: number;
  errors: number;
}

export interface Activity {
  agent_runs: AgentRunRow[];
  runs: RunSummary[];
  server_time: string;
}

export interface RunDetail {
  run_id: string;
  run_kind: "upload" | "review";
  steps: AgentRunRow[];
  documents: {
    document_id: number;
    filename: string | null;
    review?: { id: number; decision: Decision; risk_score: number; confidence: number | null };
  }[];
}

export interface DocumentRow {
  id: number;
  firm_id: number;
  filename: string;
  status: DocStatus;
  uploaded_at: string;
  ocr_used: boolean | null;
  mean_confidence: number | null;
  error: string | null;
  review: { id: number; decision: Decision; risk_score: number; confidence: number | null; run_at: string } | null;
}

export interface ExtractedField {
  value: string | null;
  confidence: number;
  source_line: number | null;
  raw: string | null;
}

export interface Flag {
  id: number;
  agent: string;
  code: string;
  severity: Severity;
  message: string;
}

export interface SplitLine {
  matter_id: number;
  matter_number: string | null;
  matter_description: string | null;
  client_name: string | null;
  attorney_name: string | null;
  share: string;
  amount: string | null;
  currency: string | null;
  matter_currency: string | null;
  fx_required: boolean | null;
}

export interface Review {
  id: number;
  document_id: number;
  run_at: string;
  decision: Decision;
  risk_score: number;
  confidence: number | null;
  reasons_json: { severity: Severity; code: string; agent: string; message: string }[];
  approvers_json: { name: string | null; email: string | null; matter_number: string | null }[];
  flags: Flag[];
  splits: SplitLine[];
  vendor_name: string | null;
}

export interface DocumentDetail extends DocumentRow {
  extracted: (Record<string, ExtractedField> & { line_items?: unknown[]; self_checks?: unknown }) | null;
  pages: { page: number; needs_ocr: boolean; reasons: string[] }[];
  parse_engine: string | null;
  review: Review | null;
}

export interface Proposal {
  id: string;
  action: "send_to_cori" | "retry_document";
  label: string;
  document_ids: number[];
  reason: string;
  status: "pending" | "confirmed" | "failed" | "dismissed";
  result: unknown;
}

export type ChatEvent =
  | { type: "start"; conversation_id: string }
  | { type: "thinking" }
  | { type: "text"; text: string }
  | { type: "tool_call"; id: string; name: string; input: unknown }
  | { type: "tool_result"; id: string; name: string; ok: boolean; summary: string; result: unknown }
  | { type: "proposal"; proposal: Proposal }
  | { type: "done"; stop_reason: string }
  | { type: "error"; message: string };
