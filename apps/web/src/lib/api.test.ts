import { afterEach, describe, expect, test } from "bun:test";
import { createApiClient, HydraApiError } from "./api";

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
});

describe("api client error normalization", () => {
  test("maps 401/403 to permission denied", async () => {
    globalThis.fetch = async () => new Response(JSON.stringify({ detail: "Forbidden" }), { status: 403, headers: { "content-type": "application/json" } });
    const client = createApiClient("/api", 100);

    await expect(client.get("/api/settings")).rejects.toMatchObject({ kind: "permission-denied", status: 403 });
  });

  test("maps user-initiated consent errors to consent-required", async () => {
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ detail: { reason: "user-initiated-save-required" } }), { status: 403, headers: { "content-type": "application/json" } });
    const client = createApiClient("/api", 100);

    await expect(client.post("/api/sources/save", {})).rejects.toMatchObject({ kind: "consent-required", status: 403 });
  });

  test("maps thrown fetch errors to network", async () => {
    globalThis.fetch = async () => {
      throw new Error("offline");
    };
    const client = createApiClient("/api", 100);

    await expect(client.get("/api/events")).rejects.toBeInstanceOf(HydraApiError);
    await expect(client.get("/api/events")).rejects.toMatchObject({ kind: "network" });
  });

  test("preserves plain-text HTTP error bodies without double-reading response stream", async () => {
    globalThis.fetch = async () => new Response("502 Bad Gateway from proxy", { status: 502, headers: { "content-type": "text/plain" } });
    const client = createApiClient("/api", 100);

    await expect(client.get("/api/settings")).rejects.toMatchObject({
      kind: "http",
      status: 502,
      message: "502 Bad Gateway from proxy",
    });
  });

  test("classifies 403 JSON responses without detail/message as permission-denied, not network", async () => {
    globalThis.fetch = async () => new Response(JSON.stringify({ error: "forbidden" }), { status: 403, headers: { "content-type": "application/json" } });
    const client = createApiClient("/api", 100);

    await expect(client.get("/api/settings")).rejects.toMatchObject({
      kind: "permission-denied",
      status: 403,
      message: "forbidden",
    });
  });

  test("stream handles CRLF delimiters, trailing buffered event, and normalizes network throws", async () => {
    const encoder = new TextEncoder();
    globalThis.fetch = async () =>
      new Response(
        new ReadableStream({
          start(controller) {
            controller.enqueue(encoder.encode('data: {"type":"status","content":"first"}\r\n\r\ndata: {"type":"done"}'));
            controller.close();
          },
        }),
        { status: 200, headers: { "content-type": "text/event-stream" } },
      );
    const client = createApiClient("/api", 100);
    const events: unknown[] = [];
    await client.stream("/api/chat/completions", {}, (evt) => events.push(evt));
    expect(events).toEqual([{ type: "status", content: "first" }, { type: "done" }]);

    globalThis.fetch = async () => {
      throw new Error("connection reset");
    };
    await expect(client.stream("/api/chat/completions", {}, () => {})).rejects.toBeInstanceOf(HydraApiError);

    // Mid-stream reader errors and malformed SSE JSON payloads also normalize to HydraApiError
    globalThis.fetch = async () =>
      new Response(
        new ReadableStream({
          pull() {
            throw new TypeError("socket dropped mid-stream");
          },
        }),
        { status: 200, headers: { "content-type": "text/event-stream" } },
      );
    await expect(client.stream("/api/chat/completions", {}, () => {})).rejects.toBeInstanceOf(HydraApiError);

    globalThis.fetch = async () =>
      new Response(
        new ReadableStream({
          start(controller) {
            controller.enqueue(encoder.encode("data: {not-valid-json\n\n"));
            controller.close();
          },
        }),
        { status: 200, headers: { "content-type": "text/event-stream" } },
      );
    await expect(client.stream("/api/chat/completions", {}, () => {})).rejects.toBeInstanceOf(HydraApiError);

    // HTTP error with { detail: null } does not stringify as "null"
    globalThis.fetch = async () =>
      new Response('{"detail":null}', { status: 500, statusText: "Internal Server Error" });
    try {
      await client.get("/api/null-detail");
      expect.unreachable("expected HydraApiError");
    } catch (error) {
      expect(error).toBeInstanceOf(HydraApiError);
      expect((error as HydraApiError).message).not.toBe("null");
    }
  });
});
