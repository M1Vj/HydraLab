import { describe, expect, test } from "bun:test";
import { activeJsonLayout, defaultLayoutState, migrateWorkspaceState, openPanelInLayout, resetLayout, safeParseWorkspaceState, saveLayoutAs, switchLayout } from "./layout";
import { defaultWorkbenchLayout } from "./panelRegistry";

describe("workspace layout persistence", () => {
  test("ignores inherited layout names when switching or restoring", () => {
    const initial = defaultLayoutState();
    for (const name of ["constructor", "toString", "__proto__", "hasOwnProperty", "Missing"]) {
      expect(switchLayout(initial, name)).toBe(initial);
      expect(activeJsonLayout({ ...initial, activeLayout: name })).toBe(initial.layouts.Default);
    }
  });

  test("falls back from inherited Default without treating it as saved", () => {
    const inherited = defaultWorkbenchLayout();
    const layouts = Object.create({ Default: inherited });
    const selected = activeJsonLayout({ activeLayout: "Missing", layouts });
    expect(selected).not.toBe(inherited);
    expect(selected).toEqual(defaultWorkbenchLayout());
  });

  test("explicitly saved own prototype-named layouts remain selectable", () => {
    for (const name of ["constructor", "__proto__", "hasOwnProperty"]) {
      const initial = defaultLayoutState();
      const layout = openPanelInLayout(defaultWorkbenchLayout(), "markdown-editor", { noteId: "synthetic" });
      const saved = saveLayoutAs(initial, name, layout);
      expect(Object.hasOwn(saved.layouts, name)).toBe(true);
      expect(Object.getPrototypeOf(saved.layouts)).toBe(Object.prototype);
      expect(Object.hasOwn(initial.layouts, name)).toBe(false);
      const back = switchLayout(saved, "Default");
      expect(activeJsonLayout(back)).toBe(initial.layouts.Default);
      expect(activeJsonLayout(switchLayout(back, name))).toBe(layout);
      const restored = safeParseWorkspaceState(JSON.stringify({ version: 1, projects: { synthetic: saved } })).projects.synthetic;
      expect(restored.activeLayout).toBe(name);
      expect(Object.hasOwn(restored.layouts, name)).toBe(true);
      expect(activeJsonLayout(restored)).toBe(restored.layouts[name]);
      expect(activeJsonLayout(restored)).not.toBe(restored.layouts.Default);
      expect(activeJsonLayout(restored)).toEqual(layout);
    }
  });

  test("uses explicitly owned entries in a null-prototype layout dictionary", () => {
    const initial = defaultLayoutState();
    const layouts = Object.assign(Object.create(null), initial.layouts);
    const state = { ...initial, layouts };
    expect(activeJsonLayout(state)).toBe(initial.layouts.Default);
    expect(switchLayout(state, "constructor")).toBe(state);
  });

  test("round-trips named layouts and active layout", () => {
    const initial = defaultLayoutState();
    const custom = saveLayoutAs(initial, "Focus", openPanelInLayout(defaultWorkbenchLayout(), "markdown-editor", { noteId: "note-1" }));

    expect(custom.activeLayout).toBe("Focus");
    expect(activeJsonLayout(custom).layout).toBeDefined();
  });

  test("migrates legacy persisted shape with default fallback", () => {
    const migrated = migrateWorkspaceState({ version: 0, projects: { "/tmp/project": { activeLayout: "Missing", layouts: {} } } });

    expect(migrated.version).toBe(1);
    expect(migrated.projects["/tmp/project"].layouts.Default).toBeDefined();
  });

  test("falls back on corrupt JSON", () => {
    const parsed = safeParseWorkspaceState("{not-json");

    expect(parsed.projects).toEqual({});
  });

  test("reset restores default layout", () => {
    const changed = saveLayoutAs(defaultLayoutState(), "Custom", openPanelInLayout(defaultWorkbenchLayout(), "browser", { url: "https://example.test" }));
    const reset = resetLayout(changed);

    expect(reset.activeLayout).toBe("Default");
    expect(reset.layouts.Default).toBeDefined();
  });
});

describe("panel open/reveal/reuse", () => {
  test("reuses singleton panel tabs", () => {
    const opened = openPanelInLayout(defaultWorkbenchLayout(), "explorer");
    const reopened = openPanelInLayout(opened, "explorer");

    expect(JSON.stringify(reopened).match(/explorer:singleton/g)?.length).toBe(1);
  });

  test("reuses document tab for the same config and adds a second for different config", () => {
    const one = openPanelInLayout(defaultWorkbenchLayout(), "markdown-editor", { noteId: "a" });
    const same = openPanelInLayout(one, "markdown-editor", { noteId: "a" });
    const different = openPanelInLayout(same, "markdown-editor", { noteId: "b" });
    const serialized = JSON.stringify(different);

    expect(serialized.match(/markdown-editor:a/g)?.length).toBe(1);
    expect(serialized.match(/markdown-editor:b/g)?.length).toBe(1);
  });
});
