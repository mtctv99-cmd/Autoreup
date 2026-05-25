export type AIProviderConfig = {
  id: number;
  name: string;
  provider_type: 'openai_compatible' | 'ollama' | 'copilot';
  base_url: string;
  api_key?: string;
  cached_models: string[];
  created_at?: string;
  updated_at?: string;
};

export type TranslationTierConfig = {
  provider: string;
  model: string;
  enabled: boolean;
  base_url?: string;
  api_key?: string;
  provider_id?: number;
  provider_name?: string;
  batch_size?: number;
};

export type BlurRegion = {
  x: number;
  y: number;
  w: number;
  h: number;
  sigma: number;
};

export type RenderProfile = {
  id?: string;
  name: string;
  description?: string;
  enabled?: boolean;
  final_speed: number;
  workflow: {
    mode: 'tts_dubbed' | 'subtitle_only';
  };
  sync: {
    pre_slow_ratio: number;
    silence_threshold_db: number;
    safe_margin_seconds: number;
    max_additional_speed: number;
    min_additional_speed: number;
  };
  video: {
    output_scale: number;
    orientation: 'horizontal' | 'vertical';
    zoom: number;
    crop_w?: number | null;
    crop_h?: number | null;
    crop_x?: number | null;
    crop_y?: number | null;
    flip: boolean;
    crop_offset_x: number;
    crop_offset_y: number;
    background_blur: boolean;
    blur_regions: BlurRegion[];
  };
  subtitle: {
    enabled: boolean;
    font_family: string;
    font_size: number;
    font_color: string;
    secondary_color: string;
    outline_width: number;
    outline_color: string;
    back_color: string;
    shadow: number;
    /** Preset hoặc manual — manual dùng x,y (PlayRes ASS 1920×1080) */
    position: 'bottom' | 'top' | 'center' | 'manual';
    margin_v: number;
    margin_l: number;
    margin_r: number;
    bold: boolean;
    italic: boolean;
    underline: boolean;
    strikeout: boolean;
    scale_x: number;
    scale_y: number;
    spacing: number;
    angle: number;
    border_style: number;
    encoding: number;
    alignment: 'center' | 'left' | 'right';
    x?: number | null;
    y?: number | null;
  };
  logo: {
    enabled: boolean;
    path: string;
    scale: number;
    opacity: number;
    position: 'top-right' | 'top-left' | 'bottom-right' | 'bottom-left' | 'manual';
    x?: number | null;
    y?: number | null;
    margin_h: number;
    margin_v: number;
  };
  lip_sync: {
    enabled: boolean;
    model: string;
    resize_factor: number;
  };
  tts: {
    voice_id: string;
    engine: 'tiktok' | 'edge' | 'gtts' | 'f5';
    rate: string;
    volume: string;
  };
  translation: {
    target_lang: string;
    tiers: string[];
    tier_configs?: TranslationTierConfig[];
  };
};

export const renderTranslationProviders = [
  'oswe_vscode_prime',
  'gpt_5',
  'gpt_5_mini',
  'minimax',
  'ollama_cloud',
  'gemma',
  'translategemma',
];

export function cloneRenderValue<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

export function ensureTierConfigs(profile: RenderProfile): RenderProfile {
  const translation = profile.translation ?? { target_lang: 'vi', tiers: [] };
  const tierConfigs =
    translation.tier_configs && translation.tier_configs.length > 0
      ? translation.tier_configs
      : (translation.tiers || []).map((provider) => ({
          provider,
          model: '',
          enabled: true,
          base_url: '',
          api_key: '',
        }));

  return {
    ...profile,
    translation: {
      ...translation,
      target_lang: translation.target_lang || 'vi',
      tiers: tierConfigs.filter((tier) => tier.enabled).map((tier) => tier.provider),
      tier_configs: tierConfigs,
    },
  };
}

export function ensureRenderProfile(profile: RenderProfile): RenderProfile {
  const persisted = profile as RenderProfile & { config?: Partial<RenderProfile> };
  const flattened = persisted.config ? { ...persisted.config, ...profile } : profile;
  delete (flattened as { config?: unknown }).config;
  const normalized = ensureTierConfigs(flattened as RenderProfile);

  return {
    ...normalized,
    final_speed: normalized.final_speed ?? 1,
    workflow: {
      mode: normalized.workflow?.mode ?? 'tts_dubbed',
    },
    sync: {
      pre_slow_ratio: normalized.sync?.pre_slow_ratio ?? 0.9,
      silence_threshold_db: normalized.sync?.silence_threshold_db ?? -30,
      safe_margin_seconds: normalized.sync?.safe_margin_seconds ?? 0.1,
      max_additional_speed: normalized.sync?.max_additional_speed ?? 1.15,
      min_additional_speed: normalized.sync?.min_additional_speed ?? 0.85,
    },
    video: {
      output_scale: normalized.video?.output_scale ?? 720,
      orientation: normalized.video?.orientation ?? 'horizontal',
      zoom: normalized.video?.zoom ?? 1,
      crop_w: normalized.video?.crop_w ?? null,
      crop_h: normalized.video?.crop_h ?? null,
      crop_x: normalized.video?.crop_x ?? null,
      crop_y: normalized.video?.crop_y ?? null,
      flip: normalized.video?.flip ?? false,
      crop_offset_x: normalized.video?.crop_offset_x ?? 0,
      crop_offset_y: normalized.video?.crop_offset_y ?? 0,
      background_blur: normalized.video?.background_blur ?? true,
      blur_regions: normalized.video?.blur_regions ?? [],
    },
    subtitle: {
      enabled: normalized.subtitle?.enabled ?? true,
      font_family: normalized.subtitle?.font_family ?? 'Arial',
      font_size: normalized.subtitle?.font_size ?? 24,
      font_color: normalized.subtitle?.font_color ?? '#FFFFFF',
      secondary_color: normalized.subtitle?.secondary_color ?? '#000000',
      outline_width: normalized.subtitle?.outline_width ?? 2,
      outline_color: normalized.subtitle?.outline_color ?? '#000000',
      back_color: normalized.subtitle?.back_color ?? '#80000000',
      shadow: normalized.subtitle?.shadow ?? 2,
      position: normalized.subtitle?.position ?? 'bottom',
      margin_v: normalized.subtitle?.margin_v ?? 50,
      margin_l: normalized.subtitle?.margin_l ?? 20,
      margin_r: normalized.subtitle?.margin_r ?? 20,
      bold: normalized.subtitle?.bold ?? true,
      italic: normalized.subtitle?.italic ?? false,
      underline: normalized.subtitle?.underline ?? false,
      strikeout: normalized.subtitle?.strikeout ?? false,
      scale_x: normalized.subtitle?.scale_x ?? 100,
      scale_y: normalized.subtitle?.scale_y ?? 100,
      spacing: normalized.subtitle?.spacing ?? 0,
      angle: normalized.subtitle?.angle ?? 0,
      border_style: normalized.subtitle?.border_style ?? 1,
      encoding: normalized.subtitle?.encoding ?? 1,
      alignment: normalized.subtitle?.alignment ?? 'center',
      x: normalized.subtitle?.x ?? null,
      y: normalized.subtitle?.y ?? null,
    },
    logo: {
      enabled: normalized.logo?.enabled ?? false,
      path: normalized.logo?.path ?? 'data/assets/logo.png',
      scale: normalized.logo?.scale ?? 0.4,
      opacity: normalized.logo?.opacity ?? 0.6,
      position: normalized.logo?.position ?? 'top-right',
      x: normalized.logo?.x ?? 10,
      y: normalized.logo?.y ?? 10,
      margin_h: normalized.logo?.margin_h ?? 20,
      margin_v: normalized.logo?.margin_v ?? 20,
    },
    lip_sync: {
      enabled: normalized.lip_sync?.enabled ?? false,
      model: normalized.lip_sync?.model ?? 'wav2lip_gan',
      resize_factor: normalized.lip_sync?.resize_factor ?? 1,
    },
    tts: {
      voice_id: normalized.tts?.voice_id ?? 'auto',
      engine: normalized.tts?.engine ?? 'tiktok',
      rate: normalized.tts?.rate ?? '+0%',
      volume: normalized.tts?.volume ?? '+0%',
    },
  };
}

export function createEmptyRenderProfile(): RenderProfile {
  return {
    name: 'New Profile',
    description: '',
    enabled: true,
    final_speed: 1,
    workflow: {
      mode: 'tts_dubbed',
    },
    sync: {
      pre_slow_ratio: 0.9,
      silence_threshold_db: -30,
      safe_margin_seconds: 0.1,
      max_additional_speed: 1.15,
      min_additional_speed: 0.85,
    },
    video: {
      output_scale: 720,
      orientation: 'horizontal',
      zoom: 1,
      crop_w: null,
      crop_h: null,
      crop_x: null,
      crop_y: null,
      flip: false,
      crop_offset_x: 0,
      crop_offset_y: 0,
      background_blur: true,
      blur_regions: [],
    },
    subtitle: {
      enabled: true,
      font_family: 'Arial',
      font_size: 24,
      font_color: '#FFFFFF',
      secondary_color: '#000000',
      outline_width: 2,
      outline_color: '#000000',
      back_color: '#80000000',
      shadow: 2,
      position: 'bottom',
      margin_v: 50,
      margin_l: 20,
      margin_r: 20,
      bold: true,
      italic: false,
      underline: false,
      strikeout: false,
      scale_x: 100,
      scale_y: 100,
      spacing: 0,
      angle: 0,
      border_style: 1,
      encoding: 1,
      alignment: 'center',
      x: null,
      y: null,
    },
    logo: {
      enabled: false,
      path: 'data/assets/logo.png',
      position: 'top-right',
      scale: 0.4,
      opacity: 0.6,
      x: 10,
      y: 10,
      margin_h: 20,
      margin_v: 20,
    },
    lip_sync: {
      enabled: false,
      model: 'wav2lip_gan',
      resize_factor: 1,
    },
    tts: {
      voice_id: 'auto',
      engine: 'tiktok',
      rate: '+0%',
      volume: '+0%',
    },
    translation: {
      target_lang: 'vi',
      tiers: [],
      tier_configs: [],
    },
  };
}
