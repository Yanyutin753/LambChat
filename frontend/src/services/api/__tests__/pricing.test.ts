import { beforeEach, expect, test, vi } from "vitest";

const { authFetchMock, getValidAccessTokenMock } = vi.hoisted(() => ({
  authFetchMock: vi.fn(),
  getValidAccessTokenMock: vi.fn(),
}));

vi.mock("../fetch", () => ({
  authFetch: authFetchMock,
}));

vi.mock("../tokenManager", () => ({
  getValidAccessToken: getValidAccessTokenMock,
}));

import { getFxRates } from "../pricing";

beforeEach(() => {
  authFetchMock.mockReset();
  getValidAccessTokenMock.mockReset();
});

test("getFxRates skips network call when visitor is unauthenticated", async () => {
  getValidAccessTokenMock.mockResolvedValue(null);

  const result = await getFxRates(true);

  expect(result).toBeNull();
  expect(authFetchMock).not.toHaveBeenCalled();
});

test("getFxRates fetches pricing rates when access token is available", async () => {
  getValidAccessTokenMock.mockResolvedValue("valid-token");
  authFetchMock.mockResolvedValue({
    base: "USD",
    rates: { CNY: 7.2 },
    synced_at: "2026-12-08T00:00:00Z",
  });

  const result = await getFxRates(true);

  expect(authFetchMock).toHaveBeenCalledTimes(1);
  expect(result).toEqual({
    base: "USD",
    rates: { CNY: 7.2 },
    synced_at: "2026-12-08T00:00:00Z",
  });
});
