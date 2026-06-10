import { useState, useCallback } from "react";
import { Plus, X, CaretDown, CaretUp } from "../lib/icons";
import { apiRequest } from "../lib/api";
import { Card, CardHeader, CardTitle } from "./ui/Card";
import { Button } from "./ui/Button";
import { Field, Input } from "./ui/Field";
import { EmptyState } from "./ui/EmptyState";
import { cn } from "../lib/utils";

interface Provider {
  id: number;
  name: string;
  provider_type: string;
  cached_models?: string[];
}

interface ProviderManagerProps {
  providers: Provider[];
  onProvidersChange: () => void;
}

const PROVIDER_TYPES = [
  { value: "proxyapi", label: "ProxyAPI" },
  { value: "ollama", label: "Ollama" },
  { value: "copilot", label: "Copilot" },
];

function ProviderManager({ providers, onProvidersChange }: ProviderManagerProps) {
  const [expanded, setExpanded] = useState<Record<number, boolean>>({});
  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState({ name: "", provider_type: "proxyapi", base_url: "", api_key: "" });
  const [saving, setSaving] = useState(false);
  const [connecting, setConnecting] = useState<number | null>(null);
  const [deleting, setDeleting] = useState<number | null>(null);

  const toggleExpand = useCallback((id: number) => {
    setExpanded((prev) => ({ ...prev, [id]: !prev[id] }));
  }, []);

  const handleAdd = useCallback(async () => {
    if (!form.name.trim()) return;
    setSaving(true);
    try {
      await apiRequest("/api/providers/", {
        method: "POST",
        body: JSON.stringify({
          name: form.name.trim(),
          provider_type: form.provider_type,
          base_url: form.base_url.trim() || undefined,
          api_key: form.api_key.trim() || undefined,
        }),
      });
      setForm({ name: "", provider_type: "proxyapi", base_url: "", api_key: "" });
      setShowForm(false);
      onProvidersChange();
    } catch (err) {
      console.error("Failed to add provider", err);
    } finally {
      setSaving(false);
    }
  }, [form, onProvidersChange]);

  const handleDelete = useCallback(
    async (id: number) => {
      setDeleting(id);
      try {
        await apiRequest(`/api/providers/${id}`, { method: "DELETE" });
        onProvidersChange();
      } catch (err) {
        console.error("Failed to delete provider", err);
      } finally {
        setDeleting(null);
      }
    },
    [onProvidersChange],
  );

  const handleConnect = useCallback(
    async (id: number) => {
      setConnecting(id);
      try {
        await apiRequest(`/api/providers/${id}/connect`, { method: "POST" });
        onProvidersChange();
      } catch (err) {
        console.error("Failed to connect provider", err);
      } finally {
        setConnecting(null);
      }
    },
    [onProvidersChange],
  );

  if (providers.length === 0 && !showForm) {
    return (
      <div className="space-y-4">
        <EmptyState
          title="No providers configured"
          description="Add an AI provider to get started with translations and other AI-powered features."
          action={
            <Button size="sm" onClick={() => setShowForm(true)}>
              <Plus size={14} /> Add Provider
            </Button>
          }
        />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Add button */}
      {!showForm && (
        <Button size="sm" onClick={() => setShowForm(true)}>
          <Plus size={14} /> Add Provider
        </Button>
      )}

      {/* Add form */}
      {showForm && (
        <Card inset className="border-primary/30">
          <CardHeader>
            <CardTitle>New Provider</CardTitle>
            <button
              onClick={() => setShowForm(false)}
              className="text-content-subtle hover:text-content transition-colors"
            >
              <X size={16} />
            </button>
          </CardHeader>

          <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="Name" required>
              <Input
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                placeholder="My Provider"
              />
            </Field>

            <Field label="Type" required>
              <select
                value={form.provider_type}
                onChange={(e) => setForm((f) => ({ ...f, provider_type: e.target.value }))}
                className="w-full rounded-xl border border-border bg-surface px-4 py-2.5 text-sm text-content focus:border-primary focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                {PROVIDER_TYPES.map((t) => (
                  <option key={t.value} value={t.value}>
                    {t.label}
                  </option>
                ))}
              </select>
            </Field>

            <Field label="Base URL">
              <Input
                value={form.base_url}
                onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
                placeholder="http://localhost:11434"
              />
            </Field>

            <Field label="API Key">
              <Input
                type="password"
                value={form.api_key}
                onChange={(e) => setForm((f) => ({ ...f, api_key: e.target.value }))}
                placeholder="sk-..."
              />
            </Field>
          </div>

          <div className="mt-4 flex justify-end gap-2">
            <Button variant="ghost" size="sm" onClick={() => setShowForm(false)}>
              Cancel
            </Button>
            <Button size="sm" onClick={handleAdd} disabled={saving || !form.name.trim()}>
              {saving ? "Saving..." : "Save"}
            </Button>
          </div>
        </Card>
      )}

      {/* Provider cards */}
      <div className="grid grid-cols-1 gap-3">
        {providers.map((p) => {
          const models = p.cached_models ?? [];
          const isExpanded = expanded[p.id] ?? false;

          return (
            <Card key={p.id} inset>
              <CardHeader>
                <div className="flex items-center gap-2 min-w-0">
                  <span className="text-sm font-semibold text-content truncate">
                    {p.name}
                  </span>
                  <span
                    className={cn(
                      "rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider",
                      p.provider_type === "proxyapi"
                        ? "bg-violet-100 text-violet-700 dark:bg-violet-950/40 dark:text-violet-400"
                        : p.provider_type === "ollama"
                          ? "bg-orange-100 text-orange-700 dark:bg-orange-950/40 dark:text-orange-400"
                          : "bg-cyan-100 text-cyan-700 dark:bg-cyan-950/40 dark:text-cyan-400",
                    )}
                  >
                    {p.provider_type}
                  </span>
                  <span className="rounded bg-surface-muted px-1.5 py-0.5 text-[10px] font-medium text-content-muted">
                    {models.length} models
                  </span>
                </div>

                <div className="flex items-center gap-1.5 shrink-0">
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => handleConnect(p.id)}
                    disabled={connecting === p.id}
                  >
                    {connecting === p.id ? "Connecting..." : "Connect"}
                  </Button>
                  <Button
                    variant="danger"
                    size="sm"
                    onClick={() => handleDelete(p.id)}
                    disabled={deleting === p.id}
                  >
                    {deleting === p.id ? "..." : "Delete"}
                  </Button>
                  {models.length > 0 && (
                    <button
                      onClick={() => toggleExpand(p.id)}
                      className="rounded-lg p-1.5 text-content-subtle hover:bg-surface-muted transition-colors"
                    >
                      {isExpanded ? <CaretUp size={14} /> : <CaretDown size={14} />}
                    </button>
                  )}
                </div>
              </CardHeader>

              {/* Expandable model list */}
              {isExpanded && models.length > 0 && (
                <div className="mt-3 flex flex-wrap gap-1.5 border-t border-border pt-3">
                  {models.map((m) => (
                    <span
                      key={m}
                      className="rounded-md bg-surface-muted px-2 py-0.5 text-[11px] font-mono text-content-muted"
                    >
                      {m}
                    </span>
                  ))}
                </div>
              )}
            </Card>
          );
        })}
      </div>
    </div>
  );
}

export { ProviderManager };
export type { ProviderManagerProps, Provider };
