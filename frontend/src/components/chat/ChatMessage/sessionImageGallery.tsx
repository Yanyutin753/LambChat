import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import type { Message, MessagePart, ToolPart } from "../../../types";
import { getFullUrl } from "../../../services/api/config";
import { isImageFile } from "../../documents/utils";
import { ImageViewer } from "../../common/ImageViewer";
import {
  resolveImageListNavigation,
  type ImageListEntry,
} from "../../common/imageListNavigation";
import {
  extractGeneratedImageResults,
  fileNameFromUrl,
} from "./items/toolImageResults";
import {
  KnownSessionFilesContext,
  findKnownSessionFile,
} from "./knownSessionFiles";

export interface SessionImageGalleryItem {
  id: string;
  src: string;
  alt?: string;
  group: SessionImageGalleryGroup;
}

export type SessionImageGalleryGroup = "conversation" | "reveal-file";

export interface SessionImageGalleryOpenOptions {
  group?: SessionImageGalleryGroup;
  /**
   * 当前卡片内的图片列表：被点击的图片没有被会话画廊收录时（如搜索结果图），
   * 灯箱退而在这组图片里翻页，而不是退化成单图。
   */
  siblings?: readonly ImageListEntry[];
}

interface SessionImageGalleryContextValue {
  openImage: (
    src: string,
    alt?: string,
    options?: SessionImageGalleryOpenOptions,
  ) => void;
}

const SessionImageGalleryContext =
  createContext<SessionImageGalleryContextValue | null>(null);

function resolveImageSrc(src: string | undefined | null): string | null {
  if (!src) return null;
  return getFullUrl(src) || src;
}

function getExtension(nameOrUrl: string): string {
  const clean = nameOrUrl.split("?")[0].split("#")[0];
  return clean.split(".").pop()?.toLowerCase() || "";
}

function parseJsonishResult(
  result: string | Record<string, unknown> | undefined,
): Record<string, unknown> | null {
  if (!result) return null;
  if (typeof result === "object") return result;

  try {
    let jsonStr = result;
    const contentMatch = result.match(/content='(.+?)'(\s|$)/);
    if (contentMatch) jsonStr = contentMatch[1].replace(/\\'/g, "'");
    return JSON.parse(jsonStr) as Record<string, unknown>;
  } catch {
    return null;
  }
}

function collectMarkdownImages(
  content: string | undefined,
  idPrefix: string,
): SessionImageGalleryItem[] {
  if (!content) return [];

  const items: SessionImageGalleryItem[] = [];
  const markdownImagePattern = /!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g;
  for (const match of content.matchAll(markdownImagePattern)) {
    const src = resolveImageSrc(match[2]);
    if (!src) continue;
    items.push({
      id: `${idPrefix}:image:${items.length}`,
      src,
      alt: match[1] || undefined,
      group: "conversation",
    });
  }

  const htmlImagePattern = /<img\b[^>]*\bsrc=["']([^"']+)["'][^>]*>/gi;
  for (const match of content.matchAll(htmlImagePattern)) {
    const src = resolveImageSrc(match[1]);
    if (!src) continue;
    items.push({
      id: `${idPrefix}:html-image:${items.length}`,
      src,
      group: "conversation",
    });
  }

  return items;
}

function collectRevealFileImage(
  part: ToolPart,
  idPrefix: string,
): SessionImageGalleryItem | null {
  if (part.name !== "reveal_file" || part.success !== true) return null;
  const parsed = parseJsonishResult(part.result);
  if (!parsed) return null;

  if (typeof parsed.url === "string") {
    const type = typeof parsed.type === "string" ? parsed.type : "";
    const mimeType = typeof parsed.mimeType === "string" ? parsed.mimeType : "";
    const name = typeof parsed.name === "string" ? parsed.name : "";
    const isImage =
      type === "image" ||
      mimeType.startsWith("image/") ||
      isImageFile(getExtension(name || parsed.url));
    const src = resolveImageSrc(parsed.url);
    if (isImage && src) {
      return {
        id: `${idPrefix}:reveal-file`,
        src,
        alt: name || undefined,
        group: "reveal-file",
      };
    }
  }

  if (parsed.type === "file_reveal" && typeof parsed.file === "object") {
    const file = parsed.file as Record<string, unknown>;
    const path = typeof file.path === "string" ? file.path : "";
    const s3Url = typeof file.s3_url === "string" ? file.s3_url : "";
    const src = resolveImageSrc(s3Url);
    if (src && isImageFile(getExtension(path || s3Url))) {
      return {
        id: `${idPrefix}:reveal-file`,
        src,
        alt: path.split("/").pop() || undefined,
        group: "reveal-file",
      };
    }
  }

  return null;
}

function collectGeneratedImageResults(
  part: ToolPart,
  idPrefix: string,
): SessionImageGalleryItem[] {
  if (part.name !== "image_generate" || part.success !== true) return [];

  const parsed = parseJsonishResult(part.result);
  return extractGeneratedImageResults(parsed).map((image, index) => ({
    id: `${idPrefix}:generated-image:${index}`,
    src: image.url,
    alt: image.name,
    group: "conversation",
  }));
}

// 工具参数里的图片（识图输入、生图参考图）：缩略图在结果到达前就已渲染，
// 所以不看 success，否则进行中/失败的卡片点开只能看单图
const TOOL_INPUT_IMAGE_ARGS: Record<string, string> = {
  image_analysis: "image_urls",
  image_generate: "input_images",
};

function collectToolInputImages(
  part: ToolPart,
  idPrefix: string,
): SessionImageGalleryItem[] {
  const argKey = TOOL_INPUT_IMAGE_ARGS[part.name];
  if (!argKey) return [];

  const raw = part.args?.[argKey];
  const urls = Array.isArray(raw)
    ? raw.filter((url): url is string => typeof url === "string")
    : typeof raw === "string"
      ? [raw]
      : [];

  return urls.flatMap((url, index) => {
    const src = resolveImageSrc(url);
    if (!src) return [];
    return [
      {
        id: `${idPrefix}:input-image:${index}`,
        src,
        alt: fileNameFromUrl(url),
        group: "conversation" as const,
      },
    ];
  });
}

function collectPartImages(
  part: MessagePart,
  idPrefix: string,
): SessionImageGalleryItem[] {
  if (part.type === "text" || part.type === "summary") {
    return collectMarkdownImages(part.content, idPrefix);
  }

  if (part.type === "tool") {
    const revealImage = collectRevealFileImage(part, idPrefix);
    return [
      ...collectToolInputImages(part, idPrefix),
      ...(revealImage ? [revealImage] : []),
      ...collectGeneratedImageResults(part, idPrefix),
    ];
  }

  if (part.type === "subagent") {
    return [
      ...collectMarkdownImages(part.input, `${idPrefix}:input`),
      ...collectMarkdownImages(part.result, `${idPrefix}:result`),
      ...(part.parts || []).flatMap((child, index) =>
        collectPartImages(child, `${idPrefix}:part:${index}`),
      ),
    ];
  }

  return [];
}

function dedupeSessionImageGalleryItems(
  items: SessionImageGalleryItem[],
): SessionImageGalleryItem[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    const key = `${item.group}:${item.src}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function collectMessageGalleryItems(
  message: Message,
): SessionImageGalleryItem[] {
  const attachmentItems = (message.attachments || []).flatMap(
    (attachment): SessionImageGalleryItem[] => {
      const isImage =
        attachment.type === "image" ||
        attachment.mimeType?.startsWith("image/");
      const src = resolveImageSrc(attachment.url);
      if (!isImage || !src) return [];
      return [
        {
          id: `${message.id}:attachment:${attachment.id}`,
          src,
          alt: attachment.name,
          group: "conversation",
        },
      ];
    },
  );

  const contentItems = collectMarkdownImages(
    message.content,
    `${message.id}:content`,
  );
  const partItems = (message.parts || []).flatMap((part, index) =>
    collectPartImages(part, `${message.id}:part:${index}`),
  );

  return [...attachmentItems, ...contentItems, ...partItems];
}

// 消息对象不可变替换：未变消息保持引用，按引用缓存可跳过对历史消息的
// markdown 图片正则与工具结果 JSON.parse 重扫（流式期间每次 chunk 都会重算）
const messageGalleryItemsCache = new WeakMap<
  Message,
  SessionImageGalleryItem[]
>();

// eslint-disable-next-line react-refresh/only-export-components
export function collectSessionImageGalleryItems(
  messages: Message[],
): SessionImageGalleryItem[] {
  const items = messages.flatMap((message) => {
    let cached = messageGalleryItemsCache.get(message);
    if (!cached) {
      cached = collectMessageGalleryItems(message);
      messageGalleryItemsCache.set(message, cached);
    }
    return cached;
  });

  return dedupeSessionImageGalleryItems(items);
}

export function useSessionImageGallery(): SessionImageGalleryContextValue | null {
  return useContext(SessionImageGalleryContext);
}

interface ActiveGalleryImage extends SessionImageGalleryItem {
  siblings?: SessionImageGalleryItem[];
}

export function SessionImageGalleryProvider({
  messages,
  children,
}: {
  messages: Message[];
  children: ReactNode;
}) {
  const items = useMemo(
    () => collectSessionImageGalleryItems(messages),
    [messages],
  );
  const [activeImage, setActiveImage] = useState<ActiveGalleryImage | null>(
    null,
  );
  const galleryItems = activeImage
    ? items.filter((item) => item.group === activeImage.group)
    : [];
  // 优先在会话画廊里跨消息翻页；该图未被收录但卡片给了同组图片时，在卡片内翻页
  const sessionNavigation = resolveImageListNavigation(
    galleryItems,
    activeImage?.src,
  );
  const navigation =
    sessionNavigation.index < 0 && activeImage?.siblings?.length
      ? resolveImageListNavigation(activeImage.siblings, activeImage.src)
      : sessionNavigation;
  const currentItem = navigation.current ?? activeImage;
  const goTo = (item: SessionImageGalleryItem | null) => {
    if (item) setActiveImage({ ...item, siblings: activeImage?.siblings });
  };

  const openImage = useCallback(
    (src: string, alt?: string, options?: SessionImageGalleryOpenOptions) => {
      const resolvedSrc = resolveImageSrc(src);
      if (!resolvedSrc) return;
      const group = options?.group || "conversation";
      const siblings = options?.siblings?.flatMap((sibling, index) => {
        const siblingSrc = resolveImageSrc(sibling.src);
        if (!siblingSrc) return [];
        return [
          { id: `sibling:${index}`, src: siblingSrc, alt: sibling.alt, group },
        ];
      });
      setActiveImage({
        id: `ad-hoc:${resolvedSrc}`,
        src: resolvedSrc,
        alt,
        group,
        siblings,
      });
    },
    [],
  );

  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  const resolveKnownFile = useCallback(
    (href: string) => findKnownSessionFile(messagesRef.current, href),
    [],
  );

  const value = useMemo(() => ({ openImage }), [openImage]);

  return (
    <KnownSessionFilesContext.Provider value={resolveKnownFile}>
      <SessionImageGalleryContext.Provider value={value}>
        {children}
        {currentItem && (
          <ImageViewer
            src={currentItem.src}
            alt={currentItem.alt || ""}
            isOpen={!!currentItem}
            onClose={() => setActiveImage(null)}
            onPrevious={() => goTo(navigation.previous)}
            onNext={() => goTo(navigation.next)}
            hasPrevious={!!navigation.previous}
            hasNext={!!navigation.next}
            positionLabel={navigation.positionLabel}
          />
        )}
      </SessionImageGalleryContext.Provider>
    </KnownSessionFilesContext.Provider>
  );
}
