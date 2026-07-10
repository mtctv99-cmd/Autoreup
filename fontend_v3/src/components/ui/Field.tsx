import { forwardRef, type InputHTMLAttributes, type ReactNode } from "react";
import { cn } from "../../lib/utils";

/* ── Shared input class ── */
const inputClass =
  "w-full rounded-xl border border-border bg-surface/95 px-4 py-2.5 text-sm text-content placeholder:text-content-subtle transition-colors focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20 disabled:opacity-60";

/* ── Input sub-component ── */
interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  className?: string;
}

const Input = forwardRef<HTMLInputElement, InputProps>(
  ({ className, ...props }, ref) => (
    <input ref={ref} className={cn(inputClass, className)} {...props} />
  )
);
Input.displayName = "Input";

/* ── Field wrapper ── */
interface FieldProps {
  label: string;
  helper?: string;
  error?: string;
  id?: string;
  required?: boolean;
  children: ReactNode;
  className?: string;
}

function Field({
  label,
  helper,
  error,
  id,
  required,
  children,
  className,
}: FieldProps) {
  return (
    <div className={cn("flex flex-col gap-1.5", className)}>
      <label
        htmlFor={id}
        className="text-xs font-medium text-content"
      >
        {label}
        {required && <span className="text-rose-500 ml-0.5">*</span>}
      </label>
      {children}
      {helper && !error && (
        <p className="text-xs text-content-subtle">{helper}</p>
      )}
      {error && <p className="text-xs text-rose-500">{error}</p>}
    </div>
  );
}

export { Field, Input, inputClass };
export type { FieldProps, InputProps };
