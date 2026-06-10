import { memo, type ReactNode } from "react";
import { motion } from "framer-motion";
import { staggerParent, fadeRise } from "../ui/motion-tokens";
import { StatusIndicator } from "../ui/StatusIndicator";

interface Tile {
  key: string;
  label: string;
  value: string | number;
  hint?: string;
  tone?: "live" | "error" | "idle" | "warning";
  icon?: ReactNode;
  feature?: boolean;
  pulse?: boolean;
}

interface StatTilesProps {
  tiles: Tile[];
}

const StatTiles = memo(function StatTiles({ tiles }: StatTilesProps) {
  return (
    <motion.div
      className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4"
      variants={staggerParent}
      initial="hidden"
      animate="visible"
    >
      {tiles.map((tile) => (
        <motion.div
          key={tile.key}
          variants={fadeRise}
          whileHover={{ y: -3 }}
          className={
            "rounded-bento border bg-surface p-6 shadow-diffuse" +
            (tile.feature ? " lg:col-span-2" : "")
          }
        >
          <div className="flex items-center justify-between mb-3">
            <span className="text-[11px] font-semibold uppercase tracking-[0.16em] text-content-subtle">
              {tile.label}
            </span>
            <div className="flex items-center gap-2">
              {tile.tone && (
                <StatusIndicator
                  tone={tile.tone}
                  pulse={tile.pulse}
                  size={7}
                />
              )}
              {tile.icon}
            </div>
          </div>
          <div className="font-mono text-3xl font-semibold tracking-tight text-content">
            {tile.value}
          </div>
          {tile.hint && (
            <p className="text-xs text-content-subtle mt-1">{tile.hint}</p>
          )}
        </motion.div>
      ))}
    </motion.div>
  );
});

export { StatTiles };
export type { StatTilesProps, Tile };
