import { AccountError, getAccount } from "./account-api.ts";

export type WorkspaceAccess = { status: "ready" | "signed-out" };

/** Resolve the server-owned browser identity before mounting private workspace UI. */
export async function getWorkspaceAccess(signal?: AbortSignal): Promise<WorkspaceAccess> {
  try {
    const account = await getAccount(signal);
    if (account.identity_mode === "local_development" || account.credential_kind === "session") return { status: "ready" };
    throw new AccountError("A signed-in browser session could not be confirmed. Please sign in again.");
  } catch (failure) {
    if (signal?.aborted) throw failure;
    if (failure instanceof AccountError && failure.status === 401) return { status: "signed-out" };
    throw failure;
  }
}
