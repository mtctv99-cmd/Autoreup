use std::collections::HashMap;

use serde::{Deserialize, Serialize};
use thiserror::Error;
use uuid::Uuid;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum NvencError {
    #[error("no available {slot_kind:?} slots (all busy or in OOM cooldown)")]
    NoSlotAvailable { slot_kind: SlotKind },
    #[error("slot lease mismatch for gpu={gpu_index} slot={slot_no}")]
    LeaseMismatch { gpu_index: u32, slot_no: u32 },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SlotKind {
    Nvenc,
    Demucs,
    ImageGen,
}

impl SlotKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Nvenc => "nvenc",
            Self::Demucs => "demucs",
            Self::ImageGen => "image_gen",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "nvenc" => Some(Self::Nvenc),
            "demucs" => Some(Self::Demucs),
            "image_gen" => Some(Self::ImageGen),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct GpuSlot {
    pub gpu_index: u32,
    pub slot_kind: SlotKind,
    pub slot_no: u32,
    pub task_id: Option<u64>,
    pub lease_id: Option<Uuid>,
    pub fencing_token: Option<u64>,
    pub worker_id: Option<String>,
    pub expires_at_ms: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct GpuHealth {
    pub gpu_index: u32,
    pub device_name: String,
    pub vram_mb: u32,
    pub oom_cooldown_until_ms: Option<i64>,
    pub last_error: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SlotAllocation {
    pub gpu_index: u32,
    pub slot_kind: SlotKind,
    pub slot_no: u32,
    pub expires_at_ms: i64,
}

#[derive(Debug, Default, Clone)]
pub struct NvencGovernor {
    slots: Vec<GpuSlot>,
    health: HashMap<u32, GpuHealth>,
}

impl NvencGovernor {
    pub fn new() -> Self {
        Self::default()
    }

    /// Configures or updates the number of slots on a GPU for a given `SlotKind`.
    /// Existing active leases are preserved; only idle slots are trimmed on shrink.
    pub fn configure_gpu(
        &mut self,
        gpu_index: u32,
        device_name: impl Into<String>,
        vram_mb: u32,
        slot_kind: SlotKind,
        slot_count: u32,
    ) {
        self.health.entry(gpu_index).or_insert_with(|| GpuHealth {
            gpu_index,
            device_name: device_name.into(),
            vram_mb,
            oom_cooldown_until_ms: None,
            last_error: None,
        });

        let mut existing: Vec<u32> = self
            .slots
            .iter()
            .filter(|s| s.gpu_index == gpu_index && s.slot_kind == slot_kind)
            .map(|s| s.slot_no)
            .collect();
        existing.sort_unstable();

        let current_count = existing.len() as u32;
        if slot_count > current_count {
            for slot_no in 0..slot_count {
                if !existing.contains(&slot_no) {
                    self.slots.push(GpuSlot {
                        gpu_index,
                        slot_kind,
                        slot_no,
                        task_id: None,
                        lease_id: None,
                        fencing_token: None,
                        worker_id: None,
                        expires_at_ms: None,
                    });
                }
            }
        } else if slot_count < current_count {
            let mut to_remove = current_count - slot_count;
            self.slots.retain(|s| {
                if to_remove > 0
                    && s.gpu_index == gpu_index
                    && s.slot_kind == slot_kind
                    && s.lease_id.is_none()
                    && s.slot_no >= slot_count
                {
                    to_remove -= 1;
                    false
                } else {
                    true
                }
            });
        }
    }

    pub fn is_gpu_healthy(&self, gpu_index: u32, now_ms: i64) -> bool {
        match self.health.get(&gpu_index) {
            Some(h) => h.oom_cooldown_until_ms.is_none_or(|until| now_ms >= until),
            None => true,
        }
    }

    pub fn mark_oom(
        &mut self,
        gpu_index: u32,
        cooldown_ms: i64,
        now_ms: i64,
        error: impl Into<String>,
    ) {
        let entry = self.health.entry(gpu_index).or_insert_with(|| GpuHealth {
            gpu_index,
            device_name: format!("gpu-{gpu_index}"),
            vram_mb: 0,
            oom_cooldown_until_ms: None,
            last_error: None,
        });
        entry.oom_cooldown_until_ms = Some(now_ms + cooldown_ms);
        entry.last_error = Some(error.into());
    }

    pub fn release_cooldown(&mut self, gpu_index: u32) {
        if let Some(h) = self.health.get_mut(&gpu_index) {
            h.oom_cooldown_until_ms = None;
        }
    }

    /// Reaps any expired GPU slot leases before attempting allocation.
    pub fn reap_expired(&mut self, now_ms: i64) -> usize {
        let mut reaped = 0;
        for slot in &mut self.slots {
            if let Some(exp) = slot.expires_at_ms {
                if exp <= now_ms {
                    slot.task_id = None;
                    slot.lease_id = None;
                    slot.fencing_token = None;
                    slot.worker_id = None;
                    slot.expires_at_ms = None;
                    reaped += 1;
                }
            }
        }
        reaped
    }

    /// Phase-2 GPU acquire: picks preferred healthy GPU if free, otherwise least-loaded healthy GPU.
    #[allow(clippy::too_many_arguments)]
    pub fn acquire(
        &mut self,
        task_id: u64,
        lease_id: Uuid,
        fencing_token: u64,
        worker_id: impl Into<String>,
        slot_kind: SlotKind,
        preferred_gpu: Option<u32>,
        now_ms: i64,
        ttl_ms: i64,
    ) -> Result<SlotAllocation, NvencError> {
        self.reap_expired(now_ms);

        // Compute active count per GPU for least-loaded placement.
        let mut active_per_gpu: HashMap<u32, usize> = HashMap::new();
        for s in &self.slots {
            if s.slot_kind == slot_kind {
                let count = active_per_gpu.entry(s.gpu_index).or_insert(0);
                if s.lease_id.is_some() {
                    *count += 1;
                }
            }
        }

        let mut candidate_indices: Vec<usize> = self
            .slots
            .iter()
            .enumerate()
            .filter(|(_, s)| {
                s.slot_kind == slot_kind
                    && s.lease_id.is_none()
                    && self.is_gpu_healthy(s.gpu_index, now_ms)
            })
            .map(|(i, _)| i)
            .collect();

        candidate_indices.sort_by_key(|&idx| {
            let s = &self.slots[idx];
            let pref_rank = if preferred_gpu == Some(s.gpu_index) {
                0
            } else {
                1
            };
            let load = active_per_gpu.get(&s.gpu_index).copied().unwrap_or(0);
            (pref_rank, load, s.gpu_index, s.slot_no)
        });

        let Some(&chosen_idx) = candidate_indices.first() else {
            return Err(NvencError::NoSlotAvailable { slot_kind });
        };

        let expires_at_ms = now_ms + ttl_ms;
        let slot = &mut self.slots[chosen_idx];
        slot.task_id = Some(task_id);
        slot.lease_id = Some(lease_id);
        slot.fencing_token = Some(fencing_token);
        slot.worker_id = Some(worker_id.into());
        slot.expires_at_ms = Some(expires_at_ms);

        Ok(SlotAllocation {
            gpu_index: slot.gpu_index,
            slot_kind: slot.slot_kind,
            slot_no: slot.slot_no,
            expires_at_ms,
        })
    }

    /// Renews all GPU slots held by `(lease_id, fencing_token)`.
    pub fn renew_for_lease(
        &mut self,
        lease_id: Uuid,
        fencing_token: u64,
        new_expires_at_ms: i64,
    ) -> usize {
        let mut renewed = 0;
        for slot in &mut self.slots {
            if slot.lease_id == Some(lease_id) && slot.fencing_token == Some(fencing_token) {
                slot.expires_at_ms = Some(new_expires_at_ms);
                renewed += 1;
            }
        }
        renewed
    }

    /// Releases all GPU slots held by `(lease_id, fencing_token)`.
    pub fn release_for_lease(&mut self, lease_id: Uuid, fencing_token: u64) -> usize {
        let mut released = 0;
        for slot in &mut self.slots {
            if slot.lease_id == Some(lease_id) && slot.fencing_token == Some(fencing_token) {
                slot.task_id = None;
                slot.lease_id = None;
                slot.fencing_token = None;
                slot.worker_id = None;
                slot.expires_at_ms = None;
                released += 1;
            }
        }
        released
    }

    pub fn slots(&self) -> &[GpuSlot] {
        &self.slots
    }

    pub fn health_list(&self) -> Vec<GpuHealth> {
        let mut out: Vec<GpuHealth> = self.health.values().cloned().collect();
        out.sort_by_key(|h| h.gpu_index);
        out
    }
}
