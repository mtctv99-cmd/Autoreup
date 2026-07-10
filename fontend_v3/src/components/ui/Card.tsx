import { type HTMLAttributes, type ReactNode } from "react";
import { cn } from "../../lib/utils";

interface CardProps extends HTMLAttributes<HTMLElement> {
  as?: "div" | "section" | "article";
  inset?: boolean;
  children: ReactNode;
}

function Card({
  as: Tag = "div",
  inset = false,
  className,
  children,
  ...props
}: CardProps) {
  return (
    <Tag
      className={cn(
        "rounded-card border border-border/80 bg-surface/95 shadow-diffuse backdrop-blur transition-all duration-300 hover:border-border-strong hover:shadow-diffuse-lg",
        inset && "p-6",
        className,
      )}
      {...props}
    >
      {children}
    </Tag>
  );
}

interface CardHeaderProps extends HTMLAttributes<HTMLDivElement> {
  children: ReactNode;
}

function CardHeader({ className, children, ...props }: CardHeaderProps) {
  return (
    <div
      className={cn("flex items-center justify-between gap-3", className)}
      {...props}
    >
      {children}
    </div>
  );
}

interface CardTitleProps extends HTMLAttributes<HTMLHeadingElement> {
  children: ReactNode;
}

function CardTitle({ className, children, ...props }: CardTitleProps) {
  return (
    <h3
      className={cn(
        "text-sm font-semibold tracking-tight text-content",
        className,
      )}
      {...props}
    >
      {children}
    </h3>
  );
}

export { Card, CardHeader, CardTitle };
export type { CardProps, CardHeaderProps, CardTitleProps };
