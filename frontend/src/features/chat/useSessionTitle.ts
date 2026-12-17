import { useQuery } from "@tanstack/react-query";
import { truncate } from "@/lib/utils";
import { useUiStore } from "@/stores/uiStore";
import { getSessionHistory } from "./api";

/** Fetch history only to derive a display title when no local alias exists. */
export function useSessionTitle(sessionId: string | null | undefined): string {
  const alias = useUiStore((state) =>
    sessionId ? state.sessionAliases[sessionId] : undefined,
  );
  const query = useQuery({
    queryKey: ["history", sessionId],
    queryFn: () => getSessionHistory(sessionId as string),
    enabled: Boolean(sessionId) && !alias,
    staleTime: 30_000,
    retry: 0,
  });
  if (!sessionId) return "新对话";
  if (alias) return alias;
  const firstUser = query.data?.find((message) => message.role === "user")?.content;
  if (firstUser) return truncate(firstUser, 26);
  if (query.isLoading) return "加载中…";
  return "新对话";
}
