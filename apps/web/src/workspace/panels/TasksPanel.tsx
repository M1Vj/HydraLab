import { useEffect, useMemo, useRef, useState } from "react";
import { Check, Plus, X } from "lucide-react";
import { api, type TaskRecord } from "../../lib/api";
import type { PanelComponentProps } from "../panelRegistry";
import { EmptyState, FailureState, LoadingState, PanelScaffold } from "./PanelState";
import { useWorkspaceData } from "../data";
import { KANBAN_COLUMNS, activeTasks, collectTags, draftTasks, filterByTag, groupByColumn, createTaskMutationGate, runTaskMutation, runTaskReload, moveTaskWithRollback, type TaskMutationKey } from "./tasksController";

export function TasksPanel({ announce }: PanelComponentProps) {
  const { objects, review } = useWorkspaceData();
  const [tasks, setTasks] = useState<TaskRecord[]>([]);
  const tasksRef = useRef<TaskRecord[]>([]);
  const [gate] = useState(createTaskMutationGate);
  const [pending, setPending] = useState<ReadonlySet<TaskMutationKey>>(() => new Set());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);
  const [tagFilter, setTagFilter] = useState<string | null>(null);

  function updateTasks(update: (current: TaskRecord[]) => TaskRecord[]) {
    const next = update(tasksRef.current);
    tasksRef.current = next;
    setTasks(next);
  }
  function reportError(caught: unknown) {
    setError(caught instanceof Error ? caught : new Error(String(caught)));
  }
  function reportCommitError(caught: unknown) {
    const detail = caught instanceof Error ? caught.message : String(caught);
    setError(new Error("Task request succeeded, but updating the local board or notifications failed. Retry refresh: " + detail));
  }
  function replaceTask(id: string, updated: TaskRecord) {
    if (updated.id !== id) throw new Error("Task response identity did not match the request.");
    updateTasks((current) => current.map((item) => item.id === id ? updated : item));
  }
  useEffect(() => {
    void loadTasks();
  }, []);

  async function loadTasks() {
    await runTaskReload({
      gate,
      request: async () => (await api.get<{ tasks: TaskRecord[] }>("/api/tasks?state=all")).tasks,
      onStart: () => { setLoading(true); setError(null); },
      onSuccess: (loaded) => updateTasks(() => loaded),
      onReconciled: () => { objects.reload(); review.reload(); },
      onFailure: reportError,
      onFinish: () => setLoading(false),
    });
  }
  async function createTask() {
    await runTaskMutation({
      gate, key: Symbol("create"), pendingChanged: setPending,
      request: () => api.post<TaskRecord>("/api/tasks", { title: "Untitled task", column: "to_do" }),
      onSuccess: (created) => { updateTasks((current) => [...current, created]); objects.reload(); },
      onFailure: reportError, onCommitFailure: reportCommitError,
    });
  }
  async function moveTask(task: TaskRecord, column: string) {
    await moveTaskWithRollback({
      gate, taskId: task.id, column, current: () => tasksRef.current,
      update: updateTasks, pendingChanged: setPending,
      request: () => api.patch<TaskRecord>(`/api/tasks/${encodeURIComponent(task.id)}`, { column }),
      onSuccess: () => announce(`Moved task to ${column}`),
      onFailure: reportError, onCommitFailure: reportCommitError,
    });
  }
  async function settleDraft(task: TaskRecord, action: "accept" | "dismiss") {
    const current = tasksRef.current.find((item) => item.id === task.id);
    if (current?.lifecycle_state !== "draft") return;
    await runTaskMutation({
      gate, key: task.id, pendingChanged: setPending,
      request: () => api.post<TaskRecord>(`/api/tasks/${encodeURIComponent(task.id)}/${action}`),
      onSuccess: (updated) => {
        replaceTask(task.id, updated);
        announce(`${action === "accept" ? "Accepted" : "Dismissed"} task ${current.title}`);
        review.reload();
      },
      onFailure: reportError, onCommitFailure: reportCommitError,
    });
  }

  const active = useMemo(() => filterByTag(activeTasks(tasks), tagFilter), [tasks, tagFilter]);
  const drafts = useMemo(() => filterByTag(draftTasks(tasks), tagFilter), [tasks, tagFilter]);
  const byColumn = useMemo(() => groupByColumn(active), [active]);
  const tags = useMemo(() => collectTags(tasks), [tasks]);

  if (loading) return <LoadingState title="Loading tasks" />;
  if (error) return (
    <>
      <FailureState error={error} onRetry={pending.size ? undefined : loadTasks} />
      {pending.size > 0 && <p role="status">Waiting for pending task changes before retry.</p>}
    </>
  );

  return (
    <PanelScaffold title="Tasks">
      <header className="panel-toolbar">
        <button onClick={() => void createTask()}>
          <Plus size={14} /> Add task
        </button>
        <label className="tag-filter">
          <span className="sr-only">Filter by tag</span>
          <select value={tagFilter ?? ""} onChange={(event) => setTagFilter(event.target.value || null)} aria-label="Filter by tag">
            <option value="">All tags</option>
            {tags.map((tag) => (
              <option key={tag} value={tag}>
                {tag}
              </option>
            ))}
          </select>
        </label>
      </header>

      {drafts.length > 0 && (
        <section className="task-drafts" aria-label="Suggested tasks">
          <h3>Suggested ({drafts.length})</h3>
          {drafts.map((task) => (
            <article key={task.id} className="task-card draft" aria-label={`Suggested task ${task.title}`}>
              <span className="origin-badge">{task.origin === "auto" ? "auto-draft" : "assistant"}</span>
              <strong>{task.title}</strong>
              {task.review_category && <small className="review-flag">needs review: {task.review_category}</small>}
              <div className="task-badge-actions">
                <button disabled={pending.has(task.id)} onClick={() => void settleDraft(task, "accept")} aria-label={`Accept ${task.title}`}>
                  <Check size={13} /> Accept
                </button>
                <button disabled={pending.has(task.id)} onClick={() => void settleDraft(task, "dismiss")} aria-label={`Dismiss ${task.title}`}>
                  <X size={13} /> Dismiss
                </button>
              </div>
            </article>
          ))}
        </section>
      )}

      {active.length === 0 && drafts.length === 0 ? (
        <EmptyState title="Empty board" message="Research-linked tasks will appear here." action="Add task" onAction={() => void createTask()} />
      ) : (
        <div className="kanban-board">
          {KANBAN_COLUMNS.map((column) => (
            <section key={column.id} className="kanban-column">
              <h3>{column.label}</h3>
              {(byColumn[column.id] ?? []).map((task) => (
                <article key={task.id} className="task-card" draggable={!pending.has(task.id)} onDragStart={(event) => {
                  if (pending.has(task.id)) { event.preventDefault(); return; }
                  event.dataTransfer.setData("task/id", task.id);
                }}>
                  <strong>{task.title}</strong>
                  {task.detail && <p>{task.detail}</p>}
                  <div className="task-meta">
                    {task.priority && task.priority !== "normal" && <span className={`priority ${task.priority}`}>{task.priority}</span>}
                    {task.due && <span className="due">due {task.due}</span>}
                    {(task.tags ?? []).map((tag) => (
                      <span key={tag} className="tag-chip">
                        {tag}
                      </span>
                    ))}
                  </div>
                  <select value={task.column} disabled={pending.has(task.id)} onChange={(event) => void moveTask(task, event.target.value)} aria-label={`Move ${task.title}`}>
                    {KANBAN_COLUMNS.map((choice) => (
                      <option key={choice.id} value={choice.id}>
                        {choice.label}
                      </option>
                    ))}
                  </select>
                </article>
              ))}
              <div
                className="drop-zone"
                onDragOver={(event) => event.preventDefault()}
                onDrop={(event) => {
                  const task = active.find((item) => item.id === event.dataTransfer.getData("task/id"));
                  if (task) void moveTask(task, column.id);
                }}
              />
            </section>
          ))}
        </div>
      )}
    </PanelScaffold>
  );
}

export { moveTaskOptimistically } from "./tasksController";
