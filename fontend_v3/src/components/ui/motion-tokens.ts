const springTransition = { type: 'spring' as const, stiffness: 100, damping: 20 };
const fastSpring = { type: 'spring' as const, stiffness: 140, damping: 16 };

const fadeRise = {
  hidden: { opacity: 0, y: 16 },
  visible: { opacity: 1, y: 0 },
};

const staggerParent = {
  hidden: {},
  visible: { transition: { staggerChildren: 0.06 } },
};

const slideInL = {
  hidden: { opacity: 0, x: -12 },
  visible: { opacity: 1, x: 0 },
};

export { springTransition, fastSpring, fadeRise, staggerParent, slideInL };
