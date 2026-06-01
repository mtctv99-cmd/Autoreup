import { memo } from 'react';
import { motion } from 'framer-motion';
import { cn } from '../../lib/utils';
import { StatusDot } from '../ui/StatusDot';
import { staggerParent, fadeRise, springTransition } from '../ui/motion-tokens';
import type { Icon } from '../icons';

type Tone = 'ok' | 'warn' | 'neutral';

const toneRing: Record<Tone, string> = {
  ok: 'border-emerald-500/30',
  warn: 'border-primary/40',
  neutral: 'border-border',
};

export type StatTileData = {
  key: string;
  label: string;
  value: string;
  hint?: string;
  tone?: Tone;
  icon?: Icon;
  // span across the bento grid: feature tile spans 2 cols on lg
  feature?: boolean;
  pulse?: boolean;
};

const dotTone = (tone: Tone) => (tone === 'ok' ? 'live' : tone === 'warn' ? 'error' : 'idle');

/*
  Bento 2.0 stat grid. Fractional layout (feature tile spans wider), diffusion
  shadows, mono numerals for data. Reveal is staggered with spring physics.
  Memoized + isolated so perpetual breathing dots never re-render the page.
*/
function StatTilesImpl({ tiles }: { tiles: StatTileData[] }) {
  return (
    <motion.div
      className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4"
      variants={staggerParent}
      initial="hidden"
      animate="show"
    >
      {tiles.map((tile) => {
        const tone = tile.tone ?? 'neutral';
        const IconCmp = tile.icon;
        return (
          <motion.div
            key={tile.key}
            variants={fadeRise}
            whileHover={{ y: -3, transition: springTransition }}
            className={cn(
              'flex flex-col justify-between gap-4 rounded-bento border bg-surface p-6 shadow-diffuse',
              toneRing[tone],
              tile.feature ? 'lg:col-span-2' : '',
            )}
          >
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-semibold uppercase tracking-[0.16em] text-content-subtle">
                {tile.label}
              </span>
              {IconCmp ? (
                <span className="text-content-subtle">
                  <IconCmp size={18} />
                </span>
              ) : (
                <StatusDot tone={dotTone(tone)} pulse={tile.pulse} />
              )}
            </div>
            <div>
              <p className="font-mono text-3xl font-semibold tracking-tight text-content">
                {tile.value}
              </p>
              {tile.hint ? (
                <p className="mt-1 text-xs text-content-subtle">{tile.hint}</p>
              ) : null}
            </div>
          </motion.div>
        );
      })}
    </motion.div>
  );
}

export const StatTiles = memo(StatTilesImpl);
