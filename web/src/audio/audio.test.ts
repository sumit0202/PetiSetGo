import { describe, expect, it } from "vitest";
import { parseAudioFrame } from "./pcm";
import { PlaybackQueue, type PlayerContext } from "./player";
import { EndpointDetector } from "./vad";

describe("parseAudioFrame", () => {
  it("reads the turn header and PCM16 samples", () => {
    const buf = new ArrayBuffer(4 + 4);
    const view = new DataView(buf);
    view.setUint32(0, 7, true);
    view.setInt16(4, 16384, true);
    view.setInt16(6, -32768, true);
    const { turn, samples } = parseAudioFrame(buf);
    expect(turn).toBe(7);
    expect(Array.from(samples)).toEqual([0.5, -1]);
  });
});

describe("EndpointDetector", () => {
  it("reports speech end at the last voiced frame after the hangover", () => {
    const vad = new EndpointDetector({ frameMs: 40, onsetFrames: 2, hangoverMs: 500 });
    const events = [];
    let t = 0;
    for (let i = 0; i < 20; i++) events.push(vad.push(0.002, (t += 40)));
    for (let i = 0; i < 10; i++) events.push(vad.push(0.2, (t += 40)));
    const lastVoiced = t;
    for (let i = 0; i < 20; i++) events.push(vad.push(0.002, (t += 40)));
    const fired = events.filter(Boolean);
    expect(fired.map((e) => e!.type)).toEqual(["speech_start", "speech_end"]);
    expect(fired[1]!.t).toBe(lastVoiced);
  });

  it("treats steady dock noise as background, then still hears speech over it", () => {
    const vad = new EndpointDetector();
    const events = [];
    let t = 0;
    for (let i = 0; i < 200; i++) events.push(vad.push(0.05, (t += 40)));
    expect(events.filter(Boolean)).toEqual([]);
    expect(vad.threshold).toBeGreaterThan(0.1);
    for (let i = 0; i < 5; i++) events.push(vad.push(0.4, (t += 40)));
    expect(vad.isSpeaking).toBe(true);
  });

  it("does not stay stuck on when noise rises after calibration", () => {
    const vad = new EndpointDetector();
    let t = 0;
    for (let i = 0; i < 20; i++) vad.push(0.005, (t += 40));
    for (let i = 0; i < 400; i++) vad.push(0.06, (t += 40));
    expect(vad.isSpeaking).toBe(false);
  });
});

class FakeSource {
  buffer: { duration: number } | null = null;
  onended: (() => void) | null = null;
  stopped = false;
  connect() {}
  start() {}
  stop() {
    this.stopped = true;
  }
}

function fakeContext() {
  const sources: FakeSource[] = [];
  const ctx = {
    currentTime: 0,
    baseLatency: 0.01,
    destination: {} as AudioNode,
    createBuffer: (_c: number, length: number, rate: number) => ({ duration: length / rate, copyToChannel() {} }) as unknown as AudioBuffer,
    createBufferSource: () => {
      const s = new FakeSource();
      sources.push(s);
      return s as unknown as AudioBufferSourceNode;
    },
  } satisfies PlayerContext;
  return { ctx, sources };
}

describe("PlaybackQueue", () => {
  it("reports a turn as played only after completion and the last source ending", () => {
    const { ctx, sources } = fakeContext();
    const drained: number[] = [];
    const audible: number[] = [];
    const q = new PlaybackQueue(ctx, { onTurnDrained: (t) => drained.push(t), onTurnAudible: (_t, at) => audible.push(at) }, () => 1000);
    q.enqueue(1, new Float32Array(2400));
    q.enqueue(1, new Float32Array(2400));
    expect(audible).toHaveLength(1);
    expect(audible[0]).toBeCloseTo(1000 + 30);
    sources[0].onended?.();
    sources[1].onended?.();
    expect(drained).toEqual([]);
    q.markComplete(1);
    expect(drained).toEqual([1]);
  });

  it("stops immediately on barge-in, drops late chunks and never reports the cut turn as played", () => {
    const { ctx, sources } = fakeContext();
    const drained: number[] = [];
    const stopped: [number, string][] = [];
    const q = new PlaybackQueue(ctx, { onTurnDrained: (t) => drained.push(t), onStopped: (t, _at, r) => stopped.push([t, r]) }, () => 0);
    q.enqueue(2, new Float32Array(2400));
    expect(q.isPlaying).toBe(true);
    expect(q.stop("local_barge_in")).toBe(2);
    expect(sources[0].stopped).toBe(true);
    expect(stopped).toEqual([[2, "local_barge_in"]]);
    q.enqueue(2, new Float32Array(2400));
    expect(sources).toHaveLength(1);
    q.markComplete(2);
    expect(drained).toEqual([]);
    q.enqueue(3, new Float32Array(10));
    expect(sources).toHaveLength(2);
  });
});
