import { useAssistantGroupMembers } from "../../assistants/AssistantGroupContext";
import { InteractiveIcon } from "../../common/InteractiveIcon";
import { LoadingSpinner } from "../../common/LoadingSpinner";
import { clsx } from "clsx";
import { useEffect, useRef, useState, memo, type ReactNode } from "react";
import { createPortal } from "react-dom";
import {
  ChevronDown,
  GitBranch,
  Info,
  RotateCcw,
  Target,
  WifiOff,
} from "lucide-react";
import { useStickyDropdownPosition } from "../../../hooks/useStickyDropdownPosition";
import type {
  Message,
  MessagePart,
  ToolCall,
  ToolResult,
  TokenUsagePart,
} from "../../../types";
import { useTranslation } from "react-i18next";
import { GoalSummary } from "./GoalSummary";
import { MarkdownContent } from "./MarkdownContent";
import { ToolCallItem } from "./ToolCallItem";
import { UserMessageBubble } from "./UserMessageBubble";
import { ScheduledRunBubble } from "./ScheduledRunBubble";
import { BookmarkButton } from "./BookmarkButton";
import { buildBookmarkLabel } from "../../../utils/bookmarks";
import { MessagePartRenderer } from "./MessagePartRenderer";
import {
  isRevealFileImagePart,
  type RevealFileImageInfo,
} from "./revealFileImageUtils";
import { MessageImageGallery } from "./MessageImageGallery";
import { Tooltip } from "../../common/Tooltip";
import { RevealArtifactsSummary } from "./RevealArtifactsSummary";
import { RunStepsCollapse } from "./RunStepsCollapse";
import { ToolCallGroup } from "./ToolCallGroup";
import {
  countRunSteps,
  groupConsecutiveTools,
  buildToolGroupSummary,
  getRunElapsedMs,
  getRunStartedAtMs,
  splitRunTailGroups,
} from "./runStepsCollapseUtils";
import { FeedbackButtons } from "./FeedbackButtons";
import { isInterruptedRunMessage } from "./interruptedRun";
import { AssistantAvatar } from "./AssistantAvatar";
import { ShareButton } from "./ShareButton";
import { useSettingsContext } from "../../../contexts/SettingsContext";
import { useAuth } from "../../../hooks/useAuth";
import { ModelIconImg } from "../../agent/modelIcon.tsx";
import { resolveAssistantIdentityDisplay } from "../../agent/agentCatalog";
import { useAgentDisplayCatalog } from "../../agent/agentDisplayCatalog";
import { shouldCloseTokenDetailsPopover } from "./tokenDetailsPopoverGuards";
import {
  resolveTokenUsageModelList,
  type TokenUsageModelDetails,
} from "./tokenUsageModel";
import {
  buildCostDetailRows,
  formatCostDetailRow,
  formatUsageTokenCount,
  formatTokenUsageCost,
  tokenUsageEstimatedCost,
} from "./tokenCostDisplay";
import { cacheHitRateFromTokens } from "../todayUsageSnapshot";
import { useFxRates } from "../../../hooks/useFxRates";
import {
  historicalEstimateHint,
  type FxRatesDoc,
} from "../../../utils/currency";
import {
  shouldAllowAutoPreviewForPart,
  type AutoPreviewTarget,
} from "./autoPreviewEligibility";
import type { RevealPreviewRequest } from "./items/revealPreviewData";
import type { RevealPreviewOpenSource } from "./items/revealPreviewState";
import type { ActiveGoalSpec } from "../../../hooks/useAgent/types";
import { createMessageAnchorId } from "../../layout/AppContent/messageOutline";
import { formatDateTime, formatDateTimeShort } from "../../../utils/datetime";
import { CopyButton } from "../../common/CopyButton";
import { Button } from "../../common/ui/Button";
import { shouldShowGoalDetailsForMessage } from "../goalVisibility";
import { areChatMessagePropsEqual } from "./messageMemo";
import { hasPendingAskHuman } from "../../../hooks/useAgent/messageParts";

interface ChatMessageProps {
  message: Message;
  sessionId?: string;
  runId?: string;
  isLastMessage?: boolean;
  onStop?: () => void;
  personaAvatar?: string | null;
  personaName?: string | null;
  personaSeed?: string | null;
  activePreview?: RevealPreviewRequest | null;
  latestAutoPreview?: AutoPreviewTarget | null;
  onOpenPreview?: (
    preview: RevealPreviewRequest,
    source?: RevealPreviewOpenSource,
  ) => boolean;
  onForkMessage?: (messageId: string) => void | Promise<void>;
  onRecommendQuestionClick?: (question: string) => void;
  onRetryCancelledMessage?: (messageId: string) => void | Promise<void>;
  showFeedbackAndShareActions?: boolean;
  activeGoal?: ActiveGoalSpec | null;
  isFirst?: boolean;
}

// Token usage statistics button component - ChatGPT style
export function TokenDetailsButton({
  tokenUsage,
  duration,
  timestamp,
  modelDetails,
  modelList,
  fxRates,
  language,
}: {
  tokenUsage?: TokenUsagePart;
  duration?: number;
  timestamp?: Date;
  modelDetails?: TokenUsageModelDetails | null;
  modelList?: TokenUsageModelDetails[];
  fxRates?: FxRatesDoc | null;
  language?: string;
}) {
  const { t } = useTranslation();
  const [showDetails, setShowDetails] = useState(false);
  const [costExpanded, setCostExpanded] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const popupRef = useRef<HTMLDivElement>(null);
  const resolvedModels =
    modelList && modelList.length > 0
      ? modelList
      : modelDetails
        ? [modelDetails]
        : [];
  // 正缓存率仅使用服务端认证的 inclusive input。
  const cacheRate = tokenUsage
    ? cacheHitRateFromTokens(
        tokenUsage.input_tokens,
        tokenUsage.cache_read_tokens,
        tokenUsage.cache_creation_tokens,
        tokenUsage.unknown_usage_fields,
        tokenUsage.input_includes_cache,
      )
    : null;
  const costRows = buildCostDetailRows(tokenUsage);
  const costAmount = formatTokenUsageCost(tokenUsage, {
    language,
    rates: fxRates,
  });
  const estimateHint = historicalEstimateHint(
    {
      language,
      rates: fxRates,
      estimatedCostUsd: tokenUsageEstimatedCost(tokenUsage),
    },
    t("usage.historicalEstimate"),
  );
  const costRowLabels: Record<string, string> = {
    input: t("chat.message.tokenInput"),
    output: t("chat.message.tokenOutput"),
    cache_read: t("chat.message.tokenCacheRead"),
    cache_write: t("chat.message.tokenCacheCreation"),
  };

  const popupStyle = useStickyDropdownPosition(
    buttonRef,
    showDetails,
    (rect) => {
      const popupHeight = popupRef.current?.offsetHeight ?? 300;
      const maxPopupWidth = Math.max(0, window.innerWidth - 16);
      const popupWidth = Math.min(
        popupRef.current?.offsetWidth ?? 280,
        maxPopupWidth,
      );
      const spaceAbove = rect.top;
      const spaceBelow = window.innerHeight - rect.bottom;
      const flipBelow = spaceAbove < popupHeight + 8 && spaceBelow > spaceAbove;
      const desiredTop = flipBelow
        ? rect.bottom + 8
        : rect.top - 8 - popupHeight;
      // 钳制在视口内：上方空间不足时绝不溢出顶部，下方同理
      const top = Math.max(
        8,
        Math.min(desiredTop, window.innerHeight - popupHeight - 8),
      );
      const left = Math.max(
        8,
        Math.min(rect.left, window.innerWidth - popupWidth - 8),
      );

      return {
        position: "fixed",
        left,
        top,
      };
    },
    `${costExpanded}:${resolvedModels.length}`,
  );

  // Close details when clicking outside
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (
        shouldCloseTokenDetailsPopover(
          event.target as Node | null,
          buttonRef.current,
          popupRef.current,
        )
      ) {
        setShowDetails(false);
      }
    };
    if (showDetails) {
      document.addEventListener("mousedown", handleClickOutside);
    }
    return () => {
      document.removeEventListener("mousedown", handleClickOutside);
    };
  }, [showDetails]);

  return (
    <div className="relative">
      <Tooltip content={t("chat.message.tokenUsage")}>
        <button
          ref={buttonRef}
          onClick={() => setShowDetails(!showDetails)}
          aria-label={t("chat.message.tokenUsage")}
          className={clsx(
            "p-1.5 rounded-md transition-colors",
            "hover:bg-theme-bg-hover dark:hover:bg-theme-bg-hover",
            "text-stone-400 dark:text-stone-500 hover:text-stone-600 dark:hover:text-stone-300",
          )}
        >
          <InteractiveIcon>
            <Info size={16} />
          </InteractiveIcon>
        </button>
      </Tooltip>
      {/* ChatGPT style details popup */}
      {showDetails &&
        createPortal(
          <div
            ref={popupRef}
            style={popupStyle}
            className={clsx(
              "z-[300] min-w-[150px] max-w-[min(22rem,calc(100vw-1rem))] max-h-[calc(100vh-1rem)] overflow-y-auto w-auto p-3 rounded-lg shadow-lg",
              "bg-theme-bg-card",
              "border border-theme-border",
            )}
          >
            <div className="text-12 space-y-1.5">
              {tokenUsage && (
                <>
                  <div className="flex justify-between gap-4 whitespace-nowrap text-sky-600 dark:text-sky-400">
                    <span className="text-theme-text-secondary">
                      {t("chat.message.tokenInput")}
                    </span>
                    <span className="font-medium">
                      {formatUsageTokenCount(tokenUsage, "input_tokens")} tokens
                    </span>
                  </div>
                  <div className="flex justify-between gap-4 whitespace-nowrap text-violet-600 dark:text-violet-400">
                    <span className="text-theme-text-secondary">
                      {t("chat.message.tokenOutput")}
                    </span>
                    <span className="font-medium">
                      {formatUsageTokenCount(tokenUsage, "output_tokens")}{" "}
                      tokens
                    </span>
                  </div>
                  {(tokenUsage.cache_creation_tokens ?? 0) > 0 && (
                    <div className="flex justify-between gap-4 whitespace-nowrap text-emerald-600 dark:text-emerald-400">
                      <span className="text-theme-text-secondary">
                        {t("chat.message.tokenCacheCreation")}
                      </span>
                      <span className="font-medium">
                        {formatUsageTokenCount(
                          tokenUsage,
                          "cache_creation_tokens",
                        )}{" "}
                        tokens
                      </span>
                    </div>
                  )}
                  {
                    <div className="flex justify-between gap-4 whitespace-nowrap text-fuchsia-600 dark:text-fuchsia-400">
                      <span className="text-theme-text-secondary">
                        {t("chat.message.tokenCacheRate")}
                      </span>
                      <span className="font-medium">
                        {cacheRate === null
                          ? "—"
                          : `${(cacheRate * 100).toFixed(1)}%`}
                      </span>
                    </div>
                  }
                  {cacheRate === null && (
                    <p className="max-w-64 whitespace-normal text-11 text-theme-text-muted">
                      {t("usage.cacheRateUnknown")}
                    </p>
                  )}
                  {(tokenUsage.cache_read_tokens ?? 0) > 0 && (
                    <div className="flex justify-between gap-4 whitespace-nowrap text-pink-600 dark:text-pink-400">
                      <span className="text-theme-text-secondary">
                        {t("chat.message.tokenCacheRead")}
                      </span>
                      <span className="font-medium">
                        {formatUsageTokenCount(tokenUsage, "cache_read_tokens")}{" "}
                        tokens
                      </span>
                    </div>
                  )}
                  <div className="flex justify-between gap-4 whitespace-nowrap border-t border-theme-border pt-1.5 mt-1.5 text-amber-600 dark:text-amber-400">
                    <span className="text-theme-text-secondary">
                      {t("chat.message.tokenTotal")}
                    </span>
                    <span className="font-medium">
                      {formatUsageTokenCount(tokenUsage, "total_tokens")} tokens
                    </span>
                  </div>
                  {tokenUsage && (
                    <div className="border-t border-theme-border pt-1.5 mt-1.5 space-y-1.5">
                      <div className="flex items-center justify-between gap-4 whitespace-nowrap text-amber-600 dark:text-amber-400">
                        <Tooltip content={t("chat.message.costDetail")}>
                          <button
                            type="button"
                            onClick={() => setCostExpanded(!costExpanded)}
                            aria-expanded={costExpanded}
                            aria-label={t("chat.message.costDetail")}
                            className="flex items-center gap-0.5 transition-colors hover:text-amber-700 dark:hover:text-amber-300"
                          >
                            <span>{t("chat.message.costTotal")}</span>
                            <InteractiveIcon>
                              <ChevronDown
                                size={12}
                                className={clsx(
                                  "opacity-50 transition-transform",
                                  costExpanded && "rotate-180",
                                )}
                              />
                            </InteractiveIcon>
                          </button>
                        </Tooltip>
                        <span className="font-medium tabular-nums">
                          {costAmount}
                        </span>
                      </div>
                      {estimateHint && (
                        <p className="max-w-64 whitespace-normal text-11 text-theme-text-muted">
                          {estimateHint}
                        </p>
                      )}
                      {costAmount.endsWith("+") && (
                        <p className="max-w-64 whitespace-normal text-11 text-theme-text-muted">
                          {t("usage.partialCostHint")}
                        </p>
                      )}
                      {costExpanded &&
                        costRows.map((row) => {
                          const { cost, rate } = formatCostDetailRow(row, {
                            language,
                            rates: fxRates ?? null,
                          });
                          return (
                            <div
                              key={row.key}
                              className="flex justify-between gap-4 whitespace-nowrap"
                            >
                              <span className="text-theme-text-secondary">
                                {costRowLabels[row.key]}
                              </span>
                              <span className="text-theme-text font-medium tabular-nums">
                                {cost}
                                {rate !== null && (
                                  <span className="ml-1 text-theme-text-tertiary font-normal">
                                    @ {rate}
                                  </span>
                                )}
                              </span>
                            </div>
                          );
                        })}
                    </div>
                  )}
                </>
              )}
              {duration && (
                <div className="flex justify-between gap-4 whitespace-nowrap border-t border-theme-border pt-1.5 mt-1.5">
                  <span className="text-theme-text-secondary">
                    {t("chat.message.duration")}
                  </span>
                  <span className="text-theme-text font-medium">
                    {(duration / 1000).toFixed(2)}s
                  </span>
                </div>
              )}
              {resolvedModels.length === 1 && (
                <div className="flex items-start justify-between gap-4 border-t border-theme-border pt-1.5 mt-1.5">
                  <span className="shrink-0 whitespace-nowrap text-theme-text-secondary">
                    {t("chat.message.model")}
                  </span>
                  <span className="min-w-0 flex items-start justify-end gap-1.5 text-right text-theme-text font-medium whitespace-normal">
                    <span className="shrink-0">
                      <ModelIconImg
                        model={resolvedModels[0].value}
                        provider={resolvedModels[0].provider}
                        icon={resolvedModels[0].icon}
                        size={16}
                      />
                    </span>
                    <span className="min-w-0 leading-4 [overflow-wrap:anywhere]">
                      {resolvedModels[0].name}
                    </span>
                  </span>
                </div>
              )}
              {resolvedModels.length > 1 && (
                <div className="border-t border-theme-border pt-1.5 mt-1.5 space-y-1">
                  <div className="text-theme-text-secondary">
                    {t("chat.message.model")}
                  </div>
                  <ul className="space-y-1">
                    {resolvedModels.map((item) => (
                      <li
                        key={`${item.provider ?? ""}:${item.value}:${item.name}`}
                        className="flex min-w-0 items-start gap-1.5 text-theme-text font-medium whitespace-normal"
                      >
                        <span className="shrink-0">
                          <ModelIconImg
                            model={item.value}
                            provider={item.provider}
                            icon={item.icon}
                            size={16}
                          />
                        </span>
                        <span className="min-w-0 flex-1 leading-4 [overflow-wrap:anywhere]">
                          {item.name}
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {timestamp && (
                <div className="flex justify-between gap-4 whitespace-nowrap border-t border-theme-border pt-1.5 mt-1.5">
                  <span className="text-theme-text-secondary">
                    {t("chat.message.startTime")}
                  </span>
                  <span className="text-theme-text font-medium tabular-nums">
                    {formatDateTime(timestamp)}
                  </span>
                </div>
              )}
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}

function GoalDetailsButton({ goal }: { goal: ActiveGoalSpec }) {
  const { t } = useTranslation();
  const [showDetails, setShowDetails] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const popupRef = useRef<HTMLDivElement>(null);

  const popupStyle = useStickyDropdownPosition(
    buttonRef,
    showDetails,
    (rect) => {
      const popupHeight = popupRef.current?.offsetHeight ?? 200;
      const popupWidth = 256;
      const spaceAbove = rect.top;
      const spaceBelow = window.innerHeight - rect.bottom;
      const flipBelow = spaceAbove < popupHeight + 8 && spaceBelow > spaceAbove;
      const rightAlign = window.innerWidth - rect.right;
      return {
        position: "fixed",
        top: flipBelow ? rect.bottom + 8 : rect.top - 16,
        right: Math.min(rightAlign, window.innerWidth - popupWidth - 8),
        transform: flipBelow ? "translateY(0)" : "translateY(-100%)",
      };
    },
  );

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (
        shouldCloseTokenDetailsPopover(
          event.target as Node | null,
          buttonRef.current,
          popupRef.current,
        )
      ) {
        setShowDetails(false);
      }
    };
    if (showDetails) {
      document.addEventListener("mousedown", handleClickOutside);
    }
    return () => {
      document.removeEventListener("mousedown", handleClickOutside);
    };
  }, [showDetails]);

  const startedAt = goal.started_at
    ? new Date(goal.started_at).getTime()
    : null;
  const endedAt = goal.ended_at ? new Date(goal.ended_at).getTime() : null;

  // Tick every second so the running duration auto-increments.
  const [, setTick] = useState(0);
  useEffect(() => {
    if (goal.ended_at || !showDetails) return;
    const id = setInterval(() => setTick((n) => n + 1), 1000);
    return () => clearInterval(id);
  }, [goal.ended_at, showDetails]);

  const effectiveEndedAt = endedAt ?? Date.now();
  const durationText = startedAt
    ? (() => {
        const totalSeconds = Math.max(
          0,
          Math.floor((effectiveEndedAt - startedAt) / 1000),
        );
        const minutes = Math.floor(totalSeconds / 60);
        const seconds = totalSeconds % 60;
        return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(
          2,
          "0",
        )}`;
      })()
    : null;

  const statusLabel = goal.ended_at
    ? t(goal._persistent_id ? "chat.goal.turnEnded" : "chat.goal.completed")
    : t("chat.goal.runningStatus");

  return (
    <div className="relative">
      <Tooltip content={t("chat.goal.active")}>
        <button
          ref={buttonRef}
          onClick={() => setShowDetails(!showDetails)}
          aria-label={t("chat.goal.active")}
          className={clsx(
            "p-1.5 rounded-md transition-colors",
            "hover:bg-theme-bg-hover dark:hover:bg-theme-bg-hover",
            "text-stone-400 dark:text-stone-500 hover:text-stone-600 dark:hover:text-stone-300",
          )}
        >
          <InteractiveIcon>
            <Target size={16} />
          </InteractiveIcon>
        </button>
      </Tooltip>
      {showDetails &&
        Object.keys(popupStyle).length > 0 &&
        createPortal(
          <div
            ref={popupRef}
            style={popupStyle}
            className={clsx(
              "z-[300] w-64 p-3 rounded-lg shadow-lg",
              "bg-theme-bg-card",
              "border border-theme-border",
            )}
          >
            <GoalSummary objective={goal.objective} statusLabel={statusLabel} />
            {durationText && (
              <div className="flex justify-between gap-4 border-t border-theme-border pt-1.5 mt-2">
                <span className="text-12 text-theme-text-secondary">
                  {t("chat.goal.duration")}
                </span>
                <span className="text-12 text-theme-text font-medium tabular-nums">
                  {durationText}
                </span>
              </div>
            )}
            {startedAt && (
              <div className="flex justify-between gap-4 pt-1">
                <span className="text-12 text-theme-text-secondary">
                  {t("chat.goal.startedAt")}
                </span>
                <span className="text-12 text-theme-text font-medium tabular-nums">
                  {formatDateTimeShort(new Date(goal.started_at!))}
                </span>
              </div>
            )}
          </div>,
          document.body,
        )}
    </div>
  );
}

/** Groups consecutive image reveal_file parts for gallery rendering. */
function groupPartsForGallery(parts: MessagePart[]): Array<
  | {
      type: "gallery";
      images: RevealFileImageInfo[];
      startPartIndex: number;
    }
  | { type: "single"; part: MessagePart; partIndex: number }
> {
  const groups: Array<
    | {
        type: "gallery";
        images: RevealFileImageInfo[];
        startPartIndex: number;
      }
    | { type: "single"; part: MessagePart; partIndex: number }
  > = [];
  let imageBuffer: RevealFileImageInfo[] | null = null;
  let bufferStartIndex = 0;

  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];

    // Check if this part is an image reveal_file
    if (part.type === "tool") {
      const imageInfo = isRevealFileImagePart(part);
      if (imageInfo) {
        if (!imageBuffer) {
          imageBuffer = [];
          bufferStartIndex = i;
        }
        imageBuffer.push(imageInfo);
        continue;
      }
    }

    // Non-image part: flush buffer if any
    if (imageBuffer) {
      groups.push({
        type: "gallery",
        images: imageBuffer,
        startPartIndex: bufferStartIndex,
      });
      imageBuffer = null;
    }

    if (part.type !== "recommend_questions") {
      groups.push({ type: "single", part, partIndex: i });
    }
  }

  // Flush remaining buffer
  if (imageBuffer) {
    groups.push({
      type: "gallery",
      images: imageBuffer,
      startPartIndex: bufferStartIndex,
    });
  }

  return groups;
}

export const ChatMessage = memo(function ChatMessage({
  message,
  sessionId,
  runId,
  isLastMessage,
  personaAvatar,
  personaName,
  personaSeed,
  activePreview,
  latestAutoPreview,
  onOpenPreview,
  onForkMessage,
  onRecommendQuestionClick,
  onRetryCancelledMessage,
  showFeedbackAndShareActions = true,
  activeGoal,
  isFirst,
}: ChatMessageProps) {
  const { t, i18n } = useTranslation();
  const inGroup = useAssistantGroupMembers() !== null;
  const { availableModels } = useSettingsContext();
  const { isAuthenticated } = useAuth();
  const fxRates = useFxRates();
  const displayAgents = useAgentDisplayCatalog();
  const isUser = message.role === "user";
  const isStreaming = message.isStreaming && !message.content;
  const [isForking, setIsForking] = useState(false);
  const modelList = resolveTokenUsageModelList({
    modelId: message.tokenUsage?.model_id,
    model: message.tokenUsage?.model,
    actualModels: message.tokenUsage?.actual_models,
    availableModels,
  });
  // 普通 agent 的名称/头像跟随当前目录解析，历史消息不再被 run 提交时的
  // 快照旧名锁死；persona/团队身份仍用快照
  const identityDisplay = resolveAssistantIdentityDisplay(
    message.assistantIdentity,
    displayAgents,
    i18n.language,
    t,
  );

  // If there are parts, render in order; otherwise fall back to old rendering method
  const hasParts = message.parts && message.parts.length > 0;
  const isWaitingForHuman =
    message.metadata?.scheduledProgressStatus === "waiting_human" ||
    hasPendingAskHuman(message.parts ?? []);
  // User message: bubble style, right aligned
  if (isUser) {
    return (
      <div
        id={createMessageAnchorId(message.id)}
        data-outline-anchor="true"
        data-outline-id={createMessageAnchorId(message.id)}
        className={clsx(
          "scroll-mt-6 space-y-3 sm:space-y-4",
          isFirst ? "pt-4" : "chat-message-spacing",
        )}
      >
        <UserMessageBubble
          content={message.content}
          attachments={message.attachments}
          isLastMessage={isLastMessage}
          enabledSkills={message.enabledSkills}
          runModes={message.runModes}
          queued={message.metadata?.queued === true}
          deferred={message.metadata?.deferred === true}
          failed={message.metadata?.steerStatus === "failed"}
          messageId={message.id}
          extraActions={
            isAuthenticated && sessionId && !message.isStreaming ? (
              <BookmarkButton
                sessionId={sessionId}
                messageId={message.id}
                runId={message.runId || runId}
                label={buildBookmarkLabel(message.content || "")}
              />
            ) : undefined
          }
        />
      </div>
    );
  }

  // Get assistant message's plain text content for copying
  const getAssistantTextContent = (): string => {
    if (hasParts && message.parts) {
      // Extract all text content from parts
      const text = message.parts
        .filter(
          (part): part is Extract<MessagePart, { type: "text" }> =>
            part.type === "text",
        )
        .map((part) => part.content)
        .join("\n");
      if (text.trim()) return text;
    }
    return message.content || "";
  };

  // 过程折叠区：流式与完成后，除最后的 output_text（及其后的收尾部分）外，
  // 中间过程统一收进「已工作 X 分 X 秒 ›」折叠区（流式默认展开、完成自动收起）
  const runPartGroups = hasParts ? groupPartsForGallery(message.parts!) : [];
  const { head: runHeadGroups, tail: runTailGroups } = splitRunTailGroups(
    runPartGroups,
    { enabled: true, preserveSubagents: inGroup },
  );
  const isPersistentGoalRun = message.runId?.startsWith("goal-") === true;
  const renderPartGroups = (
    groups: Array<(typeof runPartGroups)[number]>,
    foldTools = true,
  ): ReactNode =>
    (foldTools ? groupConsecutiveTools(groups) : groups).map((group) =>
      group.type === "tools" ? (
        <ToolCallGroup
          key={`tools-${group.key}`}
          count={group.count}
          category={group.category}
          summary={buildToolGroupSummary(group.tools)}
          isPending={group.tools.some(
            (tool) =>
              tool.type === "single" &&
              tool.part.type === "tool" &&
              tool.part.isPending,
          )}
          stateKey={`${message.id}:tools:${group.key}`}
          renderExpanded={() => renderPartGroups(group.tools, false)}
        />
      ) : group.type === "gallery" ? (
        <MessageImageGallery
          key={`gallery-${group.startPartIndex}`}
          images={group.images}
          defaultExpanded={message.isStreaming}
          stateKey={`${message.id}:gallery-${group.startPartIndex}`}
        />
      ) : group.part.type === "cancelled" && isPersistentGoalRun ? null : (
        <MessagePartRenderer
          key={group.partIndex}
          part={group.part}
          isScheduledRun={message.runId?.startsWith("scheduled-")}
          messageId={
            typeof message.metadata?.partAnchorOwnerId === "string"
              ? message.metadata.partAnchorOwnerId
              : message.id
          }
          partIndex={
            group.partIndex +
            (typeof message.metadata?.partIndexOffset === "number"
              ? message.metadata.partIndexOffset
              : 0)
          }
          isStreaming={message.isStreaming}
          isLast={group.partIndex === message.parts!.length - 1}
          activePreview={activePreview}
          onOpenPreview={onOpenPreview}
          onRecommendQuestionClick={onRecommendQuestionClick}
          onRetryCancelled={
            isLastMessage &&
            group.part.type === "cancelled" &&
            onRetryCancelledMessage
              ? () => void onRetryCancelledMessage(message.id)
              : undefined
          }
          allowAutoPreview={shouldAllowAutoPreviewForPart({
            messageId: message.id,
            partIndex: group.partIndex,
            latestAutoPreview: latestAutoPreview ?? null,
          })}
        />
      ),
    );

  // Assistant message: left layout
  return (
    <div
      id={createMessageAnchorId(message.id)}
      data-outline-anchor="true"
      data-outline-id={createMessageAnchorId(message.id)}
      className={clsx(
        "group w-full scroll-mt-6",
        isLastMessage &&
          message.isStreaming &&
          "animate-[fade-in_0.3s_ease-out]",
        isFirst ? "pt-4" : "chat-message-spacing",
      )}
    >
      {typeof message.metadata?.scheduledTaskName === "string" && (
        <div className="mb-4 sm:mb-6">
          <ScheduledRunBubble
            taskName={message.metadata.scheduledTaskName}
            prompt={
              typeof message.metadata.scheduledTaskPrompt === "string"
                ? message.metadata.scheduledTaskPrompt
                : undefined
            }
            timestamp={message.timestamp.toLocaleString()}
          />
        </div>
      )}
      <div className="chat-content-column chat-message-content flex flex-col gap-3">
        {/* Content */}
        <div className="min-w-0 min-h-0">
          {/* Header: Avatar + Role label + Stop button */}
          <div className="chat-assistant-heading mb-2 flex flex-nowrap items-center gap-2">
            <AssistantAvatar
              className="size-5 sm:size-6 shrink-0 rounded-full"
              personaAvatar={
                message.assistantIdentity
                  ? identityDisplay.avatar
                  : personaAvatar
              }
              personaName={
                message.assistantIdentity ? identityDisplay.name : personaName
              }
              personaSeed={identityDisplay.seed ?? personaSeed}
            />
            <span
              className="min-w-0 truncate text-16 sm:text-18 lg:text-20 leading-normal font-semibold tracking-tight font-serif"
              style={{ color: "var(--theme-text)" }}
            >
              {identityDisplay.name ||
                personaName ||
                t("chat.message.assistant")}
            </span>
          </div>

          {message.metadata?.scheduledProgressStatus === "failed" && (
            <div className="mb-2 text-12 text-theme-text-tertiary">
              {t("scheduledTask.failed")}
            </div>
          )}

          {/* Run just started, no parts yet: working row stays, loading icon under the divider */}
          {(isStreaming || isWaitingForHuman) && !hasParts && (
            <RunStepsCollapse
              steps={0}
              durationMs={null}
              startedAtMs={getRunStartedAtMs(message)}
              stateKey={message.id}
              active={isStreaming}
              awaitingConfirmation={isWaitingForHuman}
              renderExpanded={() =>
                isWaitingForHuman ? null : (
                  <div className="flex justify-start">
                    <LoadingSpinner
                      color="text-current"
                      size={16}
                      className="text-theme-text-tertiary"
                    />
                  </div>
                )
              }
            />
          )}

          {hasParts ? (
            <div className="flex flex-col gap-3">
              {(runHeadGroups.length > 0 ||
                message.isStreaming ||
                (message.cancelled && isPersistentGoalRun) ||
                isWaitingForHuman) && (
                <RunStepsCollapse
                  steps={countRunSteps(message.parts!)}
                  durationMs={getRunElapsedMs(message)}
                  startedAtMs={getRunStartedAtMs(message)}
                  stateKey={message.id}
                  active={message.isStreaming}
                  awaitingConfirmation={isWaitingForHuman}
                  stopped={message.cancelled === true}
                  renderExpanded={() => renderPartGroups(runHeadGroups)}
                />
              )}
              {runTailGroups.length > 0 && (
                <div className="chat-message-answer relative min-w-0">
                  {renderPartGroups(runTailGroups)}
                </div>
              )}
              <RevealArtifactsSummary
                parts={message.parts}
                isStreaming={message.isStreaming}
                onOpenPreview={onOpenPreview}
              />
            </div>
          ) : (
            <>
              {message.content && (
                <MarkdownContent
                  content={message.content}
                  isStreaming={message.isStreaming}
                  headingAnchorContext={{ messageId: message.id, partIndex: 0 }}
                />
              )}
              {message.toolCalls && message.toolCalls.length > 0 && (
                <div className="mt-4 space-y-2">
                  <div
                    className="text-12 font-medium uppercase tracking-wide mb-2"
                    style={{ color: "var(--theme-text-secondary)" }}
                  >
                    {t("chat.message.toolCalls")} ({message.toolCalls.length})
                  </div>
                  {message.toolCalls.map((call: ToolCall, index: number) => {
                    const result = message.toolResults?.find(
                      (r: ToolResult) => r.name === call.name,
                    );
                    return (
                      <ToolCallItem
                        key={index}
                        name={call.name}
                        args={call.args || {}}
                        result={result?.result}
                        success={result?.success}
                        isPending={!result && message.isStreaming}
                      />
                    );
                  })}
                </div>
              )}
            </>
          )}
          {/* Streaming state now lives in the RunStepsCollapse "Working…" row (Codex-style) */}
        </div>
        {/* 断联窗口内远端终结且零产出的 run：给出「回答已中断」与重试入口 */}
        {!message.isStreaming &&
          !isWaitingForHuman &&
          isInterruptedRunMessage(message) && (
            <div
              className="my-2 inline-flex max-w-full flex-wrap items-center gap-2 px-4 py-2 rounded-xl text-13 font-medium"
              style={{
                background:
                  "color-mix(in srgb, var(--theme-primary) 8%, transparent)",
                border:
                  "1px solid color-mix(in srgb, var(--theme-primary) 18%, transparent)",
                color: "var(--theme-primary)",
              }}
            >
              <WifiOff size={10} className="shrink-0" />
              <span>{t("chat.message.runInterrupted")}</span>
              {isLastMessage && onRetryCancelledMessage && (
                <Button
                  size="sm"
                  onClick={() => void onRetryCancelledMessage(message.id)}
                  className="chat-cancelled-retry max-w-full whitespace-normal"
                  leftIcon={<RotateCcw size={12} className="shrink-0" />}
                >
                  {t("chat.message.retryAnswer")}
                </Button>
              )}
            </div>
          )}
        {/* Copy button and Token button - same line at bottom, show on message hover (only after message completes) */}
        {!message.isStreaming && !isWaitingForHuman && (
          <div className="chat-message-actions chat-assistant-actions flex items-center gap-1">
            {getAssistantTextContent().trim() && (
              <CopyButton text={getAssistantTextContent()} size={16} />
            )}
            {isAuthenticated && sessionId && (
              <BookmarkButton
                sessionId={sessionId}
                messageId={message.id}
                runId={message.runId || runId}
                label={buildBookmarkLabel(getAssistantTextContent())}
              />
            )}
            {sessionId && onForkMessage && (
              <Tooltip content={t("chat.message.fork")}>
                <button
                  onClick={async () => {
                    if (isForking) return;
                    setIsForking(true);
                    try {
                      await onForkMessage(message.id);
                    } finally {
                      setIsForking(false);
                    }
                  }}
                  disabled={isForking}
                  aria-label={t("chat.message.fork")}
                  className={clsx(
                    "p-1.5 rounded-md transition-colors",
                    "hover:bg-theme-bg-hover dark:hover:bg-theme-bg-hover",
                    "text-stone-400 dark:text-stone-500 hover:text-stone-600 dark:hover:text-stone-300",
                    isForking && "opacity-60 cursor-wait",
                  )}
                >
                  {isForking ? (
                    <LoadingSpinner color="text-current" size={16} />
                  ) : (
                    <InteractiveIcon>
                      <GitBranch size={16} />
                    </InteractiveIcon>
                  )}
                </button>
              </Tooltip>
            )}
            {/* Token usage statistics button */}
            {(message.tokenUsage || message.duration) && (
              <TokenDetailsButton
                tokenUsage={message.tokenUsage}
                duration={message.duration}
                timestamp={message.timestamp}
                modelList={modelList}
                fxRates={fxRates}
                language={i18n.language}
              />
            )}
            {showFeedbackAndShareActions && (
              <>
                {/* Feedback buttons */}
                {isAuthenticated && sessionId && (message.runId || runId) && (
                  <FeedbackButtons
                    className="chat-message-feedback"
                    sessionId={sessionId}
                    runId={message.runId || runId!}
                    currentFeedback={message.feedback}
                  />
                )}
                {/* Share button */}
                {sessionId && (
                  <ShareButton
                    sessionId={sessionId}
                    runId={message.runId || runId}
                  />
                )}
              </>
            )}
            {shouldShowGoalDetailsForMessage(activeGoal, message) && (
              <GoalDetailsButton goal={activeGoal!} />
            )}
          </div>
        )}
        {!message.isStreaming &&
          !isWaitingForHuman &&
          isLastMessage &&
          message.parts?.some((p) => p.type === "recommend_questions") && (
            <div className="flex flex-col gap-3">
              {message
                .parts!.filter((p) => p.type === "recommend_questions")
                .map((part, index) => (
                  <MessagePartRenderer
                    key={`rec-${index}`}
                    part={part}
                    messageId={message.id}
                    partIndex={index}
                    isStreaming={false}
                    isLast={false}
                    activePreview={activePreview}
                    onOpenPreview={onOpenPreview}
                    onRecommendQuestionClick={onRecommendQuestionClick}
                    allowAutoPreview={undefined}
                  />
                ))}
            </div>
          )}
      </div>
    </div>
  );
}, areChatMessagePropsEqual);
