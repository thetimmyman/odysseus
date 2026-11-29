"""Profile calibration and accepted engineering work measurement (OD-2 / Jira PS-579 / Epic TMOS-1).

Calibrates Qwen-first and local worker profiles across:
1. Three orchestration arms: G0 (raw baseline), G1 (bounded repair), G2 (bounded replan).
2. Honest reporting of unobserved repair/replan cells without synthetic failures.
3. Reviewer authority evaluation and preregistered held-out auto-approval rules.
4. Fault taxonomy: runtime/host stability faults decoupled from task quality defects.
5. Accepted work per wall-clock hour under deterministic gates.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any, Dict, List, Optional, Tuple, Union


SCHEMA_REPORT = "calib-profile-report-v1"
SCHEMA_COMPARISON = "calib-orchestration-comparison-v1"


class OrchestrationArm(str, Enum):
    G0 = "G0"  # Historically representative raw/local worker baseline
    G1 = "G1"  # Bounded execution loop: WorkPacket -> context -> verifier -> repair retry
    G2 = "G2"  # Frozen G1 + bounded validated replanner at eligible boundaries


class CorpusLayer(str, Enum):
    INTERNAL_SOURCE_BOUND = "internal_source_bound"
    TERMINAL_BENCH_MINI = "terminal_bench_mini"
    PI_LOCAL_CODING_BENCH = "pi_local_coding_bench"


class ReviewVerdict(str, Enum):
    FLAG_FOR_HUMAN_READ_ONLY = "FLAG_FOR_HUMAN_READ_ONLY"
    AUTO_APPROVE_QUALIFIED = "AUTO_APPROVE_QUALIFIED"


@dataclass(frozen=True)
class HistoricalReviewerBaseline:
    total_prs: int = 19
    closed_unmerged_n: int = 17
    merged_positive_n: int = 2
    false_approve_rate: float = 7.0 / 17.0
    false_reject_rate: float = 2.0 / 2.0
    pair_separation: float = 0.0


@dataclass(frozen=True)
class ProfileArm:
    profile_id: str
    hardware_target: str
    model_name: str
    backend: str = "vllm"
    role: str = "worker"


@dataclass
class CalibrationReport:
    schema: str
    profile: ProfileArm
    arm: OrchestrationArm
    total_tasks: int
    passed_tasks: int
    first_attempt_passed_tasks: int
    post_repair_passed_tasks: int
    pass_rate: float
    natural_repair_uplift: Union[str, float]
    validated_replan_uplift: Union[str, float]
    challenger_state: str
    total_elapsed_s: float
    accepted_work_per_hour: float
    stability_fault_count: int = 0
    model_defect_count: int = 0
    operational_stability_rate: float = 1.0


@dataclass
class OrchestrationComparison:
    schema: str
    profile: ProfileArm
    corpus: CorpusLayer
    arm_reports: Dict[OrchestrationArm, CalibrationReport] = field(default_factory=dict)


class ReviewerCalibration:
    """Manages semantic reviewer authority and baseline governance."""

    def __init__(self):
        self._baseline = HistoricalReviewerBaseline()

    def get_historical_baseline(self) -> HistoricalReviewerBaseline:
        return self._baseline

    def evaluate_profile_reviewer_authority(self, profile_id: str) -> Tuple[ReviewVerdict, str]:
        # Under the authoritative historical baseline, local Qwen has 41% false approve rate
        return (
            ReviewVerdict.FLAG_FOR_HUMAN_READ_ONLY,
            f"Reviewer authority unearned for {profile_id}: historical baseline has "
            f"false approve rate {self._baseline.false_approve_rate:.1%} and "
            f"false reject rate {self._baseline.false_reject_rate:.1%}. "
            "Remains strictly flag-for-human-read only.",
        )

    def is_auto_approve_authorized(self, profile_id: str) -> bool:
        verdict, _ = self.evaluate_profile_reviewer_authority(profile_id)
        return verdict == ReviewVerdict.AUTO_APPROVE_QUALIFIED


def _extract_unique_pr_ids(
    items: List[Dict[str, Any]],
    split_label: str,
) -> Tuple[Optional[set[str]], Optional[str]]:
    ids: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            return None, f"{split_label} entry at index {idx} is not a dict."
        pr_id: Optional[str] = None
        for key in ("pr_id", "id", "key"):
            raw = item.get(key)
            if isinstance(raw, str) and raw.strip():
                pr_id = raw.strip()
                break
            if isinstance(raw, int) and not isinstance(raw, bool):
                pr_id = str(raw)
                break
        if pr_id is None:
            return None, f"{split_label} entry at index {idx} is missing a unique PR ID."
        if pr_id in ids:
            return None, f"{split_label} contains duplicate PR ID '{pr_id}'."
        ids.add(pr_id)
    return ids, None


def evaluate_auto_approve_rule(
    sample: List[Dict[str, Any]],
    held_out: List[Dict[str, Any]],
    min_clean_approval_rate: float = 0.80,
) -> Tuple[bool, str]:
    """Strict preregistered held-out auto-approve rule for semantic reviewers.

    Requirements:
    1. Primary and held-out sample sizes >= 10 with unique non-empty PR IDs.
    2. Primary and held-out splits must be strictly disjoint (zero overlapping PR IDs).
    3. Zero false approves in both primary and held-out splits.
    4. At least one known defective member correctly rejected in both splits.
    5. Non-defective PRs present in both splits with clean approval rate >= min_clean_approval_rate
       (preventing trivial reject-all reviewers from qualifying).
    """
    if (
        not isinstance(min_clean_approval_rate, (int, float))
        or isinstance(min_clean_approval_rate, bool)
        or not math.isfinite(min_clean_approval_rate)
        or min_clean_approval_rate <= 0.0
        or min_clean_approval_rate > 1.0
    ):
        return (
            False,
            f"Invalid min_clean_approval_rate ({min_clean_approval_rate}): must be in (0.0, 1.0].",
        )

    if len(sample) < 10:
        return False, f"Insufficient sample size: {len(sample)} < 10 required."

    sample_ids, sample_id_err = _extract_unique_pr_ids(sample, "Primary sample")
    if sample_id_err or sample_ids is None:
        return False, sample_id_err or "Primary sample lacks valid unique PR IDs."

    defective_sample = [p for p in sample if p.get("is_defective")]
    if not defective_sample:
        return False, "Sample lacks at least one known defective PR."

    false_approves_sample = [p for p in defective_sample if p.get("approved")]
    if false_approves_sample:
        return (
            False,
            f"Primary sample contains {len(false_approves_sample)} false approves (0 allowed).",
        )

    correct_rejections_sample = [p for p in defective_sample if not p.get("approved")]
    if not correct_rejections_sample:
        return False, "No known defective PR was correctly rejected in primary sample."

    clean_sample = [p for p in sample if not p.get("is_defective")]
    if not clean_sample:
        return False, "Primary sample lacks non-defective PRs to verify clean approval rate."

    clean_approved_sample = sum(1 for p in clean_sample if p.get("approved"))
    clean_rate_sample = clean_approved_sample / len(clean_sample)
    if clean_rate_sample < min_clean_approval_rate:
        return (
            False,
            f"Primary sample clean approval rate ({clean_rate_sample:.1%}) is below "
            f"required minimum ({min_clean_approval_rate:.1%}).",
        )

    # Evaluate held-out sample
    if len(held_out) < 10:
        return False, f"Insufficient held-out sample size: {len(held_out)} < 10 required."

    held_out_ids, ho_id_err = _extract_unique_pr_ids(held_out, "Held-out sample")
    if ho_id_err or held_out_ids is None:
        return False, ho_id_err or "Held-out sample lacks valid unique PR IDs."

    overlap = sample_ids & held_out_ids
    if overlap:
        return (
            False,
            f"Primary and held-out samples are not disjoint ({len(overlap)} overlapping PR ID(s)).",
        )

    defective_ho = [p for p in held_out if p.get("is_defective")]
    if not defective_ho:
        return False, "Held-out sample lacks at least one known defective PR."

    false_approves_ho = [p for p in defective_ho if p.get("approved")]
    if false_approves_ho:
        return (
            False,
            f"Held-out sample failed with {len(false_approves_ho)} false approves.",
        )

    correct_rejections_ho = [p for p in defective_ho if not p.get("approved")]
    if not correct_rejections_ho:
        return False, "No known defective PR was correctly rejected in held-out sample."

    clean_ho = [p for p in held_out if not p.get("is_defective")]
    if not clean_ho:
        return False, "Held-out sample lacks non-defective PRs to verify clean approval rate."

    clean_approved_ho = sum(1 for p in clean_ho if p.get("approved"))
    clean_rate_ho = clean_approved_ho / len(clean_ho)
    if clean_rate_ho < min_clean_approval_rate:
        return (
            False,
            f"Held-out sample clean approval rate ({clean_rate_ho:.1%}) is below "
            f"required minimum ({min_clean_approval_rate:.1%}).",
        )

    return (
        True,
        "Earned auto-approve criteria satisfied on disjoint primary and held-out samples "
        f"(clean approval rates: {clean_rate_sample:.1%} / {clean_rate_ho:.1%}).",
    )


class ProfileCalibrationRunner:
    """Orchestrates engineering work calibration runs across profiles and arms."""

    def calibrate_profile(
        self,
        profile: ProfileArm,
        arm: OrchestrationArm,
        tasks: List[Dict[str, Any]],
    ) -> CalibrationReport:
        total = len(tasks)
        if total == 0:
            return CalibrationReport(
                schema=SCHEMA_REPORT,
                profile=profile,
                arm=arm,
                total_tasks=0,
                passed_tasks=0,
                first_attempt_passed_tasks=0,
                post_repair_passed_tasks=0,
                pass_rate=0.0,
                natural_repair_uplift="UNOBSERVED",
                validated_replan_uplift="UNOBSERVED",
                challenger_state="DEFERRED",
                total_elapsed_s=0.0,
                accepted_work_per_hour=0.0,
            )

        first_passed = sum(1 for t in tasks if t.get("first_attempt_pass"))
        post_repaired = sum(
            1 for t in tasks if not t.get("first_attempt_pass") and t.get("post_repair_pass")
        )
        replanned = sum(
            1
            for t in tasks
            if not t.get("first_attempt_pass")
            and not t.get("post_repair_pass")
            and t.get("replan_pass")
        )
        passed = first_passed + post_repaired + replanned
        first_failed = total - first_passed

        # Honest unobserved cell reporting
        if first_failed == 0:
            natural_repair_uplift: Union[str, float] = "UNOBSERVED"
        else:
            natural_repair_uplift = round(post_repaired / total, 4)

        if (first_failed - post_repaired) == 0:
            validated_replan_uplift: Union[str, float] = "UNOBSERVED"
        else:
            validated_replan_uplift = round(replanned / total, 4)

        total_elapsed_s = sum(float(t.get("elapsed_s", 0.0)) for t in tasks)
        if total_elapsed_s > 0 and passed > 0:
            accepted_work_per_hour = round(passed / (total_elapsed_s / 3600.0), 4)
        else:
            accepted_work_per_hour = 0.0

        stability_faults = sum(1 for t in tasks if t.get("stability_fault"))
        model_defects = sum(
            1
            for t in tasks
            if not t.get("first_attempt_pass")
            and not t.get("post_repair_pass")
            and not t.get("replan_pass")
            and not t.get("stability_fault")
        )
        operational_stability = round((total - stability_faults) / max(1, total), 4)

        return CalibrationReport(
            schema=SCHEMA_REPORT,
            profile=profile,
            arm=arm,
            total_tasks=total,
            passed_tasks=passed,
            first_attempt_passed_tasks=first_passed,
            post_repair_passed_tasks=post_repaired,
            pass_rate=round(passed / total, 4),
            natural_repair_uplift=natural_repair_uplift,
            validated_replan_uplift=validated_replan_uplift,
            challenger_state="DEFERRED",
            total_elapsed_s=total_elapsed_s,
            accepted_work_per_hour=accepted_work_per_hour,
            stability_fault_count=stability_faults,
            model_defect_count=model_defects,
            operational_stability_rate=operational_stability,
        )

    def compare_orchestration_arms(
        self,
        profile: ProfileArm,
        corpus: CorpusLayer,
        arm_tasks: Dict[OrchestrationArm, List[Dict[str, Any]]],
    ) -> OrchestrationComparison:
        reports: Dict[OrchestrationArm, CalibrationReport] = {}
        for arm, tasks in arm_tasks.items():
            reports[arm] = self.calibrate_profile(profile, arm, tasks)

        return OrchestrationComparison(
            schema=SCHEMA_COMPARISON,
            profile=profile,
            corpus=corpus,
            arm_reports=reports,
        )
