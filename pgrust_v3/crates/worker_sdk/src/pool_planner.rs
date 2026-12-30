//! Process-pool policy. Resource admission is supplied by the host supervisor.
use std::collections::BTreeMap;

#[derive(Clone, Copy, Debug)]
pub struct Bounds {
    pub minimum: usize,
    pub initial: usize,
    pub maximum: usize,
}
#[derive(Default)]
pub struct Observation {
    pub runnable: BTreeMap<String, usize>,
    pub idle_online: BTreeMap<String, bool>,
    pub overrides: BTreeMap<String, usize>,
    pub low_disk: bool,
}
pub struct Planner {
    pub bounds: BTreeMap<String, Bounds>,
    pub targets: BTreeMap<String, usize>,
    busy: BTreeMap<String, u64>,
    idle: BTreeMap<String, u64>,
    last_change: Option<u64>,
}
impl Planner {
    pub fn new(bounds: BTreeMap<String, Bounds>) -> Result<Self, &'static str> {
        if bounds.is_empty()
            || bounds
                .values()
                .any(|b| b.minimum > b.initial || b.initial > b.maximum || b.maximum > 64)
            || bounds.values().map(|b| b.maximum).sum::<usize>() > 64
        {
            return Err("invalid pool bounds");
        }
        let targets = bounds.iter().map(|(r, b)| (r.clone(), b.initial)).collect();
        Ok(Self {
            bounds,
            targets,
            busy: BTreeMap::new(),
            idle: BTreeMap::new(),
            last_change: None,
        })
    }
    pub fn suspend(&mut self) {
        self.busy.clear();
        self.idle.clear();
    }
    /// Call suspend on unavailable status or maintenance; do not reconcile children.
    pub fn plan(
        &mut self,
        data: &Observation,
        now: u64,
        autoscale: bool,
        mut admit: impl FnMut(&str, usize) -> bool,
    ) -> BTreeMap<String, usize> {
        for (role, b) in &self.bounds {
            if let Some(desired) = data.overrides.get(role) {
                self.targets
                    .insert(role.clone(), (*desired).clamp(b.minimum, b.maximum));
                self.busy.remove(role);
                self.idle.remove(role);
                continue;
            }
            if !autoscale {
                self.targets.insert(role.clone(), b.initial);
                self.busy.remove(role);
                self.idle.remove(role);
                continue;
            }
            let count = self.targets[role];
            let ready = data.runnable.get(role).copied().unwrap_or(0);
            if ready > 0 && !data.low_disk && count < b.maximum {
                self.busy.entry(role.clone()).or_insert(now);
            } else {
                self.busy.remove(role);
            }
            if ready == 0 && count > b.minimum && data.idle_online.get(role) == Some(&true) {
                self.idle.entry(role.clone()).or_insert(now);
            } else {
                self.idle.remove(role);
            }
            if self.last_change.is_some_and(|t| now.saturating_sub(t) < 60) {
                continue;
            }
            let next = if self
                .busy
                .get(role)
                .is_some_and(|t| now.saturating_sub(*t) >= 60)
                && admit(role, count)
            {
                Some(count + 1)
            } else if self
                .idle
                .get(role)
                .is_some_and(|t| now.saturating_sub(*t) >= 300)
            {
                Some(count - 1)
            } else {
                None
            };
            if let Some(next) = next {
                self.targets.insert(role.clone(), next);
                self.last_change = Some(now);
                self.busy.remove(role);
                self.idle.remove(role);
            }
        }
        self.targets.clone()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn planner() -> Planner {
        Planner::new(BTreeMap::from([(
            "tts".into(),
            Bounds {
                minimum: 0,
                initial: 1,
                maximum: 2,
            },
        )]))
        .unwrap()
    }
    #[test]
    fn sustained_demand_and_idle_windows() {
        let mut p = planner();
        let mut o = Observation::default();
        o.runnable.insert("tts".into(), 1);
        assert_eq!(p.plan(&o, 0, true, |_, _| true)["tts"], 1);
        assert_eq!(p.plan(&o, 59, true, |_, _| true)["tts"], 1);
        assert_eq!(p.plan(&o, 60, true, |_, _| true)["tts"], 2);
        o.runnable.clear();
        o.idle_online.insert("tts".into(), true);
        p.plan(&o, 61, true, |_, _| true);
        assert_eq!(p.plan(&o, 360, true, |_, _| true)["tts"], 2);
        assert_eq!(p.plan(&o, 361, true, |_, _| true)["tts"], 1);
    }
    #[test]
    fn admission_denial_and_low_disk_preserve_bounds_and_reset_demand() {
        let mut p = planner();
        let mut o = Observation::default();
        o.runnable.insert("tts".into(), 10);
        p.plan(&o, 0, true, |_, _| true);
        assert_eq!(p.plan(&o, 60, true, |_, _| false)["tts"], 1);
        o.low_disk = true;
        assert_eq!(p.plan(&o, 61, true, |_, _| true)["tts"], 1);
        o.low_disk = false;
        assert_eq!(p.plan(&o, 120, true, |_, _| true)["tts"], 1);
        assert_eq!(p.plan(&o, 180, true, |_, _| true)["tts"], 2);
        assert_eq!(p.plan(&o, 1000, true, |_, _| true)["tts"], 2);
    }
    #[test]
    fn busy_or_offline_worker_resets_scale_down_window() {
        let mut p = planner();
        let mut o = Observation::default();
        o.idle_online.insert("tts".into(), true);
        p.plan(&o, 0, true, |_, _| true);
        o.idle_online.insert("tts".into(), false);
        assert_eq!(p.plan(&o, 299, true, |_, _| true)["tts"], 1);
        o.idle_online.insert("tts".into(), true);
        p.plan(&o, 300, true, |_, _| true);
        assert_eq!(p.plan(&o, 599, true, |_, _| true)["tts"], 1);
        assert_eq!(p.plan(&o, 600, true, |_, _| true)["tts"], 0);
    }
    #[test]
    fn maintenance_resets_demand_and_override_clamps() {
        let mut p = planner();
        let mut o = Observation::default();
        o.runnable.insert("tts".into(), 1);
        p.plan(&o, 0, true, |_, _| true);
        p.suspend();
        assert_eq!(p.plan(&o, 60, true, |_, _| true)["tts"], 1);
        o.overrides.insert("tts".into(), 99);
        assert_eq!(p.plan(&o, 61, true, |_, _| false)["tts"], 2);
    }
    #[test]
    fn multiple_roles_share_cooldown_and_suspend_resets_windows() {
        let bounds = Bounds {
            minimum: 0,
            initial: 1,
            maximum: 2,
        };
        let mut p = Planner::new(BTreeMap::from([
            ("audio".into(), bounds),
            ("tts".into(), bounds),
        ]))
        .unwrap();
        let mut o = Observation::default();
        o.runnable = BTreeMap::from([("audio".into(), 1), ("tts".into(), 1)]);
        p.plan(&o, 0, true, |_, _| true);
        let targets = p.plan(&o, 60, true, |_, _| true);
        assert_eq!((targets["audio"], targets["tts"]), (2, 1));
        p.suspend();
        assert_eq!(p.plan(&o, 120, true, |_, _| true)["tts"], 1);
        assert_eq!(p.plan(&o, 179, true, |_, _| true)["tts"], 1);
        assert_eq!(p.plan(&o, 180, true, |_, _| true)["tts"], 2);
    }
}
