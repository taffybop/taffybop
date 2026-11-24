import { AccountError, getAccount, getAuthConfig } from "./account-api.ts";
import type { AuthConfig } from "./account-api.ts";

export type AuthIntent = "all" | "sign-in" | "sign-up";
export type AuthAction = { kind: "google" | "email" | "signup" | "generic"; label: string; href: string };
export type PublicAuthState = { config: AuthConfig; session: "signed-in" | "signed-out" | "unavailable"; sessionError: string | null };
export type SignInIssueCode = "existing_account_required" | "email_verification_required" | "sign_in_failed" | "sign_in_unavailable";
export type SignInIssue = { code: SignInIssueCode; title: string; message: string };

const signInIssues: Record<SignInIssueCode, Omit<SignInIssue, "code">> = {
  existing_account_required: {
    title: "This account isn’t enabled here",
    message: "This workspace has not enabled that account. Try another enabled Google or email account, or try again after access has been set up.",
  },
  email_verification_required: {
    title: "Verify your email to continue",
    message: "Open your verification email, complete verification, then sign in again. Email verification is required for this workspace.",
  },
  sign_in_failed: {
    title: "We couldn’t complete sign-in",
    message: "Your sign-in attempt could not be completed. Try again using one of the options below.",
  },
  sign_in_unavailable: {
    title: "Sign-in is temporarily unavailable",
    message: "Please try again in a moment. If this continues, return to the home page and try later.",
  },
};

/** The callback contract carries one fixed code, never provider text or credentials. */
export function signInIssueFromSearch(search: string): SignInIssue | null {
  if (search.length > 128) return null;
  const entries = [...new URLSearchParams(search).entries()];
  if (entries.length !== 1 || entries[0][0] !== "error") return null;
  const code = entries[0][1];
  if (!Object.hasOwn(signInIssues, code)) return null;
  return { code: code as SignInIssueCode, ...signInIssues[code as SignInIssueCode] };
}

/** Consume display-only status, then remove every query/fragment without persisting it. */
export function consumeSignInIssue(location: Pick<Location, "pathname" | "search" | "hash">,
  history: Pick<History, "state" | "replaceState">): SignInIssue | null {
  if (location.pathname !== "/sign-in" && location.pathname !== "/sign-in/") return null;
  const issue = signInIssueFromSearch(location.search);
  if (location.search || location.hash) history.replaceState(history.state, "", "/sign-in");
  return issue;
}

/** Only configured broker routes become actions. This creates no account/session. */
export function authActions(config: AuthConfig, intent: AuthIntent = "all"): AuthAction[] {
  if (config.mode !== "oidc" || intent === "sign-up" && config.signup_disabled_reason) return [];
  const actions: AuthAction[] = [];
  if (config.google_login_url) actions.push({ kind: "google", label: "Continue with Google", href: config.google_login_url });
  if (intent !== "sign-up" && config.email_login_url) actions.push({ kind: "email", label: "Sign in with email", href: config.email_login_url });
  if (intent !== "sign-up" && !config.google_login_url && !config.email_login_url && config.login_url) {
    actions.push({ kind: "generic", label: "Sign in to your workspace", href: config.login_url });
  }
  if (intent !== "sign-in" && !config.signup_disabled_reason && config.email_signup_url) {
    actions.push({ kind: "signup", label: "Create an account with email", href: config.email_signup_url });
  }
  return actions;
}

export function authUnavailableReason(config: AuthConfig, intent: AuthIntent): string | null {
  if (config.mode !== "oidc") return config.disabled_reason ?? "Account sign-in is not available in this workspace.";
  if (intent === "sign-up" && config.signup_disabled_reason) return config.signup_disabled_reason;
  return authActions(config, intent).length ? null : intent === "sign-up"
    ? "Account registration is not available in this workspace. If you already have an account, sign in instead."
    : "Sign-in methods are not available right now. Please try again later.";
}

export async function getPublicAuthState(signal?: AbortSignal): Promise<PublicAuthState> {
  const config = await getAuthConfig(signal);
  if (config.mode !== "oidc") return { config, session: "unavailable", sessionError: null };
  try {
    const account = await getAccount(signal);
    if (account.identity_mode === "oidc" && account.credential_kind === "session") {
      return { config, session: "signed-in", sessionError: null };
    }
    return { config, session: "unavailable", sessionError: "A signed-in browser session could not be confirmed." };
  } catch (failure) {
    if (signal?.aborted) throw failure;
    if (failure instanceof AccountError && failure.status === 401) return { config, session: "signed-out", sessionError: null };
    return { config, session: "unavailable", sessionError: "We couldn't check your current session. You can try signing in again." };
  }
}
