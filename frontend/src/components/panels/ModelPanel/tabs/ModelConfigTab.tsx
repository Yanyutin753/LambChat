import { useRightPanelState } from "../../../../hooks/useRightPanelState";
import { InteractiveIcon } from "../../../common/InteractiveIcon";
import { Cpu } from "lucide-react";
import { Pagination } from "../../../common/Pagination";
import { useClientPagination } from "../../../../hooks/useClientPagination";
import React, { useState, useRef, useCallback, useId } from "react";
import {
  Plus,
  Trash2,
  Edit2,
  GripVertical,
  Download,
  FileJson,
  Layers,
  ChevronDown,
  RefreshCw,
  History,
  MoreHorizontal,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import toast from "react-hot-toast";
import { LoadingSpinner } from "../../../common/LoadingSpinner";
import { Button, IconButton, ConfirmDialog } from "../../../common";
import { ResourceCardMenu } from "../../../common/ResourceCardMenu";
import { ConfigPanelErrorCallout } from "../../ConfigPanelErrorCallout";
import { EmptyState } from "../../../common/EmptyState";
import { ToggleSwitch } from "../../AgentPanel/shared";
import { ModelIconImg } from "../../../agent/modelIcon.tsx";
import { modelApi } from "../../../../services/api";
import { useAuth } from "../../../../hooks/useAuth";
import { Permission } from "../../../../types";
import { pricingApi } from "../../../../services/api/pricing";
import type { ModelConfig } from "../../../../services/api/model";
import { ModelFormModal } from "./ModelFormModal";
import { BatchCreateModal } from "./BatchCreateModal";

interface ModelConfigTabProps {
  models: ModelConfig[];
  onReload: () => void;
}

// ---- Tags helper (pure function, no React dependency) ----

function renderModelTags(model: ModelConfig, compact: boolean) {
  const tags: React.ReactNode[] = [];
  if (model.provider) {
    tags.push(
      <span
        key="provider"
        className={`glass-tag glass-tag--provider ${
          compact ? "text-10" : "text-12"
        }`}
      >
        {model.provider}
      </span>,
    );
  }
  if (model.api_key) {
    tags.push(
      <span
        key="key"
        className={`glass-tag glass-tag--key ${
          compact ? "text-10" : "text-12"
        }`}
      >
        Key
      </span>,
    );
  }
  if (model.api_base) {
    tags.push(
      <span
        key="api"
        className={`glass-tag glass-tag--api ${
          compact ? "text-10" : "text-12"
        }`}
      >
        API
      </span>,
    );
  }
  if (model.temperature != null) {
    tags.push(
      <span
        key="temp"
        className={`glass-tag glass-tag--accent ${
          compact ? "text-10" : "text-12"
        }`}
      >
        temp:{model.temperature}
      </span>,
    );
  }
  if (model.max_tokens != null) {
    tags.push(
      <span
        key="max"
        className={`glass-tag glass-tag--accent ${
          compact ? "text-10" : "text-12"
        }`}
      >
        max:{model.max_tokens}
      </span>,
    );
  }
  if (model.profile?.max_input_tokens != null) {
    tags.push(
      <span
        key="ctx"
        className={`glass-tag glass-tag--accent ${
          compact ? "text-10" : "text-12"
        }`}
      >
        ctx:{model.profile.max_input_tokens}
      </span>,
    );
  }
  if (model.profile?.image_url_to_base64) {
    tags.push(
      <span
        key="image-url-base64"
        className={`glass-tag glass-tag--accent ${
          compact ? "text-10" : "text-12"
        }`}
      >
        img:b64
      </span>,
    );
  }
  return tags;
}

function modelHasTags(model: ModelConfig) {
  return !!(
    model.provider ||
    model.api_key ||
    model.api_base ||
    model.temperature != null ||
    model.max_tokens != null ||
    model.profile?.max_input_tokens != null ||
    model.profile?.image_url_to_base64
  );
}

// ---- Extracted memoized model card component ----

interface ModelCardProps {
  model: ModelConfig;
  index: number;
  isDragging: boolean;
  isDragOver: boolean;
  isDeleting: boolean;
  isExpanded: boolean;
  onToggleExpand: (modelId: string) => void;
  onToggle: (model: ModelConfig) => void;
  onEdit: (model: ModelConfig) => void;
  onDelete: (modelId: string) => void;
  onDragStart: (index: number, e: React.DragEvent<HTMLDivElement>) => void;
  onDragOver: (index: number, e: React.DragEvent) => void;
  onDragLeave: (e: React.DragEvent<HTMLDivElement>) => void;
  onDragEnd: () => void;
  t: (key: string, opts?: Record<string, unknown>) => string;
}

const ModelCard = React.memo(function ModelCard({
  model,
  index,
  isDragging,
  isDragOver,
  isDeleting,
  isExpanded,
  onToggleExpand,
  onToggle,
  onEdit,
  onDelete,
  onDragStart,
  onDragOver,
  onDragLeave,
  onDragEnd,
  t,
}: ModelCardProps) {
  const { hasPermission } = useAuth();
  const canWrite = hasPermission(Permission.MODEL_ADMIN);
  const canDelete = hasPermission(Permission.MODEL_DELETE);
  const handleDragLeave = useCallback(
    (e: React.DragEvent<HTMLDivElement>) => {
      if (!e.currentTarget.contains(e.relatedTarget as Node)) {
        onDragLeave(e);
      }
    },
    [onDragLeave],
  );

  const handleToggle = useCallback(() => onToggle(model), [onToggle, model]);
  const handleEdit = useCallback(() => onEdit(model), [onEdit, model]);
  const handleDelete = useCallback(
    () => model.id && onDelete(model.id),
    [onDelete, model.id],
  );

  const hasTags = modelHasTags(model);
  const hasDetails = !!(model.description || hasTags);

  const handleExpand = useCallback(() => {
    if (model.id) onToggleExpand(model.id);
  }, [onToggleExpand, model.id]);

  return (
    <div
      key={model.id}
      draggable={canWrite}
      onDragStart={(e) => onDragStart(index, e)}
      onDragOver={(e) => onDragOver(index, e)}
      onDragLeave={handleDragLeave}
      onDragEnd={onDragEnd}
      className={`group glass-card rounded-xl transition-all duration-200 cursor-grab active:cursor-grabbing ${
        isDragging
          ? "!border-blue-300/60 !bg-blue-50/40 dark:!border-blue-700/50 dark:!bg-blue-900/20 scale-[1.01] animate-glass-drag"
          : isDragOver
            ? "!border-blue-200/50 !bg-blue-50/20 dark:!border-blue-800/30 dark:!bg-blue-900/10"
            : !model.enabled
              ? "opacity-60"
              : ""
      }`}
    >
      {/* Mobile layout: stacked */}
      <div className="block sm:hidden p-3.5">
        <div className="flex items-center justify-between mb-2">
          <div className="flex items-center gap-2 min-w-0 flex-1">
            <GripVertical
              size={16}
              className="text-stone-300 dark:text-stone-600 flex-shrink-0"
            />
            <ModelIconImg
              model={model.value}
              provider={model.provider}
              icon={model.icon}
              size={22}
            />
            <h4 className="text-14 font-semibold font-serif text-stone-900 dark:text-stone-100 truncate">
              {model.label}
            </h4>
            {!model.enabled && (
              <span className="glass-pill glass-pill--disabled text-10 px-2 py-0.5 flex-shrink-0">
                {t("agentConfig.off")}
              </span>
            )}
          </div>
          <ToggleSwitch
            disabled={!canWrite}
            enabled={model.enabled}
            onToggle={handleToggle}
            ariaLabel={
              model.enabled ? t("agentConfig.disable") : t("agentConfig.enable")
            }
          />
        </div>
        <div className="text-12 font-mono text-stone-400 dark:text-stone-500 truncate mb-2">
          {model.value}
        </div>
        {isExpanded && hasDetails && (
          <div className="glass-card-subtle rounded-lg px-3 py-2.5 mb-2.5">
            {model.description && (
              <p className="text-12 text-stone-500 dark:text-stone-400 mb-2">
                {model.description}
              </p>
            )}
            {hasTags && (
              <div className="flex flex-wrap gap-1">
                {renderModelTags(model, true)}
              </div>
            )}
          </div>
        )}
        <div className="model-card-actions flex items-center gap-1 justify-end -mr-1">
          {hasDetails && (
            <button
              type="button"
              aria-label={`${t(
                isExpanded ? "common.collapse" : "common.expand",
              )} ${model.label}`}
              aria-expanded={isExpanded}
              onClick={handleExpand}
              className="p-2 text-stone-400 hover:text-stone-600 dark:hover:text-stone-300 transition-colors"
            >
              <InteractiveIcon>
                <ChevronDown
                  size={16}
                  className={`transition-transform duration-200 ${
                    isExpanded ? "rotate-180" : ""
                  }`}
                />
              </InteractiveIcon>
            </button>
          )}
          {canWrite && (
            <button
              onClick={handleEdit}
              className="p-2 text-theme-text-secondary hover:text-theme-text hover:bg-theme-bg-hover rounded-lg transition-all duration-200"
              title={t("agentConfig.edit")}
            >
              <InteractiveIcon>
                <Edit2 size={16} />
              </InteractiveIcon>
            </button>
          )}
          {canDelete && (
            <button
              onClick={handleDelete}
              disabled={isDeleting}
              className="p-2 text-red-500 hover:text-red-700 hover:bg-red-50/60 rounded-lg transition-all duration-200 dark:text-red-400 dark:hover:text-red-300 dark:hover:bg-red-900/20 disabled:opacity-50"
              title={t("agentConfig.delete")}
            >
              {isDeleting ? (
                <LoadingSpinner size="sm" />
              ) : (
                <InteractiveIcon>
                  <Trash2 size={16} />
                </InteractiveIcon>
              )}
            </button>
          )}
        </div>
      </div>

      {/* Desktop layout: horizontal */}
      <div className="hidden sm:block">
        <div className="flex items-center justify-between p-4">
          <div className="flex items-center gap-3 min-w-0 flex-1 pr-4">
            <GripVertical
              size={16}
              className="text-stone-300 dark:text-stone-600 flex-shrink-0"
            />
            <ModelIconImg
              model={model.value}
              provider={model.provider}
              icon={model.icon}
              size={24}
            />
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2.5">
                <h4 className="text-14 font-semibold font-serif text-stone-900 dark:text-stone-100 truncate tracking-tight">
                  {model.label}
                </h4>
                {!model.enabled && (
                  <span className="glass-pill glass-pill--disabled">
                    {t("agentConfig.disabled")}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2 mt-1">
                <span className="text-12 font-mono text-stone-400 dark:text-stone-500 truncate">
                  {model.value}
                </span>
              </div>
            </div>
          </div>

          <div className="model-card-actions flex items-center gap-1.5 flex-shrink-0">
            {hasDetails && (
              <button
                type="button"
                aria-label={`${t(
                  isExpanded ? "common.collapse" : "common.expand",
                )} ${model.label}`}
                aria-expanded={isExpanded}
                onClick={handleExpand}
                className="p-2 text-stone-400 hover:text-stone-600 dark:hover:text-stone-300 transition-colors"
              >
                <InteractiveIcon>
                  <ChevronDown
                    size={16}
                    className={`transition-transform duration-200 ${
                      isExpanded ? "rotate-180" : ""
                    }`}
                  />
                </InteractiveIcon>
              </button>
            )}
            <ToggleSwitch
              disabled={!canWrite}
              enabled={model.enabled}
              onToggle={handleToggle}
              ariaLabel={
                model.enabled
                  ? t("agentConfig.disable")
                  : t("agentConfig.enable")
              }
            />
            {canWrite && (
              <button
                onClick={handleEdit}
                className="p-2 text-theme-text-secondary hover:text-theme-text hover:bg-theme-bg-hover rounded-lg transition-all duration-200"
                title={t("agentConfig.edit")}
              >
                <InteractiveIcon>
                  <Edit2 size={16} />
                </InteractiveIcon>
              </button>
            )}
            {canDelete && (
              <button
                onClick={handleDelete}
                disabled={isDeleting}
                className="p-2 text-red-500 hover:text-red-700 hover:bg-red-50/60 rounded-lg transition-all duration-200 dark:text-red-400 dark:hover:text-red-300 dark:hover:bg-red-900/20 disabled:opacity-50"
                title={t("agentConfig.delete")}
              >
                {isDeleting ? (
                  <LoadingSpinner size="sm" />
                ) : (
                  <InteractiveIcon>
                    <Trash2 size={16} />
                  </InteractiveIcon>
                )}
              </button>
            )}
          </div>
        </div>

        {/* Details row */}
        {isExpanded && hasDetails && (
          <div className="px-4 pb-4 pt-0">
            <div className="glass-card-subtle rounded-lg px-3 py-2.5">
              {model.description && (
                <p className="text-12 text-stone-500 dark:text-stone-400 mb-2">
                  {model.description}
                </p>
              )}
              <div className="flex flex-wrap gap-1.5">
                {renderModelTags(model, false)}
              </div>
            </div>
          </div>
        )}
      </div>
      {Object.keys(model.channel_failures ?? {}).length > 0 && (
        <p className="px-4 pb-3 text-12 text-theme-secondary">
          {t("agentConfig.channelFailures")}{" "}
          {Object.entries(model.channel_failures ?? {})
            .map(([status, count]) => `HTTP ${status} × ${count}`)
            .join(" · ")}
        </p>
      )}
    </div>
  );
});

export function ModelConfigTab({ models, onReload }: ModelConfigTabProps) {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  const canWrite = hasPermission(Permission.MODEL_ADMIN);
  const canDelete = hasPermission(Permission.MODEL_DELETE);
  const canPrice = hasPermission(Permission.PRICING_MANAGE);
  const { page, pageSize, setPage, slice } = useClientPagination({
    total: models.length,
  });

  // Modal state — only these booleans, all form state lives inside the modal components
  const [editingModel, setEditingModel] =
    useRightPanelState<ModelConfig | null>("models:form", null);
  const [isCreating, setIsCreating] = useRightPanelState("models:form", false);
  const [showBatchModal, setShowBatchModal] = useRightPanelState(
    "models:batch",
    false,
  );
  const [isSyncingPrices, setIsSyncingPrices] = useState(false);
  const [isBackfillingCosts, setIsBackfillingCosts] = useState(false);
  const [batchInitialTab, setBatchInitialTab] = useState<
    "addOneByOne" | "jsonImport"
  >("addOneByOne");

  const [isDeleting, setIsDeleting] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null);
  const [expandedModelId, setExpandedModelId] = useState<string | null>(null);

  const handleToggleExpand = useCallback((modelId: string) => {
    setExpandedModelId((prev) => (prev === modelId ? null : modelId));
  }, []);

  // Drag-and-drop state
  const [dragIndex, setDragIndex] = useState<number | null>(null);
  const [overIndex, setOverIndex] = useState<number | null>(null);
  const dragNode = useRef<HTMLDivElement | null>(null);

  // Export models as JSON
  const handleExportModels = useCallback(() => {
    const data = models.map(
      ({
        id: _,
        order: __,
        enabled: ___,
        created_at: ____,
        updated_at: _____,
        ...rest
      }) => rest,
    );
    const blob = new Blob([JSON.stringify(data, null, 2)], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "models.json";
    a.click();
    URL.revokeObjectURL(url);
  }, [models]);

  const handleDelete = useCallback((modelId: string) => {
    setDeleteTarget(modelId);
  }, []);

  const confirmDelete = useCallback(async () => {
    if (!canDelete || !deleteTarget) return;
    setIsDeleting(deleteTarget);
    setDeleteTarget(null);
    try {
      await modelApi.delete(deleteTarget);
      toast.success(t("agentConfig.modelDeleteSuccess"));
      onReload();
    } catch (err) {
      toast.error((err as Error).message || t("agentConfig.modelDeleteFailed"));
    } finally {
      setIsDeleting(null);
    }
  }, [canDelete, deleteTarget, t, onReload]);

  const handleToggle = useCallback(
    async (model: ModelConfig) => {
      if (!model.id) return;
      try {
        await modelApi.toggle(model.id, !model.enabled);
        toast.success(
          !model.enabled
            ? t("agentConfig.modelEnabled")
            : t("agentConfig.modelDisabled"),
        );
        onReload();
      } catch (err) {
        toast.error(
          (err as Error).message || t("agentConfig.modelToggleFailed"),
        );
      }
    },
    [t, onReload],
  );

  // ---- Drag-and-drop handlers ----

  const handleDragStart = useCallback(
    (index: number, e: React.DragEvent<HTMLDivElement>) => {
      setDragIndex(index);
      dragNode.current = e.currentTarget;
      requestAnimationFrame(() => {
        if (dragNode.current) {
          dragNode.current.style.opacity = "0.4";
        }
      });
    },
    [],
  );

  const handleDragOver = useCallback(
    (index: number, e: React.DragEvent) => {
      e.preventDefault();
      if (dragIndex === null || dragIndex === index) return;
      setOverIndex(index);
    },
    [dragIndex],
  );

  const handleDragEnd = useCallback(async () => {
    if (dragNode.current) {
      dragNode.current.style.opacity = "";
    }
    if (dragIndex !== null && overIndex !== null && dragIndex !== overIndex) {
      const reordered = [...models];
      const [moved] = reordered.splice(dragIndex, 1);
      reordered.splice(overIndex, 0, moved);
      try {
        await modelApi.reorder(
          reordered.map((m) => m.id).filter(Boolean) as string[],
        );
        onReload();
      } catch (err) {
        toast.error((err as Error).message || t("agentConfig.reorderFailed"));
      }
    }
    setDragIndex(null);
    setOverIndex(null);
    dragNode.current = null;
  }, [dragIndex, overIndex, models, onReload, t]);

  const handleDragLeave = useCallback(() => setOverIndex(null), []);

  // Modal callbacks
  const handleFormSaved = useCallback(() => {
    setEditingModel(null);
    setIsCreating(false);
    onReload();
  }, [onReload, setEditingModel, setIsCreating]);

  const handleBatchSaved = useCallback(() => {
    setShowBatchModal(false);
    onReload();
  }, [onReload, setShowBatchModal]);

  const handleBatchClosed = useCallback(() => {
    setShowBatchModal(false);
  }, [setShowBatchModal]);

  const menuId = useId();
  const menuTrigger = useRef<HTMLButtonElement | null>(null);
  const [menuPosition, setMenuPosition] = useState<{
    x: number;
    y: number;
  } | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const closeMenu = useCallback((restoreFocus = false) => {
    setMenuPosition(null);
    if (restoreFocus) menuTrigger.current?.focus();
  }, []);
  const handleSyncPrices = async () => {
    if (!canPrice) return;
    setIsSyncingPrices(true);
    setActionError(null);
    try {
      const result = await pricingApi.sync();
      if (result.error) {
        const message = t("agentConfig.pricingSyncPartial", {
          defaultValue: "同步完成（部分失败：{{error}}）",
          error: result.error,
        });
        setActionError(message);
      } else {
        toast.success(
          t("agentConfig.pricingSyncSuccess", {
            defaultValue: "价格已同步（{{count}} 个模型）",
            count: result.prices.entry_count,
          }),
        );
      }
    } catch (err) {
      const message =
        (err as Error).message ||
        t("agentConfig.pricingSyncFailed", "同步价格失败");
      setActionError(message);
    } finally {
      setIsSyncingPrices(false);
    }
  };
  const handleBackfillCosts = async () => {
    if (!canPrice) return;
    setIsBackfillingCosts(true);
    setActionError(null);
    try {
      const result = await pricingApi.backfillUsage();
      const base = t("agentConfig.pricingBackfillSuccess", {
        defaultValue: "补算完成：{{priced}}/{{scanned}} 条",
        priced: result.priced,
        scanned: result.scanned,
      });
      const details = [base];
      if ((result.partial_priced ?? 0) > 0) {
        details.push(
          t("agentConfig.pricingBackfillPartial", {
            defaultValue: "{{count}} partially calculated",
            count: result.partial_priced,
          }),
        );
      }
      if (result.still_unpriced > 0) {
        details.push(
          t("agentConfig.pricingBackfillUnpriced", {
            defaultValue: "{{count}} 条未计价",
            count: result.still_unpriced,
          }),
        );
      }
      toast.success(details.join(" · "));
    } catch (err) {
      const message =
        (err as Error).message ||
        t("agentConfig.pricingBackfillFailed", "补算历史费用失败");
      setActionError(message);
    } finally {
      setIsBackfillingCosts(false);
    }
  };

  return (
    <>
      <div className="flex flex-col gap-4 h-full">
        <div className="model-config-heading">
          <p className="text-14 text-theme-text-secondary">
            {t("agentConfig.modelConfigDescription")}
          </p>
          <div className="model-config-toolbar flex items-center gap-1 shrink-0">
            {canWrite && (
              <Button
                variant="primary"
                onClick={() => setIsCreating(true)}
                leftIcon={<Plus size={16} />}
              >
                {t("agentConfig.addModel")}
              </Button>
            )}
            <IconButton
              icon={
                isSyncingPrices || isBackfillingCosts ? (
                  <LoadingSpinner size="sm" />
                ) : (
                  <MoreHorizontal size={18} />
                )
              }
              aria-label={t("common.moreOptions")}
              title={t("common.moreOptions")}
              aria-haspopup="menu"
              aria-expanded={!!menuPosition}
              aria-controls={menuPosition ? menuId : undefined}
              onClick={(event) => {
                menuTrigger.current = event.currentTarget;
                if (menuPosition) closeMenu(true);
                else {
                  const rect = event.currentTarget.getBoundingClientRect();
                  setMenuPosition({ x: rect.right - 224, y: rect.bottom + 4 });
                }
              }}
            />
            {menuPosition && (
              <ResourceCardMenu
                id={menuId}
                title={t("common.moreOptions")}
                position={menuPosition}
                onClose={closeMenu}
                actions={[
                  ...(canWrite
                    ? [
                        {
                          label: t("agentConfig.exportModels"),
                          icon: <Download size={16} />,
                          disabled: !models.length,
                          onClick: handleExportModels,
                        },
                        {
                          label: t("agentConfig.importModels"),
                          icon: <FileJson size={16} />,
                          onClick: () => {
                            setBatchInitialTab("jsonImport");
                            setShowBatchModal(true);
                          },
                        },
                        {
                          label: t("agentConfig.batchCreate"),
                          icon: <Layers size={16} />,
                          onClick: () => {
                            setBatchInitialTab("addOneByOne");
                            setShowBatchModal(true);
                          },
                        },
                      ]
                    : []),
                  ...(canPrice
                    ? [
                        {
                          label: t("agentConfig.pricingSync"),
                          icon: <RefreshCw size={16} />,
                          disabled: isSyncingPrices,
                          onClick: handleSyncPrices,
                        },
                        {
                          label: t("agentConfig.pricingBackfill"),
                          icon: <History size={16} />,
                          disabled: isBackfillingCosts,
                          onClick: handleBackfillCosts,
                        },
                      ]
                    : []),
                ]}
              />
            )}
          </div>
        </div>
        {actionError && <ConfigPanelErrorCallout message={actionError} />}

        {models.length === 0 ? (
          <EmptyState
            className="flex-1 animate-glass-enter"
            icon={<Cpu size={28} />}
            title={t("agentConfig.noModelsConfigured")}
            description={t("agentConfig.noModelsConfiguredHint")}
            action={
              <button
                onClick={() => setIsCreating(true)}
                className="skill-empty-state__action"
              >
                <InteractiveIcon>
                  <Plus size={14} />
                </InteractiveIcon>
                {t("agentConfig.addFirstModel")}
              </button>
            }
          />
        ) : (
          <div className="space-y-3">
            {slice(models).map((model, localIndex) => {
              const index = (page - 1) * pageSize + localIndex;
              return (
                <ModelCard
                  key={model.id}
                  model={model}
                  index={index}
                  isDragging={dragIndex === index}
                  isDragOver={
                    overIndex === index &&
                    dragIndex !== null &&
                    dragIndex !== index
                  }
                  isDeleting={isDeleting === model.id}
                  isExpanded={expandedModelId === model.id}
                  onToggleExpand={handleToggleExpand}
                  onToggle={handleToggle}
                  onEdit={setEditingModel}
                  onDelete={handleDelete}
                  onDragStart={handleDragStart}
                  onDragOver={handleDragOver}
                  onDragLeave={handleDragLeave}
                  onDragEnd={handleDragEnd}
                  t={t}
                />
              );
            })}
          </div>
        )}
      </div>

      <div className="panel-pagination empty:hidden">
        <Pagination
          page={page}
          pageSize={pageSize}
          total={models.length}
          onChange={setPage}
        />
      </div>

      {/* Create / Edit Modal — isolated component, form state lives here */}
      {canWrite && (editingModel || isCreating) && (
        <ModelFormModal
          key={editingModel?.id ?? "new"}
          model={editingModel}
          models={models}
          canManagePricing={canPrice}
          onClose={() => {
            setEditingModel(null);
            setIsCreating(false);
          }}
          onSaved={handleFormSaved}
        />
      )}

      {/* Batch Create Modal — isolated component, batch state lives here */}
      {canWrite && showBatchModal && (
        <BatchCreateModal
          initialTab={batchInitialTab}
          onClose={handleBatchClosed}
          onSaved={handleBatchSaved}
        />
      )}

      <ConfirmDialog
        isOpen={!!deleteTarget}
        title={t("agentConfig.deleteModel")}
        message={t("agentConfig.confirmDeleteModel")}
        confirmText={t("common.delete")}
        cancelText={t("common.cancel")}
        variant="danger"
        loading={!!isDeleting}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </>
  );
}
