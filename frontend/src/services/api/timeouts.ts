/**
 * Shared request timeout budgets for authenticated API calls.
 *
 * Kept separate from `./fetch` so tests mocking `../fetch` with `{ authFetch }`
 * do not need to re-declare timeout constant exports.
 */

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
