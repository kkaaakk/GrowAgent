import { create } from "zustand";
import { persist } from "zustand/middleware";
import type { WikiSource } from "@/types/api";

export type RunDetailTab = "overview" | "sources" | "settled";

export type DetailView =
  | {
      kind: "run";
      sessionId: string;
      metaKey: string;
      tab: RunDetailTab;
      focusRef?: string;
    }
  | { kind: "wikiSources"; path: string; title: string; sources: WikiSource[] };

interface UiState {
  sidebarCollapsed: boolean;
  setSidebarCollapsed: (collapsed: boolean) => void;
  toggleSidebar: () => void;

  settingsOpen: boolean;
  setSettingsOpen: (open: boolean) => void;

  detail: DetailView | null;
  openRunDetail: (view: {
    sessionId: string;
    metaKey: string;
    tab?: RunDetailTab;
    focusRef?: string;
  }) => void;
  openWikiSources: (view: { path: string; title: string; sources: WikiSource[] }) => void;
  setRunDetailTab: (tab: RunDetailTab) => void;
  closeDetail: () => void;

  /** Per-request retrieval permissions; the backend still applies global caps. */
  retrievalPrefs: { web: boolean; personal: boolean };
  setRetrievalPrefs: (prefs: Partial<{ web: boolean; personal: boolean }>) => void;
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
      openRunDetail: ({ sessionId, metaKey, tab = "overview", focusRef }) =>
        set({ detail: { kind: "run", sessionId, metaKey, tab, focusRef } }),
      openWikiSources: ({ path, title, sources }) =>
        set({ detail: { kind: "wikiSources", path, title, sources } }),
      setRunDetailTab: (tab) => {
        const detail = get().detail;
        if (detail?.kind === "run") set({ detail: { ...detail, tab } });
      },
      closeDetail: () => set({ detail: null }),

      retrievalPrefs: { web: true, personal: true },
      setRetrievalPrefs: (prefs) =>
        set({ retrievalPrefs: { ...get().retrievalPrefs, ...prefs } }),
    }),
    {
      name: "growagent.ui.v1",
      partialize: (state) => ({
        sidebarCollapsed: state.sidebarCollapsed,
        retrievalPrefs: state.retrievalPrefs,
      }),
    },
  ),
);
