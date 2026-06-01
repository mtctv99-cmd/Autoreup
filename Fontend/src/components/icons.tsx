/*
  Central icon adapter. The project standardizes on @phosphor-icons/react
  (per design system). Components import from here using stable, semantic
  names so the underlying icon set can evolve without touching call sites.
  A global IconContext sets a single, consistent weight ("regular") to
  satisfy the "standardize stroke globally" rule.
*/
export { IconContext } from '@phosphor-icons/react';
export type { Icon, IconProps } from '@phosphor-icons/react';

import {
  Pulse,
  ChartBar,
  ChartLineUp,
  CheckCircle,
  CheckSquare,
  CaretDown,
  CaretUp,
  ArrowSquareOut,
  CircleNotch,
  List,
  Plus,
  ArrowsClockwise,
  ArrowsCounterClockwise,
  ArrowClockwise,
  ArrowCounterClockwise,
  HardDrives,
  Trash,
  TrendUp,
  WifiHigh,
  WifiSlash,
  XCircle,
  SquaresFour,
  Playlist,
  GearSix,
  SlidersHorizontal,
  CloudArrowUp,
  X,
  ClipboardText,
  QrCode,
  ShieldWarning,
  ShieldCheck,
  DeviceMobile,
  Timer,
  MagnifyingGlass,
  Funnel,
  WarningCircle,
  Warning,
  Info,
  Bug,
  ArrowLeft,
  Circle,
  MinusCircle,
  Globe,
  FloppyDisk,
  Power,
  FilmSlate,
  Sun,
  Moon,
  Check,
} from '@phosphor-icons/react';

// Semantic re-exports keyed by the names already used across the app.
export const Activity = Pulse;
export const BarChart3 = ChartBar;
export const TrendingUp = TrendUp;
export const CheckCircle2 = CheckCircle;
export const ChevronDown = CaretDown;
export const ChevronUp = CaretUp;
export const ExternalLink = ArrowSquareOut;
export const Loader2 = CircleNotch;
export const LoaderCircle = CircleNotch;
export const Menu = List;
export const RefreshCw = ArrowsClockwise;
export const RefreshCcw = ArrowsCounterClockwise;
export const RotateCw = ArrowClockwise;
export const RotateCcw = ArrowCounterClockwise;
export const Server = HardDrives;
export const Trash2 = Trash;
export const Wifi = WifiHigh;
export const WifiOff = WifiSlash;
export const LayoutDashboard = SquaresFour;
export const ListVideo = Playlist;
export const Settings = GearSix;
export const Settings2 = SlidersHorizontal;
export const UploadCloud = CloudArrowUp;
export const ClipboardPaste = ClipboardText;
export const ShieldAlert = ShieldWarning;
export const Smartphone = DeviceMobile;
export const Search = MagnifyingGlass;
export const Filter = Funnel;
export const AlertCircle = WarningCircle;
export const AlertTriangle = Warning;
export const Save = FloppyDisk;
export const Film = FilmSlate;

export {
  CheckCircle,
  CheckSquare,
  Plus,
  XCircle,
  X,
  QrCode,
  Timer,
  Info,
  Bug,
  ArrowLeft,
  Circle,
  MinusCircle,
  Globe,
  ShieldCheck,
  Power,
  ChartLineUp,
  Sun,
  Moon,
  Check,
};
