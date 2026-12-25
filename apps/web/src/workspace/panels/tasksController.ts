import type { TaskRecord } from "../../lib/api";

/** The four normative Kanban columns (HL-UX-01): id maps to task.status/column. */
export const KANBAN_COLUMNS: Array<{ id: string; label: string }> = [
  { id: "to_do", label: "To Do" },
  { id: "in_progress", label: "In Progress" },
  { id: "review", label: "Review" },
  { id: "done", label: "Done" },
];

export const COLUMN_IDS = KANBAN_COLUMNS.map((column) => column.id);

/** Only active tasks appear on the board columns (drafts render as badges). */
export function activeTasks(tasks: TaskRecord[]): TaskRecord[] {
  return tasks.filter((task) => (task.lifecycle_state ?? "active") === "active");
}

export function draftTasks(tasks: TaskRecord[]): TaskRecord[] {
  return tasks.filter((task) => task.lifecycle_state === "draft");
}

/** HL-UX-02: filtering the board by a tag hides non-matching tasks. */
export function filterByTag(tasks: TaskRecord[], tag: string | null): TaskRecord[] {
  if (!tag) return tasks;
  return tasks.filter((task) => (task.tags ?? []).includes(tag));
}

export function collectTags(tasks: TaskRecord[]): string[] {
  const set = new Set<string>();
  for (const task of tasks) for (const tag of task.tags ?? []) set.add(tag);
  return [...set].sort();
}

export function groupByColumn(tasks: TaskRecord[]): Record<string, TaskRecord[]> {
  return tasks.reduce<Record<string, TaskRecord[]>>((groups, task) => {
    const key = task.column || "to_do";
    groups[key] = [...(groups[key] ?? []), task];
    return groups;
  }, {});
}

export type TaskMutationKey = string | symbol;
export type UpdateTasks = (update: (current: TaskRecord[]) => TaskRecord[]) => void;

export function createTaskMutationGate() {
  const pending = new Set<TaskMutationKey>();
  let loading = false;
  let needsReload = false;
  return {
    begin(key: TaskMutationKey) {
      if (loading || needsReload || pending.has(key)) return false;
      pending.add(key);
      return true;
    },
    finish(key: TaskMutationKey) { pending.delete(key); },
    snapshot() { return new Set(pending); },
    requireReload() { needsReload = true; },
    needsReload: () => needsReload,
    beginReload() {
      if (loading || pending.size) return false;
      loading = true;
      return true;
    },
    finishReload(succeeded: boolean) { loading = false; needsReload = !succeeded; },
  };
}

type MutationGate = ReturnType<typeof createTaskMutationGate>;
type MutationOptions<T> = {
  gate: MutationGate;
  key: TaskMutationKey;
  pendingChanged: (pending: ReadonlySet<TaskMutationKey>) => void;
  request: () => Promise<T>;
  onStart?: () => void;
  onSuccess: (updated: T) => void;
  onFailure: (error: unknown) => void;
  onCommitFailure: (error: unknown) => void;
};

export async function runTaskMutation<T>(options: MutationOptions<T>): Promise<boolean> {
  const { gate, key, pendingChanged, request, onStart, onSuccess, onFailure } = options;
  if (!gate.begin(key)) return false;
  try {
    pendingChanged(gate.snapshot());
    let updated: T;
    try {
      onStart?.();
      updated = await request();
    } catch (error) {
      gate.requireReload();
      onFailure(error);
      return true;
    }
    try {
      onSuccess(updated);
    } catch (error) {
      // The write returned success. Reconcile; do not roll back the committed row.
      gate.requireReload();
      options.onCommitFailure(error);
    }
  } finally {
    gate.finish(key);
    pendingChanged(gate.snapshot());
  }
  return true;
}

export async function runTaskReload(options: {
  gate: MutationGate;
  request: () => Promise<TaskRecord[]>;
  onStart: () => void;
  onSuccess: (tasks: TaskRecord[]) => void;
  onReconciled?: () => void;
  onFailure: (error: unknown) => void;
  onFinish: () => void;
}): Promise<boolean> {
  if (!options.gate.beginReload()) return false;
  let succeeded = false;
  try {
    options.onStart();
    options.onSuccess(await options.request());
    if (options.gate.needsReload()) options.onReconciled?.();
    succeeded = true;
  } catch (error) {
    options.onFailure(error);
  } finally {
    options.gate.finishReload(succeeded);
    options.onFinish();
  }
  return true;
}

export function moveTaskOptimistically(tasks: TaskRecord[], taskId: string, column: string): TaskRecord[] {
  return tasks.map((task) => (task.id === taskId ? { ...task, column } : task));
}

export async function moveTaskWithRollback(options: Omit<MutationOptions<TaskRecord>, "key" | "onStart" | "onSuccess" | "onFailure"> & {
  taskId: string;
  column: string;
  current: () => TaskRecord[];
  update: UpdateTasks;
  onSuccess: (updated: TaskRecord) => void;
  onFailure: (error: unknown) => void;
}): Promise<boolean> {
  const { taskId, column, current, update, onSuccess, onFailure } = options;
  const previous = current().find((task) => task.id === taskId);
  if (!previous || (previous.lifecycle_state ?? "active") !== "active" || previous.column === column) return false;
  return runTaskMutation({
    ...options,
    key: taskId,
    onStart: () => update((tasks) => moveTaskOptimistically(tasks, taskId, column)),
    onSuccess: (updated) => {
      if (updated.id !== taskId) throw new Error("Task response identity did not match the request.");
      update((tasks) => tasks.map((item) => item.id === taskId ? updated : item));
      onSuccess(updated);
    },
    onFailure: (error) => {
      update((tasks) => moveTaskOptimistically(tasks, taskId, previous.column));
      onFailure(error);
    },
  });
}
