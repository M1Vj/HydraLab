import { expect, test } from "@playwright/test";

const baseURL = process.env.PLAYWRIGHT_BASE_URL ?? "http://127.0.0.1:5173";
test.use({ viewport: { width: 1440, height: 900 }, hasTouch: false, isMobile: false, serviceWorkers: "block" });

test("a late note save preserves newer edits and a rejected save can retry", async ({ page }) => {
  const allowed = new URL(baseURL);
  expect(allowed.protocol).toBe("http:");
  expect(["127.0.0.1", "[::1]"]).toContain(allowed.hostname);
  expect([allowed.username, allowed.password, allowed.search, allowed.hash]).toEqual(["", "", "", ""]);
  expect(allowed.pathname).toBe("/");
  expect(await fetch(baseURL, { redirect: "error", signal: AbortSignal.timeout(3000) }).then(r => r.ok).catch(() => false)).toBe(true);
  const note = {
    id: "synthetic-late-save",
    title: "Synthetic late-save note",
    body: "initial",
    source_id: null,
    project_id: "default",
  };
  const sent: string[] = [];
  let releaseLate!: () => void;
  const late = new Promise<void>((resolve) => { releaseLate = resolve; });
  let releaseNewer!: () => void;
  const newer = new Promise<void>((resolve) => { releaseNewer = resolve; });
  // Freeze Date.now for the focused editor, not the timers. Explicit keyboard
  // saves keep the sequence deterministic instead of racing idle autosave.
  await page.clock.setFixedTime(new Date("2026-01-01T00:00:00Z"));
  let reviewReads = 0, successfulSaves = 0;
  let releasingLate = false, releasingNewer = false;
  const earlySaveFailures: string[] = [];
  page.on("requestfailed", request => {
    if (request.method() !== "PUT" || new URL(request.url()).pathname !== `/api/notes/${note.id}`) return;
    if ((sent.length === 2 && !releasingLate) || (sent.length === 3 && !releasingNewer)) earlySaveFailures.push(request.failure()?.errorText ?? "unknown");
  });
  let savedBody = note.body, created = false;
  const unexpectedWrites: string[] = [], unexpectedExternal: string[] = [];
  // A routed socket is mocked unless connected explicitly; keep HMR idle without reconnect.
  await page.routeWebSocket("**/*", () => {});
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    if (url.origin !== allowed.origin || route.request().method() !== "GET" || url.pathname === "/api" || url.pathname.startsWith("/api/")) {
      unexpectedExternal.push(url.origin === allowed.origin ? "unexpected local non-static request" : url.origin); await route.abort("blockedbyclient"); return;
    }
    const response = await route.fetch({ maxRedirects: 0 });
    if (response.status() >= 300 && response.status() < 400) {
      unexpectedExternal.push("static redirect " + url.pathname); await route.abort("blockedbyclient"); return;
    }
    await route.fulfill({ response });
  });
  await page.route("**/api/**", async route => {
    const url = new URL(route.request().url()), path = url.pathname, method = route.request().method();
    if (url.origin !== allowed.origin) {
      unexpectedExternal.push(url.origin); await route.abort("blockedbyclient"); return;
    }
    if (path === "/api/notes" && method === "POST") {
      created = true; await route.fulfill({ json: note }); return;
    }
    if (path === `/api/notes/${note.id}` && method === "PUT") {
      const body = route.request().postDataJSON() as { title: string; body: string; source_id: string | null };
      sent.push(body.body);
      expect(body.title).toBe(note.title); expect(body.source_id).toBeNull();
      if (sent.length === 2) await late;
      if (sent.length === 3) await newer;
      if (sent.length === 4) { await route.fulfill({ status: 503, json: { detail: "Synthetic failure" } }); return; }
      savedBody = body.body; successfulSaves++;
      await route.fulfill({ json: { ...note, body: savedBody } }); return;
    }
    if (method !== "GET") {
      unexpectedWrites.push(method + " " + path);
      await route.fulfill({ status: 405, json: {} }); return;
    }
    switch (path) {
      case "/api/project/tree":
        await route.fulfill({ json: { root: "/fiction/markdown-late-save", nodes: [], excluded: [] } }); return;
      case "/api/project/objects":
        await route.fulfill({ json: { project_id: "default", objects: { notes: created ? [{ ...note, body: savedBody }] : [], sources: [], claims: [], tasks: [], citations: [], evidence: [] }, counts: {} } }); return;
      case "/api/settings":
        await route.fulfill({ json: { provider_settings: [], workspace_preferences: { phase3_mobile_surface_enabled: "false" }, global_settings: {} } }); return;
      case "/api/review-inbox":
        reviewReads++; await route.fulfill({ json: { items: [], counts: { pending: successfulSaves, review_items: successfulSaves, recovery: 0 } } }); return;
      case "/api/events":
        await route.fulfill({ json: { events: [] } }); return;
      case "/api/collaboration/settings":
        await route.fulfill({ json: { enabled: false } }); return;
      case `/api/notes/${note.id}`:
        await route.fulfill({ json: { ...note, body: savedBody } }); return;
      case "/api/notes":
        await route.fulfill({ json: { notes: created ? [{ ...note, body: savedBody }] : [] } }); return;
      default:
        await route.fulfill({ status: 404, json: { detail: "Unmocked read" } }); return;
    }
  });

  try {
    await page.goto(baseURL);
    await page.getByRole("button", { name: "Open existing folder" }).click();
    await page.getByRole("region", { name: "Explorer", exact: true }).getByRole("button", { name: "New note", exact: true }).click();
    const empty = page.locator(".panel-state.empty").filter({ hasText: "No note open" });
    await empty.getByRole("button", { name: "New note", exact: true }).click();
    const panel = page.getByRole("region", { name: note.title, exact: true });
    const editor = panel.locator(".cm-content");
    const status = panel.locator(".save-indicator");
    const reviewBadge = page.getByRole("navigation", { name: "Activity Bar" }).getByRole("button", { name: "Review Inbox", exact: true }).locator(".badge");
    await editor.click();
    await expect.poll(() => reviewReads).toBeGreaterThan(0);

    async function edit(value: string) {
      await editor.press("ControlOrMeta+A");
      await page.keyboard.insertText(value);
      await expect(editor).toHaveText(value);
    }
    const save = () => editor.press("ControlOrMeta+S");

    await edit("ordinary save");
    const firstRefresh = page.waitForRequest((request) =>
      request.method() === "GET" && new URL(request.url()).pathname === "/api/review-inbox",
    );
    await save();
    await expect.poll(() => sent.slice()).toEqual(["ordinary save"]);
    await firstRefresh;
    await expect(reviewBadge).toHaveText("1");
    await expect(status).toHaveText("saved");

    await edit("first draft");
    await save();
    await expect.poll(() => sent.slice()).toEqual(["ordinary save", "first draft"]);
    await edit("newer draft");
    await expect(status).toHaveText("unsaved");
    // The parent explicitly reloads the review inbox after each successful
    // save. Observe that request from the held save before checking the draft.
    const lateRefresh = page.waitForRequest((request) =>
      request.method() === "GET" && new URL(request.url()).pathname === "/api/review-inbox",
    );
    expect(earlySaveFailures).toEqual([]);
    releasingLate = true; releaseLate();
    await lateRefresh;
    await expect(reviewBadge).toHaveText("2");
    await expect(status).toHaveText("unsaved");
    await expect(editor).toHaveText("newer draft");
    await save();
    await expect.poll(() => sent.slice()).toEqual(["ordinary save", "first draft", "newer draft"]);
    await expect(status).toHaveText("saving");
    await expect(editor).toHaveText("newer draft");
    expect(earlySaveFailures).toEqual([]);
    releasingNewer = true; releaseNewer();
    await expect(status).toHaveText("saved");
    await expect(editor).toHaveText("newer draft");

    await edit("retry draft");
    await save();
    await expect(status).toHaveText("failed");
    await expect(editor).toHaveText("retry draft");
    await save();
    await expect(status).toHaveText("saved");
    expect(sent).toEqual(["ordinary save", "first draft", "newer draft", "retry draft", "retry draft"]);
    expect(savedBody).toBe("retry draft");
    expect(unexpectedWrites).toEqual([]);
    expect(unexpectedExternal).toEqual([]);
    expect(earlySaveFailures).toEqual([]);
  } finally {
    releaseLate();
    releaseNewer();
  }
});
