"""Shadow Adaptive Scheduler (OD-20 / Jira PS-644 / Epic TMOS-1).

Evaluates expected utility over already-eligible candidates in shadow/advisory mode.
Preserves hard policy ordering (ineligible candidates are never considered),
applies Bayesian shrinkage for low-N candidates, separates infrastructure faults
from model quality, accounts for capacity economics and stale subscription safety,
and compares 5 policy baselines.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Tuple


SCHEMA_NAME = "shadow-routing-recommendation-v1"


class ShadowSchedulerError(Exception):
    """Raised when shadow scheduling fails or cannot find any eligible candidates."""
    pass


@dataclass
class CandidateRanking:
    target_id: str
    profile_id: str
    rank: int
    score: float
    decomposition: Dict[str, float] = field(default_factory=dict)


@dataclass
class ShadowRecommendation:
    policy: str
    selected_target_id: str
    selected_profile_id: str
    score: float
    score_decomposition: Dict[str, float]
    candidate_rankings: List[CandidateRanking]
    explanation: str
    schema: str = SCHEMA_NAME
    disagrees_with_deterministic: bool = False
    counterfactual_reason: Optional[str] = None


@dataclass
class PolicyComparison:
    task_context: Dict[str, Any]
    policies: Dict[str, ShadowRecommendation] = field(default_factory=dict)

    def get_policy_recommendation(self, policy_name: str) -> Optional[ShadowRecommendation]:
        return self.policies.get(policy_name)


@dataclass
class PolicyEvaluationSummary:
    policy: str
    total_decisions: int
    verified_rate: float
    accepted_rate: float
    avg_cost: float
    avg_elapsed_s: float
    total_interventions: int
    observed_match_count: int = 0
    off_policy_estimated_count: int = 0
    observed_coverage: float = 0.0
    observed_verified_rate: Optional[float] = None


@dataclass
class ReplayEvaluationResult:
    total_decisions: int
    policies: Dict[str, PolicyEvaluationSummary]
    disagreement_count: int
    decision_comparisons: List[PolicyComparison] = field(default_factory=list)
    distinct_decisions: Optional[int] = None
    duplicate_decisions_dropped: int = 0

    def __post_init__(self) -> None:
        if self.distinct_decisions is None:
            self.distinct_decisions = self.total_decisions


_INFRA_FAULT_KEYS = ("runtime_provider", "harness_tool", "infrastructure")


def _extract_median_elapsed(fact: Dict[str, Any], default: float = 15.0) -> float:
    elapsed = fact.get("median_elapsed_s")
    if elapsed is None:
        metrics = fact.get("metrics") or {}
        elapsed_row = metrics.get("elapsed_s") if isinstance(metrics, dict) else None
        if isinstance(elapsed_row, dict):
            elapsed = elapsed_row.get("median")
    if elapsed is None:
        return default
    return float(elapsed)


def _extract_profile_cost(
    fact: Dict[str, Any],
    candidate: Optional[Dict[str, Any]],
) -> float:
    for key in ("avg_cost", "cost", "median_cost"):
        val = fact.get(key)
        if val is not None:
            return float(val)
    metrics = fact.get("metrics")
    if isinstance(metrics, dict):
        cost_row = metrics.get("realized_cost")
        if isinstance(cost_row, dict) and cost_row.get("median") is not None:
            return float(cost_row["median"])
    if isinstance(candidate, dict):
        for key in ("estimated_cost", "avg_cost", "cost"):
            val = candidate.get(key)
            if val is not None:
                return float(val)
        cost_rank = candidate.get("cost_rank")
        if cost_rank is not None:
            return round(0.01 * max(0, int(cost_rank)), 4)
    return 0.02


def _decision_dedup_key(decision: Dict[str, Any]) -> Tuple[str, str]:
    task_ctx = decision.get("task_context")
    for container in (decision, task_ctx if isinstance(task_ctx, dict) else {}):
        for field_name in ("decision_id", "execution_key", "id", "task_id"):
            raw = container.get(field_name)
            if isinstance(raw, str) and raw.strip():
                return ("id", raw.strip())
            if isinstance(raw, int) and not isinstance(raw, bool):
                return ("id", str(raw))
    canonical = json.dumps(decision, sort_keys=True, default=str).encode("utf-8")
    return ("hash", hashlib.sha256(canonical).hexdigest())


class ShadowScheduler:
    """Shadow scheduler that compares empirical expected utility with deterministic baselines."""

    def __init__(self, *, quality_prior: float = 0.70, uncertainty_lambda: float = 0.20):
        self.quality_prior = quality_prior
        self.uncertainty_lambda = uncertainty_lambda

    def _score_candidate(
        self,
        candidate: Dict[str, Any],
        outcomes: Dict[str, Any],
        capacity_facts: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, float]:
        profile_id = candidate.get("profile_id", "")
        target_id = candidate.get("target_id", "")
        cost_rank = candidate.get("cost_rank", 1)

        fact = outcomes.get(profile_id, {})
        n = max(0, int(fact.get("distinct_execution_n", fact.get("n", 0)) or 0))
        verified_n = max(0, int(fact.get("verified_n", 0) or 0))
        capped_verified = min(verified_n, n) if n > 0 else 0
        faults = fact.get("fault_counts") or {}
        raw_infra_faults = sum(
            max(0, int(faults.get(key, 0) or 0))
            for key in _INFRA_FAULT_KEYS
        )
        # Cap excluded infra faults so model_attempts never drops below verified_n
        infra_faults = min(raw_infra_faults, max(0, n - capped_verified))
        elapsed_s = _extract_median_elapsed(fact, default=15.0)
        interventions = max(0, int(fact.get("operator_intervention_n", 0) or 0))

        # 1. Model quality score: Separate infrastructure faults from model quality
        # Effective model task attempts exclude infrastructure-only drops
        model_attempts = max(capped_verified, n - infra_faults)
        if model_attempts == 0:
            model_quality_score = self.quality_prior
        else:
            # Laplace smoothing to regularize small sample rates
            model_quality_score = (capped_verified + 1.0) / (model_attempts + 2.0)
        model_quality_score = min(1.0, max(0.0, model_quality_score))

        # 2. Low-N Bayesian uncertainty penalty based on effective model attempts
        uncertainty_penalty = self.uncertainty_lambda / math.sqrt(model_attempts + 1.0)
        quality_score = max(0.0, model_quality_score - uncertainty_penalty)

        # 3. Cost score (lower cost rank is better)
        cost_score = max(0.0, 1.0 - 0.20 * cost_rank)

        # 4. Latency score (shorter median duration is better)
        latency_score = max(0.0, min(1.0, 1.0 - (elapsed_s / 60.0)))

        # 5. Intervention penalty score (fewer operator interventions is better)
        intervention_rate = interventions / max(1, n)
        intervention_score = max(0.0, 1.0 - min(1.0, intervention_rate))

        # 6. Capacity opportunity score
        cap_map = capacity_facts or {}
        cap_info = (
            cap_map.get((profile_id, target_id))
            or cap_map.get(target_id)
            or cap_map.get(profile_id)
            or {}
        )
        is_sub = cap_info.get("subscription", False)
        is_stale = cap_info.get("stale", False)

        if is_sub:
            if is_stale:
                # Stale subscription capacity must never be treated as free
                capacity_opportunity_score = 0.1
            else:
                # Fresh subscription capacity has high opportunity value (use it or lose it)
                capacity_opportunity_score = 1.0
        elif candidate.get("locality") == "local":
            capacity_opportunity_score = 0.8
        else:
            capacity_opportunity_score = 0.4

        # Total expected utility combining dimensions
        total_utility = (
            0.40 * quality_score
            + 0.20 * cost_score
            + 0.15 * latency_score
            + 0.15 * intervention_score
            + 0.10 * capacity_opportunity_score
        )

        return {
            "model_quality_score": round(model_quality_score, 4),
            "quality_uncertainty_penalty": round(uncertainty_penalty, 4),
            "quality_score": round(quality_score, 4),
            "cost_score": round(cost_score, 4),
            "latency_score": round(latency_score, 4),
            "intervention_score": round(intervention_score, 4),
            "capacity_opportunity_score": round(capacity_opportunity_score, 4),
            "capacity_score": round(capacity_opportunity_score, 4),
            "total_utility": round(total_utility, 4),
        }

    def evaluate(
        self,
        task_context: Dict[str, Any],
        candidates: List[Dict[str, Any]],
        outcomes: Dict[str, Any],
        capacity_facts: Optional[Dict[str, Any]] = None,
        resources: Optional[Dict[str, Any]] = None,
    ) -> PolicyComparison:
        # Step 1: Enforce hard policy ordering.
        # Only candidates explicitly marked eligible=True can be evaluated.
        eligible_candidates = [c for c in candidates if c.get("eligible") is True]
        if not eligible_candidates:
            raise ShadowSchedulerError("no eligible candidates found in screening set")

        # Step 2: Score eligible candidates keyed by unique (profile_id, target_id, idx)
        # so duplicate profile_ids across distinct targets/costs/localities never overwrite.
        indexed_candidates: List[Tuple[Tuple[str, str, int], Dict[str, Any]]] = []
        candidate_scores: Dict[Tuple[str, str, int], Dict[str, float]] = {}
        for idx, c in enumerate(eligible_candidates):
            cand_key = (c.get("profile_id", ""), c.get("target_id", ""), idx)
            indexed_candidates.append((cand_key, c))
            candidate_scores[cand_key] = self._score_candidate(c, outcomes, capacity_facts)

        # Baseline 1: Deterministic
        # Primary sort: preference_rank ascending, secondary sort: cost_rank ascending
        det_sorted = sorted(
            indexed_candidates,
            key=lambda item: (item[1].get("preference_rank", 999), item[1].get("cost_rank", 999)),
        )
        det_key, det_pick = det_sorted[0]
        det_scores = candidate_scores[det_key]
        det_rankings = [
            CandidateRanking(
                target_id=c.get("target_id", ""),
                profile_id=c.get("profile_id", ""),
                rank=idx + 1,
                score=float(100 - idx),
                decomposition=candidate_scores[cand_key],
            )
            for idx, (cand_key, c) in enumerate(det_sorted)
        ]
        det_rec = ShadowRecommendation(
            policy="deterministic",
            selected_target_id=det_pick.get("target_id", ""),
            selected_profile_id=det_pick.get("profile_id", ""),
            score=float(100),
            score_decomposition=det_scores,
            candidate_rankings=det_rankings,
            explanation=f"Deterministic baseline selected {det_pick['profile_id']} by preference rank.",
        )

        # Baseline 2: Cheapest Eligible
        # Primary sort: cost_rank ascending, secondary: preference_rank ascending
        cheap_sorted = sorted(
            indexed_candidates,
            key=lambda item: (item[1].get("cost_rank", 999), item[1].get("preference_rank", 999)),
        )
        cheap_key, cheap_pick = cheap_sorted[0]
        cheap_scores = candidate_scores[cheap_key]
        cheap_rankings = [
            CandidateRanking(
                target_id=c.get("target_id", ""),
                profile_id=c.get("profile_id", ""),
                rank=idx + 1,
                score=candidate_scores[cand_key]["cost_score"],
                decomposition=candidate_scores[cand_key],
            )
            for idx, (cand_key, c) in enumerate(cheap_sorted)
        ]
        cheap_rec = ShadowRecommendation(
            policy="cheapest_eligible",
            selected_target_id=cheap_pick.get("target_id", ""),
            selected_profile_id=cheap_pick.get("profile_id", ""),
            score=cheap_scores["cost_score"],
            score_decomposition=cheap_scores,
            candidate_rankings=cheap_rankings,
            explanation=f"Cheapest-eligible baseline selected {cheap_pick['profile_id']} by lowest cost rank.",
        )

        # Baseline 3: Strongest Eligible
        # Primary sort: model_quality_score descending, secondary: preference_rank ascending
        strong_sorted = sorted(
            indexed_candidates,
            key=lambda item: (
                -candidate_scores[item[0]]["model_quality_score"],
                item[1].get("preference_rank", 999),
            ),
        )
        strong_key, strong_pick = strong_sorted[0]
        strong_scores = candidate_scores[strong_key]
        strong_rankings = [
            CandidateRanking(
                target_id=c.get("target_id", ""),
                profile_id=c.get("profile_id", ""),
                rank=idx + 1,
                score=candidate_scores[cand_key]["model_quality_score"],
                decomposition=candidate_scores[cand_key],
            )
            for idx, (cand_key, c) in enumerate(strong_sorted)
        ]
        strong_rec = ShadowRecommendation(
            policy="strongest_eligible",
            selected_target_id=strong_pick.get("target_id", ""),
            selected_profile_id=strong_pick.get("profile_id", ""),
            score=strong_scores["model_quality_score"],
            score_decomposition=strong_scores,
            candidate_rankings=strong_rankings,
            explanation=f"Strongest-eligible baseline selected {strong_pick['profile_id']} by highest verified quality.",
        )

        # Baseline 4: Capacity Aware
        # Primary sort: capacity_opportunity_score descending, secondary: cost_rank ascending
        cap_sorted = sorted(
            indexed_candidates,
            key=lambda item: (
                -candidate_scores[item[0]]["capacity_opportunity_score"],
                item[1].get("cost_rank", 999),
            ),
        )
        cap_key, cap_pick = cap_sorted[0]
        cap_scores = candidate_scores[cap_key]
        cap_rankings = [
            CandidateRanking(
                target_id=c.get("target_id", ""),
                profile_id=c.get("profile_id", ""),
                rank=idx + 1,
                score=candidate_scores[cand_key]["capacity_opportunity_score"],
                decomposition=candidate_scores[cand_key],
            )
            for idx, (cand_key, c) in enumerate(cap_sorted)
        ]
        cap_rec = ShadowRecommendation(
            policy="capacity_aware",
            selected_target_id=cap_pick.get("target_id", ""),
            selected_profile_id=cap_pick.get("profile_id", ""),
            score=cap_scores["capacity_opportunity_score"],
            score_decomposition=cap_scores,
            candidate_rankings=cap_rankings,
            explanation=f"Capacity-aware baseline selected {cap_pick['profile_id']} by subscription/local capacity economics.",
        )

        # Baseline 5: Empirical Adaptive (Shadow Advisory Engine)
        # Primary sort: total_utility descending, secondary: preference_rank ascending
        adaptive_sorted = sorted(
            indexed_candidates,
            key=lambda item: (
                -candidate_scores[item[0]]["total_utility"],
                item[1].get("preference_rank", 999),
            ),
        )
        adaptive_key, adaptive_pick = adaptive_sorted[0]
        adaptive_scores = candidate_scores[adaptive_key]
        adaptive_rankings = [
            CandidateRanking(
                target_id=c.get("target_id", ""),
                profile_id=c.get("profile_id", ""),
                rank=idx + 1,
                score=candidate_scores[cand_key]["total_utility"],
                decomposition=candidate_scores[cand_key],
            )
            for idx, (cand_key, c) in enumerate(adaptive_sorted)
        ]

        disagrees = (
            adaptive_pick.get("profile_id", ""),
            adaptive_pick.get("target_id", ""),
        ) != (
            det_pick.get("profile_id", ""),
            det_pick.get("target_id", ""),
        )
        counterfactual_reason = None
        if disagrees:
            adaptive_label = (
                f"{adaptive_pick['profile_id']}@{adaptive_pick.get('target_id', '')}"
                if adaptive_pick.get("profile_id") == det_pick.get("profile_id")
                else adaptive_pick["profile_id"]
            )
            det_label = (
                f"{det_pick['profile_id']}@{det_pick.get('target_id', '')}"
                if adaptive_pick.get("profile_id") == det_pick.get("profile_id")
                else det_pick["profile_id"]
            )
            counterfactual_reason = (
                f"Empirical adaptive selected {adaptive_label} over "
                f"deterministic {det_label} due to higher expected utility "
                f"({adaptive_scores['total_utility']} vs {det_scores['total_utility']})."
            )

        adaptive_rec = ShadowRecommendation(
            policy="empirical_adaptive",
            selected_target_id=adaptive_pick.get("target_id", ""),
            selected_profile_id=adaptive_pick.get("profile_id", ""),
            score=adaptive_scores["total_utility"],
            score_decomposition=adaptive_scores,
            candidate_rankings=adaptive_rankings,
            explanation=(
                f"Empirical adaptive scheduler recommended {adaptive_pick['profile_id']} with expected "
                f"utility {adaptive_scores['total_utility']:.4f} (quality: {adaptive_scores['quality_score']:.2f}, "
                f"cost: {adaptive_scores['cost_score']:.2f}, latency: {adaptive_scores['latency_score']:.2f})."
            ),
            disagrees_with_deterministic=disagrees,
            counterfactual_reason=counterfactual_reason,
        )

        return PolicyComparison(
            task_context=task_context,
            policies={
                "deterministic": det_rec,
                "cheapest_eligible": cheap_rec,
                "strongest_eligible": strong_rec,
                "capacity_aware": cap_rec,
                "empirical_adaptive": adaptive_rec,
            },
        )


def evaluate_decision(
    task_context: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    outcomes: Dict[str, Any],
    capacity_facts: Optional[Dict[str, Any]] = None,
) -> PolicyComparison:
    """Convenience functional interface for single decision evaluation."""
    scheduler = ShadowScheduler()
    return scheduler.evaluate(
        task_context=task_context,
        candidates=candidates,
        outcomes=outcomes,
        capacity_facts=capacity_facts,
    )


def replay_evaluations(
    decisions: List[Dict[str, Any]],
    policies: Tuple[str, ...] = (
        "deterministic",
        "cheapest_eligible",
        "strongest_eligible",
        "capacity_aware",
        "empirical_adaptive",
    ),
) -> ReplayEvaluationResult:
    """Replays historical decisions across candidate policies to measure regret and benefit.

    Deduplicates repeated decision records, uses observed actual outcomes when a policy
    matches the executed arm (tracking on-policy vs off-policy coverage explicitly), and
    resolves per-profile costs rather than stamping one actual cost onto all policies.
    """
    scheduler = ShadowScheduler()
    policy_metrics: Dict[str, Dict[str, Any]] = {
        p: {
            "verified_sum": 0.0,
            "accepted_sum": 0.0,
            "cost_sum": 0.0,
            "elapsed_sum": 0.0,
            "interventions": 0,
            "observed_match_count": 0,
            "off_policy_estimated_count": 0,
            "observed_verified_sum": 0.0,
        }
        for p in policies
    }

    seen_keys: set[Tuple[str, str]] = set()
    unique_decisions: List[Dict[str, Any]] = []
    duplicate_dropped = 0
    for d in decisions:
        key = _decision_dedup_key(d)
        if key in seen_keys:
            duplicate_dropped += 1
            continue
        seen_keys.add(key)
        unique_decisions.append(d)

    disagreements = 0
    comparisons: List[PolicyComparison] = []

    for d in unique_decisions:
        task_context = d.get("task_context", {})
        candidates = d.get("candidates", [])
        outcomes = d.get("outcomes", {})
        capacity_facts = d.get("capacity_facts")
        actual_outcome = d.get("actual_outcome") or {}
        counterfactual_outcomes = (
            d.get("counterfactual_outcomes")
            or d.get("heldout_outcomes")
            or {}
        )

        comparison = scheduler.evaluate(
            task_context=task_context,
            candidates=candidates,
            outcomes=outcomes,
            capacity_facts=capacity_facts,
        )
        comparisons.append(comparison)

        adaptive_rec = comparison.get_policy_recommendation("empirical_adaptive")
        if adaptive_rec and adaptive_rec.disagrees_with_deterministic:
            disagreements += 1

        cand_by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
        cand_by_prof: Dict[str, Dict[str, Any]] = {}
        for c in candidates:
            if c.get("eligible") is True:
                pair = (c.get("profile_id", ""), c.get("target_id", ""))
                cand_by_pair.setdefault(pair, c)
                cand_by_prof.setdefault(c.get("profile_id", ""), c)

        actual_prof = actual_outcome.get("profile_id") or actual_outcome.get("selected_profile_id")
        actual_target = actual_outcome.get("target_id") or actual_outcome.get("selected_target_id")

        for p_name in policies:
            rec = comparison.get_policy_recommendation(p_name)
            if not rec:
                continue
            chosen_prof = rec.selected_profile_id
            chosen_target = rec.selected_target_id
            chosen_cand = cand_by_pair.get((chosen_prof, chosen_target)) or cand_by_prof.get(chosen_prof)

            # Prefer independent heldout/counterfactual outcomes when provided over input lookup
            eval_fact = (
                counterfactual_outcomes.get(chosen_prof)
                if isinstance(counterfactual_outcomes, dict) and chosen_prof in counterfactual_outcomes
                else outcomes.get(chosen_prof, {})
            )
            if not isinstance(eval_fact, dict):
                eval_fact = {}

            matches_actual = (
                bool(actual_prof)
                and actual_prof == chosen_prof
                and (not actual_target or actual_target == chosen_target)
            )

            m = policy_metrics[p_name]
            if matches_actual:
                m["observed_match_count"] += 1
                if "verified" in actual_outcome:
                    v_rate = 1.0 if bool(actual_outcome["verified"]) else 0.0
                else:
                    n = max(1, int(eval_fact.get("distinct_execution_n", eval_fact.get("n", 1)) or 1))
                    v_rate = min(1.0, max(0.0, float(eval_fact.get("verified_n", 0)) / n))
                if "accepted" in actual_outcome:
                    a_rate = 1.0 if bool(actual_outcome["accepted"]) else 0.0
                elif "verified" in actual_outcome:
                    a_rate = v_rate
                else:
                    n = max(1, int(eval_fact.get("distinct_execution_n", eval_fact.get("n", 1)) or 1))
                    a_val = eval_fact.get("accepted_n", eval_fact.get("verified_n", 0))
                    a_rate = min(1.0, max(0.0, float(a_val) / n))
                cost = (
                    float(actual_outcome["cost"])
                    if actual_outcome.get("cost") is not None
                    else _extract_profile_cost(eval_fact, chosen_cand)
                )
                elapsed = (
                    float(actual_outcome["elapsed_s"])
                    if actual_outcome.get("elapsed_s") is not None
                    else _extract_median_elapsed(eval_fact, default=15.0)
                )
                if "operator_interventions" in actual_outcome:
                    interventions = int(actual_outcome["operator_interventions"] or 0)
                elif "interventions" in actual_outcome:
                    interventions = int(actual_outcome["interventions"] or 0)
                else:
                    interventions = int(eval_fact.get("operator_intervention_n", 0) or 0)
                m["observed_verified_sum"] += v_rate
            else:
                m["off_policy_estimated_count"] += 1
                if "verified" in eval_fact:
                    v_rate = 1.0 if bool(eval_fact["verified"]) else 0.0
                else:
                    n = max(1, int(eval_fact.get("distinct_execution_n", eval_fact.get("n", 1)) or 1))
                    v_rate = min(1.0, max(0.0, float(eval_fact.get("verified_n", 0)) / n))
                if "accepted" in eval_fact:
                    a_rate = 1.0 if bool(eval_fact["accepted"]) else 0.0
                elif "verified" in eval_fact:
                    a_rate = v_rate
                else:
                    n = max(1, int(eval_fact.get("distinct_execution_n", eval_fact.get("n", 1)) or 1))
                    a_val = eval_fact.get("accepted_n", eval_fact.get("verified_n", 0))
                    a_rate = min(1.0, max(0.0, float(a_val) / n))
                cost = _extract_profile_cost(eval_fact, chosen_cand)
                elapsed = _extract_median_elapsed(
                    eval_fact,
                    default=float((chosen_cand or {}).get("estimated_elapsed_s", 15.0)),
                )
                interventions = int(eval_fact.get("operator_intervention_n", 0) or 0)

            m["verified_sum"] += v_rate
            m["accepted_sum"] += a_rate
            m["cost_sum"] += cost
            m["elapsed_sum"] += elapsed
            m["interventions"] += interventions

    total = len(unique_decisions)
    summaries: Dict[str, PolicyEvaluationSummary] = {}
    for p_name in policies:
        m = policy_metrics[p_name]
        obs_n = m["observed_match_count"]
        summaries[p_name] = PolicyEvaluationSummary(
            policy=p_name,
            total_decisions=total,
            verified_rate=round(m["verified_sum"] / max(1, total), 4),
            accepted_rate=round(m["accepted_sum"] / max(1, total), 4),
            avg_cost=round(m["cost_sum"] / max(1, total), 4),
            avg_elapsed_s=round(m["elapsed_sum"] / max(1, total), 2),
            total_interventions=int(m["interventions"]),
            observed_match_count=obs_n,
            off_policy_estimated_count=m["off_policy_estimated_count"],
            observed_coverage=round(obs_n / max(1, total), 4),
            observed_verified_rate=(
                round(m["observed_verified_sum"] / obs_n, 4) if obs_n > 0 else None
            ),
        )

    return ReplayEvaluationResult(
        total_decisions=total,
        distinct_decisions=total,
        duplicate_decisions_dropped=duplicate_dropped,
        policies=summaries,
        disagreement_count=disagreements,
        decision_comparisons=comparisons,
    )


def is_eligible_for_authority(
    report: ReplayEvaluationResult,
    min_sample_size: int = 50,
    min_verification_margin: float = 0.02,
) -> Tuple[bool, str]:
    """Strict earned-authority gate before advisory policy can graduate to dispatch authority."""
    distinct_n = (
        report.distinct_decisions
        if report.distinct_decisions is not None
        else report.total_decisions
    )
    effective_n = min(report.total_decisions, distinct_n)
    if effective_n < min_sample_size:
        return (
            False,
            f"Insufficient distinct sample size: evaluated {distinct_n} distinct decisions "
            f"(total {report.total_decisions}), required minimum is {min_sample_size}.",
        )

    if not math.isfinite(min_verification_margin) or min_verification_margin < 0.0:
        return (
            False,
            f"Invalid min_verification_margin ({min_verification_margin}): must be finite and non-negative.",
        )

    adaptive = report.policies.get("empirical_adaptive")
    deterministic = report.policies.get("deterministic")

    if not adaptive:
        return False, "Evaluation report missing empirical_adaptive policy summary."

    if not deterministic:
        return (
            False,
            "Evaluation report missing deterministic baseline policy summary (fail-closed).",
        )

    margin = adaptive.verified_rate - deterministic.verified_rate
    if not math.isfinite(margin):
        return False, "Non-finite verification rate margin cannot satisfy authority gate."

    if (min_verification_margin == 0.0 and margin <= 0.0) or (
        min_verification_margin > 0.0 and margin < min_verification_margin
    ):
        op = ">" if min_verification_margin == 0.0 else ">="
        return (
            False,
            f"Verification rate margin ({margin:.4f}) did not achieve required "
            f"threshold ({op} {min_verification_margin:.4f}) over deterministic baseline.",
        )

    return (
        True,
        f"Earned authority criteria satisfied: distinct N={distinct_n} >= {min_sample_size}, "
        f"verification margin={margin:.4f} over deterministic baseline.",
    )
