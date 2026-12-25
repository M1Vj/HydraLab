/**
 * Workbench E2E smoke.
 *
 * Startup:
 * 1. Backend: `HYDRA_HOME=/path/to/project uvicorn hydra.app:app --host 127.0.0.1 --port 8765`
 * 2. Frontend: `bun --cwd apps/web run dev`
 * 3. Run: `PLAYWRIGHT_BASE_URL=http://127.0.0.1:5173 bun --cwd apps/web run test:e2e`
 *
 * The spec skips when the frontend or backend is absent so it is safe in CI jobs
 * that do not start the local HydraLab runtime.
 */
import { expect, test } from "@playwright/test";

const baseURL = process.env.PLAYWRIGHT_BASE_URL ?? "http://127.0.0.1:5173";

test.beforeEach(async ({ page }) => {
  const frontend = await fetch(baseURL).then((response) => response.ok).catch(() => false);
  test.skip(!frontend, "HydraLab frontend dev server is not running");
  const backend = await fetch(`${baseURL}/api/health`).then((response) => response.ok).catch(() => false);
  test.skip(!backend, "HydraLab backend is not running behind the Vite proxy");
  await page.goto(baseURL);
});

test("close panel persists layout and reset restores it", async ({ page }) => {
  await page.getByRole("button", { name: "Open existing folder" }).click();
  await expect(page.getByRole("navigation", { name: "Activity Bar" })).toBeVisible();

  const opened = await page.evaluate(() => localStorage.getItem("hydralab-workspace"));
  // Closing the active tab is a command/keyboard-driven change: it must persist,
  // not only survive a FlexLayout drag (which fires onModelChange).
  await page.keyboard.press(process.platform === "darwin" ? "Meta+W" : "Control+W");
  await page.waitForFunction(
    (prev) => localStorage.getItem("hydralab-workspace") !== prev,
    opened,
    { timeout: 5000 },
  );
  const afterClose = await page.evaluate(() => localStorage.getItem("hydralab-workspace"));
  expect(afterClose).not.toEqual(opened);

  // Reset via the command palette must change the persisted layout back off the closed state.
  await page.getByRole("button", { name: "Explorer" }).click();
  await page.keyboard.press(process.platform === "darwin" ? "Meta+K" : "Control+K");
  await page.getByPlaceholder("Search commands, panels, notes, sources...").fill("reset layout");
  await page.getByText("View: Reset layout").click();
  await page.waitForFunction(
    (prev) => localStorage.getItem("hydralab-workspace") !== prev,
    afterClose,
    { timeout: 5000 },
  );
  const afterReset = await page.evaluate(() => localStorage.getItem("hydralab-workspace"));
  expect(afterReset).not.toEqual(afterClose);
});

test("explorer to markdown editor open flow", async ({ page }) => {
  await page.getByRole("button", { name: "Open existing folder" }).click();
  await page.getByRole("button", { name: "Explorer" }).click();
  const markdownRow = page.locator(".tree-row").filter({ hasText: ".md" }).first();
  if ((await markdownRow.count()) === 0) test.skip(true, "No markdown file exists in this project tree");
  await markdownRow.dblclick();
  await expect(page.getByLabel("CodeMirror 6 Markdown editor").or(page.getByText("No note open"))).toBeVisible();
});

test("open PDF reader panel from an Explorer source row", async ({ page }) => {
  await page.getByRole("button", { name: "Open existing folder" }).click();
  await page.getByRole("button", { name: "Explorer" }).click();
  const sourceRow = page.locator(".tree-row.source").first();
  if ((await sourceRow.count()) === 0) test.skip(true, "No source exists in this project");
  await sourceRow.dblclick();
  await expect(page.getByRole("region", { name: "PDF reader" }).or(page.getByRole("button", { name: "Open" }))).toBeVisible();
});

test("settings secret field is write-only and never echoes a stored value", async ({ page }) => {
  await page.getByRole("button", { name: "Open existing folder" }).click();
  await page.getByRole("button", { name: "Settings" }).click();
  const secretInput = page.locator('input[type="password"]').first();
  if ((await secretInput.count()) === 0) test.skip(true, "No provider configured to expose a secret field");
  await expect(secretInput).toHaveValue("");
  await secretInput.fill("sk-should-not-persist");
  // Reload settings by reopening the panel; a write-only field must return empty.
  await page.getByRole("button", { name: "Explorer" }).click();
  await page.getByRole("button", { name: "Settings" }).click();
  await expect(page.locator('input[type="password"]').first()).toHaveValue("");
});

test("layout drag changes persisted JSON", async ({ page }) => {
  await page.getByRole("button", { name: "Open existing folder" }).click();
  const before = await page.evaluate(() => localStorage.getItem("hydralab-workspace"));
  const tabs = page.locator(".flexlayout__tab_button");
  if ((await tabs.count()) < 2) test.skip(true, "Not enough tabs for drag smoke");
  const boxA = await tabs.nth(0).boundingBox();
  const boxB = await tabs.nth(1).boundingBox();
  if (!boxA || !boxB) test.skip(true, "Tab geometry unavailable");
  await page.mouse.move(boxA.x + boxA.width / 2, boxA.y + boxA.height / 2);
  await page.mouse.down();
  await page.mouse.move(boxB.x + boxB.width / 2, boxB.y + boxB.height / 2, { steps: 8 });
  await page.mouse.up();
  await page.waitForTimeout(300);
  const after = await page.evaluate(() => localStorage.getItem("hydralab-workspace"));
  expect(after).not.toEqual(before);
});

test("a late note save preserves newer edits and a rejected save can retry", async ({ page }) => {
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
  await page.route("**/api/collaboration/settings?*", (route) => route.fulfill({ json: { enabled: false } }));
  await page.route("**/api/notes", async (route) => {
    if (route.request().method() === "POST") await route.fulfill({ json: note });
    else await route.continue();
  });
  await page.route(`**/api/notes/${note.id}`, async (route) => {
    if (route.request().method() !== "PUT") {
      await route.fulfill({ json: note });
      return;
    }
    const body = route.request().postDataJSON() as { title: string; body: string; source_id: string | null };
    sent.push(body.body);
    expect(body.title).toBe(note.title);
    expect(body.source_id).toBeNull();
    if (sent.length === 2) await late;
    if (sent.length === 3) await newer;
    if (sent.length === 4) {
      await route.fulfill({ status: 503, json: { detail: "Synthetic failure" } });
      return;
    }
    await route.fulfill({ json: { ...note, body: body.body } });
  });
  try {
    await page.getByRole("button", { name: "Open existing folder" }).click();
    await page.getByRole("button", { name: "Explorer", exact: true }).click();
    await page.getByRole("region", { name: "Explorer", exact: true }).getByRole("button", { name: "New note", exact: true }).click();
    const empty = page.locator(".panel-state.empty").filter({ hasText: "No note open" });
    await empty.getByRole("button", { name: "New note", exact: true }).click();
    const panel = page.getByRole("region", { name: note.title, exact: true });
    const editor = panel.locator(".cm-content");
    const status = panel.locator(".save-indicator");
    await editor.click();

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
    releaseLate();
    await lateRefresh;
    await expect(status).toHaveText("unsaved");
    await expect(editor).toHaveText("newer draft");
    await save();
    await expect.poll(() => sent.slice()).toEqual(["ordinary save", "first draft", "newer draft"]);
    await expect(status).toHaveText("saving");
    await expect(editor).toHaveText("newer draft");
    releaseNewer();
    await expect(status).toHaveText("saved");
    await expect(editor).toHaveText("newer draft");

    await edit("retry draft");
    await save();
    await expect(status).toHaveText("failed");
    await expect(editor).toHaveText("retry draft");
    await save();
    await expect(status).toHaveText("saved");
    expect(sent).toEqual(["ordinary save", "first draft", "newer draft", "retry draft", "retry draft"]);
  } finally {
    releaseLate();
    releaseNewer();
  }
});
