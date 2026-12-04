import { api } from "../api";

export type AnnotationType = "highlight" | "underline" | "note";

export type PdfAnnotationRecord = {
  sidecar_record_id: string;
  source_id: string;
  page: number;
  text: string;
  quad_points: number[];
  bbox: { left: number; top: number; width: number; height: number };
  type: AnnotationType;
  linked_claim_ids: string[];
  linked_note_ids: string[];
  color: string;
  rev: number;
  content_hash: string;
  quote_hash?: string;
  char_offset?: number;
  link_state: "live" | "target_trashed" | string;
  trust_origin: "user" | string;
};

export type AnnotationDraft = {
  page: number;
  char_offset?: number;
  text: string;
  quad_points: number[];
  type: AnnotationType;
  color: string;
  linked_claim_ids?: string[];
  linked_note_ids?: string[];
};

export type ViewportRect = {
  left: number;
  top: number;
  width: number;
  height: number;
};

export function normalizedQuadFromRect(rect: ViewportRect, pageWidth: number, pageHeight: number): number[] {
  if (pageWidth <= 0 || pageHeight <= 0) {
    throw new Error("page dimensions must be positive");
  }
  const left = rect.left / pageWidth;
  const top = rect.top / pageHeight;
  const right = (rect.left + rect.width) / pageWidth;
  const bottom = (rect.top + rect.height) / pageHeight;
  return [left, top, right, top, right, bottom, left, bottom].map((value) => Number(Math.max(0, Math.min(1, value)).toFixed(6)));
}

export function viewportRectFromQuad(quadPoints: number[], pageWidth: number, pageHeight: number, scale: number): ViewportRect {
  if (quadPoints.length !== 8) {
    throw new Error("quad points must contain 8 numbers");
  }
  const xs = [quadPoints[0], quadPoints[2], quadPoints[4], quadPoints[6]];
  const ys = [quadPoints[1], quadPoints[3], quadPoints[5], quadPoints[7]];
  const left = Math.min(...xs) * pageWidth * scale;
  const top = Math.min(...ys) * pageHeight * scale;
  const width = (Math.max(...xs) - Math.min(...xs)) * pageWidth * scale;
  const height = (Math.max(...ys) - Math.min(...ys)) * pageHeight * scale;
  return {
    left: Math.round(left),
    top: Math.round(top),
    width: Math.round(width),
    height: Math.round(height),
  };
}

/**
 * Convert a browser text-selection rectangle (viewport pixels) into an unscaled
 * page-space rectangle suitable for {@link normalizedQuadFromRect}. `selection`
 * and `canvas` are both getBoundingClientRect() results; `scale` is the current
 * render zoom. Returns null when the selection is empty or does not overlap the
 * rendered page, so a stray selection never produces a bogus highlight.
 */
export function pageRectFromSelection(selection: ViewportRect, canvas: ViewportRect, scale: number): ViewportRect | null {
  const factor = scale > 0 ? scale : 1;
  if (selection.width <= 0 || selection.height <= 0) return null;
  const overlapsX = selection.left < canvas.left + canvas.width && selection.left + selection.width > canvas.left;
  const overlapsY = selection.top < canvas.top + canvas.height && selection.top + selection.height > canvas.top;
  if (!overlapsX || !overlapsY) return null;
  return {
    left: (selection.left - canvas.left) / factor,
    top: (selection.top - canvas.top) / factor,
    width: selection.width / factor,
    height: selection.height / factor,
  };
}

export function annotationDraftFromSelection(input: {
  page: number;
  text: string;
  rect: ViewportRect;
  pageWidth: number;
  pageHeight: number;
  color?: string;
}): AnnotationDraft {
  return {
    page: input.page,
    text: input.text.trim() || "Selected passage",
    type: "highlight",
    color: input.color ?? "yellow",
    quad_points: normalizedQuadFromRect(input.rect, input.pageWidth, input.pageHeight),
  };
}

export function shouldAutoCreateClaim(autoCreateEnabled: boolean): boolean {
  return autoCreateEnabled;
}

export async function listAnnotations(sourceId: string): Promise<PdfAnnotationRecord[]> {
  const payload = await api.get<{ annotations: PdfAnnotationRecord[] }>(`/api/annotations/${encodeURIComponent(sourceId)}`);
  return payload.annotations;
}

export async function createAnnotation(sourceId: string, draft: AnnotationDraft): Promise<PdfAnnotationRecord> {
  const payload = await api.post<{ annotation: PdfAnnotationRecord }>(`/api/annotations/${encodeURIComponent(sourceId)}`, draft);
  return payload.annotation;
}

export async function createClaimFromAnnotation(sidecarRecordId: string, autoCreate: boolean) {
  return api.post<{ created_claim: { id: string; status: string; text: string } | null; review_item: unknown }>(
    `/api/annotations/${encodeURIComponent(sidecarRecordId)}/claim`,
    { auto_create: shouldAutoCreateClaim(autoCreate) },
  );
}
