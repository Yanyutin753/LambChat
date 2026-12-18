/**
 * Sandbox FS API - 桌面工作区文件树的只读数据源
 *
 * 服务端 /api/sandbox/fs/* 把 fs_ls/fs_read 中继到会话绑定的本地 daemon：
 * cwd 权威在服务端（会话存储解析），前端只指定会话与相对路径。
 */

import { API_BASE } from "./config";
import { authFetch, authFetchResponse } from "./fetch";
import { SERVER_BUDGET_FETCH_TIMEOUT_MS } from "./timeouts";
import { waitForSessionWorkspace } from "./sessionWorkspace";

/** fs/list 条目：path 为工作区内相对路径（posix 风格）。 */
export interface SandboxFsEntry {
  path: string;
  is_dir: boolean;
}

/** daemon 文件级错误（path_not_found / permission_denied 等）也在 200 里。 */
export interface SandboxFsListResult {
  entries?: SandboxFsEntry[];
  error?: string;
}

/** fs/read 结果：utf-8 行分页或 base64 二进制（与模型侧 read_file 同源契约）。 */
export interface SandboxFsReadResult {
  encoding?: "utf-8" | "base64" | "binary";
  blob?: Blob;
  content?: string;
  total_lines?: number | null;
  start_line?: number;
  end_line?: number;
  next_offset?: number | null;
  error?: string;
}

async function readPreview(url: string, signal?: AbortSignal): Promise<SandboxFsReadResult> {
  const response = await authFetchResponse(`${url}&stream=true`, { signal });
  if (response.headers.get("Content-Type")?.startsWith("application/octet-stream")) {
    return { encoding: "binary", blob: await response.blob() };
  }
  return response.json();
}

export const sandboxFsApi = {
  /** 列目录（懒加载源）：path 空 = 工作区根。 */
  async list(
    sessionId: string,
    path: string = "",
  ): Promise<SandboxFsListResult> {
    await waitForSessionWorkspace(sessionId);
    const query = new URLSearchParams({ session_id: sessionId });
    if (path) {
      query.set("path", path);
    }
    return authFetch<SandboxFsListResult>(
      `${API_BASE}/api/sandbox/fs/list?${query.toString()}`,
      { timeoutMs: SERVER_BUDGET_FETCH_TIMEOUT_MS },
    );
  },

  /** 读文件预览：行分页（offset 0 基；limit ≤ 2000）。 */
  async read(
    sessionId: string,
    path: string,
    offset: number = 0,
    limit: number = 500,
    signal?: AbortSignal,
  ): Promise<SandboxFsReadResult> {
    await waitForSessionWorkspace(sessionId);
    const query = new URLSearchParams({
      session_id: sessionId,
      path,
      offset: String(offset),
      limit: String(limit),
    });
    return readPreview(
      `${API_BASE}/api/sandbox/fs/read?${query.toString()}`, signal,
    );
  },
};

// ---------------------------------------------------------------------------
// 云端电脑（E2B/Daytona SDK 直连）：与本地端点同契约，供「云端电脑」视图
// ---------------------------------------------------------------------------

export interface SandboxCloudStatus {
  /** 当前云端平台（e2b/daytona/cubesandbox/boxd；沙箱未启用时 null）。 */
  platform: string | null;
  /** running | paused（上次落库值）| not_created | disabled */
  state: string;
}

/** 树数据源抽象：本地（daemon 中继）与云端（SDK 直连）共用同一前端状态机。 */
export interface WorkspaceFsSource {
  list: (sessionId: string, path: string) => Promise<SandboxFsListResult>;
  read: (
    sessionId: string,
    path: string,
    offset?: number,
    limit?: number,
    signal?: AbortSignal,
  ) => Promise<SandboxFsReadResult>;
}

export const sandboxCloudFsApi: WorkspaceFsSource = {
  async list(sessionId, path = "") {
    await waitForSessionWorkspace(sessionId);
    const query = new URLSearchParams({ session_id: sessionId });
    if (path) {
      query.set("path", path);
    }
    return authFetch<SandboxFsListResult>(
      `${API_BASE}/api/sandbox/fs/cloud/list?${query.toString()}`,
      { timeoutMs: SERVER_BUDGET_FETCH_TIMEOUT_MS },
    );
  },

  async read(sessionId, path, offset = 0, limit = 500, signal) {
    await waitForSessionWorkspace(sessionId);
    const query = new URLSearchParams({
      session_id: sessionId,
      path,
      offset: String(offset),
      limit: String(limit),
    });
    return readPreview(
      `${API_BASE}/api/sandbox/fs/cloud/read?${query.toString()}`, signal,
    );
  },
};

export const sandboxFsCloudStatusApi = {
  /** 云端电脑状态速览（零副作用，不唤醒沙箱）。 */
  async status(sessionId: string): Promise<SandboxCloudStatus> {
    const query = new URLSearchParams({ session_id: sessionId });
    return authFetch<SandboxCloudStatus>(
      `${API_BASE}/api/sandbox/fs/cloud/status?${query.toString()}`,
    );
  },
};
