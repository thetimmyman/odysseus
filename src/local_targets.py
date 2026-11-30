"""Measured local-model target registry.

A shared model tag is not a capability record: hosts differ in runtime
version, quantization, memory path, served context and tool support, so each
target is identified and measured separately.

* The declared capability list is not authoritative in either direction (a
  node advertising no ``tools`` may make correct tool calls), so
  ``native_tools`` is set only from a proven call.
* The declared context length is not the served window; ``safe_working_context``
  stays ``None`` until measured.

Rules:

1. ``target_id`` is a stable identity recorded on every pinned run.
2. Capability is measured; declared-but-unproven tools are recorded as
   ``tools_declared_but_unproven`` and never route agent work.
3. Selection fails closed with :class:`LocalTargetUnavailable`, never
   downgrading or falling through to a hosted provider.
4. A target holding a write scope is never selected for a second one.
5. The registry is pure; the live probe sits behind :class:`OllamaInspector`.

Unreachable nodes stay in the fleet snapshot, marked unreachable, so a missing
node is visible.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from src.constants import (
    LOCAL_TARGETS_REGISTRY_FILE,
    TARGET_CAPABILITY_PROFILE_REGISTRY_ENV,
)
from src.endpoint_identity import canonical_endpoint_identity


#: Stable target IDs recorded in RunState/evidence.
TARGET_FALLBACK = "local-fallback"

#: Comma-separated target ids or host slugs that must never serve inference
#: (for example a CI/verifier-only box). Empty by default: no host is special.
NON_INFERENCE_TARGETS_ENV = "ODYSSEUS_NON_INFERENCE_TARGETS"


#: Read once at import; tests may replace the module attribute.
NON_INFERENCE_TARGETS = frozenset(
    p.strip().lower()
    for p in os.environ.get(NON_INFERENCE_TARGETS_ENV, "").split(",") if p.strip())


def non_inference_targets() -> frozenset:
    """Target ids / host slugs configured as never-inference (lower-cased)."""
    return NON_INFERENCE_TARGETS


def _is_non_inference(spec: "LocalTargetSpec") -> bool:
    barred = non_inference_targets()
    return bool(barred) and ROLE_INFERENCE in spec.roles and (
        spec.target_id.lower() in barred or spec.ssh_host.lower() in barred)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: Ollama binds loopback on current nodes, so they're reached over ssh; a
#: routable endpoint would use ``http``.
TRANSPORT_SSH = "ssh"
TRANSPORT_HTTP = "http"

#: ``unreachable``/``degraded`` differ from ``unhealthy``: couldn't ask vs didn't
#: like the answer. Conflating them hides network faults as model quality.
HEALTH_HEALTHY = "healthy"
HEALTH_DEGRADED = "degraded"
HEALTH_UNREACHABLE = "unreachable"
HEALTH_UNKNOWN = "unknown"

#: Capabilities a packet can require, checked against proven capability;
#: unknown names fail closed.
CAP_NATIVE_TOOLS = "native_tools"
CAP_READONLY_ANALYSIS = "readonly_analysis"
CAP_STREAMING = "streaming"

KNOWN_CAPABILITIES = frozenset({CAP_NATIVE_TOOLS, CAP_READONLY_ANALYSIS, CAP_STREAMING})

#: Local inference is the only class sensitive-domain policy may fall back to;
#: carried on the record rather than re-derived.
PRIVACY_LOCAL_ONLY = "local-only"
#: Network reachability class; current nodes are tailnet/loopback-only.
NETWORK_TAILNET = "tailnet-loopback"

#: Roles a profile may serve; only inference makes a target a worker.
ROLE_INFERENCE = "inference"
ROLE_VERIFIER = "deterministic_verifier"
ROLE_GOVERNANCE = "governance_ci"
ROLE_ARM64_CI = "arm64_ci"

#: Safe per-target concurrency before throughput is contended, from measurement.
DEFAULT_MAX_CONCURRENCY = 1


@dataclass(frozen=True)
class LocalTargetSpec:
    """A dispatchable target's configuration: where it is and over which
    transport. Kept apart from the measured :class:`LocalTargetCapability` so
    probes are re-runnable and measurements never become configuration."""

    target_id: str
    label: str
    ssh_host: str
    endpoint: str
    model: str
    runtime_kind: str = "ollama"
    privacy_class: str = PRIVACY_LOCAL_ONLY
    network_class: str = NETWORK_TAILNET
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    #: Roles this host may serve (registry policy enforced by the routing seam);
    #: a host isn't automatically an inference target.
    roles: Tuple[str, ...] = ()
    #: The qualification behind routability (a profile id or measured receipt);
    #: empty means not routable.
    qualification_ref: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.roles, tuple):
            object.__setattr__(self, "roles", tuple(self.roles))

    @property
    def transport(self) -> str:
        """``http`` only when directly routable; any ``ssh_host`` means tunnelled."""
        return TRANSPORT_HTTP if not self.ssh_host else TRANSPORT_SSH

    def to_dict(self) -> dict:
        return {
            "target_id": self.target_id,
            "label": self.label,
            "ssh_host": self.ssh_host,
            "transport": self.transport,
            "endpoint": self.endpoint,
            "model": self.model,
            "runtime_kind": self.runtime_kind,
            "privacy_class": self.privacy_class,
            "network_class": self.network_class,
            "max_concurrency": self.max_concurrency,
            "roles": list(self.roles),
            "qualification_ref": self.qualification_ref,
        }


#: Minimal unqualified fallback used only when no local target registry file is
#: present. Real targets are loaded from ``LOCAL_TARGETS_REGISTRY_FILE`` (or the
#: explicit ``PS632_PROFILE_REGISTRY`` override) generated from observed servers.
DEFAULT_TARGETS: Tuple[LocalTargetSpec, ...] = (
    LocalTargetSpec(
        target_id=TARGET_FALLBACK,
        label="Local Fallback (unconfigured)",
        ssh_host="",
        endpoint="http://127.0.0.1:11434",
        model="unconfigured",
        roles=(ROLE_INFERENCE,),
        qualification_ref="",
    ),
)


def _registry_file_identity(handle) -> Optional[Dict[str, int]]:
    """Metadata from the existing read descriptor; never affects registry loading."""
    try:
        info = os.fstat(handle.fileno())
        return {name: getattr(info, "st_" + name) for name in (
            "dev", "ino", "mode", "uid", "gid", "size", "mtime_ns", "ctime_ns")}
    except Exception:
        return None


def _read_registry_file(path: str, *, observing: bool) -> Tuple[Any, Optional[Dict[str, int]]]:
    with open(path, encoding="utf-8") as handle:
        before = _registry_file_identity(handle) if observing else None
        payload = json.load(handle)
        after = _registry_file_identity(handle) if observing else None
    return payload, (before if before == after else None)


def registered_targets(*, provenance_sink=None) -> Tuple[LocalTargetSpec, ...]:
    """The fleet's identity half, with optional metadata from this normal read.

    Resolution order:
    1. Explicit ``PS632_PROFILE_REGISTRY`` file (missing file raises).
    2. Deployed registry file ``LOCAL_TARGETS_REGISTRY_FILE`` when present.
    3. Builtin minimal unqualified ``DEFAULT_TARGETS`` fallback.
    """
    observing = type(provenance_sink) is dict
    if observing:
        provenance_sink.clear()
        provenance_sink.update(kind="unknown", path=None, identity=None, targets={})
    explicit_path = os.environ.get(TARGET_CAPABILITY_PROFILE_REGISTRY_ENV, "")
    active_path = ""
    origin_kind = "builtin"
    payload: Any = None
    identity: Optional[Dict[str, int]] = None
    if explicit_path:
        payload, identity = _read_registry_file(explicit_path, observing=observing)
        active_path = explicit_path
        origin_kind = "explicit_file"
    elif LOCAL_TARGETS_REGISTRY_FILE:
        try:
            payload, identity = _read_registry_file(
                LOCAL_TARGETS_REGISTRY_FILE, observing=observing
            )
            active_path = LOCAL_TARGETS_REGISTRY_FILE
            origin_kind = "file"
        except FileNotFoundError:
            active_path = ""
    if not active_path:
        if observing:
            try:
                origins = {spec.target_id: {"kind": "builtin", "path": None}
                           for spec in DEFAULT_TARGETS}
                provenance_sink.update(kind="builtin", targets=origins)
            except Exception:
                pass
        return DEFAULT_TARGETS
    if not isinstance(payload, list):
        raise ValueError("profile registry must be a list of explicit host specs")
    overrides = {}
    for row in payload:
        if not isinstance(row, Mapping):
            raise TypeError("host specification must be a mapping")
        spec = LocalTargetSpec(**row)
        if spec.target_id in overrides:
            raise ValueError("duplicate host specification")
        if _is_non_inference(spec):
            raise ValueError(f"{spec.target_id} is configured as a non-inference target")
        overrides[spec.target_id] = spec
    base = (
        tuple(spec for spec in DEFAULT_TARGETS if spec.target_id != TARGET_FALLBACK)
        if overrides
        else DEFAULT_TARGETS
    )
    origins = None
    if observing:
        try:
            origins = {spec.target_id: {"kind": "builtin", "path": None}
                       for spec in base}
            origins.update({target_id: {"kind": origin_kind, "path": active_path}
                            for target_id in overrides})
        except Exception:
            pass
    result = tuple(overrides.pop(spec.target_id, spec) for spec in base) + tuple(overrides.values())
    if observing and origins is not None:
        provenance_sink.update(kind=origin_kind, path=active_path,
                               identity=identity, targets=origins)
    return result


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def canonicalize_target_endpoint(
    endpoint: str,
    *,
    runtime_kind: str = "ollama",
    host_aliases: Optional[Mapping[str, str]] = None,
) -> str:
    """Normalize an inference server URL to a single canonical spelling."""
    raw = str(endpoint or "").strip()
    canonical_endpoint_identity(raw, runtime_kind)
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported endpoint scheme: {endpoint!r}")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError(f"endpoint must not contain credentials, query, or fragment: {endpoint!r}")
    host = (parsed.hostname or "").lower().rstrip(".")
    aliases = {
        str(k).strip().lower().rstrip("."): str(v).strip().lower().rstrip(".")
        for k, v in (host_aliases or {}).items()
        if str(k).strip() and str(v).strip()
    }
    host = aliases.get(host, host)
    netloc_host = f"[{host}]" if ":" in host else host
    netloc = f"{netloc_host}:{parsed.port}" if parsed.port is not None else netloc_host
    path = parsed.path.rstrip("/")
    if str(runtime_kind or "ollama").strip().lower() == "ollama" and path.lower() == "/v1":
        path = ""
    return f"{scheme}://{netloc}{path}"


def _endpoint_rank_key(url: str, *, runtime_kind: str) -> tuple:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    stem = host.split(".", 1)[0]
    numbered_alias = "-" in stem and stem.rsplit("-", 1)[-1].isdigit()
    prefers_v1 = str(runtime_kind or "ollama").strip().lower() != "ollama"
    has_v1 = parsed.path.rstrip("/").lower().endswith("/v1")
    path_penalty = (0 if has_v1 else 1) if prefers_v1 else (1 if has_v1 else 0)
    return (
        1 if host in _LOOPBACK_HOSTS else 0,
        1 if numbered_alias else 0,
        1 if _is_ip_literal(host) else 0,
        path_penalty,
        canonical_endpoint_identity(url, runtime_kind),
    )


def _active_graph_inference_state(observed_graph: Mapping[str, Any]) -> Tuple[set, Dict[str, set], List[dict]]:
    """Extract observed hosts, active systemd/process units per host, and any
    embedded inference server descriptors from a TMOS graph-ir payload."""
    nodes = observed_graph.get("nodes") or []
    edges = observed_graph.get("edges") or []
    node_by_id: Dict[str, Mapping[str, Any]] = {}
    declared_hosts: set = set()
    observed_hosts: set = set()
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        nid = str(node.get("node_id") or "")
        if nid:
            node_by_id[nid] = node
        if node.get("kind") == "Host" and nid.startswith("host."):
            slug = nid.removeprefix("host.")
            declared_hosts.add(slug)
            if node.get("truth_class") == "OBSERVED":
                observed_hosts.add(slug)

    runs_on: Dict[str, List[str]] = {}
    for edge in edges:
        if not isinstance(edge, Mapping):
            continue
        rel = edge.get("relation")
        src = str(edge.get("source") or "")
        tgt = str(edge.get("target") or "")
        if rel == "VERIFIED_BY" and src.startswith("host.") and edge.get("truth_class") == "OBSERVED":
            observed_hosts.add(src.removeprefix("host."))
        elif rel == "RUNS_ON" and tgt.startswith("host.") and src:
            runs_on.setdefault(tgt.removeprefix("host."), []).append(src)

    eligible_hosts = observed_hosts if observed_hosts else declared_hosts
    active_units_by_host: Dict[str, set] = {h: set() for h in eligible_hosts}
    inference_capable_hosts: set = set()
    embedded_servers: List[dict] = []

    for host_slug in eligible_hosts:
        for comp_id in runs_on.get(host_slug, ()):
            comp = node_by_id.get(comp_id)
            if not comp:
                continue
            desc = str(comp.get("description") or "").lower()
            is_dead = "inactive/" in desc or "failed" in desc or str(comp.get("lifecycle") or "").lower() in ("retired", "disabled")
            name = str(comp.get("name") or comp_id.rsplit(".", 1)[-1])
            if comp.get("truth_class") == "OBSERVED" and not is_dead:
                active_units_by_host[host_slug].add(name)
                active_units_by_host[host_slug].add(comp_id)
            apis = tuple(str(a) for a in (comp.get("exposes_api") or ()))
            exposes_inference = any(
                token in api
                for api in apis
                for token in ("/v1/chat/completions", "/api/chat", "/api/generate")
            )
            is_inference_unit = (
                not is_dead
                and comp.get("truth_class") == "OBSERVED"
                and (
                    "ollama" in name.lower()
                    or "flash" in name.lower()
                    or "inference" in name.lower()
                )
            )
            if (exposes_inference and not is_dead) or is_inference_unit or comp.get("role") == ROLE_INFERENCE:
                inference_capable_hosts.add(host_slug)
            if comp.get("endpoint") and comp.get("model") and not is_dead:
                embedded_servers.append({
                    "host": host_slug,
                    "target_id": comp.get("target_id") or f"local-{host_slug}",
                    "label": comp.get("label") or comp.get("name") or host_slug,
                    "endpoint": comp["endpoint"],
                    "model": comp["model"],
                    "runtime_kind": comp.get("runtime_kind") or "ollama",
                })

    return inference_capable_hosts & eligible_hosts, active_units_by_host, embedded_servers


def derive_local_target_registry(
    *,
    observed_graph: Optional[Mapping[str, Any]] = None,
    broker_state: Optional[Mapping[str, Any]] = None,
    server_endpoints: Optional[Sequence[Mapping[str, Any]]] = None,
    host_aliases: Optional[Mapping[str, str]] = None,
    exclude_unhealthy: bool = False,
) -> Tuple[LocalTargetSpec, ...]:
    """Derive canonical ``LocalTargetSpec`` entries from the TMOS observed graph
    and/or broker ``/state``, keeping one canonical endpoint spelling per server
    and omitting non-inference hosts."""
    if observed_graph is None and broker_state is None:
        raise ValueError("observed_graph or broker_state is required")

    if server_endpoints is not None and (
        not isinstance(server_endpoints, (list, tuple))
        or any(not isinstance(entry, Mapping) for entry in server_endpoints)
    ):
        raise ValueError("server_endpoints must be a sequence of mappings")
    if host_aliases is not None and (
        not isinstance(host_aliases, Mapping)
        or any(not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
               for k, v in host_aliases.items())
    ):
        raise ValueError("host_aliases must map nonempty strings to nonempty strings")
    candidates: List[Mapping[str, Any]] = list(server_endpoints or [])
    graph_hosts: Optional[set] = None
    active_units: Dict[str, set] = {}
    if observed_graph is not None:
        graph_hosts, active_units, embedded = _active_graph_inference_state(observed_graph)
        candidates.extend(embedded)

    active_pools: Optional[set] = None
    if broker_state is not None:
        gpu_rows = ((broker_state.get("gpus") or {}).get("gpus") or [])
        health_map = broker_state.get("health") or {}
        unavailable = broker_state.get("unavailable") or {}
        active_pools = set()
        for row in gpu_rows:
            if not isinstance(row, Mapping):
                continue
            pool = str(row.get("pool") or "").strip()
            if not pool or row.get("excluded"):
                continue
            if exclude_unhealthy:
                pool_health = health_map.get(pool) or {}
                if not pool_health.get("ok") or pool in unavailable:
                    continue
            active_pools.add(pool)
            if row.get("endpoint") and row.get("model"):
                candidates.append(row)

    barred_targets = non_inference_targets()
    grouped: Dict[str, dict] = {}
    for entry in candidates:
        if not isinstance(entry, Mapping):
            continue
        host_slug = str(entry.get("host") or entry.get("ssh_host") or "").strip().lower()
        if host_slug.startswith("host."):
            host_slug = host_slug.removeprefix("host.")
        target_id = str(entry.get("target_id") or (f"local-{host_slug}" if host_slug else "")).strip()
        if not target_id or host_slug in barred_targets or target_id.lower() in barred_targets:
            continue

        if graph_hosts is not None:
            if host_slug not in graph_hosts:
                continue
            required_unit = str(entry.get("service_unit") or "").strip()
            if required_unit and active_units.get(host_slug) and required_unit not in active_units[host_slug]:
                continue

        if active_pools is not None:
            pool = str(entry.get("pool") or "").strip()
            if not pool or pool not in active_pools:
                continue

        model = str(entry.get("model") or "").strip()
        if not model:
            continue
        runtime_kind = str(entry.get("runtime_kind") or "ollama").strip()
        raw_urls: List[str] = []
        if entry.get("endpoint"):
            raw_urls.append(str(entry["endpoint"]))
        if "endpoints" in entry and (
            not isinstance(entry["endpoints"], (list, tuple))
            or any(not isinstance(url, str) or not url.strip() for url in entry["endpoints"])
        ):
            raise ValueError("endpoints must be a sequence of nonempty strings")
        for extra_url in entry.get("endpoints") or ():
            if extra_url:
                raw_urls.append(str(extra_url))
        if not raw_urls:
            continue

        canon_urls = [
            canonicalize_target_endpoint(
                u, runtime_kind=runtime_kind, host_aliases=host_aliases
            )
            for u in raw_urls
        ]
        server_key = target_id
        metadata = (host_slug, model, runtime_kind,
                    int(entry.get("max_concurrency") or DEFAULT_MAX_CONCURRENCY),
                    str(entry.get("qualification_ref") or ""))
        bucket = grouped.setdefault(
            server_key,
            {
                "host_slug": host_slug,
                "target_id": target_id,
                "label": str(entry.get("label") or host_slug or target_id),
                "model": model,
                "runtime_kind": runtime_kind,
                "max_concurrency": int(entry.get("max_concurrency") or DEFAULT_MAX_CONCURRENCY),
                "qualification_ref": str(entry.get("qualification_ref") or ""),
                "urls": [],
                "metadata": metadata,
            },
        )
        if bucket["metadata"] != metadata:
            raise ValueError(f"conflicting observations for target {target_id}")
        bucket["label"] = min(bucket["label"], str(entry.get("label") or host_slug or target_id))
        bucket["urls"].extend(canon_urls)

    specs: List[LocalTargetSpec] = []
    endpoint_owners: Dict[tuple, str] = {}
    for server_key in sorted(grouped):
        bucket = grouped[server_key]
        urls = bucket["urls"]
        remote_urls = [u for u in urls if (urlsplit(u).hostname or "").lower() not in _LOOPBACK_HOSTS]
        if len(set(remote_urls)) > 1:
            raise ValueError(f"conflicting endpoints for target {server_key}")
        if len({(urlsplit(u).scheme, urlsplit(u).port, urlsplit(u).path) for u in urls}) > 1:
            raise ValueError(f"conflicting endpoints for target {server_key}")
        for url in urls:
            parsed = urlsplit(url)
            endpoint_key = (bucket["host_slug"] if parsed.hostname in _LOOPBACK_HOSTS else "", url)
            owner = endpoint_owners.setdefault(endpoint_key, server_key)
            if owner != server_key:
                raise ValueError(f"endpoint assigned to conflicting targets: {owner}, {server_key}")
        best_url = min(
            bucket["urls"],
            key=lambda u: _endpoint_rank_key(u, runtime_kind=bucket["runtime_kind"]),
        )
        parsed_host = (urlsplit(best_url).hostname or "").lower()
        ssh_host = bucket["host_slug"] if parsed_host in _LOOPBACK_HOSTS else ""
        specs.append(
            LocalTargetSpec(
                target_id=bucket["target_id"],
                label=bucket["label"],
                ssh_host=ssh_host,
                endpoint=best_url,
                model=bucket["model"],
                runtime_kind=bucket["runtime_kind"],
                max_concurrency=bucket["max_concurrency"],
                roles=(ROLE_INFERENCE,),
                qualification_ref=bucket["qualification_ref"],
            )
        )
    return tuple(sorted(specs, key=lambda s: s.target_id))


def write_local_target_registry(
    specs: Sequence[LocalTargetSpec],
    path: Optional[os.PathLike[str] | str] = None,
) -> Path:
    """Atomically write ``specs`` as the JSON list consumed by :func:`registered_targets`."""
    target_path = Path(path or LOCAL_TARGETS_REGISTRY_FILE)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for spec in specs:
        if _is_non_inference(spec):
            raise ValueError(f"{spec.target_id} is configured as a non-inference target")
        data = asdict(spec)
        data["roles"] = list(spec.roles)
        rows.append(data)
    serialized = json.dumps(rows, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".local-targets-", suffix=".tmp", dir=str(target_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target_path


def target_by_id(target_id: str) -> Optional[LocalTargetSpec]:
    """Lookup by stable ID. Unknown ID returns ``None`` — callers must refuse."""
    for spec in registered_targets():
        if spec.target_id == target_id:
            return spec
    return None


@dataclass
class LocalTargetCapability:
    """What this node can actually do.

    ``native_tools`` is tri-state:

      ``True``   proven by a native tool call that returned ``tool_calls``;
      ``False``  asked and refused/incapable;
      ``None``   unproven.

    Requirement checks treat ``None`` like ``False`` (fail closed), but the record
    keeps the distinction.
    """

    spec: LocalTargetSpec
    runtime_version: str = ""
    model_id: str = ""
    quantization: str = ""
    declared_context: Optional[int] = None
    #: The window actually served (from ``/api/ps``), distinct from
    #: ``declared_context``; sizing from the declared maximum overflows.
    served_context: Optional[int] = None
    #: Empirically safe working context. Set only from measurement; ``None``
    #: means "not yet established" and callers must not invent a number.
    safe_working_context: Optional[int] = None
    declared_capabilities: Tuple[str, ...] = ()
    #: The exact artifact digest, first-class so receipts never describe a tag.
    model_digest: str = ""
    model_family: str = ""
    size_bytes: int = 0
    #: Draft/MTP/sidecar artifacts whose identity changes semantics.
    auxiliary_artifacts: Tuple[str, ...] = ()
    #: Runtime/parser settings that can change agent semantics, as observed.
    runtime_options: Dict[str, Any] = field(default_factory=dict)
    native_tools: Optional[bool] = None
    thinking: Optional[bool] = None
    vision: Optional[bool] = None
    streaming: Optional[bool] = None
    health: str = HEALTH_UNKNOWN
    last_probe: str = ""
    queue_depth: int = 0
    ttft_s: Optional[float] = None
    prefill_tok_s: Optional[float] = None
    decode_tok_s: Optional[float] = None
    cold_load_s: Optional[float] = None
    size_vram_bytes: Optional[int] = None
    failure_classes: Tuple[str, ...] = ()
    #: Raw observation, so a disputed number can be re-read instead of re-run.
    evidence: dict = field(default_factory=dict)

    @property
    def target_id(self) -> str:
        return self.spec.target_id

    def proven_capabilities(self) -> Tuple[str, ...]:
        """Capabilities backed by evidence. Declaration alone is not enough."""
        caps: List[str] = []
        if self.native_tools is True:
            caps.append(CAP_NATIVE_TOOLS)
        if self.streaming is True:
            caps.append(CAP_STREAMING)
        # Read-only analysis needs no tool channel, so tool-less targets stay useful.
        if self.health == HEALTH_HEALTHY:
            caps.append(CAP_READONLY_ANALYSIS)
        return tuple(caps)

    def satisfies(self, required: Iterable[str]) -> bool:
        """True only when every requirement is proven. Unknown names are a caller
        bug and raise."""
        supplied = set(self.proven_capabilities())
        for cap in required:
            if cap not in KNOWN_CAPABILITIES:
                raise ValueError(f"unknown local-target capability: {cap!r}")
            if cap not in supplied:
                return False
        return True

    def to_dict(self) -> dict:
        return {
            **self.spec.to_dict(),
            "runtime_version": self.runtime_version,
            "model_id": self.model_id,
            "quantization": self.quantization,
            "declared_context": self.declared_context,
            "served_context": self.served_context,
            "safe_working_context": self.safe_working_context,
            "declared_capabilities": list(self.declared_capabilities),
            "model_digest": self.model_digest,
            "model_family": self.model_family,
            "size_bytes": self.size_bytes,
            "auxiliary_artifacts": list(self.auxiliary_artifacts),
            "runtime_options": dict(self.runtime_options),
            "native_tools": self.native_tools,
            "thinking": self.thinking,
            "vision": self.vision,
            "streaming": self.streaming,
            "proven_capabilities": list(self.proven_capabilities()),
            "health": self.health,
            "last_probe": self.last_probe,
            "queue_depth": self.queue_depth,
            "ttft_s": self.ttft_s,
            "prefill_tok_s": self.prefill_tok_s,
            "decode_tok_s": self.decode_tok_s,
            "cold_load_s": self.cold_load_s,
            "size_vram_bytes": self.size_vram_bytes,
            "failure_classes": list(self.failure_classes),
        }


#: Bump when the receipt shape changes in a way a reader must know about.
CAPABILITY_RECEIPT_SCHEMA_VERSION = 1

#: Provenance classes; routing may require a stronger class than declared.
PROV_MEASURED = "measured"   # this probe observed it on this exact profile
PROV_DETECTED = "detected"   # the runtime reported a fact about its own state now
PROV_DECLARED = "declared"   # the artifact/config advertises it

#: Default validity of a semantic qualification: expensive to prove, so not
#: re-earned per heartbeat, but it expires so drift can't inherit it.
DEFAULT_QUALIFICATION_TTL_S = 7 * 24 * 3600
#: Short-lived liveness. Cheap to re-check and cheap to expire.
DEFAULT_HEALTH_TTL_S = 300

#: Invalidation reasons, recorded rather than inferred.
INVALIDATED_EXPIRED = "qualification_expired"
INVALIDATED_FUTURE = "observed_at_in_the_future"
INVALIDATED_IDENTITY_DRIFT = "material_identity_changed"
INVALIDATED_UNHEALTHY = "health_not_healthy"
INVALIDATED_SUPERSEDED = "superseded_by_newer_receipt"
INVALIDATED_SAFE_CONTEXT_UNMEASURED = "safe_working_context_unmeasured"


def _canonical_bytes(payload: object) -> bytes:
    """Deterministic canonical form (same rule as receipt hashes)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str).encode("utf-8")


def _digest_of(payload: object) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


@dataclass(frozen=True)
class RuntimeIdentity:
    """The runtime that would execute the work — not the host, and not the model."""

    runtime_kind: str = "ollama"
    provider: str = "ollama"
    endpoint_type: str = TRANSPORT_SSH
    endpoint_url: str = ""
    repository: str = ""
    version: str = ""
    commit: str = ""
    image_digest: str = ""
    backend: str = ""
    backend_version: str = ""

    def to_dict(self) -> dict:
        return {"runtime_kind": self.runtime_kind, "provider": self.provider,
                "endpoint_type": self.endpoint_type, "endpoint_url": self.endpoint_url,
                "repository": self.repository, "version": self.version,
                "commit": self.commit, "image_digest": self.image_digest,
                "backend": self.backend, "backend_version": self.backend_version}


@dataclass(frozen=True)
class ModelIdentity:
    """The exact artifact. A tag is not an artifact; the digest is."""

    model_id: str = ""
    alias: str = ""
    family: str = ""
    digest: str = ""
    size_bytes: int = 0
    quantization: str = ""
    #: Draft/MTP/sidecar/speculation artifacts whose identity changes semantics.
    auxiliary_artifacts: Tuple[str, ...] = ()
    declared_context: int = 0
    declared_capabilities: Tuple[str, ...] = ()

    def is_exact(self) -> bool:
        """A profile is exactly identified only when the artifact digest is known."""
        return bool(self.digest)

    def to_dict(self) -> dict:
        return {"model_id": self.model_id, "alias": self.alias, "family": self.family,
                "digest": self.digest, "size_bytes": self.size_bytes,
                "quantization": self.quantization,
                "auxiliary_artifacts": list(self.auxiliary_artifacts),
                "declared_context": self.declared_context,
                "declared_capabilities": list(self.declared_capabilities)}


@dataclass(frozen=True)
class ContextProfile:
    """Configured, served, demonstrated, verified and safe context are distinct;
    only the measured safe working context is a capability."""

    configured_context: int = 0
    #: Effective per-request limit when it is a deterministic configuration fact.
    #: ``served_context`` is an observation and is never used for profile ID.
    configured_served_context: int = 0
    served_context: int = 0
    safe_working_context: int = 0
    safe_context_source: str = ""
    engine_demonstrated_context: int = 0
    semantic_verified_context: int = 0
    options: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        out = {"configured_context": self.configured_context,
               "configured_served_context": self.configured_served_context,
               "served_context": self.served_context,
               "safe_working_context": self.safe_working_context,
               "safe_context_source": self.safe_context_source,
               "options": dict(self.options)}
        if self.engine_demonstrated_context:
            out["engine_demonstrated_context"] = self.engine_demonstrated_context
        if self.semantic_verified_context:
            out["semantic_verified_context"] = self.semantic_verified_context
        return out


@dataclass(frozen=True)
class CapabilityEvidence:
    """Capabilities split by how they became known (declared vs measured), so a
    declaration can never satisfy a required proof."""

    measured: Tuple[str, ...] = ()
    detected: Tuple[str, ...] = ()
    declared: Tuple[str, ...] = ()
    #: Tool semantics as actually observed, never as advertised.
    tool_semantics: str = "unproven"
    tool_calls_observed: int = 0
    streaming_observed: Optional[bool] = None
    cancellation_observed: Optional[bool] = None
    error_behavior: str = ""

    def to_dict(self) -> dict:
        return {"measured": list(self.measured), "detected": list(self.detected),
                "declared": list(self.declared),
                "tool_semantics": self.tool_semantics,
                "tool_calls_observed": self.tool_calls_observed,
                "streaming_observed": self.streaming_observed,
                "cancellation_observed": self.cancellation_observed,
                "error_behavior": self.error_behavior}


@dataclass(frozen=True)
class CapabilityLimits:
    """Measured load/resource envelope. ``None`` is NOT COLLECTED, never unlimited."""

    max_concurrency: Optional[int] = None
    queue_depth: int = 0
    vram_resident_bytes: Optional[int] = None
    ttft_s: Optional[float] = None
    prefill_tok_s: Optional[float] = None
    decode_tok_s: Optional[float] = None
    cold_load_s: Optional[float] = None

    def to_dict(self) -> dict:
        return {"max_concurrency": self.max_concurrency,
                "queue_depth": self.queue_depth,
                "vram_resident_bytes": self.vram_resident_bytes,
                "ttft_s": self.ttft_s, "prefill_tok_s": self.prefill_tok_s,
                "decode_tok_s": self.decode_tok_s, "cold_load_s": self.cold_load_s}


@dataclass(frozen=True)
class HostBaseline:
    """Material host identity a host-sensitive profile depends on. Empty means
    not collected, never "stable"."""

    host_id: str = ""
    label: str = ""
    ssh_host: str = ""
    cpu_arch: str = ""
    gpu: str = ""
    kernel: str = ""
    boot_cmdline_digest: str = ""
    firmware: str = ""
    mesa: str = ""
    rocm: str = ""
    libhsakmt: str = ""

    def to_dict(self) -> dict:
        return {"host_id": self.host_id, "label": self.label,
                "ssh_host": self.ssh_host, "cpu_arch": self.cpu_arch, "gpu": self.gpu,
                "kernel": self.kernel,
                "boot_cmdline_digest": self.boot_cmdline_digest,
                "firmware": self.firmware, "mesa": self.mesa, "rocm": self.rocm,
                "libhsakmt": self.libhsakmt}


class LocalTargetUnavailable(Exception):
    """Typed refusal: no healthy target satisfies the requirement. There is no
    hosted fallback: these targets are the local-only privacy class."""

    def __init__(self, requirement: dict, reasons: Sequence[str]):
        self.requirement = dict(requirement)
        self.reasons = list(reasons)
        joined = "; ".join(self.reasons) if self.reasons else "no candidates registered"
        super().__init__(f"no local target satisfies {self.requirement}: {joined}")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OllamaInspector:
    """Default live inspector for one ollama node:
      * ``/api/version`` — runtime present and build;
      * ``/api/tags``    — model identity, quant and declared caps;
      * ``/api/ps``      — what is resident now;
      * one tool call    — the only evidence that counts for native tools.

    Timing is not measured here (cold loads can take minutes); perf numbers
    arrive from the evaluation harness via ``timings``.
    """

    #: Tool-required packets only go to targets that answered this with ``tool_calls``.
    TOOL_PROMPT = (
        "Call the add_numbers tool with a=17 and b=25. "
        "Do not answer in prose. Use the tool."
    )
    TOOL_SCHEMA = {
        "type": "function",
        "function": {
            "name": "add_numbers",
            "description": "Add two integers and return the sum.",
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                "required": ["a", "b"],
            },
        },
    }

    def __init__(self, *, timeout: int = 25, probe_tools: bool = True):
        self.timeout = timeout
        self.probe_tools = probe_tools

    @staticmethod
    def _request_url(endpoint: str, path: str) -> str:
        base = endpoint.rstrip("/")
        if base.endswith("/v1"):
            if path == "/health" or path == "/v1" or path.startswith("/v1/"):
                return f"{base[:-3]}{path}"
        return f"{base}{path}"

    def api(self, spec: LocalTargetSpec, path: str, body: Optional[dict] = None) -> dict:
        """One API call returning ``{'ok', 'http', 'body', 'err'}``. Failure is a
        value, so a dead node is still reported."""
        url = self._request_url(spec.endpoint, path)
        if spec.transport == TRANSPORT_HTTP:
            import urllib.request

            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                url, data=data,
                headers={"Content-Type": "application/json"} if data else {},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return {"ok": True, "http": str(resp.status), "err": "",
                            "body": json.loads(resp.read().decode() or "{}")}
            except Exception as exc:  # noqa: BLE001 — a probe never propagates
                return {"ok": False, "http": "", "body": {}, "err": str(exc)[:200]}

        if body is None:
            remote = f"curl -sS --max-time {self.timeout} '{url}'"
        else:
            remote = (
                f"curl -sS --max-time {self.timeout} '{url}' "
                f"-H 'Content-Type: application/json' -d @-"
            )
        try:
            proc = subprocess.run(
                ["ssh", "-o", "BatchMode=yes",
                 "-o", f"ConnectTimeout={min(self.timeout, 8)}",
                 spec.ssh_host, remote],
                input=json.dumps(body) if body is not None else None,
                capture_output=True, text=True, timeout=self.timeout + 10,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {"ok": False, "http": "", "body": {}, "err": str(exc)[:200]}
        if proc.returncode != 0:
            return {"ok": False, "http": "", "body": {},
                    "err": (proc.stderr or proc.stdout or "").strip()[:200]}
        try:
            parsed = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            return {"ok": False, "http": "", "body": {},
                    "err": f"non-JSON reply: {(proc.stdout or '')[:120]}"}
        return {"ok": True, "http": "200", "body": parsed, "err": ""}

    def _tool_question(self, spec: LocalTargetSpec, *, with_think_key: bool) -> dict:
        body = {
            "model": spec.model,
            "messages": [{"role": "user", "content": self.TOOL_PROMPT}],
            "tools": [self.TOOL_SCHEMA],
            "stream": False,
            "options": {"temperature": 0},
        }
        if with_think_key:
            body["think"] = False
        return self.api(spec, "/api/chat", body)

    def _openai_tool_question(self, spec: LocalTargetSpec) -> dict:
        body = {
            "model": spec.model,
            "messages": [{"role": "user", "content": self.TOOL_PROMPT}],
            "tools": [self.TOOL_SCHEMA],
            "temperature": 0,
            "max_tokens": 64,
        }
        return self.api(spec, "/v1/chat/completions", body)

    def _inspect_openai_compat(self, spec: LocalTargetSpec) -> dict:
        raw: dict = {"reachable": False, "failure_classes": []}
        health = self.api(spec, "/health")
        if not health["ok"]:
            raw["failure_classes"].append("runtime_unreachable")
            raw["error"] = health["err"]
            return raw
        raw["reachable"] = True
        hbody = health["body"] if isinstance(health.get("body"), dict) else {}
        status = str(hbody.get("status") or "").strip().lower()
        engine = hbody.get("engine")
        engine_dead = isinstance(engine, dict) and engine.get("responds") is False
        if status not in ("ok", "healthy", "up", "ready", "live") or engine_dead:
            raw["failure_classes"].append("health_check_failed")
            raw["error"] = str(hbody.get("error") or status or "health check failed")
            return raw
        ver_info = hbody.get("version")
        if isinstance(ver_info, dict):
            raw["version"] = str(ver_info.get("api") or ver_info.get("engine") or "")
        else:
            raw["version"] = str(ver_info or "")

        models_resp = self.api(spec, "/v1/models")
        if not models_resp["ok"]:
            raw["failure_classes"].append("inventory_failed")
            raw["error"] = models_resp["err"]
            return raw
        mbody = models_resp["body"] if isinstance(models_resp.get("body"), dict) else {}
        entries = mbody.get("data") or mbody.get("models") or []
        entry = next(
            (
                m for m in entries
                if isinstance(m, dict)
                and (
                    m.get("id") == spec.model
                    or m.get("name") == spec.model
                    or m.get("model") == spec.model
                )
            ),
            None,
        )
        if entry is None:
            raw["failure_classes"].append("model_absent")
            raw["available_models"] = [
                m.get("id") or m.get("name")
                for m in entries
                if isinstance(m, dict)
            ]
            return raw
        ctx_len = entry.get("context_length") or entry.get("max_model_len")
        details = dict(entry.get("details") or {})
        if ctx_len is not None and "context_length" not in details:
            details["context_length"] = ctx_len
        raw["model"] = {
            "name": entry.get("id") or entry.get("name") or spec.model,
            "digest": str(entry.get("digest") or ""),
            "size": int(entry.get("size") or 0),
            "details": details,
            "capabilities": list(entry.get("capabilities") or []),
        }
        in_flight = int(hbody.get("in_flight") or 0) + int(hbody.get("queued") or 0)
        raw["ps"] = {"models": [{"name": spec.model}] * max(0, in_flight)}

        if self.probe_tools:
            proof = self._openai_tool_question(spec)
            choices = (proof["body"].get("choices") or []) if proof["ok"] else []
            first_msg = (
                choices[0].get("message") or {}
                if choices and isinstance(choices[0], dict)
                else {}
            )
            raw["tool_proof"] = {
                "ok": proof["ok"],
                "tool_calls": len(first_msg.get("tool_calls") or []),
                "error": proof["err"],
            }
        return raw

    def inspect(self, spec: LocalTargetSpec) -> dict:
        """The raw observation :func:`build_capability` turns into a record."""
        if str(spec.runtime_kind or "ollama").strip().lower() != "ollama":
            return self._inspect_openai_compat(spec)
        raw: dict = {"reachable": False, "failure_classes": []}
        ver = self.api(spec, "/api/version")
        if not ver["ok"]:
            raw["failure_classes"].append("runtime_unreachable")
            raw["error"] = ver["err"]
            return raw
        raw["reachable"] = True
        raw["version"] = ver["body"].get("version") or ""

        tags = self.api(spec, "/api/tags")
        if not tags["ok"]:
            raw["failure_classes"].append("inventory_failed")
            raw["error"] = tags["err"]
            return raw
        entries = tags["body"].get("models") or []
        entry = next((m for m in entries if m.get("name") == spec.model), None)
        if entry is None:
            entry = next((m for m in entries if m.get("model") == spec.model), None)
        if entry is None:
            raw["failure_classes"].append("model_absent")
            raw["available_models"] = [m.get("name") for m in entries]
            return raw
        raw["model"] = entry

        ps = self.api(spec, "/api/ps")
        raw["ps"] = ps["body"] if ps["ok"] else {}

        if self.probe_tools:
            proof = self._tool_question(spec, with_think_key=True)
            if not proof["ok"]:
                # Retry without `think` so an older runtime isn't scored tool-less
                # for a version reason.
                proof = self._tool_question(spec, with_think_key=False)
            msg = (proof["body"].get("message") or {}) if proof["ok"] else {}
            raw["tool_proof"] = {
                "ok": proof["ok"],
                "tool_calls": len(msg.get("tool_calls") or []),
                "error": proof["err"],
            }
        return raw

def _apply_timings(rec: LocalTargetCapability, timings: dict) -> LocalTargetCapability:
    """Merge measured timing fields onto a record; missing keys never erase
    earlier measurements."""
    if not timings:
        return rec
    for name in ("ttft_s", "prefill_tok_s", "decode_tok_s", "cold_load_s"):
        value = timings.get(name)
        if value is not None:
            setattr(rec, name, value)
    return rec


def apply_timings(rec: LocalTargetCapability, timings: dict) -> LocalTargetCapability:
    """Public :func:`_apply_timings` for the evaluation harness. Timings must land
    in the records routing reads, or the fitness tie-break falls to target_id
    and can pick a far slower node."""
    return _apply_timings(rec, timings)



def build_capability(
    spec: LocalTargetSpec,
    raw: dict,
    *,
    probed_at: str = "",
) -> LocalTargetCapability:
    """Pure derivation: raw observation -> measured capability record, so numbers
    can be re-derived from stored evidence."""
    rec = LocalTargetCapability(
        spec=spec,
        last_probe=probed_at or _utc_iso(),
        health=HEALTH_UNKNOWN,
        evidence=raw,
    )
    failures: List[str] = list(raw.get("failure_classes") or [])

    if not raw.get("reachable"):
        rec.health = HEALTH_UNREACHABLE
        rec.failure_classes = tuple(dict.fromkeys(failures or ["runtime_unreachable"]))
        return rec

    rec.runtime_version = raw.get("version") or ""
    model = raw.get("model") or {}
    if not model:
        rec.health = HEALTH_DEGRADED
        rec.failure_classes = tuple(dict.fromkeys(failures or ["model_absent"]))
        return rec

    details = model.get("details") or {}
    declared = tuple(model.get("capabilities") or ())
    rec.model_id = model.get("name") or model.get("model") or spec.model
    rec.model_digest = str(model.get("digest") or "")
    rec.model_family = str(details.get("family") or "")
    rec.size_bytes = int(model.get("size") or 0)
    rec.quantization = details.get("quantization_level") or ""
    rec.declared_context = details.get("context_length")
    rec.declared_capabilities = declared
    rec.runtime_options = dict(raw.get("runtime_options") or {})
    rec.auxiliary_artifacts = tuple(raw.get("auxiliary_artifacts") or ())
    # Declared-only flags are informational; they never satisfy a requirement.
    rec.thinking = "thinking" in declared
    rec.vision = "vision" in declared

    ps = raw.get("ps") or {}
    loaded = ps.get("models") or []
    rec.queue_depth = len(loaded)
    resident = next((m for m in loaded if m.get("name") in (rec.model_id, spec.model)), None)
    if resident:
        rec.size_vram_bytes = resident.get("size_vram")
        served = resident.get("context_length")
        if isinstance(served, int) and served > 0:
            rec.served_context = served

    proof = raw.get("tool_proof")
    if proof is None:
        # Not asked: unproven, not incapable.
        rec.native_tools = None
        failures.append("tools_unproven")
    elif proof.get("ok"):
        rec.native_tools = (proof.get("tool_calls") or 0) > 0
        if not rec.native_tools:
            failures.append(
                "tools_declared_but_unproven" if "tools" in declared
                else "no_native_tools_declared"
            )
    else:
        rec.native_tools = None
        failures.append("tool_probe_failed")

    timings = raw.get("timings") or {}
    _apply_timings(rec, timings)
    # Safe working context is measured, never inferred from the declared maximum.
    rec.safe_working_context = raw.get("safe_working_context")

    rec.health = HEALTH_HEALTHY
    rec.failure_classes = tuple(dict.fromkeys(failures))
    return rec


def probe_target(
    spec: LocalTargetSpec,
    *,
    inspector: Optional[OllamaInspector] = None,
) -> LocalTargetCapability:
    """Measure one target. An unreachable node is a record, not an exception."""
    inspector = inspector or OllamaInspector()
    raw = inspector.inspect(spec)
    return build_capability(spec, raw)


def probe_fleet(
    specs: Optional[Sequence[LocalTargetSpec]] = None,
    *,
    inspector: Optional[OllamaInspector] = None,
    timings_by_target: Optional[Dict[str, dict]] = None,
) -> Tuple[LocalTargetCapability, ...]:
    """Measure every registered target, including failing ones, so "fleet down"
    never looks like "nothing to do". ``timings_by_target`` attaches measured
    throughput; without it selection falls back to an ID tie-break.
    """
    resolved_specs = registered_targets() if specs is None else specs
    inspector = inspector or OllamaInspector()
    timings = dict(timings_by_target or {})
    return tuple(
        apply_timings(probe_target(spec, inspector=inspector), timings.get(spec.target_id, {}))
        for spec in resolved_specs
    )

def _fitness_key(record: LocalTargetCapability) -> tuple:
    """Deterministic order among equally eligible targets:

    1. lower live queue depth;
    2. higher measured decode throughput (unmeasured scores 0.0);
    3. target_id ascending, so concurrent schedulers agree.
    """
    return (record.queue_depth, -(record.decode_tok_s or 0.0), record.target_id)


def select_local_target(
    required: Iterable[str] = (),
    *,
    records: Optional[Sequence[LocalTargetCapability]] = None,
    specs: Optional[Sequence[LocalTargetSpec]] = None,
    inspector: Optional[OllamaInspector] = None,
    exclude: Iterable[str] = (),
    pin: str = "",
    write_scope: str = "",
    held_write_scopes: Optional[Dict[str, str]] = None,
) -> LocalTargetCapability:
    """Choose one healthy target that provably satisfies ``required``, returning
    the full record so the run can name what actually executed.

    Refusals are typed (:class:`LocalTargetUnavailable`) with per-target reasons.
    No hosted or weaker fallback: privacy class, capability and health are hard
    boundaries.
    """
    for cap in required:
        if cap not in KNOWN_CAPABILITIES:
            raise ValueError(f"unknown local-target capability: {cap!r}")
    held = dict(held_write_scopes or {})
    resolved_specs = registered_targets() if specs is None else tuple(specs)
    pool = (
        tuple(records)
        if records is not None
        else probe_fleet(resolved_specs, inspector=inspector)
    )
    if pin:
        known_ids = {r.target_id for r in pool} | {s.target_id for s in resolved_specs}
        if pin not in known_ids and target_by_id(pin) is None:
            raise LocalTargetUnavailable({"pin": pin}, [f"unknown target_id {pin!r}"])
        pool = tuple(r for r in pool if r.target_id == pin)

    excluded = set(exclude)
    eligible: List[LocalTargetCapability] = []
    reasons: List[str] = []
    for rec in pool:
        if rec.target_id in excluded:
            reasons.append(f"{rec.target_id}: excluded by caller")
            continue
        if rec.spec.target_id == TARGET_FALLBACK and not rec.spec.qualification_ref:
            reasons.append(f"{rec.target_id}: unqualified fallback")
            continue
        if rec.health != HEALTH_HEALTHY:
            detail = ",".join(rec.failure_classes) or "no detail"
            reasons.append(f"{rec.target_id}: health={rec.health} ({detail})")
            continue
        if not rec.satisfies(required):
            missing = [c for c in required if c not in rec.proven_capabilities()]
            reasons.append(f"{rec.target_id}: missing proven capability {'/'.join(missing)}")
            continue
        if write_scope and held.get(rec.target_id) == write_scope:
            # Two writers must never share a write scope.
            reasons.append(f"{rec.target_id}: already holds write scope {write_scope!r}")
            continue
        eligible.append(rec)

    if not eligible:
        requirement = {"required": list(required), "write_scope": write_scope, "pin": pin}
        raise LocalTargetUnavailable(requirement, reasons)
    return sorted(eligible, key=_fitness_key)[0]


def fleet_snapshot(
    records: Sequence[LocalTargetCapability],
    *,
    generated_at: str = "",
) -> dict:
    """JSON-serializable snapshot of every registered target, readable without
    re-probing; unreachable nodes appear as unreachable."""
    return {
        "generated_at": generated_at or _utc_iso(),
        "fleet_size": len(records),
        "healthy": sum(1 for r in records if r.health == HEALTH_HEALTHY),
        "unreachable": sum(1 for r in records if r.health == HEALTH_UNREACHABLE),
        "tool_capable": sum(1 for r in records if r.native_tools is True),
        "targets": [r.to_dict() for r in records],
    }

def _parse_utc(value: str) -> Optional[datetime]:
    """Parse an ISO timestamp, or None when it cannot be trusted as a time."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class TargetCapabilityReceipt:
    """The canonical, hashable, freshness-bound capability record.

    Two-level identity: ``host_id`` is the machine, ``profile_id`` one exact
    execution profile on it (runtime + backend + digest + quant + context).
    Profiles never inherit each other's qualification. Routing consumes this
    instead of host names: per-capability evidence class, observation time and
    TTL, and an identity digest that drift breaks.
    """

    host_id: str
    profile_id: str
    observed_at: str
    runtime: RuntimeIdentity = field(default_factory=RuntimeIdentity)
    model: ModelIdentity = field(default_factory=ModelIdentity)
    context: ContextProfile = field(default_factory=ContextProfile)
    host: HostBaseline = field(default_factory=HostBaseline)
    capabilities: CapabilityEvidence = field(default_factory=CapabilityEvidence)
    limits: CapabilityLimits = field(default_factory=CapabilityLimits)
    locality: str = PRIVACY_LOCAL_ONLY
    privacy_class: str = PRIVACY_LOCAL_ONLY
    network_class: str = NETWORK_TAILNET
    health: str = HEALTH_UNKNOWN
    health_checked_at: str = ""
    ttl_s: int = DEFAULT_QUALIFICATION_TTL_S
    health_ttl_s: int = DEFAULT_HEALTH_TTL_S
    #: Roles this profile may serve (registry policy, not a measurement).
    roles: Tuple[str, ...] = ()
    #: What qualifies this profile to be routable at all (e.g. a profile id).
    qualification_ref: str = ""
    invalidation_reason: str = ""
    supersedes: str = ""
    notes: str = ""
    schema_version: int = CAPABILITY_RECEIPT_SCHEMA_VERSION
    receipt_hash: str = field(default="")
    qualification_disposition: str = ""

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version not in (1, 2):
            raise ValueError("unsupported capability receipt schema")
        if self.schema_version == 1 and self.qualification_disposition:
            raise ValueError("schema 1 cannot carry schema 2 disposition metadata")
        if self.schema_version == 2 and self.qualification_disposition not in (
                "QUALIFIED", "ADOPT_ROLE_SPECIFIC", "QUALIFIED_EXPERIMENTAL",
                "REJECTED", "UNQUALIFIED"):
            raise ValueError("schema 2 requires an explicit qualification disposition")
        for name in ("host_id", "profile_id", "observed_at"):
            if not str(getattr(self, name) or "").strip():
                raise LocalTargetUnavailable(
                    {"receipt": name}, [f"capability receipt {name} must be non-empty"])
        if int(self.ttl_s) <= 0:
            raise LocalTargetUnavailable(
                {"receipt": "ttl_s"}, ["a routable receipt needs a positive TTL"])

    def material_identity(self) -> dict:
        """Fields whose change must invalidate prior qualification (runtime,
        artifact, quant, backend, context, host baseline). Timing, health and load
        are re-measured and never carried."""
        return self.execution_profile_material()

    def execution_profile_material(self) -> dict:
        """Stable execution identity, excluding observation timestamps/results."""
        return {
            "host_id": self.host_id,
            "runtime": {k: self.runtime.to_dict()[k] for k in (
                "runtime_kind", "provider", "endpoint_type", "endpoint_url",
                "repository", "version", "commit", "image_digest", "backend",
                "backend_version")},
            "model": {k: self.model.to_dict()[k] for k in (
                "model_id", "alias", "family", "digest", "size_bytes",
                "quantization", "auxiliary_artifacts", "declared_context",
                "declared_capabilities")},
            "context": {k: self.context.to_dict()[k] for k in (
                "configured_context", "configured_served_context", "options")},
            "host": {k: self.host.to_dict()[k] for k in (
                "host_id", "ssh_host", "cpu_arch", "gpu", "kernel",
                "boot_cmdline_digest", "firmware", "mesa", "rocm", "libhsakmt")},
        }

    def qualification_material(self) -> dict:
        """Measured qualification facts, separate from profile identity."""
        return {
            "capabilities": self.capabilities.to_dict(),
            "context": {k: self.context.to_dict().get(k) for k in (
                "engine_demonstrated_context", "semantic_verified_context",
                "safe_working_context", "safe_context_source")},
            "limits": self.limits.to_dict(),
            "qualification_ref": self.qualification_ref,
            "observed_at": self.observed_at,
            "ttl_s": int(self.ttl_s),
        }

    def identity_digest(self) -> str:
        return _digest_of(self.material_identity())

    def qualification_state(self, *, now: Optional[datetime] = None,
                            current_identity_digest: str = "") -> str:
        """``valid``, or the typed reason it is not."""
        moment = now or datetime.now(timezone.utc)
        observed = _parse_utc(self.observed_at)
        if observed is None:
            return INVALIDATED_FUTURE
        if observed > moment:
            return INVALIDATED_FUTURE
        if self.invalidation_reason:
            return self.invalidation_reason
        if self.schema_version == 2:
            if self.qualification_disposition not in ("QUALIFIED", "ADOPT_ROLE_SPECIFIC"):
                return "disposition_" + self.qualification_disposition.lower()
            if not self.qualification_ref.strip():
                return "qualification_reference_missing"
            if not (self.runtime.image_digest or self.runtime.commit):
                return "runtime_build_unidentified"
            if not self.model.quantization or self.model.quantization.lower() == "unknown":
                return "model_quantization_unidentified"
            if self.context.safe_working_context > self.context.semantic_verified_context:
                return INVALIDATED_SAFE_CONTEXT_UNMEASURED
        if (moment - observed).total_seconds() > float(self.ttl_s):
            return INVALIDATED_EXPIRED
        if not self.model.is_exact():
            return INVALIDATED_IDENTITY_DRIFT
        if (int(self.context.safe_working_context) <= 0 or
                not isinstance(self.context.safe_context_source, str) or
                not self.context.safe_context_source.strip()):
            return INVALIDATED_SAFE_CONTEXT_UNMEASURED
        if current_identity_digest and current_identity_digest != self.identity_digest():
            return INVALIDATED_IDENTITY_DRIFT
        return "valid"

    def qualification_ok(self, *, now: Optional[datetime] = None,
                         current_identity_digest: str = "") -> bool:
        return self.qualification_state(
            now=now, current_identity_digest=current_identity_digest) == "valid"

    def health_state(self, *, now: Optional[datetime] = None) -> str:
        """Short-lived liveness, on a clock independent of semantic qualification."""
        moment = now or datetime.now(timezone.utc)
        checked = _parse_utc(self.health_checked_at or self.observed_at)
        if self.health != HEALTH_HEALTHY:
            return INVALIDATED_UNHEALTHY
        if checked is None:
            return "liveness_unknown"
        if checked > moment:
            return INVALIDATED_FUTURE
        if (moment - checked).total_seconds() > float(self.health_ttl_s):
            return "liveness_expired"
        return "live"

    def routing_exactness(self) -> str:
        """Artifact identity never proves reference semantics."""
        return ("exact_reference_intent" if "exact_reference_semantics" in self.capabilities.measured
                else "approximate")

    def measured_capabilities(self) -> Tuple[str, ...]:
        """Only the measured class; declared tool claims never appear."""
        return tuple(self.capabilities.measured)

    def to_dict(self) -> dict:
        payload = self.core()
        payload["receipt_hash"] = self.receipt_hash
        return payload

    def core(self) -> dict:
        payload = {
            "schema_version": self.schema_version,
            "host_id": self.host_id,
            "profile_id": self.profile_id,
            "identity_digest": self.identity_digest(),
            "runtime": self.runtime.to_dict(),
            "model": self.model.to_dict(),
            "context": self.context.to_dict(),
            "host": self.host.to_dict(),
            "capabilities": self.capabilities.to_dict(),
            "limits": self.limits.to_dict(),
            "locality": self.locality,
            "privacy_class": self.privacy_class,
            "network_class": self.network_class,
            "roles": list(self.roles),
            "qualification_ref": self.qualification_ref,
            "observed_at": self.observed_at,
            "ttl_s": int(self.ttl_s),
            "health": self.health,
            "health_checked_at": self.health_checked_at,
            "health_ttl_s": int(self.health_ttl_s),
            "invalidation_reason": self.invalidation_reason,
            "supersedes": self.supersedes,
            "notes": self.notes,
        }
        if self.schema_version == 2:
            payload["qualification_disposition"] = self.qualification_disposition
        return payload

#: Tool semantics, as observed.
TOOLS_PROVEN = "native_call_proven"
TOOLS_DECLARED_ONLY = "declared_but_unproven"
TOOLS_REFUSED = "refused"
TOOLS_UNPROVEN = "unproven"

_RECEIPT_SUBRECORDS = {"runtime": RuntimeIdentity, "model": ModelIdentity,
                       "context": ContextProfile, "host": HostBaseline,
                       "capabilities": CapabilityEvidence, "limits": CapabilityLimits}


def make_target_capability_receipt(**kwargs: Any) -> TargetCapabilityReceipt:
    """Validate, seal and freeze a receipt (fail closed on unknown fields)."""
    from dataclasses import fields as _fields

    known = {f.name for f in _fields(TargetCapabilityReceipt)}
    # receipt_hash and identity_digest are derived and recomputed on the way in,
    # so a JSON round-trip rebuilds the same receipt.
    derived = {"receipt_hash", "identity_digest"}
    unknown = set(kwargs) - known - derived
    if unknown:
        raise LocalTargetUnavailable(
            {"receipt": "unknown_fields"},
            [f"unknown capability receipt field(s): {sorted(unknown)}"])
    payload = dict(kwargs)
    payload.pop("receipt_hash", None)
    payload.pop("identity_digest", None)
    for name, kind in _RECEIPT_SUBRECORDS.items():
        value = payload.get(name)
        if value is None:
            continue
        if isinstance(value, Mapping):
            payload[name] = kind(**value)
    if payload.get("roles") is not None:
        payload["roles"] = tuple(payload["roles"])
    # profile_id is recomputed, so an edited identity can't keep an old
    # profile's qualification.
    if payload.get("host_id") and payload.get("observed_at"):
        runtime = payload.get("runtime") or RuntimeIdentity()
        model = payload.get("model") or ModelIdentity()
        context = payload.get("context") or ContextProfile()
        payload["profile_id"] = execution_profile_id(
            host_id=str(payload.get("host_id") or ""),
            runtime_kind=runtime.runtime_kind, backend=runtime.backend,
            model_alias=(model.alias or model.model_id),
            quantization=model.quantization,
            model_digest=model.digest,
            runtime_version=runtime.version, runtime_commit=runtime.commit,
            runtime_image_digest=runtime.image_digest, provider=runtime.provider,
            backend_version=runtime.backend_version,
            endpoint_url=runtime.endpoint_url, endpoint_type=runtime.endpoint_type,
            runtime_options=context.options,
            configured_context=context.configured_context,
            configured_served_context=context.configured_served_context)
    provisional = TargetCapabilityReceipt(**payload)
    if provisional.schema_version == 2:
        # Schema 1 IDs remain readable. New IDs cover host and auxiliary identity,
        # which must not inherit a qualification when either changes.
        payload["profile_id"] += ":mat" + provisional.identity_digest()[:16]
        provisional = TargetCapabilityReceipt(**payload)
    return TargetCapabilityReceipt(
        **{**payload, "receipt_hash": _digest_of(provisional.core())})


def target_capability_receipt_hash_is_valid(payload: Mapping[str, Any]) -> bool:
    """True when a serialized receipt's hash covers exactly its own content."""
    body = {k: v for k, v in dict(payload).items() if k != "receipt_hash"}
    try:
        return str(payload.get("receipt_hash") or "") == _digest_of(body)
    except (TypeError, ValueError):
        return False


def execution_profile_id(*, host_id: str, runtime_kind: str, backend: str,
                         model_alias: str, quantization: str,
                         model_digest: str, runtime_version: str = "",
                         runtime_commit: str = "", runtime_image_digest: str = "",
                         provider: str = "", backend_version: str = "",
                         endpoint_url: str = "", endpoint_type: str = "",
                         runtime_options: Optional[Mapping[str, Any]] = None,
                         configured_context: int = 0,
                         configured_served_context: int = 0,
                         ) -> str:
    """Identity of execution configuration, excluding qualification observations.
    Empty build identifiers are deterministic UNKNOWN."""
    config = {
        "provider": str(provider or "").strip(),
        "runtime_kind": str(runtime_kind or "").strip(),
        "runtime_version": str(runtime_version or "").strip(),
        "runtime_commit": str(runtime_commit or "").strip(),
        "runtime_image_digest": str(runtime_image_digest or "").strip(),
        "backend": str(backend or "").strip(),
        "backend_version": str(backend_version or "").strip(),
        "endpoint": canonical_endpoint_identity(endpoint_url, endpoint_type)
        if endpoint_url else "",
        "runtime_options": dict(runtime_options or {}),
        "configured_context": int(configured_context or 0),
        "configured_served_context": int(configured_served_context or 0),
    }
    config_digest = _digest_of(config)[:12]
    return ":".join([
        str(host_id).strip() or "unknown-host",
        f"{str(runtime_kind).strip() or 'runtime'}-{str(backend).strip() or 'backend'}",
        str(runtime_version).strip() or "version-unknown",
        str(model_alias).strip() or "model",
        str(quantization).strip() or "quant-unknown",
        f"ctx{int(configured_context or 0)}",
        (str(model_digest).strip() or "digest-unknown")[:12],
        f"cfg{config_digest}",
    ])

def receipt_from_capability(
    record: LocalTargetCapability,
    *,
    configured_context: int = 0,
    configured_served_context: int = 0,
    safe_working_context: int = 0,
    safe_context_source: str = "",
    engine_demonstrated_context: int = 0,
    semantic_verified_context: int = 0,
    backend: str = "",
    host_baseline: Optional[Mapping[str, Any]] = None,
    runtime_repository: str = "",
    runtime_commit: str = "",
    runtime_image_digest: str = "",
    ttl_s: int = DEFAULT_QUALIFICATION_TTL_S,
    health_ttl_s: int = DEFAULT_HEALTH_TTL_S,
    observed_at: str = "",
    roles: Sequence[str] = (),
    qualification_ref: str = "",
    limits: Optional[CapabilityLimits] = None,
    notes: str = "",
) -> TargetCapabilityReceipt:
    """One measured record -> the canonical receipt. Without a supplied
    ``safe_working_context`` the receipt is unqualified, never inheriting the
    declared window."""
    spec = record.spec
    digest = str(record.model_digest or "")
    declared = tuple(record.declared_capabilities or ())
    tool_semantics = TOOLS_UNPROVEN
    if record.native_tools is True:
        tool_semantics = TOOLS_PROVEN
    elif record.native_tools is False:
        tool_semantics = TOOLS_REFUSED
    elif "tools" in declared:
        tool_semantics = TOOLS_DECLARED_ONLY

    detected: List[str] = []
    if record.runtime_version:
        detected.append("runtime_present")
    if record.size_vram_bytes:
        detected.append("model_resident")
    measured = list(record.proven_capabilities())
    safe = int(safe_working_context or 0)

    profile_id = execution_profile_id(
        host_id=spec.target_id, runtime_kind=(spec.runtime_kind or "ollama"),
        backend=backend, model_alias=(record.model_id or spec.model),
        quantization=record.quantization,
        model_digest=digest, runtime_version=record.runtime_version,
        runtime_commit=runtime_commit, runtime_image_digest=runtime_image_digest,
        provider=(spec.runtime_kind or "ollama"), endpoint_url=spec.endpoint,
        endpoint_type=spec.transport, backend_version=str(
            (host_baseline or {}).get("backend_version") or ""),
        runtime_options=record.runtime_options,
        configured_context=configured_context,
        configured_served_context=0)

    return make_target_capability_receipt(
        host_id=spec.target_id, profile_id=profile_id,
        observed_at=observed_at or record.last_probe,
            runtime=RuntimeIdentity(
            runtime_kind=(spec.runtime_kind or "ollama"),
            provider=(spec.runtime_kind or "ollama"), endpoint_type=spec.transport,
            endpoint_url=spec.endpoint, repository=runtime_repository,
            version=record.runtime_version, commit=runtime_commit,
            image_digest=runtime_image_digest,
            backend=backend, backend_version=str(
                (host_baseline or {}).get("backend_version") or "")),
        model=ModelIdentity(
            model_id=record.model_id or spec.model, alias=spec.model,
            family=record.model_family, digest=digest,
            size_bytes=int(record.size_bytes or 0),
            quantization=record.quantization,
            auxiliary_artifacts=tuple(record.auxiliary_artifacts or ()),
            declared_context=int(record.declared_context or 0),
            declared_capabilities=declared),
        context=ContextProfile(
            configured_context=int(configured_context or 0),
            configured_served_context=int(configured_served_context or 0),
            served_context=int(record.served_context or 0),
            safe_working_context=safe, safe_context_source=safe_context_source,
            engine_demonstrated_context=int(engine_demonstrated_context or 0),
            semantic_verified_context=int(semantic_verified_context or 0),
            options=dict(record.runtime_options or {})),
        host=HostBaseline(
            host_id=spec.target_id, label=spec.label, ssh_host=spec.ssh_host,
            gpu=str((host_baseline or {}).get("gpu") or ""),
            cpu_arch=str((host_baseline or {}).get("cpu_arch") or ""),
            kernel=str((host_baseline or {}).get("kernel") or ""),
            boot_cmdline_digest=str(
                (host_baseline or {}).get("boot_cmdline_digest") or ""),
            firmware=str((host_baseline or {}).get("firmware") or ""),
            mesa=str((host_baseline or {}).get("mesa") or ""),
            rocm=str((host_baseline or {}).get("rocm") or ""),
            libhsakmt=str((host_baseline or {}).get("libhsakmt") or "")),
        capabilities=CapabilityEvidence(
            measured=tuple(measured), detected=tuple(detected), declared=declared,
            tool_semantics=tool_semantics,
            tool_calls_observed=1 if record.native_tools is True else 0,
            streaming_observed=record.streaming),
        limits=limits or CapabilityLimits(
            max_concurrency=spec.max_concurrency, queue_depth=int(record.queue_depth),
            vram_resident_bytes=record.size_vram_bytes, ttft_s=record.ttft_s,
            prefill_tok_s=record.prefill_tok_s, decode_tok_s=record.decode_tok_s,
            cold_load_s=record.cold_load_s),
        locality=PRIVACY_LOCAL_ONLY, privacy_class=spec.privacy_class,
        network_class=spec.network_class, health=record.health,
        health_checked_at=record.last_probe, ttl_s=int(ttl_s),
        health_ttl_s=int(health_ttl_s), roles=tuple(roles),
        qualification_ref=qualification_ref, notes=notes)
