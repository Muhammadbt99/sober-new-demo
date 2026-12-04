import type { ReactNode } from "react";
import { AlertTriangle, RefreshCw } from "lucide-react";

import { errorDetail, errorMessage } from "@/lib/error-text";
import { cn } from "@/lib/utils";

export function LoadingBlock({
  lines = 3,
  className,
  decorative = false,
}: {
  lines?: number;
  className?: string;
  /** Inside something that already says it is loading (a button), stay silent. */
  decorative?: boolean;
}) {
  return (
    <div
      className={cn("loading-block", className)}
      {...(decorative
        ? { "aria-hidden": true }
        : { role: "status", "aria-label": "Loading" })}
    >
      {Array.from({ length: lines }).map((_, index) => (
        <span key={index} style={{ width: `${88 - index * 13}%` }} />
      ))}
    </div>
  );
}

export function ErrorBlock({
  error,
  onRetry,
  title = "This data is unavailable",
  className,
}: {
  error: unknown;
  onRetry?: () => void;
  title?: string;
  className?: string;
}) {
  const detail = errorDetail(error);
  return (
    <div className={cn("state-block", className)} role="alert">
      <AlertTriangle size={16} className="text-[var(--color-caution)]" aria-hidden="true" />
      <div className="state-block-text">
        <strong>{title}</strong>
        <p>{errorMessage(error)}</p>
        {detail && (
          <details className="state-details">
            <summary>Technical details</summary>
            <code>{detail}</code>
          </details>
        )}
      </div>
      {onRetry && (
        <button type="button" className="ghost-button state-retry" onClick={onRetry}>
          <RefreshCw size={12} aria-hidden="true" />
          Retry
        </button>
      )}
    </div>
  );
}

export function Notice({
  children,
  tone = "warn",
  className,
}: {
  children: ReactNode;
  tone?: "warn" | "info" | "bad";
  className?: string;
}) {
  return (
    <div className={cn("notice", `notice-${tone}`, className)} role={tone === "bad" ? "alert" : "status"}>
      <AlertTriangle size={13} aria-hidden="true" />
      <span>{children}</span>
    </div>
  );
}
