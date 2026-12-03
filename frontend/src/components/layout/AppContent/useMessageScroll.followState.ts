import type { ScrollMessageLike } from "./messageScrollUtils";
import {
  hasNewOutgoingMessage,
  shouldAutoScrollForMessageUpdate,
  shouldStopAutoScrollOnUserScroll,
} from "./messageScrollUtils";

export type MessageScrollUpdateAction =
  | "scroll-to-bottom"
  | "request-scroll-to-bottom"
  | null;

export interface MessageScrollFollowState {
  userScrolledUp: boolean;
  autoScrollActive: boolean;
  streamLockActive: boolean;
  manualDetachFromStream: boolean;
}

export interface MessageScrollSessionResetState
  extends MessageScrollFollowState {
  pendingHistoryScroll: boolean;
  historyScrollArmed: boolean;
  isNearBottom: boolean;
}

export function createMessageScrollFollowState(
  overrides: Partial<MessageScrollFollowState> = {},
): MessageScrollFollowState {
  return {
    userScrolledUp: false,
    autoScrollActive: false,
    streamLockActive: false,
    manualDetachFromStream: false,
    ...overrides,
  };
}

export function getMessageScrollSessionResetState(): MessageScrollSessionResetState {
  return {
    ...createMessageScrollFollowState(),
    pendingHistoryScroll: false,
    historyScrollArmed: false,
    isNearBottom: true,
  };
}

export function shouldResetMessageScrollStateForSessionChange({
  previousSessionId,
  sessionId,
  messageCount,
}: {
  previousSessionId?: string | null;
  sessionId?: string | null;
  messageCount: number;
}): boolean {
  if (previousSessionId === sessionId) {
    return false;
  }

  if (previousSessionId == null && sessionId && messageCount > 0) {
    return false;
  }

  return true;
}

export function getNextMessageListSessionKey({
  previousSessionId,
  sessionId,
  messageCount,
  previousKey,
}: {
  previousSessionId?: string | null;
  sessionId?: string | null;
  messageCount: number;
  previousKey: string;
}): string {
  if (
    !shouldResetMessageScrollStateForSessionChange({
      previousSessionId,
      sessionId,
      messageCount,
    })
  ) {
    return previousKey;
  }

  const nextKey = sessionId ?? "__new_session__";
  // A promoted draft still owns its original key when the user starts another chat.
  return nextKey === previousKey ? `${nextKey}:reset` : nextKey;
}

export function getNextMessageScrollFollowStateForAtBottomChange({
  state,
  atBottom,
}: {
  state: MessageScrollFollowState;
  atBottom: boolean;
}): MessageScrollFollowState {
  if (!atBottom) {
    return state;
  }

  // When the user has explicitly detached from stream-follow (e.g. scrolled up
  // during streaming), reaching the bottom via followOutput must NOT clear their
  // intent — otherwise followOutput and atBottomChange form a feedback loop that
  // prevents the user from ever staying scrolled up.
  if (state.manualDetachFromStream) {
    return state;
  }

  return {
    ...state,
    userScrolledUp: false,
  };
}

export function getNextMessageScrollFollowStateForBottomScroll({
  state,
  streamingAssistantActive,
  clearManualDetachFromStream = false,
}: {
  state: MessageScrollFollowState;
  streamingAssistantActive: boolean;
  clearManualDetachFromStream?: boolean;
}): MessageScrollFollowState {
  if (state.manualDetachFromStream && !clearManualDetachFromStream) {
    return state;
  }

  return {
    ...state,
    userScrolledUp: false,
    autoScrollActive: true,
    streamLockActive: streamingAssistantActive,
    manualDetachFromStream: clearManualDetachFromStream
      ? false
      : state.manualDetachFromStream,
  };
}

export function getNextMessageScrollFollowStateForUserIntent({
  state,
  isMobileViewport: _isMobileViewport,
  streamingAssistantActive,
}: {
  state: MessageScrollFollowState;
  isMobileViewport: boolean;
  streamingAssistantActive: boolean;
}): MessageScrollFollowState {
  const hasActiveStreamFollow =
    state.autoScrollActive ||
    (state.streamLockActive && streamingAssistantActive);

  if (!hasActiveStreamFollow) {
    return state;
  }

  return {
    ...state,
    userScrolledUp: true,
    autoScrollActive: false,
    streamLockActive: false,
    manualDetachFromStream:
      state.manualDetachFromStream || streamingAssistantActive,
  };
}

export function getNextMessageScrollFollowStateForUserGesture({
  state,
  isMobileViewport: _isMobileViewport,
  streamingAssistantActive,
}: {
  state: MessageScrollFollowState;
  isMobileViewport: boolean;
  streamingAssistantActive: boolean;
}): MessageScrollFollowState {
  const hasActiveStreamFollow =
    state.autoScrollActive ||
    (state.streamLockActive && streamingAssistantActive);

  if (!hasActiveStreamFollow) {
    return state;
  }

  return {
    ...state,
    userScrolledUp: true,
    autoScrollActive: false,
    streamLockActive: false,
    manualDetachFromStream:
      state.manualDetachFromStream || streamingAssistantActive,
  };
}

export function getNextMessageScrollFollowStateForUserScroll({
  state,
  isMobileViewport,
  streamingAssistantActive,
  programmaticScroll,
  movedUp,
  isAwayFromBottom,
  deltaScrollPx,
  scrollTop,
  reachedBottom = false,
}: {
  state: MessageScrollFollowState;
  isMobileViewport: boolean;
  streamingAssistantActive: boolean;
  programmaticScroll: boolean;
  movedUp: boolean;
  isAwayFromBottom: boolean;
  deltaScrollPx: number;
  scrollTop: number;
  reachedBottom?: boolean;
}): MessageScrollFollowState {
  if (reachedBottom && !programmaticScroll && !movedUp) {
    return {
      ...state,
      userScrolledUp: false,
      manualDetachFromStream: false,
      streamLockActive: streamingAssistantActive,
    };
  }

  const hasActiveStreamFollow =
    state.autoScrollActive ||
    (state.streamLockActive && streamingAssistantActive);

  if (
    !shouldStopAutoScrollOnUserScroll({
      isMobileViewport,
      autoScrollActive: hasActiveStreamFollow,
      programmaticScroll,
      movedUp,
      isAwayFromBottom,
      deltaScrollPx,
      scrollTop,
    })
  ) {
    return state;
  }

  return {
    ...state,
    userScrolledUp: true,
    autoScrollActive: false,
    streamLockActive: false,
    manualDetachFromStream:
      state.manualDetachFromStream || streamingAssistantActive,
  };
}

export function getMessageUpdateScrollAction({
  previousMessages,
  nextMessages,
  state,
  isNearBottom,
  isLoadingHistory,
  shouldMaintainStreamLock,
}: {
  previousMessages: ScrollMessageLike[];
  nextMessages: ScrollMessageLike[];
  state: MessageScrollFollowState;
  isNearBottom: boolean;
  isLoadingHistory: boolean;
  shouldMaintainStreamLock?: boolean;
}): MessageScrollUpdateAction {
  if (hasNewOutgoingMessage(previousMessages, nextMessages)) {
    return "scroll-to-bottom";
  }

  if (
    shouldAutoScrollForMessageUpdate({
      previousMessages,
      nextMessages,
      userScrolledUp: state.userScrolledUp,
      autoScrollActive: state.autoScrollActive,
      isNearBottom,
      isLoadingHistory,
      shouldMaintainStreamLock,
      manualDetachActive: state.manualDetachFromStream,
    })
  ) {
    return "request-scroll-to-bottom";
  }

  return null;
}

interface ShouldFinalizeHistoryLoadScrollOptions {
  pendingHistoryScroll: boolean;
  isLoadingHistory: boolean;
  messageCount: number;
}

interface ShouldArmPendingHistoryScrollOptions {
  isLoadingHistory: boolean;
  historyScrollArmed: boolean;
}

interface ShouldInferBatchedHistoryLoadReadyOptions {
  previousSessionId?: string | null;
  sessionId?: string | null;
  previousMessageCount: number;
  messageCount: number;
  previousHistoryLoadGeneration: number;
  historyLoadGeneration: number;
  isLoadingHistory: boolean;
  externalNavigationToken?: string | null;
}

export function shouldArmPendingHistoryScroll({
  isLoadingHistory,
  historyScrollArmed,
}: ShouldArmPendingHistoryScrollOptions): boolean {
  return isLoadingHistory && !historyScrollArmed;
}

export function shouldFinalizeHistoryLoadScroll({
  pendingHistoryScroll,
  isLoadingHistory,
  messageCount,
}: ShouldFinalizeHistoryLoadScrollOptions): boolean {
  return pendingHistoryScroll && !isLoadingHistory && messageCount > 0;
}

export function shouldInferBatchedHistoryLoadReady({
  previousSessionId,
  sessionId,
  previousMessageCount,
  messageCount,
  previousHistoryLoadGeneration,
  historyLoadGeneration,
  isLoadingHistory,
  externalNavigationToken,
}: ShouldInferBatchedHistoryLoadReadyOptions): boolean {
  return (
    previousHistoryLoadGeneration !== historyLoadGeneration &&
    previousSessionId !== sessionId &&
    !!sessionId &&
    previousMessageCount === 0 &&
    messageCount > 0 &&
    !isLoadingHistory &&
    !externalNavigationToken
  );
}
