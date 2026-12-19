import { createContext, useContext } from "react";
import type { Message } from "../../../types";
import { getFullUrl } from "../../../services/api/config";
import {
  getCachedUploadFileName,
  getOwnUploadFileUrl,
} from "../../../services/api/uploadFileUrl";
import {
  extractBaseFileName,
  getFileLinkInfo,
  isOpaqueStorageFileName,
  safeDecodeURIComponent,
} from "../../documents/utils";
import type { RevealPreviewRequest } from "./items/revealPreviewData";
import { collectRevealArtifacts } from "./revealArtifacts";

const UPLOAD_FILE_PREFIX = "/api/upload/file/";

export interface KnownSessionFile {
  filePath: string;
  name: string;
  s3Key?: string;
  fileSize?: number;
  mimeType?: string;
}

export type KnownSessionFileResolver = (
  href: string,
) => KnownSessionFile | null;

export const KnownSessionFilesContext =
  createContext<KnownSessionFileResolver | null>(null);

export function useResolveKnownSessionFile(): KnownSessionFileResolver | null {
  return useContext(KnownSessionFilesContext);
}

export function extractUploadKeyFromUrl(source?: string): string | null {
  const url = getOwnUploadFileUrl(source);
  if (!url) return null;
  const key = safeDecodeURIComponent(
    url.pathname.slice(UPLOAD_FILE_PREFIX.length),
  ).replace(/^\/+/, "");
  return key || null;
}

function normalizeUrlWithoutQuery(source?: string): string | null {
  if (!source) return null;
  try {
    const origin =
      typeof window === "undefined"
        ? "http://localhost"
        : window.location.origin;
    const url = new URL(getFullUrl(source) || source, origin);
    return `${url.origin}${url.pathname}`;
  } catch {
    return null;
  }
}

export function findKnownSessionFile(
  messages: readonly Message[],
  href: string,
): KnownSessionFile | null {
  if (!href || messages.length === 0) return null;
  const targetKey = extractUploadKeyFromUrl(href);
  const targetUrl = normalizeUrlWithoutQuery(href);
  if (!targetKey && !targetUrl) return null;

  let fallbackMatch: KnownSessionFile | null = null;

  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];

    // 1. Check revealed files / artifacts in message parts
    const artifacts = collectRevealArtifacts(message.parts);
    for (let j = artifacts.length - 1; j >= 0; j--) {
      const artifact = artifacts[j];
      if (artifact.kind !== "file") continue;
      const artKey =
        artifact.preview.s3Key ||
        extractUploadKeyFromUrl(artifact.preview.signedUrl) ||
        extractUploadKeyFromUrl(artifact.path);
      const artUrl = normalizeUrlWithoutQuery(artifact.preview.signedUrl);
      const matched =
        (targetKey && artKey === targetKey) ||
        (targetUrl && artUrl === targetUrl);
      if (!matched) continue;

      const candidatePath =
        artifact.path && !/^https?:\/\//i.test(artifact.path)
          ? artifact.path
          : artifact.name;
      const baseName = extractBaseFileName(candidatePath);
      const candidate: KnownSessionFile = {
        filePath: candidatePath,
        name: baseName || artifact.name,
        s3Key: artKey || undefined,
        fileSize: artifact.fileSize,
      };
      if (baseName && !isOpaqueStorageFileName(baseName)) {
        return candidate;
      }
      if (!fallbackMatch) fallbackMatch = candidate;
    }

    // 2. Check user message attachments
    const attachments = message.attachments;
    if (attachments?.length) {
      for (let j = attachments.length - 1; j >= 0; j--) {
        const att = attachments[j];
        const attKey = att.key || extractUploadKeyFromUrl(att.url);
        const attUrl = normalizeUrlWithoutQuery(att.url);
        const matched =
          (targetKey && attKey === targetKey) ||
          (targetUrl && attUrl === targetUrl);
        if (!matched) continue;

        const baseName = extractBaseFileName(att.name);
        const candidate: KnownSessionFile = {
          filePath: att.name,
          name: baseName || att.name,
          s3Key: attKey || undefined,
          fileSize: att.size,
          mimeType: att.mimeType,
        };
        if (baseName && !isOpaqueStorageFileName(baseName)) {
          return candidate;
        }
        if (!fallbackMatch) fallbackMatch = candidate;
      }
    }
  }

  return fallbackMatch;
}

export function buildFileLinkPreviewRequest({
  href,
  displayName,
  knownFile,
}: {
  href: string;
  displayName?: string;
  knownFile?: KnownSessionFile | null;
}): Extract<RevealPreviewRequest, { kind: "file" }> {
  const fullUrl = getFullUrl(href) || href;
  const s3Key = extractUploadKeyFromUrl(href) || knownFile?.s3Key || undefined;
  const trimmedDisplay = displayName?.trim() || "";
  const isUrlLabel =
    /^https?:\/\//i.test(trimmedDisplay) ||
    trimmedDisplay.startsWith(UPLOAD_FILE_PREFIX) ||
    trimmedDisplay.includes("://");
  const labelInfo =
    trimmedDisplay && !isUrlLabel
      ? getFileLinkInfo("", trimmedDisplay)
      : { isFile: false, fileName: "" };
  const fileLinkInfo = getFileLinkInfo(href, trimmedDisplay);

  let filePath: string;
  if (labelInfo.isFile && !isOpaqueStorageFileName(labelInfo.fileName)) {
    filePath = labelInfo.fileName;
  } else if (
    knownFile &&
    !isOpaqueStorageFileName(extractBaseFileName(knownFile.filePath))
  ) {
    filePath = knownFile.filePath;
  } else if (
    knownFile &&
    !isOpaqueStorageFileName(extractBaseFileName(knownFile.name))
  ) {
    filePath = knownFile.name;
  } else if (
    fileLinkInfo.isFile &&
    !isOpaqueStorageFileName(fileLinkInfo.fileName)
  ) {
    filePath = fileLinkInfo.fileName;
  } else {
    const cachedName =
      getCachedUploadFileName(fullUrl) ||
      (s3Key ? getCachedUploadFileName(s3Key) : null);
    filePath =
      cachedName ||
      fileLinkInfo.fileName ||
      extractBaseFileName(fullUrl) ||
      "file";
  }

  return {
    kind: "file",
    previewKey: s3Key || fullUrl,
    filePath,
    ...(s3Key ? { s3Key } : {}),
    signedUrl: fullUrl,
    ...(knownFile?.fileSize !== undefined
      ? { fileSize: knownFile.fileSize }
      : {}),
  };
}
