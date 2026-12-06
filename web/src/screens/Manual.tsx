import { useEffect, useState } from "react";
import { api, newOperationId, type Draft, type Order, type Totals } from "../api";

interface Readback {
  confirmation_ref: string;
  totals: Totals;
  revision: number;
}

/** Timed manual receipt entry: the comparison arm for paired voice-vs-manual trials. */
export function Manual({ site }: { site: string }) {
  const [orders, setOrders] = useState<Order[]>([]);
  const [po, setPo] = useState("");
  const [trialId, setTrialId] = useState("");
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [delivered, setDelivered] = useState("");
  const [damaged, setDamaged] = useState("");
  const [readback, setReadback] = useState<Readback | null>(null);
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const [result, setResult] = useState<{ receipt_id: string; ms: number } | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api<Order[]>(`/api/sites/${site}/orders`)
      .then((o) => {
        setOrders(o);
        setPo(o.find((x) => x.status === "open")?.po ?? "");
      })
      .catch((e) => setError(e.message));
  }, [site]);

  const run = async (fn: () => Promise<void>) => {
    try {
      setError(null);
      await fn();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const start = () =>
    run(async () => {
      setStartedAt(performance.now());
      setResult(null);
      setReadback(null);
      const s = await api<{ session_id: string }>(`/api/sites/${site}/manual/sessions`, { body: {} });
      setSessionId(s.session_id);
      setDraft(await api<Draft>(`/api/sites/${site}/manual/drafts`, { body: { po, session_id: s.session_id } }));
    });

  const review = () =>
    run(async () => {
      if (!draft) return;
      const updated = await api<Draft>(`/api/sites/${site}/manual/drafts/${draft.draft_id}/counts`, {
        body: { expected_revision: draft.revision, delivered: Number(delivered), damaged: Number(damaged) },
      });
      setDraft(updated);
      setReadback(await api<Readback>(`/api/sites/${site}/manual/drafts/${draft.draft_id}/readback`, { body: {} }));
    });

  const post = () =>
    run(async () => {
      if (!readback || !sessionId || startedAt == null) return;
      const r = await api<{ receipt_id: string }>(`/api/sites/${site}/readbacks/${readback.confirmation_ref}/confirm`, {
        body: { operation_id: newOperationId(sessionId), session_id: sessionId },
      });
      requestAnimationFrame(async () => {
        const elapsed = performance.now() - startedAt;
        setResult({ receipt_id: r.receipt_id, ms: elapsed });
        await api(`/api/sites/${site}/metrics`, {
          body: { session_id: sessionId, mode: "manual", kind: "e2e_receiving", value_ms: elapsed, details: { trial_id: trialId, method: "Start pressed -> receipt ID rendered" } },
        });
      });
    });

  return (
    <div className="page phone">
      <h2>Manual receipt entry (timed)</h2>
      <p className="muted">Use the same order and the same start and finish points as the voice trial. Alternate which comes first in each pair.</p>
      {error && <div className="alert">{error}</div>}
      <label>
        Paired trial ID
        <input value={trialId} onChange={(e) => setTrialId(e.target.value)} placeholder="e.g. T03-manual-first" />
      </label>
      <label>
        Order
        <select value={po} onChange={(e) => setPo(e.target.value)}>
          {orders.map((o) => (
            <option key={o.po} value={o.po} disabled={o.status !== "open"}>
              {o.po} · {o.item_name} · {o.expected_qty} {o.unit}s · {o.status}
            </option>
          ))}
        </select>
      </label>
      <button className="big start" onClick={start} disabled={!po}>
        Start timer
      </button>
      {draft && (
        <div className="card">
          <label>
            Delivered ({draft.unit}s)
            <input type="number" min={0} inputMode="numeric" value={delivered} onChange={(e) => setDelivered(e.target.value)} />
          </label>
          <label>
            Damaged ({draft.unit}s)
            <input type="number" min={0} inputMode="numeric" value={damaged} onChange={(e) => setDamaged(e.target.value)} />
          </label>
          <button onClick={review}>Review totals</button>
        </div>
      )}
      {readback && !result && (
        <div className="card">
          <p>
            {readback.totals.available} available · {readback.totals.held} held · {readback.totals.missing} missing (revision {readback.revision})
          </p>
          <button className="confirm" onClick={post}>
            Post receipt
          </button>
        </div>
      )}
      {result && (
        <div className="card receipt">
          Receipt {result.receipt_id} saved in {Math.round(result.ms / 1000)} s ({Math.round(result.ms)} ms).
        </div>
      )}
    </div>
  );
}
