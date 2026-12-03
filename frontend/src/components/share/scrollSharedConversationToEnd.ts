// React callback ref, attached only after the shared conversation has rendered.
export function scrollSharedConversationToEnd(element: HTMLElement | null) {
  if (!element?.scrollIntoView) return;
  const input = new AbortController();
  const align = () => {
    if (!input.signal.aborted) {
      element.scrollIntoView({ block: "end", behavior: "instant" });
    }
  };
  align();
  const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(align);
  observer?.observe(element);
  const release = () => {
    if (input.signal.aborted) return;
    input.abort();
    observer?.disconnect();
  };
  for (const event of ["wheel", "touchstart", "pointerdown", "keydown"]) {
    window.addEventListener(event, release, { passive: true, capture: true, signal: input.signal });
  }
  return release;
}
