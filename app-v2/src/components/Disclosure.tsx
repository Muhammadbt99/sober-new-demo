import { useId, useState, type ReactNode } from "react";
import { AnimatePresence, motion } from "motion/react";
import { ChevronDown } from "lucide-react";

import { cn } from "@/lib/utils";

/**
 * A collapsible section. The panels are dense, so secondary tools (compare,
 * severity, nearby stops) sit behind a header that says what they are and
 * summarises what is inside, and open on demand.
 */
export function Disclosure({
  title,
  icon,
  meta,
  defaultOpen = false,
  openKey,
  onOpenChange,
  children,
  className,
}: {
  title: string;
  icon?: ReactNode;
  /** A short summary shown on the closed header. */
  meta?: ReactNode;
  defaultOpen?: boolean;
  /**
   * Opens the section whenever this changes to something other than null:
   * a stretch picked on the map has to show its detail, wherever it lives.
   */
  openKey?: string | number | null;
  onOpenChange?: (open: boolean) => void;
  children: ReactNode;
  className?: string;
}) {
  const [open, setOpen] = useState(defaultOpen || (openKey !== null && openKey !== undefined));
  const bodyId = useId();
  // A new key opens the section. Done while rendering, not in an effect, so
  // the section is already open in the same paint as whatever asked for it.
  const [seenKey, setSeenKey] = useState(openKey);
  if (openKey !== seenKey) {
    setSeenKey(openKey);
    if (openKey !== null && openKey !== undefined) setOpen(true);
  }

  return (
    <section className={cn("disclosure", open && "is-open", className)}>
      <button
        type="button"
        className="disclosure-head"
        aria-expanded={open}
        aria-controls={open ? bodyId : undefined}
        onClick={() => {
          setOpen((current) => {
            onOpenChange?.(!current);
            return !current;
          });
        }}
      >
        <span className="disclosure-title">
          {icon}
          {title}
        </span>
        {meta !== undefined && <span className="disclosure-meta">{meta}</span>}
        <ChevronDown size={14} className="disclosure-chevron" aria-hidden="true" />
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            key="body"
            id={bodyId}
            className="disclosure-body"
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: "auto", opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.24, ease: [0.2, 0.8, 0.2, 1] }}
          >
            <div className="disclosure-inner">{children}</div>
          </motion.div>
        )}
      </AnimatePresence>
    </section>
  );
}
