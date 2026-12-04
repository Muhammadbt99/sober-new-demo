import { MapPinOff } from "lucide-react";

/**
 * Shown where the map would be when it cannot be drawn: a browser with WebGL
 * switched off, or the map failing while it runs. The panels do not need the
 * map, so the app stays usable and says what is missing.
 */
export function MapUnavailable({ reason }: { reason?: string }) {
  return (
    <div className="map-unavailable" role="status">
      <MapPinOff size={22} aria-hidden="true" />
      <strong>The map can&apos;t be shown here</strong>
      <p>
        {reason ??
          "This browser has 3D graphics (WebGL) switched off or unavailable, and the map needs it."}{" "}
        Scores, routes and every list in the panel still work. Search for a place instead of
        clicking the map.
      </p>
    </div>
  );
}
