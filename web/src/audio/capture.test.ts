import { afterEach, describe, expect, it, vi } from "vitest";
import { Mic, MicError } from "./capture";

function setSecure(value: boolean) {
  Object.defineProperty(window, "isSecureContext", { value, configurable: true });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Mic", () => {
  it("refuses to start outside a secure context (phone on plain http)", async () => {
    setSecure(false);
    const err = await new Mic({} as AudioContext, () => undefined).start().catch((e) => e);
    expect(err).toBeInstanceOf(MicError);
    expect((err as MicError).code).toBe("insecure_context");
  });

  it("maps a denied permission to a visible, typed error", async () => {
    setSecure(true);
    vi.stubGlobal("AudioWorkletNode", class {});
    vi.stubGlobal("navigator", {
      mediaDevices: { getUserMedia: () => Promise.reject(new DOMException("denied", "NotAllowedError")) },
    });
    const err = await new Mic({} as AudioContext, () => undefined).start().catch((e) => e);
    expect((err as MicError).code).toBe("denied");
    expect((err as MicError).message).toMatch(/type instead/);
  });

  it("reports a missing microphone", async () => {
    setSecure(true);
    vi.stubGlobal("AudioWorkletNode", class {});
    vi.stubGlobal("navigator", {
      mediaDevices: { getUserMedia: () => Promise.reject(new DOMException("none", "NotFoundError")) },
    });
    const err = await new Mic({} as AudioContext, () => undefined).start().catch((e) => e);
    expect((err as MicError).code).toBe("no_device");
  });
});
