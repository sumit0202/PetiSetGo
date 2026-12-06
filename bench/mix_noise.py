"""Mix a speech clip with a noise bed at a fixed SNR, reproducibly.

    python bench/mix_noise.py speech_16k.wav dock_noise_16k.wav out.wav --snr 5 --offset 0

Both inputs must be 16 kHz mono 16-bit PCM WAV. The noise is looped from --offset seconds and
scaled so speech-to-noise power equals --snr dB. Use licensed or self-recorded noise and record
the file, offset and SNR next to each trial so the mix can be regenerated.
"""

from __future__ import annotations

import argparse
import array
import math
import wave


def read(path: str) -> array.array:
    with wave.open(path, "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            raise SystemExit(f"{path}: needs 16 kHz mono 16-bit PCM")
        data = array.array("h")
        data.frombytes(w.readframes(w.getnframes()))
        return data


def power(samples: array.array) -> float:
    return sum(s * s for s in samples) / max(1, len(samples))


def mix(speech: array.array, noise: array.array, snr_db: float, offset_samples: int = 0) -> array.array:
    if not noise:
        raise ValueError("empty noise")
    looped = array.array("h", (noise[(offset_samples + i) % len(noise)] for i in range(len(speech))))
    p_speech, p_noise = power(speech), power(looped)
    gain = math.sqrt(p_speech / (p_noise * 10 ** (snr_db / 10))) if p_noise > 0 else 0.0
    return array.array(
        "h", (max(-32768, min(32767, int(s + n * gain))) for s, n in zip(speech, looped, strict=True))
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("speech")
    parser.add_argument("noise")
    parser.add_argument("out")
    parser.add_argument(
        "--snr", type=float, default=5.0, help="speech-to-noise ratio in dB (ordinary dock noise: try 5)"
    )
    parser.add_argument("--offset", type=float, default=0.0, help="start offset into the noise file, seconds")
    args = parser.parse_args()
    mixed = mix(read(args.speech), read(args.noise), args.snr, int(args.offset * 16000))
    with wave.open(args.out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(mixed.tobytes())
    print(f"wrote {args.out} at {args.snr} dB SNR, noise offset {args.offset}s")


if __name__ == "__main__":
    main()
