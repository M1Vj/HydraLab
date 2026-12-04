import { describe, expect, test } from "bun:test";
import * as Y from "yjs";
import { attachCollaborationHandlers, buildCollaborationWsUrl } from "./HydraMarkdownEditor";

function toBase64(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

describe("HydraMarkdownEditor collaboration helpers", () => {
  test("derives collaboration WebSocket URL from absolute API_BASE_URL or window location", () => {
    const desktopUrl = buildCollaborationWsUrl(
      "proj-1",
      "notes/doc.md",
      "tok-123",
      "http://127.0.0.1:8765/api",
      "tauri://localhost/index.html",
    );
    expect(desktopUrl).toBe("ws://127.0.0.1:8765/api/collaboration/ws/proj-1/notes%2Fdoc.md?token=tok-123");

    const webUrl = buildCollaborationWsUrl(
      "proj-1",
      "notes/doc.md",
      "tok-123",
      "/api",
      "https://hydra.example/workspace",
    );
    expect(webUrl).toBe("wss://hydra.example/api/collaboration/ws/proj-1/notes%2Fdoc.md?token=tok-123");
  });

  test("replaying remote Yjs updates neither echoes back nor duplicates content", () => {
    const originDoc = new Y.Doc();
    originDoc.getText("markdown").insert(0, "Hello");
    const serverUpdate = Y.encodeStateAsUpdate(originDoc);

    const clientDoc = new Y.Doc();
    const sent: string[] = [];
    const listeners: Array<(event: Event) => void> = [];
    const fakeSocket = {
      readyState: 1,
      send: (payload: string) => {
        sent.push(payload);
      },
      addEventListener: (_type: string, fn: EventListenerOrEventListenerObject) => {
        if (typeof fn === "function") listeners.push(fn);
      },
    };

    const remoteDocs: string[] = [];
    attachCollaborationHandlers(clientDoc, fakeSocket, {
      permission: "edit",
      initialDraft: "Hello",
      onRemoteDocument: (val) => remoteDocs.push(val),
      onSyncState: () => {},
    });

    // Server sends presence (replay_count: 1) followed by replayed update
    for (const listener of listeners) {
      listener({ data: JSON.stringify({ type: "presence", replay_count: 1 }) } as MessageEvent);
      listener({ data: JSON.stringify({ type: "document-update", update: toBase64(serverUpdate) }) } as MessageEvent);
    }

    expect(clientDoc.getText("markdown").toString()).toBe("Hello");
    expect(remoteDocs).toEqual(["Hello"]);
    expect(sent).toEqual([]);

    // Local edit by an editor sends exactly one update
    clientDoc.getText("markdown").insert(5, " world");
    expect(sent.length).toBe(1);
    expect(clientDoc.getText("markdown").toString()).toBe("Hello world");
  });

  test("read-only collaborator never sends document-update frames on empty-room seed", () => {
    const clientDoc = new Y.Doc();
    const sent: string[] = [];
    const listeners: Array<(event: Event) => void> = [];
    const fakeSocket = {
      readyState: 1,
      send: (payload: string) => sent.push(payload),
      addEventListener: (_type: string, fn: EventListenerOrEventListenerObject) => {
        if (typeof fn === "function") listeners.push(fn);
      },
    };

    attachCollaborationHandlers(clientDoc, fakeSocket, {
      permission: "read",
      initialDraft: "Draft text",
      onRemoteDocument: () => {},
      onSyncState: () => {},
    });

    for (const listener of listeners) {
      listener({ data: JSON.stringify({ type: "presence", replay_count: 0 }) } as MessageEvent);
    }

    expect(clientDoc.getText("markdown").toString()).toBe("Draft text");
    expect(sent).toEqual([]);
  });
});
