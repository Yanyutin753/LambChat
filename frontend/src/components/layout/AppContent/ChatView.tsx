import { usePhoneOverlay } from "../../../services/capacitor/usePhoneOverlay";
import { FeedbackProvider } from "../../chat/ChatMessage/FeedbackProvider";
import { parseWorkspaceSelection } from "../../chat/workspaceSelection";
import { WorkspaceMediaContext } from "../../../hooks/workspaceMediaContext";
import { useMemo, useCallback, useState, useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import { useNavigate } from "react-router-dom";
import { useAuth } from "../../../hooks/useAuth";
import { ChatMessage } from "../../chat/ChatMessage";
import { AttachmentPreviewHost } from "../../chat/AttachmentPreviewHost";
import { LazyRevealPreviewHost } from "../../chat/ChatMessage/items/LazyRevealPreviewHost";
import { SessionImageGalleryProvider } from "../../chat/ChatMessage/sessionImageGallery";
import { PersistentToolPanelHost } from "../../chat/ChatMessage/items/persistentToolPanelState";
import { ChatInput } from "../../chat/ChatInput";
import { AssistantConversationBar } from "../../assistants/AssistantConversationBar";
import { SessionTodoDock } from "../../chat/SessionTodoDock";
import { AssistantWelcome } from "../../assistants/AssistantWelcome";
import { WelcomePage } from "../../chat/WelcomePage";
import { Virtuoso, type ListRange, type VirtuosoHandle } from "react-virtuoso";
import { ApprovalPanel } from "../../panels/ApprovalPanel";
import { setSteerCancelHandler } from "../../chat/steerCancelStore";
import {
  ChatSkeleton,
  ChatSkeletonMessagesOnly,
} from "../../skeletons/ChatSkeletons";
import { useMessageScroll } from "./useMessageScroll";
import {
  createInitialStartReachedSkipper,
  getAtBottomThresholdPx,
  getMessageListFooterSpacerClass,
  shouldPreloadOlderHistory,
} from "./messageScrollUtils";
import { getNextMessageListSessionKey } from "./useMessageScroll";
import {
  toDataIndex,
  translateVirtuosoRange,
  wrapVirtuosoHandleForDataIndices,
} from "./virtuosoIndexOffset";
import {
  isSessionRunning,
  shouldShowStreamingFooterSkeleton,
} from "./sessionState";
import type { Message, MessageAttachment } from "../../../types";
import type { ChatViewProps } from "./ChatViewProps";
import { useChatOutline } from "./useChatOutline";
import {
  shouldShowMessageOutline,
  createMessageAnchorId,
} from "./messageOutline";
import { SessionBookmarksButton } from "../../chat/SessionBookmarksButton";
import { loadHistoryUntilMessageFound } from "../../../utils/bookmarkHistoryPaging";
import {
  MessageTimelineRail,
  updateTimelineRange,
} from "./MessageTimelineRail";
import { useRevealPreview } from "./useRevealPreview";
import { findCancelledRetryTarget } from "../../chat/ChatMessage/cancelledRetry";
import {
  hasVisiblePersistentGoal,
  getGoalForMessage,
  getVisibleActiveGoalForMessages,
} from "../../chat/goalVisibility";
import { sessionApi } from "../../../services/api";
import {
  syncToolCallPanelStore,
  toolCallPanelStore,
} from "../../chat/ChatMessage/toolCallPanelStore";
import { syncSubagentPanelStore } from "../../chat/ChatMessage/subagentPanelState";
import { subagentPanelStore } from "../../chat/ChatMessage/subagentPanelStore";
import { clearSubagentPanelAutoOpenState } from "../../chat/ChatMessage/subagentPanelControl";
import { resetStreamFollowSignal } from "../../chat/streamFollowSignal";
import { clearUiExpansions } from "../../chat/ChatMessage/uiExpansionStore";
import { hasPendingAskHuman } from "../../../hooks/useAgent/messageParts";

const FLOATING_SCROLL_BUTTON_OFFSET_CLASS = "bottom-full mb-3";
// Virtuoso 反向无限滚动的起始索引：前插旧消息时递减 firstItemIndex，
// Virtuoso 会保持可视区滚动位置不跳动
const HISTORY_FIRST_ITEM_INDEX = 1_000_000;

export function ChatView({
  draftKey,
  messages,
  sessionId,
  assistant,
  onAssistantResolved,
  composerFocusRequest,
  currentRunId,
  isLoading,
  workspaceLocked = false,
  workspaceSaving = false,
  workspaceUnconfirmed = false,
  onRetryWorkspaceRead,
  isLoadingHistory,
  historyLoadGeneration,
  hasMoreHistoryTraces = false,
  isLoadingOlderHistory = false,
  onLoadOlderHistory,
  connectionStatus,
  canSendMessage,
  tools,
  onToggleTool,
  onToggleCategory,
  onToggleAll,
  toolsLoading,
  enabledToolsCount,
  totalToolsCount,
  skills,
  onToggleSkill,
  onToggleSkillCategory,
  onToggleAllSkills,
  skillsLoading,
  pendingSkillNames,
  skillsMutating,
  enabledSkillsCount,
  totalSkillsCount,
  enableSkills,
  personaPresets,
  personaPresetsTotal,
  personaPresetsLoaded,
  hasMorePersonaPresets,
  isLoadingMorePersonaPresets,
  onLoadMorePersonaPresets,
  personaPresetsPage,
  onPersonaPresetsPageChange,
  onPersonaPresetsSearchChange,
  onPersonaPresetsTagChange,
  selectedPersonaPresetId,
  selectedPersonaName,
  selectedPersonaSnapshot,
  personaSkillsControlled,
  personaPresetsLoading,
  personaPresetsError,
  onRetryPersonaPresets,
  personaPresetsMutating,
  onUsePersonaPreset,
  onTogglePersonaPreference,
  onCopyPersonaPreset,
  onSavePersonaPreset,
  onClearPersonaPreset,
  canManagePersonaPresets,
  agentOptions,
  agentOptionValues,
  onToggleAgentOption,
  modelSupportsThinking,
  agents,
  agentsLoading,
  agentsError,
  onRetryAgents,
  currentAgent,
  onSelectAgent,
  selectedTeamId,
  onSelectTeam,
  onOpenTeamBuilder,
  approvals,
  onRespondApproval,
  approvalLoading,
  onSendMessage,
  onStopGeneration,
  onSupplementFollowUpMessage,
  onQueueFollowUpMessage,
  steerMessages,
  queueControl,
  onCancelSteer,
  activeGoal,
  persistentGoal,
  persistentGoalBusy,
  onControlPersistentGoal,
  onUpdatePersistentGoal,
  goalsByRunId,
  onClearActiveGoal,
  attachments,
  onAttachmentsChange,
  externalNavigationToken,
  externalNavigationTargetFile,
  externalNavigationPreview,
  externalNavigationTargetRunId,
  externalNavigationTargetRunPending,
  externalScrollToBottom,
  outlineToggleRef,
  autoModeEnabled = false,
  goalModeEnabled = false,
  onToggleAutoMode,
  onToggleGoalMode,
}: ChatViewProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { user } = useAuth();
  const sessionRunning = isSessionRunning(messages, isLoading);
  const hasPendingApproval = approvals.length > 0;
  usePhoneOverlay({
    draftKey,
    agentOptionValues,
    approvals,
    approvalLoading,
    onRespondApproval,
    onSendMessage,
    onStopGeneration,
    ready:
      !!user &&
      canSendMessage &&
      !workspaceLocked &&
      !workspaceSaving &&
      !workspaceUnconfirmed &&
      agentOptionValues?.sandbox === "local",
    running: sessionRunning,
  });
  const hasVisibleStreamingMessage = messages.some(
    (message) => message.role === "assistant" && message.isStreaming,
  );

  useEffect(() => {
    toolCallPanelStore.clear();
    subagentPanelStore.clear();
    // 自动开面板的标记/静音记录、行内展开状态不跨会话存活
    clearSubagentPanelAutoOpenState();
    clearUiExpansions();
    resetStreamFollowSignal();
  }, [sessionId]);

  useEffect(() => {
    syncToolCallPanelStore(messages);
    syncSubagentPanelStore(messages);
  }, [messages]);

  // 流式期间 messages 每个 tick 都换引用：行级回调和 composer 的 onSend
  // 经 ref 读取最新值，保持身份稳定，Virtuoso 可见行与 memo(ChatInput)
  // 才不会每 tick 全量重渲（长会话下滑动掉帧的主因）
  const messagesRef = useRef(messages);
  const onSendMessageRef = useRef(onSendMessage);
  useEffect(() => {
    messagesRef.current = messages;
    onSendMessageRef.current = onSendMessage;
  });

  // O(全部 parts) 的 ask-human 扫描每 tick 只跑一次（此前每渲染两遍）
  const hasPendingAskHumanParts = useMemo(
    () =>
      hasPendingAskHuman(messages.flatMap((message) => message.parts ?? [])),
    [messages],
  );

  const showStreamingFooterSkeleton = shouldShowStreamingFooterSkeleton({
    connectionStatus,
    sessionRunning,
    messageCount: messages.length,
    hasVisibleStreamingMessage,
  });

  const getGreetingKey = () => {
    const h = new Date().getHours();
    if (h < 6) return "chat.goodEvening";
    if (h < 12) return "chat.goodMorning";
    if (h < 18) return "chat.goodAfternoon";
    return "chat.goodEvening";
  };
  const greeting = user?.username
    ? t(getGreetingKey(), { name: user.username })
    : t(getGreetingKey());

  const previousSessionIdRef = useRef<string | null | undefined>(sessionId);
  const [messageListSessionKey, setMessageListSessionKey] = useState(
    sessionId ?? "__new_session__",
  );
  // 同帧切换列表 key，避免历史定位后再重挂把滚动位置重置到顶部。
  if (previousSessionIdRef.current !== sessionId) {
    const previousSessionId = previousSessionIdRef.current;
    previousSessionIdRef.current = sessionId;
    setMessageListSessionKey((previousKey) =>
      getNextMessageListSessionKey({
        previousSessionId,
        sessionId,
        messageCount: messages.length,
        previousKey,
      }),
    );
  }

  // --- Older-history pagination (reverse infinite scroll) ---
  // Virtuoso 的 firstItemIndex 反向无限滚动：前插旧消息时递减 firstItemIndex，
  // Virtuoso 保持可视区滚动位置不跳动。Virtuoso 对外的索引是绝对索引，
  // 与数据索引的换算集中在 virtuosoIndexOffset。
  const [firstItemIndex, setFirstItemIndex] = useState(
    HISTORY_FIRST_ITEM_INDEX,
  );
  const firstItemIndexRef = useRef(firstItemIndex);
  useEffect(() => {
    firstItemIndexRef.current = firstItemIndex;
  }, [firstItemIndex]);
  const prevRenderItemsRef = useRef<Message[]>([]);
  // firstItemIndex 必须与前插数据落在同一次 commit：若放到事后 effect 里
  // 修正，中间那一帧会被 Virtuoso 当成顶部插入，滚动位置被重置——表现
  // 就是上滑加载更早消息时视口跳回列表顶部。渲染期 setState 会让 React
  // 丢弃本帧、带着新锚点立即重渲，两处变更同帧生效。
  const previousFirstMessageId = prevRenderItemsRef.current[0]?.id;
  const prependCount =
    previousFirstMessageId !== undefined &&
    messages.length > 0 &&
    messages[0].id !== previousFirstMessageId
      ? messages.findIndex((message) => message.id === previousFirstMessageId)
      : -1;
  if (prependCount > 0) {
    // ref 与 state 同帧更新：rangeChanged 的换算读 ref，父组件的
    // useEffect 晚于 Virtuoso 的事件发射，靠 effect 同步会留一帧用旧
    // 基准换算的窗口（dataRange 偏移一个分页量，时间轴点亮错位）。
    const nextFirstItemIndex = Math.max(
      0,
      firstItemIndexRef.current - prependCount,
    );
    firstItemIndexRef.current = nextFirstItemIndex;
    setFirstItemIndex(nextFirstItemIndex);
  }
  prevRenderItemsRef.current = messages;

  const {
    messagesContainerRef,
    virtuosoRef,
    handleVirtuosoScrollerElementChange,
    messagesEndRef,
    isNearBottom,
    isNearTop,
    manualDetachFromStreamRef,
    handleVirtuosoAtBottomChange,
    scrollToBottom,
    scrollToTop,
  } = useMessageScroll(
    messages,
    sessionId,
    externalNavigationToken,
    externalNavigationTargetFile,
    externalNavigationTargetRunId,
    externalNavigationTargetRunPending,
    externalScrollToBottom,
    isLoadingHistory,
    historyLoadGeneration,
    null,
  );

  // 大纲/时间轴按数据索引调用 scrollToIndex；该 API 原生就期望数据索引
  // （与 rangeChanged 上报的绝对索引不对称），适配器只做语义透传
  const dataIndexVirtuosoRef = useMemo<React.RefObject<VirtuosoHandle | null>>(
    () => ({
      get current() {
        const handle = virtuosoRef.current;
        return handle ? wrapVirtuosoHandleForDataIndices(handle) : null;
      },
    }),
    [virtuosoRef],
  );

  // Virtuoso 挂载期间 startReached 可能在初始定位完成前首报一次；
  // loading 标志此刻已清空，须按 remount 粒度忽略，避免误加载旧页。
  const startReachedSkipperRef = useRef(createInitialStartReachedSkipper());
  const prevVisibleStartIndexRef = useRef<number | null>(null);
  const prevMessageListSessionKeyRef = useRef(messageListSessionKey);
  if (prevMessageListSessionKeyRef.current !== messageListSessionKey) {
    prevMessageListSessionKeyRef.current = messageListSessionKey;
    // 在渲染阶段恢复跳过（而非 effect），确保先于新列表挂载期间
    // Virtuoso 上报的那次 startReached；近顶预加载的首报基准一并重置。
    startReachedSkipperRef.current.reset();
    prevVisibleStartIndexRef.current = null;
  }

  const handleVirtuosoStartReached = useCallback(() => {
    if (startReachedSkipperRef.current.shouldSkip()) return;
    // 历史整页加载期间列表也可能短暂处于顶部，此时不自动翻页
    if (isLoadingHistory || isLoadingOlderHistory || !hasMoreHistoryTraces) {
      return;
    }
    onLoadOlderHistory?.();
  }, [
    hasMoreHistoryTraces,
    isLoadingHistory,
    isLoadingOlderHistory,
    onLoadOlderHistory,
  ]);

  // --- Outline panel (side effects managed by hook) ---
  const { outlineItems, handleVisibleRangeChange: handleOutlineRangeChange } =
    useChatOutline(messages, dataIndexVirtuosoRef, outlineToggleRef, t);

  // --- Timeline rail (mini-map navigation strip) ---
  const showTimelineRail = shouldShowMessageOutline(messages);

  const handleVisibleRangeChange = useCallback(
    (range: ListRange) => {
      const dataRange = translateVirtuosoRange(
        range,
        firstItemIndexRef.current,
      );
      handleOutlineRangeChange(dataRange);
      updateTimelineRange(dataRange);
      // 近顶自动预加载更早一页（无边滑动）：用户上滑进入距顶阈值即触发，
      // 通常无需看到「加载更早的消息」按钮；挂载/换会话首报不触发。
      if (
        shouldPreloadOlderHistory({
          startIndex: dataRange.startIndex,
          previousStartIndex: prevVisibleStartIndexRef.current,
          isLoading: isLoadingHistory,
          isLoadingOlder: isLoadingOlderHistory,
          hasMore: hasMoreHistoryTraces,
        })
      ) {
        onLoadOlderHistory?.();
      }
      prevVisibleStartIndexRef.current = dataRange.startIndex;
    },
    [
      handleOutlineRangeChange,
      hasMoreHistoryTraces,
      isLoadingHistory,
      isLoadingOlderHistory,
      onLoadOlderHistory,
    ],
  );

  const handleTimelineNavigate = useCallback(
    (anchorId: string, messageIndex: number) => {
      // 瞬时跳转：smooth 在长虚拟列表上是「估算→滚动→测量→修正」多段
      // 迭代，表现为长时间停顿后缓慢爬行；小地图点击应立即到位。
      // offset: -24 等效消息行的 scroll-mt-6 留白，一次滚动到位；不追加
      // rAF scrollIntoView——它与 scrollToIndex 的测量修正竞争，远距离
      // 条目按过期布局二次滚动会冲过头一轮（点亮落在点击轮的下一轮）。
      dataIndexVirtuosoRef.current?.scrollToIndex({
        index: messageIndex,
        behavior: "auto",
        align: "start",
        offset: -24,
      });
      requestAnimationFrame(() => {
        const el = document.getElementById(anchorId);
        if (el) {
          el.setAttribute("data-external-navigation-highlighted", "true");
          setTimeout(() => {
            el.removeAttribute("data-external-navigation-highlighted");
          }, 1600);
        }
      });
    },
    [dataIndexVirtuosoRef],
  );

  // 本会话书签快捷入口：按消息 id 在当前列表内定位并高亮；
  // 目标在更早的历史分页里时，先自动向前翻页加载再跳转
  const messagesForBookmarkRef = useRef(messages);
  messagesForBookmarkRef.current = messages;
  const hasMoreTracesRef = useRef(hasMoreHistoryTraces);
  hasMoreTracesRef.current = hasMoreHistoryTraces;

  const handleNavigateToBookmark = useCallback(
    async (messageId: string) => {
      const findIndex = () =>
        messagesForBookmarkRef.current.findIndex((m) => m.id === messageId);

      if (findIndex() === -1) {
        if (!hasMoreTracesRef.current) {
          toast.error(t("bookmarks.messageMissing"));
          return;
        }
        toast(t("bookmarks.locating"), { icon: "⏳" });
        await loadHistoryUntilMessageFound({
          isFound: () => findIndex() !== -1,
          hasMore: () => hasMoreTracesRef.current,
          loadOlder: () => onLoadOlderHistory?.(),
        });
        const index = findIndex();
        if (index === -1) {
          toast.error(t("bookmarks.messageMissing"));
          return;
        }
        handleTimelineNavigate(createMessageAnchorId(messageId), index);
        return;
      }

      handleTimelineNavigate(createMessageAnchorId(messageId), findIndex());
    },
    [handleTimelineNavigate, onLoadOlderHistory, t],
  );

  // --- Reveal preview ---
  const {
    activePreview,
    activePreviewAutomatic,
    handleOpenPreview,
    handleClosePreview,
    handlePreviewInteraction,
    latestAutoPreview,
  } = useRevealPreview(
    messages,
    messagesContainerRef,
    scrollToBottom,
    isNearBottom,
    sessionId,
    externalNavigationToken,
    externalNavigationPreview,
    currentRunId,
    isLoading && !isLoadingHistory,
  );

  // --- Goal visibility ---
  const visibleActiveGoal = useMemo(
    () => getVisibleActiveGoalForMessages(activeGoal, messages),
    [activeGoal, messages],
  );
  const showWelcome =
    messages.length === 0 && !hasVisiblePersistentGoal(persistentGoal);
  const composerGoal =
    visibleActiveGoal ??
    (activeGoal?._persistent_id &&
    activeGoal._persistent_id === persistentGoal?.id
      ? activeGoal
      : null);
  const isMobileViewport =
    typeof window !== "undefined" ? window.innerWidth < 640 : false;

  // --- Message action handlers ---
  const handleForkMessage = useCallback(
    async (messageId: string) => {
      if (!sessionId) return;
      try {
        const response = await sessionApi.forkMessage(sessionId, messageId);
        toast.success(t("chat.message.forkSuccess"));
        navigate(`/chat/${response.session.id}`);
      } catch (error) {
        toast.error(
          error instanceof Error ? error.message : t("chat.message.forkFailed"),
        );
      }
    },
    [navigate, sessionId, t],
  );

  const handleRetryCancelledMessage = useCallback(
    (messageId: string) => {
      if (sessionRunning || !canSendMessage) {
        return;
      }

      const target = findCancelledRetryTarget(messagesRef.current, messageId);
      if (!target) {
        return;
      }

      onSendMessage(target.content, target.attachments);
    },
    [canSendMessage, onSendMessage, sessionRunning],
  );

  const handleRecommendQuestionClick = useCallback(
    (question: string) => {
      if (sessionRunning || !canSendMessage) {
        return;
      }
      onSendMessage(question);
    },
    [canSendMessage, onSendMessage, sessionRunning],
  );

  // --- Virtuoso rendering ---
  const handleVirtuosoFollowOutput = useCallback(
    (isAtBottom: boolean) => {
      if (isLoadingHistory) {
        return isAtBottom ? "auto" : false;
      }
      // When the user has explicitly scrolled up during streaming, do not let
      // Virtuoso's built-in followOutput pull the view back to the bottom.
      if (manualDetachFromStreamRef.current) {
        return false;
      }
      return isAtBottom ? "smooth" : false;
    },
    [isLoadingHistory, manualDetachFromStreamRef],
  );

  // The Scroller identity must stay stable for the lifetime of the list:
  // react-virtuoso remounts the whole scroller subtree (resetting scroll to
  // the first message) whenever components.Scroller changes identity. The
  // completion commit — streaming stops + connectionStatus flips to
  // "disconnected" while isLoading is still true until sendMessage's finally
  // runs — toggles the skeleton flag, which must never reach the Scroller.
  // Only the Footer may be recreated; its remount cannot move scroll position.
  const virtuosoScrollerComponent = useCallback(
    (
      scrollerProps: React.HTMLAttributes<HTMLDivElement> & {
        children?: React.ReactNode;
        ref?: React.Ref<HTMLDivElement>;
      },
    ) => {
      const { children, ref: vRef, ...props } = scrollerProps;
      return (
        <div
          {...props}
          className={`chat-message-scroller ${props.className ?? ""}`}
          ref={(el: HTMLDivElement | null) => {
            handleVirtuosoScrollerElementChange(el);
            if (typeof vRef === "function") vRef(el);
            else if (vRef)
              (vRef as React.MutableRefObject<HTMLDivElement | null>).current =
                el;
          }}
        >
          {children}
        </div>
      );
    },
    [handleVirtuosoScrollerElementChange],
  );

  const virtuosoFooterComponent = useCallback(
    () => (
      <>
        {showStreamingFooterSkeleton && (
          <div className="pb-4">
            <ChatSkeletonMessagesOnly count={3} />
          </div>
        )}
        <div
          ref={messagesEndRef}
          className={getMessageListFooterSpacerClass(isMobileViewport)}
        />
      </>
    ),
    [showStreamingFooterSkeleton, isMobileViewport, messagesEndRef],
  );

  const virtuosoHeaderComponent = useCallback(() => {
    if (!hasMoreHistoryTraces && !isLoadingOlderHistory) return null;
    return (
      <div className="flex justify-center py-3">
        {isLoadingOlderHistory ? (
          <span className="text-12 text-[var(--theme-text-tertiary)]">
            {t("chat.historyLoadingOlder", "正在加载更早的消息…")}
          </span>
        ) : (
          <button
            type="button"
            onClick={() => void onLoadOlderHistory?.()}
            className="rounded-full border border-[var(--theme-border)] px-4 py-1.5 text-12 text-[var(--theme-text-secondary)] transition-colors hover:bg-[var(--glass-bg-subtle)]"
          >
            {t("chat.historyLoadOlder", "加载更早的消息")}
          </button>
        )}
      </div>
    );
  }, [hasMoreHistoryTraces, isLoadingOlderHistory, onLoadOlderHistory, t]);

  const virtuosoComponents = useMemo(
    () => ({
      Scroller: virtuosoScrollerComponent,
      Header: virtuosoHeaderComponent,
      Footer: virtuosoFooterComponent,
    }),
    [
      virtuosoScrollerComponent,
      virtuosoHeaderComponent,
      virtuosoFooterComponent,
    ],
  );

  // Pending steer items belong to the composer queue, not the conversation
  // timeline. Delivered steer events are written into `messages` by SSE.
  const renderItems = messages;

  const virtuosoItemContent = useCallback(
    (index: number, message: (typeof messages)[number]) => (
      <ChatMessage
        message={message}
        sessionId={sessionId ?? undefined}
        runId={currentRunId ?? undefined}
        isLastMessage={
          toDataIndex(index, firstItemIndexRef.current) ===
          renderItems.length - 1
        }
        activePreview={activePreview}
        latestAutoPreview={latestAutoPreview}
        onOpenPreview={handleOpenPreview}
        onForkMessage={handleForkMessage}
        onRecommendQuestionClick={handleRecommendQuestionClick}
        onRetryCancelledMessage={handleRetryCancelledMessage}
        activeGoal={
          getGoalForMessage(goalsByRunId, message) ?? visibleActiveGoal
        }
        isFirst={toDataIndex(index, firstItemIndexRef.current) === 0}
      />
    ),
    [
      sessionId,
      currentRunId,
      renderItems.length,
      activePreview,
      latestAutoPreview,
      handleOpenPreview,
      handleForkMessage,
      handleRecommendQuestionClick,
      handleRetryCancelledMessage,
      visibleActiveGoal,
      goalsByRunId,
    ],
  );

  useEffect(() => {
    setSteerCancelHandler(
      (content, messageId) => onCancelSteer?.(content, messageId),
    );
    return () => setSteerCancelHandler(null);
  }, [onCancelSteer]);

  // onSend 身份稳定（经 ref 读最新 onSendMessage），配合 memo(ChatInput)
  // 逐字段比较，流式期间输入框不再反复重渲
  const handleStableSend = useCallback(
    (
      content: string,
      _options?: Record<string, boolean | string | number>,
      sendAttachments?: MessageAttachment[],
      runOptions?: { enabledSkills?: string[] },
      submissionCallbacks?: Parameters<ChatViewProps["onSendMessage"]>[3],
    ) =>
      onSendMessageRef.current(
        content,
        sendAttachments,
        runOptions,
        submissionCallbacks,
      ),
    [],
  );

  // Shared ChatInput props to avoid duplication
  const chatInputProps = {
    draftKey,
    sessionId,
    focusRequest: composerFocusRequest,
    onSend: handleStableSend,
    onStop: onStopGeneration,
    onSupplement: onSupplementFollowUpMessage,
    onQueueFollowUp: onQueueFollowUpMessage,
    steerMessages,
    queueControl,
    onCancelSteer,
    isLoading: sessionRunning,
    workspaceLocked,
    workspaceSaving,
    workspaceUnconfirmed,
    onRetryWorkspaceRead,
    sendBlocked:
      approvals.length > 0 ||
      hasPendingAskHumanParts ||
      workspaceSaving ||
      workspaceUnconfirmed,
    canSend:
      canSendMessage &&
      (!assistant ||
        assistant.context_kind === "task" ||
        assistant.status === "active"),
    configurationLocked: Boolean(assistant),
    tools,
    onToggleTool,
    onToggleCategory,
    onToggleAll,
    toolsLoading,
    enabledToolsCount,
    totalToolsCount,
    skills,
    onToggleSkill,
    onToggleSkillCategory,
    onToggleAllSkills,
    skillsLoading,
    pendingSkillNames,
    skillsMutating,
    enabledSkillsCount,
    totalSkillsCount,
    enableSkills,
    personaPresets,
    personaPresetsTotal,
    personaPresetsPage,
    onPersonaPresetsPageChange,
    onPersonaPresetsSearchChange,
    onPersonaPresetsTagChange,
    selectedPersonaPresetId,
    selectedPersonaName,
    personaSkillsControlled,
    personaPresetsLoading,
    personaPresetsError,
    onRetryPersonaPresets,
    personaPresetsMutating,
    onUsePersonaPreset,
    onTogglePersonaPreference,
    onCopyPersonaPreset,
    onSavePersonaPreset,
    onClearPersonaPreset,
    canManagePersonaPresets,
    agentOptions,
    agentOptionValues,
    onToggleAgentOption,
    modelSupportsThinking,
    agents,
    agentsLoading,
    agentsError,
    onRetryAgents,
    currentAgent,
    onSelectAgent,
    selectedTeamId,
    onSelectTeam,
    onOpenTeamBuilder,
    attachments,
    onAttachmentsChange,
    autoModeEnabled,
    goalModeEnabled,
    onToggleAutoMode,
    onToggleGoalMode,
  };

  const mediaWorkspace = useMemo(
    () => ({
      sessionId,
      cloud:
        (agentOptionValues.sandbox ?? agentOptions.sandbox?.default) ===
        "cloud",
      machineId: String(agentOptionValues.sandbox_machine_id ?? ""),
      selection: parseWorkspaceSelection(agentOptionValues.sandbox_workspace),
    }),
    [
      sessionId,
      agentOptionValues.sandbox,
      agentOptionValues.sandbox_machine_id,
      agentOptionValues.sandbox_workspace,
      agentOptions.sandbox?.default,
    ],
  );

  const content = (
    <WorkspaceMediaContext.Provider value={mediaWorkspace}>
      <SessionImageGalleryProvider messages={messages}>
        <div className="chat-view-content-region flex min-h-0 flex-1 flex-col overflow-hidden">
          {sessionId && (
            <AssistantConversationBar
              key={sessionId}
              sessionId={sessionId}
              onResolved={onAssistantResolved}
            />
          )}
          <main
            ref={messagesContainerRef}
            className="relative flex-1 min-h-0 overflow-hidden"
          >
            {/* Frosted glass fade mask — visual transition between messages and input */}
            <div
              className="pointer-events-none absolute bottom-0 left-0 right-0 z-10"
              style={{
                height: "1.5rem",
                background:
                  "linear-gradient(to bottom, transparent, var(--theme-bg))",
              }}
            />
            {showWelcome ? (
              !hasPendingApproval &&
              (isLoading ? (
                <ChatSkeleton count={8} />
              ) : assistant ? (
                <AssistantWelcome
                  assistant={assistant}
                  chatInputProps={chatInputProps}
                />
              ) : (
                <WelcomePage
                  greeting={greeting}
                  subtitle={t(
                    "chat.welcomeSubtitle",
                    "How can I help you today?",
                  )}
                  refreshLabel={t("chat.welcomeRefresh", "Refresh")}
                  personasLabel={t("personaPresets.title", "Personas")}
                  starterPromptsLabel={t(
                    "personaPresets.starterPrompts",
                    "Start a conversation",
                  )}
                  changePersonaLabel={t(
                    "personaPresets.change",
                    "Change persona",
                  )}
                  personaPresets={personaPresets}
                  personaPresetsLoaded={personaPresetsLoaded}
                  hasMorePersonaPresets={hasMorePersonaPresets}
                  isLoadingMorePersonaPresets={isLoadingMorePersonaPresets}
                  onLoadMorePersonaPresets={onLoadMorePersonaPresets}
                  selectedPersonaPresetId={selectedPersonaPresetId}
                  selectedPersonaSnapshot={selectedPersonaSnapshot}
                  personaPresetsLoading={personaPresetsLoading}
                  personaPresetsError={personaPresetsError}
                  onRetryPersonaPresets={onRetryPersonaPresets}
                  personaPresetsMutating={personaPresetsMutating}
                  currentAgent={currentAgent}
                  selectedTeamId={selectedTeamId}
                  canSendMessage={canSendMessage}
                  chatInputProps={chatInputProps}
                  activeGoal={composerGoal}
                  persistentGoal={persistentGoal}
                  onUpdatePersistentGoal={onUpdatePersistentGoal}
                  persistentGoalBusy={persistentGoalBusy}
                  onControlPersistentGoal={onControlPersistentGoal}
                  onClearActiveGoal={onClearActiveGoal}
                  onUsePersonaPreset={onUsePersonaPreset}
                  onClearPersonaPreset={onClearPersonaPreset}
                  onSelectTeam={onSelectTeam}
                />
              ))
            ) : messages.length > 0 ? (
              <Virtuoso
                key={messageListSessionKey}
                ref={virtuosoRef}
                className="dark:divide-stone-800 overflow-x-hidden"
                style={undefined}
                data={renderItems}
                computeItemKey={(_, message) => message.id}
                firstItemIndex={firstItemIndex}
                initialTopMostItemIndex={
                  externalNavigationToken
                    ? undefined
                    : { index: "LAST", align: "end" }
                }
                startReached={handleVirtuosoStartReached}
                atBottomStateChange={handleVirtuosoAtBottomChange}
                atBottomThreshold={getAtBottomThresholdPx(isMobileViewport)}
                followOutput={handleVirtuosoFollowOutput}
                rangeChanged={handleVisibleRangeChange}
                components={virtuosoComponents}
                itemContent={virtuosoItemContent}
              />
            ) : null}
            {showTimelineRail && (
              <MessageTimelineRail
                items={outlineItems}
                onNavigate={handleTimelineNavigate}
              />
            )}
          </main>

          <LazyRevealPreviewHost
            preview={activePreview}
            automatic={activePreviewAutomatic}
            onClose={() => handleClosePreview(true)}
            onUserInteraction={handlePreviewInteraction}
          />
          <AttachmentPreviewHost />
          <PersistentToolPanelHost />

          {/* Pending confirmations replace every composer, including empty/history-loading views. */}
          {(!showWelcome || hasPendingApproval) && (
            <div className="relative">
              <SessionTodoDock
                running={sessionRunning || approvals.length > 0}
                sessionId={sessionId}
                messages={messages}
                currentRunId={currentRunId}
              />
              <div
                className={`${
                  messages.length === 0 ? "hidden" : "flex"
                } chat-scroll-actions absolute ${FLOATING_SCROLL_BUTTON_OFFSET_CLASS} right-2 z-50 flex-col gap-2 sm:right-4`}
              >
                <SessionBookmarksButton
                  sessionId={sessionId}
                  onNavigateToMessage={handleNavigateToBookmark}
                  className="group/btn flex h-9 w-9 items-center justify-center rounded-full border border-[var(--theme-border)] bg-[var(--theme-bg-card)]/90 text-theme-text-secondary transition-all duration-300 hover:-translate-y-0.5 hover:bg-[var(--glass-bg-subtle)] hover:text-theme-text active:scale-95 sm:h-10 sm:w-10"
                />
                <button
                  type="button"
                  aria-label={t("common.scrollToTop")}
                  disabled={isNearTop}
                  aria-hidden={isNearTop}
                  onClick={scrollToTop}
                  className="group/btn flex h-9 w-9 items-center justify-center rounded-full border border-[var(--theme-border)] bg-[var(--theme-bg-card)]/90 transition-all duration-300 hover:-translate-y-0.5 active:scale-95 sm:h-10 sm:w-10"
                  style={{
                    opacity: isNearTop ? 0 : 1,
                    transform: isNearTop ? "translateY(6px)" : "translateY(0)",
                    pointerEvents: isNearTop ? "none" : "auto",
                  }}
                >
                  <svg
                    xmlns="http://www.w3.org/2000/svg"
                    viewBox="0 0 20 20"
                    fill="currentColor"
                    className="w-4 h-4 sm:w-[1.125rem] sm:h-[1.125rem] text-[var(--theme-text-tertiary)] group-hover/btn:text-[var(--theme-text-secondary)] transition-colors duration-200"
                  >
                    <path
                      fillRule="evenodd"
                      d="M10 17a.75.75 0 01-.75-.75V5.612l-3.96 4.158a.75.75 0 11-1.08-1.04l5.25-5.5a.75.75 0 011.08 0l5.25 5.5a.75.75 0 11-1.08 1.04l-3.96-4.158V16.25A.75.75 0 0110 17z"
                      clipRule="evenodd"
                    />
                  </svg>
                </button>
                <button
                  type="button"
                  aria-label={t("common.scrollToBottom")}
                  disabled={isNearBottom}
                  aria-hidden={isNearBottom}
                  onClick={scrollToBottom}
                  className={`group/btn flex h-9 w-9 items-center justify-center rounded-full border border-[var(--theme-border)] bg-[var(--theme-bg-card)]/90 transition-all duration-300 hover:-translate-y-0.5 active:scale-95 sm:h-10 sm:w-10 ${
                    hasVisibleStreamingMessage ? "scroll-btn-glow" : ""
                  }`}
                  style={{
                    opacity: isNearBottom ? 0 : 1,
                    transform: isNearBottom
                      ? "translateY(6px)"
                      : "translateY(0)",
                    pointerEvents: isNearBottom ? "none" : "auto",
                  }}
                >
                  <svg
                    xmlns="http://www.w3.org/2000/svg"
                    viewBox="0 0 20 20"
                    fill="currentColor"
                    className="w-4 h-4 sm:w-[1.125rem] sm:h-[1.125rem] text-[var(--theme-text-tertiary)] group-hover/btn:text-[var(--theme-text-secondary)] transition-colors duration-200"
                  >
                    <path
                      fillRule="evenodd"
                      d="M10 3a.75.75 0 01.75.75v10.638l3.96-4.158a.75.75 0 111.08 1.04l-5.25 5.5a.75.75 0 01-1.08 0l-5.25-5.5a.75.75 0 111.08-1.04l3.96 4.158V3.75A.75.75 0 0110 3z"
                      clipRule="evenodd"
                    />
                  </svg>
                </button>
              </div>
              {hasPendingApproval ? (
                <div className="approval-panel-scroll-region flex min-h-0 w-full shrink-0 flex-col overflow-hidden">
                  <ApprovalPanel
                    approvals={approvals}
                    onRespond={onRespondApproval}
                    isLoading={approvalLoading}
                  />
                </div>
              ) : (
                <ChatInput
                  key={draftKey ?? sessionId}
                  {...chatInputProps}
                  activeGoal={composerGoal}
                  persistentGoal={persistentGoal}
                  onUpdatePersistentGoal={onUpdatePersistentGoal}
                  persistentGoalBusy={persistentGoalBusy}
                  onControlPersistentGoal={onControlPersistentGoal}
                  onClearActiveGoal={onClearActiveGoal}
                  goalClearLabel={t("chat.goal.clear", "Clear goal")}
                  showHelpMenu
                  helpMenuClassName="hidden sm:block"
                />
              )}
            </div>
          )}
        </div>
      </SessionImageGalleryProvider>
    </WorkspaceMediaContext.Provider>
  );
  return (
    <FeedbackProvider key={messageListSessionKey}>{content}</FeedbackProvider>
  );
}
