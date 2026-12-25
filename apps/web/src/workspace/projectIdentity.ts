import type { ActiveProject } from "./store";

export function resolveConfiguredProject(root: unknown, requested?: ActiveProject): ActiveProject {
  if (typeof root !== "string" || !root.trim()) throw new Error("The configured project root could not be verified.");
  if (requested) {
    if (requested.id !== "default" || requested.path !== root) {
      throw new Error("This project does not match the configured workspace. Open the configured project or start the matching backend.");
    }
    return { id: "default", path: root, name: requested.name };
  }
  return { id: "default", path: root, name: root.split(/[\\/]/).filter(Boolean).pop() || "HydraLab Project" };
}
