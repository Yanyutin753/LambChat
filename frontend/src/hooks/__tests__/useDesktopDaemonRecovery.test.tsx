/** @vitest-environment jsdom */
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { readFileSync } from "node:fs";
import type { SandboxStatusStoreState } from "../../stores/sandboxStatusStore";
import {
  DAEMON_RECOVERY_COOLDOWN_MS,
  DAEMON_RECOVERY_GRACE_MS,
  isCurrentMachineStaleOffline,
  useDesktopDaemonRecovery,
} from "../useDesktopDaemonRecovery";

const mocks = vi.hoisted(() => ({
  listeners: new Set<() => void>(),
  state: {
    status: { online: false },
    statusError: null,
    refreshing: false,
    machines: [],
    defaultMachineId: null,
    currentMachineId: "m-local",
    wsHealthy: true,
    lastSyncedAt: 1,
  } as SandboxStatusStoreState,
  daemonProcessStatus: vi.fn(),
  readPairingPat: vi.fn(),
  restartDaemon: vi.fn(),
  notifySandboxStatusRefresh: vi.fn(),
}));

vi.mock("../../stores/sandboxStatusStore", () => ({
  getSandboxStatusStoreState: () => mocks.state,
  subscribeSandboxStatus: (listener: () => void) => {
    mocks.listeners.add(listener);
    return () => {
      mocks.listeners.delete(listener);
    };
  },
}));
vi.mock("../../services/tauri/sandboxShell", () => ({
  daemonProcessStatus: mocks.daemonProcessStatus,
  readPairingPat: mocks.readPairingPat,
  restartDaemon: mocks.restartDaemon,
}));
vi.mock("../../services/api/serverConfig", () => ({
  effectiveApiBase: () => "https://lc.example",
}));
vi.mock("../useSandboxStatus", () => ({
  notifySandboxStatusRefresh: mocks.notifySandboxStatusRefresh,
}));

function setStoreState(patch: Partial<SandboxStatusStoreState>) {
  mocks.state = { ...mocks.state, ...patch };
  for (const listener of mocks.listeners) {
    listener();
  }
}

function offlineMachine(machineId = "m-local", online = false) {
  return {
    machine_id: machineId,
    name: "My Desktop",
    platform: "darwin",
    version: "2.15.17",
    confirm_policy: "all",
    online,
    last_seen: 1700_000_000,
  };
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers();
  mocks.listeners.clear();
  mocks.state = {
    status: { online: false },
    statusError: null,
    refreshing: false,
    machines: [offlineMachine("m-local", false)],
    defaultMachineId: "m-local",
    currentMachineId: "m-local",
    wsHealthy: true,
    lastSyncedAt: 1,
  };
  mocks.daemonProcessStatus.mockResolvedValue("running");
  mocks.readPairingPat.mockResolvedValue("lc_pat_valid");
  mocks.restartDaemon.mockResolvedValue(undefined);
});

afterEach(() => {
  vi.useRealTimers();
});

test("desktop frame mounts daemon recovery independently of the settings page", () => {
  const source = readFileSync(
    "src/components/layout/TitleBar/DesktopTitlebarFrame.tsx",
    "utf8",
  );
  expect(source).toMatch(/useDesktopDaemonRecovery\(user\?\.id\)/);
});

test("isCurrentMachineStaleOffline requires reachable status and matching offline machine", () => {
  expect(isCurrentMachineStaleOffline(mocks.state)).toBe(true);
  expect(
    isCurrentMachineStaleOffline({ ...mocks.state, statusError: "failed" }),
  ).toBe(false);
  expect(
    isCurrentMachineStaleOffline({ ...mocks.state, currentMachineId: null }),
  ).toBe(false);
  expect(
    isCurrentMachineStaleOffline({
      ...mocks.state,
      machines: [offlineMachine("other-machine", false)],
    }),
  ).toBe(false);
  expect(
    isCurrentMachineStaleOffline({
      ...mocks.state,
      machines: [offlineMachine("m-local", true)],
    }),
  ).toBe(false);
});

test("restarts a paired wedged or stopped daemon after sustained offline grace window", async () => {
  renderHook(() => useDesktopDaemonRecovery("user-1"));

  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_GRACE_MS - 1000));
  expect(mocks.restartDaemon).not.toHaveBeenCalled();

  await act(() => vi.advanceTimersByTimeAsync(1000));
  expect(mocks.readPairingPat).toHaveBeenCalledWith("https://lc.example");
  expect(mocks.restartDaemon).toHaveBeenCalledTimes(1);
  expect(mocks.notifySandboxStatusRefresh).toHaveBeenCalledTimes(1);
});

test("cancels pending restart when the machine reconnects within the grace window", async () => {
  renderHook(() => useDesktopDaemonRecovery("user-1"));

  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_GRACE_MS / 2));
  act(() => {
    setStoreState({ machines: [offlineMachine("m-local", true)] });
  });
  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_GRACE_MS));

  expect(mocks.restartDaemon).not.toHaveBeenCalled();
});

test("does not restart when unpaired or platform is unsupported", async () => {
  mocks.readPairingPat.mockResolvedValue(null);
  const first = renderHook(() => useDesktopDaemonRecovery("user-1"));
  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_GRACE_MS + 1000));
  expect(mocks.restartDaemon).not.toHaveBeenCalled();
  first.unmount();

  mocks.readPairingPat.mockResolvedValue("lc_pat_valid");
  mocks.daemonProcessStatus.mockResolvedValue("unsupported");
  renderHook(() => useDesktopDaemonRecovery("user-1"));
  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_GRACE_MS + 1000));
  expect(mocks.restartDaemon).not.toHaveBeenCalled();
});

test("caps recovery restarts per offline episode and resets after coming back online", async () => {
  renderHook(() => useDesktopDaemonRecovery("user-1"));

  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_GRACE_MS));
  expect(mocks.restartDaemon).toHaveBeenCalledTimes(1);

  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_COOLDOWN_MS));
  expect(mocks.restartDaemon).toHaveBeenCalledTimes(2);

  // Capped at 2 attempts while still continuously offline (e.g., revoked PAT).
  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_COOLDOWN_MS * 3));
  expect(mocks.restartDaemon).toHaveBeenCalledTimes(2);

  // Coming online resets the recovery budget for any future offline incident.
  act(() => {
    setStoreState({ machines: [offlineMachine("m-local", true)] });
  });
  act(() => {
    setStoreState({ machines: [offlineMachine("m-local", false)] });
  });
  await act(() => vi.advanceTimersByTimeAsync(DAEMON_RECOVERY_GRACE_MS));
  expect(mocks.restartDaemon).toHaveBeenCalledTimes(3);
});
