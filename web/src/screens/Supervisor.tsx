import { useCallback, useEffect, useState } from "react";
import { api, downloadCsv } from "../api";

interface Reason {
  code: string;
  qty?: number;
  unit?: string;
  action?: string;
}

interface Case {
  case_id: string;
  kind: string;
  receipt_id: string | null;
  po: string;
  unit: string;
  status: string;
  reasons: Reason[];
  held_remaining: number;
  summary_en: string;
  summary_hi: string;
  adjustment_requests?: { at: string; by: string; delivered: number | null; damaged: number | null; note: string }[];
  history: { at: string; by: string; action: string; reason?: string; qty?: number }[];
  resolution?: string;
}

interface Receipt {
  receipt_id: string;
  po: string;
  posted_at: string;
  delivered: number;
  damaged: number;
  available: number;
  held: number;
  missing: number;
  unit: string;
  case_id: string | null;
  effective: { delivered: number; damaged: number; available: number; held: number; missing: number };
  adjustments: unknown[];
}

interface Stock {
  sku: string;
  unit: string;
  available: number;
  held: number;
  written_off?: number;
}

interface Movement {
  receipt_id: string;
  case_id?: string | null;
  bucket: string;
  qty: number;
  kind: string;
  at: string;
  by: string;
  reason: string;
}

const REASON_LABEL: Record<string, string> = {
  shortage: "Shortage",
  damage: "Damaged",
  over_delivery: "Over-delivery (before posting)",
  unit_mismatch: "Unit mismatch (before posting)",
  receiver_correction: "Receiver correction after posting",
};

export function Supervisor({ site }: { site: string }) {
  const [cases, setCases] = useState<Case[]>([]);
  const [receipts, setReceipts] = useState<Receipt[]>([]);
  const [stock, setStock] = useState<Stock[]>([]);
  const [movements, setMovements] = useState<Movement[]>([]);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [c, r, s, m] = await Promise.all([
        api<Case[]>(`/api/sites/${site}/cases`),
        api<Receipt[]>(`/api/sites/${site}/receipts`),
        api<Stock[]>(`/api/sites/${site}/stock`),
        api<Movement[]>(`/api/sites/${site}/movements`),
      ]);
      setCases(c);
      setReceipts(r);
      setStock(s);
      setMovements(m);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [site]);

  useEffect(() => {
    load();
  }, [load]);

  const act = async (path: string, body: unknown) => {
    try {
      await api(path, { body });
      await load();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  return (
    <div className="page">
      <h2>Supervisor queue</h2>
      {error && <div className="alert" role="alert">{error}</div>}
      <div className="row">
        <button onClick={load}>Refresh</button>
        <button onClick={() => downloadCsv(`/api/sites/${site}/receipts.csv`, `${site}-receipts.csv`).catch((e) => setError(e.message))}>
          Export receipts (CSV)
        </button>
      </div>

      <section className="card">
        <h3>Stock</h3>
        {stock.map((s) => (
          <div key={s.sku} className="tiles three">
            <div className="tile ok"><div className="label">Available</div><div className="value">{s.available}</div><div className="unit">{s.unit}s</div></div>
            <div className="tile warn"><div className="label">Held for inspection</div><div className="value">{s.held}</div><div className="unit">{s.unit}s</div></div>
            <div className="tile"><div className="label">Written off</div><div className="value">{s.written_off ?? 0}</div><div className="unit">{s.unit}s</div></div>
          </div>
        ))}
      </section>

      <h3>Cases</h3>
      {cases.length === 0 && <p className="muted">No cases.</p>}
      {cases.map((c) => {
        const receipt = receipts.find((r) => r.receipt_id === c.receipt_id);
        return <CaseCard key={c.case_id} c={c} receipt={receipt} site={site} act={act} />;
      })}

      <section className="card">
        <h3>Stock movements</h3>
        <table className="trace">
          <thead>
            <tr><th>When</th><th>Kind</th><th>Bucket</th><th>Qty</th><th>Receipt / case</th><th>By</th><th>Reason</th></tr>
          </thead>
          <tbody>
            {movements.map((m, i) => (
              <tr key={i}>
                <td>{new Date(m.at).toLocaleTimeString()}</td>
                <td>{m.kind}</td>
                <td>{m.bucket}</td>
                <td>{m.qty > 0 ? `+${m.qty}` : m.qty}</td>
                <td>{m.receipt_id}{m.case_id ? ` / ${m.case_id}` : ""}</td>
                <td>{m.by}</td>
                <td>{m.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    </div>
  );
}

function CaseCard({ c, receipt, site, act }: { c: Case; receipt?: Receipt; site: string; act: (path: string, body: unknown) => Promise<void> }) {
  const [qty, setQty] = useState(1);
  const [reason, setReason] = useState("");
  const [resolution, setResolution] = useState("reconciled_with_supplier");
  const [adj, setAdj] = useState({ delivered: receipt?.effective.delivered ?? 0, damaged: receipt?.effective.damaged ?? 0 });
  const base = `/api/sites/${site}/cases/${c.case_id}`;
  const closed = c.status === "resolved" || c.status === "withdrawn";

  return (
    <section className={`card case ${c.status}`}>
      <div className="case-head">
        <strong>{c.case_id}</strong> · {c.po}
        <span className={`pill ${c.status}`}>Case {c.status}</span>
        {receipt ? (
          <span className="pill ok">Inventory posted · {receipt.receipt_id}</span>
        ) : (
          <span className="pill warn">Not posted</span>
        )}
      </div>
      <ul className="reasons">
        {c.reasons.map((r, i) => (
          <li key={i}>
            <strong>{REASON_LABEL[r.code] ?? r.code}</strong>
            {r.qty != null && ` · ${r.qty} ${r.unit}${r.qty === 1 ? "" : "s"}`}
            {r.action && ` · ${r.action}`}
          </li>
        ))}
      </ul>
      <p>{c.summary_en}</p>
      <p lang="hi-Latn" className="muted">{c.summary_hi}</p>
      {c.held_remaining > 0 && <p>Held units still on this case: <strong>{c.held_remaining}</strong></p>}
      {c.adjustment_requests && c.adjustment_requests.length > 0 && (
        <div className="note">
          Receiver correction requests:
          <ul>
            {c.adjustment_requests.map((a, i) => (
              <li key={i}>{a.by}: delivered {a.delivered ?? "unchanged"}, damaged {a.damaged ?? "unchanged"} {a.note && `(${a.note})`}</li>
            ))}
          </ul>
        </div>
      )}
      <p className="muted">Supplier claim: never settled automatically. Record the outcome below.</p>
      {!closed && (
        <div className="actions">
          <label>Reason (required)<input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. inspected, crate sellable" /></label>
          {c.status === "open" && <button onClick={() => act(`${base}/acknowledge`, { note: reason })}>Acknowledge</button>}
          {c.held_remaining > 0 && (
            <>
              <label>Qty<input type="number" min={1} max={c.held_remaining} value={qty} onChange={(e) => setQty(Number(e.target.value))} /></label>
              <button onClick={() => act(`${base}/held`, { action: "release", qty, reason })}>Release to available</button>
              <button onClick={() => act(`${base}/held`, { action: "write_off", qty, reason })}>Write off</button>
            </>
          )}
          {receipt && (
            <div className="adjust">
              <label>Delivered<input type="number" min={0} value={adj.delivered} onChange={(e) => setAdj({ ...adj, delivered: Number(e.target.value) })} /></label>
              <label>Damaged<input type="number" min={0} value={adj.damaged} onChange={(e) => setAdj({ ...adj, damaged: Number(e.target.value) })} /></label>
              <button onClick={() => act(`/api/sites/${site}/receipts/${receipt.receipt_id}/adjust`, { ...adj, reason })}>Record adjustment</button>
            </div>
          )}
          <label>
            Resolution
            <select value={resolution} onChange={(e) => setResolution(e.target.value)}>
              <option value="reconciled_with_supplier">Reconciled with supplier</option>
              <option value="credit_note_requested">Credit note requested</option>
              <option value="accepted_shortage">Accepted shortage</option>
              <option value="returned_to_supplier">Returned to supplier</option>
              <option value="other">Other</option>
            </select>
          </label>
          <button onClick={() => act(`${base}/resolve`, { resolution, reason })}>Resolve</button>
        </div>
      )}
      <details>
        <summary>History</summary>
        <ul>
          {c.history.map((h, i) => (
            <li key={i}>{new Date(h.at).toLocaleString()} · {h.by} · {h.action}{h.qty ? ` ${h.qty}` : ""}{h.reason ? ` · ${h.reason}` : ""}</li>
          ))}
        </ul>
      </details>
    </section>
  );
}
