import { OUTPUT_RATE } from "./pcm";

/** Minimal surface of AudioContext the player needs (lets tests use a fake clock). */
export interface PlayerContext {
  currentTime: number;
  baseLatency?: number;
  outputLatency?: number;
  destination: AudioNode;
  createBuffer(channels: number, length: number, sampleRate: number): AudioBuffer;
  createBufferSource(): AudioBufferSourceNode;
}

export interface PlayerEvents {
  /** First sample of a turn is scheduled; `audibleAt` is a performance.now() estimate. */
  onTurnAudible?(turn: number, audibleAt: number): void;
  /** Every scheduled sample of a completed turn has played. */
  onTurnDrained?(turn: number): void;
  /** Playback was cut; `at` is performance.now(). */
  onStopped?(turn: number, at: number, reason: string): void;
}

/**
 * Gapless scheduling of streamed PCM chunks per model turn, with immediate cancellation.
 * A turn counts as played only after the server marked it complete and its last source ended.
 */
export class PlaybackQueue {
  private nextTime = 0;
  private sources = new Map<number, Set<AudioBufferSourceNode>>();
  private completed = new Set<number>();
  private audible = new Set<number>();
  private cancelled = new Set<number>();
  private drained = new Set<number>();
  currentTurn = 0;
  private readonly ctx: PlayerContext;
  private readonly events: PlayerEvents;
  private readonly now: () => number;
  private readonly output: AudioNode;

  constructor(ctx: PlayerContext, events: PlayerEvents = {}, now: () => number = () => performance.now(), output?: AudioNode) {
    this.ctx = ctx;
    this.events = events;
    this.now = now;
    this.output = output ?? ctx.destination;
  }

  get isPlaying(): boolean {
    for (const set of this.sources.values()) if (set.size > 0) return true;
    return false;
  }

  enqueue(turn: number, samples: Float32Array): void {
    if (this.cancelled.has(turn) || samples.length === 0) return;
    this.currentTurn = turn;
    const buffer = this.ctx.createBuffer(1, samples.length, OUTPUT_RATE);
    buffer.copyToChannel(samples as Float32Array<ArrayBuffer>, 0);
    const src = this.ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(this.output);
    const startAt = Math.max(this.ctx.currentTime + 0.02, this.nextTime);
    src.start(startAt);
    this.nextTime = startAt + buffer.duration;
    if (!this.audible.has(turn)) {
      this.audible.add(turn);
      const latency = (this.ctx.outputLatency ?? 0) || (this.ctx.baseLatency ?? 0);
      this.events.onTurnAudible?.(turn, this.now() + (startAt - this.ctx.currentTime + latency) * 1000);
    }
    let set = this.sources.get(turn);
    if (!set) this.sources.set(turn, (set = new Set()));
    set.add(src);
    src.onended = () => {
      set.delete(src);
      this.maybeDrained(turn);
    };
  }

  markComplete(turn: number): void {
    this.completed.add(turn);
    this.maybeDrained(turn);
  }

  private maybeDrained(turn: number): void {
    if (this.cancelled.has(turn) || this.drained.has(turn) || !this.completed.has(turn)) return;
    if ((this.sources.get(turn)?.size ?? 0) > 0) return;
    this.drained.add(turn);
    this.events.onTurnDrained?.(turn);
  }

  /** Stop everything now (barge-in or provider interruption). Returns the turn that was cut, if any. */
  stop(reason: string, turn?: number): number | null {
    const playing = this.isPlaying;
    const target = turn ?? this.currentTurn;
    for (const [t, set] of this.sources) {
      for (const src of set) {
        src.onended = null;
        try {
          src.stop();
        } catch {
          /* already stopped */
        }
      }
      set.clear();
      if (!this.drained.has(t)) this.cancelled.add(t);
    }
    if (turn !== undefined) this.cancelled.add(turn);
    this.nextTime = 0;
    if (playing) {
      this.events.onStopped?.(target, this.now(), reason);
      return target;
    }
    return null;
  }
}
