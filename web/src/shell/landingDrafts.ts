import { getOmnigentServerIdentity } from "@/lib/host";
import { getCurrentUserId } from "@/lib/identity";
import type { LandingDraft, LandingDraftState } from "./NewChatDialog";

/**
 * New session's parked drafts, one slot per `[server, viewer, sourceSessionId]`.
 * They survive navigation within this page load; a refresh starts clean.
 */
export const landingDrafts = new Map<string | null, LandingDraftState>();

export function landingDraftKey(
  siblingSourceId: string | null,
  server = getOmnigentServerIdentity(),
  viewer = getCurrentUserId(),
): string {
  return JSON.stringify([server, viewer, siblingSourceId]);
}

export function ownedLandingDraft(state: LandingDraftState | undefined): LandingDraft | null {
  const draft = state?.draft ?? null;
  return draft?.fromLink && getCurrentUserId() === null ? null : draft;
}

/**
 * Whether New session's draft (the one without a source session) holds text a link from the
 * `spaceId` space put there, edited or not. A later request from that space can add to it
 * instead of replacing what the viewer wrote.
 */
export function newSessionHoldsSpaceDraft(spaceId: string): boolean {
  const draft = ownedLandingDraft(
    landingDrafts.get(landingDraftKey(null)) ?? landingDrafts.get(null),
  );
  return draft?.spaceId === spaceId && draft.message.trim() !== "";
}
