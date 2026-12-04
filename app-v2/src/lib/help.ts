import type { Route, RouteHelp } from "@/lib/contract";

/**
 * "If something goes wrong": how far a route gets from a mapped hospital.
 * Information only; it never changes a score or the recommendation.
 */

export type KnownHelp = Extract<RouteHelp, { available: true }>;

/** Another road is only pointed out when it keeps this much more high-risk road near help. A design choice. */
export const MEANINGFUL_GAP_KM = 1;

export function knownHelp(route: Route | undefined): KnownHelp | null {
  return route?.help?.available ? route.help : null;
}

/** "3.4 km" under ten, "52 km" above. */
export function formatHelpKm(value: number): string {
  return `${value < 10 ? value.toFixed(1) : Math.round(value)} km`;
}

/**
 * The other road with the least high-risk road far from help, when it keeps at
 * least MEANINGFUL_GAP_KM more of it near help than the selected one.
 */
export function nearerHelp(routes: Route[], selected: number): { index: number; help: KnownHelp } | null {
  const mine = knownHelp(routes[selected]);
  if (!mine || mine.gap_km < MEANINGFUL_GAP_KM) return null;
  let best: { index: number; help: KnownHelp } | null = null;
  routes.forEach((route, index) => {
    const help = knownHelp(route);
    if (index === selected || !help) return;
    if (mine.gap_km - help.gap_km < MEANINGFUL_GAP_KM) return;
    if (!best || help.gap_km < best.help.gap_km) best = { index, help };
  });
  return best;
}
