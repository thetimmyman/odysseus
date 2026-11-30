"""Finite source-only orchestration, owner checks and minimized inspection.

There is no default live backend. Internal injection supports isolated source
tests only and does not qualify a production engine, filesystem, transport,
process boundary, capability observation, provider or restored audit state.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

from fastapi import HTTPException

from src.auth_helpers import require_admin_cookie
from src.automation_usefulness import (
    AutomationControlNotFoundError,
    AutomationControlUnauthorizedError,
    AutomationControlUnavailableError,
    attach_automation_usefulness,
    delegate_automation_control,
    fit_response_with_automation_usefulness,
    load_automation_usefulness_entries,
    validate_automation_control_request,
)
from src.canonical_inspector_admission import (
    InspectorUnavailable, Principal, Publication, UnknownInspection,
)
from src.constants import CANONICAL_TICKET_KEY_RE
from src.constants import (
    CANONICAL_INSPECTOR_ARTIFACTS, CANONICAL_INSPECTOR_BLOB_BYTES,
    CANONICAL_INSPECTOR_BUNDLE_BYTES, CANONICAL_INSPECTOR_READ_SECONDS,
    CANONICAL_INSPECTOR_RESPONSE_BYTES, CANONICAL_INSPECTOR_TOTAL_BLOB_BYTES,
    CANONICAL_PILOT_DISCLOSURE_GENERATION, CANONICAL_PILOT_ID,
    CANONICAL_TMOS_DISCLOSURE_GENERATION, CANONICAL_TMOS_PACKET_IDS,
    EVIDENCE_BLOB_DIRNAME,
)
from src.evidence_io import read_retained_evidence_bundle
from src.dispatch_routing import KNOWN_REFUSALS


READ_LIMITS = dict(max_bundle_bytes=CANONICAL_INSPECTOR_BUNDLE_BYTES,
                   max_blob_bytes=CANONICAL_INSPECTOR_BLOB_BYTES,
                   max_total_blob_bytes=CANONICAL_INSPECTOR_TOTAL_BLOB_BYTES,
                   max_artifacts=CANONICAL_INSPECTOR_ARTIFACTS,
                   max_read_seconds=CANONICAL_INSPECTOR_READ_SECONDS)


def _package_in_disclosure_scope(package, generation):
    """A stored generation label cannot widen its packet/project namespace."""
    if type(package) is not dict:
        return False
    if generation == CANONICAL_PILOT_DISCLOSURE_GENERATION:
        return package.get("packet_id") == CANONICAL_PILOT_ID
    if generation == CANONICAL_TMOS_DISCLOSURE_GENERATION:
        return (package.get("packet_id") in CANONICAL_TMOS_PACKET_IDS
                and type(package.get("ticket_key")) is str
                and CANONICAL_TICKET_KEY_RE.fullmatch(package["ticket_key"]) is not None)
    return False


def same_work_intent(original, alternate):
    """An alternate changes execution custody, never the admitted task."""
    mutable = {"package_id", "package_hash", "run_id", "source"}
    source_vantage = {"repo_root", "worktree", "branch", "detached", "snapshot_digest"}
    try:
        return (set(original) == set(alternate)
                and all(original[key] == alternate[key] for key in set(original) - mutable)
                and {key: value for key, value in original["source"].items() if key not in source_vantage}
                    == {key: value for key, value in alternate["source"].items() if key not in source_vantage})
    except (KeyError, TypeError):
        return False


def request_principal(request):
    """Use the existing real cookie gate, then a locked fresh exact snapshot."""
    key = require_admin_cookie(request)
    manager = getattr(request.app.state, "auth_manager", None)
    snapshotter = getattr(manager, "snapshot_admin_account_epoch", None)
    snapshot = snapshotter(key) if snapshotter else None
    if snapshot is None:
        raise HTTPException(403, "Admin cookie session required")
    try:
        return Principal(*snapshot)
    except InspectorUnavailable:
        raise HTTPException(403, "Admin cookie session required") from None


def _reauthorize(owner, callback):
    try:
        if callback() != owner:
            raise UnknownInspection("inspection unavailable")
    except (HTTPException, InspectorUnavailable):
        raise UnknownInspection("inspection unavailable") from None


def _deadline(until):
    if time.monotonic() >= until:
        raise InspectorUnavailable("inspector unavailable")


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _directory(path, *, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                 dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise InspectorUnavailable("inspector unavailable")
        yield fd
    finally:
        os.close(fd)


def _sync_file(parent, name, digest, limit, until, *, expected=None):
    _deadline(until)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                or before.st_size > limit or before.st_size < 0
                or (expected is not None and before.st_size != len(expected))):
            raise InspectorUnavailable("inspector unavailable")
        hashed, total = hashlib.sha256(), 0
        while True:
            _deadline(until)
            block = os.read(fd, min(65536, limit - total + 1))
            if not block:
                break
            if len(block) > limit - total:
                raise InspectorUnavailable("inspector unavailable")
            if expected is not None and block != expected[total:total + len(block)]:
                raise InspectorUnavailable("inspector unavailable")
            total += len(block)
            hashed.update(block)
        if (hashed.hexdigest() != digest or total != before.st_size
                or _identity(before) != _identity(os.fstat(fd))):
            raise InspectorUnavailable("inspector unavailable")
        # Existing equal-content files receive a FRESH acknowledgement too.
        os.fsync(fd)
        if _identity(before) != _identity(os.fstat(fd)):
            raise InspectorUnavailable("inspector unavailable")
        _deadline(until)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class RetentionAcknowledgement:
    bundle_hash: str
    evidence_hash: str
    payload: dict
    artifacts: dict


def acknowledge_retention(directory, bundle_hash, *, parent_directories):
    """Revalidate and sync ALL exact objects and a finite trusted parent chain.

    This creates nothing and never walks ancestors. The owner supplies an
    existing private root and the explicit adjacent private parent entries
    whose durability must be acknowledged. Actual filesystem crash guarantees
    remain unqualified. The deadline is cooperative, as for the retained reader.
    """
    until = time.monotonic() + CANONICAL_INSPECTOR_READ_SECONDS
    try:
        root = Path(directory)
        parents = tuple(Path(parent) for parent in parent_directories)
        if not 0 < len(parents) <= 4:
            raise InspectorUnavailable("inspector unavailable")
        current = root
        for parent in parents:
            if parent != current.parent or parent == parent.parent:
                raise InspectorUnavailable("inspector unavailable")
            current = parent
        payload, artifacts = read_retained_evidence_bundle(root, bundle_hash, **READ_LIMITS)
        unique = {hashlib.sha256(content).hexdigest(): content for content in artifacts.values()}
        with _directory(root) as root_fd:
            with _directory(EVIDENCE_BLOB_DIRNAME, parent=root_fd) as blobs_fd:
                for digest, content in unique.items():
                    _sync_file(blobs_fd, digest, digest, CANONICAL_INSPECTOR_BLOB_BYTES,
                               until, expected=content)
                os.fsync(blobs_fd)
            _sync_file(root_fd, bundle_hash + ".json", bundle_hash,
                       CANONICAL_INSPECTOR_BUNDLE_BYTES, until)
            os.fsync(root_fd)
        for parent in parents:
            with _directory(parent) as parent_fd:
                _deadline(until)
                os.fsync(parent_fd)
        _deadline(until)
        return RetentionAcknowledgement(bundle_hash, payload["evidence_package_hash"], payload, artifacts)
    except (OSError, ValueError, TypeError, KeyError):
        raise InspectorUnavailable("inspector unavailable") from None


def _minimized_projection(projection, publication):
    """Explicit nested allowlist; no raw projector/context/validation passthrough."""
    if (type(projection) is not dict
            or projection.get("schema") != "routing-inspection-projection-v1"
            or projection.get("authoritative") is not False):
        raise UnknownInspection("inspection unavailable")
    retained = projection.get("retained_evidence", {})
    if (retained.get("evidence_package_hash") != publication.evidence_hash
            or retained.get("attempt_receipt_hash") != publication.attempt_hash
            or projection.get("dispatch", {}).get("receipt_hash") != publication.dispatch_hash
            or projection.get("execution_package", {}).get("package_hash") != publication.package_hash):
        raise UnknownInspection("inspection unavailable")
    state = retained.get("validation", {}).get("state", "UNKNOWN")
    if state not in {"UNKNOWN", "UNVERIFIED", "VERIFIED", "FAILED"}:
        state = "UNKNOWN"
    candidates = projection.get("dispatch", {}).get("candidates_considered", "UNKNOWN")
    safe_candidates = []
    if candidates != "UNKNOWN":
        if type(candidates) is not list or len(candidates) > CANONICAL_INSPECTOR_ARTIFACTS:
            raise UnknownInspection("inspection unavailable")
        for row in candidates:
            if (type(row) is not dict or type(row.get("target_id")) is not str
                    or type(row.get("profile_id")) is not str
                    or len(row["target_id"].encode()) > 1024 or len(row["profile_id"].encode()) > 1024):
                raise UnknownInspection("inspection unavailable")
            safe_candidates.append({
                "target_id": row["target_id"],
                "profile_id": row["profile_id"],
                "eligible": row.get("eligible") if type(row.get("eligible")) is bool else None,
                "selected": row.get("selected") if type(row.get("selected")) is bool else None,
                "rule": row.get("rule") if row.get("rule") in KNOWN_REFUSALS | {"eligible"} else "UNKNOWN",
            })
    def observation_status(key):
        value = projection.get(key, {}).get("status")
        return value if value in {"OBSERVED", "UNKNOWN"} else "UNKNOWN"

    def fields(row, keys):
        return {key: row[key] for key in keys if key in row} if type(row) is dict else {}

    # This owner-authorized disclosure includes recorded reasons and the exact
    # execution envelope, but never raw account/provenance, prompts or artifacts.
    decision = fields(projection.get("dispatch"), (
        "reason", "policy_ref", "decided_by", "decided_at", "fallback"))
    decision["selected"] = fields(projection.get("dispatch", {}).get("selected"), (
        "target_id", "host", "provider", "model", "runtime_kind", "runtime_version", "model_digest", "backend"))
    for row in safe_candidates:
        if row["selected"] is True:
            decision["selected"]["profile_id"] = row["profile_id"]
    decision["envelope"] = fields(projection.get("dispatch", {}).get("envelope"), (
        "tools", "read_scope", "write_scope", "network_policy"))
    authority = projection.get("dispatch", {}).get("authority")
    if type(authority) is dict and authority.get("action") == "prefer_eligible_target":
        decision["operator_action"] = fields(authority, (
            "action", "acting_principal", "operator_request_receipt_hash",
            "original_dispatch_receipt_hash", "original_attempt_receipt_hash"))
    capabilities = {"status": observation_status("capabilities"), "supplements": []}
    for row in projection.get("capabilities", {}).get("supplements", []):
        capabilities["supplements"].append(fields(row, (
            "receipt_hash", "profile_id", "identity_digest", "observed_at", "ttl_s", "qualification_state",
            "health", "health_checked_at", "health_ttl_s", "health_state")))
    capacity = {"status": observation_status("capacity"), "billing_authority": False, "supplements": []}
    for row in projection.get("capacity", {}).get("supplements", []):
        safe = fields(row, ("receipt_hash", "provider", "pool_id", "entitlement", "state",
                            "observed_at", "ttl_seconds", "facts_current", "concurrency_remaining"))
        safe["quotas"] = [fields(q, ("name", "unit", "limit", "remaining", "reset_at"))
                          for q in row.get("quotas", [])]
        safe["price"] = fields(row.get("price"), ("cost_class", "published_list_rate",
                              "estimated_marginal_cost", "actual_billed_cost", "unit", "pricing_version")) or None
        capacity["supplements"].append(safe)

    outcomes_data = projection.get("outcomes")
    outcomes = {"status": "UNKNOWN", "sample_size": None}
    if type(outcomes_data) is dict:
        status = outcomes_data.get("status")
        if status in {"OBSERVED", "UNKNOWN"}:
            outcomes["status"] = status
        scorecard = outcomes_data.get("scorecard")
        if type(scorecard) is dict and scorecard.get("schema") == "execution-outcome-scorecard-v1":
            safe_scorecard = dict(scorecard)
            if "automation_usefulness" in safe_scorecard:
                raw_usefulness = safe_scorecard.pop("automation_usefulness")
                raw_total_n = safe_scorecard.pop("automation_usefulness_total_n", None)
                if isinstance(raw_usefulness, list):
                    sanitized_card = attach_automation_usefulness(safe_scorecard, raw_usefulness)
                    if (
                        "automation_usefulness" in sanitized_card
                        and type(raw_total_n) is int
                        and raw_total_n > sanitized_card.get("automation_usefulness_total_n", 0)
                    ):
                        sanitized_card["automation_usefulness_total_n"] = raw_total_n
                    safe_scorecard = sanitized_card
            outcomes["scorecard"] = safe_scorecard
            source_hashes = safe_scorecard.get("source_record_hashes")
            if type(source_hashes) is list:
                outcomes["sample_size"] = len(source_hashes)
        elif type(outcomes_data.get("associated_source_hashes")) is list:
            outcomes["sample_size"] = len(outcomes_data["associated_source_hashes"])

    result = {"authoritative": False,
              "attempt_receipt_hash": publication.attempt_hash,
              "dispatch_receipt_hash": publication.dispatch_hash,
              "execution_package_hash": publication.package_hash,
              "evidence_package_hash": publication.evidence_hash,
              "verification_state": state,
              "inspection_time": projection.get("inspection_time"),
              "routing": {"decision": decision, "capabilities": capabilities, "capacity": capacity,
                          "outcomes": outcomes,
                          "capability_state": observation_status("capabilities"),
                          "capacity_state": observation_status("capacity"),
                          "candidates": safe_candidates if candidates != "UNKNOWN" else "UNKNOWN"},
              "semantic_acceptance": "UNKNOWN"}
    fit_response_with_automation_usefulness(result, max_bytes=CANONICAL_INSPECTOR_RESPONSE_BYTES)
    raw = json.dumps(result, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > CANONICAL_INSPECTOR_RESPONSE_BYTES:
        raise UnknownInspection("inspection unavailable")
    return result


class InspectorService:
    """Owned canonical reads and controls, composed by the app lifespan."""

    def __init__(self, store, *, retained_root, projector, pilot_adapter=None,
                 retention_parents=(), restored_disclosure_generation=CANONICAL_PILOT_DISCLOSURE_GENERATION,
                 work_owner=None, outcomes_reader=None, outcome_scoring_version="canonical-inspector-v1",
                 automation_usefulness_source=None, automation_control_authority=None):
        self._store = store
        self._root = retained_root
        self._project = projector
        self._adapter = pilot_adapter
        self._parents = retention_parents
        self._generation = restored_disclosure_generation
        self._read = read_retained_evidence_bundle
        self._work_owner = work_owner
        self._outcomes_reader = outcomes_reader
        self._outcome_scoring_version = outcome_scoring_version
        self._automation_usefulness_source = automation_usefulness_source
        self._automation_control_authority = automation_control_authority

    @property
    def automation_usefulness_source(self):
        return self._automation_usefulness_source

    @property
    def automation_control_authority(self):
        return self._automation_control_authority

    def _attach_configured_automation_usefulness(self, projected):
        """Safely attach bounded automation_usefulness onto projected outcomes without crashing."""
        if self._automation_usefulness_source is None or type(projected) is not dict:
            return projected
        try:
            outcomes_data = projected.get("outcomes")
            existing_scorecard = (
                outcomes_data.get("scorecard")
                if isinstance(outcomes_data, dict) and isinstance(outcomes_data.get("scorecard"), dict)
                else None
            )
            loaded = load_automation_usefulness_entries(
                self._automation_usefulness_source,
                base_scorecard=existing_scorecard,
            )
            if loaded is None:
                return projected
            target_scorecard = existing_scorecard
            if target_scorecard is None:
                if not loaded:
                    return projected
                from src.outcome_scorecard import aggregate_outcomes
                target_scorecard = aggregate_outcomes(
                    [], scoring_version=self._outcome_scoring_version or "canonical-inspector-v1"
                )
            enriched_scorecard = attach_automation_usefulness(target_scorecard, loaded)
            updated = dict(projected)
            updated_outcomes = dict(outcomes_data) if isinstance(outcomes_data, dict) else {"status": "UNKNOWN"}
            updated_outcomes["scorecard"] = enriched_scorecard
            updated["outcomes"] = updated_outcomes
            return updated
        except Exception:
            return projected

    def inspect(self, owner, handle, reauthorize):
        try:
            _reauthorize(owner, reauthorize)
            if self._generation not in (CANONICAL_PILOT_DISCLOSURE_GENERATION,
                                         CANONICAL_TMOS_DISCLOSURE_GENERATION):
                raise UnknownInspection("inspection unavailable")
            publication = self._store.resolve(owner, handle, self._generation)
            payload, artifacts = self._read(self._root, publication.bundle_hash, **READ_LIMITS)
            package = payload.get("execution_package", {})
            attempts = [item for item in payload.get("attempt_receipts", ())
                        if item.get("receipt_hash") == publication.attempt_hash]
            if (payload.get("evidence_package_hash") != publication.evidence_hash
                    or package.get("package_hash") != publication.package_hash
                    or package.get("run_id") != publication.run_id
                    or package.get("packet_id") != publication.packet_id
                    or not _package_in_disclosure_scope(package, self._generation)
                    or len(attempts) != 1
                    or attempts[0].get("dispatch_receipt_hash") != publication.dispatch_hash):
                raise UnknownInspection("inspection unavailable")
            project_kwargs = {
                "artifacts": artifacts,
                "attempt_receipt_hash": publication.attempt_hash,
                "now": datetime.now(timezone.utc),
            }
            if self._outcomes_reader is not None:
                try:
                    found_outcomes = self._outcomes_reader(package, attempts[0]) or ()
                    if found_outcomes:
                        project_kwargs["outcomes"] = tuple(found_outcomes)
                        project_kwargs["scoring_version"] = self._outcome_scoring_version
                except Exception:
                    pass
            try:
                projected = self._project(payload, **project_kwargs)
            except TypeError:
                project_kwargs.pop("outcomes", None)
                project_kwargs.pop("scoring_version", None)
                projected = self._project(payload, **project_kwargs)
            projected = self._attach_configured_automation_usefulness(projected)
            result = _minimized_projection(projected, publication)
            if self._generation == CANONICAL_TMOS_DISCLOSURE_GENERATION:
                result["mission_key"] = package["ticket_key"]
            # New session/transaction inside resolve: never a stale ORM map or
            # the original long-lived SQLite snapshot after a slow file read.
            if self._store.resolve(owner, handle, self._generation) != publication:
                raise UnknownInspection("inspection unavailable")
            result["interventions"] = self._store.interventions(owner, handle, self._generation)
            fit_response_with_automation_usefulness(result, max_bytes=CANONICAL_INSPECTOR_RESPONSE_BYTES)
            if len(json.dumps(result, allow_nan=False).encode()) > CANONICAL_INSPECTOR_RESPONSE_BYTES:
                raise UnknownInspection("inspection unavailable")
            _reauthorize(owner, reauthorize)
            return result
        except (ValueError, OSError, TypeError, KeyError):
            raise UnknownInspection("inspection unavailable") from None

    def request_escalation(self, owner, handle, dispatch_hash, reason, key, reauthorize):
        # Re-read exact authorized evidence before accepting a source-bound request.
        current = self.inspect(owner, handle, reauthorize)
        if current["dispatch_receipt_hash"] != dispatch_hash:
            raise UnknownInspection("inspection unavailable")
        _reauthorize(owner, reauthorize)
        receipt = self._store.request_escalation(owner, handle, self._generation,
                                                dispatch_hash, reason, key)
        _reauthorize(owner, reauthorize)
        return {"status": "REQUESTED", "receipt": receipt}

    async def submit_alternate(self, owner, handle, dispatch_hash, profile_id, reason, key, reauthorize):
        result = self.request_alternate(owner, handle, dispatch_hash, profile_id, reason, key, reauthorize)
        if self._work_owner is not None:
            package = self.owned_execution_package(owner, handle, reauthorize)
            self._work_owner.submit_alternate(self, owner, handle, result["receipt"], package, reauthorize)
        return result

    def owned_execution_package(self, owner, handle, reauthorize):
        """Trusted owner composition only; no full-package disclosure route."""
        current = self.inspect(owner, handle, reauthorize)
        publication = self._store.resolve(owner, handle, self._generation)
        payload, _artifacts = self._read(self._root, publication.bundle_hash, **READ_LIMITS)
        package = payload["execution_package"]
        from src.execution_package import package_hash_is_valid
        if (payload["evidence_package_hash"] != current["evidence_package_hash"]
                or not package_hash_is_valid(package)
                or package["package_hash"] != current["execution_package_hash"]
                or self._store.resolve(owner, handle, self._generation) != publication):
            raise UnknownInspection("inspection unavailable")
        _reauthorize(owner, reauthorize)
        return package

    def request_alternate(self, owner, handle, dispatch_hash, profile_id, reason, key, reauthorize):
        """Record owned intent for another recorded eligible target.

        Recorded eligibility is descriptive. The execution owner must select
        again with current canonical evidence before invoking any provider.
        """
        current = self.inspect(owner, handle, reauthorize)
        candidates = current["routing"]["candidates"]
        selected = current["routing"]["decision"]["selected"].get("profile_id")
        if (self._generation != CANONICAL_TMOS_DISCLOSURE_GENERATION
                or current["dispatch_receipt_hash"] != dispatch_hash
                or type(profile_id) is not str or type(candidates) is not list
                or type(selected) is not str or selected == profile_id
                or not any(row["profile_id"] == profile_id and row["eligible"] is True
                           and row["selected"] is not True for row in candidates)):
            raise UnknownInspection("inspection unavailable")
        _reauthorize(owner, reauthorize)
        receipt = self._store.request_alternate(owner, handle, self._generation,
                                                dispatch_hash, profile_id, reason, key,
                                                mission_key=current["mission_key"])
        _reauthorize(owner, reauthorize)
        return {"status": "REQUESTED", "receipt": receipt}

    async def admit_tmos(self, owner, packet_id, key, reauthorize):
        if self._generation != CANONICAL_TMOS_DISCLOSURE_GENERATION or self._work_owner is None:
            raise InspectorUnavailable("inspector unavailable")
        _reauthorize(owner, reauthorize)
        claim, result = await self._work_owner.execute(owner, packet_id, key, reauthorize)
        return self.publish_tmos_work(owner, claim, result, reauthorize)

    async def admit(self, owner, pilot_id, key, reauthorize):
        from src.canonical_pilot_adapter import FixedSyntheticPilot
        if (pilot_id != CANONICAL_PILOT_ID or type(self._adapter) is not FixedSyntheticPilot
                or self._generation != CANONICAL_PILOT_DISCLOSURE_GENERATION):
            raise InspectorUnavailable("inspector unavailable")
        _reauthorize(owner, reauthorize)
        # The trusted injected source adapter must use the fixed pilot and
        # bounded collectors. No caller supplies a command/path/profile/URL.
        run_id = str(uuid.uuid4())
        prepared = await self._adapter.prepare(run_id)
        try:
            if (prepared.run_id != run_id or prepared.packet_id != CANONICAL_PILOT_ID
                    or prepared.config_digest != self._adapter.config_digest):
                raise InspectorUnavailable("inspector unavailable")
            _reauthorize(owner, reauthorize)
            claim = self._store.admit(owner, key, prepared)
            self._store.consume(claim, owner)
            _reauthorize(owner, reauthorize)
            result = await self._adapter.execute(claim)
            return self._publish_prepared(owner, claim, prepared, result, reauthorize)
        finally:
            # Replayed/failed preparation cannot accumulate process-local state.
            # A committed uncertain claim remains held in its native store.
            self._adapter.discard(prepared)

    def publish_tmos_work(self, owner, claim, result, reauthorize):
        """Publish a normal execution owner's exact started real-work result.

        This is a trusted backend interface, never an evidence-upload route.
        A claim or cleanup field does not qualify its transport. Normal setup
        supplies no live owner; native execution and restore qualification are
        still required before integration.
        """
        _reauthorize(owner, reauthorize)
        from src.canonical_pilot_adapter import PilotExecution

        if (self._generation != CANONICAL_TMOS_DISCLOSURE_GENERATION
                or type(result) is not PilotExecution):
            raise InspectorUnavailable("inspector unavailable")
        try:
            prepared = self._store.tmos_origin(claim, owner)
            return self._publish_prepared(owner, claim, prepared, result, reauthorize)
        except (OSError, ValueError, TypeError, KeyError):
            raise InspectorUnavailable("inspector unavailable") from None

    def publish_tmos_alternate(self, owner, original_handle, request_hash, claim, result, reauthorize):
        """Publish an owner's actual alternate result, never a request-only ack."""
        from src.canonical_pilot_adapter import PilotExecution

        current = self.inspect(owner, original_handle, reauthorize)
        requests = [row for row in current["interventions"] if row.get("receipt_hash") == request_hash
                    and row.get("action") == "prefer_eligible_target" and row.get("status") == "REQUESTED"]
        if (self._generation != CANONICAL_TMOS_DISCLOSURE_GENERATION or type(result) is not PilotExecution
                or len(requests) != 1):
            raise InspectorUnavailable("inspector unavailable")
        prepared = self._store.tmos_origin(claim, owner)
        if self._store.tmos_alternate_origin(claim, owner) != (original_handle, requests[0]):
            raise InspectorUnavailable("inspector unavailable")
        try:
            return self._publish_prepared(owner, claim, prepared, result, reauthorize,
                                          alternate_of=(original_handle, requests[0]))
        except (OSError, ValueError, TypeError, KeyError):
            raise InspectorUnavailable("inspector unavailable") from None

    def _publish_prepared(self, owner, claim, prepared, result, reauthorize, *, alternate_of=None):
        if result.cleanup_confirmed is not True:
            raise InspectorUnavailable("inspector unavailable")
        ack = acknowledge_retention(self._root, result.bundle_hash, parent_directories=self._parents)
        package = ack.payload.get("execution_package", {})
        if (package.get("package_hash") != prepared.package_hash
                or package.get("run_id") != prepared.run_id
                or package.get("packet_id") != prepared.packet_id):
            raise InspectorUnavailable("inspector unavailable")
        if not _package_in_disclosure_scope(package, self._generation):
            raise InspectorUnavailable("inspector unavailable")
        # The same canonical projector verifies exact inner receipt joins for
        # both adapters. It grants no ownership or lifecycle authority.
        self._project(ack.payload, artifacts=ack.artifacts, attempt_receipt_hash=result.attempt_hash,
                      now=datetime.now(timezone.utc))
        attempts = [item for item in ack.payload.get("attempt_receipts", ())
                    if item.get("receipt_hash") == result.attempt_hash]
        if len(attempts) != 1:
            raise InspectorUnavailable("inspector unavailable")
        dispatches = [row for row in ack.payload.get("dispatch_receipts", ())
                      if row.get("receipt_hash") == attempts[0]["dispatch_receipt_hash"]]
        if len(dispatches) != 1:
            raise InspectorUnavailable("inspector unavailable")
        dispatch = dispatches[0]
        authority = dispatch.get("authority") or {}
        if alternate_of is not None:
            request = alternate_of[1]
            original_package = self.owned_execution_package(owner, alternate_of[0], reauthorize)
            if not same_work_intent(original_package, package):
                raise InspectorUnavailable("inspector unavailable")
            selected = [row for row in dispatch.get("candidates_considered", ()) if row.get("selected") is True]
            if (authority.get("action") != "prefer_eligible_target"
                    or authority.get("acting_principal") != owner.auth_key
                    or authority.get("operator_request_receipt_hash") != request["receipt_hash"]
                    or authority.get("original_dispatch_receipt_hash") != request["original_dispatch_receipt_hash"]
                    or authority.get("original_attempt_receipt_hash") != request["attempt_receipt_hash"]
                    or package["packet_id"] != request["packet_id"] or package["run_id"] == request["run_id"]
                    or package["ticket_key"] != request["mission_key"]
                    or len(selected) != 1 or selected[0].get("profile_id") != request["requested_profile_id"]
                    or result.attempt_hash == request["attempt_receipt_hash"]
                    or dispatch["receipt_hash"] == request["original_dispatch_receipt_hash"]):
                raise InspectorUnavailable("inspector unavailable")
        elif authority.get("action") == "prefer_eligible_target":
            raise InspectorUnavailable("inspector unavailable")
        publication = Publication(ack.bundle_hash, ack.evidence_hash, result.attempt_hash,
                                  attempts[0]["dispatch_receipt_hash"], self._generation)
        _reauthorize(owner, reauthorize)
        handle = self._store.publish(claim, owner, publication, alternate_of=alternate_of)
        self._store.release_terminal(claim, cleanup_confirmed=True)
        _reauthorize(owner, reauthorize)
        return {"handle": handle, "status": "retained"}

    def revoke(self, owner, handle, reauthorize):
        _reauthorize(owner, reauthorize)
        self._store.revoke(owner, handle)
        _reauthorize(owner, reauthorize)
        return {"status": "revoked"}

    def apply_automation_control(self, owner, automation_id, body, reauthorize):
        """Apply a validated, owner-authorized automation lifecycle control or fail closed."""
        try:
            _reauthorize(owner, reauthorize)
        except UnknownInspection:
            raise AutomationControlUnauthorizedError("Admin cookie session required.") from None
        validated = validate_automation_control_request(automation_id, body)
        if self._automation_control_authority is None:
            raise AutomationControlUnavailableError(
                "Automation control authority is not configured; lifecycle controls fail closed."
            )
        work_item_key = "ODYSSEUS-INSPECTOR"
        if validated.handle is not None:
            try:
                publication = self._store.resolve(owner, validated.handle, self._generation)
            except (UnknownInspection, InspectorUnavailable):
                raise AutomationControlNotFoundError(
                    "Attempt handle is not available to this account."
                ) from None
            if publication.packet_id:
                work_item_key = publication.packet_id
        try:
            _reauthorize(owner, reauthorize)
        except UnknownInspection:
            raise AutomationControlUnauthorizedError("Admin cookie session required.") from None
        ack = delegate_automation_control(
            self._automation_control_authority,
            owner,
            validated,
            work_item_key=work_item_key,
        )
        try:
            _reauthorize(owner, reauthorize)
        except UnknownInspection:
            raise AutomationControlUnauthorizedError("Admin cookie session required.") from None
        return ack
