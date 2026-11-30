# Execution and evidence contract (canonical, consolidated)

This contract consolidates the landed execution and evidence primitives. Every
statement below is sourced from code in this repository. Second-wave concepts
that are not implemented appear only where they are named explicitly as
not-yet-required, deferred, or unassigned.

The evidence layer splits the envelope along one question: **what was asked** versus **what
happened**. Everything that follows is either the INTENT half (authored before
dispatch, then hashed) or the EVIDENCE half (produced by attempts and
verification, then sealed).

## 1. ExecutionPackage — the immutable intent

Source: `src/execution_package.py` (573 lines).

> "The immutable INTENT written down before anything runs... The evidence layer splits the
> envelope along one question: what was asked versus what happened. This
> module is the first half. Everything here is authored before dispatch and
> then hashed, so afterwards the run can only be compared against it — it
> cannot quietly become it."

Two structural decisions, both from the module docstring:

- **The interface is the packet's, not a copy.** `ExecutionPackage` stores the
  same `InterfaceField` values the `WorkPacket` primitive (the dispatch loop primitive #1,
  `src/work_packet.py`) validates, and its `interface_digest` delegates to that
  primitive rather than re-deriving a second, package-local notion of "the
  interface" — the dispatch loop failure this contract descends from was exactly a
  worker and a verifier disagreeing about key names.
- **Dispatch provenance does not pretend to be routing policy.** The routing layer owns
  routing. A receipt must say `explicit_pin` and carry no `policy_ref` until
  production policy is wired; a receipt claiming `ps605_policy` with no policy
  revision is refused (`execution_package.py:225-232`).

## 2. Source identity — why a SHA is not enough

Source: `src/source_snapshot.py` (416 lines).

> "WORK-638's second hardening item is explicit: `base_sha`/`head_sha` are
> insufficient if a worktree has uncommitted or untracked inputs, and a clean
> git SHA must never be allowed to imply a clean execution tree."

A snapshot records, deterministically: the repo/base SHA/head SHA/branch/
worktree identity; the STAGED/UNSTAGED/UNTRACKED disposition as explicit path
lists; a normalized digest of the tracked diff against the recorded base; a
digest over untracked content actually part of the tree; per-path digests for
execution-dependent files; and one `snapshot_digest` over all of it.
Determinism is structural (fixed git invocation flags, sorted/NUL-split
paths), and untracked content is bounded — a path whose content exceeds the
cap is recorded in `truncated_paths` and the snapshot's `is_complete` goes
False, so an incomplete snapshot reads as ambiguity, never as clean.

## 3. AttemptReceipt — what actually happened

Source: `src/attempt_receipt.py` (538 lines).

> "Attempt 2 never overwrites attempt 1. A receipt is frozen and
> content-addressed per attempt. There is no mutable 'current attempt' to
> overwrite... evidence-layer hardening item 4 requires that every retry survive."

A pre-existing-failure claim needs a baseline, not an opinion: the evidence layer requires
an exact-base receipt with a matching normalized failure identity, and only
`classify_against_baseline` decides — returning SAME / CHANGED / NEW from
fingerprints, never from a sentence.

## 4. VerificationReceipt — a verdict is DERIVED, never asserted

Source: `src/attempt_receipt.py`.

> "`VerificationReceipt` has no `passed` field to set. The outcome comes from
> `exit_code` plus capture completeness, so a nonzero command cannot become
> PASS because the surrounding text looked reassuring, and a truncated log
> cannot become PASS either — an absence inside a truncated capture is not an
> absence."

Both directions are deliberately symmetric: truncation poisons a PASS exactly
as much as it poisons a claim of absence.

## 5. EvidenceRequirement / RequirementClaim — typed, mechanically closable

Sources: `src/evidence_contract.py` (`EvidenceRequirement`) and
`src/evidence_package.py` (`RequirementClaim`).

> "`ExecutionPackage` carries an explicit set of EvidenceRequirement IDs, and
> package validation COMPUTES whether each is SATISFIED / FAILED / BLOCKED /
> NOT_APPLICABLE from receipts. 'Evidence looks complete' is not a state this
> module can represent."

Two rules the module enforces mechanically:

- **UNRESOLVED is a real, non-terminal fifth state.** A requirement no receipt
  addresses is none of the four terminal states, and collapsing it into
  NOT_APPLICABLE would let an omission read as a waiver. The validator refuses
  to seal while any mandatory requirement is UNRESOLVED; NOT_APPLICABLE is only
  reachable through an explicit recorded waiver with a reason, never by
  absence.
- **INDEPENDENCE is compared, not trusted.** Every requirement names the
  independence class its proof must have; every receipt declares the class of
  proof it carries; closure refuses to satisfy an independent requirement with
  a WORKER_AUTHORED receipt even when that receipt says PASS.

## 6. EvidencePackage — sealed, fail-closed

Source: `src/evidence_package.py` (940 lines).

> "The last stage of the chain: a package that binds intent, dispatch
> provenance, attempts, deterministic verifications and requirement closure
> into one content-addressed envelope, plus a validator that decides VERIFIED
> or not."

Design rules the module enforces:

- **Fail closed, and say WHY.** The validator returns named reason codes,
  never a bare `False`.
- **Recompute, do not read.** `outcome`, requirement states and hashes are all
  recomputed from the raw fields; a package whose summary disagrees with its
  own receipts is rejected rather than believed.
- **No requirement, no VERIFIED.** Mandatory requirements that are UNRESOLVED,
  FAILED, or BLOCKED-when-not-allowed stop the package.
- **Trends are evidence.** Attempt numbers must be contiguous from 1 and every
  receipt hash must verify — an earlier red cannot be dropped to make a final
  green look cleaner.
- **Provenance is compared.** A PASS carried by worker-authored proof cannot
  close a requirement that demands independence, even when genuine.

### Schema-version compatibility

The validator checks the `schema_version` of each versioned record before
hash validation or recursive traversal. It accepts `EvidencePackage` v1 and v2,
`ExecutionPackage` v1 and v2, and v1 `SourceSnapshotIdentity`,
`DispatchDecisionReceipt`, `AttemptReceipt`, and `VerificationReceipt` records.
Version values must be exact non-boolean integers. Missing, malformed, or
unsupported versions return a named validation issue at the record's subject
path. This guard does not rewrite legacy records: an ExecutionPackage v1
retains its `jira_key` field and original serialized hash, while v2 uses
`ticket_key`. It does not add schema fields to unversioned evidence types, and
`authority_schema_version` remains opaque recorded content rather than an
authorization or compatibility gate.

### Consumer integration (v2)

New `run_local_worker_loop` calls require a `current_source` measurement callback.
The callback captures the actual candidate before and after verification; the
input ExecutionPackage remains immutable. `VerificationExecution.controls`
retains separate positive/negative control receipts. v2 seals an
`acceptance_context` containing canonical source snapshots, complete sealed
routing-layer routing evidence indexed by dispatch hash, and any referenced exact-base
baseline command receipts. Routing evidence preserves the full existing target
profile (runtime/backend/model/options/context identity), rather than defining
a parallel capability registry.

Only the final attempt's receipts close requirements for current acceptance.
Earlier attempts, outputs and verifier failures remain in the sealed history.
The measured `SourceSnapshotIdentity.changed_paths` covers tracked changes
against the base, including clean committed changes. Measured dirty/untracked
paths and relevant-file changes must reconcile to recorded writes and both
the packet scope and the referenced dispatch scope. Serialized command records
must satisfy the same invariants as constructed receipts.

`validate_evidence_package` accepts current source, profile, verifier digests,
policy revision and a clock. Changed bindings produce `INVALIDATED`; live
requirements use `freshness_rule: ttl_seconds:<positive integer>` and expire
to `STALE`. Command end time is the observation timestamp. Unknown TTL syntax,
future live timestamps, missing routing/source bindings, wrong command vantage,
approximate execution for an exact requirement, and detached baseline claims
fail with named reasons. Current observations never rewrite historical receipts.

`evaluate_landing_eligibility` defaults to v2 and requires current profile,
verifier and policy observations. `land_exact_candidate` calls its
`acceptance_facts` callback again immediately before repository mutation and
checks source again. Semantic acceptance and landed-tree equivalence remain
separate from VERIFIED. Historical v1 inspection retains original hashes;
replaying a legacy worker requires `allow_legacy_evidence=True`, and historical
landing requires an explicit `LandingPolicy(minimum_evidence_version=1)`.
Neither is the default for new work. Unsupported versions remain rejected.

`evidence_io.retain_evidence_bundle` stores immutable hash-addressed bundles and
blobs, pinning every receipt consumer/locator, including failed retries and
baseline logs. Publication follows artifact hash/size and secret checks. It
does not introduce lifecycle state or a second ledger. It provides no garbage
collector; reachable evidence is retained. `read_evidence_bundle` verifies
bytes after relocation. `project_evidence_summary` regenerates Markdown from
the package and current validation. `execution_outcomes` consumes either
compatible envelope, preserves first-attempt history and evaluates the v2 final
candidate separately.

New worker seals retain the canonical capability-layer capability receipts alongside
their routing projections. Validation re-derives each eligible candidate's
projection using its own target identity; recorded replay preserves the
canonical receipt index. Direct historical dispatch sealing keeps its existing
shape by default; new consumers use `include_canonical_receipts=True`.
Dispatch read/write/tool grants must narrow the sealed execution envelope.

Run the bounded synthetic real-runtime canary under an existing RTX broker
lease with `scripts/verify_execution_chain.py --worktree <new synthetic repo>
--output-directory <private evidence dir> --endpoint <reachable local Ollama>
--model <already resident model>`. It refuses missing leases and model reloads,
does not override context, observes runtime version/model digest/effective
context before and after, records a hash of the actual lease identity, preserves
the raw response, and runs a preregistered hidden oracle with positive and
negative controls. The oracle reconstructs only an allowlisted AST operation;
worker source is not freely executed. This is execution/evidence acceptance,
not a capability qualification, deployment or scheduler installation.

## 7. VERIFIED != ACCEPTED

Sources: `src/evidence_package.py` validator semantics + `src/mechanical_landing.py`
(395 lines, the landing step).

`EvidencePackage` validation decides VERIFIED, not ACCEPTED — a distinct,
downstream authority decides whether a verified package actually lands:

> "`ExecutionPackage.source` is input provenance. A writable run's accepted
> candidate is the source snapshot named by its passing VerificationReceipt(s)."

`mechanical_landing.py`'s `LandingRefusalCode` enumerates the ways a VERIFIED
package can still be correctly refused landing: `EVIDENCE_NOT_VERIFIED`,
`EVIDENCE_STALE`, `EVIDENCE_INVALID`, `SEMANTIC_ACCEPTANCE_MISSING`,
`ACCEPTANCE_SOURCE_MISMATCH`, `CANDIDATE_CHANGED`, `GOVERNANCE_NOT_GREEN`,
`WRITE_SCOPE_MISMATCH`, `UNRESOLVED_REWORK`, `LANDING_STRATEGY_NOT_ALLOWED`,
`LANDED_TREE_NOT_EQUIVALENT`, `TRACKER_RECONCILIATION_FAILED`. Being VERIFIED is
necessary and never sufficient; landing is its own authority and
semantic acceptance is a further, separate authority still, per
`docs/CANONICAL-EXECUTION-FOUNDATION.md`'s authority table.

## 8. Immutable / hash-bound evidence

The `core()` / `receipt_hash` discipline is uniform across `execution_package.py`,
`attempt_receipt.py`, and `evidence_package.py`: every receipt type exposes a
`core()` that returns exactly its hashed fields, and `receipt_hash` is
`sha256` over that core's canonical JSON (`sort_keys=True`,
`separators=(",", ":")`, `ensure_ascii=False`). `PS638_RECEIPT_CORE_FIELDS`
(`src/dispatch_routing.py`, referenced by `docs/DETERMINISTIC-ROUTING.md:65-70`)
freezes the exact field set and order `DispatchDecision`'s emitted receipt is
bound to, field-for-field, so a decision published by the routing layer hashes the same
way `DispatchDecisionReceipt` would hash it.

## 9. Routing boundary

Sources: `docs/DETERMINISTIC-ROUTING.md` (routing contract) +
`src/dispatch_boundary.py` (1157 lines, the production seam).

`dispatch_boundary.py`'s docstring is the seam map:

```
RoutingTask + candidate rows  ->  RoutingRequest        (intent, from data)
candidates + endpoint rows    ->  profiles + receipts   (the estate)
profiles/receipts + policy    ->  DispatchDecision      (selection authority)
decision + candidates         ->  execution ORDER       (what may be attempted)
resolved endpoint + decision  ->  pin check             (invocation guard)
invocation + decision         ->  AttemptBinding        (the evidence layer identity)
all of the above              ->  sealed evidence       (re-checkable proof)
```

The routing layer owns SELECTION and routing/privacy/policy legality; the evidence layer owns the
evidence envelope that a selection's receipt is bound into.

## 10. Capability boundary

Source: `docs/capability-receipts.md` (119 lines).

The capability layer owns **capability evidence**: the `TargetCapabilityReceipt` (two-level
identity — `host_id` + a materially-derived `profile_id`), the three
independent freshness clocks (liveness, semantic qualification, material
identity), and the append-only, hash-verified store. The routing layer *consumes* a
non-authoritative projection of a resolved capability-layer receipt; the evidence layer only
*refers* to a capability receipt hash (`DispatchDecisionReceipt.capability_receipt_refs`)
— this is not a second evidence ledger.

## 11. Capacity, composition and landing boundaries

Source: `docs/CANONICAL-EXECUTION-FOUNDATION.md` authority table (lines 5-15)
and store-ownership lines (44-46); `docs/PROVIDER-CAPACITY-ARCHITECTURE.md`.

> "Store ownership is explicit: the capability layer owns target capability receipts; the capacity layer
> owns provider capacity/entitlement receipts; the evidence layer owns execution/evidence
> receipts; the routing layer owns routing decisions; the composition layer owns production composition
> within one already-authorized invocation."

## 12. Adjacent primitive — WorkPacket (cite, do not absorb)

Source: `src/work_packet.py` (388 lines, the dispatch loop primitive #1).

> "A WorkPacket is the atomic unit of dispatchable work. It is immutable
> (frozen) and carries everything a worker needs to execute and verify a
> task."

`ExecutionPackage`'s interface digest delegates to this primitive (§1, above).
This document notes the boundary and does not restate the dispatch loop's own contract.
