import { VocalOption } from "./VocalOption";
import { useState, useEffect, useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { motion } from "framer-motion";
import { Card, Button, Badge, SkeletonPanel, EmptyState, PageHeader } from "../../components/ui";
import { PlatformIcon } from "../../components/ui/PlatformIcon";
import { cn, getLanguageFlag } from "../../lib/utils";
import {
  Globe,
  Plus,
  ExternalLink,
  RefreshCw,
  Trash2,
  QrCode,
  X,
  CheckSquare,
  AlertCircle,
  Mail,
  CaretDown,
  CaretUp,
  Save,
} from "../../lib/icons";
import {
  apiRequest,
  getBrowserProfiles,
  createBrowserProfile,
  updateBrowserProfile,
  deleteBrowserProfile,
  openBrowserProfile,
  loginFacebookProfile,
  checkFacebookReadiness,
  scanFacebookPages,
  saveFacebookPages,
  toVietnamTime,
  getVoices,
  getTikTokContact,
} from "../../lib/api";
import type { BrowserProfile, FacebookPageCandidate, VoiceItem } from "../../lib/types";
import type { BrowserProfileType } from "./types";
import ConfirmDialog from "../../components/ConfirmDialog";
import { BilibiliLoginCard } from "../../components/BilibiliLoginCard";

function Detail({ label, value, wide }: { label: string; value: string; wide?: boolean }) {
  return (
    <div className={cn("flex min-w-0 items-baseline gap-1.5", wide && "col-span-2 sm:col-span-3 lg:col-span-4")}>
      <span className="shrink-0 text-content-subtle">{label}:</span>
      <span className="truncate font-medium text-content" title={value}>{value}</span>
    </div>
  );
}

/* ── BrowserIdentityListPage ── */
function BrowserIdentityListPage() {
  const navigate = useNavigate();
  const [profiles, setProfiles] = useState<BrowserProfile[]>([]);
  const [selectedPlatform, setSelectedPlatform] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [oauthBusy, setOauthBusy] = useState<string | null>(null);
  const [ytChannelBusy, setYtChannelBusy] = useState(false);
  const [oauthStatus, setOauthStatus] = useState<Record<string, { connected: boolean; channel_name?: string; account_email?: string }>>({});
  // The status endpoint is missing on servers whose API process predates the
  // OAuth routes; without this flag every channel would look "not connected".
  const [oauthChecked, setOauthChecked] = useState<Record<string, boolean>>({});
  const [expandedIds, setExpandedIds] = useState<Set<string>>(new Set());
  // The Facebook login/scan card and the Bilibili QR card are tools you open on
  // demand, not permanent furniture on the page.
  const [openTool, setOpenTool] = useState<'facebook' | 'bilibili' | null>(null);
  // Operator-entered contact details for TikTok (TikTok only returns a masked mail).
  const [contactDraft, setContactDraft] = useState<Record<string, { email: string; mobile: string }>>({});
  const [contactSaving, setContactSaving] = useState<string | null>(null);

  const saveContact = useCallback(async (profile: BrowserProfile) => {
    const draft = contactDraft[profile.id];
    if (!draft) return;
    setContactSaving(profile.id);
    try {
      await updateBrowserProfile(profile.id, {
        account_email: draft.email.trim(),
        account_mobile: draft.mobile.trim(),
        account_contact_manual: true,
      });
      setContacts((prev) => ({
        ...prev,
        [profile.id]: { email: draft.email.trim(), mobile: draft.mobile.trim(), handle: prev[profile.id]?.handle || '' },
      }));
      setMessage('Đã lưu liên hệ');
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Lưu liên hệ thất bại');
    } finally {
      setContactSaving(null);
    }
  }, [contactDraft]);
  // TikTok reports its own masked email/phone behind the profile's session.
  const [contacts, setContacts] = useState<Record<string, { email: string; mobile: string; handle: string }>>({});

  const loadContact = useCallback(async (profile: BrowserProfile) => {
    if (profile.account_email || profile.account_mobile || profile.account_handle) {
      setContacts((prev) => ({
        ...prev,
        [profile.id]: {
          email: profile.account_email || '',
          mobile: profile.account_mobile || '',
          handle: profile.account_handle || '',
        },
      }));
      return;
    }
    try {
      const contact = await getTikTokContact(profile.id);
      setContacts((prev) => ({
        ...prev,
        [profile.id]: { email: contact.account_email, mobile: contact.account_mobile, handle: contact.account_handle },
      }));
    } catch {
      // logged-out profiles simply have nothing to show
    }
  }, []);

  const toggleExpanded = useCallback((id: string) => {
    setExpandedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const refreshOAuthStatus = async (id: string) => {
    try {
      const status = await apiRequest(`/api/youtube-oauth/status/${encodeURIComponent(id)}`) as { connected: boolean; channel_name?: string; account_email?: string };
      setOauthStatus((prev) => ({ ...prev, [id]: status }));
      setOauthChecked((prev) => ({ ...prev, [id]: true }));
    } catch {
      setOauthChecked((prev) => ({ ...prev, [id]: false }));
    }
  };

  const connectYouTube = async (id: string) => {
    const popup = window.open("about:blank", "youtube-oauth", "popup,width=600,height=720");
    setOauthBusy(id);
    try {
      const result = await apiRequest(`/api/youtube-oauth/start/${encodeURIComponent(id)}`, { method: "POST" }) as { authorization_url: string };
      if (!popup) window.location.assign(result.authorization_url);
      else {
        popup.location.href = result.authorization_url;
        const timer = window.setInterval(() => {
          if (popup.closed) { window.clearInterval(timer); void refreshOAuthStatus(id); }
        }, 1000);
      }
    } catch (e) {
      popup?.close();
      setError(e instanceof Error ? e.message : "Không mở được kết nối YouTube");
    } finally { setOauthBusy(null); }
  };

  const connectYouTubeChannel = async () => {
    // No manual channel id: Google shows the account chooser, and when the
    // account manages several channels the callback renders a channel picker.
    const channelId = "";
    const popup = window.open("about:blank", "youtube-oauth", "popup,width=600,height=720");
    setYtChannelBusy(true);
    setError(null);
    try {
      const result = await apiRequest("/api/youtube-oauth/start-channel", {
        method: "POST",
        body: JSON.stringify({ channel_id: channelId }),
      }) as { authorization_url: string };
      if (!popup) window.location.assign(result.authorization_url);
      else {
        popup.location.href = result.authorization_url;
        const timer = window.setInterval(() => {
          if (popup.closed) { window.clearInterval(timer); void fetchProfiles(); }
        }, 1000);
      }
    } catch (e) {
      popup?.close();
      setError(e instanceof Error ? e.message : "Không mở được kết nối YouTube");
    } finally { setYtChannelBusy(false); }
  };

  /* Add form */
  const [showAdd, setShowAdd] = useState(false);
  const [addName, setAddName] = useState("");
  const [addPlatform, setAddPlatform] = useState("");
  const [addLanguage, setAddLanguage] = useState("");
  const [addSeparateVocals, setAddSeparateVocals] = useState(false);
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
      list.filter((p) => p.platform?.toLowerCase() === "youtube").forEach((p) => void refreshOAuthStatus(p.id));
      list.filter((p) => p.platform?.toLowerCase() === "tiktok").forEach((p) => void loadContact(p));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load browser profiles");
    } finally {
      setLoading(false);
    }
  }, [loadContact]);

  useEffect(() => {
    fetchProfiles();
    getVoices().then(r => setVoices(r as VoiceItem[])).catch(() => {});
  }, [fetchProfiles]);

  /* ── Add ── */
  const handleAdd = useCallback(async () => {
    if (addPlatform === "youtube") {
      setError("YouTube dùng nút + YouTube (Google OAuth), không tạo browser profile.");
      return;
    }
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
        separate_vocals: addType === "upload" ? addSeparateVocals : undefined,
        tags: parsedTags.length > 0 ? parsedTags : undefined,
        notes: addNotes.trim() || undefined,
      });
      setAddName("");
      setAddPlatform("");
      setAddLanguage("");
      setAddVoiceId("");
      setAddSeparateVocals(false);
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
  }, [addName, addPlatform, addType, addLanguage, addVoiceId, addSeparateVocals, addTags, addNotes, fetchProfiles]);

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
  // The Facebook login profile carries the session for every Page; it is not an
  // upload target, so the list shows Pages only (the login card below keeps it).
  const listProfiles = profiles.filter(
    (p) => !(p.platform?.toLowerCase() === "facebook" && p.facebook_role === "login"),
  );

  const platformCounts: Record<string, number> = {};
  for (const p of listProfiles) {
    const key = p.platform || "unknown";
    platformCounts[key] = (platformCounts[key] || 0) + 1;
  }

  const bilibiliProfiles = profiles.filter(
    (p) => p.platform?.toLowerCase() === "bilibili",
  );

  const facebookLoginProfiles = profiles.filter(
    (p) => p.platform?.toLowerCase() === "facebook" && p.facebook_role === "login",
  );

  const isProfileLostLogin = useCallback((p: BrowserProfile) => {
    // YouTube uploads run through the Data API: once the channel is connected,
    // an expired Studio/browser session no longer blocks uploads.
    const apiConnected = p.platform?.toLowerCase() === "youtube" && oauthStatus[p.id]?.connected === true;
    if (apiConnected) return false;
    return (
      p.login_required === true ||
      p.cookies_valid === false ||
      p.health === "bad" ||
      Boolean(p.last_auth_error)
    );
  }, [oauthStatus]);

  const lostLoginProfiles = listProfiles.filter(isProfileLostLogin);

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

      {/* Lost login banner */}
      {lostLoginProfiles.length > 0 && (
        <div className="rounded-xl border-2 border-rose-500/50 bg-rose-500/10 p-4 text-rose-900 dark:bg-rose-950/30 dark:text-rose-100">
          <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3">
            <div className="flex items-start gap-3">
              <span className="rounded-lg bg-rose-600 p-2 text-white">
                <AlertCircle className="h-5 w-5" />
              </span>
              <div>
                <h4 className="text-sm font-semibold text-rose-700 dark:text-rose-300">
                  Phát hiện {lostLoginProfiles.length} kênh bị mất đăng nhập hoặc hết hạn phiên làm việc!
                </h4>
                <p className="mt-0.5 text-xs text-rose-600/90 dark:text-rose-300/80">
                  Các video đang lên lịch upload lên các kênh này sẽ bị hoãn retry. Vui lòng bấm nút [Đăng nhập lại ngay] trên từng kênh để mở trình duyệt và đăng nhập.
                </p>
              </div>
            </div>
            <Button
              variant="primary"
              size="sm"
              className="bg-rose-600 hover:bg-rose-700 text-white font-semibold text-xs shrink-0"
              onClick={() => setSelectedPlatform(selectedPlatform === "lost_login" ? null : "lost_login")}
            >
              {selectedPlatform === "lost_login" ? "Hiện tất cả kênh" : `Lọc ${lostLoginProfiles.length} kênh lỗi`}
            </Button>
          </div>
        </div>
      )}

      {/* Stats & Actions */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={() => setSelectedPlatform(null)}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
              selectedPlatform === null
                ? "border-primary bg-primary/10 text-primary font-semibold ring-2 ring-primary/20"
                : "border-border bg-surface text-content hover:bg-surface-muted"
            }`}
          >
            Total: {listProfiles.length}
          </button>
          {lostLoginProfiles.length > 0 && (
            <button
              type="button"
              onClick={() => setSelectedPlatform(selectedPlatform === "lost_login" ? null : "lost_login")}
              className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-semibold transition-colors cursor-pointer ${
                selectedPlatform === "lost_login"
                  ? "border-rose-600 bg-rose-600 text-white ring-2 ring-rose-600/30"
                  : "border-rose-500/60 bg-rose-500/10 text-rose-600 hover:bg-rose-500/20 dark:text-rose-400"
              }`}
            >
              <span className="h-2 w-2 rounded-full bg-rose-500" />
              Cần login ({lostLoginProfiles.length})
            </button>
          )}
          {Object.entries(platformCounts).map(([platform, count]) => {
            const isSelected = selectedPlatform === platform;
            return (
              <button
                type="button"
                key={platform}
                onClick={() => setSelectedPlatform(isSelected ? null : platform)}
                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition-colors cursor-pointer ${
                  isSelected
                    ? "border-primary bg-primary/10 text-primary font-semibold ring-2 ring-primary/20"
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
          <Button
            size="sm"
            variant={ytChannelBusy ? 'secondary' : 'primary'}
            disabled={ytChannelBusy}
            onClick={() => void connectYouTubeChannel()}
          >
            <Plus weight="bold" className="h-3.5 w-3.5" />
            {ytChannelBusy ? 'Đang mở...' : 'YouTube'}
          </Button>
          <Button
            size="sm"
            variant={openTool === 'facebook' ? 'primary' : 'secondary'}
            onClick={() => setOpenTool(openTool === 'facebook' ? null : 'facebook')}
          >
            <Plus weight="bold" className="h-3.5 w-3.5" />
            Facebook
          </Button>
          <Button
            size="sm"
            variant={openTool === 'bilibili' ? 'primary' : 'secondary'}
            onClick={() => setOpenTool(openTool === 'bilibili' ? null : 'bilibili')}
          >
            <Plus weight="bold" className="h-3.5 w-3.5" />
            Bilibili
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
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">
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
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">
                Language
              </label>
              <select
                value={addLanguage}
                onChange={(e) => setAddLanguage(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">Auto (video language)</option>
                <option value="vi">🇻🇳 Tiếng Việt (Vietnamese)</option>
                <option value="th">🇹🇭 Tiếng Thái (Thai)</option>
                <option value="km">🇰🇭 Tiếng Khmer (Cambodian)</option>
                <option value="zh">🇨🇳 Tiếng Trung (Chinese)</option>
                <option value="en">🇺🇸 Tiếng Anh (English)</option>
                <option value="id">🇮🇩 Tiếng Indo (Indonesian)</option>
                <option value="ms">🇲🇾 Tiếng Mã Lai (Malay)</option>
                <option value="lo">🇱🇦 Tiếng Lào (Lao)</option>
                <option value="hi">🇮🇳 Tiếng Hindi</option>
                <option value="ja">🇯🇵 Tiếng Nhật (Japanese)</option>
                <option value="ko">🇰🇷 Tiếng Hàn (Korean)</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">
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
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">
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
                <option value="bilibili">Bilibili</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">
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
            {addType === "upload" && <VocalOption checked={addSeparateVocals} onChange={setAddSeparateVocals} />}
            <div>
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">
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
              <label className="mb-1 block text-[10px] font-semibold uppercase text-content-subtle">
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

      {openTool === 'facebook' && (
        <div className="space-y-2">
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
        </div>
      )}

      {openTool === 'bilibili' && (
        <div className="space-y-2">
          {/* Bilibili Login Card (QR Code scan & Cookie import cho Crawler / Workers) */}
          <BilibiliLoginCard />
        </div>
      )}

      {/* Profile list */}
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
        <div className="space-y-4">
          {['tiktok', 'facebook', 'youtube', 'other']
            .filter((platformKey) => {
              if (!selectedPlatform || selectedPlatform === 'lost_login') return true;
              return platformKey === selectedPlatform.toLowerCase();
            })
            .map((platformKey) => {
              const groupProfiles = listProfiles.filter((p) => {
                const plat = (p.platform || '').toLowerCase();
                const matchesPlat = platformKey === 'other' ? !['tiktok', 'facebook', 'youtube'].includes(plat) : plat === platformKey;
                if (!matchesPlat) return false;
                if (selectedPlatform === 'lost_login') return isProfileLostLogin(p);
                return true;
              });
              if (groupProfiles.length === 0) return null;

              const platformTitle =
                platformKey === 'tiktok' ? 'TikTok Channels' :
                platformKey === 'facebook' ? 'Facebook Pages' :
                platformKey === 'youtube' ? 'YouTube Channels' : 'Other Platforms';

              return (
                <div key={platformKey} className="overflow-hidden rounded-xl border border-border bg-surface">
                  <div className="flex flex-wrap items-center gap-2 border-b border-border bg-surface-muted/50 px-3 py-2">
                    <PlatformIcon platform={platformKey} size="sm" />
                    <h3 className="text-[11px] font-semibold uppercase text-content">{platformTitle}</h3>
                    <span className="rounded-full border border-primary/20 bg-primary/10 px-1.5 py-0.5 text-[10px] font-semibold text-primary">
                      {groupProfiles.length}
                    </span>
                    {platformKey === 'youtube' && (
                      <span className="text-[10px] text-content-subtle">Thêm bằng nút + YouTube (Google OAuth · Data API), không dùng browser profile</span>
                    )}
                    {platformKey === 'youtube' && groupProfiles.some((p) => oauthChecked[p.id]) && (
                      <span className="ml-auto text-[10px] font-semibold text-emerald-600 dark:text-emerald-400">
                        {groupProfiles.filter((p) => oauthStatus[p.id]?.connected).length}/{groupProfiles.length} đã nối API
                      </span>
                    )}
                  </div>

                  <ul className="divide-y divide-border/60">
                    {groupProfiles.map((profile) => {
                      const isLost = isProfileLostLogin(profile);
                      const langInfo = getLanguageFlag(profile.language);
                      const isYouTube = profile.platform?.toLowerCase() === 'youtube';
                      const api = oauthStatus[profile.id];
                      const email = isYouTube ? (api?.account_email || '') : '';
                      const expanded = expandedIds.has(profile.id);
                      const isTikTok = profile.platform?.toLowerCase() === 'tiktok';
                      const contact = isTikTok ? contacts[profile.id] : undefined;
                      const contactText = isYouTube
                        ? email
                        : contact?.email || contact?.mobile || contact?.handle || '';
                      const contactExtra = isTikTok && contact
                        ? [contact.mobile, contact.handle].filter(Boolean).join(' · ')
                        : '';
                      const showContact = isYouTube || isTikTok;
                      const contactLabel = isYouTube ? 'Email đăng nhập' : 'Liên hệ';
                      return (
                        <li
                          key={profile.id}
                          className={cn(
                            'px-3 py-2 transition-colors',
                            isLost ? 'bg-rose-50/70 dark:bg-rose-950/20' : 'hover:bg-surface-muted/40',
                          )}
                        >
                          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                            <PlatformIcon platform={profile.platform ?? ''} size="md" />

                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5">
                                <span className="shrink-0 select-none" title={`${langInfo.name} (${langInfo.code})`}>
                                  {langInfo.flag}
                                </span>
                                <span className="truncate text-sm font-semibold text-content" title={profile.name || profile.id}>
                                  {profile.name || profile.id.slice(0, 12)}
                                </span>
                                {isLost && (
                                  <span className="shrink-0 rounded-full bg-rose-600 px-1.5 py-0.5 text-[9px] font-semibold text-white">
                                    MẤT LOGIN
                                  </span>
                                )}
                              </div>

                              <div className="mt-0.5 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[11px] text-content-muted">
                                <span className="font-mono text-content-subtle">{profile.id.slice(0, 8)}</span>
                                <span className="uppercase text-content-subtle">{langInfo.code}</span>
                                {isYouTube && (
                                  api?.connected
                                    ? <span className="font-semibold text-emerald-600 dark:text-emerald-400">● {api.channel_name || 'Đã nối API'}</span>
                                    : oauthChecked[profile.id]
                                      ? <span className="font-semibold text-amber-600 dark:text-amber-400">○ Chưa nối API</span>
                                      : <span className="text-content-subtle">API: đang kiểm tra…</span>
                                )}
                                {showContact && (
                                  <span className="inline-flex min-w-0 items-center gap-1 md:hidden">
                                    <Mail className="h-3 w-3 shrink-0 text-content-subtle" />
                                    <span className={cn('truncate font-mono', contactText ? 'text-content-muted' : 'text-content-subtle')}>
                                      {contactText || '—'}
                                    </span>
                                  </span>
                                )}
                                {profile.tags && profile.tags.length > 0 && (
                                  <span className="truncate text-primary">
                                    {profile.tags.map((t) => `#${t}`).join(' ')}
                                  </span>
                                )}
                              </div>

                              {isLost && (
                                <p className="mt-1 line-clamp-1 text-[11px] text-rose-600 dark:text-rose-300">
                                  {profile.last_auth_error || 'Phiên đăng nhập hết hạn — bấm Đăng nhập lại.'}
                                </p>
                              )}
                            </div>

                            {showContact && (
                              <div className="hidden w-60 shrink-0 md:block">
                                <p className="text-[10px] uppercase text-content-subtle">{contactLabel}</p>
                                <p
                                  className={cn('truncate font-mono text-[11px]', contactText ? 'text-content-muted' : 'text-content-subtle')}
                                  title={
                                    email.endsWith('@pages.plusgoogle.com')
                                      ? `${email} — tài khoản thương hiệu, Google không trả email người quản lý`
                                      : contactText || (isYouTube ? 'Chưa kết nối API' : 'TikTok không trả thông tin khi chưa đăng nhập')
                                  }
                                >
                                  {contactText || '—'}
                                </p>
                                {contactExtra && (
                                  <p className="truncate text-[10px] text-content-subtle" title={contactExtra}>{contactExtra}</p>
                                )}
                              </div>
                            )}

                            <div className="flex items-center gap-1.5">
                              <Badge status={profile.type ?? 'upload'} />
                              <Button
                                variant="secondary"
                                size="sm"
                                onClick={() => navigate(`/browser-identities/${profile.id}`)}
                              >
                                <Globe weight="bold" className="h-3 w-3" />
                                Edit
                              </Button>
                              <Button
                                variant={isLost ? 'primary' : 'secondary'}
                                size="sm"
                                onClick={() => handleOpen(profile.id)}
                                className={profile.type === 'oauth' ? 'hidden' : (isLost ? 'bg-rose-600 text-white hover:bg-rose-700' : undefined)}
                              >
                                <ExternalLink weight="bold" className="h-3 w-3" />
                                {isLost ? 'Đăng nhập lại' : 'Open'}
                              </Button>
                              {isYouTube && (
                                <Button
                                  variant={api?.connected ? 'ghost' : 'primary'}
                                  size="sm"
                                  disabled={oauthBusy === profile.id}
                                  onClick={() => void connectYouTube(profile.id)}
                                >
                                  <Plus weight="bold" className="h-3 w-3" />
                                  {oauthBusy === profile.id
                                    ? 'Đang mở...'
                                    : api?.connected ? 'Kết nối lại' : 'Kết nối API'}
                                </Button>
                              )}
                              <button
                                type="button"
                                onClick={() => toggleExpanded(profile.id)}
                                className="rounded-lg p-1.5 text-content-subtle hover:bg-surface-muted hover:text-content"
                                aria-label="Chi tiết"
                              >
                                {expanded ? <CaretUp className="h-3.5 w-3.5" /> : <CaretDown className="h-3.5 w-3.5" />}
                              </button>
                              <Button
                                variant="ghost"
                                size="sm"
                                onClick={() => setDeleteId(profile.id)}
                                className="text-rose-500 hover:text-rose-600"
                                aria-label="Delete profile"
                              >
                                <Trash2 weight="bold" className="h-3.5 w-3.5" />
                              </Button>
                            </div>
                          </div>

                          {expanded && (
                            <div className="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 rounded-lg bg-surface-muted/60 px-3 py-2 text-[11px] sm:grid-cols-3 lg:grid-cols-4">
                              <Detail label="Platform" value={profile.platform || '—'} />
                              <Detail label="Language" value={`${langInfo.code.toUpperCase()} · ${langInfo.name}`} />
                              <Detail label="Voice" value={profile.voice_id || '—'} />
                              {profile.type === "upload" && <Detail label="Tách giọng gốc" value={profile.separate_vocals ? "Bật" : "Tắt"} />}
                              <Detail label="Speed" value={profile.final_speed != null ? `${profile.final_speed}x` : '—'} />
                              <Detail label="Zoom" value={profile.zoom != null ? `${profile.zoom}x` : '—'} />
                              <Detail label="Remove sub" value={profile.remove_sub == null ? '—' : profile.remove_sub ? 'On' : 'Off'} />
                              <Detail label="Watermark" value={profile.remove_watermark == null ? '—' : profile.remove_watermark ? 'On' : 'Off'} />
                              <Detail label="Flip" value={profile.flip ? 'On' : '—'} />
                              <Detail label="Cookies" value={profile.cookies_valid == null ? '—' : profile.cookies_valid ? 'Valid' : 'Invalid'} />
                              <Detail label="Health" value={profile.health || '—'} />
                              {isYouTube && <Detail label="Email" value={email || '—'} />}
                              {profile.notes && <Detail label="Notes" value={profile.notes} wide />}
                              {isTikTok && (
                                <div className="col-span-2 flex flex-wrap items-center gap-1.5 sm:col-span-3 lg:col-span-4">
                                  <input
                                    value={contactDraft[profile.id]?.email ?? (contact?.email || profile.account_email || '')}
                                    onChange={(e) => setContactDraft((prev) => ({
                                      ...prev,
                                      [profile.id]: {
                                        email: e.target.value,
                                        mobile: prev[profile.id]?.mobile ?? (contact?.mobile || profile.account_mobile || ''),
                                      },
                                    }))}
                                    placeholder="Email tài khoản TikTok"
                                    className="w-52 rounded-lg border border-border bg-surface px-2 py-1 text-[11px] text-content placeholder:text-content-subtle focus:border-primary focus:outline-none"
                                  />
                                  <input
                                    value={contactDraft[profile.id]?.mobile ?? (contact?.mobile || profile.account_mobile || '')}
                                    onChange={(e) => setContactDraft((prev) => ({
                                      ...prev,
                                      [profile.id]: {
                                        email: prev[profile.id]?.email ?? (contact?.email || profile.account_email || ''),
                                        mobile: e.target.value,
                                      },
                                    }))}
                                    placeholder="Số điện thoại"
                                    className="w-40 rounded-lg border border-border bg-surface px-2 py-1 text-[11px] text-content placeholder:text-content-subtle focus:border-primary focus:outline-none"
                                  />
                                  <Button
                                    size="sm"
                                    variant="secondary"
                                    disabled={contactSaving === profile.id}
                                    onClick={() => void saveContact(profile)}
                                  >
                                    <Save weight="bold" className="h-3 w-3" />
                                    {contactSaving === profile.id ? 'Đang lưu...' : 'Lưu'}
                                  </Button>
                                </div>
                              )}
                            </div>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </div>
              );
            })}
        </div>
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
