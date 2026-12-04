import { describe, expect, test } from "bun:test";
import { validateRuntimeDescriptor } from "../../../chrome-extension/src/service-worker";

describe("Chrome extension runtime descriptor validation", () => {
  test("accepts valid loopback HydraLab runtime descriptor in ports 8765-8799", () => {
    const validated = validateRuntimeDescriptor({
      host: "127.0.0.1",
      port: 8765,
      scheme: "http",
      base_url: "http://127.0.0.1:8765/",
      handshake_nonce: "nonce-abc123",
    });
    expect(validated).toEqual({
      host: "127.0.0.1",
      port: 8765,
      scheme: "http",
      base_url: "http://127.0.0.1:8765",
      handshake_nonce: "nonce-abc123",
    });
  });

  test("rejects non-loopback hosts, out-of-range ports, mismatched base_url, and empty nonce", () => {
    expect(() =>
      validateRuntimeDescriptor({
        host: "evil.example",
        port: 8765,
        scheme: "https",
        base_url: "https://evil.example:8765",
        handshake_nonce: "abc",
      }),
    ).toThrow();

    expect(() =>
      validateRuntimeDescriptor({
        host: "127.0.0.1",
        port: 9222,
        scheme: "http",
        base_url: "http://127.0.0.1:9222",
        handshake_nonce: "abc",
      }),
    ).toThrow();

    expect(() =>
      validateRuntimeDescriptor({
        host: "127.0.0.1",
        port: 8765,
        scheme: "http",
        base_url: "http://evil.example:8765",
        handshake_nonce: "abc",
      }),
    ).toThrow();

    expect(() =>
      validateRuntimeDescriptor({
        host: "127.0.0.1",
        port: 8765,
        scheme: "http",
        base_url: "http://127.0.0.1:8765",
        handshake_nonce: "   ",
      }),
    ).toThrow();
  });
});
