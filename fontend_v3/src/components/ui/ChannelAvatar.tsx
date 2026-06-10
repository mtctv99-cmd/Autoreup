import React from "react";
import PlatformIcon from "./PlatformIcon";

/* ── Props ── */

export type ChannelAvatarProps = {
  platform?: string;
  name: string;
  meta?: string;
  size?: "sm" | "md";
  className?: string;
};

/* ── Size map ── */

const gapMap = { sm: "gap-2", md: "gap-3" } as const;
const nameSizeMap = { sm: "text-xs", md: "text-sm" } as const;
const metaSizeMap = { sm: "text-[10px]", md: "text-xs" } as const;
const iconSizeMap = { sm: "sm" as const, md: "md" as const };

/* ── Component ── */

const ChannelAvatar = React.memo(function ChannelAvatar({
  platform,
  name,
  meta,
  size = "sm",
  className = "",
}: ChannelAvatarProps) {
  return (
    <span className={`inline-flex items-center ${gapMap[size]} ${className}`}>
      {platform && <PlatformIcon platform={platform} size={iconSizeMap[size]} />}
      <span className="flex flex-col leading-tight">
        <span className={`${nameSizeMap[size]} font-medium text-content`}>{name}</span>
        {meta && (
          <span className={`${metaSizeMap[size]} text-content-muted`}>{meta}</span>
        )}
      </span>
    </span>
  );
});

export default ChannelAvatar;
export { ChannelAvatar };
