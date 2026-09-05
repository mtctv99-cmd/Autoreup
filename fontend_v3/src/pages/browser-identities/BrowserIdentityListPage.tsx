import { useState, useEffect, useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { motion } from "framer-motion";
import { Card, Button, Badge, SkeletonPanel, EmptyState, PageHeader } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import {
  Globe,
  Plus,
  ExternalLink,
  RefreshCw,
  Trash2,
  QrCode,
  X,
  CheckSquare,
} from "../../lib/icons";
import {
  getBrowserProfiles,
  createBrowserProfile,
  deleteBrowserProfile,
  openBrowserProfile,
  loginFacebookProfile,
  checkFacebookReadiness,
  scanFacebookPages,
  saveFacebookPages,
  toVietnamTime,
  getVoices,
} from "../../lib/api";
import type { BrowserProfile, FacebookPageCandidate, VoiceItem } from "../../lib/types";
import type { BrowserProfileType } from "./types";
import ConfirmDialog from "../../components/ConfirmDialog";

/* ── BrowserIdentityListPage ── */
function BrowserIdentityListPage() {
  const navigate = useNavigate();
  const [profiles, setProfiles] = useState<BrowserProfile[]>([]);
  const [selectedPlatform, setSelectedPlatform] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  /* Add form */
  const [showAdd, setShowAdd] = useState(false);
  const [addName, setAddName] = useState("");
  const [addPlatform, setAddPlatform] = useState("");
  const [addLanguage, setAddLanguage] = useState("");
  const [addVoiceId, setAddVoiceId] = useState("");
  const [addType, setAddType] = useState<BrowserProfileType>("upload");
  const [addTags, setAddTags] = useState("");
  const [addNotes, setAddNotes] = useState("");
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [addLoading, setAddLoading] = useState(false);

  /* Delete */
  const [deleteId, setDeleteId] = useState<string | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);

  const fetchProfiles = useCallback(async () => {
    try {
      setError(null);
      setLoading(true);
      const data = await getBrowserProfiles();
      const list = Array.isArray(data)
        ? (data as BrowserProfile[])
        : ((data as Record<string, unknown>)?.upload_profiles as BrowserProfile[]) ?? [];
      setProfiles(list);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load browser profiles");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchProfiles();
    getVoices().then(r => setVoices(r as VoiceItem[])).catch(() => {});
  }, [fetchProfiles]);

  /* ── Add ── */
  const handleAdd = useCallback(async () => {
    if (!addName.trim()) return;
    setAddLoading(true);
    setError(null);
    try {
      const parsedTags = addTags
        .split(",")
        .map((t) => t.trim())
        .filter(Boolean);
      await createBrowserProfile({
        name: addName.trim(),
        platform: addPlatform || undefined,
        type: addType,
        language: addLanguage || undefined,
        voice_id: addVoiceId || undefined,
        tags: parsedTags.length > 0 ? parsedTags : undefined,
        notes: addNotes.trim() || undefined,
      });
      setAddName("");
      setAddPlatform("");
      setAddLanguage("");
      setAddVoiceId("");
      setAddTags("");
      setAddNotes("");
      setAddType("upload");
      setShowAdd(false);
      setMessage("Profile created");
      fetchProfiles();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to create profile");
    } finally {
      setAddLoading(false);
    }
  }, [addName, addPlatform, addType, addLanguage, addVoiceId, addTags, addNotes, fetchProfiles]);

  /* ── Delete ── */
  const handleDelete = useCallback(async () => {
    if (!deleteId) return;
    setDeleteLoading(true);
    try {
      await deleteBrowserProfile(deleteId);
      setProfiles((prev) => prev.filter((p) => p.id !== deleteId));
      setDeleteId(null);
      setMessage("Profile deleted");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Delete failed");
    } finally {
      setDeleteLoading(false);
    }
  }, [deleteId]);

  const deleteTarget = deleteId ? profiles.find((p) => p.id === deleteId) : null;
  const isFbLogin = deleteTarget?.platform?.toLowerCase() === "facebook" && deleteTarget.facebook_role === "login";
  const deleteMessage = isFbLogin
    ? "Đây là profile đăng nhập Facebook. Xoá nó sẽ làm các Page đã lưu (MTC Thuyết Minh., Mai Chữ, Maika…) không upload được nữa vì mất session đăng nhập và devtools port. Chỉ xoá nếu bạn chắc chắn."
    : `Xoá profile "${deleteTarget?.name || deleteTarget?.id}"? Không thể hoàn tác.`;

  /* ── Open ── */
  const handleOpen = useCallback(async (id: string) => {
    try {
      await openBrowserProfile(id);
      setMessage("Browser opened");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to open browser");
    }
  }, []);

  /* ── Facebook login / scan / save ── */
  const [fbBusyId, setFbBusyId] = useState<string | null>(null);
  const [fbScanId, setFbScanId] = useState<string | null>(null);
  const [fbPages, setFbPages] = useState<FacebookPageCandidate[]>([]);
  const [fbSelected, setFbSelected] = useState<Set<number>>(new Set());
  const [fbSaving, setFbSaving] = useState(false);

  const handleFbLogin = useCallback(async (profile: BrowserProfile) => {
    setFbBusyId(profile.id);
    setError(null);
    try {
      await loginFacebookProfile(profile.id);
      setMessage("Browser mở — đăng nhập Facebook trong cửa sổ vừa hiện.");
      // Poll login state up to 3 minutes
      for (let attempt = 0; attempt < 90; attempt++) {
        await new Promise(r => setTimeout(r, 2000));
        const state = await checkFacebookReadiness(profile.id);
        if (state.logged_in) {
          setMessage("Đăng nhập Facebook thành công!");
          fetchProfiles();
          break;
        }
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Facebook login failed");
    } finally {
      setFbBusyId(null);
    }
  }, [fetchProfiles]);

  const handleFbScan = useCallback(async (profile: BrowserProfile) => {
    setFbScanId(profile.id);
    setError(null);
    try {
      const res = await scanFacebookPages(profile.id);
      setFbPages(res.pages ?? []);
      setFbSelected(new Set(res.pages.map((_, i) => i)));
      setMessage(
        res.pages.length > 0
          ? `Quét xong: ${res.pages.length} Facebook Page tìm thấy.`
          : "Không tìm thấy Page nào. Đăng nhập FB trước rồi scan lại.",
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : "Facebook page scan failed");
    } finally {
      setFbScanId(null);
    }
  }, []);

  const handleFbSave = useCallback(async (profile: BrowserProfile) => {
    setFbSaving(true);
    setError(null);
    try {
      const selected = fbPages.filter((_, i) => fbSelected.has(i));
      if (selected.length === 0) {
        setMessage("Chưa chọn Page nào.");
        return;
      }
      await saveFacebookPages(profile.id, selected);
      setMessage(`Đã lưu ${selected.length} Facebook Page.`);
      setFbPages([]);
      setFbSelected(new Set());
      fetchProfiles();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to save Facebook pages");
    } finally {
      setFbSaving(false);
    }
  }, [fbPages, fbSelected, fetchProfiles]);

  /* ── Stats ── */
  const platformCounts: Record<string, number> = {};
  for (const p of profiles) {
    const key = p.platform || "unknown";
    platformCounts[key] = (platformCounts[key] || 0) + 1;
  }

  const bilibiliProfiles = profiles.filter(
    (p) => p.platform?.toLowerCase() === "bilibili",
  );

  const facebookLoginProfiles = profiles.filter(
    (p) => p.platform?.toLowerCase() === "facebook" && p.facebook_role === "login",
  );

  const toggleFbPage = useCallback((index: number) => {
    setFbSelected((prev) => {
      const next = new Set(prev);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  }, []);

  if (loading && profiles.length === 0) {
    return (
      <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} className="space-y-4">
        <div className="h-8 w-48 animate-pulse rounded bg-surface-muted" />
        <div className="flex gap-2">
          {Array.from({ length: 3 }).map((_, i) => (
            <div key={i} className="h-7 w-20 rounded-full bg-surface-muted animate-pulse" />
          ))}
        </div>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {Array.from({ length: 3 }).map((_, i) => (
            <SkeletonPanel key={i} lines={4} />
          ))}
        </div>
      </motion.div>
    );
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      className="space-y-4"
    >
      {/* Messages */}
      {message && (
        <div className="flex items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-300">
          <CheckSquare weight="fill" className="h-4 w-4 shrink-0" />
          {message}
          <button className="ml-auto" onClick={() => setMessage(null)}>
            <X className="h-4 w-4" />
          </button>
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-300">
          {error}
          <button className="ml-2 float-right" onClick={() => setError(null)}>
            <X className="h-4 w-4" />
          </button>
        </div>
      )}

      {/* Stats & Actions */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => setSelectedPlatform(null)}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium shadow-xs transition-all cursor-pointer ${
              selectedPlatform === null
                ? "border-primary bg-primary/10 text-primary font-bold ring-2 ring-primary/20"
                : "border-border bg-surface text-content hover:bg-surface-muted"
            }`}
          >
            Total: {profiles.length}
          </button>
          {Object.entries(platformCounts).map(([platform, count]) => {
            const isSelected = selectedPlatform === platform;
            return (
              <button
                type="button"
                key={platform}
                onClick={() => setSelectedPlatform(isSelected ? null : platform)}
                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium shadow-xs transition-all cursor-pointer ${
                  isSelected
                    ? "border-primary bg-primary/10 text-primary font-bold ring-2 ring-primary/20"
                    : "border-border bg-surface text-content hover:bg-surface-muted"
                }`}
              >
                <PlatformIcon platform={platform} size="sm" />
                {count}
              </button>
            );
          })}
        </div>

        <div className="flex items-center gap-2">
          <Button size="sm" variant="primary" onClick={() => setShowAdd(true)}>
            <Plus weight="bold" className="h-3.5 w-3.5" />
            Add Profile
          </Button>
          <Button size="sm" variant="ghost" onClick={fetchProfiles}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </div>
      </div>

      {/* Add profile form */}
      {showAdd && (
        <Card inset className="space-y-4">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold text-content">New Browser Profile</h3>
            <button onClick={() => setShowAdd(false)} className="text-content-subtle hover:text-content">
              <X className="h-4 w-4" />
            </button>
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-4">
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                Name
              </label>
              <input
                type="text"
                value={addName}
                onChange={(e) => setAddName(e.target.value)}
                placeholder="Profile name"
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                Language
              </label>
              <select
                value={addLanguage}
                onChange={(e) => setAddLanguage(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">Auto (video language)</option>
                <option value="vi">Vietnamese</option>
                <option value="th">Thai</option>
                <option value="en">English</option>
                <option value="id">Indonesian</option>
                <option value="ms">Malay</option>
                <option value="km">Cambodian</option>
                <option value="lo">Lao</option>
                <option value="hi">Hindi</option>
                <option value="ja">Japanese</option>
                <option value="ko">Korean</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                Voice
              </label>
              <select
                value={addVoiceId}
                onChange={(e) => setAddVoiceId(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">Default (auto)</option>
                {voices.map((v) => (
                  <option key={v.id ?? v.voice_id} value={v.voice_id ?? String(v.id)}>
                    {v.name ?? v.voice_id ?? v.id}{v.provider ? ` (${v.provider})` : ''}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                Platform
              </label>
              <select
                value={addPlatform}
                onChange={(e) => setAddPlatform(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">Select platform</option>
                <option value="facebook">Facebook</option>
                <option value="tiktok">TikTok</option>
                <option value="youtube">YouTube</option>
                <option value="bilibili">Bilibili</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                Type
              </label>
              <select
                value={addType}
                onChange={(e) => setAddType(e.target.value as BrowserProfileType)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="upload">Upload</option>
                <option value="system">System</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                Tags (phân cách bởi dấu phẩy)
              </label>
              <input
                type="text"
                value={addTags}
                onChange={(e) => setAddTags(e.target.value)}
                placeholder="Hoạt hình, Tu tiên, Shorts..."
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
            <div className="sm:col-span-3">
              <label className="mb-1 block text-[10px] font-semibold uppercase tracking-wider text-content-subtle">
                Notes (Ghi chú)
              </label>
              <input
                type="text"
                value={addNotes}
                onChange={(e) => setAddNotes(e.target.value)}
                placeholder="Ghi chú mục đích kênh, lưu ý..."
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content placeholder:text-content-subtle focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              />
            </div>
          </div>
          <div className="flex justify-end">
            <Button
              variant="primary"
              size="sm"
              onClick={handleAdd}
              disabled={!addName.trim() || addLoading}
            >
              {addLoading ? (
                <RefreshCw weight="bold" className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Plus weight="bold" className="h-3.5 w-3.5" />
              )}
              {addLoading ? "Creating..." : "Create Profile"}
            </Button>
          </div>
        </Card>
      )}

      {/* Profile grid or empty */}
      {profiles.length === 0 ? (
        <EmptyState
          icon={Globe}
          title="No browser profiles"
          description="Add a browser profile to start managing your browser identities."
          action={
            <Button variant="primary" size="sm" onClick={() => setShowAdd(true)}>
              <Plus weight="bold" className="h-3.5 w-3.5" />
              Add Profile
            </Button>
          }
        />
      ) : (
        <div className="space-y-6">
          {['tiktok', 'facebook', 'youtube', 'other']
            .filter((platformKey) => {
              if (!selectedPlatform) return true;
              return platformKey === selectedPlatform.toLowerCase();
            })
            .map((platformKey) => {
            const groupProfiles = profiles.filter((p) => {
              const plat = (p.platform || '').toLowerCase();
              if (platformKey === 'other') return !['tiktok', 'facebook', 'youtube'].includes(plat);
              return plat === platformKey;
            });
            if (groupProfiles.length === 0) return null;

            const platformTitle =
              platformKey === 'tiktok' ? 'TikTok Channels' :
              platformKey === 'facebook' ? 'Facebook Pages' :
              platformKey === 'youtube' ? 'YouTube Channels' : 'Other Platforms';

            return (
              <div key={platformKey} className="space-y-3">
                <div className="flex items-center gap-2.5 px-1 border-b border-border pb-2">
                  <PlatformIcon platform={platformKey} size="md" />
                  <h3 className="text-sm font-bold uppercase tracking-wider text-content">
                    {platformTitle}
                  </h3>
                  <span className="rounded-full bg-primary/10 border border-primary/20 px-2 py-0.5 text-[10px] font-bold text-primary">
                    {groupProfiles.length} Profiles
                  </span>
                </div>

                <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
                  {groupProfiles.map((profile) => (
                    <Card key={profile.id} inset className="space-y-3 border-border/90 hover:border-primary/40 transition-all shadow-xs">
                      {/* Header */}
                      <div className="flex items-center justify-between">
                        <div className="flex items-center gap-2.5">
                          <PlatformIcon platform={profile.platform ?? ''} size="lg" />
                          <div className="min-w-0">
                            <p className="text-sm font-semibold text-content truncate max-w-[200px]" title={profile.name || profile.id}>
                              {profile.name || profile.id.slice(0, 12)}
                            </p>
                            {profile.platform && (
                              <p className="text-[10px] text-content-muted uppercase font-mono">{profile.platform}</p>
                            )}
                          </div>
                        </div>
                        <Badge status={profile.type ?? "upload"} />
                      </div>

                      {/* Tags */}
                      {profile.tags && profile.tags.length > 0 && (
                        <div className="flex flex-wrap gap-1">
                          {profile.tags.map((t, idx) => (
                            <span
                              key={idx}
                              className="rounded-md bg-primary/10 border border-primary/20 px-1.5 py-0.5 text-[10px] font-medium text-primary"
                            >
                              #{t}
                            </span>
                          ))}
                        </div>
                      )}

                      {/* Notes */}
                      {profile.notes && (
                        <div className="rounded-lg bg-surface-muted/60 border border-border/50 px-2 py-1 text-[11px] text-content-muted italic line-clamp-2">
                          {profile.notes}
                        </div>
                      )}

                      {/* Details */}
                      <div className="grid grid-cols-2 gap-1.5 text-[11px]">
                        {profile.language && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Language: </span>
                            <span className="font-semibold text-content uppercase">{profile.language}</span>
                          </div>
                        )}
                        {profile.health && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Health: </span>
                            <span className={`font-medium ${profile.health === "good" ? "text-emerald-600 dark:text-emerald-400" : profile.health === "bad" ? "text-rose-600 dark:text-rose-400" : "text-content"}`}>
                              {profile.health}
                            </span>
                          </div>
                        )}
                        {profile.voice_id && (
                          <div className="rounded bg-surface-muted px-2 py-1 col-span-2 truncate">
                            <span className="text-content-subtle">Voice: </span>
                            <span className="font-medium text-content">{profile.voice_id}</span>
                          </div>
                        )}
                        {profile.final_speed !== undefined && profile.final_speed !== null && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Speed: </span>
                            <span className="font-medium text-content">{profile.final_speed}x</span>
                          </div>
                        )}
                        {profile.zoom !== undefined && profile.zoom !== null && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Zoom: </span>
                            <span className="font-medium text-content">{profile.zoom}x</span>
                          </div>
                        )}
                        {profile.remove_sub !== undefined && profile.remove_sub !== null && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Remove Sub: </span>
                            <span className={`font-medium ${profile.remove_sub ? "text-emerald-600 dark:text-emerald-400" : "text-amber-600 dark:text-amber-400"}`}>
                              {profile.remove_sub ? "On" : "Off"}
                            </span>
                          </div>
                        )}
                        {profile.remove_watermark !== undefined && profile.remove_watermark !== null && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Remove Watermark: </span>
                            <span className={`font-medium ${profile.remove_watermark ? "text-emerald-600 dark:text-emerald-400" : "text-amber-600 dark:text-amber-400"}`}>
                              {profile.remove_watermark ? "On" : "Off"}
                            </span>
                          </div>
                        )}
                        {profile.flip && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Flip: </span>
                            <span className="font-semibold text-primary">On (Lật hình)</span>
                          </div>
                        )}
                        {profile.cookies_valid !== undefined && (
                          <div className="rounded bg-surface-muted px-2 py-1">
                            <span className="text-content-subtle">Cookies: </span>
                            <span className={`font-medium ${profile.cookies_valid ? "text-emerald-600 dark:text-emerald-400" : "text-rose-600 dark:text-rose-400"}`}>
                              {profile.cookies_valid ? "Valid" : "Invalid"}
                            </span>
                          </div>
                        )}
                      </div>

                      {/* Actions */}
                      <div className="flex items-center gap-1.5 pt-1">
                        <Button
                          variant="secondary"
                          size="sm"
                          onClick={() => navigate(`/browser-identities/${profile.id}`)}
                        >
                          <Globe weight="bold" className="h-3 w-3" />
                          Edit
                        </Button>
                        <Button
                          variant="secondary"
                          size="sm"
                          onClick={() => handleOpen(profile.id)}
                        >
                          <ExternalLink weight="bold" className="h-3 w-3" />
                          Open
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => setDeleteId(profile.id)}
                          className="text-rose-500 hover:text-rose-600 ml-auto"
                          aria-label="Delete profile"
                        >
                          <Trash2 weight="bold" className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    </Card>
                  ))}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Facebook login section */}
      {facebookLoginProfiles.length > 0 && (
        <Card inset className="space-y-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-surface-muted">
              <Globe weight="bold" className="h-4 w-4 text-content-subtle" />
            </div>
            <div>
              <h3 className="text-sm font-semibold text-content">Facebook Login & Pages</h3>
              <p className="text-[10px] text-content-muted">
                Đăng nhập FB và quét danh sách Page quản trị
              </p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            {facebookLoginProfiles.map((p) => (
              <div key={p.id} className="flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2">
                <span className="text-xs font-medium text-content">{p.name || p.id.slice(0, 8)}</span>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={fbBusyId === p.id}
                  onClick={() => handleFbLogin(p)}
                >
                  {fbBusyId === p.id ? <RefreshCw weight="bold" className="h-3 w-3 animate-spin" /> : <Globe weight="bold" className="h-3 w-3" />}
                  {fbBusyId === p.id ? "Đang chờ login..." : "Đăng nhập FB"}
                </Button>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={fbScanId === p.id}
                  onClick={() => handleFbScan(p)}
                >
                  <RefreshCw weight="bold" className="h-3 w-3" />
                  Quét Pages
                </Button>
              </div>
            ))}
          </div>

          {/* Scan results */}
          {fbPages.length > 0 && (
            <div className="space-y-2">
              <p className="text-xs font-medium text-content-subtle">
                Chọn Page muốn lưu làm upload target:
              </p>
              <div className="grid grid-cols-1 gap-1.5 md:grid-cols-2">
                {fbPages.map((page, index) => (
                  <label
                    key={index}
                    className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-xs ${
                      fbSelected.has(index)
                        ? "border-primary bg-primary/5 text-content"
                        : "border-border bg-surface text-content-subtle"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={fbSelected.has(index)}
                      onChange={() => toggleFbPage(index)}
                      className="h-3.5 w-3.5 accent-primary"
                    />
                    <span className="truncate">{page.page_name || page.name || page.page_url || page.url || page.page_id}</span>
                    <span className="ml-auto truncate text-[10px] text-content-muted">{page.page_url || page.url}</span>
                  </label>
                ))}
              </div>
              <div className="flex justify-end">
                <Button
                  variant="primary"
                  size="sm"
                  disabled={fbSaving || fbSelected.size === 0}
                  onClick={() => handleFbSave(facebookLoginProfiles[0])}
                >
                  <CheckSquare weight="bold" className="h-3 w-3" />
                  {fbSaving ? "Đang lưu..." : `Lưu ${fbSelected.size} Page`}
                </Button>
              </div>
            </div>
          )}
        </Card>
      )}

      {/* Bilibili QR section */}
      {bilibiliProfiles.length > 0 && (
        <Card inset className="space-y-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-surface-muted">
              <QrCode weight="bold" className="h-4 w-4 text-content-subtle" />
            </div>
            <div>
              <h3 className="text-sm font-semibold text-content">Bilibili QR Code Login</h3>
              <p className="text-[10px] text-content-muted">
                Scan QR code to authenticate Bilibili browser profiles
              </p>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            {bilibiliProfiles.map((p) => (
              <Button
                key={p.id}
                variant="secondary"
                size="sm"
                onClick={() => handleOpen(p.id)}
              >
                <QrCode weight="bold" className="h-3.5 w-3.5" />
                {p.name || p.id.slice(0, 8)}
              </Button>
            ))}
          </div>
        </Card>
      )}

      {/* Delete confirm */}
      <ConfirmDialog
        open={!!deleteId}
        title="Delete Profile"
        description={deleteMessage}
        confirmLabel="Delete"
        onConfirm={handleDelete}
        onCancel={() => setDeleteId(null)}
        busy={deleteLoading}
      />
    </motion.div>
  );
}

export { BrowserIdentityListPage };
