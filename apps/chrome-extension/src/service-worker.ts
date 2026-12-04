import "./chrome";
import type { BridgeMessage, BridgeStatus, CaptureSubset, PageCapture, RuntimeDescriptor } from "./types";

const DEFAULT_PROJECT_ID = "active-project";
const MIN_LOCAL_PORT = 8765;
const MAX_LOCAL_PORT = 8799;
const DEFAULT_DESCRIPTOR: RuntimeDescriptor = {
  host: "127.0.0.1",
  port: 8765,
  scheme: "http",
  base_url: "http://127.0.0.1:8765",
  handshake_nonce: "dev-handshake",
};

export function validateRuntimeDescriptor(input: unknown): RuntimeDescriptor {
  if (!input || typeof input !== "object") {
    throw new Error("Invalid HydraLab runtime descriptor");
  }
  const raw = input as Partial<RuntimeDescriptor>;
  const scheme = String(raw.scheme ?? "").toLowerCase();
  const host = String(raw.host ?? "").toLowerCase();
  const port = Number(raw.port);
  const nonce = typeof raw.handshake_nonce === "string" ? raw.handshake_nonce.trim() : "";
  if (scheme !== "http" || host !== "127.0.0.1") {
    throw new Error("HydraLab runtime descriptor must target http://127.0.0.1");
  }
  if (!Number.isInteger(port) || port < MIN_LOCAL_PORT || port > MAX_LOCAL_PORT) {
    throw new Error(`HydraLab runtime port must be in ${MIN_LOCAL_PORT}-${MAX_LOCAL_PORT}`);
  }
  const expectedBaseUrl = `http://127.0.0.1:${port}`;
  const rawBaseUrl = String(raw.base_url ?? "").replace(/\/$/, "");
  if (rawBaseUrl !== expectedBaseUrl) {
    throw new Error("HydraLab runtime base_url must match http://127.0.0.1:<port>");
  }
  if (!nonce || nonce.length > 256) {
    throw new Error("HydraLab runtime handshake_nonce is required");
  }
  return {
    host: "127.0.0.1",
    port,
    scheme: "http",
    base_url: expectedBaseUrl,
    handshake_nonce: nonce,
  };
}

const subsetPolicy: Record<CaptureSubset, PageCapture["source_policy"]> = {
  "smart-save": "auto-source",
  "source-only": "auto-source",
  citation: "always-ask",
  snapshot: "context-only",
  pdf: "auto-source",
  note: "always-ask",
  "summarize-then-save": "always-ask",
  task: "always-ask",
  "full-research-packet": "auto-source",
};

let token: string | null = null;
let status: BridgeStatus = "not-running";
let reconnectAttempt = 0;

async function setStatus(next: BridgeStatus) {
  status = next;
  await chrome.storage.local.set({ bridgeStatus: status });
  await chrome.action.setBadgeText({ text: next === "connected" ? "" : "!" });
  await chrome.action.setBadgeBackgroundColor({ color: next === "connected" ? "#3fb950" : "#d29922" });
}

async function runtimeDescriptor(): Promise<RuntimeDescriptor> {
  const stored = await chrome.storage.local.get({ runtimeDescriptor: DEFAULT_DESCRIPTOR });
  try {
    return validateRuntimeDescriptor(stored.runtimeDescriptor ?? DEFAULT_DESCRIPTOR);
  } catch {
    return DEFAULT_DESCRIPTOR;
  }
}

async function handshake(): Promise<string> {
  await setStatus("handshaking");
  const descriptor = await runtimeDescriptor();
  let response: Response;
  try {
    response = await fetch(`${descriptor.base_url}/api/browser/handshake`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ handshake_nonce: descriptor.handshake_nonce }),
    });
  } catch (error) {
    await setStatus("not-running");
    throw error;
  }
  if (!response.ok) {
    await setStatus("not-running");
    throw new Error(`HydraLab handshake failed: ${response.status}`);
  }
  const payload = (await response.json()) as { token?: string };
  if (!payload.token) {
    await setStatus("not-running");
    throw new Error("HydraLab handshake did not return a bearer token");
  }
  token = payload.token;
  reconnectAttempt = 0;
  await setStatus("connected");
  return token;
}

async function bridgeFetch(path: string, payload: unknown, retryOnAuthError = true): Promise<unknown> {
  const descriptor = await runtimeDescriptor();
  const bearer = token ?? (await handshake());
  let response: Response;
  try {
    response = await fetch(`${descriptor.base_url}${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${bearer}`,
      },
      body: JSON.stringify(payload),
    });
  } catch (error) {
    token = null;
    await setStatus("not-running");
    throw error;
  }
  if (response.status === 401 && retryOnAuthError) {
    token = null;
    await reconnect();
    return bridgeFetch(path, payload, false);
  }
  if (!response.ok) {
    throw new Error(`HydraLab bridge request failed: ${response.status}`);
  }
  return response.json();
}

async function reconnect() {
  reconnectAttempt += 1;
  await setStatus("reconnecting");
  const delay = Math.min(10000, 250 * 2 ** Math.max(0, reconnectAttempt - 1));
  await new Promise((resolve) => setTimeout(resolve, delay));
  await handshake();
}

async function activeTabCapture(subset: CaptureSubset): Promise<unknown> {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id || !tab.url) throw new Error("No active tab");
  if (tab.incognito) {
    return { captured: false, state: "permission-denied", reason: "Private or incognito tabs are excluded." };
  }
  let parsedUrl: URL;
  try {
    parsedUrl = new URL(tab.url);
  } catch {
    return { captured: false, state: "permission-denied", reason: "Unsupported tab URL." };
  }
  if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") {
    return { captured: false, state: "permission-denied", reason: "Only http(s) pages may be captured." };
  }
  const origin = parsedUrl.origin;
  const hostPermission = await ensureHostPermission(origin);
  if (hostPermission === "blocked") {
    return { captured: false, state: "permission-denied", reason: "Host permission was denied." };
  }
  await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["dist/content-script.js"] });
  const content = (await chrome.tabs.sendMessage(tab.id, { type: "hydralab.contentCapture" })) as Omit<PageCapture, "project_id" | "source_policy" | "browser_integration_enabled" | "g2_local_capture" | "browser_page_text_to_provider" | "host_permission" | "incognito" | "is_project_relevant">;
  const payload: PageCapture = {
    ...content,
    project_id: DEFAULT_PROJECT_ID,
    source_policy: subsetPolicy[subset],
    browser_integration_enabled: true,
    g2_local_capture: true,
    browser_page_text_to_provider: false,
    host_permission: hostPermission,
    incognito: false,
    is_project_relevant: true,
  };
  return bridgeFetch(subset === "task" || subset === "note" || subset === "summarize-then-save" ? "/api/browser/propose-source" : "/api/browser/capture", payload);
}

async function ensureHostPermission(origin: string): Promise<PageCapture["host_permission"]> {
  const stored = await chrome.storage.local.get({ hostPermissions: {} });
  const hostPermissions = stored.hostPermissions as Record<string, PageCapture["host_permission"]>;
  if (hostPermissions[origin]) return hostPermissions[origin];
  const granted = await chrome.permissions.request({ origins: [`${origin}/*`] });
  const choice: PageCapture["host_permission"] = granted ? "allow-for-project" : "blocked";
  await chrome.storage.local.set({ hostPermissions: { ...hostPermissions, [origin]: choice } });
  return choice;
}

function isExtensionPopupSender(sender: unknown): boolean {
  const s = sender as { id?: string; tab?: unknown } | undefined;
  const runtimeId = (chrome.runtime as unknown as { id?: string }).id;
  if (runtimeId && s?.id !== runtimeId) return false;
  return !s?.tab;
}

if (typeof chrome !== "undefined" && chrome.runtime?.onMessage) {
  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (!message || typeof message !== "object") return false;
    const msg = message as BridgeMessage;
    if (msg.type === "hydralab.status") {
      respond({ status });
      return false;
    }
    if (msg.type === "hydralab.configureRuntime") {
      if (!isExtensionPopupSender(sender)) {
        respond({ error: "Unauthorized sender" });
        return false;
      }
      let validated: RuntimeDescriptor;
      try {
        validated = validateRuntimeDescriptor(msg.descriptor);
      } catch (error) {
        respond({ error: String(error) });
        return false;
      }
      token = null;
      chrome.storage.local
        .set({ runtimeDescriptor: validated })
        .then(() => handshake())
        .then(() => respond({ status: "connected", base_url: validated.base_url }))
        .catch((error) => respond({ error: String(error) }));
      return true;
    }
    if (msg.type === "hydralab.capture") {
      if (!isExtensionPopupSender(sender)) {
        respond({ error: "Unauthorized sender" });
        return false;
      }
      activeTabCapture(msg.subset).then(respond).catch((error) => respond({ error: String(error) }));
      return true;
    }
    return false;
  });
}

