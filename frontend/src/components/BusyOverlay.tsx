import { optionalString, readField } from "../lib/runtimeValues";
// BusyOverlay.tsx — full-page busy overlay shown during active mutations or jobs.
// ProjectLoadingOverlay — higher z-index overlay specifically for project load.
//
// Spec: docs/specs/2026-05-12-notifications-design.md §BusyOverlay logic
// Issue #232
//
// pdui Slice 1 (2026-06-16): inner card replaced with OperationStatusPanel from
// @pdomain/pdomain-ui/status. The outer fixed-position backdrop and data-testid
// root div are kept as a thin local wrapper because BlockingOperationOverlay from
// pdui uses a Radix Dialog Portal (escapes to document.body), which would break
// the driver-contract testid requirement and the DOM-containment assertion in
// ProjectPage.test.tsx (imagePaneEl.contains(screen.getByTestId("busy-overlay"))).
//
// BusyOverlay logic:
//   visible when isMutating prop is true OR activeJob is non-null.
//   Cancel button for save_project, export, auto_rotate_all,
//   propose_page_kinds, and propose_regions jobs (POST cancel endpoint) —
//   every handler with cooperative cancel support (P1-CANCEL,
//   docs/issues/2026-07-21-job-cancel-incomplete.md).
//   Cancel button with "best-effort" tooltip for reload_ocr.
//   No cancel button for refine_bboxes or rotate_page.

import { OperationStatusPanel } from "@pdomain/pdomain-ui/status";
import type { components } from "../api/types";
import { useCancelJob } from "../hooks/useCancelJob";

type Job = components["schemas"]["Job"];
type JobType = components["schemas"]["JobType"];

/**
 * Job types that support real cooperative cancel.
 *
 * `JobType` is now exactly the eight job kinds the runner's registered
 * handlers accept — `tests/unit/core/jobs/test_job_type_contract.py` on the
 * backend fails if the two ever drift again (P1-JOBS-API) — so this policy
 * set is a real `Set<JobType>` again rather than a plain string set.
 */
const CANCELLABLE = new Set<JobType>([
  "save_project",
  "export",
  "auto_rotate_all",
  "propose_page_kinds",
  "propose_regions",
  "ocr_all",
]);

/** Job type that has cancel button but with "best-effort" warning. */
const BEST_EFFORT_CANCEL = new Set<JobType>(["reload_ocr"]);

interface BusyOverlayProps {
  /** The currently active running job, if any. */
  activeJob: Job | null;
  /** True when a page/project mutation is in-flight. */
  isMutating?: boolean;
  /** Called when cancel button is clicked (override for testing). */
  onCancel?: () => void;
}

export function BusyOverlay({ activeJob, isMutating = false, onCancel }: BusyOverlayProps) {
  const visible = isMutating || activeJob !== null;

  // Shared with the book-scoped run toasts in PageActionsCompact — see
  // useCancelJob.ts. One POST /api/jobs/{jobId}/cancel call site, not two.
  const { cancel, mutation: cancelMutation } = useCancelJob();

  if (!visible) return null;

  const jobType = activeJob?.type;
  const showCancel =
    jobType != null && (CANCELLABLE.has(jobType) || BEST_EFFORT_CANCEL.has(jobType));
  const isBestEffort = jobType != null && BEST_EFFORT_CANCEL.has(jobType);

  const message = optionalString(readField(activeJob?.progress, "message")) ?? "Working…";

  function handleCancel() {
    if (onCancel) {
      onCancel();
      return;
    }
    if (activeJob) {
      cancel(activeJob.id);
    }
  }

  const cancelButton = showCancel ? (
    <button
      data-testid="busy-overlay-cancel"
      className="px-3 py-1.5 text-sm rounded-sm border border-border-2 hover:bg-bg-raised disabled:opacity-50"
      onClick={handleCancel}
      disabled={cancelMutation.isPending}
      title={isBestEffort ? "Cancel (best-effort — OCR may not stop immediately)" : undefined}
    >
      Cancel
    </button>
  ) : undefined;

  return (
    // NOTE: data-testid MUST remain on this outer div (not on BlockingOperationOverlay
    // from pdui) because: (1) driver contract requires "busy-overlay" in DOM, and
    // (2) ProjectPage.test.tsx asserts imagePaneEl.contains(getByTestId("busy-overlay")).
    // BlockingOperationOverlay uses Radix Dialog.Portal which escapes to document.body,
    // breaking the containment assertion. OperationStatusPanel renders in-place (no portal).
    <div
      data-testid="busy-overlay"
      className="fixed inset-0 z-40 bg-black/30 backdrop-blur-xs flex items-center justify-center"
      aria-label="Operation in progress"
    >
      <OperationStatusPanel
        title="Working…"
        message={message}
        state="running"
        primaryAction={cancelButton}
      />
    </div>
  );
}

interface ProjectLoadingOverlayProps {
  /** True while the project is being fetched/loaded. */
  isLoading: boolean;
}

export function ProjectLoadingOverlay({ isLoading }: ProjectLoadingOverlayProps) {
  if (!isLoading) return null;

  return (
    // NOTE: data-testid MUST remain on this outer div — driver contract requires
    // "project-loading-overlay" testid. See BusyOverlay comment above for rationale.
    <div
      data-testid="project-loading-overlay"
      className="fixed inset-0 z-50 bg-black/40 backdrop-blur-xs flex items-center justify-center"
      aria-label="Loading project"
    >
      <OperationStatusPanel title="Loading project" message="Loading project…" state="running" />
    </div>
  );
}
