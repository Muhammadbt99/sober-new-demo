import { ApiError, ContractError, NetworkError } from "@/lib/api";

/** What went wrong, in words for the person using the app. */
export function errorMessage(error: unknown): string {
  if (error instanceof NetworkError) {
    return "S.O.B.E.R. can't be reached right now. Check your connection and try again.";
  }
  if (error instanceof ContractError) {
    return "The answer came back in a form this version of the app can't read. Reload the page and try again.";
  }
  if (error instanceof ApiError) {
    if (error.status === 502 && /no routes/i.test(error.message)) {
      return "No drivable route was found between these two places.";
    }
    if (error.status === 504 || /provider failed/i.test(error.message)) {
      return "The routing services did not answer in time. Try again in a moment.";
    }
    if (error.status >= 500) {
      return "Something went wrong while working this out. Try again in a moment.";
    }
    return error.message;
  }
  if (error instanceof Error) return error.message;
  return "Something went wrong.";
}

/** The same failure for whoever runs the service; kept behind "Technical details". */
export function errorDetail(error: unknown): string | null {
  if (error instanceof NetworkError) {
    return "No response from the API. When running locally, start the Flask server on port 5000.";
  }
  if (error instanceof ContractError) {
    return `${error.path} — ${error.issues.slice(0, 3).join("; ")}`;
  }
  if (error instanceof ApiError) return `HTTP ${error.status}: ${error.message}`;
  return null;
}
