import { useId } from 'react';
import { cn } from '../../lib/utils';

type FieldProps = {
  label: string;
  htmlFor?: string;
  helper?: string;
  error?: string;
  className?: string;
  children: (props: { id: string; 'aria-invalid'?: boolean; 'aria-describedby'?: string }) => React.ReactNode;
};

/*
  Form field wrapper enforcing the data/form pattern: label above input,
  helper text in markup, error text below the input, gap-2 block spacing.
*/
export function Field({ label, helper, error, className, children }: FieldProps) {
  const autoId = useId();
  const describedBy = error ? `${autoId}-error` : helper ? `${autoId}-helper` : undefined;
  return (
    <div className={cn('flex flex-col gap-2', className)}>
      <label htmlFor={autoId} className="text-xs font-medium text-content-muted">
        {label}
      </label>
      {children({ id: autoId, 'aria-invalid': error ? true : undefined, 'aria-describedby': describedBy })}
      {error ? (
        <p id={`${autoId}-error`} className="text-xs font-medium text-primary">
          {error}
        </p>
      ) : helper ? (
        <p id={`${autoId}-helper`} className="text-xs text-content-subtle">
          {helper}
        </p>
      ) : null}
    </div>
  );
}

export const inputClass =
  'w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content ' +
  'placeholder:text-content-subtle transition-colors duration-200 ' +
  'focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20 ' +
  'disabled:cursor-not-allowed disabled:opacity-60';

export function Input(props: React.InputHTMLAttributes<HTMLInputElement>) {
  return <input {...props} className={cn(inputClass, props.className)} />;
}
