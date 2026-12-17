import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Toaster } from "sonner";
import "katex/dist/katex.min.css";
import "./styles/index.css";
import App from "./app/App";
import { TooltipProvider } from "@/components/ui/primitives";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      staleTime: 10_000,
      retry: 1,
    },
  },
});

createRoot(document.getElementById("root") as HTMLElement).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <TooltipProvider delayDuration={280} skipDelayDuration={120}>
        <App />
        <Toaster
          position="bottom-right"
          duration={3200}
          toastOptions={{
            classNames: {
              toast:
                "!rounded-lg !border !border-border !bg-card !text-foreground !shadow-panel !text-[13px] !font-sans",
              description: "!text-muted-foreground",
            },
          }}
        />
      </TooltipProvider>
    </QueryClientProvider>
  </StrictMode>,
);
