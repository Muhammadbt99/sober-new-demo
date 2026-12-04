/**
 * Checks the "if something goes wrong" helpers against hand-worked cases.
 *
 * Run with:  npx tsx scripts/verify-help.ts
 */
import type { Route } from "../src/lib/contract";
import { formatHelpKm, knownHelp, nearerHelp } from "../src/lib/help";

function road(gap_km: number | null, rank = 1): Route {
  const help =
    gap_km === null
      ? { available: false as const, reason: "Hospital data covers New York and the UAE only." }
      : {
          available: true as const,
          coverage: 1,
          max_km: 20,
          far_km: 40,
          longest_far_km: 30,
          gap_km,
          far_threshold_km: 5,
          high_percentile: 75,
          note: "",
        };
  return { rank, route_type: "alternative", help } as unknown as Route;
}

const checks: [string, boolean][] = [
  ["no hospital data is not known", knownHelp(road(null)) === null],
  ["hospital data is known", knownHelp(road(2))?.gap_km === 2],
  ["a road with no help field is not known", knownHelp({} as Route) === null],
  ["small distances keep a decimal", formatHelpKm(3.44) === "3.4 km"],
  ["large distances are whole", formatHelpKm(51.9) === "52 km"],
  ["8.4 vs 0 km: point out the other road", nearerHelp([road(8.4), road(0), road(0.5)], 0)?.index === 1],
  ["the least far-and-risky road is named", nearerHelp([road(8.4), road(3), road(0.5)], 0)?.index === 2],
  ["under 1 km more: say nothing", nearerHelp([road(1.6), road(0.7)], 0) === null],
  ["exactly 1 km more counts", nearerHelp([road(2), road(1)], 0)?.index === 1],
  ["already the nearest-help road: say nothing", nearerHelp([road(0.7), road(3.5)], 0) === null],
  ["a selected road with little risky road far: say nothing", nearerHelp([road(0.5), road(0)], 0) === null],
  ["roads without data are skipped", nearerHelp([road(6.2), road(null)], 0) === null],
  ["a selected road without data: say nothing", nearerHelp([road(null), road(0)], 0) === null],
];

let failed = 0;
for (const [name, ok] of checks) {
  if (!ok) failed += 1;
  console.log(`${ok ? "ok  " : "FAIL"}  ${name}`);
}
console.log(`\n${checks.length - failed}/${checks.length} checks passed`);
if (failed) process.exit(1);
