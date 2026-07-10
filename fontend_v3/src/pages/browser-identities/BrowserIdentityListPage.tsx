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
  toVietnamTime,
  getVoices,
  getRenderProfiles,
} from "../../lib/api";
import type { BrowserProfile, VoiceItem, RenderProfile } from "../../lib/types";
import type { BrowserProfileType } from "./types";

/* ── Confirm Dialog ── */
function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel,
  onConfirm,
  onCancel,
  loading,
}: {
  open: boolean;
  title: string;
  message: string;
  confirmLabel: string;
  onConfirm: () => void;
  onCancel: () => void;
  loading?: boolean;
}) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <Card inset className="w-full max-w-sm space-y-4">
        <h3 className="text-sm font-semibold text-content">{title}</h3>
        <p className="text-sm text-content-muted">{message}</p>
        <div className="flex items-center justify-end gap-2 pt-2">
          <Button variant="secondary" size="sm" onClick={onCancel} disabled={loading}>
            Cancel
          </Button>
          <Button variant="danger" size="sm" onClick={onConfirm} disabled={loading}>
            {loading ? "Processing..." : confirmLabel}
          </Button>
        </div>
      </Card>
    </div>
  );
}

/* ── BrowserIdentityListPage ── */
function BrowserIdentityListPage() {
  const navigate = useNavigate();
  const [profiles, setProfiles] = useState<BrowserProfile[]>([]);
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
  const [voices, setVoices] = useState<VoiceItem[]>([]);
  const [renderProfiles, setRenderProfiles] = useState<RenderProfile[]>([]);
  const [addRenderProfileId, setAddRenderProfileId] = useState("");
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
    getRenderProfiles().then(r => setRenderProfiles(r as RenderProfile[])).catch(() => {});
  }, [fetchProfiles]);

  /* ── Add ── */
  const handleAdd = useCallback(async () => {
    if (!addName.trim()) return;
    setAddLoading(true);
    setError(null);
    try {
      await createBrowserProfile({
        name: addName.trim(),
        platform: addPlatform || undefined,
        type: addType,
        language: addLanguage || undefined,
        voice_id: addVoiceId || undefined,
        render_profile_id: addRenderProfileId || undefined,
      });
      setAddName("");
      setAddPlatform("");
      setAddLanguage("");
      setAddVoiceId("");
      setAddRenderProfileId("");
      setAddType("upload");
      setShowAdd(false);
      setMessage("Profile created");
      fetchProfiles();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to create profile");
    } finally {
      setAddLoading(false);
    }
  }, [addName, addPlatform, addType, fetchProfiles]);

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

  /* ── Open ── */
  const handleOpen = useCallback(async (id: string) => {
    try {
      await openBrowserProfile(id);
      setMessage("Browser opened");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to open browser");
    }
  }, []);

  /* ── Stats ── */
  const platformCounts: Record<string, number> = {};
  for (const p of profiles) {
    const key = p.platform || "unknown";
    platformCounts[key] = (platformCounts[key] || 0) + 1;
  }

  const bilibiliProfiles = profiles.filter(
    (p) => p.platform?.toLowerCase() === "bilibili",
  );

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
      className="space-y-5"
    >
      <PageHeader
        title="Browser identities"
        description={`${profiles.length} profiles loaded. Quản lý danh tính browser, proxy và lịch chạy.`}
        actions={<>
          <Button size="sm" variant="primary" onClick={() => setShowAdd(true)}>
            <Plus weight="bold" className="h-3.5 w-3.5" />
            Add Profile
          </Button>
          <Button size="sm" variant="ghost" onClick={fetchProfiles}>
            <RefreshCw weight="bold" className="h-3.5 w-3.5" />
            Refresh
          </Button>
        </>}
      />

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

      {/* Stats */}
      <div className="flex flex-wrap gap-2">
        <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-surface px-3 py-1.5 text-xs font-medium shadow-sm">
          Total: {profiles.length}
        </span>
        {Object.entries(platformCounts).map(([platform, count]) => (
          <span
            key={platform}
            className="inline-flex items-center gap-1.5 rounded-full border border-border bg-surface px-3 py-1.5 text-xs font-medium shadow-sm"
          >
            <PlatformIcon platform={platform} size="sm" />
            {count}
          </span>
        ))}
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
                Render Profile
              </label>
              <select
                value={addRenderProfileId}
                onChange={(e) => setAddRenderProfileId(e.target.value)}
                className="w-full rounded-xl border border-border bg-surface px-3 py-2 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <option value="">Default</option>
                {renderProfiles.map((rp) => (
                  <option key={rp.id} value={rp.id}>{rp.name}</option>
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
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {profiles.map((profile) => (
            <Card key={profile.id} inset className="space-y-3">
              {/* Header */}
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2.5">
                  <PlatformIcon platform={profile.platform ?? ''} size="lg" />
                  <div className="min-w-0">
                    <p className="text-sm font-semibold text-content">
                      {profile.name || profile.id.slice(0, 12)}
                    </p>
                    {profile.platform && (
                      <p className="text-[10px] text-content-muted">{profile.platform}</p>
                    )}
                  </div>
                </div>
                <Badge status={profile.type ?? "upload"} />
              </div>

              {/* Details */}
              <div className="grid grid-cols-2 gap-1.5 text-[11px]">
                {profile.group_name && (
                  <div className="rounded bg-surface-muted px-2 py-1">
                    <span className="text-content-subtle">Group: </span>
                    <span className="font-medium text-content">{profile.group_name}</span>
                  </div>
                )}
                {profile.channel_name && (
                  <div className="rounded bg-surface-muted px-2 py-1">
                    <span className="text-content-subtle">Channel: </span>
                    <span className="font-medium text-content">{profile.channel_name}</span>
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
                {profile.language && (
                  <div className="rounded bg-surface-muted px-2 py-1">
                    <span className="text-content-subtle">Language: </span>
                    <span className="font-medium text-content uppercase">{profile.language}</span>
                  </div>
                )}
                {profile.render_profile_id && (
                  <div className="rounded bg-surface-muted px-2 py-1 col-span-2">
                    <span className="text-content-subtle">Render: </span>
                    <span className="font-medium text-content">{profile.render_profile_id}</span>
                  </div>
                )}
                {profile.voice_id && (
                  <div className="rounded bg-surface-muted px-2 py-1 col-span-2">
                    <span className="text-content-subtle">Voice: </span>
                    <span className="font-medium text-content">{profile.voice_id}</span>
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
                {profile.last_login && (
                  <div className="col-span-2 rounded bg-surface-muted px-2 py-1">
                    <span className="text-content-subtle">Last login: </span>
                    <span className="font-medium text-content">
                      {toVietnamTime(profile.last_login)}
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
        message="Are you sure you want to delete this browser profile? This cannot be undone."
        confirmLabel="Delete"
        onConfirm={handleDelete}
        onCancel={() => setDeleteId(null)}
        loading={deleteLoading}
      />
    </motion.div>
  );
}

export { BrowserIdentityListPage };
