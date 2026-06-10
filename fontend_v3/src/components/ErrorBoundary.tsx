import { Component, type ErrorInfo, type ReactNode } from "react";

interface ErrorBoundaryProps {
  children: ReactNode;
  fallback?: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
  error: Error | null;
}

class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { hasError: true, error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error("ErrorBoundary caught:", error, info.componentStack);
  }

  handleReload = () => {
    window.location.reload();
  };

  handleReset = () => {
    this.setState({ hasError: false, error: null });
  };

  render() {
    if (this.state.hasError) {
      if (this.props.fallback) return this.props.fallback;

      return (
        <div className="flex items-center justify-center min-h-[240px] p-8">
          <div className="max-w-md w-full rounded-card border border-rose-300 bg-surface p-6 shadow-diffuse">
            <h2 className="text-lg font-semibold text-content">
              Something went wrong
            </h2>
            {this.state.error?.message && (
              <pre className="mt-3 text-xs text-rose-600 bg-rose-50 rounded-lg p-3 overflow-auto max-h-[160px]">
                {this.state.error.message}
              </pre>
            )}
            <div className="flex gap-3 mt-5">
              <button
                type="button"
                className="border border-border rounded-xl px-4 py-2 text-sm"
                onClick={this.handleReload}
              >
                Reload
              </button>
              <button
                type="button"
                className="bg-primary text-primary-contrast rounded-xl px-4 py-2 text-sm"
                onClick={this.handleReset}
              >
                Reset
              </button>
            </div>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}

export default ErrorBoundary;
export { ErrorBoundary };
