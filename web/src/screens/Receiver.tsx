import { useEffect, useMemo, useState } from "react";
import type { AppConfig } from "../api";
import { useVoiceSession, type Duplex, type Mode } from "../voice/useVoiceSession";

const SCRIPT_HINGLISH = [
  "PO one-zero-four-two, tamatar ki delivery.",
  "Unnees crate aaye hain, do damaged hain",
  "Ruko, do nahi, teen damaged hain",
  "Haan, ab sahi hai. Receipt post karo.",
];
const SCRIPT_ENGLISH = [
  "PO one zero four two, tomatoes.",
  "Nineteen crates arrived, two damaged",
  "Wait, not two, three damaged",
  "Yes, that's right. Post the receipt.",
];

const PHASE_LABEL: Record<string, string> = {
  idle: "Not started",
  listening: "Listening",
  speaking: "Assistant speaking",
  reading_back: "Reading totals back",
  awaiting_confirmation: "Waiting for your confirmation",
  posted: "Receipt posted",
  needs_review: "Needs supervisor before posting",
};

function ms(v?: number) {
  return v == null ? "not measured" : `${Math.round(v)} ms`;
}

export function Receiver({ config, site }: { config: AppConfig; site: string }) {
  const [mode, setMode] = useState<Mode>("scripted");
  const [language, setLanguage] = useState("hinglish");
  const [duplex, setDuplex] = useState<Duplex>("full");
  const [localBargeIn, setLocalBargeIn] = useState(true);
  const [text, setText] = useState("");
  const opts = useMemo(() => ({ mode, language, site, duplex, localBargeIn }), [mode, language, site, duplex, localBargeIn]);
  const v = useVoiceSession(opts);
  const s = v.state;
  const active = s.status === "connecting" || s.status === "connected";
  const script = language === "english" ? SCRIPT_ENGLISH : SCRIPT_HINGLISH;
  const totals = s.draft?.totals ?? s.receipt?.totals ?? null;
  const unit = s.order?.unit ?? s.draft?.unit ?? "crate";

  useEffect(() => {
    if (s.receipt) document.title = `Receipt ${s.receipt.receipt_id} · PetiSetGo`;
  }, [s.receipt]);

  const submit = (t: string) => {
    if (!t.trim()) return;
    v.sendText(t.trim());
    setText("");
  };

  return (
    <div className={`phone mode-${mode}`}>
      <div className={`mode-banner ${mode}`} role="status">
        {mode === "live" ? (
          <>LIVE GEMINI · {config.live.model} · {config.live.location}</>
        ) : (
          <>SCRIPTED REHEARSAL · rule-based stand-in, synthetic tones, not AI audio</>
        )}
      </div>

      <fieldset className="controls" disabled={active}>
        <legend className="sr-only">Session settings</legend>
        <div className="segmented" role="radiogroup" aria-label="Mode">
          <button type="button" role="radio" aria-checked={mode === "live"} className={mode === "live" ? "on" : ""} onClick={() => setMode("live")}>
            Live Gemini
          </button>
          <button type="button" role="radio" aria-checked={mode === "scripted"} className={mode === "scripted" ? "on" : ""} onClick={() => setMode("scripted")}>
            Scripted rehearsal
          </button>
        </div>
        <label>
          Language
          <select value={language} onChange={(e) => setLanguage(e.target.value)}>
            <option value="hinglish">Hinglish</option>
            <option value="english">English</option>
            <option value="hindi">Hindi</option>
          </select>
        </label>
        {mode === "live" && (
          <>
            <label>
              Talk mode
              <select value={duplex} onChange={(e) => setDuplex(e.target.value as Duplex)}>
                <option value="full">Full duplex (interrupt any time)</option>
                <option value="ptt">Push-to-talk (fallback)</option>
              </select>
            </label>
            <label className="check">
              <input type="checkbox" checked={localBargeIn} onChange={(e) => setLocalBargeIn(e.target.checked)} />
              Stop playback as soon as I speak
            </label>
          </>
        )}
      </fieldset>

      <div className="startstop">
        {!active ? (
          <button className="big start" onClick={() => v.start()}>
            Start
          </button>
        ) : (
          <button className="big stop" onClick={() => v.stop()}>
            Stop
          </button>
        )}
        <div className="status">
          <span className={`pill ${s.status}`}>{s.status}</span>
          {s.sessionId && <code>{s.sessionId}</code>}
          {s.micActive && <span className={`pill ${s.userSpeaking ? "speaking" : "mic"}`}>{s.userSpeaking ? "you are speaking" : "mic on"}</span>}
          {s.micMuted && <span className="pill error">mic muted by device</span>}
          {s.playing && <span className="pill speaking">playing</span>}
          {s.echoCancellation === false && <span className="pill warn">no echo cancellation: use a headset</span>}
        </div>
      </div>

      {s.error && (
        <div className="alert" role="alert">
          <strong>{s.error.code}</strong> {s.error.message}
          {(s.status === "error" || s.status === "lost") && (
            <button onClick={() => v.reconnect()}>Reconnect</button>
          )}
        </div>
      )}
      {s.status === "lost" && !s.error && (
        <div className="alert" role="alert">
          Connection lost. {s.draft && !s.receipt ? `Your draft is saved (revision ${s.draft.revision}).` : ""}
          <button onClick={() => v.reconnect()}>Reconnect</button>
        </div>
      )}

      <section className="card order" aria-label="Identified order">
        {s.order ? (
          <>
            <div className="po">{s.order.po}</div>
            <div>
              {s.order.item_name} ({s.order.item_name_hi}) · expected <strong>{s.order.expected_qty}</strong> {unit}s
            </div>
            <div className="muted">{s.order.supplier}</div>
          </>
        ) : (
          <div className="muted">No order identified yet. Say the PO number.</div>
        )}
      </section>

      <section className="card" aria-label="Draft counts">
        <div className="phase">
          <span className={`dot ${s.phase}`} /> {PHASE_LABEL[s.phase] ?? s.phase}
          {s.draft && <span className="muted"> · draft revision {s.draft.revision}</span>}
        </div>
        <div className="tiles two">
          <Tile label="Delivered" value={s.draft?.delivered ?? null} unit={unit} />
          <Tile label="Damaged" value={s.draft?.damaged ?? null} unit={unit} />
        </div>
        <div className="tiles three">
          <Tile label="Available" value={totals?.available ?? null} unit={unit} tone="ok" />
          <Tile label="Held for inspection" value={totals?.held ?? null} unit={unit} tone="warn" />
          <Tile label="Missing" value={totals?.missing ?? null} unit={unit} tone="bad" />
        </div>
        <p className="note">
          Held crates are already counted in Delivered and kept aside. Missing crates never enter stock.
          {s.draft?.status === "needs_review" && <strong> A supervisor must review this before posting ({s.draft.review_reasons.join(", ")}).</strong>}
        </p>
        {s.readback?.status === "completed" && !s.receipt && (
          <button className="confirm" onClick={() => v.confirmTap(s.readback!.ref)}>
            Confirm read-back (revision {s.readback.revision})
          </button>
        )}
      </section>

      {s.receipt && (
        <section className="card receipt" aria-live="polite">
          <div className="receipt-id">Receipt {s.receipt.receipt_id} saved</div>
          <div>
            {s.receipt.totals.available} available · {s.receipt.totals.held} held · {s.receipt.totals.missing} missing. Stock now{" "}
            {s.receipt.stock_after.available} available / {s.receipt.stock_after.held} held.
          </div>
          {s.receipt.case_id ? (
            <div>Supervisor case {s.receipt.case_id} is open for the difference.</div>
          ) : (
            <div>No discrepancy case needed.</div>
          )}
        </section>
      )}

      {mode === "live" && duplex === "ptt" && s.status === "connected" && (
        <button
          className="big ptt"
          onPointerDown={() => v.pttDown()}
          onPointerUp={() => v.pttUp()}
          onPointerLeave={() => v.pttUp()}
        >
          Hold to talk
        </button>
      )}

      <section className="card" aria-label="Conversation">
        <ol className="captions">
          {s.transcripts.map((t, i) => (
            <li key={i} className={t.role}>
              <span className="who">{t.role === "user" ? "You" : "PetiSetGo"}</span> {t.text}
            </li>
          ))}
        </ol>
        <form
          className="typebox"
          onSubmit={(e) => {
            e.preventDefault();
            submit(text);
          }}
        >
          <label className="sr-only" htmlFor="type-input">
            Type instead of speaking
          </label>
          <input id="type-input" value={text} onChange={(e) => setText(e.target.value)} placeholder="Type instead of speaking" disabled={s.status !== "connected"} />
          <button type="submit" disabled={s.status !== "connected"}>
            Send
          </button>
        </form>
        {mode === "scripted" && s.status === "connected" && (
          <div className="chips" aria-label="Rehearsal script">
            {script.map((line) => (
              <button key={line} type="button" onClick={() => submit(line)}>
                {line}
              </button>
            ))}
          </div>
        )}
      </section>

      <section className="card timings" aria-label="Measured timings">
        <div>Last reply latency: {ms(s.last.reply)}</div>
        <div>Interruption to playback stop: {ms(s.last.interrupt)}</div>
        <div>Confirmation to receipt on screen: {ms(s.last.post)}</div>
        <div>Server commit: {ms(s.last.commit)}</div>
        <div>Start to receipt: {ms(s.last.e2e)}</div>
        <button type="button" className="link" onClick={() => v.testSpeaker()}>
          Test speaker
        </button>
      </section>
    </div>
  );
}

function Tile({ label, value, unit, tone }: { label: string; value: number | null; unit: string; tone?: string }) {
  return (
    <div className={`tile ${tone ?? ""}`}>
      <div className="label">{label}</div>
      <div className="value">{value ?? "–"}</div>
      <div className="unit">{value == null ? "" : `${unit}${value === 1 ? "" : "s"}`}</div>
    </div>
  );
}
