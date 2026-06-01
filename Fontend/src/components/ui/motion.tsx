import { motion } from 'framer-motion';
import { staggerParent, fadeRise } from './motion-tokens';

export function StaggerGrid({ className, children }: { className?: string; children: React.ReactNode }) {
  return (
    <motion.div className={className} variants={staggerParent} initial="hidden" animate="show">
      {children}
    </motion.div>
  );
}

export function StaggerItem({ className, children }: { className?: string; children: React.ReactNode }) {
  return (
    <motion.div className={className} variants={fadeRise}>
      {children}
    </motion.div>
  );
}
