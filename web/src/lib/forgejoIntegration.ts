/**
 * Client for the Forgejo connection endpoints (``/v1/connections/forgejo/*``).
 *
 * Lets a signed-in user connect their account on the server's Forgejo, so that git on
 * their own hosts signs in there as them. The connect flow is a full-page redirect to
 * Forgejo (the server owns the OAuth handshake); status and disconnect are JSON.
 */

import { withBasePath } from "./basePath";
import { authenticatedFetch } from "./identity";

/** Shape of ``GET /v1/connections/forgejo/status``. */
export interface ForgejoConnectionStatus {
  /** Whether a Forgejo is configured on the server. */
  enabled: boolean;
  /** Whether the current user has connected their account. */
  connected: boolean;
  /** The configured Forgejo, e.g. ``"git.example.com"``. */
  host: string;
  /** Connected Forgejo login, or null when not connected. */
  login: string | null;
  /** Whether the user was connected and Forgejo has ended the sign-in. */
  needs_sign_in: boolean;
  /** Unix epoch seconds the account was connected, or null. */
  connected_at: number | null;
}

/** Fetch the current user's Forgejo connection status. */
export async function fetchForgejoStatus(): Promise<ForgejoConnectionStatus> {
  const res = await authenticatedFetch("/v1/connections/forgejo/status");
  if (!res.ok) {
    throw new Error(`Forgejo status failed: ${res.status}`);
  }
  return (await res.json()) as ForgejoConnectionStatus;
}

/**
 * Begin the connect flow by navigating to the server's connect endpoint, which
 * redirects the browser to Forgejo. ``returnTo`` is where the callback lands afterwards.
 */
export function beginForgejoConnect(returnTo: string): void {
  const url = `/v1/connections/forgejo/connect?return_to=${encodeURIComponent(returnTo)}`;
  window.location.href = withBasePath(url);
}

/** Disconnect the current user's Forgejo account. */
export async function disconnectForgejo(): Promise<void> {
  const res = await authenticatedFetch("/v1/connections/forgejo/disconnect", {
    method: "POST",
    retryRateLimited: true,
  });
  if (!res.ok) {
    throw new Error(`Forgejo disconnect failed: ${res.status}`);
  }
}
