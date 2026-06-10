import { clsx, type ClassValue } from 'clsx';
import { twMerge } from 'tailwind-merge';

function cn(...inputs: ClassValue[]): string {
  return twMerge(clsx(inputs));
}

function isRunning(status: string): boolean {
  return ['running', 'active', 'processing', 'initializing'].includes(status);
}

function isDone(status: string): boolean {
  return ['completed', 'success', 'published'].includes(status);
}

function isFailed(status: string): boolean {
  return ['failed', 'error', 'dead', 'cancelled'].includes(status);
}

function isPending(status: string): boolean {
  return ['pending', 'queued', 'idle', 'paused'].includes(status);
}

export { cn, isRunning, isDone, isFailed, isPending };
