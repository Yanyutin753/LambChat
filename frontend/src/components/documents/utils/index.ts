/**
 * File utilities - main entry point
 * Re-exports all file utility functions for backward compatibility
 */

// File type checks
export {
  getFileExtension,
  isBinaryFile,
  isVideoFile,
  isAudioFile,
  isArchiveFile,
  isExecutableFile,
  isImageFile,
  isPdfFile,
  isWordFile,
  isWordPreviewFile,
  isExcelFile,
  isPptFile,
  isPptxFile,
  isLegacyPptFile,
  isLegacyDocFile,
  isCadFile,
  isDxfFile,
  isDwgFile,
  isHtmlFile,
  isPreviewableFile,
  isCodeFile,
  isMarkdownFile,
  shouldShowLanguageBadge,
  isExcalidrawFile,
  isFileLink,
  getFileLinkInfo,
  safeDecodeURIComponent,
  stripUploadedFileNamePrefix,
  isOpaqueStorageFileName,
  parseContentDispositionFilename,
  extractBaseFileName,
} from "./fileTypeChecks";
export type { FileLinkInfo } from "./fileTypeChecks";

// File type map and types
export { FILE_TYPE_MAP, MIME_TO_EXT, DEFAULT_FILE_TYPE } from "./fileTypeMap";
export type { FileTypeInfo } from "./fileTypeMap";

// File type info functions
export {
  getFileTypeInfo,
  getFileTypeInfoFromMime,
  getFileTypeInfoFromName,
} from "./fileTypeInfo";

// Language detection
export { getFileTypeColor, detectLanguage } from "./detectLanguage";

// File size formatting
export { formatFileSize } from "./fileSize";
