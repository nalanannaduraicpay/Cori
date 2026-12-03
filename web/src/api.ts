import type { ChatEvent } from "./types";

async function check(res: Response): Promise<Response> {
  if (res.ok) return res;
  let detail = `${res.status} ${res.statusText}`;
  try {
    const body = await res.json();
    if (body?.detail) detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
  } catch {
    /* not JSON */
  }
  throw new Error(detail);
}

export async function getJSON<T>(url: string, signal?: AbortSignal): Promise<T> {
  return (await check(await fetch(url, { signal }))).json();
}

export async function postJSON<T>(url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method: "POST",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return (await check(res)).json();
}

export async function uploadFiles(files: File[], firmId: number) {
  const form = new FormData();
  files.forEach((f) => form.append("files", f));
  form.append("firm_id", String(firmId));
  const res = await fetch("/documents", { method: "POST", body: form });
  return (await check(res)).json() as Promise<{
    documents: { document_id: number | null; filename: string; status: string; error: string | null }[];
  }>;
}

/** POST /cori/chat and yield each server-sent event as it arrives. */
export async function* streamChat(
  message: string,
  conversationId: string | null,
  signal?: AbortSignal,
): AsyncGenerator<ChatEvent> {
  const res = await check(
    await fetch("/cori/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message, conversation_id: conversationId }),
      signal,
    }),
  );
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut: number;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const data = chunk
        .split("\n")
        .filter((l) => l.startsWith("data: "))
        .map((l) => l.slice(6))
        .join("\n");
      if (data) yield JSON.parse(data) as ChatEvent;
    }
  }
}

/** The classic review screen (upload, field-by-field review, "Correct Cori"), served by the API at "/". */
export const REVIEW_SCREEN_URL = import.meta.env.DEV ? "http://localhost:8000/" : "/";
