# Canonical execution foundation

Odysseus keeps these authorities separate:

| Concern | Authority |
| --- | --- |
| catalog presence | registry/discovery |
| exact capability qualification | capability layer: `TargetCapabilityReceipt` |
| capacity and entitlement | capacity layer: `ProviderCapacityReceipt` |
| routing, privacy, and policy legality | routing layer |
| execution intent and provenance | evidence layer: `ExecutionPackage` |
| dispatch decision | routing layer: `DispatchDecisionReceipt` |
| attempts, verification, and evidence | evidence layer |
| semantic acceptance | acceptance/review authority |
| landing | mechanical landing authority |

Catalog presence is not capability qualification. Capability qualification is
not capacity entitlement, policy legality, execution, verification, semantic
acceptance, or landing.

The routing layer selects only independently eligible targets. Runtime adapters execute
the already-authorized decision and have no routing or fallback authority.
Capability receipts are exact, content-addressed, freshness-bound, append-only
records with supersession and invalidation. The evidence layer binds source, package,
dispatch, attempt, verifier, and artifact identity into deterministic evidence.
# Authority boundaries

Target discovery is not target qualification. The capability layer `TargetCapabilityReceipt`
and `TargetCapabilityStore` are the only capability authority; the routing layer consumes a
non-authoritative projection of a resolved capability-layer receipt to apply policy and
select a target. The legacy selector view is translation/test data only and is
never loaded from a store or treated as qualification.

Execution profile identity answers what would run and excludes qualification
observations: configured pool/served limits and runtime options are configuration;
engine-demonstrated, semantic-verified, and measured-safe context are observations.
`runtime_options` are stable target configuration; `execution_options` such as
temperature and top-p are invocation-scoped and currently refuse until an
authorized request/decision composition seam exists.
Receipt content identity additionally binds what was measured, the qualification
reference, freshness, and probe results. A new qualification observation therefore
changes the receipt hash without changing the unchanged execution profile ID.

Store ownership is explicit: the capability layer owns target capability receipts; the capacity layer owns
provider capacity/entitlement receipts; the evidence layer owns execution/evidence receipts;
the routing layer owns routing decisions; the composition layer owns production composition within one
already-authorized invocation.
