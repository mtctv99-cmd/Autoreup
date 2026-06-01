import { cn } from '../../lib/utils';

type CardProps = React.HTMLAttributes<HTMLDivElement> & {
  as?: 'div' | 'section' | 'article';
  inset?: boolean;
};

/*
  Surface container. Elevation (diffusion shadow) communicates hierarchy;
  grouping otherwise prefers borders + negative space. Tinted shadow blends
  with the background hue per the materiality rules.
*/
export function Card({ className, as: Tag = 'div', inset = false, ...props }: CardProps) {
  return (
    <Tag
      className={cn(
        'rounded-card border border-border bg-surface shadow-diffuse',
        'transition-shadow duration-300 ease-spring hover:shadow-diffuse-lg',
        inset ? 'p-6 sm:p-8' : '',
        className,
      )}
      {...props}
    />
  );
}

export function CardHeader({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return <div className={cn('flex items-center justify-between gap-3', className)} {...props} />;
}

export function CardTitle({ className, ...props }: React.HTMLAttributes<HTMLHeadingElement>) {
  return <h2 className={cn('text-sm font-semibold tracking-tight text-content', className)} {...props} />;
}
