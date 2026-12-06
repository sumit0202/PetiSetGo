export const OUTPUT_RATE = 24000;

/** Server audio frames: 4-byte little-endian turn id followed by PCM16 mono at 24 kHz. */
export function parseAudioFrame(buf: ArrayBuffer): { turn: number; samples: Float32Array } {
  const view = new DataView(buf);
  const turn = view.getUint32(0, true);
  const count = (buf.byteLength - 4) >> 1;
  const samples = new Float32Array(count);
  for (let i = 0; i < count; i++) samples[i] = view.getInt16(4 + i * 2, true) / 0x8000;
  return { turn, samples };
}
