import { Suspense, useEffect } from "react";
import { Outlet, useLocation } from "react-router-dom";
import { PageLoading } from "@/components/shared/StateViews";
import { useUiStore } from "@/stores/uiStore";
import { DetailPanel } from "./DetailPanel";
import { SettingsDialog } from "./SettingsDialog";
import { Sidebar } from "./Sidebar";
import { TopBar } from "./TopBar";

export function AppLayout() {
  const location = useLocation();
  useEffect(() => {
    useUiStore.getState().closeDetail();
  }, [location.pathname]);

  return (
    <div className="flex h-screen w-full overflow-hidden bg-background">
      <Sidebar />
      <div className="flex min-w-0 flex-1 flex-col">
        <TopBar />
        <main className="min-h-0 flex-1 overflow-hidden">
          <Suspense fallback={<PageLoading label="正在加载页面…" />}>
            <Outlet />
          </Suspense>
        </main>
      </div>
      <DetailPanel />
      <SettingsDialog />
    </div>
  );
}
