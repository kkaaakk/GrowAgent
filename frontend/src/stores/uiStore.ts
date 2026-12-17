import { create } from "zustand";
import { persist } from "zustand/middleware";
import type { WikiSource } from "@/types/api";

export type RunDetailTab = "overview" | "sources" | "settled";

export type DetailView =
  | { kind: "run"; sessionId: string; metaKey: string; tab: RunDetailTab }
  | { kind: "wikiSources"; path: string; title: string; sources: WikiSource[] };

interface UiState {
  sidebarCollapsed: boolean;
  setSidebarCollapsed: (collapsed: boolean) => void;
  toggleSidebar: () => void;

  settingsOpen: boolean;
  setSettingsOpen: (open: boolean) => void;

  detail: DetailView | null;
  openRunDetail: (view: { sessionId: string; metaKey: string; tab?: RunDetailTab }) => void;
  openWikiSources: (view: { path: string; title: string; sources: WikiSource[] }) => void;
  setRunDetailTab: (tab: RunDetailTab) => void;
  closeDetail: () => void;

  /** Local-only display aliases (backend has no rename endpoint yet). */
  sessionAliases: Record<string, string>;
  setSessionAlias: (sessionId: string, alias: string | null) => void;

  /** Composer retrieval preferences; interactive in mock mode only. */
  mockPrefs: { web: boolean; personal: boolean };
  setMockPrefs: (prefs: Partial<{ web: boolean; personal: boolean }>) => void;
}

export const useUiStore = create<UiState>()(
  persist(
    (set, get) => ({
      sidebarCollapsed: false,
      setSidebarCollapsed: (collapsed) => set({ sidebarCollapsed: collapsed }),
      toggleSidebar: () => set({ sidebarCollapsed: !get().sidebarCollapsed }),

      settingsOpen: false,
      setSettingsOpen: (open) => set({ settingsOpen: open }),

      detail: null,
      openRunDetail: ({ sessionId, metaKey, tab = "overview" }) =>
        set({ detail: { kind: "run", sessionId, metaKey, tab } }),
      openWikiSources: ({ path, title, sources }) =>
        set({ detail: { kind: "wikiSources", path, title, sources } }),
      setRunDetailTab: (tab) => {
        const detail = get().detail;
        if (detail?.kind === "run") set({ detail: { ...detail, tab } });
      },
      closeDetail: () => set({ detail: null }),

      sessionAliases: {},
      setSessionAlias: (sessionId, alias) => {
        const next = { ...get().sessionAliases };
        if (alias && alias.trim()) next[sessionId] = alias.trim().slice(0, 80);
        else delete next[sessionId];
        set({ sessionAliases: next });
      },

      mockPrefs: { web: false, personal: true },
      setMockPrefs: (prefs) => set({ mockPrefs: { ...get().mockPrefs, ...prefs } }),
    }),
    {
      name: "growagent.ui.v1",
      partialize: (state) => ({
        sidebarCollapsed: state.sidebarCollapsed,
        sessionAliases: state.sessionAliases,
        mockPrefs: state.mockPrefs,
      }),
    },
  ),
);
