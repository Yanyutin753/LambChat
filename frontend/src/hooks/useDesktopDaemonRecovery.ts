import { useEffect } from "react";
import { effectiveApiBase } from "../services/api/serverConfig";
import {
  daemonProcessStatus,
  readPairingPat,
  restartDaemon,
} from "../services/tauri/sandboxShell";
import {
  getSandboxStatusStoreState,
  subscribeSandboxStatus,
  type SandboxStatusStoreState,
} from "../stores/sandboxStatusStore";
import { notifySandboxStatusRefresh } from "./useSandboxStatus";

/** 超过 daemon 正常重连窗口（45s 读超时 + 退避）后仍离线，才触发自动拉起。 */
export const DAEMON_RECOVERY_GRACE_MS = 60_000;
export const DAEMON_RECOVERY_COOLDOWN_MS = 120_000;
const MAX_RECOVERY_ATTEMPTS = 2;

function findCurrentMachine(state: SandboxStatusStoreState) {
  if (!state.currentMachineId) return undefined;
  return state.machines.find(
    (machine) => machine.machine_id === state.currentMachineId,
  );
}

/**
 * 判断本机沙箱是否处于「服务端可达、确属当前账号、但本机持续离线」状态：
 * - 服务端不可达/鉴权失败（statusError != null）时不重启 daemon；
 * - 未同步到本机 machine_id 或本机归属其他账号（列表未命中）时不干预；
 * - 仅当列表命中当前机器且明确 offline 时返回 true。
 */
export function isCurrentMachineStaleOffline(
  state: SandboxStatusStoreState,
): boolean {
  if (state.statusError !== null) return false;
  const current = findCurrentMachine(state);
  return current !== undefined && current.online === false;
}

/**
 * 桌面壳自愈：已配对的本机 daemon 若在休眠唤醒/网络抖动/预算耗尽后持续离线，
 * 在宽限期后有界自动重启一次（最多 2 次，上线即重置），避免常驻桌面端长期假死。
 */
export function useDesktopDaemonRecovery(userId?: string) {
  useEffect(() => {
    if (!userId) return;
    let cancelled = false;
    let recovering = false;
    let attempts = 0;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const clearPending = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    };

    const evaluate = () => {
      if (cancelled) return;
      const state = getSandboxStatusStoreState();
      const current = findCurrentMachine(state);
      if (current && current.online !== false) {
        clearPending();
        attempts = 0;
        return;
      }
      if (!isCurrentMachineStaleOffline(state)) {
        clearPending();
        return;
      }
      if (recovering || timer !== null || attempts >= MAX_RECOVERY_ATTEMPTS) {
        return;
      }
      const delay =
        attempts === 0 ? DAEMON_RECOVERY_GRACE_MS : DAEMON_RECOVERY_COOLDOWN_MS;
      timer = setTimeout(() => {
        timer = null;
        void attemptRecovery();
      }, delay);
    };

    const attemptRecovery = async () => {
      if (
        cancelled ||
        recovering ||
        attempts >= MAX_RECOVERY_ATTEMPTS ||
        !isCurrentMachineStaleOffline(getSandboxStatusStoreState())
      ) {
        return;
      }
      recovering = true;
      try {
        const process = await daemonProcessStatus();
        if (cancelled || process === "unsupported") return;
        const serverUrl = effectiveApiBase() || window.location.origin;
        const existingPat = await readPairingPat(serverUrl);
        if (cancelled || !existingPat) return;
        if (!isCurrentMachineStaleOffline(getSandboxStatusStoreState())) return;
        attempts += 1;
        await restartDaemon();
        if (!cancelled) {
          notifySandboxStatusRefresh();
        }
      } catch (error) {
        console.warn("[DesktopDaemonRecovery] auto-restart failed:", error);
      } finally {
        recovering = false;
        evaluate();
      }
    };

    const unsubscribe = subscribeSandboxStatus(evaluate);
    evaluate();

    return () => {
      cancelled = true;
      clearPending();
      unsubscribe();
    };
  }, [userId]);
}
