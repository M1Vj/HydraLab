import { expect, test, type Page } from "@playwright/test";

const baseURL = process.env.PLAYWRIGHT_BASE_URL ?? "http://127.0.0.1:5173";
const a = { id: "default", path: "/fiction/A", name: "A" };
const b = { id: "default", path: "/fiction/B", name: "B" };
const savedB = { activeLayout: "Saved B", layouts: { "Saved B": { global: {}, borders: [], layout: { type: "row", children: [{ type: "tabset", children: [{ type: "tab", name: "Markdown Editor", component: "markdown-editor" }] }] } } } };
const recentB = { ...b, exists: true, lastOpenedAt: 1 };

async function mocks(page: Page) {
  const requests: string[] = [];
  let treeReads = 0;
  let fullTreeReads = 0;
  let unavailable = false;
  let held: Promise<void> | null = null;
  let release: (() => void) | null = null;
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() !== "GET") { await route.fulfill({ status: 405, json: {} }); return; }
    switch (url.pathname) {
      case "/api/project/tree": {
        if (url.searchParams.get("identity_only") === "true") {
          treeReads++;
          if (held) await held;
          await route.fulfill(unavailable ? { status: 503, json: { detail: "Synthetic unavailable" } } : { json: { root: a.path } });
        } else {
          fullTreeReads++;
          await route.fulfill({ json: { root: a.path, nodes: [], excluded: [] } });
        }
        return;
      }
      case "/api/project/objects": requests.push(url.searchParams.get("project_id") ?? ""); await route.fulfill({ json: { project_id: "default", objects: { notes: [], sources: [], claims: [], tasks: [], citations: [], evidence: [] }, counts: {} } }); return;
      case "/api/settings": await route.fulfill({ json: { provider_settings: [], workspace_preferences: {}, global_settings: {} } }); return;
      case "/api/review-inbox": await route.fulfill({ json: { items: [], counts: { pending: 0, review_items: 0, recovery: 0 } } }); return;
      case "/api/events": await route.fulfill({ json: { events: [] } }); return;
      default: await route.fulfill({ status: 404, json: { detail: "Unmocked read" } });
    }
  });
  return {
    requests, treeReads: () => treeReads, fullTreeReads: () => fullTreeReads,
    unavailable: (value: boolean) => { unavailable = value; },
    hold: () => { held = new Promise<void>((resolve) => { release = resolve; }); },
    release: () => { release?.(); held = null; release = null; },
  };
}
async function persisted(page: Page) { return page.evaluate(() => JSON.parse(localStorage.getItem("hydralab-workspace")!).state); }
const welcome = (page: Page) => page.getByRole("button", { name: "Open existing folder" });
const activity = (page: Page) => page.getByRole("navigation", { name: "Activity Bar" });
const recent = (page: Page, path: string) => page.getByRole("region", { name: "Recent projects" }).locator(".recent-row").filter({ hasText: path });

test.beforeEach(async () => { test.skip(!(await fetch(baseURL).then(r => r.ok).catch(() => false)), "HydraLab frontend unavailable"); });

test("creation is unavailable; configured default, matching recent and restore wait for root proof", async ({ page }) => {
  const m = await mocks(page);
  try {
    await page.goto(baseURL);
    await expect(page.getByRole("button", { name: "Create project" })).toBeDisabled();
    await welcome(page).click();
    await expect(activity(page)).toBeVisible();
    await expect.poll(() => m.requests.length).toBeGreaterThan(0);
    expect((await persisted(page)).activeProject).toEqual(a);
    await page.getByRole("button", { name: "Close project" }).click();
    await expect(welcome(page)).toBeVisible();
    const count = m.requests.length, before = m.treeReads();
    m.hold();
    await recent(page, a.path).click();
    await expect.poll(m.treeReads).toBeGreaterThan(before);
    await expect(welcome(page)).toBeDisabled();
    expect(m.requests.length).toBe(count);
    m.release(); await expect(activity(page)).toBeVisible();
    await expect.poll(() => m.requests.length).toBeGreaterThan(count);
    const after = m.requests.length, beforeReload = m.treeReads();
    m.hold(); await page.reload();
    await expect.poll(m.treeReads).toBeGreaterThan(beforeReload);
    await expect(page.getByRole("status").filter({ hasText: "Checking configured project" })).toBeVisible();
    expect(m.requests.length).toBe(after);
    m.release(); await expect(activity(page)).toBeVisible();
    await expect.poll(() => m.requests.length).toBeGreaterThan(after);
    expect(m.requests.every(id => id === "default")).toBe(true);
    expect((await persisted(page)).projects[a.path]).toBeTruthy();
  } finally { m.release(); }
});

test("mismatched restore and recent never mount; backend error preserves recents/layouts", async ({ page }) => {
  const m = await mocks(page);
  await page.addInitScript(({ b, recentB, savedB }) => localStorage.setItem("hydralab-workspace", JSON.stringify({ version: 1, state: { activeProject: b, recentProjects: [recentB], projects: { [b.path]: savedB } } })), { b, recentB, savedB });
  await page.goto(baseURL);
  const alert = page.getByRole("alert").filter({ hasText: "Open failed" });
  await expect(alert).toContainText("does not match");
  expect(m.requests).toEqual([]);
  expect(m.fullTreeReads()).toBe(0);
  const before = m.treeReads();
  await recent(page, b.path).click();
  await expect.poll(m.treeReads).toBeGreaterThan(before);
  await expect(alert).toContainText("does not match");
  expect(m.requests).toEqual([]);
  expect(m.fullTreeReads()).toBe(0);
  m.unavailable(true);
  await welcome(page).click();
  await expect(alert).toContainText("Synthetic unavailable");
  await expect(welcome(page)).toBeEnabled();
  expect(m.requests).toEqual([]);
  expect(m.fullTreeReads()).toBe(0);
  expect((await persisted(page)).projects[b.path]).toEqual(savedB);
  expect((await persisted(page)).recentProjects).toEqual([recentB]);
  m.unavailable(false);
  await welcome(page).click();
  await expect(activity(page)).toBeVisible();
  await expect.poll(() => m.requests.length).toBeGreaterThan(0);
  expect((await persisted(page)).activeProject).toEqual(a);
  expect((await persisted(page)).projects[b.path]).toEqual(savedB);
});
