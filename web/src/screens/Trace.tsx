import { useCallback, useEffect, useState } from "react";
import { api } from "../api";

interface SessionRow {
  session_id: string;
  mode: string;
  status: string;
  started_at: string;
  receiver_uid: string;
  model: string;
  receipts?: string[];
  error?: string | null;
}

interface TraceEvent {
  seq: number;
  t_ms: number;
  kind: string;
  [key: string]: unknown;
}

const HIGHLIGHT: Record<string, string> = {
  interruption: "warn",
  readback_invalidated: "warn",
  playback_stopped: "warn",
  readback_completed: "ok",
  consent: "ok",
  receipt_posted: "ok",
  consent_check: "info",
  post_rejected: "bad",
  session_ended: "muted",
};

function describe(e: TraceEvent): string {
  switch (e.kind) {
    case "tool_call":
      return `${e.name}(${JSON.stringify(e.args)})`;
    case "tool_result":
      return `${e.name} → ${e.ok ? "ok" : `rejected: ${e.code}`} in ${e.ms} ms ${e.result ? JSON.stringify(e.result) : ""}`;
    case "draft_revision":
      return `revision ${e.revision}: delivered ${e.delivered}, damaged ${e.damaged}`;
    case "readback_prepared":
    case "readback_playing":
    case "readback_completed":
    case "readback_invalidated":
      return `${e.ref} rev ${e.revision}${e.turn ? ` turn ${e.turn}` : ""}${e.reason ? ` (${e.reason})` : ""}`;
    case "interruption":
      return `turn ${e.turn} cut (${e.source})`;
    case "consent_check":
      return `heard "${e.heard}" → ${e.verdict}`;
    case "receipt_posted":
      return `${e.receipt_id} case ${e.case_id ?? "none"}${e.replay ? " (replay)" : ""}, commit ${e.commit_ms} ms`;
    case "user_utterance":
    case "model_utterance":
      return String(e.text ?? "");
    case "metric":
      return `${e.metric}: ${e.value_ms} ms (${e.outcome})`;
    default: {
      const rest = Object.fromEntries(Object.entries(e).filter(([k]) => !["seq", "t_ms", "kind"].includes(k)));
      return Object.keys(rest).length ? JSON.stringify(rest) : "";
    }
  }
}

export function Trace({ site }: { site: string }) {
  const [sessions, setSessions] = useState<SessionRow[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [events, setEvents] = useState<TraceEvent[]>([]);
  const [error, setError] = useState<string | null>(null);

  const loadSessions = useCallback(async () => {
    try {
      const rows = await api<SessionRow[]>(`/api/sites/${site}/sessions`);
      setSessions(rows);
      setSelected((cur) => cur ?? rows[0]?.session_id ?? null);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [site]);

  useEffect(() => {
    loadSessions();
  }, [loadSessions]);

  useEffect(() => {
    if (!selected) return;
    api<{ events: TraceEvent[] }>(`/api/sites/${site}/sessions/${selected}/trace`)
      .then((r) => setEvents(r.events))
      .catch((e) => setError((e as Error).message));
  }, [site, selected]);

  const metricEvents = events.filter((e) => e.kind === "metric");
  const session = sessions.find((s) => s.session_id === selected);

  return (
    <div className="page">
      <h2>Transaction trace</h2>
      <p className="muted">Read from the persisted session record, so a reload shows the saved result.</p>
      {error && <div className="alert">{error}</div>}
      <div className="row">
        <select value={selected ?? ""} onChange={(e) => setSelected(e.target.value)} aria-label="Session">
          {sessions.map((s) => (
            <option key={s.session_id} value={s.session_id}>
              {s.session_id} · {s.mode} · {s.status} · {new Date(s.started_at).toLocaleString()}
              {s.receipts?.length ? ` · ${s.receipts.join(", ")}` : ""}
            </option>
          ))}
        </select>
        <button onClick={loadSessions}>Refresh</button>
      </div>
      {session && (
        <p>
          <span className={`pill ${session.mode}`}>{session.mode === "live" ? "Live Gemini" : session.mode === "scripted" ? "Scripted rehearsal" : "Manual entry"}</span>{" "}
          model <code>{session.model}</code> · status {session.status}
          {session.error && <span className="bad"> · {session.error}</span>}
        </p>
      )}
      {metricEvents.length > 0 && (
        <ul className="inline">
          {metricEvents.map((m) => (
            <li key={m.seq}>
              {String(m.metric)}: {String(m.value_ms)} ms
            </li>
          ))}
        </ul>
      )}
      <table className="trace">
        <thead>
          <tr>
            <th>#</th>
            <th>t (ms)</th>
            <th>event</th>
            <th>detail</th>
          </tr>
        </thead>
        <tbody>
          {events.map((e) => (
            <tr key={e.seq} className={HIGHLIGHT[e.kind] ?? ""}>
              <td>{e.seq}</td>
              <td>{e.t_ms}</td>
              <td>{e.kind}</td>
              <td className="detail">{describe(e)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
