export class MicError extends Error {
  readonly code: "insecure_context" | "unsupported" | "denied" | "no_device" | "failed";
  constructor(code: MicError["code"], message: string) {
    super(message);
    this.code = code;
  }
}

export interface MicFrame {
  pcm: ArrayBuffer;
  rms: number;
  t: number;
}

/** Microphone → AudioWorklet → 16 kHz PCM16 frames. Must be started from a user gesture. */
export class Mic {
  private stream: MediaStream | null = null;
  private node: AudioWorkletNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  onMuteChange?: (muted: boolean) => void;
  private readonly ctx: AudioContext;
  private readonly onFrame: (f: MicFrame) => void;

  constructor(ctx: AudioContext, onFrame: (f: MicFrame) => void) {
    this.ctx = ctx;
    this.onFrame = onFrame;
  }

  static checkEnvironment(): MicError | null {
    if (!window.isSecureContext) {
      return new MicError("insecure_context", "Microphone needs HTTPS (or http://localhost). Open the HTTPS URL on the phone.");
    }
    if (!navigator.mediaDevices?.getUserMedia || typeof AudioWorkletNode === "undefined") {
      return new MicError("unsupported", "This browser cannot capture audio. Use a recent Chrome, Edge or Safari.");
    }
    return null;
  }

  async start(): Promise<void> {
    const env = Mic.checkEnvironment();
    if (env) throw env;
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
    } catch (err) {
      const name = (err as DOMException).name;
      if (name === "NotAllowedError" || name === "SecurityError") {
        throw new MicError("denied", "Microphone permission was denied. Allow it in the browser's site settings, or type instead.");
      }
      if (name === "NotFoundError") throw new MicError("no_device", "No microphone was found.");
      throw new MicError("failed", `Microphone failed: ${name}`);
    }
    const track = this.stream.getAudioTracks()[0];
    track.onmute = () => this.onMuteChange?.(true);
    track.onunmute = () => this.onMuteChange?.(false);
    await this.ctx.audioWorklet.addModule("/capture-worklet.js");
    this.source = this.ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(this.ctx, "capture-processor");
    this.node.port.onmessage = (e: MessageEvent<{ pcm: ArrayBuffer; rms: number }>) =>
      this.onFrame({ pcm: e.data.pcm, rms: e.data.rms, t: performance.now() });
    this.source.connect(this.node);
    // Keep the node pulled by the graph without playing the microphone back.
    this.sink = this.ctx.createGain();
    this.sink.gain.value = 0;
    this.node.connect(this.sink).connect(this.ctx.destination);
  }

  private sink: GainNode | null = null;

  get echoCancellation(): boolean | undefined {
    const value: unknown = this.stream?.getAudioTracks()[0]?.getSettings().echoCancellation;
    if (value === undefined) return undefined;
    return typeof value === "boolean" ? value : value !== "none";
  }

  stop(): void {
    this.source?.disconnect();
    this.node?.disconnect();
    this.sink?.disconnect();
    this.sink = null;
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
    this.node = null;
    this.source = null;
  }
}
