/** @vitest-environment jsdom */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { SharedPage } from "../SharedPage";
import { LanguagePreferenceProvider } from "../../../hooks/useLanguagePreference";
import { APP_NAME } from "../../../constants";
import i18n from "../../../i18n";
import {
  collapseRightPanel,
  getRightPanelSnapshot,
  registerRightPanel,
  resetRightPanelCoordinator,
} from "../../common/rightPanelCoordinator";

vi.mock("../../../hooks/useAuth", () => ({
  useAuth: () => ({ user: undefined }),
}));
beforeEach(async () => {
  localStorage.clear();
  await i18n.changeLanguage("en");
});
afterEach(() => {
  cleanup();
  resetRightPanelCoordinator();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("shared reader can restore and close a collapsed file panel from its header", async () => {
  renderReader();
  await screen.findByRole("heading", { name: "Reading sample" });
  const close = vi.fn();
  act(() => {
    registerRightPanel({
      id: Symbol(),
      kind: "content",
      automatic: false,
      close,
      opener: null,
      title: "report.txt",
    });
    collapseRightPanel();
  });
  const restore = screen.getByRole("button", {
    name: i18n.t("common.expandPanel"),
  });
  expect(restore.closest("header")).not.toBeNull();
  expect(restore).toHaveFocus();
  fireEvent.click(restore);
  expect(getRightPanelSnapshot().collapsed).toBe(false);
  act(() => collapseRightPanel());
  fireEvent.click(
    screen.getByRole("button", { name: i18n.t("common.closeAllPanelTabs") }),
  );
  expect(close).toHaveBeenCalledOnce();
});

function renderReader(modelName?: string) {
  return render(
    <MemoryRouter>
      <LanguagePreferenceProvider>
        <SharedPage
          initialData={{
            session: {
              id: "demo",
              name: "Reading sample",
              agent_id: "fast",
              model: "internal-model-uuid",
              model_name: modelName,
            },
            events: [],
            owner: { username: "Demo" },
            share_type: "full",
            share_scope: "session",
          }}
        />
      </LanguagePreferenceProvider>
    </MemoryRouter>,
  );
}

test("public reader home and source links have names and consistent touch targets", async () => {
  renderReader();
  const home = await screen.findByRole("link", { name: APP_NAME, exact: true });
  expect(home).toHaveAttribute("href", "/");
  expect(home).toHaveClass("min-h-11");
  expect(screen.getByRole("link", { name: "GitHub" })).toHaveClass(
    "ui-button--lg",
    "ui-icon-button",
  );
});

test("reader scroll actions measure ready content and react to viewport and content resizing", async () => {
  let height = 1000;
  let measure = () => {};
  const disconnect = vi.fn();
  vi.stubGlobal("innerHeight", 1000);
  vi.spyOn(document.documentElement, "scrollHeight", "get").mockImplementation(
    () => height,
  );
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: () => void) {
        measure = callback;
      }
      observe = vi.fn();
      disconnect = disconnect;
    },
  );
  const { unmount } = renderReader();
  await screen.findByRole("heading", { name: "Reading sample" });
  expect(screen.queryByRole("button", { name: "Scroll to bottom" })).toBeNull();
  height = 1800;
  fireEvent.resize(window);
  expect(
    screen.getByRole("button", { name: "Scroll to bottom" }),
  ).toBeEnabled();
  height = 1000;
  act(() => measure());
  expect(screen.queryByRole("button", { name: "Scroll to bottom" })).toBeNull();
  unmount();
  expect(disconnect).toHaveBeenCalledOnce();
});

test("reader scroll shortcuts respect reduced motion", async () => {
  vi.stubGlobal("innerHeight", 1000);
  vi.spyOn(document.documentElement, "scrollHeight", "get").mockReturnValue(
    2000,
  );
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
  const scroll = vi.fn();
  vi.stubGlobal("scrollTo", scroll);
  renderReader();
  await screen.findByRole("heading", { name: "Reading sample" });
  fireEvent.click(screen.getByRole("button", { name: "Scroll to bottom" }));
  expect(scroll).toHaveBeenCalledWith({ top: 2000, behavior: "instant" });
});

test.each(["Friendly Model", undefined])(
  "reader shows only the resolved model display name (%s)",
  async (modelName) => {
    renderReader(modelName);
    await screen.findByRole("heading", { name: "Reading sample" });
    expect(screen.queryByText("internal-model-uuid")).toBeNull();
    if (modelName) expect(screen.getByText(modelName)).toBeInTheDocument();
    expect(
      document
        .querySelector('meta[name="description"]')
        ?.getAttribute("content"),
    ).not.toContain("internal-model-uuid");
  },
);

test("shared reader opens at the bottom and releases it when reading earlier messages", async () => {
  const scroll = vi.fn();
  const original = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = scroll;
  try {
    let resize = () => {};
    vi.stubGlobal("ResizeObserver", class {
      constructor(private callback: () => void) {}
      observe(node: Element) {
        if (node !== document.body) resize = this.callback;
      }
      disconnect() {}
    });
    renderReader();
    await screen.findByRole("heading", { name: "Reading sample" });
    expect(scroll).toHaveBeenCalledWith({ block: "end", behavior: "instant" });
    scroll.mockClear();
    act(() => resize());
    expect(scroll).toHaveBeenCalledOnce();
    fireEvent.wheel(window, { deltaY: -100 });
    act(() => resize());
    expect(scroll).toHaveBeenCalledOnce();
  } finally {
    HTMLElement.prototype.scrollIntoView = original;
  }
});
