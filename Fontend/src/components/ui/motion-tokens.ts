import type { Variants } from 'framer-motion';

/* Spring physics + reveal variants. Kept separate from components so
   react-refresh (Fast Refresh) stays happy. */
export const springTransition = { type: 'spring', stiffness: 100, damping: 20 } as const;

export const staggerParent: Variants = {
  hidden: { opacity: 1 },
  show: {
    opacity: 1,
    transition: { staggerChildren: 0.06, delayChildren: 0.04 },
  },
};

export const fadeRise: Variants = {
  hidden: { opacity: 0, y: 12 },
  show: { opacity: 1, y: 0, transition: springTransition },
};
