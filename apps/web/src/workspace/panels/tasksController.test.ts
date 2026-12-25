import { describe, expect, test } from "bun:test";
import type { TaskRecord } from "../../lib/api";
import { KANBAN_COLUMNS, activeTasks, collectTags, draftTasks, filterByTag, groupByColumn, createTaskMutationGate, runTaskMutation, runTaskReload, moveTaskWithRollback, type TaskMutationKey } from "./tasksController";

const task = (over: Partial<TaskRecord>): TaskRecord => ({ id: "t", title: "t", column: "to_do", ...over });

describe("kanban columns", () => {
  test("exposes the four normative columns in order", () => {
    expect(KANBAN_COLUMNS.map((c) => c.label)).toEqual(["To Do", "In Progress", "Review", "Done"]);
    expect(KANBAN_COLUMNS.map((c) => c.id)).toEqual(["to_do", "in_progress", "review", "done"]);
  });
});

describe("tag filter (HL-UX-02)", () => {
  const tasks = [
    task({ id: "a", title: "Check arXiv 1706.03762 metadata", tags: ["metadata"] }),
    task({ id: "b", title: "Draft methods section", tags: ["writing"] }),
  ];
  test("keeps matching, hides non-matching", () => {
    const filtered = filterByTag(tasks, "metadata");
    expect(filtered.map((t) => t.id)).toEqual(["a"]);
  });
  test("no filter returns all", () => {
    expect(filterByTag(tasks, null)).toHaveLength(2);
  });
  test("collects the tag universe", () => {
    expect(collectTags(tasks)).toEqual(["metadata", "writing"]);
  });
});

describe("lifecycle split (HL-UX-06/07)", () => {
  const tasks = [task({ id: "a" }), task({ id: "d", lifecycle_state: "draft" }), task({ id: "x", lifecycle_state: "dismissed" })];
  test("active excludes drafts and dismissed", () => {
    expect(activeTasks(tasks).map((t) => t.id)).toEqual(["a"]);
  });
  test("drafts collects only draft lifecycle", () => {
    expect(draftTasks(tasks).map((t) => t.id)).toEqual(["d"]);
  });
});

describe("groupByColumn", () => {
  test("buckets tasks by column with to_do default", () => {
    const groups = groupByColumn([task({ id: "a", column: "review" }), task({ id: "b", column: "" })]);
    expect(groups.review.map((t) => t.id)).toEqual(["a"]);
    expect(groups.to_do.map((t) => t.id)).toEqual(["b"]);
  });
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

test("failed move rolls back only its ID, locks same-task actions, and retries after other writes", async () => {
  const gate = createTaskMutationGate();
  const A = task({id: "a", title: "A"});
  const B = task({id: "b", title: "B", lifecycle_state: "draft"});
  const C = task({id: "c", title: "C"});
  let rows = [A, B, C];
  const update = (fn: (current: TaskRecord[]) => TaskRecord[]) => { rows = fn(rows); };
  const pendingHistory: Array<ReadonlySet<TaskMutationKey>> = [];
  const pendingChanged = (value: ReadonlySet<TaskMutationKey>) => pendingHistory.push(value);
  const errors: unknown[] = [];
  const commitErrors: unknown[] = [];
  const requests: string[] = [];
  const move = (id: string, column: string, response: {promise: Promise<TaskRecord>}) => moveTaskWithRollback({
    gate, taskId: id, column, current: () => rows, update, pendingChanged,
    request: () => { requests.push(id); return response.promise; },
    onSuccess: () => {}, onFailure: (err) => errors.push(err), onCommitFailure: (err) => commitErrors.push(err),
  });
  const a = deferred<TaskRecord>(), b = deferred<TaskRecord>(), c = deferred<TaskRecord>();
  const movingA = move("a", "done", a);
  const duplicateA = move("a", "review", deferred<TaskRecord>());
  expect(await duplicateA).toBe(false);
  const acceptingB = runTaskMutation({
    gate, key: "b", pendingChanged,
    request: () => { requests.push("accept-b"); return b.promise; },
    onSuccess: (updated) => update((all) => all.map((entry) => entry.id === "b" ? updated : entry)),
    onFailure: (err) => errors.push(err), onCommitFailure: (err) => commitErrors.push(err),
  });
  const dismissingB = runTaskMutation({
    gate, key: "b", pendingChanged,
    request: async () => { requests.push("dismiss-b"); return B; },
    onSuccess: () => {}, onFailure: () => {}, onCommitFailure: (err) => commitErrors.push(err),
  });
  expect(await dismissingB).toBe(false);
  const movingC = move("c", "review", c);
  expect(requests).toEqual(["a", "accept-b", "c"]);
  expect(rows.find((x) => x.id === "a")?.column).toBe("done");
  const accepted = {...B, lifecycle_state: "active" as const};
  b.resolve(accepted); await acceptingB;
  const created = task({id: "created", title: "New task"});
  await runTaskMutation({
    gate, key: Symbol("create"), pendingChanged, request: async () => created,
    onSuccess: (entry) => update((all) => [...all, entry]),
    onFailure: (err) => errors.push(err), onCommitFailure: (err) => commitErrors.push(err),
  });
  a.reject(new Error("fictional failure")); await movingA;
  expect(rows).toEqual([A, accepted, {...C, column: "review"}, created]);
  expect(errors).toHaveLength(1);
  expect(commitErrors).toHaveLength(0);
  expect(await move("a", "review", deferred<TaskRecord>())).toBe(false);
  const loaded = deferred<TaskRecord[]>(); let reads = 0;
  const retry = () => runTaskReload({
    gate, request: () => { reads++; return loaded.promise; },
    onStart: () => {}, onSuccess: (all) => update(() => all), onFailure: (err) => errors.push(err), onFinish: () => {},
  });
  expect(await retry()).toBe(false); expect(reads).toBe(0);
  const completedC = {...C, column: "review", detail: "Server-owned value"};
  c.resolve(completedC); await movingC;
  expect(rows).toEqual([A, accepted, completedC, created]);
  expect(await move("a", "review", deferred<TaskRecord>())).toBe(false);
  const refreshing = retry();
  expect(reads).toBe(1);
  expect(await retry()).toBe(false);
  expect(await move("a", "review", deferred<TaskRecord>())).toBe(false);
  // A rejected transport response is not proof the server rejected the write.
  const serverA = {...A, column: "done", detail: "Accepted before response was lost"};
  loaded.resolve([serverA, accepted, completedC, created]); await refreshing;
  expect(reads).toBe(1); expect(requests).toEqual(["a", "accept-b", "c"]);
  expect(rows).toEqual([serverA, accepted, completedC, created]);
  expect(pendingHistory.at(-1)?.size).toBe(0);
});

test("lost create and draft responses refresh dependent views only after recovery", async () => {
  for (const key of [Symbol("create"), "draft-id"]) {
    const gate = createTaskMutationGate();
    const events: string[] = [];
    const reload = (fail = false) => runTaskReload({
      gate,
      request: async () => { if (fail) throw new Error("offline"); return []; },
      onStart: () => {}, onFailure: () => {}, onFinish: () => {},
      onSuccess: () => { events.push("board"); },
      onReconciled: () => { events.push("objects", "review"); },
    });
    await reload();
    await runTaskMutation({
      gate, key, pendingChanged: () => {},
      request: async () => { throw new Error("response lost"); },
      onSuccess: () => {}, onFailure: () => {}, onCommitFailure: () => {},
    });
    await reload(true);
    expect(events).toEqual(["board"]);
    await reload();
    await reload();
    expect(events).toEqual(["board", "board", "objects", "review", "board"]);
  }
});

test("successful mutation callback failure never rolls back committed row; failed reload keeps writes blocked", async () => {
  const gate = createTaskMutationGate();
  let rows = [task({id: "a"})];
  const update = (fn: (current: TaskRecord[]) => TaskRecord[]) => { rows = fn(rows); };
  let writes = 0, reads = 0, rollbacks = 0, commitFailures = 0;
  const move = (column: string, failNotify = false) => moveTaskWithRollback({
    gate, taskId: "a", column, current: () => rows, update, pendingChanged: () => {},
    request: async () => { writes++; return {...rows[0], column}; },
    onSuccess: () => { if (failNotify) throw new Error("fictional announcement failure"); },
    onFailure: () => { rollbacks++; }, onCommitFailure: () => { commitFailures++; },
  });
  expect(await move("done", true)).toBe(true);
  expect(rows[0].column).toBe("done");
  expect(rollbacks).toBe(0); expect(commitFailures).toBe(1);
  expect(await move("review")).toBe(false); expect(writes).toBe(1);
  const reload = (fail: boolean) => runTaskReload({gate,
    request: async () => { reads++; if (fail) throw new Error("fictional GET failure"); return rows; },
    onStart: () => {}, onSuccess: (loaded) => update(() => loaded), onFailure: () => {}, onFinish: () => {},
  });
  expect(await reload(true)).toBe(true);
  expect(await move("review")).toBe(false); expect(writes).toBe(1);
  expect(await reload(false)).toBe(true);
  expect(await move("review")).toBe(true);
  expect(reads).toBe(2); expect(writes).toBe(2); expect(rows[0].column).toBe("review");
});
