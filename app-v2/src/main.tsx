import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import { MotionConfig } from "motion/react";

import App from "@/App";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import "maplibre-gl/dist/maplibre-gl.css";
import "@/index.css";
import "@/revamp.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        {/* Honour the OS "reduce motion" setting for every animation. */}
        <MotionConfig reducedMotion="user">
          <ErrorBoundary
            fallback={(error, retry) => (
              <div className="app-crash" role="alert">
                <strong>Something on this page stopped working</strong>
                <p>
                  Nothing you entered is lost: the trip and the time are kept in the address bar.
                  Try again, or reload the page.
                </p>
                <div className="app-crash-actions">
                  <button type="button" className="solid-button" onClick={retry}>
                    Try again
                  </button>
                  <button type="button" className="ghost-button" onClick={() => window.location.reload()}>
                    Reload the page
                  </button>
                </div>
                <details className="state-details">
                  <summary>Technical details</summary>
                  <code>{error.message}</code>
                </details>
              </div>
            )}
          >
            <App />
          </ErrorBoundary>
        </MotionConfig>
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);
