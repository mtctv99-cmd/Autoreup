import { cn } from '../../lib/utils';

type Variant = 'primary' | 'secondary' | 'ghost' | 'danger';
type Size = 'sm' | 'md';

type ButtonProps = React.ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: Variant;
  size?: Size;
};

const base =
  'inline-flex items-center justify-center gap-2 rounded-xl font-medium ' +
  'transition-all duration-200 ease-spring focus-visible:outline-none ' +
  'focus-visible:ring-2 focus-visible:ring-primary/30 focus-visible:ring-offset-2 ' +
  'focus-visible:ring-offset-background active:scale-[0.98] active:translate-y-px ' +
  'disabled:cursor-not-allowed disabled:opacity-60 disabled:active:scale-100';

const variants: Record<Variant, string> = {
  primary:
    'bg-primary text-primary-contrast shadow-[inset_0_1px_0_rgba(255,255,255,0.12)] hover:brightness-[1.05]',
  secondary:
    'border border-border bg-surface text-content-muted hover:bg-surface-muted hover:text-content',
  ghost: 'text-content-muted hover:bg-surface-muted hover:text-content',
  danger: 'bg-primary/10 text-primary hover:bg-primary/15',
};

const sizes: Record<Size, string> = {
  sm: 'px-3 py-1.5 text-xs',
  md: 'px-4 py-2 text-sm',
};

export function Button({
  className,
  variant = 'primary',
  size = 'md',
  type = 'button',
  ...props
}: ButtonProps) {
  return (
    <button
      type={type}
      className={cn(base, variants[variant], sizes[size], className)}
      {...props}
    />
  );
}
