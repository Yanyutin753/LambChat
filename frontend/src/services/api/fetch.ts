/**
 * Authenticated fetch wrapper with token refresh support
 */

import i18n from "i18next";
import { getRefreshToken } from "./token";
import {
  getValidAccessToken,
  redirectToLogin,
  refreshAccessToken,
  clearAuthState,
} from "./tokenManager";
import { parseErrorDetail, translateApiError } from "../../utils/backendErrors";

// ============================================
// 带认证的 fetch 封装
// ============================================

interface FetchOptions extends RequestInit {
  skipAuth?: boolean;
  _retry?: boolean;
}

/**
 * 带认证的 fetch 封装
 * 自动添加 Authorization header（使用 getValidAccessToken 主动刷新过期 token）
 * 处理 401 响应
 */
export async function authFetchResponse(
  url: string,
  options: FetchOptions = {},
): Promise<Response> {
  const {
    skipAuth = false,
    headers = {},
    _retry = false,
    ...restOptions
  } = options;

  const finalHeaders: HeadersInit = {
    ...(restOptions.body instanceof FormData
      ? {}
      : { "Content-Type": "application/json" }),
    "Accept-Language": i18n.language || "en",
    ...headers,
  };

  // Use getValidAccessToken to proactively refresh expired tokens,
  // avoiding unnecessary 401 round-trips.
  if (!skipAuth) {
    const token = await getValidAccessToken();
    if (token) {
      (finalHeaders as Record<string, string>)["Authorization"] =
        `Bearer ${token}`;
    }
  }

  const response = await fetch(url, {
    ...restOptions,
    headers: finalHeaders,
  });

  // 检查当前用户是否被修改（需要重新登录）
  if (!skipAuth && response.headers.get("X-Force-Relogin") === "true") {
    clearAuthState();
    throw new Error(
      i18n.t("backendErrors.forceRelogin", "用户权限已变更，请重新登录"),
    );
  }

  // 处理 401 未授权响应
  if (response.status === 401 && !skipAuth) {
    const refreshToken = getRefreshToken();

    if (refreshToken && !_retry) {
      try {
        await refreshAccessToken();
      } catch (error) {
        if ((error as Error & { status?: number })?.status === 401)
          redirectToLogin();
        throw error;
      }
      return authFetchResponse(url, {
        ...options,
        skipAuth: false,
        _retry: true,
      });
    }

    redirectToLogin();
    throw new Error("Unauthorized");
  }

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    // 统一契约 {"detail": {code, message, args}}；兼容旧字符串 detail
    const { code, message, args } = parseErrorDetail(errorData);
    const errorMessage = message || `Request failed: ${response.statusText}`;
    const error = new Error(
      translateApiError(code, errorMessage, args, i18n.t.bind(i18n)),
    ) as Error & {
      status?: number;
      code?: string;
      args?: Record<string, unknown>;
    };
    error.status = response.status;
    error.code = code;
    error.args = args;
    throw error;
  }

  return response;
}

export const DEFAULT_AUTH_FETCH_TIMEOUT_MS = 30_000;
/**
 * Exceeds the 30s server-side budget (MCP_SERVER_LOAD_TIMEOUT / SANDBOX_LOCAL_ACK_TIMEOUT)
 * so structured soft-failure and timeout errors reach the UI before client abort (issue #1410).
 */
export const SERVER_BUDGET_FETCH_TIMEOUT_MS = 60_000;
/**
 * Extended ceiling for multi-request remote operations such as GitHub skill preview/install.
 */
export const LONG_REQUEST_FETCH_TIMEOUT_MS = 180_000;

export async function authFetch<T>(
  url: string,
  options: FetchOptions & { timeoutMs?: number } = {},
): Promise<T> {
  const {
    timeoutMs = options.body instanceof FormData
      ? 0
      : DEFAULT_AUTH_FETCH_TIMEOUT_MS,
    ...requestOptions
  } = options;
  const controller = timeoutMs ? new AbortController() : null;
  const abort = () => controller?.abort(options.signal?.reason);
  if (options.signal?.aborted) abort();
  else options.signal?.addEventListener("abort", abort, { once: true });
  const timer = controller
    ? setTimeout(
        () =>
          controller.abort(
            new DOMException(
              i18n.t("backendErrors.requestTimedOut", "Request timed out"),
              "TimeoutError",
            ),
          ),
        timeoutMs,
      )
    : undefined;
  try {
    const response = await authFetchResponse(url, {
      ...requestOptions,
      signal: controller?.signal ?? options.signal,
    });
    // 处理空响应
    // 注意：当响应体为空时返回 null，调用者应处理 T | null 的情况
    // 对于必须返回非空值的场景，API 应确保返回空对象 {} 而不是空响应
    const text = await response.text();
    if (!text) {
      return null as T;
    }

    try {
      return JSON.parse(text) as T;
    } catch {
      console.warn("[authFetch] Failed to parse response as JSON:", text);
      return null as T;
    }
  } finally {
    clearTimeout(timer);
    options.signal?.removeEventListener("abort", abort);
  }
}
