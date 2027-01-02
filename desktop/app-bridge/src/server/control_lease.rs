use std::time::{Duration, Instant};

use crate::protocol::{error_kind, ControlLeaseRequest, ControlLeaseResponse, ErrorInfo};

use super::{default_lease_ttl, generate_lease_id, lease_id_from, lease_required, lease_ttl};

/// In-process mockup of an exclusive whole-screen control lease.
///
/// Only one caller may hold the lease at a time; expiry clears it lazily on
/// access. A production build will back this with an OS-level input lock so
/// other processes cannot inject input while a task controls the screen.
#[derive(Debug, Default)]
pub(super) struct ControlLeaseManager {
    lease: Option<ActiveControlLease>,
}

#[derive(Debug, Clone)]
struct ActiveControlLease {
    lease_id: String,
    owner: Option<String>,
    task_id: Option<String>,
    ttl: Duration,
    expires_at: Instant,
}

impl ControlLeaseManager {
    pub(super) fn acquire(
        &mut self,
        request: &ControlLeaseRequest,
    ) -> Result<ControlLeaseResponse, ErrorInfo> {
        let now = Instant::now();
        self.clear_if_expired(now);

        if let Some(active) = &self.lease {
            let remaining = active.remaining_ms(now);
            let holder = active
                .owner
                .as_deref()
                .or(active.task_id.as_deref())
                .unwrap_or("another caller");
            return Err(ErrorInfo::new(
                error_kind::CONTROL_BUSY,
                format!("control lease is held by {holder} for another {remaining} ms"),
            ));
        }

        let lease_id = generate_lease_id()?;
        let ttl = lease_ttl(request.ttl_ms, default_lease_ttl());
        let active = ActiveControlLease {
            lease_id,
            owner: request.owner.clone(),
            task_id: request.task_id.clone(),
            ttl,
            expires_at: now + ttl,
        };
        let response = active.response(now);
        self.lease = Some(active);

        Ok(response)
    }

    pub(super) fn renew(
        &mut self,
        request: &ControlLeaseRequest,
    ) -> Result<ControlLeaseResponse, ErrorInfo> {
        let now = Instant::now();
        self.clear_if_expired(now);

        let requested = lease_id_from(request)?;
        let Some(active) = self.lease.as_mut() else {
            return Err(lease_required("no active control lease to renew"));
        };

        if active.lease_id != requested {
            return Err(lease_required(
                "lease_id does not match the active control lease",
            ));
        }

        let ttl = lease_ttl(request.ttl_ms, active.ttl);
        active.ttl = ttl;
        active.expires_at = now + ttl;

        if request.owner.is_some() {
            active.owner = request.owner.clone();
        }

        if request.task_id.is_some() {
            active.task_id = request.task_id.clone();
        }

        Ok(active.response(now))
    }

    pub(super) fn release(
        &mut self,
        request: &ControlLeaseRequest,
    ) -> Result<ControlLeaseResponse, ErrorInfo> {
        let now = Instant::now();
        let requested = lease_id_from(request)?;

        match self.lease.as_ref() {
            Some(active) if active.lease_id == requested => {
                self.lease = None;
            }
            Some(active) if active.expires_at <= now => {
                self.lease = None;
                return Err(lease_required("no active control lease to release"));
            }
            _ => {
                return Err(lease_required(
                    "lease_id does not match the active control lease",
                ));
            }
        }

        Ok(ControlLeaseResponse::default())
    }

    pub(super) fn status(&mut self) -> ControlLeaseResponse {
        let now = Instant::now();
        self.clear_if_expired(now);

        self.lease
            .as_ref()
            .map(|active| active.response(now))
            .unwrap_or_default()
    }

    pub(super) fn validate(&mut self, lease_id: Option<&str>) -> Result<(), ErrorInfo> {
        let now = Instant::now();
        self.clear_if_expired(now);

        let Some(requested) = lease_id.map(str::trim).filter(|id| !id.is_empty()) else {
            return Err(lease_required(
                "screen_action requires a lease_id from /api/app/control/lease",
            ));
        };

        match self.lease.as_ref() {
            Some(active) if active.lease_id == requested => Ok(()),
            _ => Err(lease_required(
                "control lease is missing, expired, or held by another caller",
            )),
        }
    }

    fn clear_if_expired(&mut self, now: Instant) {
        if let Some(active) = &self.lease {
            if active.expires_at <= now {
                self.lease = None;
            }
        }
    }
}

impl ActiveControlLease {
    fn remaining_ms(&self, now: Instant) -> u64 {
        self.expires_at
            .saturating_duration_since(now)
            .as_millis()
            .min(u128::from(u64::MAX)) as u64
    }

    fn response(&self, now: Instant) -> ControlLeaseResponse {
        ControlLeaseResponse {
            active: true,
            lease_id: Some(self.lease_id.clone()),
            owner: self.owner.clone(),
            task_id: self.task_id.clone(),
            expires_in_ms: Some(self.remaining_ms(now)),
        }
    }
}
