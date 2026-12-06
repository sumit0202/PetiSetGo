import { useCallback, useEffect, useRef, useState } from "react";
import { voiceUrl, type Draft, type Order, type Totals } from "../api";
import { Mic, MicError } from "../audio/capture";
import { parseAudioFrame } from "../audio/pcm";
import { PlaybackQueue } from "../audio/player";
import { EndpointDetector } from "../audio/vad";

export type Mode = "live" | "scripted";
export type Duplex = "full" | "ptt";

export interface TraceEvent {
  seq: number;
  t_ms: number;
  kind: string;
  [key: string]: unknown;
}

export interface Receipt {
  receipt_id: string;
  case_id: string | null;
  po: string;
  unit: string;
  totals: Totals;
  stock_after: { available: number; held: number };
  idempotent_replay?: boolean;
}

export interface VoiceState {
  status: "idle" | "connecting" | "connected" | "lost" | "error";
  error: { code: string; message: string; retryable?: boolean } | null;
  warning: string | null;
  sessionId: string | null;
  transport: string | null;
  model: string | null;
  phase: string;
  order: Order | null;
  draft: Draft | null;
  readback: { ref: string; revision: number; status: string; turn: number | null; totals: Totals } | null;
  receipt: Receipt | null;
  transcripts: { role: "user" | "model"; text: string }[];
  trace: TraceEvent[];
  last: { reply?: number; interrupt?: number; post?: number; e2e?: number; commit?: number };
  micActive: boolean;
  micMuted: boolean;
  userSpeaking: boolean;
  playing: boolean;
  echoCancellation: boolean | null;
  usage: Record<string, Record<string, number>> | null;
}

const INITIAL: VoiceState = {
  status: "idle", error: null, warning: null, sessionId: null, transport: null, model: null, phase: "idle", order: null,
  draft: null, readback: null, receipt: null, transcripts: [], trace: [], last: {}, micActive: false, micMuted: false,
  userSpeaking: false, playing: false, echoCancellation: null, usage: null,
};

interface Runtime {
  ws: WebSocket | null;
  ctx: AudioContext | null;
  mic: Mic | null;
  player: PlaybackQueue | null;
  vad: EndpointDetector;
  userStopped: boolean;
  startedAt: number;
  replyFrom: { t: number; method: string } | null;
  bargeInAt: number | null;
  lastUserEndAt: number | null;
  pttHeld: boolean;
}

export function useVoiceSession(opts: { mode: Mode; language: string; site: string; duplex: Duplex; localBargeIn: boolean }) {
  const [state, setState] = useState<VoiceState>(INITIAL);
  const rt = useRef<Runtime>({
    ws: null, ctx: null, mic: null, player: null, vad: new EndpointDetector(), userStopped: false, startedAt: 0,
    replyFrom: null, bargeInAt: null, lastUserEndAt: null, pttHeld: false,
  });
  const optsRef = useRef(opts);
  useEffect(() => {
    optsRef.current = opts;
  }, [opts]);
  const patch = useCallback((p: Partial<VoiceState> | ((s: VoiceState) => Partial<VoiceState>)) => {
    setState((s) => ({ ...s, ...(typeof p === "function" ? p(s) : p) }));
  }, []);

  const send = useCallback((msg: object) => {
    const ws = rt.current.ws;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg));
  }, []);

  const metric = useCallback(
    (kind: string, valueMs: number, details: Record<string, string | number | boolean> = {}) => {
      const o = optsRef.current;
      send({ type: "metric", kind, value_ms: Math.max(0, valueMs), details: { language: o.language, duplex: o.duplex, ...details } });
    },
    [send],
  );

  const stopPlayback = useCallback((reason: string) => {
    const r = rt.current;
    r.player?.stop(reason);
  }, []);

  const onVad = useCallback(
    (type: "speech_start" | "speech_end", t: number) => {
      const r = rt.current;
      if (type === "speech_start") {
        patch({ userSpeaking: true });
        if (r.player?.isPlaying) {
          r.bargeInAt = t;
          if (optsRef.current.localBargeIn) stopPlayback("local_barge_in");
        }
      } else {
        patch({ userSpeaking: false });
        r.replyFrom = { t, method: "client energy VAD: last voiced frame before 500 ms silence" };
        r.lastUserEndAt = t;
      }
    },
    [patch, stopPlayback],
  );

  const teardown = useCallback(() => {
    const r = rt.current;
    if (r.ws) {
      r.userStopped = true;
      const ws = r.ws;
      r.ws = null;
      if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" }));
      ws.close();
    }
    r.mic?.stop();
    r.mic = null;
    r.player?.stop("teardown");
    r.player = null;
    r.ctx?.close().catch(() => undefined);
    r.ctx = null;
    r.ws = null;
  }, []);

  const handleMessage = useCallback(
    (msg: Record<string, unknown> & { type: string }) => {
      const r = rt.current;
      switch (msg.type) {
        case "session":
          patch({ sessionId: msg.session_id as string, transport: msg.transport as string, model: msg.model as string, error: null });
          break;
        case "state":
          patch({
            phase: msg.phase as string,
            order: (msg.order as Order) ?? null,
            draft: (msg.draft as Draft) ?? null,
            readback: (msg.readback as VoiceState["readback"]) ?? null,
            receipt: (msg.receipt as Receipt) ?? null,
          });
          break;
        case "trace":
          patch((s) => ({ trace: [...s.trace, msg.event as TraceEvent].sort((a, b) => a.seq - b.seq).slice(-300) }));
          break;
        case "transcript":
          if (msg.role === "user" && msg.source === "text") break; // already shown when typed
          patch((s) => {
            const role = msg.role as "user" | "model";
            const text = msg.text as string;
            const items = [...s.transcripts];
            const lastItem = items[items.length - 1];
            if (role === "model" && lastItem?.role === "model" && r.player?.isPlaying) items[items.length - 1] = { role, text: lastItem.text + text };
            else items.push({ role, text });
            return { transcripts: items.slice(-12) };
          });
          break;
        case "turn_complete":
          r.player?.markComplete(msg.turn as number);
          break;
        case "interrupted":
          stopPlayback("provider_interrupted");
          break;
        case "receipt_posted": {
          const t0 = r.lastUserEndAt;
          patch((s) => ({ receipt: msg as unknown as Receipt, last: { ...s.last, commit: msg.commit_ms as number } }));
          requestAnimationFrame(() =>
            requestAnimationFrame(() => {
              const shown = performance.now();
              const updates: VoiceState["last"] = {};
              if (t0 != null) {
                updates.post = shown - t0;
                metric("post_time", updates.post, { method: "end of confirming turn -> receipt ID rendered" });
              }
              if (r.startedAt) {
                updates.e2e = shown - r.startedAt;
                metric("e2e_receiving", updates.e2e, { method: "Start pressed -> receipt ID rendered" });
              }
              patch((s) => ({ last: { ...s.last, ...updates } }));
            }),
          );
          break;
        }
        case "usage":
          patch({ usage: msg.usage as VoiceState["usage"] });
          break;
        case "warning":
          patch({ warning: `${msg.code}` });
          break;
        case "error":
          patch({ error: { code: msg.code as string, message: msg.message as string, retryable: msg.retryable as boolean } });
          if (msg.fatal) {
            r.userStopped = true;
            patch({ status: "error", micActive: false });
          }
          break;
      }
    },
    [metric, patch, stopPlayback],
  );

  const connect = useCallback(
    async (resumeDraftId?: string) => {
      const o = optsRef.current;
      const r = rt.current;
      teardown();
      r.userStopped = false;
      r.startedAt = performance.now();
      patch({ ...INITIAL, status: "connecting", draft: state.draft, order: state.order });

      const AudioCtx = window.AudioContext ?? (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      const ctx = new AudioCtx();
      r.ctx = ctx;
      await ctx.resume();
      r.player = new PlaybackQueue(ctx, {
        onTurnAudible: (_turn, audibleAt) => {
          patch({ playing: true });
          if (r.replyFrom && audibleAt > r.replyFrom.t) {
            const value = audibleAt - r.replyFrom.t;
            metric("reply_latency", value, { method: r.replyFrom.method });
            patch((s) => ({ last: { ...s.last, reply: value } }));
          }
          r.replyFrom = null;
        },
        onTurnDrained: (turn) => {
          patch({ playing: rt.current.player?.isPlaying ?? false });
          send({ type: "playback_done", turn });
        },
        onStopped: (turn, at, reason) => {
          patch({ playing: false });
          send({ type: "playback_stopped", turn, reason });
          if (r.bargeInAt != null) {
            const value = at - r.bargeInAt;
            metric("interrupt_stop", value, { method: `user speech/typing during playback -> playback stopped (${reason})` });
            patch((s) => ({ last: { ...s.last, interrupt: value } }));
            r.bargeInAt = null;
          }
        },
      });

      const params: Record<string, string> = { mode: o.mode, site: o.site, language: o.language };
      if (resumeDraftId) params.resume_draft = resumeDraftId;
      const ws = new WebSocket(voiceUrl(params));
      ws.binaryType = "arraybuffer";
      r.ws = ws;
      ws.onmessage = (ev) => {
        if (ev.data instanceof ArrayBuffer) {
          const { turn, samples } = parseAudioFrame(ev.data);
          r.player?.enqueue(turn, samples);
        } else {
          handleMessage(JSON.parse(ev.data as string));
        }
      };
      ws.onclose = () => {
        if (r.ws !== ws) return;
        r.mic?.stop();
        patch((s) => ({ status: r.userStopped ? (s.status === "error" ? "error" : "idle") : "lost", micActive: false, playing: false }));
      };
      ws.onopen = async () => {
        patch({ status: "connected" });
        if (o.mode !== "live") return;
        const mic = new Mic(ctx, (frame) => {
          const ev = r.vad.push(frame.rms, frame.t);
          if (ev) onVad(ev.type, ev.t);
          const sendAudio = optsRef.current.duplex === "full" || r.pttHeld;
          if (sendAudio && ws.readyState === WebSocket.OPEN) ws.send(frame.pcm);
        });
        mic.onMuteChange = (muted) => patch({ micMuted: muted });
        try {
          await mic.start();
          r.mic = mic;
          patch({ micActive: true, echoCancellation: mic.echoCancellation ?? null });
        } catch (err) {
          const e = err as MicError;
          patch({ error: { code: e.code ?? "mic", message: e.message }, micActive: false });
        }
      };
    },
    [handleMessage, metric, onVad, patch, send, state.draft, state.order, teardown],
  );

  const start = useCallback(() => connect(), [connect]);

  const reconnect = useCallback(() => {
    const d = state.draft;
    const resume = d && (d.status === "open" || d.status === "needs_review") && !state.receipt ? d.draft_id : undefined;
    return connect(resume);
  }, [connect, state.draft, state.receipt]);

  const stop = useCallback(() => {
    const r = rt.current;
    r.userStopped = true;
    send({ type: "stop" });
    r.ws?.close();
    teardown();
    patch({ status: "idle", micActive: false, playing: false });
  }, [patch, send, teardown]);

  const sendText = useCallback(
    (text: string) => {
      const r = rt.current;
      const now = performance.now();
      if (r.player?.isPlaying) {
        r.bargeInAt = now;
        stopPlayback("typed_barge_in");
      }
      r.replyFrom = { t: now, method: "typed text sent" };
      r.lastUserEndAt = now;
      send({ type: "text", text });
      patch((s) => ({ transcripts: [...s.transcripts, { role: "user" as const, text }].slice(-12) }));
    },
    [patch, send, stopPlayback],
  );

  const confirmTap = useCallback(
    (ref: string) => {
      rt.current.lastUserEndAt = performance.now();
      send({ type: "confirm_tap", ref });
    },
    [send],
  );

  const pttDown = useCallback(() => {
    const r = rt.current;
    r.pttHeld = true;
    if (r.player?.isPlaying) {
      r.bargeInAt = performance.now();
      stopPlayback("ptt_barge_in");
    }
  }, [stopPlayback]);

  const pttUp = useCallback(() => {
    const r = rt.current;
    if (!r.pttHeld) return;
    r.pttHeld = false;
    const now = performance.now();
    r.replyFrom = { t: now, method: "push-to-talk release" };
    r.lastUserEndAt = now;
    send({ type: "ptt_end" });
  }, [send]);

  const testSpeaker = useCallback(async () => {
    const ctx = new AudioContext();
    const osc = ctx.createOscillator();
    osc.frequency.value = 660;
    osc.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.25);
    osc.onended = () => ctx.close();
  }, []);

  useEffect(() => () => teardown(), [teardown]);

  return { state, start, stop, reconnect, sendText, confirmTap, pttDown, pttUp, testSpeaker };
}
