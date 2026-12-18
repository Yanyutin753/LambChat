import { readFileSync } from "node:fs";
import { join } from "node:path";
import i18n from "i18next";
import { afterEach, expect, test, vi } from "vitest";
import {
  authFetch,
  DEFAULT_AUTH_FETCH_TIMEOUT_MS,
} from "../fetch";
import { versionApi } from "../version";
import { authApi } from "../auth";
import { mcpApi } from "../mcp";
import { sandboxFsApi, sandboxCloudFsApi } from "../sandboxFs";
import { skillApi } from "../skill";
import { scheduledTaskApi } from "../scheduledTask";
import { sandboxApi, sandboxApiMachines } from "../sandbox";
import { sessionApi } from "../session";

vi.mock("../tokenManager", () => ({
  getValidAccessToken: async () => "test-token",
}));

vi.mock("../sessionWorkspace", () => ({
  waitForSessionWorkspace: async () => undefined,
}));

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

test.each(["headers", "body"])(
  "JSON request timeout also covers stalled %s",
  async (stage) => {
    vi.useFakeTimers();
    let signal!: AbortSignal;
    vi.stubGlobal(
      "fetch",
      vi.fn((_url, init) => {
        signal = init.signal;
        const stalled = new Promise((_, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), {
            once: true,
          });
        });
        return stage === "headers"
          ? stalled
          : Promise.resolve({
              ok: true,
              status: 200,
              headers: new Headers(),
              text: () => stalled,
            });
      }),
    );
    const request = authFetch("/api/test", { skipAuth: true, timeoutMs: 100 });
    const assertion = expect(request).rejects.toMatchObject({
      name: "TimeoutError",
    });
    await vi.advanceTimersByTimeAsync(100);
    expect(signal.aborted).toBe(true);
    await assertion;
    expect(vi.getTimerCount()).toBe(0);
  },
);

test("caller cancellation is preserved and successful requests release the timer", async () => {
  vi.useFakeTimers();
  const controller = new AbortController();
  controller.abort();
  const fetchMock = vi.fn((_url, init) =>
    init.signal.aborted
      ? Promise.reject(init.signal.reason)
      : Promise.resolve(new Response("{}")),
  );
  vi.stubGlobal("fetch", fetchMock);
  await expect(
    authFetch("/api/test", {
      skipAuth: true,
      timeoutMs: 100,
      signal: controller.signal,
    }),
  ).rejects.toMatchObject({ name: "AbortError" });
  await authFetch("/api/test", { skipAuth: true, timeoutMs: 100 });
  expect(vi.getTimerCount()).toBe(0);
});

test.each([
  ["startup profile", () => authApi.getCurrentUser()],
  ["version", () => versionApi.get()],
  ["update check", () => versionApi.checkForUpdates()],
  ["schedule refresh", () => scheduledTaskApi.listBySession("chat-1")],
  ["schedule save", () => scheduledTaskApi.update("task-1", { name: "Retry" })],
  ["schedule action", () => scheduledTaskApi.runNow("task-1")],
  ["sandbox status", () => sandboxApi.getStatus()],
  ["sandbox machines", () => sandboxApiMachines.listMachines()],
  ["session get", () => sessionApi.get("chat-1")],
  ["session status", () => sessionApi.getStatus("chat-1", "run-1")],
  ["chat submit", () => sessionApi.submitChat("agent-1", "hello", "chat-1")],
])("%s cannot wait indefinitely for a response", async (_name, request) => {
  vi.useFakeTimers();
  vi.stubGlobal(
    "fetch",
    vi.fn(
      (_url, init) =>
        new Promise((_, reject) => {
          init.signal?.addEventListener("abort", () =>
            reject(init.signal.reason),
          );
        }),
    ),
  );
  const assertion = expect(request()).rejects.toMatchObject({
    name: "TimeoutError",
  });
  await vi.advanceTimersByTimeAsync(30_000);
  await assertion;
});

function stubStalledFetch() {
  let signal: AbortSignal | undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(
      (_url, init) => {
        signal = init?.signal;
        return new Promise((_, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(init.signal.reason),
          );
        });
      },
    ),
  );
  return () => signal;
}

test.each([
  ["mcp retest", () => mcpApi.retest("slow-server")],
  ["mcp discoverTools", () => mcpApi.discoverTools("slow-server")],
  ["local sandbox fs list", () => sandboxFsApi.list("chat-1")],
  ["cloud sandbox fs list", () => sandboxCloudFsApi.list("chat-1")],
])(
  "%s outlives the 30s server budget so structured server errors reach the UI",
  async (_name, request) => {
    vi.useFakeTimers();
    const getSignal = stubStalledFetch();
    const pending = request();
    const assertion = expect(pending).rejects.toMatchObject({
      name: "TimeoutError",
    });

    await vi.advanceTimersByTimeAsync(DEFAULT_AUTH_FETCH_TIMEOUT_MS + 1_000);
    expect(getSignal()?.aborted).toBe(false);

    await vi.advanceTimersByTimeAsync(30_000);
    expect(getSignal()?.aborted).toBe(true);
    await assertion;
  },
);

test.each([
  [
    "skill uploadBinaryFile",
    () =>
      skillApi.uploadBinaryFile(
        "demo",
        "asset.bin",
        new File(["data"], "asset.bin"),
      ),
  ],
  [
    "skill previewZip",
    () => skillApi.previewZip(new File(["zip"], "skills.zip")),
  ],
  [
    "skill uploadZip",
    () => skillApi.uploadZip(new File(["zip"], "skills.zip")),
  ],
])(
  "%s does not abort FormData uploads at the 30s default timeout",
  async (_name, request) => {
    vi.useFakeTimers();
    let resolveFetch!: (value: Response) => void;
    let signal: AbortSignal | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn((_url, init) => {
        signal = init?.signal;
        return new Promise<Response>((resolve) => {
          resolveFetch = resolve;
        });
      }),
    );

    const pending = request();
    await vi.advanceTimersByTimeAsync(DEFAULT_AUTH_FETCH_TIMEOUT_MS * 4);
    expect(signal?.aborted ?? false).toBe(false);

    resolveFetch(new Response("{}"));
    await expect(pending).resolves.toEqual({});
  },
);

test.each([
  ["skill previewGitHub", () => skillApi.previewGitHub("https://github.com/a/b")],
  [
    "skill installGitHub",
    () => skillApi.installGitHub("https://github.com/a/b", ["demo"]),
  ],
])(
  "%s allows more than 30s for multi-request GitHub repository operations",
  async (_name, request) => {
    vi.useFakeTimers();
    const getSignal = stubStalledFetch();
    const pending = request();
    const assertion = expect(pending).rejects.toMatchObject({
      name: "TimeoutError",
    });

    await vi.advanceTimersByTimeAsync(DEFAULT_AUTH_FETCH_TIMEOUT_MS + 1_000);
    expect(getSignal()?.aborted).toBe(false);

    await vi.advanceTimersByTimeAsync(150_000);
    expect(getSignal()?.aborted).toBe(true);
    await assertion;
  },
);

test("useMcp retestServer passes an extended timeoutMs exceeding the server budget", () => {
  const source = readFileSync(
    join(__dirname, "../../../hooks/useMcp.ts"),
    "utf-8",
  );
  const retestBlock = source.slice(
    source.indexOf("const retestServer = useCallback("),
    source.indexOf("// Import servers from JSON"),
  );
  expect(retestBlock).toMatch(/timeoutMs:\s*SERVER_BUDGET_FETCH_TIMEOUT_MS/);
});

test("authFetch timeout error message is localized via i18n while preserving TimeoutError name", async () => {
  vi.useFakeTimers();
  const tSpy = vi
    .spyOn(i18n, "t")
    .mockImplementation(((key: string) =>
      key === "backendErrors.requestTimedOut"
        ? "请求超时，请稍后重试"
        : key) as typeof i18n.t);
  stubStalledFetch();

  try {
    const request = authFetch("/api/test", { skipAuth: true, timeoutMs: 100 });
    const assertion = expect(request).rejects.toMatchObject({
      name: "TimeoutError",
      message: "请求超时，请稍后重试",
    });
    await vi.advanceTimersByTimeAsync(100);
    await assertion;
  } finally {
    tSpy.mockRestore();
  }
});
