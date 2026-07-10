export { Button, default as ButtonDefault } from "./Button";
export type { ButtonProps } from "./Button";

export { Badge } from "./Badge";
export type { BadgeProps } from "./Badge";

export { Card, CardHeader, CardTitle } from "./Card";
export type { CardProps, CardHeaderProps, CardTitleProps } from "./Card";

export { PageHeader } from "./PageHeader";
export type { PageHeaderProps } from "./PageHeader";

export { Skeleton, SkeletonText, SkeletonTable, SkeletonCards, SkeletonPanel } from "./Skeleton";

export { EmptyState } from "./EmptyState";
export type { EmptyStateProps } from "./EmptyState";

export { Field, Input, inputClass } from "./Field";
export type { FieldProps, InputProps } from "./Field";

export { StatusIndicator } from "./StatusIndicator";
export type { StatusIndicatorProps } from "./StatusIndicator";

export { PlatformIcon, default as PlatformIconDefault } from "./PlatformIcon";
export type { PlatformIconProps } from "./PlatformIcon";

export { ChannelAvatar, default as ChannelAvatarDefault } from "./ChannelAvatar";
export type { ChannelAvatarProps } from "./ChannelAvatar";

/* ── Motion / animation tokens ── */
export const motionTokens = {
  spring: { type: "spring" as const, stiffness: 300, damping: 25 },
  springSnap: { type: "spring" as const, stiffness: 500, damping: 35 },
  fadeIn: { initial: { opacity: 0 }, animate: { opacity: 1 }, exit: { opacity: 0 } },
  slideUp: {
    initial: { opacity: 0, y: 12 },
    animate: { opacity: 1, y: 0 },
    exit: { opacity: 0, y: -8 },
  },
  scaleIn: {
    initial: { opacity: 0, scale: 0.95 },
    animate: { opacity: 1, scale: 1 },
    exit: { opacity: 0, scale: 0.95 },
  },
} as const;
