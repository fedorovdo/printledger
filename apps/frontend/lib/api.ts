import { demoBackupBlob, demoFetch } from "@/lib/demo-data";
import { demoReadOnlyMessage, isDemoMode } from "@/lib/demoMode";
import type { CartridgeTransaction } from "@/lib/types";

const API_BASE_URL = (process.env.NEXT_PUBLIC_API_BASE_URL ?? process.env.NEXT_PUBLIC_API_URL ?? "").replace(
  /\/$/,
  "",
);

const AUTH_TOKEN_KEY = "printledger-access-token";

type JsonBody = Record<string, unknown>;

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function getAuthToken() {
  if (typeof window === "undefined") {
    return null;
  }
  return window.localStorage.getItem(AUTH_TOKEN_KEY);
}

export function setAuthToken(token: string) {
  window.localStorage.setItem(AUTH_TOKEN_KEY, token);
  window.dispatchEvent(new Event("printledger-auth-changed"));
}

export function clearAuthToken() {
  if (typeof window === "undefined") {
    return;
  }
  window.localStorage.removeItem(AUTH_TOKEN_KEY);
  window.dispatchEvent(new Event("printledger-auth-changed"));
}

function redirectToLogin(path: string) {
  if (typeof window === "undefined" || path === "/api/auth/login") {
    return;
  }
  clearAuthToken();
  if (window.location.pathname !== "/login") {
    window.location.href = "/login";
  }
}

async function responseError(response: Response, path: string): Promise<ApiError> {
  let message = `${response.status} ${response.statusText}`;
  try {
    const data = (await response.json()) as { detail?: unknown };
    if (typeof data.detail === "string") {
      message = data.detail;
    } else if (Array.isArray(data.detail)) {
      message = data.detail
        .map((item) =>
          typeof item === "object" && item !== null && "msg" in item
            ? String(item.msg)
            : JSON.stringify(item),
        )
        .join("; ");
    }
  } catch {
    // Keep the HTTP status message when the response has no JSON detail.
  }
  if (response.status === 401) {
    redirectToLogin(path);
  }
  return new ApiError(message, response.status);
}

export function buildApiUrl(path: string) {
  return `${API_BASE_URL}${path}`;
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  if (isDemoMode()) {
    const method = init?.method?.toUpperCase() ?? "GET";
    if (method !== "GET") {
      if (path === "/api/auth/login") {
        return { access_token: "demo-token", token_type: "bearer" } as T;
      }
      if (path === "/api/auth/logout") {
        return { status: "ok" } as T;
      }
      throw new ApiError(demoReadOnlyMessage(), 403);
    }
    return demoFetch(path) as T;
  }

  const token = getAuthToken();
  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(init?.headers ?? {}),
    },
  });

  if (!response.ok) {
    throw await responseError(response, path);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

export async function downloadBlob(path: string): Promise<Blob> {
  if (isDemoMode()) {
    return demoBackupBlob();
  }

  const token = getAuthToken();
  const response = await fetch(buildApiUrl(path), {
    headers: {
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
  });

  if (!response.ok) {
    throw await responseError(response, path);
  }

  return response.blob();
}

export async function downloadApiBlob(path: string): Promise<Blob> {
  if (isDemoMode()) {
    throw new ApiError(demoReadOnlyMessage(), 403);
  }

  const token = getAuthToken();
  const response = await fetch(buildApiUrl(path), {
    headers: {
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
  });

  if (!response.ok) {
    throw await responseError(response, path);
  }

  return response.blob();
}

export async function postFormData<T>(path: string, formData: FormData): Promise<T> {
  if (isDemoMode()) {
    throw new ApiError(demoReadOnlyMessage(), 403);
  }

  const token = getAuthToken();
  const response = await fetch(buildApiUrl(path), {
    method: "POST",
    headers: {
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: formData,
  });

  if (!response.ok) {
    throw await responseError(response, path);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

export function fetchJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  return requestJson<T>(path, { signal });
}

const pageSize = 500;

export async function fetchAllPages<T extends { id: number }>(path: string, signal?: AbortSignal): Promise<T[]> {
  // Demo endpoints return the full fixture regardless of offset.
  if (isDemoMode()) {
    return fetchJson<T[]>(path, signal);
  }

  const items: T[] = [];
  const [pathname, query] = path.split("?", 2);
  const params = new URLSearchParams(query);
  params.set("limit", String(pageSize));
  params.delete("offset");

  while (true) {
    const page = await fetchJson<T[]>(`${pathname}?${params}`, signal);
    if (page.length && items.length && page[0].id <= items[items.length - 1].id) {
      throw new Error(`Invalid pagination cursor for ${pathname}`);
    }
    items.push(...page);
    if (page.length < pageSize) {
      return items;
    }
    params.set("after_id", String(page[page.length - 1].id));
  }
}

export async function fetchOperationPage(before?: CartridgeTransaction) {
  const params = new URLSearchParams({ limit: String(pageSize) });
  if (before) {
    // Keep the server timestamp verbatim, including sub-millisecond precision.
    params.set("before_created_at", before.created_at);
    params.set("before_id", String(before.id));
  }
  const rows = await fetchJson<CartridgeTransaction[]>(`/api/cartridge-transactions?${params}`);
  if (before && rows.some((row) => row.id === before.id)) {
    throw new Error("Invalid operation history cursor");
  }
  return { rows, hasMore: !isDemoMode() && rows.length === pageSize };
}

export function postJson<T>(path: string, body: JsonBody, signal?: AbortSignal): Promise<T> {
  return requestJson<T>(path, {
    method: "POST",
    signal,
    body: JSON.stringify(body),
  });
}

export function patchJson<T>(path: string, body: JsonBody, signal?: AbortSignal): Promise<T> {
  return requestJson<T>(path, {
    method: "PATCH",
    signal,
    body: JSON.stringify(body),
  });
}

export function deleteJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  return requestJson<T>(path, { method: "DELETE", signal });
}

export function compactBody<T extends JsonBody>(body: T): JsonBody {
  return Object.fromEntries(
    Object.entries(body).filter(([, value]) => value !== "" && value !== null && value !== undefined),
  );
}
