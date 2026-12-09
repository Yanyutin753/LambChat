import type { AvailableModel } from "../../../contexts/SettingsContext";

interface ResolveTokenUsageModelNameArgs {
  modelId?: string;
  model?: string;
  availableModels?: AvailableModel[] | null;
}

export interface ActualUsageModel {
  model?: string | null;
  model_id?: string | null;
  provider?: string | null;
}

interface ResolveTokenUsageModelListArgs
  extends ResolveTokenUsageModelNameArgs {
  actualModels?: readonly ActualUsageModel[] | null;
}

export interface TokenUsageModelDetails {
  name: string;
  value: string;
  provider?: string;
  icon?: string;
}

function toModelDetails(
  matched: AvailableModel,
  fallbackProvider?: string | null,
): TokenUsageModelDetails {
  const details: TokenUsageModelDetails = {
    name: matched.label || matched.value || matched.id,
    value: matched.value,
  };
  const provider = matched.provider || fallbackProvider || undefined;
  if (provider) details.provider = provider;
  if (matched.icon) details.icon = matched.icon;
  return details;
}

function matchAvailableModel(
  availableModels: readonly AvailableModel[] | null | undefined,
  {
    modelId,
    model,
    provider,
  }: {
    modelId?: string | null;
    model?: string | null;
    provider?: string | null;
  },
): AvailableModel | undefined {
  if (!availableModels?.length) return undefined;
  const trimmedId = modelId?.trim();
  if (trimmedId) {
    const byId = availableModels.find((item) => item.id === trimmedId);
    if (byId) return byId;
  }
  const trimmedModel = model?.trim();
  if (trimmedModel) {
    const trimmedProvider = provider?.trim();
    if (trimmedProvider) {
      const byValueAndProvider = availableModels.find(
        (item) =>
          item.value === trimmedModel && item.provider === trimmedProvider,
      );
      if (byValueAndProvider) return byValueAndProvider;
    }
    const byValue = availableModels.find((item) => item.value === trimmedModel);
    if (byValue) return byValue;
  }
  return undefined;
}

function resolveSingleEntry(
  {
    modelId,
    model,
    provider,
  }: {
    modelId?: string | null;
    model?: string | null;
    provider?: string | null;
  },
  availableModels: readonly AvailableModel[] | null | undefined,
): TokenUsageModelDetails | null {
  const matched = matchAvailableModel(availableModels, {
    modelId,
    model,
    provider,
  });
  if (matched) {
    return toModelDetails(matched, provider);
  }

  const trimmedModel = model?.trim() ?? "";
  const trimmedId = modelId?.trim() ?? "";
  const fallback = trimmedModel || trimmedId;
  if (!fallback) return null;

  const details: TokenUsageModelDetails = {
    name: fallback,
    value: trimmedModel || fallback,
  };
  const trimmedProvider = provider?.trim();
  if (trimmedProvider) details.provider = trimmedProvider;
  return details;
}

function deduplicateModels(
  items: TokenUsageModelDetails[],
): TokenUsageModelDetails[] {
  const seen = new Set<string>();
  const result: TokenUsageModelDetails[] = [];
  for (const item of items) {
    const key = `${item.value}\0${item.name}`;
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(item);
  }
  return result;
}

export function resolveTokenUsageModelList({
  modelId,
  model,
  actualModels,
  availableModels,
}: ResolveTokenUsageModelListArgs): TokenUsageModelDetails[] {
  if (actualModels?.length) {
    const resolved = actualModels
      .map((entry) =>
        resolveSingleEntry(
          {
            modelId: entry.model_id,
            model: entry.model,
            provider: entry.provider,
          },
          availableModels,
        ),
      )
      .filter((item): item is TokenUsageModelDetails => item !== null);
    if (resolved.length > 0) {
      return deduplicateModels(resolved);
    }
  }

  const exactMatch = matchAvailableModel(availableModels, { modelId, model });
  if (exactMatch) {
    return [toModelDetails(exactMatch)];
  }

  const raw = (model || modelId || "").trim();
  if (!raw) return [];

  const parts = raw
    .split(" / ")
    .map((part) => part.trim())
    .filter(Boolean);

  const resolved = parts
    .map((part) =>
      resolveSingleEntry(
        {
          modelId: parts.length === 1 ? modelId : undefined,
          model: part,
        },
        availableModels,
      ),
    )
    .filter((item): item is TokenUsageModelDetails => item !== null);

  return deduplicateModels(resolved);
}

export function resolveTokenUsageModelName({
  modelId,
  model,
  availableModels,
}: ResolveTokenUsageModelNameArgs): string {
  if (modelId && availableModels?.length) {
    const matchedModel = availableModels.find(
      (availableModel) => availableModel.id === modelId,
    );
    if (matchedModel?.label) {
      return matchedModel.label;
    }
  }

  return model || modelId || "";
}

export function resolveTokenUsageModelDetails({
  modelId,
  model,
  availableModels,
}: ResolveTokenUsageModelNameArgs): TokenUsageModelDetails | null {
  if (modelId && availableModels?.length) {
    const matchedModel = availableModels.find(
      (availableModel) => availableModel.id === modelId,
    );
    if (matchedModel) {
      return toModelDetails(matchedModel);
    }
  }

  const fallback = model || modelId || "";
  if (!fallback) return null;

  return {
    name: fallback,
    value: model || fallback,
  };
}
