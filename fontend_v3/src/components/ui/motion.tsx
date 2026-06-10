import { type HTMLMotionProps, motion } from "framer-motion";
import { staggerParent, fadeRise } from "./motion-tokens";

interface StaggerGridProps extends HTMLMotionProps<"div"> {
  children: React.ReactNode;
}

function StaggerGrid({ children, ...props }: StaggerGridProps) {
  return (
    <motion.div
      variants={staggerParent}
      initial="hidden"
      animate="visible"
      {...props}
    >
      {children}
    </motion.div>
  );
}

interface StaggerItemProps extends HTMLMotionProps<"div"> {
  children: React.ReactNode;
}

function StaggerItem({ children, ...props }: StaggerItemProps) {
  return (
    <motion.div variants={fadeRise} {...props}>
      {children}
    </motion.div>
  );
}

export { StaggerGrid, StaggerItem };
export type { StaggerGridProps, StaggerItemProps };
