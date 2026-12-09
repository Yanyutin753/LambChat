/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { TokenDetailsButton } from "../index";
import type { TokenUsagePart } from "../../../../types";

vi.mock("react-i18next", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-i18next")>();
  return {
    ...actual,
    useTranslation: () => ({
      t: (key: string) => key,
      i18n: { language: "zh" },
    }),
  };
});

vi.mock("../../../agent/modelIcon.tsx", () => ({
  ModelIconImg: ({ model, provider }: { model: string; provider?: string }) => (
    <span data-testid="model-icon" data-model={model} data-provider={provider ?? ""} />
  ),
}));

afterEach(() => {
  cleanup();
});

const sampleUsage: TokenUsagePart = {
  type: "token_usage",
  input_tokens: 642609,
  output_tokens: 5949,
  total_tokens: 648558,
  cache_read_tokens: 547200,
  input_includes_cache: true,
};

test("renders multiple models on separate lines with individual icons and no truncation", () => {
  render(
    <TokenDetailsButton
      tokenUsage={sampleUsage}
      modelList={[
        { name: "GLM 5.4", value: "glm-5.4", provider: "zhipu" },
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
      ]}
    />,
  );

  fireEvent.click(screen.getByRole("button", { name: "chat.message.tokenUsage" }));

  const list = screen.getByRole("list");
  const items = within(list).getAllByRole("listitem");
  expect(items).toHaveLength(3);
  expect(items.map((item) => item.textContent)).toEqual([
    "GLM 5.4",
    "Qwen/Qwen3-Embedding-0.6B",
    "BAAI/bge-m3",
  ]);
  expect(within(list).getAllByTestId("model-icon")).toHaveLength(3);

  // Ensure popup allows wrapping rather than forcing single-line nowrap overflow
  const popup = list.closest("div.fixed, div[style]");
  expect(popup).not.toBeNull();
  expect(popup?.className).not.toContain("whitespace-nowrap");
  expect(popup?.className).toContain("max-w-[min(22rem,calc(100vw-1rem))]");
  expect(popup?.className).toContain("overflow-y-auto");

  for (const item of items) {
    expect(item.className).toContain("whitespace-normal");
    expect(item.innerHTML).toContain("[overflow-wrap:anywhere]");
  }
});

test("renders single model inline while allowing long names to wrap without clipping", () => {
  const longModelName =
    "openrouter/anthropic/claude-sonnet-4-20250514-very-long-model-identifier";

  render(
    <TokenDetailsButton
      tokenUsage={sampleUsage}
      modelList={[{ name: longModelName, value: longModelName }]}
    />,
  );

  fireEvent.click(screen.getByRole("button", { name: "chat.message.tokenUsage" }));

  expect(screen.queryByRole("list")).toBeNull();
  const modelText = screen.getByText(longModelName);
  expect(modelText.className).toContain("[overflow-wrap:anywhere]");
  expect(screen.getAllByTestId("model-icon")).toHaveLength(1);
});

test("clamps popover left coordinate within narrow mobile viewport using full popup width", () => {
  const originalInnerWidth = window.innerWidth;
  const originalInnerHeight = window.innerHeight;
  Object.defineProperty(window, "innerWidth", { value: 390, configurable: true });
  Object.defineProperty(window, "innerHeight", { value: 844, configurable: true });

  const originalOffsetWidth = Object.getOwnPropertyDescriptor(
    HTMLElement.prototype,
    "offsetWidth",
  );
  const originalOffsetHeight = Object.getOwnPropertyDescriptor(
    HTMLElement.prototype,
    "offsetHeight",
  );
  Object.defineProperty(HTMLElement.prototype, "offsetWidth", {
    configurable: true,
    get() {
      return 374;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    get() {
      return 280;
    },
  });

  try {
    render(
      <TokenDetailsButton
        tokenUsage={sampleUsage}
        modelList={[
          { name: "GLM 5.4", value: "glm-5.4" },
          { name: "Qwen/Qwen3-Embedding-0.6B", value: "Qwen/Qwen3-Embedding-0.6B" },
        ]}
      />,
    );

    const button = screen.getByRole("button", {
      name: "chat.message.tokenUsage",
    });
    vi.spyOn(button, "getBoundingClientRect").mockReturnValue({
      top: 500,
      bottom: 528,
      left: 140,
      right: 168,
      width: 28,
      height: 28,
      x: 140,
      y: 500,
      toJSON: () => ({}),
    });

    fireEvent.click(button);

    const list = screen.getByRole("list");
    const popup = list.closest("div[style]") as HTMLElement;
    const left = Number.parseFloat(popup.style.left);
    expect(left).toBe(8);
    expect(left + 374).toBeLessThanOrEqual(390 - 8);
  } finally {
    Object.defineProperty(window, "innerWidth", {
      value: originalInnerWidth,
      configurable: true,
    });
    Object.defineProperty(window, "innerHeight", {
      value: originalInnerHeight,
      configurable: true,
    });
    if (originalOffsetWidth) {
      Object.defineProperty(HTMLElement.prototype, "offsetWidth", originalOffsetWidth);
    } else {
      delete (HTMLElement.prototype as { offsetWidth?: number }).offsetWidth;
    }
    if (originalOffsetHeight) {
      Object.defineProperty(HTMLElement.prototype, "offsetHeight", originalOffsetHeight);
    } else {
      delete (HTMLElement.prototype as { offsetHeight?: number }).offsetHeight;
    }
  }
});
