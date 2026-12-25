import { describe, expect, test } from "bun:test";
import { resolveConfiguredProject } from "./projectIdentity";

const a = { id: "default", path: "/fiction/A", name: "Saved A" };
describe("configured project identity", () => {
  test("opens the configured root and preserves a matching recent name", () => {
    expect(resolveConfiguredProject(a.path)).toEqual({ ...a, name: "A" });
    expect(resolveConfiguredProject(a.path, a)).toEqual(a);
  });
  test("rejects unmatched roots, fake ids, and unverified roots", () => {
    expect(() => resolveConfiguredProject("/fiction/B", a)).toThrow(/does not match/);
    expect(() => resolveConfiguredProject(a.path, { ...a, id: "unverified" })).toThrow(/does not match/);
    expect(() => resolveConfiguredProject("/fiction/a", a)).toThrow(/does not match/);
    for (const root of [null, undefined, "", " ", 42]) expect(() => resolveConfiguredProject(root)).toThrow(/could not be verified/);
  });
  test("handles canonical Windows root returned by backend without rewriting it", () => {
    expect(resolveConfiguredProject("C:\\Research\\A")).toEqual({ id: "default", path: "C:\\Research\\A", name: "A" });
  });
});
