import React from "react";

/* ── Platform config map ── */

type PlatformConfig = {
  bg: string;
  textColor: string;
  abbr: string;
  label: string;
};

const platformConfigs: Record<string, PlatformConfig> = {
  facebook: { bg: "bg-[#1877F2]", textColor: "text-white", abbr: "FB", label: "Facebook" },
  tiktok: { bg: "bg-black dark:bg-white", textColor: "text-white dark:text-black", abbr: "TK", label: "TikTok" },
  youtube: { bg: "bg-[#FF0000]", textColor: "text-white", abbr: "YT", label: "YouTube" },
  bilibili: { bg: "bg-[#00A1D6]", textColor: "text-white", abbr: "BL", label: "Bilibili" },
};

const defaultConfig: PlatformConfig = {
  bg: "bg-surface-muted",
  textColor: "text-content-muted",
  abbr: "??",
  label: "Unknown",
};

function getConfig(platform: string): PlatformConfig {
  return platformConfigs[platform] ?? defaultConfig;
}

function getAbbr(platform: string, config: PlatformConfig): string {
  if (config !== defaultConfig) return config.abbr;
  if (platform.length >= 2) return platform.slice(0, 2).toUpperCase();
  return platform.toUpperCase();
}

/* ── Size map ── */

const sizeMap = {
  sm: "h-5 w-5 text-[9px]",
  md: "h-7 w-7 text-xs",
  lg: "h-9 w-9 text-sm",
} as const;

const labelSizeMap = {
  sm: "text-xs",
  md: "text-sm",
  lg: "text-base",
} as const;

/* ── Props ── */

export type PlatformIconProps = {
  platform: string;
  size?: "sm" | "md" | "lg";
  showLabel?: boolean;
  className?: string;
};

/* ── Component ── */

const PlatformIcon = React.memo(function PlatformIcon({
  platform,
  size = "sm",
  showLabel = false,
  className = "",
}: PlatformIconProps) {
  const config = getConfig(platform);
  const abbr = getAbbr(platform, config);

  const badge = (
    <span
      className={`inline-flex items-center justify-center rounded-lg font-semibold leading-none ${config.bg} ${config.textColor} ${sizeMap[size]} ${className}`}
      aria-label={config.label}
    >
      {abbr}
    </span>
  );

  if (!showLabel) return badge;

  return (
    <span className="inline-flex items-center gap-1.5">
      {badge}
      <span className={`${labelSizeMap[size]} font-medium text-content-muted`}>
        {config.label}
      </span>
    </span>
  );
});

export default PlatformIcon;
export { PlatformIcon };
