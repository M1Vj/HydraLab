import { describe, expect, test } from "bun:test";
import * as Y from "yjs";
import { attachCollaborationHandlers, buildCollaborationWsUrl, canPersistCollaborationDraft } from "./HydraMarkdownEditor";

function toBase64(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function createFakeSocket() {
  const sent: string[] = [];
  const listeners = new Map<string, Set<(event: Event) => void>>();
  const socket = {
    readyState: 1,
    send: (payload: string) => {
      sent.push(payload);
    },
    addEventListener: (type: string, fn: EventListenerOrEventListenerObject) => {
      if (typeof fn !== "function") return;
      const set = listeners.get(type) ?? new Set();
      set.add(fn);
      listeners.set(type, set);
    },
    removeEventListener: (type: string, fn: EventListenerOrEventListenerObject) => {
      if (typeof fn !== "function") return;
      listeners.get(type)?.delete(fn);
    },
    emit: (type: string, event: Partial<MessageEvent> = {}) => {
      for (const fn of Array.from(listeners.get(type) ?? [])) {
        fn(event as Event);
      }
    },
  };
  return { socket, sent };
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
    const { socket, sent } = createFakeSocket();

    const remoteDocs: string[] = [];
    const hydratedStates: boolean[] = [];
    let remoteSyncCalls = 0;
    attachCollaborationHandlers(clientDoc, socket, {
      permission: "edit",
      initialDraft: "Hello",
      onRemoteDocument: (val) => remoteDocs.push(val),
      onSyncState: () => {},
      onHydrated: (ready) => hydratedStates.push(ready),
      withRemoteSync: (fn) => {
        remoteSyncCalls += 1;
        fn();
      },
    });

    // Server sends presence (replay_count: 1) followed by replayed update
    socket.emit("message", { data: JSON.stringify({ type: "presence", replay_count: 1 }) });
    // Still waiting on the 1 replayed update before hydration completes
    expect(hydratedStates).toEqual([]);
    socket.emit("message", { data: JSON.stringify({ type: "document-update", update: toBase64(serverUpdate) }) });

    expect(hydratedStates).toEqual([true]);
    expect(remoteSyncCalls).toBe(1);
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
    const { socket, sent } = createFakeSocket();

    attachCollaborationHandlers(clientDoc, socket, {
      permission: "read",
      initialDraft: "Draft text",
      onRemoteDocument: () => {},
      onSyncState: () => {},
    });

    socket.emit("message", { data: JSON.stringify({ type: "presence", replay_count: 0 }) });

    expect(clientDoc.getText("markdown").toString()).toBe("Draft text");
    expect(sent).toEqual([]);
  });

  test("falls back to initialDraft on WebSocket close/error before presence and blocks pre-sync/read-only saves", () => {
    const clientDoc = new Y.Doc();
    const { socket, sent } = createFakeSocket();
    const states: string[] = [];
    const hydratedStates: boolean[] = [];
    const remoteDocs: string[] = [];

    attachCollaborationHandlers(clientDoc, socket, {
      permission: "edit",
      initialDraft: "Existing note body",
      onRemoteDocument: (val) => remoteDocs.push(val),
      onSyncState: (s) => states.push(s),
      onHydrated: (ready) => hydratedStates.push(ready),
    });

    // Before hydration, saving must be blocked so an early blur never overwrites disk with ""
    expect(
      canPersistCollaborationDraft({ collaborationEnabled: true, permission: "edit", hydrated: false, isSaving: false }),
    ).toBe(false);
    // Read-only / comment collaborators must never persist drafts
    expect(
      canPersistCollaborationDraft({ collaborationEnabled: true, permission: "read", hydrated: true, isSaving: false }),
    ).toBe(false);

    // WebSocket closes with 1008 before presence -> restores initialDraft and marks hydrated
    socket.emit("close");
    expect(clientDoc.getText("markdown").toString()).toBe("Existing note body");
    expect(remoteDocs).toEqual(["Existing note body"]);
    expect(hydratedStates).toEqual([true]);
    expect(states).toEqual(["offline"]);
    expect(sent).toEqual([]);
    expect(
      canPersistCollaborationDraft({ collaborationEnabled: true, permission: "edit", hydrated: true, isSaving: false }),
    ).toBe(true);
  });

  test("dispose() detaches listeners so async close/message after teardown never clobbers the next document", () => {
    const clientDoc = new Y.Doc();
    const { socket, sent } = createFakeSocket();
    const states: string[] = [];
    const hydratedStates: boolean[] = [];
    const remoteDocs: string[] = [];

    const dispose = attachCollaborationHandlers(clientDoc, socket, {
      permission: "edit",
      initialDraft: "Old Note A",
      onRemoteDocument: (val) => remoteDocs.push(val),
      onSyncState: (s) => states.push(s),
      onHydrated: (ready) => hydratedStates.push(ready),
    });

    dispose();
    // Simulate async browser close firing after effect cleanup on note switch
    socket.emit("close");
    socket.emit("error");
    socket.emit("message", { data: JSON.stringify({ type: "presence", replay_count: 0 }) });
    clientDoc.getText("markdown").insert(0, "should not send");

    expect(remoteDocs).toEqual([]);
    expect(hydratedStates).toEqual([]);
    expect(states).toEqual([]);
    expect(sent).toEqual([]);
  });

  test("ignores pre-presence broadcasts, peer presence frames, interleaved live updates, and blocks save on mid-replay disconnect", () => {
    const doc1 = new Y.Doc();
    doc1.getText("markdown").insert(0, "Part1 ");
    const replay1 = Y.encodeStateAsUpdate(doc1);

    const docLive = new Y.Doc();
    docLive.getText("markdown").insert(0, "Live ");
    const liveUpdate = Y.encodeStateAsUpdate(docLive);

    const clientDoc = new Y.Doc();
    const { socket } = createFakeSocket();
    const hydratedStates: boolean[] = [];

    attachCollaborationHandlers(clientDoc, socket, {
      permission: "edit",
      initialDraft: "Local fallback",
      onRemoteDocument: () => {},
      onSyncState: () => {},
      onHydrated: (ready) => hydratedStates.push(ready),
    });

    // 1. Live peer update arriving BEFORE server presence must NOT mark hydrated
    socket.emit("message", { data: JSON.stringify({ type: "document-update", update: toBase64(liveUpdate) }) });
    expect(hydratedStates).toEqual([]);

    // 2. Peer-relayed presence frame lacking numeric replay_count must NOT mark hydrated
    socket.emit("message", { data: JSON.stringify({ type: "presence" }) });
    expect(hydratedStates).toEqual([]);

    // 3. Server handshake presence with replay_count: 2 starts replay
    socket.emit("message", { data: JSON.stringify({ type: "presence", replay_count: 2 }) });
    expect(hydratedStates).toEqual([]);

    // 4. First tagged replay + an interleaved live broadcast (replay: false) still leave 1 replay pending
    socket.emit("message", { data: JSON.stringify({ type: "document-update", update: toBase64(replay1), replay: true }) });
    socket.emit("message", { data: JSON.stringify({ type: "document-update", update: toBase64(liveUpdate), replay: false }) });
    expect(hydratedStates).toEqual([]);

    // 5. Socket drops mid-replay before replay #2 arrives -> MUST remain unhydrated (never unlock partial disk overwrite!)
    socket.emit("close");
    expect(hydratedStates).toEqual([]);
  });
});
