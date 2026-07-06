import { useState, useEffect, useCallback } from "react";
import { createPortal } from "react-dom";
import { motion, AnimatePresence } from "framer-motion";
import { X } from "../lib/icons";

export interface ToastMessage {
  id: string;
  type: "success" | "error" | "info" | "warning";
  message: string;
  duration?: number;
}

/* ── Global store ── */
type Listener = () => void;
let store: ToastMessage[] = [];
const listeners = new Set<Listener>();
let nextId = 0;

/* dismiss timer tracking (supports pause/resume on hover) */
const timeoutMap = new Map<string, number>();
const pendingMap = new Map<string, { remaining: number; startTime: number }>();

function emit() {
  listeners.forEach((fn) => fn());
}

function scheduleDismiss(id: string, ms: number) {
  if (ms <= 0) return;
  pendingMap.set(id, { remaining: ms, startTime: Date.now() });
  timeoutMap.set(id, window.setTimeout(() => remove(id), ms));
}

function add(t: Omit<ToastMessage, "id">) {
  const id = `toast-${++nextId}`;
  store = [...store, { ...t, id }];
  emit();
  scheduleDismiss(id, t.duration ?? 4000);
}

function remove(id: string) {
  const tid = timeoutMap.get(id);
  if (tid !== undefined) { clearTimeout(tid); timeoutMap.delete(id); }
  pendingMap.delete(id);
  store = store.filter((t) => t.id !== id);
  emit();
}

/** Pause the auto-dismiss timer for a toast (call on mouseEnter). */
export function pauseDismiss(id: string) {
  const entry = pendingMap.get(id);
  const tid = timeoutMap.get(id);
  if (!entry || tid === undefined) return;
  clearTimeout(tid);
  timeoutMap.delete(id);
  const elapsed = Date.now() - entry.startTime;
  entry.remaining = Math.max(0, entry.remaining - elapsed);
}

/** Resume the auto-dismiss timer (call on mouseLeave). */
export function resumeDismiss(id: string) {
  const entry = pendingMap.get(id);
  if (!entry || entry.remaining <= 0) return;
  scheduleDismiss(id, entry.remaining);
}

/** Imperative call — works outside React components. */
export function showToast(
  type: ToastMessage["type"],
  message: string,
  duration?: number,
) {
  add({ type, message, duration });
}

/* ── React hook ── */
export function useToast() {
  const show = useCallback(
    (type: ToastMessage["type"], message: string, duration?: number) => {
      add({ type, message, duration });
    },
    [],
  );
  return { showToast: show };
}

/* ── Container ── */
/* NOTE: Colors are hardcoded Tailwind utility classes rather than CSS variables.
   Acceptable here — single-component file, no theme-token system needed. */
const TYPE_STYLES: Record<
  ToastMessage["type"],
  string
> = {
  success:
    "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300",
  error:
    "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300",
  warning:
    "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-300",
  info:
    "border-blue-200 bg-blue-50 text-blue-700 dark:border-blue-800 dark:bg-blue-950/30 dark:text-blue-300",
};

function ToastContainer() {
  const [items, setItems] = useState<ToastMessage[]>([]);

  useEffect(() => {
    const listener: Listener = () => setItems([...store]);
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  }, []);

  return createPortal(
    <div
      className="fixed right-4 top-4 z-[9999] flex max-w-sm flex-col gap-2"
      aria-live="polite"
      role="status"
    >
      <AnimatePresence initial={false}>
        {items.map((t) => (
          <motion.div
            key={t.id}
            initial={{ opacity: 0, x: 80, scale: 0.95 }}
            animate={{ opacity: 1, x: 0, scale: 1 }}
            exit={{ opacity: 0, x: 80, scale: 0.95 }}
            transition={{ type: "spring", stiffness: 400, damping: 28 }}
            onMouseEnter={() => pauseDismiss(t.id)}
            onMouseLeave={() => resumeDismiss(t.id)}
            className={`flex items-start gap-2 rounded-xl border px-4 py-3 text-sm shadow-lg ${TYPE_STYLES[t.type]}`}
          >
            <span className="flex-1 leading-5">{t.message}</span>
            <button
              type="button"
              onClick={() => remove(t.id)}
              className="mt-0.5 shrink-0 rounded p-0.5 opacity-60 transition-opacity hover:opacity-100"
              aria-label="Dismiss notification"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </motion.div>
        ))}
      </AnimatePresence>
    </div>,
    document.body,
  );
}

export { ToastContainer };
