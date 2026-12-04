import { Component, type ErrorInfo, type ReactNode } from "react";

type Props = {
  /** What to show instead. `retry` clears the error and renders the children again. */
  fallback: (error: Error, retry: () => void) => ReactNode;
  children: ReactNode;
};

/**
 * Stops one broken part from blanking the whole page. Without it a render
 * error anywhere (or a device with no WebGL for the map) left only the dark
 * background, with nothing to say what had happened.
 */
export class ErrorBoundary extends Component<Props, { error: Error | null }> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("[S.O.B.E.R] a part of the page failed", error, info.componentStack);
  }

  retry = () => this.setState({ error: null });

  render() {
    return this.state.error
      ? this.props.fallback(this.state.error, this.retry)
      : this.props.children;
  }
}
