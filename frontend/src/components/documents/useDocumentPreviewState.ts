import toast from "react-hot-toast";
import { isShellAvailable } from "../../services/tauri/sandboxShell";
import { downloadBlob } from "../common/viewerDownload";
import {
  useState,
  useEffect,
  useMemo,
  useRef,
  useCallback,
  type ReactNode,
} from "react";
import { useTranslation } from "react-i18next";
import {
  getCachedUploadFileName,
  resolveUploadFileUrl,
} from "../../services/api/uploadFileUrl";
import { uploadApi } from "../../services/api";
import {
  buildUploadProxyUrl,
  buildUploadProxyUrlFromKey,
  getFullUrl,
} from "../../services/api/config";
import {
  fetchDocumentArrayBuffer,
  fetchDocumentText,
  fetchUploadFile,
} from "./documentFetchCache";
import {
  extractBaseFileName,
  getFileExtension,
  isOpaqueStorageFileName,
  isBinaryFile,
  isImageFile,
  isPdfFile,
  isWordPreviewFile,
  isLegacyDocFile,
  isExcelFile,
  isPptFile,
  isCadFile,
  isDxfFile,
  isDwgFile,
  isHtmlFile,
  isCodeFile,
  isMarkdownFile,
  isExcalidrawFile,
  isVideoFile,
  isAudioFile,
  getFileTypeInfo,
  detectLanguage,
} from "./utils";
import { useClipboardCopy } from "../../hooks/useClipboardCopy";
import {
  isProjectPreviewFullscreen,
  requestProjectPreviewFullscreen,
} from "../chat/ChatMessage/items/projectPreviewFullscreen";

export interface DocumentPreviewProps {
  path: string;
  /** Render inside an existing browser instead of registering another panel. */
  embedded?: boolean;
  content?: string;
  s3Key?: string;
  signedUrl?: string;
  fileSize?: number;
  imageUrl?: string;
  mimeType?: string;
  initialLine?: number;
  onClose: () => void;
  onUserInteraction?: () => void;
  registryKey?: string;
  onBack?: () => void;
  mobileFillViewport?: boolean;
  automatic?: boolean;
  footer?: ReactNode;
}

export function useDocumentPreviewState(props: DocumentPreviewProps) {
  const [isDownloading, setIsDownloading] = useState(false);
  const {
    path,
    content,
    s3Key,
    signedUrl,
    fileSize,
    imageUrl: externalImageUrl,
    mimeType,
    onBack,
  } = props;

  const { t } = useTranslation();

  const effectiveOnBack = onBack;

  // Data state
  const [data, setData] = useState<{ content: string; path: string } | null>(
    null,
  );
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const {
    copied,
    copying,
    failed: copyFailed,
    copy: handleCopy,
  } = useClipboardCopy(data?.content || "");
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [pdfUrl, setPdfUrl] = useState<string | null>(null);
  const [pptUrl, setPptUrl] = useState<string | null>(null);
  const [pptxBuffer, setPptxBuffer] = useState<ArrayBuffer | null>(null);
  const [cadUrl, setCadUrl] = useState<string | null>(null);
  const [cadKind, setCadKind] = useState<"dxf" | "dwg" | null>(null);
  const [htmlUrl, setHtmlUrl] = useState<string | null>(null);
  const [htmlContent, setHtmlContent] = useState<string>("");
  const [videoUrl, setVideoUrl] = useState<string | null>(null);
  const [audioUrl, setAudioUrl] = useState<string | null>(null);
  const [docUrl, setDocUrl] = useState<string | null>(null);
  const [arrayBuffer, setArrayBuffer] = useState<ArrayBuffer | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const isFullscreenRef = useRef(false);
  // Keep ref in sync for use in callbacks without stale closures
  useEffect(() => {
    isFullscreenRef.current = isFullscreen;
  }, [isFullscreen]);

  const panelRef = useRef<HTMLDivElement | null>(null);

  // Sync with browser Fullscreen API (targets the panel element)
  useEffect(() => {
    const syncFullscreenState = () => {
      setIsFullscreen(
        isProjectPreviewFullscreen({ element: panelRef.current }),
      );
    };
    syncFullscreenState();
    document.addEventListener("fullscreenchange", syncFullscreenState);
    return () =>
      document.removeEventListener("fullscreenchange", syncFullscreenState);
  }, []);

  const handleFullscreenToggle = useCallback(() => {
    if (document.fullscreenElement) {
      // Browser is fullscreen — exit
      document.exitFullscreen?.().catch(() => {});
    } else if (isFullscreenRef.current) {
      // CSS-only fullscreen — exit
      setIsFullscreen(false);
    } else {
      // Enter fullscreen — try browser API first, fall back to CSS-only
      void requestProjectPreviewFullscreen({ element: panelRef.current }).then(
        (entered) => {
          if (!entered) setIsFullscreen(true);
        },
      );
    }
  }, []);

  const exitFullscreen = useCallback(() => {
    if (document.fullscreenElement) {
      document.exitFullscreen?.().catch(() => {});
    } else {
      setIsFullscreen(false);
    }
  }, []);
  const [showImageViewer, setShowImageViewer] = useState(false);
  const [excalidrawData, setExcalidrawData] = useState<string>("");
  const [viewSource, setViewSource] = useState(false);
  const [viewMode, setViewMode] = useState<"center" | "sidebar">("sidebar");
  const [resolvedUrl, setResolvedUrl] = useState<string | null>(null);
  const [isMobile, setIsMobile] = useState(() => window.innerWidth < 640);
  const toolbarRef = useRef<HTMLDivElement>(null);
  const retryLoad = useCallback(() => {
    setLoadAttempt((attempt) => attempt + 1);
    toolbarRef.current?.querySelector<HTMLButtonElement>("button")?.focus();
  }, []);

  // Mobile detection
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 639px)");
    setIsMobile(mq.matches);
    const handler = (e: MediaQueryListEvent) => setIsMobile(e.matches);
    mq.addEventListener("change", handler);
    return () => mq.removeEventListener("change", handler);
  }, []);

  // File type detection
  const baseFileName = extractBaseFileName(path) || path;
  const needsDisplayNameHealing =
    isOpaqueStorageFileName(baseFileName) || !getFileExtension(baseFileName);
  const [resolvedFileName, setResolvedFileName] = useState<string | null>(
    () => {
      if (!needsDisplayNameHealing) return null;
      const cached =
        getCachedUploadFileName(signedUrl) ||
        (s3Key ? getCachedUploadFileName(s3Key) : null);
      return cached && !isOpaqueStorageFileName(cached) ? cached : null;
    },
  );
  const fileName =
    (needsDisplayNameHealing && resolvedFileName) || baseFileName;
  const ext = getFileExtension(fileName);
  const binaryFile = isBinaryFile(ext);
  const imageFile = isImageFile(ext);
  const pdfFile = isPdfFile(ext);
  const wordPreviewFile = isWordPreviewFile(ext);
  const legacyDocFile = isLegacyDocFile(ext);
  const excelFile = isExcelFile(ext);
  const pptFile = isPptFile(ext);
  const cadFile = isCadFile(ext);
  const dxfFile = isDxfFile(ext);
  const dwgFile = isDwgFile(ext);
  const htmlFile = isHtmlFile(ext);
  const codeFile = isCodeFile(ext);
  const markdownFile = isMarkdownFile(fileName);
  const excalidrawFile = isExcalidrawFile(ext);
  const videoFile = isVideoFile(ext) && !codeFile;
  const audioFile = isAudioFile(ext);

  // MIME-based fallback
  const mime = mimeType?.split(";", 1)[0].trim().toLowerCase();
  const textMime =
    !!mime?.startsWith("text/") ||
    /^(application\/(?:[\w.+-]+\+)?(?:json|xml)|application\/x-ndjson)$/.test(
      mime || "",
    );
  const resolvedImageFile = imageFile || !!mime?.startsWith("image/");
  const resolvedVideoFile = videoFile || !!mime?.startsWith("video/");
  const resolvedAudioFile = audioFile || !!mime?.startsWith("audio/");
  const resolvedPdfFile = pdfFile || mime === "application/pdf";
  const resolvedBinaryFile =
    binaryFile && !textMime && !resolvedVideoFile && !resolvedAudioFile;
  const hasSupportedPreview =
    textMime ||
    resolvedImageFile ||
    resolvedVideoFile ||
    resolvedAudioFile ||
    resolvedPdfFile ||
    cadFile ||
    pptFile ||
    htmlFile ||
    wordPreviewFile ||
    excelFile ||
    excalidrawFile ||
    markdownFile ||
    codeFile;
  const unsupportedPreviewFile = !hasSupportedPreview && !resolvedBinaryFile;

  // Memoized values
  const language = useMemo(() => detectLanguage(fileName), [fileName]);

  const hasTextContent = useMemo(() => {
    return !!(
      data?.content &&
      !unsupportedPreviewFile &&
      !resolvedBinaryFile &&
      !excelFile &&
      !pptFile &&
      !cadFile &&
      !htmlFile &&
      !excalidrawFile
    );
  }, [
    data?.content,
    unsupportedPreviewFile,
    resolvedBinaryFile,
    excelFile,
    pptFile,
    cadFile,
    htmlFile,
    excalidrawFile,
  ]);

  const displaySize = useMemo(() => {
    if (!hasTextContent && fileSize) {
      return fileSize;
    }
    return data?.content?.length || 0;
  }, [hasTextContent, fileSize, data?.content]);

  // Content loading
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    setData(null);
    setDocUrl(null);
    setImageUrl(null);
    setPdfUrl(null);
    setPptUrl(null);
    setPptxBuffer(null);
    setCadUrl(null);
    setCadKind(null);
    setHtmlUrl(null);
    setHtmlContent("");
    setVideoUrl(null);
    setAudioUrl(null);
    setArrayBuffer(null);
    setExcalidrawData("");
    setResolvedUrl(null);
    const initialCachedName = needsDisplayNameHealing
      ? getCachedUploadFileName(signedUrl) ||
        (s3Key ? getCachedUploadFileName(s3Key) : null)
      : null;
    setResolvedFileName(
      initialCachedName && !isOpaqueStorageFileName(initialCachedName)
        ? initialCachedName
        : null,
    );

    const syncHealedFileName = (sourceUrl?: string | null) => {
      if (!needsDisplayNameHealing) return;
      const healed =
        getCachedUploadFileName(sourceUrl || undefined) ||
        getCachedUploadFileName(signedUrl) ||
        (s3Key ? getCachedUploadFileName(s3Key) : null);
      if (healed && !isOpaqueStorageFileName(healed)) {
        setResolvedFileName((current) => (current === healed ? current : healed));
      }
    };

    const loadContent = async () => {
      if (externalImageUrl) {
        setImageUrl(externalImageUrl);
        setData({ content: "", path });
        setLoading(false);
        return;
      }

      if (content !== undefined && !(pptFile && (s3Key || signedUrl))) {
        if (unsupportedPreviewFile) {
          setData({ content, path });
          setLoading(false);
          return;
        }

        if (dxfFile) {
          const blob = new Blob([content], { type: "text/plain" });
          const url = URL.createObjectURL(blob);
          setCadUrl(url);
          setCadKind("dxf");
          setData({ content: "", path });
          setLoading(false);
          return;
        }

        if (dwgFile) {
          setCadKind("dwg");
          setData({ content: "", path });
          setLoading(false);
          return;
        }

        if (htmlFile) {
          const blob = new Blob([content], { type: "text/html" });
          const url = URL.createObjectURL(blob);
          setHtmlUrl(url);
          setHtmlContent(content);
          setData({ content: "", path });
        } else {
          setData({ content, path });
        }
        setLoading(false);
        return;
      }

      if (s3Key || signedUrl) {
        try {
          const resolvedSignedUrl = getFullUrl(signedUrl) || signedUrl;
          let url =
            (resolvedImageFile &&
            s3Key &&
            !resolvedSignedUrl?.includes("file_token=")
              ? buildUploadProxyUrlFromKey(s3Key)
              : resolvedSignedUrl) ||
            (s3Key
              ? buildUploadProxyUrlFromKey(s3Key) ||
                (await uploadApi.getSignedUrl(s3Key))
              : null);

          if (cancelled) return;

          if (!url) {
            throw new Error("No URL available");
          }

          if (!resolvedImageFile) url = await resolveUploadFileUrl(url);
          if (cancelled) return;
          setResolvedUrl(url);
          syncHealedFileName(url);

          if (resolvedImageFile) {
            setImageUrl(url);
            setData({ content: "", path });
            setLoading(false);
            return;
          }
          const readUrl = buildUploadProxyUrl(url) || url;

          if (resolvedPdfFile) {
            const buffer = await fetchDocumentArrayBuffer(readUrl);
            if (cancelled) return;
            syncHealedFileName(readUrl);
            const blob = new Blob([buffer], { type: "application/pdf" });
            const previewUrl = URL.createObjectURL(blob);
            setPdfUrl(previewUrl);
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (resolvedVideoFile) {
            setVideoUrl(url);
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (resolvedAudioFile) {
            setAudioUrl(url);
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (cadFile) {
            // dxf-viewer 内部裸 fetch 该 URL——先经代理兜底取 blob，OSS 不可达也能渲染
            const cadBuffer = await fetchDocumentArrayBuffer(readUrl);
            if (cancelled) return;
            syncHealedFileName(readUrl);
            setCadUrl(URL.createObjectURL(new Blob([cadBuffer])));
            setCadKind(dxfFile ? "dxf" : "dwg");
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (pptFile) {
            const buffer = await fetchDocumentArrayBuffer(readUrl);
            if (cancelled) return;
            syncHealedFileName(readUrl);
            setPptxBuffer(buffer);
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (htmlFile) {
            const text = await fetchDocumentText(readUrl);
            if (cancelled) return;
            syncHealedFileName(readUrl);
            setHtmlUrl(url);
            setHtmlContent(text);
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (excalidrawFile) {
            const text = await fetchDocumentText(readUrl);
            if (cancelled) return;
            syncHealedFileName(readUrl);
            setExcalidrawData(text);
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (legacyDocFile) {
            setDocUrl(url);
            setData({ content: "", path });
            setLoading(false);
            return;
          }

          if (resolvedBinaryFile) {
            setData({ content: "", path });
          } else if (unsupportedPreviewFile) {
            setData({ content: "", path });
          } else if (wordPreviewFile || excelFile) {
            const buffer = await fetchDocumentArrayBuffer(readUrl);
            if (cancelled) return;
            syncHealedFileName(readUrl);
            setArrayBuffer(buffer);
            setData({ content: "", path });
          } else {
            const text = await fetchDocumentText(readUrl);
            if (cancelled) return;
            syncHealedFileName(readUrl);
            setData({ content: text, path });
          }
          setLoading(false);
        } catch (err) {
          if (cancelled) return;
          console.error("Failed to load file from S3:", err);
          setError(t("documents.failedToLoadFromS3", "从存储加载文件失败"));
          setLoading(false);
        }
        return;
      }

      setError(t("documents.noContent", "文件内容不可用"));
      setLoading(false);
    };

    loadContent();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    path,
    ext,
    content,
    s3Key,
    signedUrl,
    externalImageUrl,
    mimeType,
    loadAttempt,
  ]);

  // Blob URL cleanup
  useEffect(() => {
    return () => {
      if (htmlUrl?.startsWith("blob:")) {
        URL.revokeObjectURL(htmlUrl);
      }
      if (cadUrl?.startsWith("blob:")) {
        URL.revokeObjectURL(cadUrl);
      }
      if (pdfUrl?.startsWith("blob:")) {
        URL.revokeObjectURL(pdfUrl);
      }
      if (imageUrl?.startsWith("blob:")) {
        URL.revokeObjectURL(imageUrl);
      }
    };
  }, [cadUrl, htmlUrl, pdfUrl, imageUrl]);

  // Action handlers
  const handleDownload = async () => {
    if (isDownloading) return;
    setIsDownloading(true);
    try {
      const downloadUrl =
        getFullUrl(signedUrl) ||
        getFullUrl(resolvedUrl) ||
        getFullUrl(externalImageUrl) ||
        buildUploadProxyUrlFromKey(s3Key);
      if (downloadUrl) {
        try {
          const response = await fetchUploadFile(
            buildUploadProxyUrl(downloadUrl, undefined, { force: true }) ||
              downloadUrl,
          );
          const downloadName =
            (isOpaqueStorageFileName(fileName)
              ? getCachedUploadFileName(response.url || downloadUrl) ||
                getCachedUploadFileName(downloadUrl) ||
                (s3Key ? getCachedUploadFileName(s3Key) : null)
              : null) || fileName;
          await downloadBlob(await response.blob(), downloadName);
        } catch {
          if (isShellAvailable()) {
            toast.error(t("chat.message.downloadFailed"));
            return;
          }
          try {
            window.open(
              await resolveUploadFileUrl(downloadUrl),
              "_blank",
              "noopener,noreferrer",
            );
          } catch {
            setError(t("documents.failedToLoadFromS3", "从存储加载文件失败"));
          }
        }
        return;
      }

      if (data?.content !== undefined) {
        await downloadBlob(
          new Blob([data.content], { type: "text/plain" }),
          fileName,
        );
      }
    } finally {
      setIsDownloading(false);
    }
  };

  // Computed values
  const fileInfo = getFileTypeInfo(fileName, mimeType);
  const Icon = fileInfo.icon;
  const isSidebar = viewMode === "sidebar";

  return {
    // Props
    path,
    initialLine: props.initialLine,
    onClose: props.onClose,
    onUserInteraction: props.onUserInteraction,
    registryKey: props.registryKey,
    mobileFillViewport: props.mobileFillViewport,
    automatic: props.automatic,
    footer: props.footer,
    s3Key,
    signedUrl,
    externalImageUrl,

    // Translation
    t,

    // Data state
    data,
    loading,
    error,
    copied,
    copying,
    copyFailed,
    imageUrl,
    pdfUrl,
    pptUrl,
    pptxBuffer,
    cadUrl,
    cadKind,
    htmlUrl,
    htmlContent,
    videoUrl,
    audioUrl,
    docUrl,
    arrayBuffer,
    excalidrawData,
    resolvedUrl,
    showImageViewer,
    viewSource,
    viewMode,
    isFullscreen,
    isMobile,

    // File type flags
    fileName,
    ext,
    codeFile,
    markdownFile,
    htmlFile,
    cadFile,
    pptFile,
    excelFile,
    wordPreviewFile,
    legacyDocFile,
    excalidrawFile,
    resolvedImageFile,
    resolvedVideoFile,
    resolvedAudioFile,
    resolvedPdfFile,
    resolvedBinaryFile,
    unsupportedPreviewFile,
    hasTextContent,

    // Computed
    language,
    displaySize,
    fileInfo,
    Icon,
    isSidebar,

    // Handlers
    effectiveOnBack,
    handleCopy,
    handleDownload,
    isDownloading,
    retryLoad: s3Key || signedUrl ? retryLoad : undefined,

    // Setters
    setShowImageViewer,
    setViewSource,
    setViewMode,
    handleFullscreenToggle,
    exitFullscreen,

    // Refs
    toolbarRef,
    panelRef,

    // Props for conditional checks
    fileSize,
  };
}

export type DocumentPreviewState = ReturnType<typeof useDocumentPreviewState>;
