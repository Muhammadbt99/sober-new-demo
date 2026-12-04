import { Check, GitBranch, ShieldCheck, Timer, Waypoints } from "lucide-react";

import { RiskPill } from "@/components/RiskPill";
import type { Route } from "@/lib/contract";
import { RISK_COLORS, formatCrashes, formatDistance, formatDuration } from "@/lib/risk";
import { routeLabel, tradeoff } from "@/lib/routes";
import { cn } from "@/lib/utils";

function signed(value: number, digits: number): string {
  return `${value < 0 ? "−" : "+"}${Math.abs(value).toFixed(digits)}`;
}

/** A walk, rounded the way a person says it: "about 230 m". */
function walkDistance(metres: number): string {
  return metres >= 1000 ? `about ${(metres / 1000).toFixed(1)} km` : `about ${Math.round(metres / 10) * 10} m`;
}

/** What a route's tags mean, written out: they used to be hover tooltips. */
function routeNotes(route: Route): string[] {
  const notes: string[] = [];
  if (route.exposure_compared === false) {
    notes.push(
      `Not ranked on safety: ${(Math.max(0, route.uncovered_length_m) / 1000).toFixed(1)} km of this route is outside the crash model's coverage, where no crashes are counted, so its exposure would look lower than it is.`,
    );
  }
  // The trip starts or ends in a place for people on foot (a mosque courtyard,
  // a square, a park): that part is walked, so it has no road score.
  if (route.walk_from_origin_m) {
    notes.push(
      `Starts on foot: the first ${walkDistance(route.walk_from_origin_m)} are through a pedestrian area, not a road, so they have no score.`,
    );
  }
  if (route.walk_to_destination_m) {
    notes.push(
      `Ends on foot: the last ${walkDistance(route.walk_to_destination_m)} to where you are going are through a pedestrian area, not a road, so they have no score.`,
    );
  }
  if (route.live_reroute) {
    notes.push("Traffic reroute: TomTom chose this road for the traffic. Its risk is scored like any other.");
  }
  if (route.via) {
    notes.push("Via waypoint: found by routing through a point beside the fastest route.");
  }
  if (route.synthetic) {
    notes.push("Sketched detour: drawn beside the road to test a way round the riskiest stretch. It is not checked against real streets.");
  }
  return notes;
}

/**
 * One route in the comparison. The selected route is shown in full; the others
 * fold down to a two-line row so that five alternatives fit in the panel and
 * can be compared by their bars at a glance.
 */
export function RouteCard({
  route,
  selected,
  fastest,
  maxExpected,
  recommended,
  closeCall = false,
  highlighted = false,
  onSelect,
  onHover,
}: {
  route: Route;
  selected: boolean;
  recommended: boolean;
  /**
   * One of the two roads of a close call: the recommended (fastest) road, or a
   * slower one near the line where its extra time is worth it. Either is fair,
   * so both say so instead of one saying "Recommended".
   */
  closeCall?: boolean;
  fastest: Route | undefined;
  /** The largest expected-crash total among the routes, so the bars share a scale. */
  maxExpected: number;
  /** The pointer is on this route's line on the map. */
  highlighted?: boolean;
  onSelect: () => void;
  /** The pointer or the keyboard is on this card (true) or has left it (false). */
  onHover?: (on: boolean) => void;
}) {
  const delta = tradeoff(route, fastest);
  // Outside NYC the totals are relative risk, not crash counts.
  const estimated = route.coverage === "context";
  const unit = estimated ? "relative risk" : "crash exposure";
  const share = maxExpected > 0 ? Math.max(4, (route.expected_crashes_total / maxExpected) * 100) : 4;
  const color = RISK_COLORS[route.risk_level];
  const hover = {
    onMouseEnter: () => onHover?.(true),
    onMouseLeave: () => onHover?.(false),
    onFocus: () => onHover?.(true),
    onBlur: () => onHover?.(false),
  };
  const kind = (
    <span className={cn("route-kind", route.is_safest && "is-safe")}>
      {route.is_safest ? <ShieldCheck size={12} aria-hidden="true" /> : <Timer size={12} aria-hidden="true" />}
      {routeLabel(route)}
      {closeCall ? (
        <span className="route-recommended" title="About as worth taking as the other close-call road: either is a fair choice">
          Close call
        </span>
      ) : (
        recommended && <span className="route-recommended">Recommended</span>
      )}
    </span>
  );
  const bar = (
    <div
      className="exposure-bar"
      role="img"
      aria-label={`Exposure ${formatCrashes(route.expected_crashes_total)} against the highest of ${formatCrashes(maxExpected)}`}
    >
      <span style={{ width: `${share}%`, background: color }} />
    </div>
  );
  const unranked = route.exposure_compared === false;
  const crashDelta = unranked ? (
    <span className="chip" title="Too much of this route is outside the crash model to rank it on safety">
      not ranked
    </span>
  ) : delta?.crashes !== null && delta?.crashes !== undefined ? (
      <span className={cn("tradeoff-crashes mono", delta.crashes < 0 ? "is-better" : "is-worse")}>
        {signed(delta.crashes, 0)}%
      </span>
    ) : null;

  if (!selected) {
    return (
      <button
        type="button"
        className="route-card is-compact"
        data-highlighted={highlighted || undefined}
        aria-pressed={false}
        onClick={onSelect}
        aria-label={`Show ${routeLabel(route)}${closeCall ? ", close call" : recommended ? ", recommended" : ""}: ${formatDuration(route.duration_min)}, ${formatDistance(route.distance_km)}, ${formatCrashes(route.expected_crashes_total)} ${unit}${unranked ? ", not ranked on safety" : ""}`}
        {...hover}
      >
        <div className="route-compact-row">
          {kind}
          <span className="route-compact-meta mono">
            {formatDuration(route.duration_min)} · {formatDistance(route.distance_km)}
          </span>
        </div>
        <div className="route-compact-row">
          {bar}
          <strong className="mono route-compact-crashes">
            {formatCrashes(route.expected_crashes_total)}
          </strong>
          {crashDelta}
        </div>
      </button>
    );
  }

  const notes = routeNotes(route);
  return (
    <div className="route-card-wrap">
      <button type="button" className="route-card is-selected" aria-pressed onClick={onSelect} {...hover}>
        <div className="route-card-top">
          {kind}
          <RiskPill level={route.risk_level} />
        </div>

        <div className="route-card-metrics">
          <div>
            <strong className="route-time">{formatDuration(route.duration_min)}</strong>
            <span className="route-distance">
              {formatDistance(route.distance_km)}
              {route.traffic_min_added !== undefined && route.traffic_min_added >= 1 && (
                <> · {Math.round(route.traffic_min_added)} min of traffic</>
              )}
            </span>
          </div>
          <div className="route-exposure">
            <strong className="mono">{formatCrashes(route.expected_crashes_total)}</strong>
            <span>{unit}</span>
          </div>
        </div>

        {bar}

        <div className="route-card-foot">
          {delta && (
            <span className="tradeoff mono">
              <span className="tradeoff-against">vs fastest</span>
              {delta.minutes !== null && <span>{signed(delta.minutes, 1)} min</span>}
              <span>{signed(delta.km, 1)} km</span>
              {delta.crashes !== null && (
                <span className={delta.crashes < 0 ? "is-better" : "is-worse"}>
                  {signed(delta.crashes, 0)}% {estimated ? "risk" : "exposure"}
                </span>
              )}
            </span>
          )}
          {route.live_reroute && (
            <span className="chip">
              <Waypoints size={10} aria-hidden="true" /> traffic reroute
            </span>
          )}
          {route.via && (
            <span className="chip">
              <Waypoints size={10} aria-hidden="true" /> via waypoint
            </span>
          )}
          {route.synthetic && (
            <span className="chip chip-warn">
              <GitBranch size={9} aria-hidden="true" /> sketched detour
            </span>
          )}
          <span className="route-selected-mark">
            <Check size={11} aria-hidden="true" /> on map
          </span>
        </div>
      </button>
      {notes.length > 0 && (
        <ul className="route-card-notes">
          {notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
    </div>
  );
}
