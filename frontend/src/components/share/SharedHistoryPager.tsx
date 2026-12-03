import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useParams } from "react-router-dom";
import { shareApi } from "../../services/api/share";
import type { SharedContentResponse } from "../../types";
import { Button } from "../common/ui/Button";

export function SharedHistoryPager({
  content,
  projectSessionId,
  onPage,
}: {
  content: SharedContentResponse;
  projectSessionId?: string;
  onPage: (content: SharedContentResponse) => void;
}) {
  const { t } = useTranslation();
  const { shareId } = useParams();
  const pending = useRef(false);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const cursor = content.trace_window;
  if (!shareId || !content.has_more_traces || !cursor) return null;

  const loadOlder = async () => {
    if (pending.current) return;
    pending.current = true;
    setLoading(true);
    setFailed(false);
    try {
      const page = projectSessionId
        ? await shareApi.getSessionContentInProject(shareId, projectSessionId, undefined, cursor)
        : await shareApi.getSharedContent(shareId, { cursor });
      if ("sessions" in page) throw new Error("Unexpected share scope");
      onPage({ ...page, events: [...page.events, ...content.events] });
    } catch {
      setFailed(true);
    } finally {
      pending.current = false;
      setLoading(false);
    }
  };

  return (
    <div className="flex items-center justify-center gap-2 py-2">
      {failed && <span role="alert">{t("share.loadFailed")}</span>}
      <Button size="lg" loading={loading} onClick={loadOlder}>
        {t(loading ? "chat.historyLoadingOlder" : failed ? "common.retry" : "chat.historyLoadOlder")}
      </Button>
    </div>
  );
}
