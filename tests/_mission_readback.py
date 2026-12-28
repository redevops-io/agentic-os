"""Synthetic provider read-back, independent of the caller's asserted result."""
import time
from agentic_os.mission.probes import ProbeOutcome, ProbeResult


class VerifiedProvider:
    def __init__(self, verify, result, provider_ref=""):
        self.verify, self.result, self.provider_ref = verify, result, provider_ref

    def __call__(self, *binding):
        return self.verify(*binding)

    def read_back(self, reference, tenant, capability, digest, lid):
        return ProbeResult(ProbeOutcome.CONFIRMED_EXECUTED,
                           evidence=dict(kind="provider_record", reference=reference, tenant=tenant,
                                         capability=capability, action_sha256=digest, lease_id=lid),
                           provider_ref=self.provider_ref, observed_at=time.time(), result=self.result)
