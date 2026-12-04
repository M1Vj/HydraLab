import React, { useEffect, useMemo, useRef, useState } from "react";
import { Check, Code2, Columns2, Eye, MessageSquare, Quote, Save, Users, WifiOff, X } from "lucide-react";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { markdown } from "@codemirror/lang-markdown";
import { defaultHighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { EditorState, StateEffect, type Range } from "@codemirror/state";
import { Decoration, DecorationSet, EditorView, keymap, ViewPlugin, ViewUpdate, WidgetType } from "@codemirror/view";
import * as Y from "yjs";
import { yCollab } from "y-codemirror.next";
import { commandRegistry } from "../../core/commands";
import { API_BASE_URL } from "../../lib/api";
import {
  applyInlineSuggestion,
  buildSelectionContext,
  decorateMarkdown,
  insertCitationToken,
  nextEditorMode,
  recoverableAutosaveState,
  renderMarkdownPreview,
  type CitationOption,
  type EditorMode,
  type InlineSuggestion,
  type NoteOption,
  type TextHighlight,
} from "../../lib/editor/markdown";

type SaveState = "saved" | "dirty" | "saving" | "failed";
type SyncState = "offline" | "connecting" | "synced" | "syncing" | "conflict" | "revoked";
type CollaborationPermission = "read" | "comment" | "edit";
type RemoteUser = { id: string; displayName: string; color?: string };
type CollaborationConfig = {
  enabled: boolean;
  projectId: string;
  documentId: string;
  syncState: SyncState;
  permission: CollaborationPermission;
  remoteUsers: RemoteUser[];
};
type InlineComment = { id: string; author: string; range: string; text: string };

// The dynamic data the decoration plugin renders. Held in a ref and read live so
// data changes never re-run the EditorView-creation effect (which would destroy
// and rebuild the whole editor — and cursor/undo — on every keystroke, since the
// parent hands fresh array identities each render).
type DecorationData = {
  notes: NoteOption[];
  citations: CitationOption[];
  highlights: TextHighlight[];
  suggestions: InlineSuggestion[];
  onAcceptSuggestion: (suggestion: InlineSuggestion) => void;
  onRejectSuggestion: (suggestion: InlineSuggestion) => void;
};

// A no-op transaction effect that tells the decoration plugin to rebuild from the
// latest ref data without touching the document or recreating the view.
const redecorate = StateEffect.define<void>();

export function HydraMarkdownEditor({
  fileRef,
  value,
  notes,
  citations,
  highlights = [],
  suggestions = [],
  trustOrigin = "user",
  collaboration,
  onChange,
  onSave,
}: {
  fileRef: string;
  value: string;
  notes: NoteOption[];
  citations: CitationOption[];
  highlights?: TextHighlight[];
  suggestions?: InlineSuggestion[];
  trustOrigin?: "user" | "assistant" | "untrusted";
  collaboration?: CollaborationConfig;
  onChange: (value: string) => void;
  onSave: (value: string) => Promise<void> | void;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  const collaborationRef = useRef<{ doc: Y.Doc; awareness: LocalAwareness; socket: WebSocket | null; dispose: () => void } | null>(null);
  const collabHydratedRef = useRef(!collaboration?.enabled);
  const applyingRemoteRef = useRef(false);
  const valueRef = useRef(value);
  const fileRefPrev = useRef(fileRef);
  const onChangeRef = useRef(onChange);
  const onSaveRef = useRef(onSave);
  const isSavingRef = useRef(false);
  const lastEditAtRef = useRef(Date.now());
  const canEditDocument = !collaboration?.enabled || collaboration.permission === "edit";
  const canEditRef = useRef(canEditDocument);
  canEditRef.current = canEditDocument;
  const dataRef = useRef<DecorationData>({ notes, citations, highlights, suggestions, onAcceptSuggestion, onRejectSuggestion });
  onChangeRef.current = onChange;
  onSaveRef.current = onSave;
  const [mode, setMode] = useState<EditorMode>("live");
  const [draft, setDraft] = useState(value);
  const [saveState, setSaveState] = useState<SaveState>("saved");
  const [runtimeSyncState, setRuntimeSyncState] = useState<SyncState>(collaboration?.syncState ?? "offline");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerQuery, setPickerQuery] = useState("");
  const [commentOpen, setCommentOpen] = useState(false);
  const [commentDraft, setCommentDraft] = useState("");
  const [comments, setComments] = useState<InlineComment[]>([]);
  const [lastLatencyMs, setLastLatencyMs] = useState<number | null>(null);

  const context = useMemo(() => ({ notes, citations, highlights }), [notes, citations, highlights]);
  const preview = useMemo(() => renderMarkdownPreview(draft, context), [draft, context]);
  const filteredCitations = citations.filter((citation) => {
    const needle = pickerQuery.toLowerCase();
    return !needle || citation.title.toLowerCase().includes(needle) || citation.key.toLowerCase().includes(needle);
  });

  useEffect(() => {
    const fileChanged = fileRefPrev.current !== fileRef;
    fileRefPrev.current = fileRef;
    const isLocalEcho = !fileChanged && value === valueRef.current;
    valueRef.current = value;
    setDraft(value);
    if (!isLocalEcho) {
      setSaveState("saved");
    }
    if (viewRef.current && viewRef.current.state.doc.toString() !== value) {
      viewRef.current.dispatch({
        changes: { from: 0, to: viewRef.current.state.doc.length, insert: value },
      });
    }
  }, [value, fileRef]);

  // Keep the decoration data ref current on every render (cheap; no view churn).
  useEffect(() => {
    dataRef.current = { notes, citations, highlights, suggestions, onAcceptSuggestion, onRejectSuggestion };
  });

  // When the rendered data changes, tell the plugin to rebuild decorations in
  // place instead of recreating the whole editor.
  useEffect(() => {
    viewRef.current?.dispatch({ effects: redecorate.of() });
  }, [notes, citations, highlights, suggestions]);

  useEffect(() => {
    commandRegistry.register({ id: "editor.toggle-mode", title: "Toggle Markdown editor mode", run: () => setMode((current) => nextEditorMode(current)) });
    commandRegistry.register({ id: "editor.insert-citation", title: "Insert citation token", run: () => setPickerOpen(true) });
  }, []);

  useEffect(() => {
    setRuntimeSyncState(collaboration?.enabled ? collaboration.syncState : "offline");
  }, [collaboration?.enabled, collaboration?.syncState]);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    let effectDisposed = false;
    const lineSeparator = valueRef.current.includes("\r\n") ? "\r\n" : "\n";
    collabHydratedRef.current = !collaboration?.enabled;
    const collaborationExtensions = buildCollaborationExtensions({
      collaboration,
      draft: valueRef.current,
      onRemoteDocument: (next) => {
        if (effectDisposed) return;
        valueRef.current = next;
        setDraft(next);
        onChangeRef.current(next);
      },
      onSyncState: (state) => {
        if (effectDisposed) return;
        setRuntimeSyncState(state);
      },
      onHydrated: (ready) => {
        if (effectDisposed) return;
        collabHydratedRef.current = ready;
      },
      withRemoteSync: (fn) => {
        if (effectDisposed) {
          fn();
          return;
        }
        applyingRemoteRef.current = true;
        try {
          fn();
        } finally {
          applyingRemoteRef.current = false;
        }
      },
      ref: collaborationRef,
    });
    const view = new EditorView({
      parent: host,
      state: EditorState.create({
        doc: collaboration?.enabled ? collaborationRef.current?.doc.getText("markdown").toString() ?? valueRef.current : valueRef.current,
        extensions: [
          EditorState.lineSeparator.of(lineSeparator),
          history(),
          markdown(),
          syntaxHighlighting(defaultHighlightStyle),
          keymap.of([...defaultKeymap, ...historyKeymap]),
          EditorState.readOnly.of(Boolean(collaboration?.enabled && collaboration.permission !== "edit")),
          EditorView.editable.of(!collaboration?.enabled || collaboration.permission === "edit"),
          ...collaborationExtensions,
          hydraDecorationPlugin(() => dataRef.current),
          EditorView.lineWrapping,
          EditorView.domEventHandlers({
            blur: () => {
              if (canEditRef.current) {
                void persistDraft(view.state.doc.toString());
              }
              return false;
            },
            keydown: (_event, activeView) => {
              const event = _event as KeyboardEvent;
              if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
                event.preventDefault();
                if (canEditRef.current) {
                  void persistDraft(activeView.state.doc.toString());
                }
                return true;
              }
              if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "e") {
                event.preventDefault();
                setMode((current) => nextEditorMode(current));
                return true;
              }
              if (event.key === "@") {
                setPickerOpen(true);
              }
              return false;
            },
          }),
          EditorView.updateListener.of((update) => {
            if (!update.docChanged) return;
            const started = performance.now();
            const next = update.state.doc.toString();
            valueRef.current = next;
            setDraft(next);
            onChangeRef.current(next);
            if (!applyingRemoteRef.current && canEditRef.current) {
              lastEditAtRef.current = Date.now();
              setSaveState("dirty");
            }
            requestAnimationFrame(() => setLastLatencyMs(Math.round(performance.now() - started)));
          }),
        ],
      }),
    });
    viewRef.current = view;
    return () => {
      effectDisposed = true;
      collaborationRef.current?.dispose();
      collaborationRef.current?.socket?.close();
      view.destroy();
      collaborationRef.current?.doc.destroy();
      collaborationRef.current = null;
      viewRef.current = null;
    };
    // Deliberately NOT depending on notes/citations/highlights/suggestions: those
    // update decorations in place via the ref + redecorate effect above. Rebuild
    // the view only when the document identity or collaboration session changes.
  }, [fileRef, collaboration?.enabled, collaboration?.documentId, collaboration?.projectId, collaboration?.permission]);

  useEffect(() => {
    if (saveState !== "dirty" || !canEditDocument) return;
    const id = window.setInterval(() => {
      const elapsedMs = Date.now() - lastEditAtRef.current;
      const state = recoverableAutosaveState({ dirty: saveState === "dirty", focused: document.activeElement?.closest(".cm-editor") != null, elapsedMs });
      if (state.shouldSave) {
        void persistDraft(valueRef.current);
      }
    }, 500);
    return () => window.clearInterval(id);
  }, [saveState, canEditDocument]);

  function setModeWithAnnouncement(next: EditorMode) {
    setMode(next);
  }

  async function persistDraft(content: string) {
    if (
      !canPersistCollaborationDraft({
        collaborationEnabled: Boolean(collaboration?.enabled),
        permission: collaboration?.permission ?? "edit",
        hydrated: collabHydratedRef.current,
        isSaving: isSavingRef.current,
      })
    ) {
      return;
    }
    isSavingRef.current = true;
    setSaveState("saving");
    try {
      await onSaveRef.current(content);
      setSaveState(valueRef.current === content ? "saved" : "dirty");
    } catch (error) {
      console.error(error);
      setSaveState("failed");
    } finally {
      isSavingRef.current = false;
    }
  }

  function onAcceptSuggestion(suggestion: InlineSuggestion) {
    if (trustOrigin === "untrusted") return;
    const current = viewRef.current?.state.doc.toString() ?? draft;
    const next = applyInlineSuggestion(current, suggestion, "accept");
    viewRef.current?.dispatch({ changes: { from: 0, to: current.length, insert: next } });
  }

  function onRejectSuggestion(_suggestion: InlineSuggestion) {
    setSaveState((current) => current);
  }

  function insertCitation(citation: CitationOption) {
    const view = viewRef.current;
    if (!view) return;
    const cursor = view.state.selection.main.from;
    const result = insertCitationToken(view.state.doc.toString(), cursor, citation.key);
    view.dispatch({
      changes: { from: 0, to: view.state.doc.length, insert: result.content },
      selection: { anchor: result.cursor },
    });
    setPickerOpen(false);
    setPickerQuery("");
    view.focus();
  }

  const selectionContext = viewRef.current
    ? buildSelectionContext({
        fileRef,
        content: draft,
        from: viewRef.current.state.selection.main.from,
        to: viewRef.current.state.selection.main.to,
        mode,
      })
    : buildSelectionContext({ fileRef, content: draft, from: 0, to: 0, mode });

  (window as Window & { hydraMarkdownSelection?: typeof buildSelectionContext }).hydraMarkdownSelection = () => selectionContext;

  const canShowEditor = mode === "source" || mode === "split" || mode === "live";
  const canShowPreview = mode === "live" || mode === "split";
  const syncState = collaboration?.enabled ? runtimeSyncState : "offline";
  const presence = collaboration?.enabled ? collaboration.remoteUsers : [];
  const canComment = Boolean(collaboration?.enabled && collaboration.permission !== "read");

  return (
    <div className="markdown-editor-shell" data-editor-mode={mode}>
      <div className="markdown-toolbar" role="toolbar" aria-label="Markdown editor toolbar">
        <div className="mode-segment" aria-label="Editor mode">
          {(["live", "source", "split"] as EditorMode[]).map((option) => (
            <button
              key={option}
              className={mode === option ? "active" : ""}
              onClick={() => setModeWithAnnouncement(option)}
              aria-pressed={mode === option}
              title={`${option} mode`}
            >
              {option === "live" ? <Eye size={14} /> : option === "source" ? <Code2 size={14} /> : <Columns2 size={14} />}
              <span>{option}</span>
            </button>
          ))}
        </div>
        <button onClick={() => setPickerOpen(true)}>
          <Quote size={14} /> Cite
        </button>
        {canComment && (
          <button onClick={() => setCommentOpen((current) => !current)}>
            <MessageSquare size={14} /> Comment
          </button>
        )}
        <button disabled={!canEditDocument} onClick={() => void persistDraft(viewRef.current?.state.doc.toString() ?? draft)}>
          <Save size={14} /> Save
        </button>
        <span className={`save-indicator ${saveState}`} aria-live="polite">
          {saveState === "dirty" ? "unsaved" : saveState}
        </span>
        <span className={`sync-indicator ${syncState}`} aria-live="polite">
          {syncState === "offline" ? <WifiOff size={13} /> : <Users size={13} />}
          {syncState}
        </span>
        {lastLatencyMs !== null && <span className="latency-indicator">{lastLatencyMs} ms</span>}
      </div>

      {pickerOpen && (
        <div className="citation-picker" role="dialog" aria-label="Citation picker">
          <input value={pickerQuery} onChange={(event) => setPickerQuery(event.target.value)} placeholder="Search title, author, year, DOI or key" autoFocus />
          {citations.length === 0 ? (
            <div className="picker-state">No sources yet. Import or add a source to cite while writing.</div>
          ) : filteredCitations.length === 0 ? (
            <div className="picker-state">No matches</div>
          ) : (
            filteredCitations.map((citation) => (
              <button key={citation.key} onClick={() => insertCitation(citation)}>
                <strong>{citation.title}</strong>
                <span>[@{citation.key}]</span>
              </button>
            ))
          )}
        </div>
      )}

      {commentOpen && (
        <div className="comment-popover" role="dialog" aria-label="Inline comment">
          <textarea value={commentDraft} onChange={(event) => setCommentDraft(event.target.value)} placeholder="Comment on the current selection" />
          <div>
            <button onClick={() => submitInlineComment(selectionContext.fileRef, selectionContext.selection.from, selectionContext.selection.to)}>
              <Check size={13} /> Add
            </button>
            <button onClick={() => setCommentOpen(false)}>
              <X size={13} /> Close
            </button>
          </div>
        </div>
      )}

      <div className="markdown-editor-grid">
        {canShowEditor && <div ref={hostRef} className={mode === "live" ? "editor-pane live" : "editor-pane"} aria-label="CodeMirror 6 Markdown editor" />}
        {canShowPreview && <article className="markdown-preview" dangerouslySetInnerHTML={{ __html: preview }} aria-label="Markdown live preview" />}
      </div>

      <div className="selection-context" aria-label="Selection context">
        <span>{selectionContext.fileRef}</span>
        <span>
          {selectionContext.selection.from}:{selectionContext.selection.to}
        </span>
        {trustOrigin === "untrusted" && <span className="status-pill warning">untrusted text routes edits to Review Inbox</span>}
        {presence.length > 0 && (
          <span className="presence-list" aria-label="Remote collaborators">
            {presence.map((user) => user.displayName).join(", ")}
          </span>
        )}
        {collaboration?.enabled && <span className="status-pill">{collaboration.permission}</span>}
        {comments.length > 0 && <span>{comments.length} comments</span>}
      </div>
    </div>
  );

  function submitInlineComment(file: string, from: number, to: number) {
    if (!canComment || !commentDraft.trim()) return;
    const author = window.localStorage.getItem("hydra:collaboration:displayName") || "Local researcher";
    setComments((current) => [
      ...current,
      {
        id: `${Date.now()}`,
        author,
        range: `${file}:${from}-${to}`,
        text: commentDraft.trim(),
      },
    ]);
    setCommentDraft("");
    setCommentOpen(false);
  }
}

const REMOTE_YJS_ORIGIN = Symbol("hydra-remote-yjs-update");

export function buildCollaborationWsUrl(
  projectId: string,
  documentId: string,
  token: string,
  apiBaseUrl: string = API_BASE_URL,
  locationHref: string = typeof window !== "undefined" ? window.location.href : "http://127.0.0.1:8765/",
): string {
  const path = `/api/collaboration/ws/${encodeURIComponent(projectId)}/${encodeURIComponent(documentId)}`;
  const normalizedBase = apiBaseUrl.replace(/\/$/, "");
  const isAbsoluteApi = /^https?:\/\//i.test(normalizedBase);
  const baseOrigin = isAbsoluteApi ? new URL(normalizedBase).origin : locationHref;
  const url = new URL(path, baseOrigin);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  url.searchParams.set("token", token);
  return url.toString();
}

export function canPersistCollaborationDraft(opts: {
  collaborationEnabled: boolean;
  permission: CollaborationPermission;
  hydrated: boolean;
  isSaving: boolean;
}): boolean {
  if (opts.isSaving) return false;
  if (opts.collaborationEnabled && opts.permission !== "edit") return false;
  if (opts.collaborationEnabled && !opts.hydrated) return false;
  return true;
}

export function attachCollaborationHandlers(
  doc: Y.Doc,
  socket: Pick<WebSocket, "readyState" | "send" | "addEventListener"> & {
    removeEventListener?: WebSocket["removeEventListener"];
  },
  options: {
    permission: CollaborationPermission;
    initialDraft: string;
    onRemoteDocument: (value: string) => void;
    onSyncState: (state: SyncState) => void;
    onHydrated?: (hydrated: boolean) => void;
    withRemoteSync?: (fn: () => void) => void;
  },
): () => void {
  const OPEN_STATE = typeof WebSocket !== "undefined" ? WebSocket.OPEN : 1;
  let disposed = false;
  let hydrated = false;
  let presenceReceived = false;
  let expectedReplays = 0;
  let receivedReplays = 0;

  const applyRemote = (fn: () => void) => {
    if (options.withRemoteSync) {
      options.withRemoteSync(fn);
    } else {
      fn();
    }
  };

  const markHydrated = () => {
    if (disposed || hydrated) return;
    hydrated = true;
    options.onHydrated?.(true);
  };

  const fallbackToLocalDraft = () => {
    if (disposed) return;
    if (!hydrated) {
      if (!presenceReceived) {
        // Socket failed/closed before server presence (e.g., backend offline,
        // revoked token, or 1008 excluded doc): restore local draft and allow
        // local editing/saving.
        const ytext = doc.getText("markdown");
        if (ytext.length === 0 && options.initialDraft.length > 0) {
          applyRemote(() => {
            doc.transact(() => {
              ytext.insert(0, options.initialDraft);
            }, REMOTE_YJS_ORIGIN);
          });
          options.onRemoteDocument(options.initialDraft);
        }
        markHydrated();
      }
      // If presence arrived with expectedReplays > receivedReplays, the socket
      // dropped mid-replay; keep hydrated=false so partial state can never
      // overwrite the full file on disk.
    }
    options.onSyncState("offline");
  };

  const onDocUpdate = (update: Uint8Array, origin: unknown) => {
    if (disposed) return;
    if (origin === REMOTE_YJS_ORIGIN || options.permission !== "edit") return;
    if (socket.readyState !== OPEN_STATE) return;
    socket.send(JSON.stringify({ type: "document-update", update: bytesToBase64(update) }));
  };

  const onMessage = (event: Event) => {
    if (disposed) return;
    try {
      const data = (event as MessageEvent).data;
      const payload = JSON.parse(String(data)) as {
        type?: string;
        update?: string;
        content?: string;
        replay_count?: number;
        replay?: boolean;
      };
      if (payload.type === "document-update" && payload.update) {
        applyRemote(() => {
          Y.applyUpdate(doc, base64ToBytes(payload.update as string), REMOTE_YJS_ORIGIN);
        });
        if (presenceReceived && !hydrated) {
          const isReplayFrame = payload.replay === true || (payload.replay === undefined && receivedReplays < expectedReplays);
          if (isReplayFrame) {
            receivedReplays += 1;
          }
          if (receivedReplays >= expectedReplays) {
            markHydrated();
          }
        }
        options.onRemoteDocument(doc.getText("markdown").toString());
        if (hydrated) {
          options.onSyncState("synced");
        }
      }
      if (payload.type === "document-snapshot" && typeof payload.content === "string") {
        const ytext = doc.getText("markdown");
        applyRemote(() => {
          doc.transact(() => {
            ytext.delete(0, ytext.length);
            ytext.insert(0, payload.content as string);
          }, REMOTE_YJS_ORIGIN);
        });
        presenceReceived = true;
        markHydrated();
        options.onRemoteDocument(payload.content);
        options.onSyncState("synced");
      }
      if (payload.type === "presence" && typeof payload.replay_count === "number") {
        // Only the server handshake presence carries a numeric replay_count;
        // peer-relayed presence frames omit it and must not alter hydration.
        const ytext = doc.getText("markdown");
        if (!presenceReceived) {
          presenceReceived = true;
          expectedReplays = Math.max(0, payload.replay_count);
          receivedReplays = 0;
          if (expectedReplays === 0) {
            if (ytext.length === 0 && options.initialDraft.length > 0) {
              applyRemote(() => {
                doc.transact(
                  () => {
                    ytext.insert(0, options.initialDraft);
                  },
                  options.permission === "edit" ? undefined : REMOTE_YJS_ORIGIN,
                );
              });
            }
            markHydrated();
          }
        }
        if (hydrated) {
          options.onSyncState("synced");
        }
      }
    } catch (error) {
      console.error(error);
    }
  };

  socket.addEventListener("close", fallbackToLocalDraft);
  socket.addEventListener("error", fallbackToLocalDraft);
  socket.addEventListener("message", onMessage);
  doc.on("update", onDocUpdate);

  return () => {
    disposed = true;
    doc.off("update", onDocUpdate);
    socket.removeEventListener?.("close", fallbackToLocalDraft);
    socket.removeEventListener?.("error", fallbackToLocalDraft);
    socket.removeEventListener?.("message", onMessage);
  };
}

function buildCollaborationExtensions({
  collaboration,
  draft,
  onRemoteDocument,
  onSyncState,
  onHydrated,
  withRemoteSync,
  ref,
}: {
  collaboration: CollaborationConfig | undefined;
  draft: string;
  onRemoteDocument: (value: string) => void;
  onSyncState: (state: SyncState) => void;
  onHydrated: (hydrated: boolean) => void;
  withRemoteSync: (fn: () => void) => void;
  ref: React.MutableRefObject<{ doc: Y.Doc; awareness: LocalAwareness; socket: WebSocket | null; dispose: () => void } | null>;
}) {
  if (!collaboration?.enabled) return [];
  const doc = new Y.Doc();
  const ytext = doc.getText("markdown");
  const awareness = new LocalAwareness(doc);
  const displayName = window.localStorage.getItem("hydra:collaboration:displayName") || "Local researcher";
  awareness.setLocalStateField("user", { name: displayName, color: "#2f81f7", colorLight: "rgba(47, 129, 247, 0.18)" });
  const connection = openCollaborationSocket(collaboration, doc, draft, onRemoteDocument, onSyncState, onHydrated, withRemoteSync);
  if (!connection) {
    if (draft.length > 0) {
      doc.transact(() => {
        ytext.insert(0, draft);
      }, REMOTE_YJS_ORIGIN);
    }
    onHydrated(true);
  }
  for (const [index, user] of collaboration.remoteUsers.entries()) {
    const cursor = Y.createRelativePositionFromTypeIndex(ytext, 0);
    awareness.setRemoteState(10_000 + index, {
      user: { name: user.displayName, color: user.color || "#3fb950", colorLight: "rgba(63, 185, 80, 0.18)" },
      cursor: { anchor: cursor, head: cursor },
    });
  }
  ref.current = { doc, awareness, socket: connection?.socket ?? null, dispose: connection?.dispose ?? (() => {}) };
  return [yCollab(ytext, awareness, { undoManager: new Y.UndoManager(ytext) })];
}

function openCollaborationSocket(
  collaboration: CollaborationConfig,
  doc: Y.Doc,
  initialDraft: string,
  onRemoteDocument: (value: string) => void,
  onSyncState: (state: SyncState) => void,
  onHydrated: (hydrated: boolean) => void,
  withRemoteSync: (fn: () => void) => void,
): { socket: WebSocket; dispose: () => void } | null {
  const token = window.localStorage.getItem("hydra:collaboration:sessionToken");
  if (!token) {
    onSyncState("offline");
    return null;
  }
  const wsUrl = buildCollaborationWsUrl(collaboration.projectId, collaboration.documentId, token);
  const socket = new WebSocket(wsUrl);
  let disposed = false;
  onSyncState("connecting");
  const onOpen = () => {
    if (!disposed) onSyncState("syncing");
  };
  socket.addEventListener("open", onOpen);
  const detachHandlers = attachCollaborationHandlers(doc, socket, {
    permission: collaboration.permission,
    initialDraft,
    onRemoteDocument,
    onSyncState,
    onHydrated,
    withRemoteSync,
  });
  return {
    socket,
    dispose: () => {
      disposed = true;
      socket.removeEventListener("open", onOpen);
      detachHandlers();
    },
  };
}

class LocalAwareness {
  readonly doc: Y.Doc;
  private localState: Record<string, unknown> = {};
  private readonly states = new Map<number, Record<string, unknown>>();
  private readonly listeners = new Set<(change: { added: number[]; updated: number[]; removed: number[] }) => void>();

  constructor(doc: Y.Doc) {
    this.doc = doc;
    this.states.set(doc.clientID, this.localState);
  }

  getLocalState() {
    return this.localState;
  }

  setLocalStateField(field: string, value: unknown) {
    this.localState = { ...this.localState, [field]: value };
    this.states.set(this.doc.clientID, this.localState);
    this.emit({ added: [], updated: [this.doc.clientID], removed: [] });
  }

  setRemoteState(clientId: number, state: Record<string, unknown>) {
    const added = this.states.has(clientId) ? [] : [clientId];
    const updated = this.states.has(clientId) ? [clientId] : [];
    this.states.set(clientId, state);
    this.emit({ added, updated, removed: [] });
  }

  getStates() {
    return this.states;
  }

  on(_event: "change", listener: (change: { added: number[]; updated: number[]; removed: number[] }) => void) {
    this.listeners.add(listener);
  }

  off(_event: "change", listener: (change: { added: number[]; updated: number[]; removed: number[] }) => void) {
    this.listeners.delete(listener);
  }

  private emit(change: { added: number[]; updated: number[]; removed: number[] }) {
    for (const listener of this.listeners) listener(change);
  }
}

function bytesToBase64(bytes: Uint8Array) {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function base64ToBytes(value: string) {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

function hydraDecorationPlugin(getData: () => DecorationData) {
  const render = (view: EditorView) => {
    const data = getData();
    return buildDecorations(view, data.notes, data.citations, data.highlights, data.suggestions, data.onAcceptSuggestion, data.onRejectSuggestion);
  };
  return ViewPlugin.fromClass(
    class {
      decorations: DecorationSet;

      constructor(view: EditorView) {
        this.decorations = render(view);
      }

      update(update: ViewUpdate) {
        const dataChanged = update.transactions.some((tr) => tr.effects.some((effect) => effect.is(redecorate)));
        if (update.docChanged || update.viewportChanged || dataChanged) {
          this.decorations = render(update.view);
        }
      }
    },
    {
      decorations: (plugin) => plugin.decorations,
    },
  );
}

function buildDecorations(
  view: EditorView,
  notes: NoteOption[],
  citations: CitationOption[],
  highlights: TextHighlight[],
  suggestions: InlineSuggestion[],
  onAcceptSuggestion: (suggestion: InlineSuggestion) => void,
  onRejectSuggestion: (suggestion: InlineSuggestion) => void,
) {
  const markdown = view.state.doc.toString();
  const ranges: Range<Decoration>[] = [];
  const decorations = decorateMarkdown(markdown, { notes, citations });
  for (const item of decorations) {
    if (item.kind === "callout") {
      const line = view.state.doc.lineAt(item.from);
      ranges.push(Decoration.line({ class: `cm-hydra-callout cm-hydra-callout-${item.calloutType}` }).range(line.from));
    } else if (item.kind === "wikilink") {
      ranges.push(Decoration.mark({ class: item.resolved ? "cm-hydra-wikilink" : "cm-hydra-wikilink dangling" }).range(item.from, item.to));
    } else {
      ranges.push(Decoration.mark({ class: item.resolved ? "cm-hydra-citation" : "cm-hydra-citation dangling" }).range(item.from, item.to));
    }
  }
  for (const highlight of highlights) {
    ranges.push(Decoration.mark({ class: `cm-hydra-${highlight.type}-highlight` }).range(highlight.from, highlight.to));
  }
  for (const suggestion of suggestions) {
    ranges.push(Decoration.mark({ class: "cm-hydra-suggestion" }).range(suggestion.from, suggestion.to));
    ranges.push(
      Decoration.widget({
        side: 1,
        widget: new SuggestionActionsWidget(suggestion, onAcceptSuggestion, onRejectSuggestion),
      }).range(suggestion.to),
    );
  }
  return Decoration.set(ranges, true);
}

class SuggestionActionsWidget extends WidgetType {
  constructor(
    private readonly suggestion: InlineSuggestion,
    private readonly onAccept: (suggestion: InlineSuggestion) => void,
    private readonly onReject: (suggestion: InlineSuggestion) => void,
  ) {
    super();
  }

  toDOM() {
    const wrap = document.createElement("span");
    wrap.className = "cm-suggestion-actions";
    const accept = document.createElement("button");
    accept.type = "button";
    accept.ariaLabel = "Accept suggestion";
    accept.innerHTML = CheckIcon;
    accept.addEventListener("click", () => this.onAccept(this.suggestion));
    const reject = document.createElement("button");
    reject.type = "button";
    reject.ariaLabel = "Reject suggestion";
    reject.innerHTML = XIcon;
    reject.addEventListener("click", () => this.onReject(this.suggestion));
    wrap.append(accept, reject);
    return wrap;
  }
}

const CheckIcon = `<svg viewBox="0 0 24 24" width="12" height="12" aria-hidden="true"><path fill="currentColor" d="M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z"/></svg>`;
const XIcon = `<svg viewBox="0 0 24 24" width="12" height="12" aria-hidden="true"><path fill="currentColor" d="m18.3 5.7-1.4-1.4L12 9.2 7.1 4.3 5.7 5.7l4.9 4.9-4.9 4.9 1.4 1.4 4.9-4.9 4.9 4.9 1.4-1.4-4.9-4.9z"/></svg>`;
