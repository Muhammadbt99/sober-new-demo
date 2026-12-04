import type { ReactNode } from "react";
import * as Popover from "@radix-ui/react-popover";
import { Info } from "lucide-react";

import { cn } from "@/lib/utils";

/**
 * An explanation that opens on click, tap or Enter.
 *
 * These used to be `title` tooltips, which a mouse can hover but a finger or a
 * keyboard cannot reach. By default the trigger is a small "i" button; pass
 * `trigger` to make a chip or a word the thing that is pressed.
 */
export function InfoTip({
  label,
  children,
  trigger,
  className,
}: {
  /** What the button does, for screen readers: "About the traffic times". */
  label: string;
  /** The explanation. */
  children: ReactNode;
  /** Shown inside the button instead of the "i". */
  trigger?: ReactNode;
  className?: string;
}) {
  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <button
          type="button"
          className={cn(trigger ? "info-tip-chip" : "info-tip", className)}
          aria-label={trigger ? undefined : label}
        >
          {trigger ?? <Info size={13} aria-hidden="true" />}
          {/* A chip already says what it is; this adds that pressing it explains it. */}
          {trigger && <span className="sr-only">. {label}</span>}
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          className="popover-card info-tip-card"
          sideOffset={7}
          align="start"
          collisionPadding={12}
        >
          {children}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
