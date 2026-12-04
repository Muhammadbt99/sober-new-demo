import { Cross } from "lucide-react";

import type { Route } from "@/lib/contract";
import { formatHelpKm as km, nearerHelp } from "@/lib/help";
import { routeLabel } from "@/lib/routes";

import "./help-distance.css";

/**
 * "If something goes wrong": how far the selected road gets from a mapped
 * hospital. Information only; it never changes the score or the recommendation.
 */
export function HelpDistance({
  routes,
  selected,
  onSelect,
  heading = true,
}: {
  routes: Route[];
  selected: number;
  onSelect: (index: number) => void;
  /** Off when a disclosure header already names the section. */
  heading?: boolean;
}) {
  const route = routes[selected];
  if (!route?.help) return null;
  const help = route.help;
  if (!help.available) {
    return (
      <section className="help-distance is-quiet" aria-label="Distance to a hospital">
        <p className="help-distance-note">{help.reason}</p>
      </section>
    );
  }

  const far = help.far_threshold_km;
  // An Arabic street name inside an English sentence reads badly; say where by km instead.
  const latinStreet = help.max_street && /^[\p{Script=Latin}\d\s\-'.&()/]+$/u.test(help.max_street);
  const where = latinStreet
    ? ` on ${help.max_street}`
    : help.max_at_km !== null && help.max_at_km !== undefined
      ? ` at km ${help.max_at_km.toFixed(0)}`
      : "";
  const other = nearerHelp(routes, selected);
  const partial = help.coverage < 0.95;

  return (
    <section className="help-distance" aria-label="If something goes wrong">
      {heading && (
        <div className="help-distance-head">
          <Cross size={13} aria-hidden="true" />
          <strong>If something goes wrong</strong>
          <span className="mono">nearest hospital</span>
        </div>
      )}
      {help.max_km < far ? (
        <p className="help-distance-lead">
          A mapped hospital is within {km(help.max_km)} of every stretch of this road.
        </p>
      ) : (
        <>
          <p className="help-distance-lead">
            Up to {km(help.max_km)} from a hospital{where}. {km(help.far_km)} of this road is {far} km or
            more from one
            {help.longest_far_km >= far ? `, ${km(help.longest_far_km)} of it without a break` : ""}.
          </p>
          {help.gap_km > 0 && (
            <p className="help-distance-gap">
              {km(help.gap_km)} of that is also high-risk road (at or above the{" "}
              {help.high_percentile.toFixed(0)}th percentile at this hour): where a crash is likeliest
              and help is furthest.
            </p>
          )}
        </>
      )}
      {other && (
        <button type="button" className="help-distance-switch" onClick={() => onSelect(other.index)}>
          {other.help.gap_km === 0
            ? `${routeLabel(routes[other.index]!)} keeps all of its high-risk road within ${far} km of a hospital.`
            : `${routeLabel(routes[other.index]!)} has ${km(other.help.gap_km)} of high-risk road far from help, against ${km(help.gap_km)} here.`}{" "}
          Show it
        </button>
      )}
      <p className="help-distance-note">
        {partial ? `The hospital lists cover ${Math.round(help.coverage * 100)}% of this road. ` : ""}
        {help.note}
      </p>
    </section>
  );
}
