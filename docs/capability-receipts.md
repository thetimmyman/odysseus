# Capability registry: receipts, freshness, persistence

The capability registry owns **capability evidence**. The routing layer consumes it; the evidence layer refers to it. This
document is the contract for the three pieces that make that real: the
`TargetCapabilityReceipt`, the freshness rules, and the store.

## 1. One canonical receipt

`src/local_targets.py::TargetCapabilityReceipt` (schema version 1), sealed by
`make_target_capability_receipt` over its own `core()` with the evidence layer's canonicalization.

Identity is **two-level**, and that is not cosmetic:

* `host_id` — the stable registered machine (`local-rtx4500`);
* `profile_id` — DERIVED from the material inputs, so it identifies one exact
  execution profile:
  `local-rtx4500:ollama-cuda:0.32.11:qwen3.8:27b:unknown:ctx32768:d94d964641c7`.
  A different backend, artifact digest, quantization, runtime build or context is a
  **different profile**, and it inherits nothing. The factory RECOMPUTES the id from
  the receipt's own runtime/model/context, so an edited identity cannot keep an old
  profile id.

Sub-records, each hashed and each with its own evidence meaning:

| Record | Carries |
| --- | --- |
| `RuntimeIdentity` | runtime kind/provider, endpoint type+url, repository, version, commit, image digest, backend + version |
| `ModelIdentity` | exact `model_id`, alias, family, **artifact digest**, size, quantization, auxiliary (draft/MTP/sidecar) artifacts, declared context + declared capability list |
| `ContextProfile` | configured / served / **safe_working_context** + how it was established, plus observed runtime options |
| `HostBaseline` | kernel, boot-cmdline digest, firmware, mesa, ROCm, libhsakmt, GPU, arch — empty means NOT COLLECTED, never "stable" |
| `CapabilityEvidence` | `measured` / `detected` / `declared` sets, tool semantics as OBSERVED, streaming/cancellation/error behaviour |
| `CapabilityLimits` | measured concurrency, queue depth, VRAM residency, ttft/prefill/decode/cold-load |

Three context numbers are deliberately distinct: the model **declares** 262144, the
runtime **serves** 32768, and a measurement established **32768 safe**. Routing uses
the last one, and a receipt with no measured safe context is stored UNQUALIFIED
rather than handed the declared number.

## 2. Provenance classes

`measured` (this probe observed it on this exact profile) > `detected` (the runtime
reports a fact about its own state now) > `declared` (the artifact/config advertises
it). Declared metadata never satisfies a requirement that demands proof:

* a runtime advertising `tools` with no proven call is `declared_but_unproven`;
* that node keeps `readonly_analysis` (read-only work still routes to it) and loses
  `native_tools` — and therefore the implementer/repair roles.

## 3. Freshness: three clocks, and they do not leak

| Clock | Field(s) | Meaning | Effect |
| --- | --- | --- | --- |
| liveness | `health`, `health_checked_at`, `health_ttl_s` (default 300s) | is the node answering NOW | a dispatch may not start on a non-live receipt |
| semantic qualification | `observed_at`, `ttl_s` (default 7 days) | how long the measured capability claim stands | expired ⇒ ineligible |
| material identity | `identity_digest()` over runtime/model/context/host fields | what was qualified | any drift ⇒ `material_identity_changed` |

A heartbeat refresh can NOT resurrect or extend a semantic qualification, and it
cannot carry one onto a materially different profile. A future-dated `observed_at`
is invalid (`observed_at_in_the_future`), not "very fresh".

## 4. Persistence: `src/target_capability_store.py`

Under `<data_root>/target_capabilities/` (override: `PS632_CAPABILITY_STORE`):

```
receipts.jsonl   append-only; one canonical JSON receipt per line, fsync'd
current.json     deterministic index: profile_id -> receipt_hash (+ previous)
```

* **append-only**: a superseding receipt carries `supersedes`, and history stays
  readable — nothing is rewritten;
* **deterministic**: the index records which receipt is current, so readers do not
  re-derive "newest" from a file that may have grown since;
* **hash-verified**: every line's `receipt_hash` must cover its own content;
* **fails closed**: an unparseable line, a tampered receipt, or an index entry whose
  receipt is missing makes `entries()`/`current()` raise. Routing converts that into
  a recorded skip (`capability store unusable: …`) — a refusal, never a silent "no
  capability, route anyway";
* `mark_invalidated(profile_id, reason)` appends typed invalidation evidence instead
  of deleting anything.

This is not a second evidence ledger: the evidence layer owns execution evidence and only REFERS
to a receipt hash.

## 5. Local target registry file and deployed path

`src.local_targets.registered_targets()` resolves local inference target
specifications in strict order rather than hardcoding estate host tables in
source:

1. **Explicit override (`PS632_PROFILE_REGISTRY`)** — when set to a non-empty
   path, reads that JSON list of `LocalTargetSpec` objects (missing or malformed
   files fail closed).
2. **Deployed instance registry (`src.constants.LOCAL_TARGETS_REGISTRY_FILE`)** —
   when `PS632_PROFILE_REGISTRY` is unset and `LOCAL_TARGETS_REGISTRY_FILE`
   exists on disk, reads `$ODYSSEUS_DATA_DIR/local_targets.json`. In the
   deployed Docker Compose instance (`docker-compose.yml` mounting
   `${ODYSSEUS_DATA_DIR:-./data}:/app/data`), the container reads
   `/app/data/local_targets.json` (backed on the host by
   `/srv/odysseus/data/local_targets.json`).
3. **Minimal unqualified fallback (`DEFAULT_TARGETS`)** — when no registry file
   is present, keeps only a single minimal `local-fallback` entry with
   `qualification_ref=""` so unconfigured checkouts never inherit stale host,
   port, or model tables and never silently qualify a target.

Generate or refresh the registry file from the TMOS observed graph
(`graph-ir.json`) or from the capacity broker's `/state` via
`scripts/odysseus-local-targets` (`derive_local_target_registry` +
`write_local_target_registry`):

```sh
scripts/odysseus-local-targets \
  --graph /path/to/graph-ir.json \
  --servers /path/to/private-servers.json \
  --output /srv/odysseus/data/local_targets.json
```

or from broker `/state`:

```sh
scripts/odysseus-local-targets \
  --broker-state /path/to/broker-state.json \
  --servers /path/to/private-servers.json \
  --output /srv/odysseus/data/local_targets.json
```

Generation enforces one canonical endpoint spelling per physical server, omits
non-inference hosts (hosts listed in `ODYSSEUS_NON_INFERENCE_TARGETS`, which are also
rejected by `registered_targets()` if supplied with `inference`), and emits
`qualification_ref=""` unless an independently qualified anchor is supplied.
The routing and live-probe seams additionally enforce health and qualification,
so any registry entry whose endpoint fails health (`/health` or `/api/version`
unreachable, non-`ok` status, `engine.responds == false`, or non-`live`
persisted liveness) is never returned as selectable.

## 6. Consumption

`src.local_target_routing.persisted_routing_inputs(store)` reads only: for each
registered host it requires the inference role, a qualification reference, a current
receipt, `qualification_state() == "valid"` and `health_state() == "live"`, recording
a typed reason for every failure. Each candidate's routing-layer profile carries the **exact
`profile_id`**, the receipt's `observed_at`/`ttl_s`, and `source_receipt_hash`, so
`DispatchDecisionReceipt.capability_receipt_refs` names the **capability-layer receipt hash** —
the identity a later reader resolves back to the capability evidence.

`scripts/odysseus-capability import` persists already sealed measurement evidence;
`refresh` updates observed identity/liveness and `activate` changes active authority. Routing never measures, so a router cannot make a
capability appear by wanting it. A missing, expired or corrupt receipt is a REFUSAL
with the store's own reason recorded in the sealed refusal.

## 7. Tests

`tests/test_ps632_capability_receipt.py` — the schema, the three clocks, the store's
audit behaviour, and one test per negative control (digest mutation, runtime/profile
identity mutation, expiry, future-dated, missing receipt, corrupt receipt, measured
capability removed, declared-only vs measured requirement, a non-inference host acquiring an inference role, and a
receipt that is not the one bound into the evidence). The routing→capability seam
(`persisted_routing_inputs`) is exercised through the same file.

## Installed-profile closeout

New measured receipts use schema 2 with an explicit `qualification_disposition`:
`QUALIFIED`, `ADOPT_ROLE_SPECIFIC`, `QUALIFIED_EXPERIMENTAL`, `REJECTED`, or
`UNQUALIFIED`. Only the first two are eligible. Schema 1 receipt bytes and hashes
remain readable. Schema 2 profile IDs additionally cover full material host and
auxiliary artifact identity. A healthy host or an exactly identified artifact does
not prove reference semantics: `exact_reference_semantics` requires separate
measured evidence. Role-specific work must explicitly request `approximate_implementer` or
`approximate_analyst` plus approximate intent. Existing role requirements stay
unchanged; default requests retain reference intent, and stronger capabilities remain
required even with approximate intent. `minimum_context_tokens` is checked against
the measured safe context, including every fallback.

`active.json` records the explicitly selected profile per physical host. Appending
another profile never activates it. Missing or corrupt authority fails closed;
readers never choose the newest ledger observation. Writers serialize append and
activation with a file lock. The first profile initializes the host index; replacing
it requires compare-and-swap activation plus current material identity. Importing a
historical store requires explicit activation, rather than silently reconstructing
its authority.

`PS632_PROFILE_REGISTRY` can point at a JSON list of `LocalTargetSpec` records to
override the deployed `$ODYSSEUS_DATA_DIR/local_targets.json`
(`src.constants.LOCAL_TARGETS_REGISTRY_FILE`) with an explicit per-consumer
registry file. The canonical persisted seam checks schema 2 endpoint, host,
model, qualification reference and inference-role bindings. A host configured as non-inference cannot acquire
an inference role through either file. Unqualified entries remain unroutable.

`scripts/odysseus-capability --store DIRECTORY verify` audits evidence and indexes.
`import RECEIPT [--supersedes HASH]` requires an already sealed receipt;
`activate HOST PROFILE --expected-profile OLD --identity-digest OBSERVED` explicitly
changes the active profile. `refresh OBSERVATION` consumes a current material
identity/health snapshot. It only refreshes liveness: observation time and semantic
TTL remain unchanged. Material drift or expired qualification appends invalidation
instead of resurrecting evidence. Callers can supply `current_identity_digests` to
`persisted_routing_inputs`; a missing observation then refuses that host.

Live measurements and endpoint configuration remain external private artifacts.
A registry import is separate from deployment and from the composition layer production
composition acceptance run. Short synthetic context tests establish a bounded
working floor, never the advertised maximum or multi-session capacity. Client
stream closure alone never qualifies server-side cancellation.

## Revoking an installed profile

`odysseus-capability deactivate HOST --expected-profile PROFILE` removes only the active authority pointer under the writer lock. It retains all measured receipts and their current indexes. The expected profile must still be active, so a stale rollback cannot revoke a concurrently activated replacement. A host with evidence but no active pointer remains ineligible; reactivation requires the existing fresh qualification and matching observed material identity through `activate`. Revocation does not refresh health or qualification.

## Keeping the installed approximate workers ready

Use `odysseus-capability --store DIRECTORY status [HOST] --json` first. This
reads existing evidence without changing files or calling a model. It explains
qualification expiry separately from health expiry, shows the measured context
and roles, and gives the next action. `READY_FOR_IDENTITY_CHECK` means the stored
clocks pass; dispatch still needs current identity and the task's normal checks.

An expired qualification needs new measurements. A heartbeat cannot renew it.
For an unchanged, previously measured approximate profile with at least a 4K
safe and semantic-verified floor, obtain its normal
background capacity lease, then run:

```sh
scripts/odysseus-qualify --receipt current-receipt.json --spec installed-spec.json \
  --identity-command collector-argv.json --output-dir new-private-evidence
```

The private `collector-argv.json` is an operator-controlled JSON argv list for a
trusted collector. It must independently observe the served artifact, runtime,
options, endpoint binding and host baseline, and emit `checked_at`, `profile_id`
and `current_material_identity`. Missing or stale observations refuse the run.
The included collector is `python -m src.local_target_identity --receipt
current-receipt.json --config private-collector.json`. Put that argv in
`collector-argv.json`, using absolute paths and the intended Python interpreter.
Its private config supplies `kind` (`ollama` or `halogen-flash`), `engine_argv`,
`container`, loopback `health_url`, installed `endpoint_url`, `request_options`
and `gpu_query_argv`; optional `ssh_argv` selects the inspected host. Ollama also
requires `model`, `model_manifest` and `blob_dir`. Flash requires `checkpoint`,
`checkpoint_env_key` and `template`. The collector verifies published-port and
native-address ownership, matching endpoint responses, full artifact hashes,
served template/options, host baseline, and stable container identity. It makes
no inference calls. Artifact/image-bound catalog facts and uncollected host
libraries remain explicitly labelled. Proxies and redirects are refused.

For a liveness-only observation, opt in to the same collector's strict mode:

```sh
umask 077
python -m src.local_target_identity --receipt current-receipt.json \
  --config private-collector.json --health-observation > private-observation.json
scripts/odysseus-capability --store existing-capability-store refresh private-observation.json
```

This mode adds the canonical `health` field required by `refresh`. Its
`checked_at` is the time of the successful, matching bound-provider metadata
response, before the final artifact/container conservation checks. Slow final
checks cannot move that clock forward. Missing, unsuccessful, stale,
future-dated or inconsistent health observations, and material identity drift,
refuse without an output envelope. The receipt's liveness TTL remains
authoritative. Default identity inspection remains available to explain drift.
The collector does not write the capability store, register or activate a
profile, or perform inference. Refreshing liveness preserves semantic
observation time and TTL; an expired qualification remains expired. Select the
existing owning store and registry explicitly, and preserve other consumers'
active profiles before considering any separate adoption operation.

Collection brackets two sequential context/tool trials. Both trials must recall
the exact first, middle and last values, return the expected single tool call,
finish completely, and report at least 4096 prompt tokens. The returned tool is
examined as data; no file write is executed. Failed trials or material drift
issue no receipt. Each attempt uses a new private evidence directory.

This operation produces evidence only. It retains the registered
`qualification_ref` as the profile's original qualification anchor; the fresh
report hash is recorded in `context.safe_context_source` and receipt notes.
The registration therefore stays bound while each renewal remains traceable.
It preserves the execution profile, limits qualification to approximate 4096
tokens and one tested tool call, and makes no reference, 32K, maximum-context,
streaming, cancellation or parallel-tool claim.
An existing larger-context approximate receipt can use this operation, but its
replacement qualifies only 4096 tokens. The previous larger-context observation
remains historical and expired; its time and receipt bytes are never refreshed.

Review the measured bundle and collect identity again immediately before apply:

```sh
scripts/odysseus-capability --store DIRECTORY renew new-private-evidence/receipt.json \
  fresh-observation.json --expected-profile ACTIVE_PROFILE --expected-receipt CURRENT_HASH
```

Renewal compares the active profile and current receipt under the existing
writer lock. A stale expectation, different material identity or enlarged scope
is refused. Success appends evidence and advances its current index; it preserves
the active pointer and all previous receipts. A changed model/runtime/profile
requires separate qualification and explicit registration/activation. Generic
hosts remain unqualified, and a verifier-only host remains a deterministic verifier.

After renewal, a small read-only task should use the canonical persisted routing
and invocation guard, pin the selected local profile, grant no tools or writes,
and seal its actual result and dispatch evidence. Local targets retain the native
subscription-capacity exemption; the runtime's background lease still applies.
Successful synthetic qualification alone is not evidence that a real task ran.

## Measuring only a changed kernel/boot identity

`odysseus-qualify --changed-host` is a separate, explicit measurement mode for
an existing approximate role whose **only** material changes are kernel and/or
boot-command-line digest. The same receipt/spec/collector/output arguments are
required. The default renewal command still refuses changed material.

The collector observes against the previous receipt's unchanged runtime/artifact
catalog. Ollama `seed` and `top_p`, when supplied in the actual request config,
are preserved in that identity; changing or omitting them is drift. A different
runtime, model, endpoint, GPU, request option or unknown material field refuses
before measurement. Fresh pre/post observations must agree on the exact new
identity and serving-process binding.

The working descriptor is UNQUALIFIED with no measured capability or safe
context. Only two successful existing trials plus the stable postcheck issue a
**new** profile receipt, limited to approximate 4096 tokens and one tool call.
Its new report hash is the qualification anchor; the old receipt is linked only
as history, never superseded or refreshed across profiles. Failure issues no
qualification. Measurement creates private evidence files only and does not
import, register, activate, route or change the existing store.

Applying a new profile is separate: independently review the measurement bundle,
qualify backup/recovery and the normal capacity lease/termination bounds, collect
fresh identity, and explicitly register the new anchor and activate through the
existing store compare-and-swap controls. Rollback may deactivate the new profile
while retaining both histories; an expired old profile cannot become a fallback.
The two-call transport retains its 120-second socket timeout and 1 MiB response
cap. These are not a hard total deadline or proof of server-side cancellation.
Synthetic/source tests do not qualify a live invocation or grant application.
