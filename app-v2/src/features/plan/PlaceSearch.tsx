import { useEffect, useId, useRef, useState, type FocusEvent, type KeyboardEvent } from "react";
import { LoaderCircle, LocateFixed, MapPin, Search, X } from "lucide-react";

import { searchPlaces, type Place } from "@/lib/api";

type PlaceSearchProps = {
  id: string;
  label: string;
  placeholder: string;
  value: Place | null;
  onSelect: (place: Place | null) => void;
  /**
   * True while the field holds typed text that is not the chosen place. The
   * planner uses it to stop a trip being run for a place nobody can see.
   */
  onDirtyChange?: (dirty: boolean) => void;
};

/** A browser refusal in words a driver can act on. */
function locationProblem(error: GeolocationPositionError): string {
  if (error.code === error.PERMISSION_DENIED) {
    return "Location is blocked. Allow it for this site in the browser, or type a place.";
  }
  if (error.code === error.TIMEOUT) {
    return "Finding your location timed out. Try again or type a place.";
  }
  return "This device could not find its location. Type a place instead.";
}

export function PlaceSearch({
  id,
  label,
  placeholder,
  value,
  onSelect,
  onDirtyChange,
}: PlaceSearchProps) {
  const [text, setText] = useState(value?.name ?? "");
  const [results, setResults] = useState<Place[]>([]);
  const [open, setOpen] = useState(false);
  const [queryActive, setQueryActive] = useState(false);
  const [active, setActive] = useState(0);
  const [loading, setLoading] = useState(false);
  /** The text on screen has been searched, so "nothing found" can be said. */
  const [searched, setSearched] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [locating, setLocating] = useState(false);
  const [locationError, setLocationError] = useState<string | null>(null);
  const wrapperRef = useRef<HTMLDivElement | null>(null);
  /** Enter was pressed before the results arrived: take the first when they do. */
  const takeFirstRef = useRef(false);
  const listId = useId();
  const hintId = useId();

  // The field shows what was typed, the trip uses what was chosen. While the
  // two differ the typed text is not a place yet.
  const typed = text.trim();
  const dirty = typed !== "" && typed !== (value?.name ?? "");
  const dirtyChangeRef = useRef(onDirtyChange);
  useEffect(() => {
    dirtyChangeRef.current = onDirtyChange;
  });
  useEffect(() => {
    dirtyChangeRef.current?.(dirty);
    return () => dirtyChangeRef.current?.(false);
  }, [dirty]);

  useEffect(() => {
    // A scenario or swatch can replace the value without the user touching
    // this field. Do not turn that into a search or an open listbox.
    setText(value?.name ?? "");
    setResults([]);
    setOpen(false);
    setQueryActive(false);
    setSearched(false);
    setError(null);
    setLoading(false);
    takeFirstRef.current = false;
  }, [value?.id, value?.name]);

  function choose(place: Place) {
    takeFirstRef.current = false;
    setText(place.name);
    setOpen(false);
    setQueryActive(false);
    onSelect(place);
  }
  const chooseRef = useRef(choose);
  useEffect(() => {
    chooseRef.current = choose;
  });

  useEffect(() => {
    const query = text.trim();
    if (!queryActive) {
      setLoading(false);
      return;
    }
    if (query.length < 2) {
      setResults([]);
      setLoading(false);
      setError(null);
      return;
    }
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      setLoading(true);
      setError(null);
      searchPlaces(query, controller.signal)
        .then((places) => {
          setSearched(true);
          if (takeFirstRef.current && places[0]) {
            chooseRef.current(places[0]);
            return;
          }
          takeFirstRef.current = false;
          setResults(places);
          setActive(0);
          setOpen(true);
        })
        .catch((caught: unknown) => {
          if (caught instanceof DOMException && caught.name === "AbortError") return;
          takeFirstRef.current = false;
          setResults([]);
          setError(
            caught instanceof Error && caught.message
              ? "Place search is not answering right now. Try again in a moment."
              : "Place search is unavailable",
          );
        })
        .finally(() => setLoading(false));
    }, 350);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [queryActive, text]);

  function close() {
    setOpen(false);
    setQueryActive(false);
  }

  useEffect(() => {
    function onPointerDown(event: MouseEvent) {
      if (!wrapperRef.current?.contains(event.target as Node)) close();
    }
    document.addEventListener("mousedown", onPointerDown);
    return () => document.removeEventListener("mousedown", onPointerDown);
  }, []);

  /** Tabbing away closes the list too; a mouse press outside already did. */
  function onBlur(event: FocusEvent<HTMLDivElement>) {
    if (!wrapperRef.current?.contains(event.relatedTarget as Node | null)) close();
  }

  function locateMe() {
    setLocationError(null);
    if (!("geolocation" in navigator)) {
      setLocationError("This browser cannot share a location. Type a place instead.");
      return;
    }
    setLocating(true);
    navigator.geolocation.getCurrentPosition(
      ({ coords }) => {
        setLocating(false);
        choose({
          id: `current-${coords.latitude.toFixed(5)}-${coords.longitude.toFixed(5)}`,
          name: "Current location",
          detail: `${coords.latitude.toFixed(4)}, ${coords.longitude.toFixed(4)}`,
          lat: coords.latitude,
          lon: coords.longitude,
        });
      },
      (problem) => {
        setLocating(false);
        setLocationError(locationProblem(problem));
      },
      { enableHighAccuracy: false, maximumAge: 60_000, timeout: 10_000 },
    );
  }

  function onKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (!open && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      setOpen(true);
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((current) => Math.min(results.length - 1, current + 1));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((current) => Math.max(0, current - 1));
    } else if (event.key === "Enter") {
      if (open && results[active]) {
        event.preventDefault();
        choose(results[active]!);
      } else if (dirty) {
        // Typed but not chosen. Submitting now would run the trip for the
        // place that was here before, so Enter takes the best match instead.
        event.preventDefault();
        if (results[0] && !loading) choose(results[0]);
        else if (typed.length >= 2) {
          takeFirstRef.current = true;
          setQueryActive(true);
        }
      }
    } else if (event.key === "Escape") {
      setOpen(false);
    }
  }

  const listOpen = open && (results.length > 0 || Boolean(error));
  const nothingFound = dirty && searched && !loading && !error && results.length === 0;
  const unresolved = dirty && !listOpen && !loading;
  const status = loading
    ? "Searching"
    : error
      ? error
      : listOpen
        ? `${results.length} place${results.length === 1 ? "" : "s"} found. Use the arrow keys to choose.`
        : nothingFound
          ? "No place found"
          : "";

  return (
    <div className="field place-search" ref={wrapperRef} onBlur={onBlur}>
      <label htmlFor={id}>{label}</label>
      <div className="place-input-wrap">
        <MapPin size={13} className="place-input-icon" aria-hidden="true" />
        <input
          id={id}
          className="input place-input"
          value={text}
          placeholder={placeholder}
          autoComplete="off"
          spellCheck={false}
          role="combobox"
          aria-expanded={listOpen}
          aria-controls={listOpen ? listId : undefined}
          aria-autocomplete="list"
          aria-activedescendant={listOpen && results[active] ? `${listId}-${active}` : undefined}
          aria-invalid={unresolved || undefined}
          aria-describedby={unresolved ? hintId : undefined}
          onChange={(event) => {
            const next = event.target.value;
            setText(next);
            setSearched(false);
            takeFirstRef.current = false;
            if (next.trim() === "" && value) {
              // Emptied by hand: the same as the clear button.
              setResults([]);
              close();
              onSelect(null);
              return;
            }
            setQueryActive(true);
            setOpen(true);
          }}
          onFocus={() => {
            setQueryActive(true);
            if (results.length > 0) setOpen(true);
          }}
          onKeyDown={onKeyDown}
        />
        {loading && (
          <LoaderCircle size={13} className="place-input-spinner animate-spin" aria-hidden="true" />
        )}
        <button
          type="button"
          className="place-locate"
          aria-label={`Use current location for ${label}`}
          disabled={locating}
          onClick={locateMe}
        >
          {locating ? (
            <LoaderCircle size={14} className="animate-spin" aria-hidden="true" />
          ) : (
            <LocateFixed size={14} aria-hidden="true" />
          )}
        </button>
        {!loading && text && (
          <button
            type="button"
            className="place-input-clear"
            aria-label={`Clear ${label}`}
            onClick={() => {
              setText("");
              setResults([]);
              setSearched(false);
              close();
              onSelect(null);
            }}
          >
            <X size={13} aria-hidden="true" />
          </button>
        )}
      </div>

      {/* Said aloud as it changes; the list itself is announced through the input. */}
      <span className="sr-only" role="status">
        {status}
      </span>

      {listOpen && (
        <div className="search-popover">
          {error && <div className="search-error">{error}</div>}
          <div role="listbox" id={listId} aria-label={`${label} suggestions`}>
            {results.map((place, index) => (
              <button
                key={place.id}
                id={`${listId}-${index}`}
                type="button"
                role="option"
                // Focus stays in the input; the list is driven from there.
                tabIndex={-1}
                aria-selected={index === active}
                className="search-option"
                data-active={index === active}
                onMouseDown={(event) => event.preventDefault()}
                onMouseEnter={() => setActive(index)}
                onClick={() => choose(place)}
              >
                <strong>{place.name}</strong>
                <span>{place.detail}</span>
              </button>
            ))}
          </div>
          <div className="search-attribution">Search by OpenStreetMap / Nominatim</div>
        </div>
      )}

      {locationError && (
        <span className="place-location-error" role="alert">
          {locationError}
        </span>
      )}

      {unresolved && (
        <span className="place-unresolved" id={hintId}>
          {nothingFound
            ? "No place found for that. Try a street, a landmark or a city."
            : value
              ? `Still set to ${value.name}. Pick a place from the list to change it, or press Enter for the best match.`
              : "Pick a place from the list, or press Enter for the best match."}
        </span>
      )}

      {!text && (
        <span className="place-hint">
          <Search size={10} aria-hidden="true" />
          Type a place, address or intersection
        </span>
      )}
    </div>
  );
}
