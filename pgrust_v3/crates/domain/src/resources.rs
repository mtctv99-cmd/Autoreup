use std::collections::HashMap;

use serde::{Deserialize, Serialize};
use thiserror::Error;
use uuid::Uuid;

use crate::nvenc::SlotKind;

#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct NodeDeviceKey {
    pub node_id: String,
    pub device_id: String,
    pub kind: SlotKind,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ResourceRequest {
    pub cpu_millicores: u32,
    pub ram_mb: u32,
    pub vram_mb: u32,
    pub disk_mb: u64,
    pub network_mbps: u32,
    pub gpu_slot_kind: Option<SlotKind>,
    pub provider_quota_key: Option<String>,
}

impl Default for ResourceRequest {
    fn default() -> Self {
        Self {
            cpu_millicores: 1_000,
            ram_mb: 512,
            vram_mb: 0,
            disk_mb: 256,
            network_mbps: 0,
            gpu_slot_kind: None,
            provider_quota_key: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NodeCapacity {
    pub node_id: String,
    pub total_cpu_millicores: u32,
    pub used_cpu_millicores: u32,
    pub total_ram_mb: u32,
    pub used_ram_mb: u32,
    pub free_disk_mb: u64,
    pub min_disk_headroom_mb: u64,
    pub devices: Vec<DeviceCapacity>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DeviceCapacity {
    pub device_id: String,
    pub kind: SlotKind,
    pub total_slots: u32,
    pub total_vram_mb: u32,
    pub free_vram_mb: u32,
    pub cooldown_until_ms: Option<i64>,
    pub quarantine_until_ms: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ResourceLease {
    pub lease_id: Uuid,
    pub fencing_token: u64,
    pub node_id: String,
    pub device_id: Option<String>,
    pub kind: Option<SlotKind>,
    pub request: ResourceRequest,
    pub expires_at_ms: i64,
    pub process_verified_exited: bool,
}

#[derive(Debug, Error, PartialEq, Eq)]
pub enum ResourceError {
    #[error(
        "insufficient disk headroom on node {node_id}: free={free_mb}MB < required={required_mb}MB"
    )]
    DiskHeadroomLow {
        node_id: String,
        free_mb: u64,
        required_mb: u64,
    },
    #[error("no eligible node/device capacity for request")]
    CapacityExhausted,
    #[error("resource lease {lease_id} still active until process exit is verified")]
    ProcessStillAlive { lease_id: Uuid },
}

/// Multi-node, capability-aware resource pool.
/// Prevents two nodes from colliding on `gpu_index=0`, checks disk headroom,
/// and blocks GPU/slot reuse after expiry until process exit or quarantine window passes.
#[derive(Debug, Default, Clone)]
pub struct NodeResourcePool {
    nodes: HashMap<String, NodeCapacity>,
    leases: HashMap<Uuid, ResourceLease>,
    quarantined_leases: Vec<ResourceLease>,
}

impl NodeResourcePool {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn upsert_node(&mut self, node: NodeCapacity) {
        self.nodes.insert(node.node_id.clone(), node);
    }

    fn active_slots_for(&self, node_id: &str, device_id: &str, kind: SlotKind, now_ms: i64) -> u32 {
        let live = self
            .leases
            .values()
            .filter(|l| {
                l.node_id == node_id
                    && l.device_id.as_deref() == Some(device_id)
                    && l.kind == Some(kind)
                    && (l.expires_at_ms > now_ms || !l.process_verified_exited)
            })
            .count() as u32;
        let quarantined = self
            .quarantined_leases
            .iter()
            .filter(|l| {
                l.node_id == node_id
                    && l.device_id.as_deref() == Some(device_id)
                    && l.kind == Some(kind)
                    && !l.process_verified_exited
                    && l.expires_at_ms > now_ms
            })
            .count() as u32;
        live + quarantined
    }

    pub fn reserve(
        &mut self,
        lease_id: Uuid,
        fencing_token: u64,
        preferred_node: Option<&str>,
        req: ResourceRequest,
        now_ms: i64,
        ttl_ms: i64,
    ) -> Result<ResourceLease, ResourceError> {
        let mut candidates: Vec<&NodeCapacity> = self
            .nodes
            .values()
            .filter(|n| {
                n.total_cpu_millicores.saturating_sub(n.used_cpu_millicores) >= req.cpu_millicores
                    && n.total_ram_mb.saturating_sub(n.used_ram_mb) >= req.ram_mb
                    && n.free_disk_mb >= n.min_disk_headroom_mb.saturating_add(req.disk_mb)
            })
            .collect();

        candidates.sort_by_key(|n| {
            let pref = if preferred_node == Some(n.node_id.as_str()) {
                0
            } else {
                1
            };
            (pref, n.used_cpu_millicores, n.node_id.clone())
        });

        for node in candidates {
            if let Some(kind) = req.gpu_slot_kind {
                let chosen = node
                    .devices
                    .iter()
                    .filter(|d| {
                        d.kind == kind
                            && d.cooldown_until_ms.is_none_or(|u| now_ms >= u)
                            && d.quarantine_until_ms.is_none_or(|u| now_ms >= u)
                            && d.free_vram_mb >= req.vram_mb
                            && self.active_slots_for(&node.node_id, &d.device_id, kind, now_ms)
                                < d.total_slots
                    })
                    .min_by_key(|d| {
                        (
                            self.active_slots_for(&node.node_id, &d.device_id, kind, now_ms),
                            d.device_id.clone(),
                        )
                    });
                let Some(device) = chosen else {
                    continue;
                };
                let device_id = device.device_id.clone();
                let node_id = node.node_id.clone();
                let node_mut = self.nodes.get_mut(&node_id).expect("node exists");
                node_mut.used_cpu_millicores += req.cpu_millicores;
                node_mut.used_ram_mb += req.ram_mb;
                let lease = ResourceLease {
                    lease_id,
                    fencing_token,
                    node_id,
                    device_id: Some(device_id),
                    kind: Some(kind),
                    request: req,
                    expires_at_ms: now_ms + ttl_ms,
                    process_verified_exited: false,
                };
                self.leases.insert(lease_id, lease.clone());
                return Ok(lease);
            } else {
                let node_id = node.node_id.clone();
                let node_mut = self.nodes.get_mut(&node_id).expect("node exists");
                node_mut.used_cpu_millicores += req.cpu_millicores;
                node_mut.used_ram_mb += req.ram_mb;
                let lease = ResourceLease {
                    lease_id,
                    fencing_token,
                    node_id,
                    device_id: None,
                    kind: None,
                    request: req,
                    expires_at_ms: now_ms + ttl_ms,
                    process_verified_exited: false,
                };
                self.leases.insert(lease_id, lease.clone());
                return Ok(lease);
            }
        }
        Err(ResourceError::CapacityExhausted)
    }

    /// Reconcile an expired lease: only mark GPU/resource slot reusable after process exit is verified
    /// (or after explicit quarantine window).
    pub fn expire_lease(
        &mut self,
        lease_id: Uuid,
        process_exited: bool,
        quarantine_ms: i64,
        now_ms: i64,
    ) -> bool {
        let Some(mut lease) = self.leases.remove(&lease_id) else {
            return false;
        };
        if let Some(node) = self.nodes.get_mut(&lease.node_id) {
            node.used_cpu_millicores = node
                .used_cpu_millicores
                .saturating_sub(lease.request.cpu_millicores);
            node.used_ram_mb = node.used_ram_mb.saturating_sub(lease.request.ram_mb);
        }
        lease.process_verified_exited = process_exited;
        if !process_exited && lease.kind.is_some() {
            lease.expires_at_ms = now_ms + quarantine_ms;
            self.quarantined_leases.push(lease);
        }
        true
    }

    pub fn confirm_process_exited(&mut self, lease_id: Uuid) -> bool {
        if let Some(lease) = self.leases.get_mut(&lease_id) {
            lease.process_verified_exited = true;
            return true;
        }
        let before = self.quarantined_leases.len();
        self.quarantined_leases.retain(|l| l.lease_id != lease_id);
        self.quarantined_leases.len() < before
    }

    pub fn release(&mut self, lease_id: Uuid, fencing_token: u64) -> bool {
        let Some(lease) = self.leases.get(&lease_id) else {
            return false;
        };
        if lease.fencing_token != fencing_token {
            return false;
        }
        let lease = self.leases.remove(&lease_id).expect("checked");
        if let Some(node) = self.nodes.get_mut(&lease.node_id) {
            node.used_cpu_millicores = node
                .used_cpu_millicores
                .saturating_sub(lease.request.cpu_millicores);
            node.used_ram_mb = node.used_ram_mb.saturating_sub(lease.request.ram_mb);
        }
        true
    }
}
