import {
  resolveTokenUsageModelDetails,
  resolveTokenUsageModelList,
} from "../tokenUsageModel";
import type { AvailableModel } from "../../../../contexts/SettingsContext";

const availableModels: AvailableModel[] = [
  {
    id: "model-glm",
    value: "glm-5.4",
    label: "GLM 5.4",
    provider: "zhipu",
    icon: "zhipu",
  },
  {
    id: "model-qwen-chat",
    value: "Qwen/Qwen3-235B",
    label: "Qwen3 235B",
    provider: "dashscope",
  },
];

test("resolveTokenUsageModelList resolves actual_models with availableModels metadata and deduplicates", () => {
  expect(
    resolveTokenUsageModelList({
      model: "glm-5.4 / Qwen/Qwen3-Embedding-0.6B / BAAI/bge-m3",
      modelId: "",
      actualModels: [
        { model: "glm-5.4", model_id: "model-glm", provider: "zhipu" },
        {
          model: "Qwen/Qwen3-Embedding-0.6B",
          model_id: null,
          provider: "siliconflow",
        },
        { model: "glm-5.4", model_id: null, provider: "zhipu" },
        { model: "BAAI/bge-m3", model_id: null, provider: "siliconflow" },
      ],
      availableModels,
    }),
  ).toEqual([
    {
      name: "GLM 5.4",
      value: "glm-5.4",
      provider: "zhipu",
      icon: "zhipu",
    },
    {
      name: "Qwen/Qwen3-Embedding-0.6B",
      value: "Qwen/Qwen3-Embedding-0.6B",
      provider: "siliconflow",
    },
    {
      name: "BAAI/bge-m3",
      value: "BAAI/bge-m3",
      provider: "siliconflow",
    },
  ]);
});

test("resolveTokenUsageModelList splits legacy slash-joined model string without splitting org/model slashes", () => {
  expect(
    resolveTokenUsageModelList({
      model: "glm-5.4 / Qwen/Qwen3-Embedding-0.6B / BAAI/bge-m3",
      modelId: "",
      availableModels,
    }),
  ).toEqual([
    {
      name: "GLM 5.4",
      value: "glm-5.4",
      provider: "zhipu",
      icon: "zhipu",
    },
    {
      name: "Qwen/Qwen3-Embedding-0.6B",
      value: "Qwen/Qwen3-Embedding-0.6B",
    },
    {
      name: "BAAI/bge-m3",
      value: "BAAI/bge-m3",
    },
  ]);
});

test("resolveTokenUsageModelList preserves single model matched by modelId", () => {
  expect(
    resolveTokenUsageModelList({
      model: "glm-5.4",
      modelId: "model-glm",
      availableModels,
    }),
  ).toEqual([
    {
      name: "GLM 5.4",
      value: "glm-5.4",
      provider: "zhipu",
      icon: "zhipu",
    },
  ]);
});

test("resolveTokenUsageModelList returns empty array when no model info exists", () => {
  expect(resolveTokenUsageModelList({ availableModels })).toEqual([]);
  expect(
    resolveTokenUsageModelList({
      model: "   ",
      actualModels: [{ model: " ", model_id: null, provider: null }],
      availableModels,
    }),
  ).toEqual([]);
});

test("resolveTokenUsageModelDetails remains backwards compatible for single model", () => {
  expect(
    resolveTokenUsageModelDetails({
      model: "glm-5.4",
      modelId: "model-glm",
      availableModels,
    }),
  ).toEqual({
    name: "GLM 5.4",
    value: "glm-5.4",
    provider: "zhipu",
    icon: "zhipu",
  });
});
