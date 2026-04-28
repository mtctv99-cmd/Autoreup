import sys

def main():
    path = '/media/reup/Data_sv/SVRV/sever_v2/Fontend/src/pages/SettingsPage.tsx'
    with open(path, 'r', encoding='utf-8') as f:
        content = f.read()
    
    # 1. Update GET
    content = content.replace("apiRequest<SettingsSnapshot>('/api/settings/')", "apiRequest<{settings: SettingsSnapshot}>('/api/v2/settings')")
    content = content.replace("const normalized = normalizeSettingsSnapshot(settingsData);", "const normalized = normalizeSettingsSnapshot(settingsData.settings);")
    
    # 2. Update POST Tier Configs
    old_post_1 = """      await apiRequest('/api/settings/', {
        method: 'POST',
        body: {
          settings: {
            shared_tier_configs: settings.shared_tier_configs,
          },
        },
      });"""
    new_post_1 = """      await apiRequest('/api/v2/settings/activate', {
        method: 'POST',
        body: {
          settings: {
            ...settings,
            workers: {
              ...(settings.workers as any || {}),
              SHARED_TIER_CONFIGS: settings.shared_tier_configs,
              TRANSLATE_TIER_CONFIGS: settings.shared_tier_configs,
              METADATA_TIER_CONFIGS: settings.shared_tier_configs,
            }
          },
          actor: 'admin_ui',
          reason: 'update_tier_configs'
        },
      });"""
    content = content.replace(old_post_1, new_post_1)
    
    # 3. Update POST Bilibili
    old_post_2 = """      await apiRequest('/api/settings/', {
        method: 'POST',
        body: {
          settings: {
            bilibili_worker_profiles: settings.bilibili_worker_profiles,
          },
        },
      });"""
    new_post_2 = """      await apiRequest('/api/v2/settings/activate', {
        method: 'POST',
        body: {
          settings: {
            ...settings,
            workers: {
              ...(settings.workers as any || {}),
              bilibili_worker_profiles: settings.bilibili_worker_profiles,
            }
          },
          actor: 'admin_ui',
          reason: 'update_bilibili_profiles'
        },
      });"""
    content = content.replace(old_post_2, new_post_2)
    
    # 4. Update POST Pipeline
    old_post_3 = """      await apiRequest('/api/settings/', {
        method: 'POST',
        body: {
          settings: {
            keep_job_output_artifacts: Boolean(settings.keep_job_output_artifacts),
          },
        },
      });"""
    new_post_3 = """      await apiRequest('/api/v2/settings/activate', {
        method: 'POST',
        body: {
          settings,
          actor: 'admin_ui',
          reason: 'update_pipeline_settings'
        },
      });"""
    content = content.replace(old_post_3, new_post_3)
    
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)
        
if __name__ == '__main__':
    main()
