export type VerifiedAccountProfile = { email: string; email_verified: true; display_name: string | null };
export type Account = { schema_version: "2.0"; owner_id: string; identity_mode: "oidc" | "local_development"; credential_kind: string;
  profile?: VerifiedAccountProfile | null };
export type AuthConfig = {
  mode: "oidc" | "local_development" | "disabled";
  login_url: "/auth/login" | null;
  google_login_url?: "/auth/login/google" | null;
  email_login_url?: "/auth/login/email" | null;
  email_signup_url?: "/auth/signup/email" | null;
  email_verification_required?: boolean;
  disabled_reason?: string | null;
  signup_disabled_reason?: string | null;
};
export type CustomerUsage = { schema_version: "2.0"; unit: "taffybop_credits"; configured: boolean;
  access_mode?: "connected_providers";
  plan: { plan_id: string; version: number; period: string; max_pending_jobs: number } | null;
  period_start: string | null; period_end: string | null; granted: string; reserved: string; charged: string;
  available: string; outstanding_reserved: string; pending_jobs: number;
  resources?: { configured: boolean; storage_bytes: number; templates: number; storage_available_bytes: number;
    policy: { max_storage_bytes: number; max_templates: number; retention_days: number } | null } };
export type ApiKey = { id: string; name: string; prefix: string; scopes: string[]; created_at: string; expires_at: string; revoked_at: string | null };
export type NewKey = { id: string; token: string; prefix: string; scopes: string[]; notice: string };
export class AccountError extends Error { status: number; constructor(message: string, status = 0) { super(message); this.status = status; } }
const object = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const text = (v: unknown): v is string => typeof v === "string" && v.length > 0;
const id = (v: unknown): v is string => typeof v === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(v);
const invalid = (): never => { throw new AccountError("The account server returned an invalid response."); };

async function request(path: string, init: RequestInit = {}, signal?: AbortSignal): Promise<unknown> {
  let response: Response;
  const timeout = AbortSignal.timeout(30_000);
  try { response = await fetch(path, { ...init, credentials: "same-origin", cache: "no-store", redirect: "error", signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    headers: { Accept: "application/json", ...(init.body ? { "Content-Type": "application/json" } : {}), ...init.headers } }); }
  catch (failure) { if (signal?.aborted) throw failure; throw new AccountError("Could not reach your account. Please try again."); }
  if (response.status === 204) return null;
  if (Number(response.headers.get("content-length")) > 1024 * 1024) { await response.body?.cancel(); return invalid(); }
  const reader = response.body?.getReader(); const chunks: Uint8Array[] = []; let size = 0;
  if (reader) { try { while (true) { const part = await reader.read(); if (part.done) break;
    size += part.value.byteLength; if (size > 1024 * 1024) { await reader.cancel(); return invalid(); } chunks.push(part.value);
  } } finally { reader.releaseLock(); } }
  const bytes = new Uint8Array(size); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
  let value: unknown;
  try { value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); } catch { return invalid(); }
  if (!response.ok) {
    const error = object(value) && object(value.error) ? value.error : null;
    throw new AccountError(error && text(error.message) ? error.message : "The account request failed.", response.status);
  }
  return value;
}

export async function getAuthConfig(signal?: AbortSignal): Promise<AuthConfig> {
  const value = await request("/auth/config", {}, signal);
  if (!object(value) || !["oidc", "local_development", "disabled"].includes(String(value.mode))
      || value.login_url !== (value.mode === "oidc" ? "/auth/login" : null)
      || (value.email_verification_required !== undefined && typeof value.email_verification_required !== "boolean")
      || (value.signup_disabled_reason !== undefined && value.signup_disabled_reason !== null
        && (!text(value.signup_disabled_reason) || value.signup_disabled_reason.length > 2000))
      || (value.disabled_reason !== undefined && value.disabled_reason !== null && (!text(value.disabled_reason) || value.disabled_reason.length > 2000))) return invalid();
  for (const [field, path] of [["google_login_url", "/auth/login/google"], ["email_login_url", "/auth/login/email"], ["email_signup_url", "/auth/signup/email"]]) {
    const url = value[field];
    if (url !== undefined && url !== null && (value.mode !== "oidc" || url !== path)) return invalid();
  }
  if (value.email_signup_url && value.email_verification_required !== true) return invalid();
  return value as AuthConfig;
}

export async function getAccount(signal?: AbortSignal): Promise<Account> {
  const value = await request("/v2/account", {}, signal);
  if (!object(value) || value.schema_version !== "2.0" || !text(value.owner_id)
      || !["oidc", "local_development"].includes(String(value.identity_mode)) || !text(value.credential_kind)) return invalid();
  if (value.profile !== undefined && value.profile !== null) {
    const profile = value.profile;
    if (value.identity_mode !== "oidc" || !object(profile) || profile.email_verified !== true
        || !text(profile.email) || Array.from(profile.email).length > 254
        || !/^[^\s@]+@[^\s@]+$/u.test(profile.email) || /[\u0000-\u001f\u007f]/u.test(profile.email)
        || !(profile.display_name === null || text(profile.display_name) && Boolean(profile.display_name.trim())
          && Array.from(profile.display_name).length <= 200 && !/[\u0000-\u001f\u007f]/u.test(profile.display_name))) return invalid();
  }
  return value as Account;
}
export async function getCustomerUsage(signal?: AbortSignal): Promise<CustomerUsage> {
  const value = await request("/v2/usage", {}, signal);
  if (!object(value) || value.schema_version !== "2.0" || value.unit !== "taffybop_credits" || typeof value.configured !== "boolean"
      || (value.access_mode !== undefined && value.access_mode !== "connected_providers")
      || !Number.isSafeInteger(value.pending_jobs) || Number(value.pending_jobs) < 0
      || !["granted", "reserved", "charged", "available", "outstanding_reserved"].every((key) => typeof value[key] === "string" && /^\d+(\.\d+)?$/.test(value[key] as string))
      || ![value.period_start, value.period_end].every((v) => v === null || (text(v) && !Number.isNaN(Date.parse(v))))
      || (value.configured ? !object(value.plan) || !text(value.plan.plan_id) || !Number.isInteger(value.plan.version) : value.plan !== null)) return invalid();
  if (value.resources !== undefined) {
    const resource = value.resources;
    if (!object(resource) || typeof resource.configured !== "boolean"
        || ![resource.storage_bytes, resource.templates, resource.storage_available_bytes].every((v) => Number.isSafeInteger(v) && Number(v) >= 0)
        || (resource.configured ? !object(resource.policy) || ![resource.policy.max_storage_bytes, resource.policy.max_templates, resource.policy.retention_days].every((v) => Number.isSafeInteger(v) && Number(v) >= 0) : resource.policy !== null)) return invalid();
  }
  return value as CustomerUsage;
}
export async function listApiKeys(signal?: AbortSignal): Promise<ApiKey[]> {
  const value = await request("/v2/api-keys", {}, signal);
  if (!object(value) || !Array.isArray(value.keys) || !value.keys.every((key) => object(key) && id(key.id) && text(key.name)
      && text(key.prefix) && Array.isArray(key.scopes) && key.scopes.every((scope) => scope === "read" || scope === "write")
      && text(key.created_at) && text(key.expires_at) && (key.revoked_at === null || text(key.revoked_at)))) return invalid();
  return value.keys as ApiKey[];
}
export async function createApiKey(name: string, scopes: string[], expiresInDays: number): Promise<NewKey> {
  const value = await request("/v2/api-keys", { method: "POST", body: JSON.stringify({ name, scopes, expires_in_days: expiresInDays }) });
  if (!object(value) || !id(value.id) || !text(value.token) || !value.token.startsWith("tb_") || !text(value.prefix)
      || !Array.isArray(value.scopes) || !value.scopes.every((scope) => scope === "read" || scope === "write") || !text(value.notice)) return invalid();
  return value as NewKey;
}
export async function revokeApiKey(keyId: string): Promise<void> {
  if (!id(keyId)) return invalid();
  await request(`/v2/api-keys/${keyId}`, { method: "DELETE" });
}
export async function signOut(): Promise<void> { await request("/auth/logout", { method: "POST" }); }
