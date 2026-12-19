/** @vitest-environment jsdom */
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { useRef } from "react";
import { MarkdownContent } from "../MarkdownContent";
import { SessionImageGalleryProvider } from "../sessionImageGallery";
import { collectRevealArtifacts } from "../revealArtifacts";
import {
  clearRevealPreviewTabs,
  getActiveRevealPreviewState,
  getRevealPreviewTabs,
} from "../items/activeRevealPreviewStore";
import { useRevealPreview } from "../../../layout/AppContent/useRevealPreview";
import DocumentPreview from "../../../documents/DocumentPreview";
import {
  clearDocumentFetchCaches,
} from "../../../documents/documentFetchCache";
import {
  extractBaseFileName,
  getFileLinkInfo,
  isFileLink,
  isOpaqueStorageFileName,
  parseContentDispositionFilename,
} from "../../../documents/utils";
import { authenticatedRequest } from "../../../../services/api/authenticatedRequest";
import type { Message } from "../../../../types";

vi.mock("../../../../hooks/useAppThemeMode", () => ({
  useAppThemeMode: () => "light",
}));
vi.mock("../../../../services/api/authenticatedRequest", () => ({
  authenticatedRequest: vi.fn(),
}));
vi.mock("react-i18next", async (original) => ({
  ...(await original<typeof import("react-i18next")>()),
  useTranslation: () => ({
    t: (key: string, fallback?: string | Record<string, unknown>) =>
      typeof fallback === "string" ? fallback : key,
  }),
}));

const HASH_BASENAME =
  "231aca5a34b5dc6bee3be46340d7e1dbf2f02ff505d82f655ff6fcbe9345d79c-1e86d1bc52f2.xlsx";
const HASH_KEY = `revealed_files/0123456789abcdef0123456789abcdef/${HASH_BASENAME}`;
const HASH_URL = `/api/upload/file/${HASH_KEY}`;
const UPLOAD_HASH_KEY = "document/owner123/568a1b2c3d4e5f60.xlsx";
const UPLOAD_HASH_URL = `/api/upload/file/${UPLOAD_HASH_KEY}`;

beforeEach(() => {
  localStorage.clear();
  clearRevealPreviewTabs();
  clearDocumentFetchCaches();
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
});

afterEach(() => {
  cleanup();
  clearRevealPreviewTabs();
  clearDocumentFetchCaches();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("detects opaque storage basenames without false positives on real filenames", () => {
  expect(isOpaqueStorageFileName(HASH_BASENAME)).toBe(true);
  expect(isOpaqueStorageFileName("568a1b2c3d4e5f60.xlsx")).toBe(true);
  expect(
    isOpaqueStorageFileName("550e8400-e29b-41d4-a716-446655440000.pdf"),
  ).toBe(true);
  expect(isOpaqueStorageFileName("OB01_SOC_SPESS_VIC_testplan.xlsx")).toBe(
    false,
  );
  expect(isOpaqueStorageFileName("2026_report.xlsx")).toBe(false);
  expect(isOpaqueStorageFileName("quarterly.pdf")).toBe(false);
});

test("getFileLinkInfo prefers human filename label over hashed storage URL segment", () => {
  expect(
    getFileLinkInfo(HASH_URL, "OB01_SOC_SPESS_VIC_testplan.xlsx"),
  ).toEqual({
    isFile: true,
    fileName: "OB01_SOC_SPESS_VIC_testplan.xlsx",
  });

  expect(
    getFileLinkInfo(UPLOAD_HASH_URL, "季度财务报表（终版）.xlsx"),
  ).toEqual({
    isFile: true,
    fileName: "季度财务报表（终版）.xlsx",
  });
});

test("isFileLink prioritizes explicit filename query and RFC 5987 filename* over hash path", () => {
  expect(
    isFileLink(`${HASH_URL}?filename=OB01_SOC_SPESS_VIC_testplan.xlsx`),
  ).toEqual({
    isFile: true,
    fileName: "OB01_SOC_SPESS_VIC_testplan.xlsx",
  });

  expect(
    parseContentDispositionFilename(
      `inline; filename="fallback.xlsx"; filename*=UTF-8''%E6%B5%8B%E8%AF%95%E8%AE%A1%E5%88%92.xlsx`,
    ),
  ).toBe("测试计划.xlsx");

  expect(
    isFileLink(
      "/api/upload/file/revealed_files/20261218_120000_abcd1234_VIC_report.pdf",
    ),
  ).toEqual({
    isFile: true,
    fileName: "VIC_report.pdf",
  });
});

test("extractBaseFileName cleans URLs, query tokens, Windows paths, and percent-encoded CJK", () => {
  expect(
    extractBaseFileName(
      "https://app.example.com/api/upload/file/revealed_files/%E6%B5%8B%E8%AF%95.xlsx?file_token=eyJ.abc#top",
    ),
  ).toBe("测试.xlsx");
  expect(extractBaseFileName("C:\\Users\\yang\\OB01_testplan.xlsx")).toBe(
    "OB01_testplan.xlsx",
  );
});

test("MarkdownContent link click uses real label name and canonical s3Key previewKey", () => {
  render(
    <MarkdownContent
      content={`VIC testplan 已交付: [OB01_SOC_SPESS_VIC_testplan.xlsx](${HASH_URL})`}
    />,
  );
  fireEvent.click(
    screen.getByRole("link", { name: "OB01_SOC_SPESS_VIC_testplan.xlsx" }),
  );
  expect(getActiveRevealPreviewState()?.request).toMatchObject({
    kind: "file",
    previewKey: HASH_KEY,
    filePath: "OB01_SOC_SPESS_VIC_testplan.xlsx",
    s3Key: HASH_KEY,
    signedUrl: `${window.location.origin}${HASH_URL}`,
  });
});

test("MarkdownContent resolves real filename from session messages even when link label is generic or bare URL", () => {
  const messages: Message[] = [
    {
      id: "m-user",
      role: "user",
      content: "参考附件",
      timestamp: new Date(),
      attachments: [
        {
          id: "att-1",
          key: UPLOAD_HASH_KEY,
          url: UPLOAD_HASH_URL,
          name: "OB01_SOC_SPE_PERI_CSR_testplan.xlsx",
          type: "document",
          mimeType:
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          size: 13500,
        },
      ],
    },
    {
      id: "m-assistant",
      role: "assistant",
      content: "",
      timestamp: new Date(),
      parts: [
        {
          type: "tool",
          id: "t1",
          name: "reveal_file",
          args: { file_path: "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx" },
          success: true,
          result: JSON.stringify({
            key: HASH_KEY,
            url: HASH_URL,
            name: "OB01_SOC_SPESS_VIC_testplan.xlsx",
            type: "document",
            mime_type:
              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            size: 14200,
            _meta: { path: "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx" },
          }),
        },
      ],
    },
  ];

  render(
    <SessionImageGalleryProvider messages={messages}>
      <MarkdownContent
        content={`[点击查看结果](${HASH_URL}) 和 [参考附件](${UPLOAD_HASH_URL})`}
      />
    </SessionImageGalleryProvider>,
  );

  fireEvent.click(screen.getByRole("link", { name: "点击查看结果" }));
  expect(getActiveRevealPreviewState()?.request).toMatchObject({
    kind: "file",
    previewKey: HASH_KEY,
    filePath: "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx",
    s3Key: HASH_KEY,
    fileSize: 14200,
  });

  fireEvent.click(screen.getByRole("link", { name: "参考附件" }));
  expect(getActiveRevealPreviewState()?.request).toMatchObject({
    kind: "file",
    previewKey: UPLOAD_HASH_KEY,
    filePath: "OB01_SOC_SPE_PERI_CSR_testplan.xlsx",
    s3Key: UPLOAD_HASH_KEY,
    fileSize: 13500,
  });
});

test("useRevealPreview capture-phase click uses link label and session metadata without opening hash-named duplicate tabs", () => {
  const messages: Message[] = [
    {
      id: "m1",
      role: "assistant",
      content: "",
      timestamp: new Date(),
      parts: [
        {
          type: "tool",
          id: "t1",
          name: "reveal_file",
          args: { file_path: "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx" },
          success: true,
          result: JSON.stringify({
            key: HASH_KEY,
            url: HASH_URL,
            name: "OB01_SOC_SPESS_VIC_testplan.xlsx",
            type: "document",
            mime_type:
              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            size: 14200,
            _meta: { path: "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx" },
          }),
        },
      ],
    },
  ];

  function ChatHarness() {
    const ref = useRef<HTMLDivElement | null>(null);
    useRevealPreview(messages, ref, vi.fn(), true, "session-1");
    return (
      <div ref={ref}>
        <a href={HASH_URL}>OB01_SOC_SPESS_VIC_testplan.xlsx</a>
        <a href={HASH_URL}>查看交付文件</a>
      </div>
    );
  }

  render(<ChatHarness />);

  fireEvent.click(
    screen.getByRole("link", { name: "OB01_SOC_SPESS_VIC_testplan.xlsx" }),
  );
  expect(getActiveRevealPreviewState()?.request).toMatchObject({
    kind: "file",
    previewKey: HASH_KEY,
    filePath: "OB01_SOC_SPESS_VIC_testplan.xlsx",
    s3Key: HASH_KEY,
  });

  fireEvent.click(screen.getByRole("link", { name: "查看交付文件" }));
  expect(getActiveRevealPreviewState()?.request).toMatchObject({
    kind: "file",
    previewKey: HASH_KEY,
    filePath: "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx",
    s3Key: HASH_KEY,
  });
  // Clicking both links for the same file keeps a single tab instead of duplicates
  expect(getRevealPreviewTabs()).toHaveLength(1);
});

test("collectRevealArtifacts prefers real name over URL _meta.path and strips query tokens", () => {
  const artifacts = collectRevealArtifacts([
    {
      type: "tool",
      id: "t-echo",
      name: "reveal_file",
      args: {},
      success: true,
      result: JSON.stringify({
        key: HASH_URL,
        url: `${HASH_URL}?file_token=abc`,
        name: "OB01_SOC_SPESS_VIC_testplan.xlsx",
        type: "document",
        mime_type:
          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size: 1024,
        _meta: {
          path: `https://app.example.com${HASH_URL}?file_token=abc`,
          source: "remote_url",
        },
      }),
    },
  ]);

  expect(artifacts).toHaveLength(1);
  expect(artifacts[0]).toMatchObject({
    kind: "file",
    name: "OB01_SOC_SPESS_VIC_testplan.xlsx",
  });
});

test("DocumentPreview heals an opaque hash filename from signed-url metadata and X-Lambchat-Filename header", async () => {
  localStorage.setItem("access_token", `acct-${Math.random()}`);
  const textKey =
    "revealed_files/0123456789abcdef0123456789abcdef/231aca5a34b5dc6bee3be46340d7e1dbf2f02ff505d82f655ff6fcbe9345d79c-1e86d1bc52f2.txt";
  const textUrl = `/api/upload/file/${textKey}`;

  vi.mocked(authenticatedRequest).mockResolvedValue(
    new Response(
      JSON.stringify({
        key: textKey,
        url: `${textUrl}?file_token=cap-1`,
        filename: "OB01_VIC_notes.txt",
      }),
    ),
  );
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response("hello notes", {
        status: 200,
        headers: { "content-type": "text/plain; charset=utf-8" },
      }),
    ),
  );

  render(
    <DocumentPreview
      path={textKey.split("/").pop()!}
      s3Key={textKey}
      signedUrl={textUrl}
      onClose={vi.fn()}
    />,
  );

  await waitFor(() => {
    expect(screen.getByTitle("OB01_VIC_notes.txt")).toBeTruthy();
  });
});

test("DocumentPreview heals an opaque hash filename from X-Lambchat-Filename response header on shared links", async () => {
  const textKey =
    "revealed_files/0123456789abcdef0123456789abcdef/999aca5a34b5dc6bee3be46340d7e1dbf2f02ff505d82f655ff6fcbe9345d79c-1e86d1bc52f2.txt";
  const sharedUrl = `/api/upload/file/${textKey}?file_token=shared-token`;

  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response("shared notes", {
        status: 200,
        headers: {
          "content-type": "text/plain; charset=utf-8",
          "x-lambchat-filename": encodeURIComponent("共享文档（终版）.txt"),
        },
      }),
    ),
  );

  render(
    <DocumentPreview
      path={textKey.split("/").pop()!}
      signedUrl={sharedUrl}
      onClose={vi.fn()}
    />,
  );

  await waitFor(() => {
    expect(screen.getByTitle("共享文档（终版）.txt")).toBeTruthy();
  });
});
