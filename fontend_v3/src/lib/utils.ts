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

export interface LanguageFlagInfo {
  flag: string;
  code: string;
  name: string;
}

export function getLanguageFlag(lang?: string): LanguageFlagInfo {
  const code = (lang || '').toLowerCase().trim();
  switch (code) {
    case 'vi':
    case 'vn':
    case 'vietnamese':
      return { flag: '🇻🇳', code: 'VI', name: 'Tiếng Việt' };
    case 'th':
    case 'thai':
      return { flag: '🇹🇭', code: 'TH', name: 'Tiếng Thái' };
    case 'km':
    case 'kh':
    case 'khmer':
    case 'cambodia':
      return { flag: '🇰🇭', code: 'KM', name: 'Tiếng Khmer' };
    case 'zh':
    case 'cn':
    case 'chinese':
      return { flag: '🇨🇳', code: 'ZH', name: 'Tiếng Trung' };
    case 'en':
    case 'us':
    case 'english':
      return { flag: '🇺🇸', code: 'EN', name: 'Tiếng Anh' };
    case 'id':
    case 'indonesia':
      return { flag: '🇮🇩', code: 'ID', name: 'Tiếng Indo' };
    case 'ja':
    case 'jp':
    case 'japanese':
      return { flag: '🇯🇵', code: 'JA', name: 'Tiếng Nhật' };
    case 'ko':
    case 'kr':
    case 'korean':
      return { flag: '🇰🇷', code: 'KO', name: 'Tiếng Hàn' };
    case 'ms':
    case 'malay':
      return { flag: '🇲🇾', code: 'MS', name: 'Tiếng Mã Lai' };
    case 'la':
    case 'lao':
      return { flag: '🇱🇦', code: 'LA', name: 'Tiếng Lào' };
    default:
      return { flag: '🌐', code: (code || '??').toUpperCase(), name: code || 'Chưa rõ' };
  }
}

export { cn, isRunning, isDone, isFailed, isPending };
