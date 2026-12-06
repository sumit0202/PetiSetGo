import { useCallback, useEffect, useMemo, useState } from "react";
import { api, downloadCsv, type AppConfig } from "../api";
import { ILLUSTRATIVE_US_DISTRIBUTOR, pilot, type PilotInputs } from "../lib/pilot";
import { formatSummary, type Summary } from "../lib/stats";

interface MetricsSummary {
  definitions: Record<string, string>;
  by_mode: Record<string, Record<string, Summary | number>>;
}

interface UsageSummary {
  live_sessions: number;
  failed_live_sessions: number;
  sessions_without_usage: number;
  tokens: { input: Record<string, number>; output: Record<string, number> };
  model_usd_estimate: number | null;
  unavailable_reasons: string[];
  unique_posted_receipts: number;
  model_usd_per_receipt: number | null;
  rates_retrieved: string;
  rates_source: string;
  live_paused: boolean;
  usage_stop_usd: number;
  note: string;
}

const KINDS = ["reply_latency", "interrupt_stop", "post_time", "e2e_receiving", "tool_latency", "commit_time"];
const TARGETS: Record<string, string> = {
  reply_latency: "target: median < 1000 ms",
  post_time: "",
  interrupt_stop: "",
};

const FIELDS: [keyof PilotInputs, string][] = [
  ["receiptsPerMonth", "Receipts per site per month"],
  ["minutesSavedPerReceipt", "Minutes saved per receipt"],
  ["laborUsdPerHour", "Loaded labor (USD/hour)"],
  ["subscriptionUsdPerSiteMonth", "Subscription (USD/site/month)"],
  ["variableUsdPerReceipt", "Variable delivery cost (USD/receipt)"],
  ["fixedInfraUsdPerSiteMonth", "Fixed infrastructure (USD/site/month)"],
];

export function Evidence({ site, config, isSupervisor }: { site: string; config: AppConfig; isSupervisor: boolean }) {
  const [metrics, setMetrics] = useState<MetricsSummary | null>(null);
  const [usage, setUsage] = useState<UsageSummary | null>(null);
  const [hosting, setHosting] = useState<string>("");
  const [inputs, setInputs] = useState<PilotInputs>(ILLUSTRATIVE_US_DISTRIBUTOR);
  const [error, setError] = useState<string | null>(null);
  const result = useMemo(() => pilot(inputs), [inputs]);

  const load = useCallback(async () => {
    try {
      const [m, u] = await Promise.all([
        api<MetricsSummary>(`/api/sites/${site}/metrics/summary`),
        api<UsageSummary>(`/api/usage/summary?site=${site}`),
      ]);
      setMetrics(m);
      setUsage(u);
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [site]);

  useEffect(() => {
    load();
  }, [load]);

  const hostingPerReceipt =
    hosting && usage?.unique_posted_receipts ? Number(hosting) / Math.max(1, usage.unique_posted_receipts) : null;

  return (
    <div className="page">
      <h2>Evidence</h2>
      {error && <div className="alert">{error}</div>}
      <div className="row">
        <button onClick={load}>Refresh</button>
        <button onClick={() => downloadCsv(`/api/sites/${site}/metrics.csv`, `${site}-metrics.csv`).catch((e) => setError(e.message))}>
          Export raw timings (anonymized CSV)
        </button>
      </div>

      <section className="card">
        <h3>Latency and timing</h3>
        <p className="muted">
          Live, scripted and manual results are kept separate. Scripted runs use the emulator and synthetic tones; they are not live-audio
          evidence. Failed or timed-out samples are counted, not hidden.
        </p>
        <table className="trace">
          <thead>
            <tr>
              <th>Measure</th>
              <th>Live Gemini</th>
              <th>Scripted rehearsal</th>
              <th>Manual entry</th>
            </tr>
          </thead>
          <tbody>
            {KINDS.map((k) => (
              <tr key={k}>
                <td>
                  <strong>{k}</strong>
                  <div className="muted small">{metrics?.definitions[k]}</div>
                  {TARGETS[k] && <div className="small">{TARGETS[k]}</div>}
                </td>
                {["live", "scripted", "manual"].map((mode) => (
                  <td key={mode}>{formatSummary(metrics?.by_mode[mode]?.[k] as Summary | undefined)}</td>
                ))}
              </tr>
            ))}
            <tr>
              <td>Failed or timed-out samples</td>
              {["live", "scripted", "manual"].map((mode) => (
                <td key={mode}>{String(metrics?.by_mode[mode]?.failed_or_timed_out ?? 0)}</td>
              ))}
            </tr>
          </tbody>
        </table>
      </section>

      <section className="card">
        <h3>Cost per posted receipt (estimate)</h3>
        {usage ? (
          <>
            <p>
              Live sessions: {usage.live_sessions} (failed {usage.failed_live_sessions}, without reported usage {usage.sessions_without_usage}). Unique
              posted receipts from live sessions: {usage.unique_posted_receipts}.
            </p>
            <p>
              Tokens in: {JSON.stringify(usage.tokens.input)} · out: {JSON.stringify(usage.tokens.output)}
            </p>
            <p>
              Model cost: <strong>{usage.model_usd_estimate == null ? "unavailable" : `$${usage.model_usd_estimate.toFixed(4)}`}</strong>
              {usage.unavailable_reasons.length > 0 && <span className="muted"> ({usage.unavailable_reasons.join(", ")})</span>} · per receipt:{" "}
              <strong>{usage.model_usd_per_receipt == null ? "unavailable" : `$${usage.model_usd_per_receipt.toFixed(4)}`}</strong>
            </p>
            <label>
              Hosting + database for the same period (USD, from your billing report)
              <input value={hosting} onChange={(e) => setHosting(e.target.value)} placeholder="unavailable until entered" inputMode="decimal" />
            </label>
            <p>Hosting per receipt: {hostingPerReceipt == null ? "unavailable" : `$${hostingPerReceipt.toFixed(4)}`}</p>
            <p className="muted small">
              Rates for {config.live.model} retrieved {usage.rates_retrieved} from <a href={usage.rates_source}>{usage.rates_source}</a>. Live API
              bills re-processed context every turn; transcription is billed as text output. {usage.note}
            </p>
            <p>
              Usage stop: ceiling ${usage.usage_stop_usd} (planning budget) · live sessions {usage.live_paused ? <strong>paused</strong> : "allowed"}
              {isSupervisor && (
                <button
                  onClick={() => api("/api/usage/pause", { body: { paused: !usage.live_paused } }).then(load).catch((e) => setError(e.message))}
                >
                  {usage.live_paused ? "Resume live sessions" : "Pause live sessions"}
                </button>
              )}
            </p>
          </>
        ) : (
          <p>unavailable</p>
        )}
      </section>

      <section className="card">
        <h3>One-site pilot calculator</h3>
        <p className="muted">Illustrative US distributor assumptions. Every number is a hypothesis for a paid pilot to test.</p>
        <div className="grid">
          {FIELDS.map(([key, label]) => (
            <label key={key}>
              {label}
              <input
                type="number"
                step="any"
                value={inputs[key]}
                onChange={(e) => setInputs({ ...inputs, [key]: Number(e.target.value) })}
              />
            </label>
          ))}
        </div>
        <ul className="equations">
          <li>
            Labor capacity released = receipts × minutes ÷ 60 × rate = {inputs.receiptsPerMonth} × {inputs.minutesSavedPerReceipt} ÷ 60 × $
            {inputs.laborUsdPerHour} = <strong>${result.laborReleasedUsd}</strong> ({result.hoursReleased} h)
          </li>
          <li>
            Buyer value after subscription = ${result.laborReleasedUsd} − ${inputs.subscriptionUsdPerSiteMonth} ={" "}
            <strong>${result.buyerValueAfterSubscriptionUsd}</strong>
          </li>
          <li>
            Provider contribution = subscription − variable × receipts − fixed = ${inputs.subscriptionUsdPerSiteMonth} − ${result.variableCostUsd} − $
            {inputs.fixedInfraUsdPerSiteMonth} = <strong>${result.providerContributionUsd}</strong> before support, sales and taxes
          </li>
        </ul>
        <button onClick={() => setInputs(ILLUSTRATIVE_US_DISTRIBUTOR)}>Reset to illustrative inputs</button>
      </section>
    </div>
  );
}
