import { InteractiveIcon } from "./InteractiveIcon";
import {
  useState,
  useEffect,
  useLayoutEffect,
  useCallback,
  useRef,
} from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import {
  X,
  Download,
  ChevronLeft,
  ChevronRight,
  RefreshCw,
} from "lucide-react";
import { ViewerToolbar } from "./ViewerToolbar";
import { ViewerTopBar } from "./ViewerTopBar";
import { ViewerTopBarButton } from "./ViewerTopBarButton";
import { downloadUrl } from "./viewerDownload";
import { getFileLinkInfo, isOpaqueStorageFileName } from "../documents/utils";
import { SceneIllustration } from "./SceneIllustration";
import { usePrivateImage } from "../../hooks/usePrivateImage";
import { useBodyScrollLock } from "../../hooks/useBodyScrollLock";
import {
  restoreOpenerFocusUnclaimed,
  topmostVisibleModalDialog,
} from "../../utils/modalDialog";

interface ImageViewerProps {
  src: string;
  alt?: string;
  isOpen: boolean;
  onClose: () => void;
  onPrevious?: () => void;
  onNext?: () => void;
  hasPrevious?: boolean;
  hasNext?: boolean;
  positionLabel?: string;
}

const MIN_SCALE = 0.1;
const MAX_SCALE = 20;
const SCALE_STEP = 0.25;

export function ImageViewer({
  src,
  alt = "",
  isOpen,
  onClose,
  onPrevious,
  onNext,
  hasPrevious = false,
  hasNext = false,
  positionLabel,
}: ImageViewerProps) {
  const { t } = useTranslation();
  const [scale, setScale] = useState(1);
  const [rotation, setRotation] = useState(0);
  const [position, setPosition] = useState({ x: 0, y: 0 });
  const [isDragging, setIsDragging] = useState(false);
  const [isImageLoading, setIsImageLoading] = useState(false);
  const [hasImageError, setHasImageError] = useState(false);
  const [retryAttempt, setRetryAttempt] = useState(0);
  const privateImage = usePrivateImage(isOpen ? src : undefined, retryAttempt);
  useEffect(() => {
    if (privateImage.failed) {
      setIsImageLoading(false);
      setHasImageError(true);
    }
  }, [privateImage.failed]);
  const [dragStart, setDragStart] = useState({ x: 0, y: 0 });
  const containerRef = useRef<HTMLDivElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);

  const [touchStart, setTouchStart] = useState<{ x: number; y: number } | null>(
    null,
  );
  const [initialPinchDistance, setInitialPinchDistance] = useState<
    number | null
  >(null);
  const [initialScale, setInitialScale] = useState(1);
  const canGoPrevious = hasPrevious && !!onPrevious;
  const canGoNext = hasNext && !!onNext;

  useEffect(() => {
    if (isOpen) {
      setScale(1);
      setRotation(0);
      setPosition({ x: 0, y: 0 });
      setIsImageLoading(true);
      setHasImageError(false);
      setRetryAttempt(0);
    }
  }, [isOpen, src]);

  useLayoutEffect(() => {
    if (!isOpen) return;
    const previous = document.activeElement as HTMLElement | null;
    const dialog = dialogRef.current;
    dialogRef.current?.focus();
    return () =>
      queueMicrotask(() => restoreOpenerFocusUnclaimed(previous, dialog));
  }, [isOpen]);
  useLayoutEffect(() => {
    if (
      isOpen &&
      document.activeElement === document.body &&
      topmostVisibleModalDialog() === dialogRef.current
    ) {
      dialogRef.current?.focus();
    }
  }, [isOpen, src, hasImageError, canGoPrevious, canGoNext]);
  useEffect(() => {
    if (!isOpen) return;
    const dialog = dialogRef.current;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (topmostVisibleModalDialog() !== dialog || e.defaultPrevented) return;
      if (e.key === "Tab" && dialog) {
        const controls = Array.from(
          dialog.querySelectorAll<HTMLElement>(
            'button:not(:disabled),a[href],[tabindex="0"]',
          ),
        ).filter((el) => el.getClientRects().length);
        const first = controls[0],
          last = controls[controls.length - 1];
        if (!first) e.preventDefault();
        else if (
          e.shiftKey &&
          (document.activeElement === first ||
            document.activeElement === dialog)
        ) {
          e.preventDefault();
          last.focus();
        } else if (
          !e.shiftKey &&
          (document.activeElement === last || document.activeElement === dialog)
        ) {
          e.preventDefault();
          first.focus();
        }
      }
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
        return;
      }
      if (e.key === "ArrowLeft" && canGoPrevious) {
        e.preventDefault();
        onPrevious?.();
        return;
      }
      if (e.key === "ArrowRight" && canGoNext) {
        e.preventDefault();
        onNext?.();
      }
    };
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [canGoNext, canGoPrevious, isOpen, onClose, onNext, onPrevious]);
  useBodyScrollLock(isOpen, true, true);

  useEffect(() => {
    if (!isOpen) return;
    const container = containerRef.current;
    if (!container) return;

    const handleNativeWheel = (event: WheelEvent) => {
      event.preventDefault();
      const delta = event.deltaY > 0 ? -SCALE_STEP : SCALE_STEP;
      setScale((prev) =>
        Math.min(MAX_SCALE, Math.max(MIN_SCALE, prev + delta)),
      );
    };

    container.addEventListener("wheel", handleNativeWheel, { passive: false });
    return () => {
      container.removeEventListener("wheel", handleNativeWheel);
    };
  }, [isOpen]);

  const handleMouseDown = useCallback(
    (e: React.MouseEvent) => {
      if (e.button !== 0) return;
      e.preventDefault();
      setIsDragging(true);
      setDragStart({ x: e.clientX - position.x, y: e.clientY - position.y });
    },
    [position],
  );

  const getPinchDistance = (touches: React.TouchList): number => {
    return Math.hypot(
      touches[0].clientX - touches[1].clientX,
      touches[0].clientY - touches[1].clientY,
    );
  };

  const handleTouchStart = useCallback(
    (e: React.TouchEvent) => {
      if (e.touches.length === 1) {
        const touch = e.touches[0];
        setTouchStart({
          x: touch.clientX - position.x,
          y: touch.clientY - position.y,
        });
        setIsDragging(true);
      } else if (e.touches.length === 2) {
        setIsDragging(false);
        setTouchStart(null);
        const distance = getPinchDistance(e.touches);
        setInitialPinchDistance(distance);
        setInitialScale(scale);
      }
    },
    [position, scale],
  );

  const handleTouchMove = useCallback(
    (e: React.TouchEvent) => {
      e.preventDefault();
      if (e.touches.length === 1 && touchStart) {
        const touch = e.touches[0];
        setPosition({
          x: touch.clientX - touchStart.x,
          y: touch.clientY - touchStart.y,
        });
      } else if (e.touches.length === 2 && initialPinchDistance !== null) {
        const currentDistance = getPinchDistance(e.touches);
        const scaleFactor = currentDistance / initialPinchDistance;
        const newScale = Math.min(
          MAX_SCALE,
          Math.max(MIN_SCALE, initialScale * scaleFactor),
        );
        setScale(newScale);
      }
    },
    [touchStart, initialPinchDistance, initialScale],
  );

  const handleTouchEnd = useCallback(() => {
    setIsDragging(false);
    setTouchStart(null);
    setInitialPinchDistance(null);
  }, []);

  useEffect(() => {
    if (!isDragging) return;
    const handleMouseMove = (e: MouseEvent) => {
      setPosition({
        x: e.clientX - dragStart.x,
        y: e.clientY - dragStart.y,
      });
    };
    const handleMouseUp = () => {
      setIsDragging(false);
    };
    document.addEventListener("mousemove", handleMouseMove);
    document.addEventListener("mouseup", handleMouseUp);
    return () => {
      document.removeEventListener("mousemove", handleMouseMove);
      document.removeEventListener("mouseup", handleMouseUp);
    };
  }, [isDragging, dragStart]);

  const zoomIn = useCallback(() => {
    setScale((prev) => Math.min(MAX_SCALE, prev + SCALE_STEP));
  }, []);

  const zoomOut = useCallback(() => {
    setScale((prev) => Math.max(MIN_SCALE, prev - SCALE_STEP));
  }, []);

  const rotateLeft = useCallback(() => {
    setRotation((prev) => prev - 90);
  }, []);

  const rotateRight = useCallback(() => {
    setRotation((prev) => prev + 90);
  }, []);

  const reset = useCallback(() => {
    setScale(1);
    setRotation(0);
    setPosition({ x: 0, y: 0 });
  }, []);

  const handleBackgroundClick = useCallback(
    (e: React.MouseEvent) => {
      if (e.target === e.currentTarget) onClose();
    },
    [onClose],
  );

  if (!isOpen) return null;

  return createPortal(
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label={alt || t("documents.preview")}
      tabIndex={-1}
      className="safe-area-x fixed inset-0 z-[300] flex flex-col bg-black/90 image-viewer"
      style={{
        height: "var(--app-viewport-height, 100dvh)",
        transform: "translate3d(0, var(--app-viewport-offset-top, 0px), 0)",
      }}
      onClick={handleBackgroundClick}
    >
      {/* Top bar */}
      <ViewerTopBar>
        <ViewerTopBarButton
          onClick={onClose}
          aria-label={t("common.close")}
          icon={<X size={20} className="text-white/70" />}
          iconOnly
        />

        {positionLabel && (
          <div className="pointer-events-none absolute left-1/2 -translate-x-1/2 rounded-md bg-black/70 px-2.5 py-1 text-12 font-medium tabular-nums text-white/70">
            {positionLabel}
          </div>
        )}

        <ViewerTopBarButton
          onClick={() => {
            if (!privateImage.src) return;
            const altInfo = alt ? getFileLinkInfo("", alt) : null;
            const preferredName =
              altInfo?.isFile && !isOpaqueStorageFileName(altInfo.fileName)
                ? altInfo.fileName
                : undefined;
            void downloadUrl(privateImage.src, preferredName);
          }}
          disabled={hasImageError || !privateImage.src}
          aria-label={t("imageViewer.download")}
          icon={<Download size={18} className="text-white/70" />}
        >
          <span className="hidden sm:inline">{t("imageViewer.download")}</span>
        </ViewerTopBarButton>
      </ViewerTopBar>

      {/* Main area */}
      <div
        ref={containerRef}
        aria-busy={isImageLoading}
        className="flex-1 overflow-hidden relative"
      >
        <div
          className="viewer-stage absolute inset-0 flex items-center justify-center"
          style={{
            cursor: scale > 1 ? (isDragging ? "grabbing" : "grab") : "default",
          }}
        >
          <img
            key={`${src}:${retryAttempt}`}
            src={privateImage.src}
            alt={alt}
            referrerPolicy="no-referrer"
            className="max-w-full max-h-full object-contain select-none"
            style={{
              transform: `translate(${position.x}px, ${position.y}px) scale(${scale}) rotate(${rotation}deg)`,
              opacity: isImageLoading ? 0.45 : 1,
              visibility: hasImageError ? "hidden" : undefined,
              transition: isDragging
                ? "none"
                : "transform 0.1s ease-out, opacity 0.15s ease-out",
              touchAction: "none",
            }}
            onLoad={() => {
              setIsImageLoading(false);
              setHasImageError(false);
            }}
            onError={() => {
              if (privateImage.retryWithProxy()) return;
              setIsImageLoading(false);
              setHasImageError(true);
            }}
            onMouseDown={handleMouseDown}
            onTouchStart={handleTouchStart}
            onTouchMove={handleTouchMove}
            onTouchEnd={handleTouchEnd}
            draggable={false}
          />
        </div>

        {isImageLoading && (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-0 z-10 skeleton-line"
          />
        )}

        {hasImageError && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 px-14 text-center text-white/80">
            <SceneIllustration scene="files" />
            <p role="alert" className="text-14">
              {t("imageViewer.loadFailed")}
            </p>
            <ViewerTopBarButton
              icon={<RefreshCw size={18} />}
              onClick={() => {
                setHasImageError(false);
                setIsImageLoading(true);
                setRetryAttempt((attempt) => attempt + 1);
              }}
            >
              {t("common.retry")}
            </ViewerTopBarButton>
          </div>
        )}

        {(onPrevious || onNext) && (
          <>
            {canGoPrevious && (
              <button
                type="button"
                onClick={onPrevious}
                className="absolute left-2 sm:left-5 top-1/2 z-10 flex h-11 w-11 -translate-y-1/2 items-center justify-center rounded-full bg-black/45 text-white/75 transition-colors hover:bg-black/65 hover:text-white"
                aria-label={t("imageViewer.previous", "Previous image")}
                title={t("imageViewer.previous", "Previous image")}
              >
                <InteractiveIcon>
                  <ChevronLeft size={28} />
                </InteractiveIcon>
              </button>
            )}
            {canGoNext && (
              <button
                type="button"
                onClick={onNext}
                className="absolute right-2 sm:right-5 top-1/2 z-10 flex h-11 w-11 -translate-y-1/2 items-center justify-center rounded-full bg-black/45 text-white/75 transition-colors hover:bg-black/65 hover:text-white"
                aria-label={t("imageViewer.next", "Next image")}
                title={t("imageViewer.next", "Next image")}
              >
                <InteractiveIcon>
                  <ChevronRight size={28} />
                </InteractiveIcon>
              </button>
            )}
          </>
        )}

        {!hasImageError && (
          <ViewerToolbar
            scale={scale}
            minScale={MIN_SCALE}
            maxScale={MAX_SCALE}
            onZoomIn={zoomIn}
            onZoomOut={zoomOut}
            onRotateLeft={rotateLeft}
            onRotateRight={rotateRight}
            onReset={reset}
          />
        )}
      </div>
    </div>,
    document.body,
  );
}
