/**
 * SSE Connection utilities for useAgent hook
 * Handles SSE connection, reconnection, and stream management
 */

import { fetchEventSource } from "@microsoft/fetch-event-source";
import { uuid } from "../../utils/uuid";
import { sessionApi } from "../../services/api";
import { buildApiUrl } from "../../services/api/config";
import {
  getValidAccessToken,
  refreshAccessToken,
} from "../../services/api/tokenManager";
import { getRefreshToken } from "../../services/api/token";
import type { EventType, StreamEvent } from "./types";
import { handleStreamEvent, type EventHandlerContext } from "./eventHandlers";
import {
  assistantMessageHasContent,
  settleAssistantMessage,
} from "./settleStream";
import type { Message } from "../../types";

/**
 * SSE Connection context
 */
export interface SSEConnectionContext extends EventHandlerContext {
  abortControllerRef: React.MutableRefObject<AbortController | null>;
  sseGenerationRef: React.MutableRefObject<number>;
  isConnectingRef: React.MutableRefObject<boolean>;
  streamingMessageIdRef: React.MutableRefObject<string | null>;
  reconnectTimeoutRef: React.MutableRefObject<ReturnType<
    typeof setTimeout
  > | null>;
  retryCountRef: React.MutableRefObject<number>;
  messagesRef: React.MutableRefObject<Message[]>;
  /** 最近一次收到流事件（含 ping）的时刻；回前台对账/看门狗的存活信号 */
  lastStreamActivityAtRef: React.MutableRefObject<number | null>;
}

/**
 * Exponential backoff for reconnection
 */
export function getReconnectDelay(retryCount: number): number {
  const baseDelay = Math.min(Math.pow(2, retryCount), 30) * 1000;
  const jitter = Math.random() * 1000;
  return baseDelay + jitter;
}

/**
 * Clear reconnect timeout
 */
export function clearReconnectTimeout(
  reconnectTimeoutRef: React.MutableRefObject<ReturnType<
    typeof setTimeout
  > | null>,
): void {
  if (reconnectTimeoutRef.current) {
    clearTimeout(reconnectTimeoutRef.current);
    reconnectTimeoutRef.current = null;
  }
}

export type SSECloseAction = "terminal" | "retry";

export function isTerminalRunStatus(status: string): boolean {
  return ["completed", "error", "failed", "cancelled", "expired"].includes(
    status,
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function isTerminalErrorPayload(data: unknown): boolean {
  if (!isRecord(data)) {
    return false;
  }

  return (
    typeof data.type === "string" ||
    typeof data.run_id === "string" ||
    typeof data.trace_id === "string"
  );
}

export function isTerminalSSEEvent(eventType: string, data?: unknown): boolean {
  if (eventType === "done" || eventType === "complete") {
    return true;
  }

  if (eventType === "error") {
    return isTerminalErrorPayload(data);
  }

  return false;
}

/**
 * 服务端已终结的 run 在本地落定：断开态收尾、封存/移除空壳气泡；
 * 本地内容缺失（断连窗口内完成/重放没挂上）时经 onStaleRunStateDetected
 * 拉起一次历史重载。重连与回前台对账共用。
 */
export function settleRemotelyTerminatedRun(
  ctx: SSEConnectionContext,
  runId: string,
  messageId: string | null,
): void {
  ctx.sseGenerationRef.current += 1;
  clearReconnectTimeout(ctx.reconnectTimeoutRef);
  ctx.abortControllerRef.current?.abort();
  ctx.abortControllerRef.current = null;
  ctx.isConnectingRef.current = false;
  ctx.setConnectionStatus("disconnected");
  ctx.setIsInitializingSandbox(false);
  ctx.streamingMessageIdRef.current = null;
  if (!messageId) return;
  const target = ctx.messagesRef.current.find((m) => m.id === messageId);
  const missingContent =
    !target ||
    target.isStreaming ||
    (target.role === "assistant" && !assistantMessageHasContent(target));
  ctx.setMessages((prev) => settleAssistantMessage(prev, messageId));
  if (missingContent) {
    ctx.onStaleRunStateDetected?.(runId);
  }
}

export function getSSECloseAction({
  receivedTerminalEvent,
}: {
  receivedTerminalEvent: boolean;
}): SSECloseAction {
  return receivedTerminalEvent ? "terminal" : "retry";
}

/**
 * Connect to SSE stream
 */
export async function connectToSSE(
  targetSessionId: string,
  targetRunId: string,
  messageId: string,
  ctx: SSEConnectionContext,
  hasRetried = false,
  connectionGeneration?: number,
): Promise<void> {
  const {
    abortControllerRef,
    sseGenerationRef,
    isConnectingRef,
    streamingMessageIdRef,
    lastStreamActivityAtRef,
    setConnectionStatus,
    retryCountRef,
  } = ctx;

  if (
    connectionGeneration == null &&
    isConnectingRef.current &&
    streamingMessageIdRef.current === messageId
  ) {
    console.log("[SSE] Connection already in progress, skipping...");
    return;
  }
  const generation = connectionGeneration ?? sseGenerationRef.current + 1;
  if (connectionGeneration == null) {
    sseGenerationRef.current = generation;
  }
  const isCurrentConnection = () => sseGenerationRef.current === generation;
  if (!isCurrentConnection()) return;

  isConnectingRef.current = true;
  streamingMessageIdRef.current = messageId;

  abortControllerRef.current?.abort();
  const connectionAbortController = new AbortController();
  abortControllerRef.current = connectionAbortController;

  const token = await getValidAccessToken();
  if (!isCurrentConnection()) return;
  ctx.setMessages((prev) =>
    prev.map((message) =>
      message.id === messageId ? { ...message, isStreaming: true } : message,
    ),
  );
  const headers: Record<string, string> = {};
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  console.log(
    `[SSE] Connecting: session=${targetSessionId}, run_id=${targetRunId}`,
  );

  let receivedTerminalEvent = false;

  const finishStream = () => {
    setConnectionStatus("disconnected");
    isConnectingRef.current = false;
    streamingMessageIdRef.current = null;
    clearReconnectTimeout(ctx.reconnectTimeoutRef);
    ctx.setIsInitializingSandbox(false);
    ctx.setMessages((prev) => settleAssistantMessage(prev, messageId));
    // A suspended WebView may never deliver EOF after the terminal event.
    connectionAbortController.abort();
  };

  if (lastStreamActivityAtRef) {
    lastStreamActivityAtRef.current = Date.now();
  }
  setConnectionStatus("connecting");
  retryCountRef.current = 0;

  try {
    await fetchEventSource(
      buildApiUrl(
        `/api/chat/sessions/${targetSessionId}/stream?run_id=${targetRunId}`,
      ),
      {
        headers,
        signal: connectionAbortController.signal,
        openWhenHidden: true,
        onopen: async (response) => {
          if (!isCurrentConnection()) return;
          if (response.status === 401) {
            if (hasRetried) {
              // refreshAccessToken() in the first attempt already handled redirect
              // if needed, so just abort and throw
              throw new Error("SSE unauthorized after token refresh");
            }
            if (!getRefreshToken()) {
              throw new Error("SSE unauthorized: no refresh token");
            }
            try {
              await refreshAccessToken();
            } catch {
              throw new Error("SSE unauthorized: token refresh failed");
            }
            if (!isCurrentConnection()) return;
            connectionAbortController.abort();
            isConnectingRef.current = false;
            await connectToSSE(
              targetSessionId,
              targetRunId,
              messageId,
              ctx,
              true,
              generation,
            );
            return;
          }
          if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
          }
          console.log("[SSE] Connection established");
          lastStreamActivityAtRef.current = Date.now();
          setConnectionStatus("connected");
          retryCountRef.current = 0;
        },
        onmessage: (event) => {
          if (!isCurrentConnection() || receivedTerminalEvent) return;
          lastStreamActivityAtRef.current = Date.now();
          if (event.event === "ping") return;
          const eventId = event.id || uuid();
          let parsedData: Record<string, unknown>;
          try {
            parsedData = JSON.parse(event.data);
          } catch {
            // Ignore parse errors
            return;
          }
          if (
            event.event === "error" &&
            !isTerminalSSEEvent(event.event, parsedData)
          ) {
            setConnectionStatus("reconnecting");
            throw new Error("SSE transport error before terminal event");
          }
          if (isTerminalSSEEvent(event.event, parsedData)) {
            receivedTerminalEvent = true;
          }
          const timestamp = parsedData._timestamp as string | undefined;
          const streamEvent: StreamEvent = {
            event: event.event as EventType,
            data: event.data,
          };
          handleStreamEvent(streamEvent, messageId, eventId, timestamp, ctx);
          if (receivedTerminalEvent && isCurrentConnection()) finishStream();
        },
        onerror: (err) => {
          if (!isCurrentConnection()) return;
          console.error("[SSE] Connection error:", err);
          setConnectionStatus("reconnecting");
        },
        onclose: () => {
          if (!isCurrentConnection()) return;
          console.log("[SSE] Connection closed");
          const closeAction = getSSECloseAction({ receivedTerminalEvent });
          if (closeAction === "retry") {
            setConnectionStatus("reconnecting");
            throw new Error("SSE closed before terminal event");
          }
          finishStream();
        },
      },
    );
  } catch (err) {
    if (!isCurrentConnection()) return;
    if (err instanceof Error && err.name === "AbortError") {
      console.log("[SSE] Connection aborted");
      return;
    }
    console.error("[SSE] Connection error:", err);
    setConnectionStatus("disconnected");
  } finally {
    if (isCurrentConnection()) {
      isConnectingRef.current = false;
    }
  }
}

/**
 * Smart reconnect with exponential backoff
 */
export async function reconnectSSE(
  ctx: SSEConnectionContext & {
    sessionIdRef: React.MutableRefObject<string | null>;
    currentRunIdRef: React.MutableRefObject<string | null>;
    isReconnectFromHistoryRef: React.MutableRefObject<boolean>;
  },
  runIdOverride?: string | null,
  signal?: AbortSignal,
): Promise<void> {
  const {
    sessionIdRef,
    currentRunIdRef,
    streamingMessageIdRef,
    abortControllerRef,
    isConnectingRef,
    reconnectTimeoutRef,
    retryCountRef,
    messagesRef,
    isReconnectFromHistoryRef,
    setConnectionStatus,
  } = ctx;

  const currentSessId = sessionIdRef.current;
  if (runIdOverride) {
    currentRunIdRef.current = runIdOverride;
    ctx.setCurrentRunId?.(runIdOverride);
  }
  const currentRId = runIdOverride || currentRunIdRef.current;
  // A resumed HITL run gets a new run id, while the previous assistant
  // message may no longer be marked as streaming. Reuse that message so the
  // resumed events continue in the same conversation bubble.
  const currentMsgId =
    streamingMessageIdRef.current ??
    [...messagesRef.current]
      .reverse()
      .find(
        (message) =>
          message.role === "assistant" && !message.metadata?.scheduledTaskId,
      )?.id ??
    currentRId;

  if (!currentSessId || !currentRId) {
    console.log("[SSE] No session/run ID, skipping reconnect");
    return;
  }

  clearReconnectTimeout(reconnectTimeoutRef);
  const generation = ++ctx.sseGenerationRef.current;
  const isCurrentRun = () =>
    !signal?.aborted &&
    ctx.sseGenerationRef.current === generation &&
    sessionIdRef.current === currentSessId &&
    currentRunIdRef.current === currentRId;

  if (abortControllerRef.current) {
    abortControllerRef.current.abort();
    abortControllerRef.current = null;
  }

  isConnectingRef.current = false;

  try {
    const statusData = await sessionApi.getStatus(currentSessId, currentRId, {
      signal,
    });
    if (!isCurrentRun()) return;
    if (isTerminalRunStatus(statusData.status)) {
      console.log("[SSE] Task already completed");
      settleRemotelyTerminatedRun(ctx, currentRId, currentMsgId);
      return;
    }
  } catch (err) {
    console.error("[SSE] Failed to check task status:", err);
  }

  if (!isCurrentRun()) return;
  setConnectionStatus("reconnecting");

  const delay = getReconnectDelay(retryCountRef.current);
  retryCountRef.current += 1;
  console.log(
    `[SSE] Scheduling reconnect in ${delay}ms (retry ${retryCountRef.current})`,
  );

  reconnectTimeoutRef.current = setTimeout(async () => {
    if (!isCurrentRun()) return;
    reconnectTimeoutRef.current = null;
    if (currentMsgId) {
      const msgs = messagesRef.current;
      const lastMsg = msgs.find((m) => m.id === currentMsgId);
      if (lastMsg) {
        isReconnectFromHistoryRef.current = true;
        await connectToSSE(currentSessId, currentRId, currentMsgId, ctx);
      }
    }
  }, delay);
}
