/**
 * Client-side end-of-speech detector used only for timing and local barge-in, never for
 * understanding. Energy threshold adapts to the noise floor (dock noise), with an onset of
 * `onsetFrames` voiced frames and an end after `hangoverMs` of silence. The reported end time
 * is the last voiced frame, so latency is measured from when the worker actually stopped.
 */
export interface VadEvent {
  type: "speech_start" | "speech_end";
  t: number;
}

export class EndpointDetector {
  private floor = 0.01;
  private frames = 0;
  private readonly calibrationFrames = 12;
  private voicedRun = 0;
  private speaking = false;
  private lastVoiced = 0;
  private readonly frameMs: number;
  private readonly onsetFrames: number;
  private readonly hangoverMs: number;
  private readonly minThreshold: number;

  constructor(opts: { frameMs?: number; onsetFrames?: number; hangoverMs?: number; minThreshold?: number } = {}) {
    this.frameMs = opts.frameMs ?? 40;
    this.onsetFrames = opts.onsetFrames ?? 2;
    this.hangoverMs = opts.hangoverMs ?? 500;
    this.minThreshold = opts.minThreshold ?? 0.02;
  }

  get threshold(): number {
    return Math.max(this.minThreshold, this.floor * 3);
  }

  get isSpeaking(): boolean {
    return this.speaking;
  }

  /** Feed one frame's RMS with the frame's end timestamp (ms). */
  push(rms: number, t: number): VadEvent | null {
    this.frames++;
    if (this.frames <= this.calibrationFrames) {
      // Learn the ambient level (dock noise) before detecting speech.
      this.floor = this.frames === 1 ? rms : this.floor * 0.8 + rms * 0.2;
      return null;
    }
    const voiced = rms > this.threshold;
    // The floor rises slowly even while "voiced" so steady machine noise cannot pin the detector on.
    if (voiced) this.floor = this.floor * 0.995 + rms * 0.005;
    else if (!this.speaking) this.floor = this.floor * 0.9 + rms * 0.1;
    this.floor = Math.max(0.001, this.floor);
    if (voiced) {
      this.voicedRun++;
      this.lastVoiced = t;
      if (!this.speaking && this.voicedRun >= this.onsetFrames) {
        this.speaking = true;
        return { type: "speech_start", t: t - this.frameMs * (this.onsetFrames - 1) };
      }
      return null;
    }
    this.voicedRun = 0;
    if (this.speaking && t - this.lastVoiced >= this.hangoverMs) {
      this.speaking = false;
      return { type: "speech_end", t: this.lastVoiced };
    }
    return null;
  }
}
