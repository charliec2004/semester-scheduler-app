from __future__ import annotations

from collections import defaultdict
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Set
import threading

from ortools.sat.python import cp_model

from scheduler.config import (
    COLLABORATION_MINIMUM_HOURS,
    DAY_NAMES,
    DAY_END_MINUTES,
    DEFAULT_SOLVER_MAX_TIME,
    DEPARTMENT_UNITS_PER_HOUR,
    DEPARTMENT_HOUR_THRESHOLD,
    DEPARTMENT_LARGE_DEVIATION_PENALTY,
    DEPARTMENT_SCARCITY_BASE_WEIGHT,
    EMPLOYEE_LARGE_DEVIATION_PENALTY,
    FAVORED_MIN_SLOTS,
    FAVORED_MAX_SLOTS,
    FAVORED_HOURS_BONUS_WEIGHT,
    FAVORED_EMPLOYEE_DEPT_BONUS,
    FAVOR_TARGET_MULTIPLIER,
    FRONT_DESK_COVERAGE_WEIGHT,
    FRONT_DESK_ROLE,
    LARGE_DEVIATION_SLOT_THRESHOLD,
    MAX_SLOTS,
    MIN_FRONT_DESK_SLOTS,
    MIN_SLOTS,
    OBJECTIVE_WEIGHTS,
    ObjectiveWeights,
    SHIFT_LENGTH_DAILY_COST,
    SLOT_NAMES,
    T_SLOTS,
    YEAR_TARGET_MULTIPLIERS,
    TRAINING_MIN_SLOTS,
    TRAINING_OVERLAP_WEIGHT,
    TRAINING_TARGET_FRACTION,
    TRAINING_OVERLAP_BONUS,
    FAVOR_DEPARTMENT_TARGET_MULTIPLIER,
    FAVORED_DEPARTMENT_FOCUSED_BONUS,
    FAVORED_DEPARTMENT_DUAL_PENALTY,
    FAVORED_FRONT_DESK_DEPT_BONUS,
    TARGET_HARD_DELTA_HOURS,
    TIME_SLOT_STARTS,
    TIMESET_BONUS_WEIGHT,
    UNIVERSAL_WEEKLY_HOUR_CAP,
    hours_to_slots,
    legacy_per_slot_weight,
    slots_to_hours,
)
from scheduler.data_access.department_loader import load_department_requirements
from scheduler.data_access.staff_loader import load_staff_data
from scheduler.domain.models import (
    EqualityRequest,
    FavoredDepartment,
    FavoredEmployeeDepartment,
    FavoredFrontDeskDepartment,
    ShiftTimePreference,
    TimesetRequest,
    TrainingRequest,
    normalize_department_name,
)
from scheduler.reporting.console import print_schedule
from scheduler.reporting.export import export_schedule_to_excel, export_formatted_schedule


def _minimum_shift_slots(
    *,
    is_favored: bool,
    enforce_favored_two_hour_minimum: bool,
    standard_min_slots: int,
    favored_min_slots: int,
) -> int:
    if is_favored and not enforce_favored_two_hour_minimum:
        return favored_min_slots
    return standard_min_slots


def _minimum_department_block_slots(
    *,
    is_favored: bool,
    enforce_favored_two_hour_minimum: bool,
    standard_min_slots: int,
    favored_min_slots: int,
) -> int:
    return _minimum_shift_slots(
        is_favored=is_favored,
        enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
        standard_min_slots=standard_min_slots,
        favored_min_slots=favored_min_slots,
    )


def _preferred_shift_slots(max_shift_slots: int) -> int:
    return min(hours_to_slots(4), max_shift_slots)


def _shift_length_day_score(day_slots: int, *, preferred_slots: int) -> int:
    if day_slots <= 0:
        return 0
    return day_slots - SHIFT_LENGTH_DAILY_COST - abs(day_slots - preferred_slots)


def _contiguous_runs(sorted_slots: list[int]) -> list[tuple[int, int]]:
    """Return maximal contiguous inclusive (start, end) ranges from sorted slot indices."""
    if not sorted_slots:
        return []
    runs: list[tuple[int, int]] = []
    run_start = prev = sorted_slots[0]
    for s in sorted_slots[1:]:
        if s == prev + 1:
            prev = s
        else:
            runs.append((run_start, prev))
            run_start = prev = s
    runs.append((run_start, prev))
    return runs


def _create_run_slot_vars(
    model: cp_model.CpModel,
    runs: list[tuple[int, int]],
    *,
    min_len: int,
    max_blocks: int,
    name_fn,
) -> dict[int, cp_model.IntVar]:
    """Create BoolVars for slots in contiguous runs, collapsing guaranteed-equal middle slots.

    When max_blocks == 1 and a run [a, b] has length < 2 * min_len, every valid block
    inside [a, b] covers every slot in [b - min_len + 1, a + min_len - 1], so those
    slots are identically equal and share a single BoolVar.
    """
    slot_vars: dict[int, cp_model.IntVar] = {}
    effective_min = max(1, min_len)
    for a, b in runs:
        if max_blocks == 1 and effective_min > 1:
            mid_lo = b - effective_min + 1
            mid_hi = a + effective_min - 1
        else:
            mid_lo = 1
            mid_hi = 0
        mid_var: cp_model.IntVar | None = None
        for t in range(a, b + 1):
            if mid_lo <= t <= mid_hi:
                if mid_var is None:
                    mid_var = model.new_bool_var(name_fn(t))
                slot_vars[t] = mid_var
            else:
                slot_vars[t] = model.new_bool_var(name_fn(t))
    return slot_vars


def _add_contiguous_block_constraints(
    model: cp_model.CpModel,
    slot_vars: dict[int, cp_model.IntVar],
    runs: list[tuple[int, int]],
    *,
    min_len: int,
    max_len: int | None,
    max_blocks: int,
    prefix: str,
    forced_active: bool = False,
) -> cp_model.IntVar | int:
    """Enforce contiguity and [min_len, max_len] block bounds using start indicators only.

    Returns a BoolVar (or constant 1 if forced_active) that is 1 iff at least one slot is active.
    """
    start_vars: list[cp_model.IntVar] = []
    effective_min = max(1, min_len)

    if max_blocks == 1:
        for a, b in runs:
            last_valid_start = b - effective_min + 1
            # First slot of a contiguous run starts a block iff it is active.
            s_a = slot_vars[a]
            start_vars.append(s_a)
            if effective_min > 1:
                min_target = slot_vars[a + effective_min - 1]
                if min_target is not s_a:
                    model.add_implication(s_a, min_target)
            if max_len is not None and a + max_len <= b:
                model.add_bool_or([s_a.Not(), slot_vars[a + max_len].Not()])

            for t in range(a + 1, b + 1):
                x_curr = slot_vars[t]
                x_prev = slot_vars[t - 1]
                if t <= last_valid_start:
                    s_t = model.new_bool_var(f"{prefix}_start[{t}]")
                    # Exact equivalence: s_t <=> (x_curr AND NOT x_prev)
                    model.add_implication(s_t, x_curr)
                    model.add_implication(s_t, x_prev.Not())
                    model.add_bool_or([s_t, x_curr.Not(), x_prev])
                    start_vars.append(s_t)
                    if effective_min > 1:
                        min_target = slot_vars[t + effective_min - 1]
                        if min_target is not s_t:
                            model.add_implication(s_t, min_target)
                    if max_len is not None and t + max_len <= b:
                        model.add_bool_or([s_t.Not(), slot_vars[t + max_len].Not()])
                elif x_curr is not x_prev:
                    # Fewer than min_len slots remain in this run, so a new block cannot start here.
                    model.add_implication(x_curr, x_prev)

        if forced_active:
            active: cp_model.IntVar | int = 1
            model.add_exactly_one(start_vars)
        elif len(start_vars) == 1:
            active = start_vars[0]
        else:
            active = model.new_bool_var(f"{prefix}_active")
            model.add_exactly_one([active.Not(), *start_vars])

        # Tightening linear bounds for LP relaxation (implied by the clauses above)
        total_expr = sum(slot_vars.values())
        if effective_min > 1:
            model.add(total_expr >= effective_min * active)
        if max_len is not None and len(slot_vars) > max_len:
            model.add(total_expr <= max_len * active)
        return active

    # Multi-block case (split shifts caused by non-contiguous forced timesets)
    for a, b in runs:
        start_vars.append(slot_vars[a])
        for t in range(a + 1, b + 1):
            x_curr = slot_vars[t]
            x_prev = slot_vars[t - 1]
            s_t = model.new_bool_var(f"{prefix}_start[{t}]")
            model.add_implication(s_t, x_curr)
            model.add_implication(s_t, x_prev.Not())
            model.add_bool_or([s_t, x_curr.Not(), x_prev])
            start_vars.append(s_t)

    model.add(sum(start_vars) <= max_blocks)
    if max_len is not None and len(slot_vars) > max_len:
        model.add(sum(slot_vars.values()) <= max_len)
    return 1 if forced_active else model.new_bool_var(f"{prefix}_active")


def _build_coarse_grid_model(built: dict[str, Any], *, step: int) -> cp_model.CpModel:
    """Clone the CP-SAT model and tie adjacent non-forced slots within each `step`-slot bucket.

    Every feasible solution of the resulting coarse-grid model is a valid feasible solution
    of the full 10-minute model with identical variable indices.
    """
    model: cp_model.CpModel = built["model"]
    warm = cp_model.CpModel()
    warm.Proto().CopyFrom(model.Proto())

    work = built["work"]
    assign = built["assign"]
    work_runs = built["work_runs"]
    role_runs = built["role_runs"]
    forced_assignments = built["forced_assignments"]

    forced_roles_at_slot: dict[tuple[str, str, int], set[str]] = {}
    for (e, d, t, r) in forced_assignments:
        forced_roles_at_slot.setdefault((e, d, t), set()).add(r)

    warm_csts = warm.Proto().constraints
    seen_pairs: set[tuple[int, int]] = set()

    def tie(idx1: int, idx2: int) -> None:
        if idx1 == idx2:
            return
        pair = (idx1, idx2) if idx1 < idx2 else (idx2, idx1)
        if pair in seen_pairs:
            return
        seen_pairs.add(pair)
        cst = warm_csts.add()
        cst.linear.vars.extend([idx1, idx2])
        cst.linear.coeffs.extend([1, -1])
        cst.linear.domain.extend([0, 0])

    for (e, d), runs in work_runs.items():
        for a, b in runs:
            for t in range(a + 1, b + 1):
                if t % step != 0 and forced_roles_at_slot.get((e, d, t)) == forced_roles_at_slot.get((e, d, t - 1)):
                    tie(work[(e, d, t)].index, work[(e, d, t - 1)].index)

    for (e, d, r), runs in role_runs.items():
        for a, b in runs:
            for t in range(a + 1, b + 1):
                if t % step != 0 and ((e, d, t, r) in forced_assignments) == ((e, d, t - 1, r) in forced_assignments):
                    tie(assign[(e, d, t, r)].index, assign[(e, d, t - 1, r)].index)

    return warm


class _WarmStartStopCallback(cp_model.CpSolverSolutionCallback):
    """Stop warm-start optimization once a feasible solution is found past `soft_limit` seconds."""

    def __init__(self, soft_limit: float) -> None:
        super().__init__()
        self._soft_limit = soft_limit

    def on_solution_callback(self) -> None:
        if self.wall_time >= self._soft_limit:
            self.stop_search()


def _apply_coarse_grid_warm_start(
    built: dict[str, Any],
    *,
    solver_max_time: float,
    num_workers: int | None,
    effective_workers: int,
) -> tuple[float, bool]:
    """Try a fast coarse-grid (60m, fallback 30m) solve to populate `model.solution_hint`.

    Returns `(elapsed_seconds, found_hint)`.
    """
    model: cp_model.CpModel = built["model"]
    if solver_max_time < 5 or len(model.Proto().variables) < 2000:
        return 0.0, False

    t0 = time.perf_counter()
    hard_budget = min(5.0 if effective_workers == 1 else 3.5, solver_max_time * 0.30)
    soft_budget = min(2.5, hard_budget)
    found_hint = False

    for step in (6, 3):
        elapsed = time.perf_counter() - t0
        rem = hard_budget - elapsed
        if rem < 0.3:
            break

        warm_model = _build_coarse_grid_model(built, step=step)
        warm_solver = cp_model.CpSolver()
        warm_solver.parameters.max_time_in_seconds = rem
        warm_solver.parameters.cp_model_probing_level = 0
        warm_solver.parameters.linearization_level = 0
        warm_workers = min(effective_workers, 4) if effective_workers > 1 else 1
        warm_solver.parameters.num_workers = warm_workers
        if warm_workers == 1:
            warm_solver.parameters.interleave_search = True
            warm_solver.parameters.interleave_batch_size = 4
            warm_solver.parameters.subsolvers.extend(["no_lp", "core"])
            warm_solver.parameters.use_lns = True

        cb = _WarmStartStopCallback(soft_limit=min(soft_budget, rem))
        warm_status = warm_solver.solve(warm_model, cb)
        if warm_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            sol = list(warm_solver.response_proto.solution)
            hint = model.Proto().solution_hint
            hint.Clear()
            hint.vars.extend(range(len(sol)))
            hint.values.extend(sol)
            found_hint = True
            break
        if warm_status != cp_model.INFEASIBLE:
            break

    return time.perf_counter() - t0, found_hint


def _configure_main_solver_parameters(
    solver: cp_model.CpSolver,
    *,
    model: cp_model.CpModel,
    time_limit: float,
    num_workers: int | None,
    effective_workers: int,
) -> None:
    """Configure CP-SAT parameters for fast presolve and strong primal/dual search."""
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.cp_model_probing_level = 0
    if num_workers is not None and num_workers > 0:
        solver.parameters.num_workers = num_workers
    if effective_workers == 1 and len(model.Proto().variables) >= 500:
        solver.parameters.interleave_search = True
        solver.parameters.interleave_batch_size = 4
        if len(model.Proto().solution_hint.vars) > 0:
            solver.parameters.subsolvers.extend(["core"])
        else:
            solver.parameters.subsolvers.extend(["no_lp", "core"])
        solver.parameters.use_lns = True
    elif effective_workers >= 6 and len(model.Proto().variables) >= 2000:
        # Free two redundant LP workers so more cores drive LNS and peak RSS stays lower.
        solver.parameters.ignore_subsolvers.extend(["quick_restart", "reduced_costs"])


def _build_scheduling_model(
    staff_csv: Path,
    requirements_csv: Path,
    favored_employees: dict[str, float] | None = None,
    training_requests: List[TrainingRequest] | None = None,
    favored_departments: dict[str, float] | None = None,
    favored_frontdesk_departments: dict[str, float] | None = None,
    timeset_requests: List[TimesetRequest] | None = None,
    favored_employee_depts: List[FavoredEmployeeDepartment] | None = None,
    shift_time_preferences: List["ShiftTimePreference"] | None = None,
    equality_requests: List[EqualityRequest] | None = None,
    front_desk_enabled: bool = True,
    enforce_min_dept_block: bool = True,
    enforce_favored_two_hour_minimum: bool = True,
    min_slots_override: int | None = None,
    max_slots_override: int | None = None,
    front_desk_weight_override: int | None = None,
    dept_target_weight_override: int | None = None,
    target_adherence_weight_override: int | None = None,
    collab_weight_override: int | None = None,
    shift_length_weight_override: int | None = None,
    favor_emp_dept_weight_override: int | None = None,
    dept_hour_threshold_override: int | None = None,
    target_hard_delta_override: int | None = None,
    weekly_hour_cap_override: float | None = None,
    office_coverage_weight_override: int | None = None,
    single_coverage_weight_override: int | None = None,
    department_spread_weight_override: int | None = None,
    department_day_coverage_weight_override: float | None = None,
    shift_time_pref_weight_override: int | None = None,
    favored_student_daily_max_hours_override: float | None = None,
    favored_student_min_shift_hours_override: float | None = None,
    favored_student_target_priority_override: float | None = None,
    favored_student_fill_bonus_override: int | None = None,
    underclassmen_front_desk_weight_override: float | None = None,
    department_total_weight_override: float | None = None,
    equality_weight_override: int | None = None,
    travel_buffer_minutes_override: int | None = None,
    default_weekly_max_hours_override: float | None = None,
    default_target_hours_override: float | None = None,
    training_min_hours_override: float | None = None,
    training_overlap_target_percent_override: float | None = None,
    training_overlap_weight_override: int | None = None,
    training_overlap_bonus_override: int | None = None,
    collaboration_min_career_education_hours_override: float | None = None,
    collaboration_min_marketing_hours_override: float | None = None,
    collaboration_min_employer_engagement_hours_override: float | None = None,
    collaboration_min_events_hours_override: float | None = None,
    collaboration_min_data_systems_hours_override: float | None = None,
    favored_department_target_multiplier_override: float | None = None,
    favored_department_focused_bonus_override: int | None = None,
    favored_department_dual_penalty_override: int | None = None,
    favored_frontdesk_dept_bonus_override: int | None = None,
    timeset_bonus_weight_override: int | None = None,
    department_scarcity_weight_override: int | None = None,
    large_deviation_threshold_hours_override: float | None = None,
    employee_large_deviation_penalty_override: int | None = None,
    department_large_deviation_penalty_override: int | None = None,
    year1_target_multiplier_override: float | None = None,
    year2_target_multiplier_override: float | None = None,
    year3_target_multiplier_override: float | None = None,
    year4_target_multiplier_override: float | None = None,
) -> dict[str, Any]:
    """Build the CP-SAT scheduling model and return model + metadata."""
    
    # Apply settings overrides (or use config defaults)
    MIN_SLOTS_LOCAL = min_slots_override if min_slots_override is not None else MIN_SLOTS
    MAX_SLOTS_LOCAL = max_slots_override if max_slots_override is not None else MAX_SLOTS
    FRONT_DESK_COVERAGE_WEIGHT_LOCAL = front_desk_weight_override if front_desk_weight_override is not None else FRONT_DESK_COVERAGE_WEIGHT
    DEPARTMENT_HOUR_THRESHOLD_LOCAL = dept_hour_threshold_override if dept_hour_threshold_override is not None else DEPARTMENT_HOUR_THRESHOLD
    TARGET_HARD_DELTA_HOURS_LOCAL = target_hard_delta_override if target_hard_delta_override is not None else TARGET_HARD_DELTA_HOURS
    FAVORED_EMPLOYEE_DEPT_BONUS_LOCAL = favor_emp_dept_weight_override if favor_emp_dept_weight_override is not None else FAVORED_EMPLOYEE_DEPT_BONUS
    UNIVERSAL_WEEKLY_HOUR_CAP_LOCAL = weekly_hour_cap_override if weekly_hour_cap_override is not None else UNIVERSAL_WEEKLY_HOUR_CAP
    FAVORED_MIN_SLOTS_LOCAL = (
        hours_to_slots(favored_student_min_shift_hours_override)
        if favored_student_min_shift_hours_override is not None
        else FAVORED_MIN_SLOTS
    )
    if FAVORED_MIN_SLOTS_LOCAL <= 0:
        raise ValueError(
            "--favored-student-min-shift-hours must be greater than 0 (at least one 10-minute slot)."
        )
    FAVORED_MAX_SLOTS_LOCAL = (
        hours_to_slots(favored_student_daily_max_hours_override)
        if favored_student_daily_max_hours_override is not None
        else FAVORED_MAX_SLOTS
    )
    FAVOR_TARGET_MULTIPLIER_LOCAL = (
        favored_student_target_priority_override
        if favored_student_target_priority_override is not None
        else FAVOR_TARGET_MULTIPLIER
    )
    FAVORED_HOURS_BONUS_WEIGHT_LOCAL = (
        favored_student_fill_bonus_override
        if favored_student_fill_bonus_override is not None
        else FAVORED_HOURS_BONUS_WEIGHT
    )
    TRAVEL_BUFFER_SLOTS_LOCAL = (
        hours_to_slots(travel_buffer_minutes_override / 60)
        if travel_buffer_minutes_override is not None
        else 1
    )
    TRAINING_TARGET_FRACTION_LOCAL = (
        training_overlap_target_percent_override / 100
        if training_overlap_target_percent_override is not None
        else TRAINING_TARGET_FRACTION
    )
    DEFAULT_WEEKLY_MAX_HOURS_LOCAL = (
        default_weekly_max_hours_override
        if default_weekly_max_hours_override is not None
        else 40
    )
    DEFAULT_TARGET_HOURS_LOCAL = (
        default_target_hours_override
        if default_target_hours_override is not None
        else 11
    )
    TRAINING_MIN_SLOTS_LOCAL = (
        hours_to_slots(training_min_hours_override)
        if training_min_hours_override is not None
        else TRAINING_MIN_SLOTS
    )
    TRAINING_OVERLAP_WEIGHT_LOCAL = (
        training_overlap_weight_override
        if training_overlap_weight_override is not None
        else TRAINING_OVERLAP_WEIGHT
    )
    TRAINING_OVERLAP_BONUS_LOCAL = (
        training_overlap_bonus_override
        if training_overlap_bonus_override is not None
        else TRAINING_OVERLAP_BONUS
    )
    TIMESET_BONUS_WEIGHT_LOCAL = (
        timeset_bonus_weight_override
        if timeset_bonus_weight_override is not None
        else TIMESET_BONUS_WEIGHT
    )
    LARGE_DEVIATION_SLOT_THRESHOLD_LOCAL = (
        hours_to_slots(large_deviation_threshold_hours_override)
        if large_deviation_threshold_hours_override is not None
        else LARGE_DEVIATION_SLOT_THRESHOLD
    )
    EMPLOYEE_LARGE_DEVIATION_PENALTY_LOCAL = (
        employee_large_deviation_penalty_override
        if employee_large_deviation_penalty_override is not None
        else EMPLOYEE_LARGE_DEVIATION_PENALTY
    )
    DEPARTMENT_LARGE_DEVIATION_PENALTY_LOCAL = (
        department_large_deviation_penalty_override
        if department_large_deviation_penalty_override is not None
        else DEPARTMENT_LARGE_DEVIATION_PENALTY
    )
    YEAR_TARGET_MULTIPLIERS_LOCAL = {
        1: year1_target_multiplier_override if year1_target_multiplier_override is not None else YEAR_TARGET_MULTIPLIERS.get(1, 1.0),
        2: year2_target_multiplier_override if year2_target_multiplier_override is not None else YEAR_TARGET_MULTIPLIERS.get(2, 1.0),
        3: year3_target_multiplier_override if year3_target_multiplier_override is not None else YEAR_TARGET_MULTIPLIERS.get(3, 1.0),
        4: year4_target_multiplier_override if year4_target_multiplier_override is not None else YEAR_TARGET_MULTIPLIERS.get(4, 1.0),
    }
    SHIFT_PREF_BONUS_WEIGHT_LOCAL = (
        shift_time_pref_weight_override
        if shift_time_pref_weight_override is not None
        else legacy_per_slot_weight(15)
    )
    EQUALITY_WEIGHT_LOCAL = (
        equality_weight_override
        if equality_weight_override is not None
        else legacy_per_slot_weight(200)
    )
    COLLABORATION_MINIMUM_HOURS_LOCAL = {
        "career_education": collaboration_min_career_education_hours_override
        if collaboration_min_career_education_hours_override is not None
        else COLLABORATION_MINIMUM_HOURS.get("career_education", 0),
        "marketing": collaboration_min_marketing_hours_override
        if collaboration_min_marketing_hours_override is not None
        else COLLABORATION_MINIMUM_HOURS.get("marketing", 0),
        "employer_engagement": collaboration_min_employer_engagement_hours_override
        if collaboration_min_employer_engagement_hours_override is not None
        else COLLABORATION_MINIMUM_HOURS.get("employer_engagement", 0),
        "events": collaboration_min_events_hours_override
        if collaboration_min_events_hours_override is not None
        else COLLABORATION_MINIMUM_HOURS.get("events", 0),
        "data_systems": collaboration_min_data_systems_hours_override
        if collaboration_min_data_systems_hours_override is not None
        else COLLABORATION_MINIMUM_HOURS.get("data_systems", 0),
    }
    FAVOR_DEPARTMENT_TARGET_MULTIPLIER_LOCAL = (
        favored_department_target_multiplier_override
        if favored_department_target_multiplier_override is not None
        else FAVOR_DEPARTMENT_TARGET_MULTIPLIER
    )
    FAVORED_DEPARTMENT_FOCUSED_BONUS_LOCAL = (
        favored_department_focused_bonus_override
        if favored_department_focused_bonus_override is not None
        else FAVORED_DEPARTMENT_FOCUSED_BONUS
    )
    FAVORED_DEPARTMENT_DUAL_PENALTY_LOCAL = (
        favored_department_dual_penalty_override
        if favored_department_dual_penalty_override is not None
        else FAVORED_DEPARTMENT_DUAL_PENALTY
    )
    FAVORED_FRONT_DESK_DEPT_BONUS_LOCAL = (
        favored_frontdesk_dept_bonus_override
        if favored_frontdesk_dept_bonus_override is not None
        else FAVORED_FRONT_DESK_DEPT_BONUS
    )
    
    # Build custom objective weights with overrides
    objective_weights = ObjectiveWeights(
        department_target=dept_target_weight_override if dept_target_weight_override is not None else OBJECTIVE_WEIGHTS.department_target,
        collaborative_hours=collab_weight_override if collab_weight_override is not None else OBJECTIVE_WEIGHTS.collaborative_hours,
        office_coverage=office_coverage_weight_override if office_coverage_weight_override is not None else OBJECTIVE_WEIGHTS.office_coverage,
        single_coverage=single_coverage_weight_override if single_coverage_weight_override is not None else OBJECTIVE_WEIGHTS.single_coverage,
        target_adherence=target_adherence_weight_override if target_adherence_weight_override is not None else OBJECTIVE_WEIGHTS.target_adherence,
        department_spread=department_spread_weight_override if department_spread_weight_override is not None else OBJECTIVE_WEIGHTS.department_spread,
        shift_length=shift_length_weight_override if shift_length_weight_override is not None else OBJECTIVE_WEIGHTS.shift_length,
        department_day_coverage=department_day_coverage_weight_override if department_day_coverage_weight_override is not None else OBJECTIVE_WEIGHTS.department_day_coverage,
        department_scarcity=department_scarcity_weight_override if department_scarcity_weight_override is not None else OBJECTIVE_WEIGHTS.department_scarcity,
        underclassmen_front_desk=underclassmen_front_desk_weight_override if underclassmen_front_desk_weight_override is not None else OBJECTIVE_WEIGHTS.underclassmen_front_desk,
        morning_preference=OBJECTIVE_WEIGHTS.morning_preference,
        department_total=department_total_weight_override if department_total_weight_override is not None else OBJECTIVE_WEIGHTS.department_total,
    )

    front_desk_enabled = bool(front_desk_enabled)
    staff_data = load_staff_data(
        staff_csv,
        travel_buffer_slots=TRAVEL_BUFFER_SLOTS_LOCAL,
        front_desk_enabled=front_desk_enabled,
    )
    department_requirements = load_department_requirements(requirements_csv)
    department_hour_targets_raw = department_requirements.targets
    department_max_hours_raw = department_requirements.max_hours
    if not front_desk_enabled and FRONT_DESK_ROLE in department_hour_targets_raw:
        raise ValueError(
            "Front Desk is disabled, so the department requirements CSV cannot include a Front Desk row.\n"
            "  Fix: Remove the Front Desk row from the department CSV or re-enable Front Desk in the app."
        )
    # Normalize favored employees: lowercase name -> multiplier
    favored_employees_normalized: dict[str, float] = {
        emp.strip().lower(): mult 
        for emp, mult in (favored_employees or {}).items() 
        if str(emp).strip()
    }
    training_requests = training_requests or []
    favored_departments = favored_departments or {}
    favored_frontdesk_departments = favored_frontdesk_departments or {}
    timeset_requests = timeset_requests or []
    shift_time_preferences = shift_time_preferences or []
    equality_requests = equality_requests or []
    
    # ============================================================================
    # STEP 1: INITIALIZE THE CONSTRAINT PROGRAMMING MODEL
    # ============================================================================
    
    model = cp_model.CpModel()
    
    
    # ============================================================================
    # STEP 2: DEFINE THE PROBLEM DOMAIN
    # ============================================================================
    
    employees: List[str] = staff_data.employees
    qual: Dict[str, Set[str]] = {
        employee: set(roles)
        for employee, roles in staff_data.qual.items()
    }
    weekly_hour_limits = {emp: float(hours) for emp, hours in staff_data.weekly_hour_limits.items()}
    target_weekly_hours = {emp: float(hours) for emp, hours in staff_data.target_weekly_hours.items()}
    employee_year = {emp: int(year) for emp, year in staff_data.employee_year.items()}
    unavailable: Dict[str, Dict[str, List[int]]] = staff_data.unavailable
    
    days = DAY_NAMES[:]
    roles = list(staff_data.roles)
    if front_desk_enabled:
        if FRONT_DESK_ROLE not in roles:
            raise ValueError(f"Role '{FRONT_DESK_ROLE}' is required but missing from staff data.")
        roles = [FRONT_DESK_ROLE] + [role for role in roles if role != FRONT_DESK_ROLE]
    else:
        roles = [role for role in roles if role != FRONT_DESK_ROLE]
        qual = {
            employee: {role for role in role_set if role != FRONT_DESK_ROLE}
            for employee, role_set in qual.items()
        }
    
    # Build department_roles in the order they appear in the departments CSV
    # This preserves user-defined ordering from the UI
    csv_order = department_requirements.order
    all_dept_roles = [role for role in roles if role != FRONT_DESK_ROLE]
    # Put departments in CSV order first, then any extras not in CSV
    department_roles = [r for r in csv_order if r in all_dept_roles]
    department_roles += [r for r in all_dept_roles if r not in csv_order]
    
    missing_targets = [role for role in department_roles if role not in department_hour_targets_raw]
    missing_max = [role for role in department_roles if role not in department_max_hours_raw]
    if missing_targets:
        raise ValueError(f"Department targets missing for: {', '.join(missing_targets)}")
    if missing_max:
        raise ValueError(f"Department max hours missing for: {', '.join(missing_max)}")
    extra_departments = [dept for dept in department_hour_targets_raw if dept not in roles]
    if extra_departments:
        print(f"WARNING: Ignoring department requirements with no matching role: {', '.join(extra_departments)}", file=sys.stderr)

    department_hour_targets = {
        role: float(department_hour_targets_raw[role])
        for role in department_roles
    }
    department_max_hours = {
        role: float(department_max_hours_raw[role])
        for role in department_roles
    }
    department_hour_threshold = DEPARTMENT_HOUR_THRESHOLD_LOCAL
    
    department_sizes = {
        role: sum(1 for employee in employees if role in qual[employee])
        for role in department_roles
    }
    zero_capacity_departments = [role for role, size in department_sizes.items() if size == 0]
    if zero_capacity_departments:
        raise ValueError(
            "No qualified employees found for departments: " + ", ".join(zero_capacity_departments)
        )
    
    ROLE_DISPLAY_NAMES = {
        role: " ".join(word.capitalize() for word in role.split("_"))
        for role in roles
    }
    if front_desk_enabled:
        ROLE_DISPLAY_NAMES[FRONT_DESK_ROLE] = "Front Desk"
    # Override with user's original names from CSV (preserves their capitalization)
    for normalized, original in department_requirements.display_names.items():
        if normalized in ROLE_DISPLAY_NAMES:
            ROLE_DISPLAY_NAMES[normalized] = original

    if favored_employees_normalized:
        unknown_favored = [
            name for name in favored_employees_normalized.keys() if name not in {emp.lower() for emp in employees}
        ]
        if unknown_favored:
            print(
                f"WARNING: Ignoring --favor names not found in staff data: {', '.join(sorted(unknown_favored))}",
                file=sys.stderr,
            )
    employees_lower = {emp.lower(): emp for emp in employees}
    role_lookup_lower = {normalize_department_name(role): role for role in department_roles}
    day_lookup_lower = {day.lower(): day for day in days}

    forced_assignments: Set[tuple[str, str, int, str]] = set()
    timeset_details: list[dict] = []  # Track details for diagnostics
    for req in timeset_requests:
        emp_key = req.employee.strip().lower()
        if emp_key not in employees_lower:
            raise ValueError(
                f"TIMESET ERROR: Employee '{req.employee}' not found.\n"
                f"  Available employees: {', '.join(sorted(employees)[:10])}{'...' if len(employees) > 10 else ''}\n"
                f"  Fix: Check spelling or add this employee to the Staff tab."
            )
        employee = employees_lower[emp_key]

        day_key = req.day.strip().lower()
        if day_key not in day_lookup_lower:
            raise ValueError(
                f"TIMESET ERROR: Day '{req.day}' is invalid.\n"
                f"  Valid days: {', '.join(days)}\n"
                f"  Fix: Use a valid weekday name."
            )
        day = day_lookup_lower[day_key]

        dept_key = normalize_department_name(req.department)
        if not front_desk_enabled and dept_key == FRONT_DESK_ROLE:
            raise ValueError(
                f"TIMESET ERROR: Front Desk is disabled, so timesets cannot target '{req.department}'.\n"
                f"  Fix: Re-enable Front Desk in the Departments tab or choose a department role."
            )
        if dept_key not in role_lookup_lower and dept_key != FRONT_DESK_ROLE:
            raise ValueError(
                f"TIMESET ERROR: Department '{req.department}' not found.\n"
                f"  Available departments: {', '.join(sorted(department_roles))}\n"
                f"  Fix: Check spelling or add this department to the Departments tab."
            )
        role_name = role_lookup_lower.get(dept_key, FRONT_DESK_ROLE if dept_key == FRONT_DESK_ROLE else dept_key)

        # Note: Qualification check removed - timesets can assign any employee to any department
        # The solver will create the necessary assignment variables even if the employee
        # isn't normally qualified for the role

        slots = list(range(req.start_slot, req.end_slot))
        if not slots:
            raise ValueError(
                f"TIMESET ERROR: Empty time range for {employee} on {day}.\n"
                f"  Fix: End time must be after start time."
            )

        unavailable_slots = set(unavailable.get(employee, {}).get(day, []))
        blocked = [SLOT_NAMES[t] for t in slots if t in unavailable_slots]
        if blocked:
            raise ValueError(
                f"TIMESET ERROR: {employee} is marked unavailable on {day} at: {', '.join(blocked)}.\n"
                f"  Fix: Either change their availability in the Staff tab, or choose a different time."
            )

        weekly_limit_slots = hours_to_slots(weekly_hour_limits.get(employee, 0))
        if weekly_limit_slots and len(slots) > weekly_limit_slots:
            raise ValueError(
                f"TIMESET ERROR: {employee}'s timeset requires {slots_to_hours(len(slots)):.1f} hours.\n"
                f"  Their max weekly hours is only {weekly_hour_limits[employee]:.1f}.\n"
                f"  Fix: Reduce the timeset duration or increase their max hours in the Staff tab."
            )

        # Check if employee is qualified for this role (warning only, not error)
        is_qualified = role_name in qual[employee]

        for t in slots:
            forced_assignments.add((employee, day, t, role_name))

        # Store details for diagnostics
        timeset_details.append({
            "employee": employee,
            "day": day,
            "role": role_name,
            "slots": slots,
            "slot_names": [SLOT_NAMES[t] for t in slots],
            "is_qualified": is_qualified,
        })

    # Print timeset summary
    if timeset_details:
        print(f"\nTimesets configured: {len(timeset_details)}")
        for ts in timeset_details:
            qual_note = "" if ts["is_qualified"] else " (special assignment)"
            # Get start and end times properly
            start_time = TIME_SLOT_STARTS[ts['slots'][0]]
            end_time = (
                TIME_SLOT_STARTS[ts['slots'][-1] + 1]
                if ts['slots'][-1] + 1 < len(TIME_SLOT_STARTS)
                else f"{DAY_END_MINUTES // 60:02d}:{DAY_END_MINUTES % 60:02d}"
            )
            print(f"  - {ts['employee']} -> {ts['role']} on {ts['day']} at {start_time}-{end_time}{qual_note}")

    favored_departments_normalized: Dict[str, FavoredDepartment] = {}
    for key, mult in favored_departments.items():
        dept_key = normalize_department_name(key)
        if dept_key not in role_lookup_lower:
            raise ValueError(f"--favor-dept department '{key}' not found among department roles.")
        role_name = role_lookup_lower[dept_key]
        multiplier = mult if mult is not None else 1.0
        favored_departments_normalized[role_name] = FavoredDepartment(name=role_name, multiplier=multiplier)
    favored_fd_departments_normalized: Dict[str, FavoredFrontDeskDepartment] = {}
    if not front_desk_enabled and favored_frontdesk_departments:
        raise ValueError("--favor-frontdesk-dept cannot be used while Front Desk is disabled.")
    for key, mult in favored_frontdesk_departments.items():
        dept_key = normalize_department_name(key)
        if dept_key not in role_lookup_lower:
            raise ValueError(f"--favor-frontdesk-dept department '{key}' not found among department roles.")
        role_name = role_lookup_lower[dept_key]
        multiplier = mult if mult is not None else 1.0
        favored_fd_departments_normalized[role_name] = FavoredFrontDeskDepartment(name=role_name, multiplier=multiplier)

    # Validate and normalize --favor-employee-dept requests
    favored_employee_depts = favored_employee_depts or []
    validated_favored_emp_depts: List[FavoredEmployeeDepartment] = []
    for fed in favored_employee_depts:
        emp_key = fed.employee.strip().lower()
        if emp_key not in employees_lower:
            raise ValueError(f"--favor-employee-dept employee '{fed.employee}' not found in staff data.")
        employee = employees_lower[emp_key]
        
        dept_key = normalize_department_name(fed.department)
        
        # Special case: front_desk is a role, not a department
        if dept_key == FRONT_DESK_ROLE:
            if not front_desk_enabled:
                raise ValueError(
                    "--favor-employee-dept cannot target front_desk while Front Desk is disabled."
                )
            role_name = FRONT_DESK_ROLE
        elif dept_key not in role_lookup_lower:
            raise ValueError(f"--favor-employee-dept role '{fed.department}' not found among roles.")
        else:
            role_name = role_lookup_lower[dept_key]
        
        # Verify employee is qualified for this role
        if role_name not in qual[employee]:
            raise ValueError(
                f"--favor-employee-dept: '{employee}' is not qualified for '{role_name}'. "
                f"Their qualifications are: {', '.join(qual[employee]) or 'none'}"
            )
        
        multiplier = getattr(fed, 'multiplier', 1.0) if hasattr(fed, 'multiplier') else 1.0
        validated_favored_emp_depts.append(FavoredEmployeeDepartment(employee=employee, department=role_name, multiplier=multiplier))

    validated_training: List[dict] = []
    for request in training_requests:
        dept_key = normalize_department_name(request.department)
        if dept_key not in role_lookup_lower:
            raise ValueError(f"--training department '{request.department}' not found among department roles.")
        dept_role = role_lookup_lower[dept_key]

        person_keys = []
        for person in (request.trainee_one, request.trainee_two):
            person_key = person.strip().lower()
            if person_key not in employees_lower:
                raise ValueError(f"--training person '{person}' not found in staff data.")
            person_keys.append(person_key)
        if person_keys[0] == person_keys[1]:
            raise ValueError("--training requires two distinct people.")

        trainee_one = employees_lower[person_keys[0]]
        trainee_two = employees_lower[person_keys[1]]
        if dept_role not in qual[trainee_one]:
            raise ValueError(f"--training person '{trainee_one}' is not qualified for department '{dept_role}'.")
        if dept_role not in qual[trainee_two]:
            raise ValueError(f"--training person '{trainee_two}' is not qualified for department '{dept_role}'.")

        min_target_slots = hours_to_slots(min(target_weekly_hours[trainee_one], target_weekly_hours[trainee_two]))
        if min_target_slots > 0:
            target_slots = int(round(min_target_slots * TRAINING_TARGET_FRACTION_LOCAL))
            goal_slots = max(TRAINING_MIN_SLOTS_LOCAL, target_slots)
            goal_slots = min(goal_slots, min_target_slots)
        else:
            goal_slots = 0

        validated_training.append(
            {
                "department": dept_role,
                "trainee_one": trainee_one,
                "trainee_two": trainee_two,
                "goal_slots": goal_slots,
            }
        )
    
    # Validate equality requests
    validated_equality: List[dict] = []
    for request in equality_requests:
        dept_key = normalize_department_name(request.department)
        if dept_key not in role_lookup_lower:
            raise ValueError(f"--equality department '{request.department}' not found among department roles.")
        dept_role = role_lookup_lower[dept_key]

        person_keys = []
        for person in (request.employee1, request.employee2):
            person_key = person.strip().lower()
            if person_key not in employees_lower:
                raise ValueError(f"--equality person '{person}' not found in staff data.")
            person_keys.append(person_key)
        if person_keys[0] == person_keys[1]:
            raise ValueError("--equality requires two distinct people.")

        employee1 = employees_lower[person_keys[0]]
        employee2 = employees_lower[person_keys[1]]
        if dept_role not in qual[employee1]:
            raise ValueError(f"--equality person '{employee1}' is not qualified for department '{dept_role}'.")
        if dept_role not in qual[employee2]:
            raise ValueError(f"--equality person '{employee2}' is not qualified for department '{dept_role}'.")

        validated_equality.append(
            {
                "department": dept_role,
                "employee1": employee1,
                "employee2": employee2,
            }
        )
    
    # Time slot configuration
    T = T_SLOTS

    # Choose a primary department for each employee (for dual front desk credit)
    primary_department_for_employee: Dict[str, str | None] = {}
    for e in employees:
        depts = [r for r in department_roles if r in qual[e]]
        if not depts:
            primary_department_for_employee[e] = None
        else:
            # Pick the smallest department (scarcer) to credit dual hours; tie-break alphabetically
            depts_sorted = sorted(depts, key=lambda r: (department_sizes[r], r))
            primary_department_for_employee[e] = depts_sorted[0]

    # Availability diagnostics (used if model is infeasible)
    front_desk_unavailable_slots: List[tuple[str, int]] = []
    if front_desk_enabled:
        for d in days:
            for t in T:
                available_fd = [
                    e for e in employees if FRONT_DESK_ROLE in qual[e] and not (e in unavailable and d in unavailable[e] and t in unavailable[e][d])
                ]
                if not available_fd:
                    front_desk_unavailable_slots.append((d, t))

    training_available_overlap: Dict[int, int] = {}

    # Precompute slots where each employee can legally work a minimum-length shift
    workable_slots = {}
    for e in employees:
        is_favored = e.lower() in favored_employees_normalized
        min_len = _minimum_shift_slots(
            is_favored=is_favored,
            enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
            standard_min_slots=MIN_SLOTS_LOCAL,
            favored_min_slots=FAVORED_MIN_SLOTS_LOCAL,
        )
        workable_slots[e] = {}
        for d in days:
            avail_slots = [t for t in T if not (e in unavailable and d in unavailable[e] and t in unavailable[e][d])]
            feasible = set()
            if avail_slots:
                start = prev = avail_slots[0]
                for s in avail_slots[1:] + [None]:
                    if s is not None and s == prev + 1:
                        prev = s
                        continue
                    run = list(range(start, prev + 1))
                    if len(run) >= min_len:
                        feasible.update(run)
                    if s is not None:
                        start = prev = s
                # handle last run included via sentinel
            workable_slots[e][d] = feasible
    
    
    # ============================================================================
    # STEP 3–5: QUALIFICATIONS AND AVAILABILITY
    # ============================================================================
    # Qualifications and availability are loaded from the staff CSV input.

    # ============================================================================
    # STEP 6–10: BUILD SLIMMED VARIABLES AND HARD CONSTRAINTS
    # ============================================================================
    # Track forced-assignment metadata first so we can prune dead/unworkable slots
    # without ever dropping a forced slot.
    forced_employee_days: Set[tuple[str, str]] = {(e, d) for (e, d, t, r) in forced_assignments}

    emp_day_slots: dict[tuple[str, str], set[int]] = defaultdict(set)
    forced_roles_by_emp_day: dict[tuple[str, str], set[str]] = defaultdict(set)
    forced_slots_by_emp_day_role: dict[tuple[str, str, str], set[int]] = defaultdict(set)
    forced_roles_at_slot: dict[tuple[str, str, int], set[str]] = defaultdict(set)
    day_has_forced_fd: dict[str, bool] = {d: False for d in days}

    for (emp, day, slot, role) in forced_assignments:
        emp_day_slots[(emp, day)].add(slot)
        forced_roles_by_emp_day[(emp, day)].add(role)
        forced_slots_by_emp_day_role[(emp, day, role)].add(slot)
        forced_roles_at_slot[(emp, day, slot)].add(role)
        if role == FRONT_DESK_ROLE:
            day_has_forced_fd[day] = True

    forced_slot_count: dict[tuple[str, str], int] = {
        (emp, day): len(slots) for (emp, day), slots in emp_day_slots.items()
    }

    forced_employee_days_with_gaps: Set[tuple[str, str]] = set()
    for (emp, day), slots in emp_day_slots.items():
        sorted_slots = sorted(slots)
        if any(sorted_slots[i + 1] - sorted_slots[i] > 1 for i in range(len(sorted_slots) - 1)):
            forced_employee_days_with_gaps.add((emp, day))

    forced_roles: Set[str] = {r for (_, _, _, r) in forced_assignments}
    all_roles_including_forced = list(set(roles) | forced_roles)

    # Precompute slots where at least one employee can cover front desk (Constraint 9.3
    # prevents any department work at slots with zero possible front-desk coverage).
    fd_possible_slots: dict[tuple[str, int], bool] = {}
    if front_desk_enabled:
        for d in days:
            for t in T:
                fd_possible_slots[(d, t)] = any(
                    (FRONT_DESK_ROLE in qual[e] and not (e in unavailable and d in unavailable[e] and t in unavailable[e][d]))
                    or (e, d, t, FRONT_DESK_ROLE) in forced_assignments
                    for e in employees
                )

    # Precompute feasible contiguous runs per (e, d) and per (e, d, r)
    work_runs: dict[tuple[str, str], list[tuple[int, int]]] = {}
    work_slots: dict[tuple[str, str], list[int]] = {}
    role_runs: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    role_slots: dict[tuple[str, str, str], list[int]] = {}
    role_slot_sets: dict[tuple[str, str, str], set[int]] = {}
    min_shift_slots_ed: dict[tuple[str, str], int] = {}
    max_shift_slots_ed: dict[tuple[str, str], int] = {}
    min_role_slots_edr: dict[tuple[str, str, str], int] = {}

    for e in employees:
        is_favored = e.lower() in favored_employees_normalized
        standard_max = FAVORED_MAX_SLOTS_LOCAL if is_favored else MAX_SLOTS_LOCAL
        standard_min = max(
            1,
            _minimum_shift_slots(
                is_favored=is_favored,
                enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
                standard_min_slots=MIN_SLOTS_LOCAL,
                favored_min_slots=FAVORED_MIN_SLOTS_LOCAL,
            ),
        )
        for d in days:
            has_forced_day = (e, d) in forced_employee_days
            needs_split = (e, d) in forced_employee_days_with_gaps
            forced_slots_ed = emp_day_slots.get((e, d), set())
            max_slots_today = max(standard_max, forced_slot_count.get((e, d), 0))
            min_slots_today = 1 if has_forced_day else standard_min
            min_shift_slots_ed[(e, d)] = min_slots_today
            max_shift_slots_ed[(e, d)] = max_slots_today

            candidate_roles = [r for r in all_roles_including_forced if r in qual[e] or r in forced_roles_by_emp_day[(e, d)]]
            for r in candidate_roles:
                has_forced_r = bool(forced_slots_by_emp_day_role.get((e, d, r)))
                if r == FRONT_DESK_ROLE:
                    if has_forced_r or day_has_forced_fd[d]:
                        min_role_slots_edr[(e, d, r)] = 1
                    else:
                        min_fd = FAVORED_MIN_SLOTS_LOCAL if is_favored else MIN_FRONT_DESK_SLOTS
                        min_role_slots_edr[(e, d, r)] = max(1, FAVORED_MIN_SLOTS_LOCAL, min_fd)
                else:
                    if has_forced_r:
                        min_role_slots_edr[(e, d, r)] = 1
                    elif enforce_min_dept_block:
                        min_dept = _minimum_department_block_slots(
                            is_favored=is_favored,
                            enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
                            standard_min_slots=MIN_SLOTS_LOCAL,
                            favored_min_slots=FAVORED_MIN_SLOTS_LOCAL,
                        )
                        min_role_slots_edr[(e, d, r)] = max(1, FAVORED_MIN_SLOTS_LOCAL, min_dept)
                    else:
                        min_role_slots_edr[(e, d, r)] = max(1, FAVORED_MIN_SLOTS_LOCAL)

            if (not has_forced_day and max_slots_today < min_slots_today) or not candidate_roles:
                work_runs[(e, d)] = []
                work_slots[(e, d)] = []
                continue

            unavail_set = set(unavailable.get(e, {}).get(d, ()))
            work_cand: set[int] = set()
            for t in T:
                if t in forced_slots_ed:
                    work_cand.add(t)
                elif t not in unavail_set and qual[e] and (not front_desk_enabled or fd_possible_slots[(d, t)]):
                    work_cand.add(t)

            # Fixed-point run pruning between work runs and role runs
            cur_work_runs: list[tuple[int, int]] = []
            cur_role_runs: dict[str, list[tuple[int, int]]] = {}
            while True:
                raw_runs = _contiguous_runs(sorted(work_cand))
                if not has_forced_day:
                    cur_work_runs = [(a, b) for (a, b) in raw_runs if b - a + 1 >= min_slots_today]
                elif not needs_split:
                    f_min = min(forced_slots_ed)
                    f_max = max(forced_slots_ed)
                    cur_work_runs = []
                    for a, b in raw_runs:
                        if a <= f_min and f_max <= b:
                            lo = max(a, f_max - max_slots_today + 1)
                            hi = min(b, f_min + max_slots_today - 1)
                            cur_work_runs.append((min(lo, f_min), max(hi, f_max)))
                else:
                    cur_work_runs = raw_runs

                cur_work_set = {t for a, b in cur_work_runs for t in range(a, b + 1)}
                cur_role_runs = {}
                covered_by_role: set[int] = set(forced_slots_ed)
                for r in candidate_roles:
                    f_r = forced_slots_by_emp_day_role.get((e, d, r), set())
                    l_r = min_role_slots_edr[(e, d, r)]
                    r_cand = [
                        t
                        for t in sorted(cur_work_set)
                        if (t in f_r) or (r in qual[e] and not forced_roles_at_slot.get((e, d, t)))
                    ]
                    r_raw_runs = _contiguous_runs(r_cand)
                    if not f_r:
                        if max_slots_today < l_r:
                            r_kept: list[tuple[int, int]] = []
                        else:
                            r_kept = [(a, b) for (a, b) in r_raw_runs if b - a + 1 >= l_r]
                    else:
                        f_r_min = min(f_r)
                        f_r_max = max(f_r)
                        r_kept = []
                        for a, b in r_raw_runs:
                            if any(a <= fs <= b for fs in f_r):
                                if a <= f_r_min and f_r_max <= b and (f_r_max - f_r_min + 1) <= max_slots_today:
                                    lo = max(a, f_r_max - max_slots_today + 1)
                                    hi = min(b, f_r_min + max_slots_today - 1)
                                    r_kept.append((min(lo, f_r_min), max(hi, f_r_max)))
                                else:
                                    r_kept.append((a, b))
                    if r_kept:
                        cur_role_runs[r] = r_kept
                        for a, b in r_kept:
                            covered_by_role.update(range(a, b + 1))

                next_work_cand = cur_work_set & covered_by_role
                if next_work_cand == work_cand:
                    break
                work_cand = next_work_cand

            work_runs[(e, d)] = cur_work_runs
            work_slots[(e, d)] = [t for a, b in cur_work_runs for t in range(a, b + 1)]
            for r, r_kept in cur_role_runs.items():
                role_runs[(e, d, r)] = r_kept
                r_list = [t for a, b in r_kept for t in range(a, b + 1)]
                role_slots[(e, d, r)] = r_list
                role_slot_sets[(e, d, r)] = set(r_list)

    # Create decision variables only on feasible slots and reuse work vars for single-role slots
    work: dict[tuple[str, str, int], cp_model.IntVar] = {}
    assign: dict[tuple[str, str, int, str], cp_model.IntVar] = {}
    works_today: dict[tuple[str, str], cp_model.IntVar | int] = {}
    role_active: dict[tuple[str, str, str], cp_model.IntVar | int] = {}

    for e in employees:
        for d in days:
            slots_ed = work_slots[(e, d)]
            if not slots_ed:
                works_today[(e, d)] = 0
                continue

            has_forced_day = (e, d) in forced_employee_days
            needs_split = (e, d) in forced_employee_days_with_gaps
            max_slots_today = max_shift_slots_ed[(e, d)]
            min_slots_today = min_shift_slots_ed[(e, d)]
            active_roles_ed = [r for r in all_roles_including_forced if (e, d, r) in role_runs]

            if len(active_roles_ed) == 1 and not needs_split:
                r0 = active_roles_ed[0]
                l_eff = max(min_slots_today, min_role_slots_edr[(e, d, r0)])
                day_work_vars = _create_run_slot_vars(
                    model,
                    work_runs[(e, d)],
                    min_len=l_eff,
                    max_blocks=1,
                    name_fn=lambda t, _e=e, _d=d: f"work[{_e},{_d},{t}]",
                )
                for t, v in day_work_vars.items():
                    work[(e, d, t)] = v
                    assign[(e, d, t, r0)] = v
                w_day = _add_contiguous_block_constraints(
                    model,
                    day_work_vars,
                    work_runs[(e, d)],
                    min_len=l_eff,
                    max_len=max_slots_today,
                    max_blocks=1,
                    prefix=f"shift[{e},{d}]",
                    forced_active=has_forced_day,
                )
                works_today[(e, d)] = w_day
                role_active[(e, d, r0)] = w_day
            else:
                effective_max_shifts = 2 if needs_split else 1
                day_work_vars = _create_run_slot_vars(
                    model,
                    work_runs[(e, d)],
                    min_len=min_slots_today,
                    max_blocks=effective_max_shifts,
                    name_fn=lambda t, _e=e, _d=d: f"work[{_e},{_d},{t}]",
                )
                for t, v in day_work_vars.items():
                    work[(e, d, t)] = v
                w_day = _add_contiguous_block_constraints(
                    model,
                    day_work_vars,
                    work_runs[(e, d)],
                    min_len=min_slots_today,
                    max_len=max_slots_today,
                    max_blocks=effective_max_shifts,
                    prefix=f"shift[{e},{d}]",
                    forced_active=has_forced_day,
                )
                works_today[(e, d)] = w_day

                for r in active_roles_ed:
                    r_slot_vars = _create_run_slot_vars(
                        model,
                        role_runs[(e, d, r)],
                        min_len=min_role_slots_edr[(e, d, r)],
                        max_blocks=1,
                        name_fn=lambda t, _e=e, _d=d, _r=r: f"assign[{_e},{_d},{t},{_r}]",
                    )
                    for t, av in r_slot_vars.items():
                        assign[(e, d, t, r)] = av
                    has_forced_r = bool(forced_slots_by_emp_day_role.get((e, d, r)))
                    if r != FRONT_DESK_ROLE and r not in qual[e]:
                        # Unqualified forced department role: every slot in role_runs is already
                        # forced to 1, and per-role contiguity never bridges gaps across missing
                        # unqualified slots (front_desk still enforces contiguity via Step 9B).
                        role_active[(e, d, r)] = 1
                    else:
                        role_active[(e, d, r)] = _add_contiguous_block_constraints(
                            model,
                            r_slot_vars,
                            role_runs[(e, d, r)],
                            min_len=min_role_slots_edr[(e, d, r)],
                            max_len=max_slots_today,
                            max_blocks=1,
                            prefix=f"role[{e},{d},{r}]",
                            forced_active=has_forced_r,
                        )

                seen_slot_links: set[tuple[int, ...]] = set()
                for t in slots_ed:
                    roles_here = [r for r in active_roles_ed if t in role_slot_sets[(e, d, r)]]
                    w_var = day_work_vars[t]
                    if len(roles_here) == 1:
                        a_var = assign[(e, d, t, roles_here[0])]
                        sig = (id(w_var), id(a_var))
                        if sig not in seen_slot_links:
                            seen_slot_links.add(sig)
                            model.add(a_var == w_var)
                    elif len(roles_here) >= 2:
                        slot_assign_vars = [assign[(e, d, t, r)] for r in roles_here]
                        sig = (id(w_var), *(id(av) for av in slot_assign_vars))
                        if sig not in seen_slot_links:
                            seen_slot_links.add(sig)
                            # Exactly one of {not working, assign_r1, ..., assign_rk} is true
                            model.add_exactly_one([w_var.Not(), *slot_assign_vars])
                    else:
                        model.add(w_var == 0)

                # Tighten coupling between role_active and works_today
                ra_list = [role_active[(e, d, r)] for r in active_roles_ed]
                if not isinstance(w_day, int):
                    for ra in ra_list:
                        if not isinstance(ra, int):
                            model.add_implication(ra, w_day)
                    model.add(sum(ra_list) >= w_day)
                model.add(
                    sum(min_role_slots_edr[(e, d, r)] * role_active[(e, d, r)] for r in active_roles_ed)
                    <= max_slots_today * w_day
                )

    # Enforce timeset requests: lock work/assignment to 1 for requested slots
    for (e, d, t, r) in forced_assignments:
        if (e, d, t, r) not in assign:
            print(f"ERROR: Missing assignment variable for timeset: {e}, {d}, slot {t}, {r}")
            print(f"  Role '{r}' in roles list: {r in roles}")
            print(f"  Employee qualifications: {qual.get(e, [])}")
            raise ValueError(
                f"TIMESET ERROR: Cannot create assignment for {e} -> {r} on {d}.\n"
                f"  The role '{r}' may not be configured correctly.\n"
                f"  Fix: Make sure at least one employee is qualified for '{r}' in the Staff tab."
            )
        if e in unavailable and d in unavailable[e] and t in unavailable[e][d]:
            print(f"  WARNING: Timeset conflict - {e} has {r} timeset at {d} slot {t}, but marked unavailable!")
            model.add(work[(e, d, t)] == 0)
        model.add(work[(e, d, t)] == 1)
        if assign[(e, d, t, r)] is not work[(e, d, t)]:
            model.add(assign[(e, d, t, r)] == 1)
        print(f"  Forced: {e} must work {r} on {d} slot {t} ({SLOT_NAMES[t]})")

    # ============================================================================
    # STEP 7B: WEEKLY AVAILABILITY DIAGNOSTICS (bounds enforced in Step 11)
    # ============================================================================
    availability_slots = {
        e: len(days) * len(T) - sum(len(unavailable.get(e, {}).get(d, [])) for d in days)
        for e in employees
    }
    for e in employees:
        max_weekly_hours = weekly_hour_limits.get(e, DEFAULT_WEEKLY_MAX_HOURS_LOCAL)
        print(f"   └─ {e}: max {max_weekly_hours} hours/week (universal limit: {UNIVERSAL_WEEKLY_HOUR_CAP_LOCAL}h)")

    # ============================================================================
    # STEP 9D: CROSS-DEPARTMENT SPLIT RESTRICTION
    # ============================================================================
    # Forbid 2-hour shifts split 1h+1h across two non-Front-Desk departments.
    # Only emit variables when an employee-day can actually hit MIN_SLOTS_LOCAL
    # AND at least two non-FD departments can actually take value FAVORED_MIN_SLOTS_LOCAL.
    if enforce_min_dept_block:
        for e in employees:
            for d in days:
                slots_ed = work_slots[(e, d)]
                if FAVORED_MIN_SLOTS_LOCAL > 0:
                    forced_cnt = forced_slot_count.get((e, d), 0)
                    can_hit_min_shift = (
                        len(slots_ed) >= MIN_SLOTS_LOCAL
                        and max_shift_slots_ed[(e, d)] >= MIN_SLOTS_LOCAL
                        and min_shift_slots_ed[(e, d)] <= MIN_SLOTS_LOCAL
                        and forced_cnt <= MIN_SLOTS_LOCAL
                    )
                    if not can_hit_min_shift:
                        continue
                    candidate_depts = [
                        r
                        for r in department_roles
                        if (e, d, r) in role_slots
                        and len(role_slots[(e, d, r)]) >= FAVORED_MIN_SLOTS_LOCAL
                        and min_role_slots_edr[(e, d, r)] <= FAVORED_MIN_SLOTS_LOCAL
                        and len(forced_slots_by_emp_day_role.get((e, d, r), ())) <= FAVORED_MIN_SLOTS_LOCAL
                    ]
                    if len(candidate_depts) < 2:
                        continue
                else:
                    candidate_depts = list(department_roles)

                has_one_hour_block = {}
                for r in candidate_depts:
                    total_r = sum(assign[(e, d, t, r)] for t in role_slots.get((e, d, r), ()))
                    has_one_hour = model.new_bool_var(f"has_one_hour_block[{e},{d},{r}]")
                    model.add(total_r == FAVORED_MIN_SLOTS_LOCAL).only_enforce_if(has_one_hour)
                    model.add(total_r != FAVORED_MIN_SLOTS_LOCAL).only_enforce_if(has_one_hour.Not())
                    has_one_hour_block[r] = has_one_hour

                num_with_one_hour = sum(has_one_hour_block.values())
                total_shift = sum(work[(e, d, t)] for t in slots_ed)
                is_min_shift = model.new_bool_var(f"is_min_shift[{e},{d}]")
                model.add(total_shift == MIN_SLOTS_LOCAL).only_enforce_if(is_min_shift)
                model.add(total_shift != MIN_SLOTS_LOCAL).only_enforce_if(is_min_shift.Not())
                model.add(num_with_one_hour <= 1).only_enforce_if(is_min_shift)

    # ============================================================================
    # STEP 10: FRONT DESK COVERAGE AND SUPERVISION (Constraint 9.3 + Step 10)
    # ============================================================================
    front_desk_coverage_score = 0
    has_front_desk_dt: dict[tuple[str, int], cp_model.IntVar | int] = {}
    if front_desk_enabled:
        for d in days:
            for t in T:
                fd_vars = [
                    assign[(e, d, t, FRONT_DESK_ROLE)]
                    for e in employees
                    if (e, d, t, FRONT_DESK_ROLE) in assign
                ]
                if not fd_vars:
                    has_fd: cp_model.IntVar | int = 0
                elif len(fd_vars) == 1:
                    has_fd = fd_vars[0]
                else:
                    has_fd = model.new_bool_var(f"has_front_desk[{d},{t}]")
                    # Enforces sum(fd_vars) <= 1 AND has_fd == sum(fd_vars)
                    model.add_exactly_one([has_fd.Not(), *fd_vars])
                has_front_desk_dt[(d, t)] = has_fd
                front_desk_coverage_score += FRONT_DESK_COVERAGE_WEIGHT_LOCAL * has_fd

                # Supervision (Constraint 9.3): nobody can work in any role unless front desk is covered.
                # Equivalent to work[e, d, t] <= has_fd for every workable employee at (d, t).
                fd_var_ids = {id(v) for v in fd_vars}
                for e in employees:
                    w_var = work.get((e, d, t))
                    if w_var is None:
                        continue
                    if isinstance(has_fd, int):
                        # has_fd == 0
                        model.add(w_var == 0)
                    elif id(w_var) not in fd_var_ids:
                        model.add_implication(w_var, has_fd)
    
    
    # ============================================================================
    # STEP 11: DEFINE THE OBJECTIVE FUNCTION
    # ============================================================================
    # What we're trying to optimize (maximize in this case)

    # Count total departmental assignments across all employees, days, and times
    department_assignments = {
        role: sum(
            assign[(e, d, t, role)]
            for e in employees
            for d in days
            for t in role_slots.get((e, d, role), ())
        )
        for role in department_roles
    }
    front_desk_slots_by_employee = (
        {
            e: sum(
                assign[(e, d, t, FRONT_DESK_ROLE)]
                for d in days
                for t in role_slots.get((e, d, FRONT_DESK_ROLE), ())
            )
            for e in employees
        }
        if front_desk_enabled
        else {e: 0 for e in employees}
    )
    dual_front_desk_slots = {
        role: sum(
            front_desk_slots_by_employee[e]
            for e in employees
            if primary_department_for_employee.get(e) == role
        )
        for role in department_roles
    }
    department_effective_units = {
        role: 2 * department_assignments[role] + dual_front_desk_slots[role]
        for role in department_roles
    }

    favored_department_bonus = 0
    favored_fd_bonus = 0
    for role in department_roles:
        if role in favored_departments_normalized:
            mult = favored_departments_normalized[role].multiplier
            focused_slots = department_assignments[role]
            dual_slots = dual_front_desk_slots[role]
            favored_department_bonus += mult * (
                FAVORED_DEPARTMENT_FOCUSED_BONUS_LOCAL * focused_slots
                - FAVORED_DEPARTMENT_DUAL_PENALTY_LOCAL * dual_slots
            )
        if front_desk_enabled and role in favored_fd_departments_normalized:
            mult = favored_fd_departments_normalized[role].multiplier
            fd_slots = sum(
                front_desk_slots_by_employee[e]
                for e in employees
                if role in qual[e]
            )
            favored_fd_bonus += mult * FAVORED_FRONT_DESK_DEPT_BONUS_LOCAL * fd_slots

    # Bonus for favored employee-department assignments
    favored_emp_dept_bonus = 0
    for fed in validated_favored_emp_depts:
        emp = fed.employee
        dept = fed.department
        mult = fed.multiplier if fed.multiplier else 1.0
        slots_in_dept = sum(
            assign[(emp, d, t, dept)]
            for d in days
            for t in role_slots.get((emp, d, dept), ())
        )
        favored_emp_dept_bonus += int(mult * FAVORED_EMPLOYEE_DEPT_BONUS_LOCAL) * slots_in_dept

    total_department_units = sum(department_effective_units.values())
    department_max_units = {
        role: int(round(department_max_hours[role] * DEPARTMENT_UNITS_PER_HOUR))
        for role in department_roles
    }

    # Check if forced timesets might exceed department max (warning only)
    forced_dept_slots: dict[str, int] = {}
    for (emp, day, slot, role) in forced_assignments:
        if role in department_roles:
            forced_dept_slots[role] = forced_dept_slots.get(role, 0) + 1
    for role, forced_slots in forced_dept_slots.items():
        forced_units = 2 * forced_slots
        max_units = department_max_units.get(role, 0)
        max_hours = department_max_hours.get(role, 0)
        forced_hours = slots_to_hours(forced_slots)
        if forced_units > max_units:
            print(f"  WARNING: DEPT MAX EXCEEDED - {role}: forced {forced_hours}hrs ({forced_units} units) > max {max_hours}hrs ({max_units} units)")

    for role in department_roles:
        model.add(department_effective_units[role] <= department_max_units[role])

    # Department spread (slots with >= 1 worker) and collaborative hours (slots with >= 2 workers)
    # Combined per (role, d, t) to share variables and tighten LP relaxation.
    department_spread_score = 0
    collaborative_hours_score = 0
    for role in department_roles:
        collab_min_slots = (
            hours_to_slots(COLLABORATION_MINIMUM_HOURS_LOCAL[role])
            if role in COLLABORATION_MINIMUM_HOURS_LOCAL
            else 0
        )
        need_collab = collab_min_slots > 0 and objective_weights.collaborative_hours != 0
        need_spread = objective_weights.department_spread != 0
        collab_slot_vars: list[cp_model.IntVar] = []

        if need_spread or need_collab:
            for d in days:
                for t in T:
                    role_vars = [
                        assign[(e, d, t, role)]
                        for e in employees
                        if (e, d, t, role) in assign
                    ]
                    k = len(role_vars)
                    if k == 0:
                        continue
                    if k == 1:
                        if need_spread:
                            department_spread_score += role_vars[0]
                        continue
                    if k == 2 and need_collab:
                        # Exact identity for 2 bools: (a OR b) = a + b - (a AND b)
                        a, b = role_vars
                        has_collab = model.new_bool_var(f"collab_{role}[{d},{t}]")
                        model.add_implication(has_collab, a)
                        model.add_implication(has_collab, b)
                        model.add_bool_or([has_collab, a.Not(), b.Not()])
                        collab_slot_vars.append(has_collab)
                        if need_spread:
                            department_spread_score += a + b - has_collab
                        continue

                    # General case: k >= 2 (spread only) or k >= 3 (spread and/or collab)
                    has_role = model.new_bool_var(f"has_{role}[{d},{t}]")
                    model.add_bool_or([*role_vars, has_role.Not()])
                    for v in role_vars:
                        model.add_implication(v, has_role)
                    if need_spread:
                        department_spread_score += has_role

                    if need_collab:
                        has_collab = model.new_bool_var(f"collab_{role}[{d},{t}]")
                        model.add_implication(has_collab, has_role)
                        model.add(has_role + has_collab <= sum(role_vars))
                        if objective_weights.collaborative_hours < 0:
                            model.add(sum(role_vars) <= 1).only_enforce_if(has_collab.Not())
                        collab_slot_vars.append(has_collab)

        if need_collab:
            under_cap = min(200, collab_min_slots) if objective_weights.collaborative_hours >= 0 else 200
            under_collab = model.new_int_var(0, under_cap, f"under_collab[{role}]")
            model.add(sum(collab_slot_vars) + under_collab >= collab_min_slots)
            collaborative_hours_score -= under_collab

    # Encourage each department to appear across multiple days (using role_active indicators)
    department_day_coverage_score = 0
    if objective_weights.department_day_coverage != 0:
        for role in department_roles:
            for d in days:
                day_role_actives = [
                    role_active[(e, d, role)]
                    for e in employees
                    if (e, d, role) in role_active
                ]
                if not day_role_actives:
                    continue
                if any(isinstance(ra, int) and ra == 1 for ra in day_role_actives):
                    department_day_coverage_score += 1
                elif len(day_role_actives) == 1:
                    department_day_coverage_score += day_role_actives[0]
                else:
                    has_role_day = model.new_bool_var(f"has_{role}[{d}]")
                    model.add_bool_or([*day_role_actives, has_role_day.Not()])
                    for ra in day_role_actives:
                        model.add_implication(ra, has_role_day)
                    department_day_coverage_score += has_role_day

    # Encourage departments to hit target weekly hours (soft constraint)
    department_target_score = 0
    department_large_deviation_penalty = 0
    threshold_units = int(round(department_hour_threshold * DEPARTMENT_UNITS_PER_HOUR))

    for role in department_roles:
        target_hours = department_hour_targets.get(role)
        if target_hours is None:
            continue
        max_capacity_hours = sum(weekly_hour_limits.get(e, 0) for e in employees if role in qual[e])
        max_requirement_hours = department_max_hours.get(role, max_capacity_hours)
        adjusted_target_hours = min(target_hours, max_capacity_hours, max_requirement_hours)
        target_units = int(round(adjusted_target_hours * DEPARTMENT_UNITS_PER_HOUR))
        total_role_units = department_effective_units[role]

        favor_mult = (
            FAVOR_DEPARTMENT_TARGET_MULTIPLIER_LOCAL * favored_departments_normalized.get(role).multiplier
            if role in favored_departments_normalized
            else 1.0
        )  # type: ignore
        dept_penalties_nonneg = (
            objective_weights.department_target * favor_mult >= 0
            and DEPARTMENT_LARGE_DEVIATION_PENALTY_LOCAL * favor_mult >= 0
        )

        if dept_penalties_nonneg:
            max_over = min(400, max(0, department_max_units[role] - target_units))
            max_under = min(400, max(0, target_units))
        else:
            max_over = 400
            max_under = 400

        over: cp_model.IntVar | int = model.new_int_var(0, max_over, f"department_over[{role}]") if max_over > 0 else 0
        under: cp_model.IntVar | int = model.new_int_var(0, max_under, f"department_under[{role}]") if max_under > 0 else 0
        model.add(total_role_units == target_units + over - under)

        department_target_score -= favor_mult * (over + under)

        if threshold_units > 0:
            if max_over < threshold_units:
                large_over: cp_model.IntVar | int = 0
            else:
                large_over = model.new_bool_var(f"department_large_over[{role}]")
                model.add(over >= threshold_units * large_over)
                model.add(over <= (threshold_units - 1) + (max_over - threshold_units + 1) * large_over)

            if max_under < threshold_units:
                large_under: cp_model.IntVar | int = 0
            else:
                large_under = model.new_bool_var(f"department_large_under[{role}]")
                model.add(under >= threshold_units * large_under)
                model.add(under <= (threshold_units - 1) + (max_under - threshold_units + 1) * large_under)

            department_large_deviation_penalty -= favor_mult * DEPARTMENT_LARGE_DEVIATION_PENALTY_LOCAL * (large_over + large_under)

    # Employee weekly hour limits, target adherence, and large deviation penalties
    target_adherence_score = 0
    large_deviation_penalty = 0

    total_forced_dept_slots = sum(
        1 for (emp, day, slot, role) in forced_assignments
        if role != FRONT_DESK_ROLE
    )
    num_fd_qualified = max(1, sum(1 for emp in employees if FRONT_DESK_ROLE in qual[emp]))

    for e in employees:
        emp_work_vars = [work[(e, d, t)] for d in days for t in work_slots[(e, d)]]
        total_slots = sum(emp_work_vars)

        target_hours = target_weekly_hours.get(e, DEFAULT_TARGET_HOURS_LOCAL)
        target_slots = hours_to_slots(target_hours)
        delta_slots = hours_to_slots(TARGET_HARD_DELTA_HOURS_LOCAL)
        lower_bound = max(0, target_slots - delta_slots)
        upper_bound = target_slots + delta_slots
        max_weekly_hours = weekly_hour_limits.get(e, DEFAULT_WEEKLY_MAX_HOURS_LOCAL)
        max_weekly_slots = hours_to_slots(max_weekly_hours)
        universal_max_slots = hours_to_slots(UNIVERSAL_WEEKLY_HOUR_CAP_LOCAL)
        feasible_upper = min(upper_bound, max_weekly_slots, universal_max_slots)
        feasible_lower = min(lower_bound, availability_slots.get(e, lower_bound), feasible_upper)

        if forced_assignments and feasible_lower > 0 and front_desk_enabled:
            is_fd_qualified = FRONT_DESK_ROLE in qual[e]
            if total_forced_dept_slots >= hours_to_slots(2):
                if total_forced_dept_slots >= hours_to_slots(15):
                    reduction = feasible_lower
                elif is_fd_qualified:
                    if total_forced_dept_slots >= hours_to_slots(10):
                        reduction = max(0, feasible_lower - hours_to_slots(1))
                    else:
                        fd_burden = total_forced_dept_slots // num_fd_qualified
                        reduction = min(feasible_lower, fd_burden)
                else:
                    if total_forced_dept_slots >= hours_to_slots(10):
                        reduction = feasible_lower // 2
                    else:
                        reduction = min(feasible_lower, total_forced_dept_slots // hours_to_slots(5))
                feasible_lower = max(0, feasible_lower - reduction)

        model.add(total_slots >= feasible_lower)
        model.add(total_slots <= feasible_upper)

        # Tighten weekly bounds directly onto daily active-day indicators
        active_day_terms = [d for d in days if work_slots[(e, d)]]
        if active_day_terms:
            model.add(
                sum(min_shift_slots_ed[(e, d)] * works_today[(e, d)] for d in active_day_terms)
                <= feasible_upper
            )
            if feasible_lower > 0:
                model.add(
                    sum(
                        min(max_shift_slots_ed[(e, d)], len(work_slots[(e, d)])) * works_today[(e, d)]
                        for d in active_day_terms
                    )
                    >= feasible_lower
                )

        year = employee_year.get(e, 2)
        year_multiplier = YEAR_TARGET_MULTIPLIERS_LOCAL.get(year, 1.0)
        emp_lower = e.lower()
        favored_multiplier = (
            FAVOR_TARGET_MULTIPLIER_LOCAL * favored_employees_normalized.get(emp_lower, 0)
            if emp_lower in favored_employees_normalized
            else 1.0
        )
        emp_penalties_nonneg = (
            objective_weights.target_adherence * favored_multiplier * year_multiplier >= 0
            and EMPLOYEE_LARGE_DEVIATION_PENALTY_LOCAL * favored_multiplier >= 0
        )

        if emp_penalties_nonneg:
            max_over_e = min(100, max(0, feasible_upper - target_slots))
            max_under_e = min(100, max(0, target_slots - feasible_lower))
        else:
            max_over_e = 100
            max_under_e = 100

        over_target: cp_model.IntVar | int = model.new_int_var(0, max_over_e, f"over_target[{e}]") if max_over_e > 0 else 0
        under_target: cp_model.IntVar | int = model.new_int_var(0, max_under_e, f"under_target[{e}]") if max_under_e > 0 else 0
        model.add(total_slots == target_slots + over_target - under_target)

        target_adherence_score -= favored_multiplier * year_multiplier * (over_target + under_target)

        thresh = LARGE_DEVIATION_SLOT_THRESHOLD_LOCAL
        if thresh <= 0:
            large_over_e: cp_model.IntVar | int = 1
            large_under_e: cp_model.IntVar | int = 1
        else:
            if max_over_e < thresh:
                large_over_e = 0
            else:
                large_over_e = model.new_bool_var(f"large_over[{e}]")
                model.add(over_target >= thresh * large_over_e)
                model.add(over_target <= (thresh - 1) + (max_over_e - thresh + 1) * large_over_e)

            if max_under_e < thresh:
                large_under_e = 0
            else:
                large_under_e = model.new_bool_var(f"large_under[{e}]")
                model.add(under_target >= thresh * large_under_e)
                model.add(under_target <= (thresh - 1) + (max_under_e - thresh + 1) * large_under_e)

        large_deviation_penalty -= (
            favored_multiplier * EMPLOYEE_LARGE_DEVIATION_PENALTY_LOCAL * (large_over_e + large_under_e)
        )

    # Shift length preference (reuses works_today; eliminates abs/enforced vars when max <= preferred)
    shift_length_bonus = 0
    for e in employees:
        standard_max = FAVORED_MAX_SLOTS_LOCAL if e.lower() in favored_employees_normalized else MAX_SLOTS_LOCAL
        preferred_slots = _preferred_shift_slots(standard_max)
        for d in days:
            slots_ed = work_slots[(e, d)]
            if not slots_ed:
                continue
            w_day = works_today[(e, d)]
            day_slots = sum(work[(e, d, t)] for t in slots_ed)
            max_possible_day = min(max_shift_slots_ed[(e, d)], len(slots_ed))

            if max_possible_day <= preferred_slots:
                # Exact identity when day_slots <= preferred_slots:
                # day_slots - COST*w_day - (preferred_slots*w_day - day_slots)
                shift_length_bonus += 2 * day_slots - (SHIFT_LENGTH_DAILY_COST + preferred_slots) * w_day
            else:
                max_dist = max(preferred_slots, max_possible_day - preferred_slots)
                active_length_distance = model.new_int_var(0, max_dist, f"active_shift_length_distance[{e},{d}]")
                model.add_abs_equality(active_length_distance, day_slots - preferred_slots * w_day)
                shift_length_bonus += day_slots - SHIFT_LENGTH_DAILY_COST * w_day - active_length_distance

    # Underclassmen front desk preference
    underclassmen_preference_score = 0
    if front_desk_enabled:
        for e in employees:
            year = employee_year.get(e, 2)
            underclassmen_preference_score -= year * front_desk_slots_by_employee[e]

    # Department scarcity penalty for front desk
    department_scarcity_penalty = 0
    if front_desk_enabled:
        for e in employees:
            employee_departments = [r for r in qual[e] if r != FRONT_DESK_ROLE and r in department_roles]
            if employee_departments:
                min_dept_size = min(department_sizes[dept] for dept in employee_departments)
                scarcity_factor = DEPARTMENT_SCARCITY_BASE_WEIGHT / min_dept_size
                department_scarcity_penalty -= scarcity_factor * front_desk_slots_by_employee[e]

    # ============================================================================
    # TRAINING OVERLAP - Encourage paired trainees to work together in a department
    # ============================================================================
    training_overlap_penalty = 0
    training_overlap_bonus = 0
    for idx, training in enumerate(validated_training):
        dept = training["department"]
        person_one = training["trainee_one"]
        person_two = training["trainee_two"]
        goal_slots = training["goal_slots"]

        overlap_bools = []
        available_overlap_slots = 0
        for d in days:
            for t in T:
                p1_feasible = t in workable_slots[person_one][d]
                p2_feasible = t in workable_slots[person_two][d]
                if not (p1_feasible and p2_feasible):
                    continue
                p1_has_role = dept in qual[person_one] or (person_one, d, t, dept) in forced_assignments
                p2_has_role = dept in qual[person_two] or (person_two, d, t, dept) in forced_assignments
                if not (p1_has_role and p2_has_role):
                    continue
                # Count available overlap from workable slots + qualification (independent of
                # downstream variable pruning so goal capping and diagnostics stay unchanged).
                available_overlap_slots += 1
                if (person_one, d, t, dept) not in assign or (person_two, d, t, dept) not in assign:
                    continue
                overlap = model.new_bool_var(f"training_overlap[{idx},{d},{t}]")
                assign_one = assign[(person_one, d, t, dept)]
                assign_two = assign[(person_two, d, t, dept)]
                model.add_implication(overlap, assign_one)
                model.add_implication(overlap, assign_two)
                model.add_bool_or([overlap, assign_one.Not(), assign_two.Not()])
                overlap_bools.append(overlap)

        total_overlap = sum(overlap_bools)
        if available_overlap_slots > 0:
            goal_slots = min(goal_slots, available_overlap_slots)
            training_available_overlap[idx] = available_overlap_slots
        training_overlap_bonus += TRAINING_OVERLAP_BONUS_LOCAL * total_overlap
        max_week_slots = len(T) * len(days)
        under_cap = min(max_week_slots, goal_slots) if TRAINING_OVERLAP_WEIGHT_LOCAL >= 0 else max_week_slots
        under_tr = model.new_int_var(0, under_cap, f"training_under[{idx}]")
        model.add(total_overlap + under_tr >= goal_slots)

        training_overlap_penalty -= TRAINING_OVERLAP_WEIGHT_LOCAL * under_tr

    # ============================================================================
    # EQUALITY CONSTRAINTS - Equalize department hours between pairs of employees
    # ============================================================================
    equality_penalty = 0
    for idx, eq in enumerate(validated_equality):
        dept = eq["department"]
        emp1 = eq["employee1"]
        emp2 = eq["employee2"]

        emp1_dept_slots = [
            assign[(emp1, d, t, dept)]
            for d in days
            for t in role_slots.get((emp1, d, dept), ())
        ]
        emp2_dept_slots = [
            assign[(emp2, d, t, dept)]
            for d in days
            for t in role_slots.get((emp2, d, dept), ())
        ]

        max_possible_slots = max(len(emp1_dept_slots), len(emp2_dept_slots))
        if max_possible_slots == 0:
            continue
        if not emp1_dept_slots:
            equality_penalty -= EQUALITY_WEIGHT_LOCAL * sum(emp2_dept_slots)
            continue
        if not emp2_dept_slots:
            equality_penalty -= EQUALITY_WEIGHT_LOCAL * sum(emp1_dept_slots)
            continue

        abs_diff = model.new_int_var(0, max_possible_slots, f"eq_abs_diff[{idx}]")
        model.add_abs_equality(abs_diff, sum(emp1_dept_slots) - sum(emp2_dept_slots))
        equality_penalty -= EQUALITY_WEIGHT_LOCAL * abs_diff

    # ============================================================================
    # OFFICE COVERAGE & SINGLE COVERAGE PENALTY
    # ============================================================================
    office_coverage_score = sum(work.values()) - (len(days) * len(T))
    single_coverage_penalty = 0

    if objective_weights.single_coverage != 0:
        for d in days:
            for t in T:
                work_vars_dt = [work[(e, d, t)] for e in employees if (e, d, t) in work]
                k = len(work_vars_dt)
                if k == 0:
                    continue
                if k == 1:
                    single_coverage_penalty -= work_vars_dt[0]
                    continue

                total_people = sum(work_vars_dt)
                if front_desk_enabled:
                    has_fd = has_front_desk_dt[(d, t)]
                    if isinstance(has_fd, int) and has_fd == 0:
                        continue
                    only_one_person = model.new_bool_var(f"only_one_{d}_{t}")
                    if not isinstance(has_fd, int):
                        model.add_implication(only_one_person, has_fd)
                    model.add(total_people >= 2 * has_fd - only_one_person)
                    if objective_weights.single_coverage < 0:
                        model.add(total_people <= 1).only_enforce_if(only_one_person)
                    single_coverage_penalty -= only_one_person
                else:
                    is_zero = model.new_bool_var(f"zero_people_{d}_{t}")
                    only_one_person = model.new_bool_var(f"only_one_{d}_{t}")
                    at_least_two = model.new_bool_var(f"two_plus_{d}_{t}")
                    model.add_exactly_one([is_zero, only_one_person, at_least_two])
                    model.add(total_people >= only_one_person + 2 * at_least_two)
                    model.add(total_people <= only_one_person + k * at_least_two)
                    single_coverage_penalty -= only_one_person

    # ============================================================================
    # TIME OF DAY PREFERENCE - Very slight favor toward morning staffing
    # ============================================================================
    morning_cutoff = hours_to_slots(4)  # 8:00am-12:00pm
    morning_preference_score = sum(
        v for (_, _, t), v in work.items() if t < morning_cutoff
    )

    # ============================================================================
    # SHIFT TIME PREFERENCE - Per-employee, per-day morning/afternoon soft nudge
    # ============================================================================
    shift_time_pref_score = 0
    shift_pref_lookup: Dict[tuple, str] = {}
    employees_lower_lookup = {e.lower(): e for e in employees}
    day_lookup_lower = {d.lower(): d for d in days}

    for pref in shift_time_preferences:
        emp_key = pref.employee.strip().lower()
        day_key = pref.day.strip().lower()
        if emp_key not in employees_lower_lookup:
            continue
        if day_key in day_lookup_lower:
            normalized_day = day_lookup_lower[day_key]
        elif day_key[:3] in [d.lower()[:3] for d in days]:
            for d in days:
                if d.lower().startswith(day_key[:3]):
                    normalized_day = d
                    break
        else:
            continue
        employee_name = employees_lower_lookup[emp_key]
        shift_pref_lookup[(employee_name, normalized_day)] = pref.preference

    for (emp, day), pref_type in shift_pref_lookup.items():
        if pref_type == 'morning':
            pref_vars = [work[(emp, day, t)] for t in work_slots.get((emp, day), ()) if t < morning_cutoff]
        else:
            pref_vars = [work[(emp, day, t)] for t in work_slots.get((emp, day), ()) if t >= morning_cutoff]
        if pref_vars:
            shift_time_pref_score += SHIFT_PREF_BONUS_WEIGHT_LOCAL * sum(pref_vars)

    # ============================================================================
    # FAVORED HOURS BONUS - Encourage filling favored employees' available time
    # ============================================================================
    favored_hours_bonus = 0
    if favored_employees_normalized:
        for e in employees:
            emp_lower = e.lower()
            if emp_lower in favored_employees_normalized:
                mult = favored_employees_normalized[emp_lower]
                weight = int(mult * 10)
                favored_hours_bonus += weight * sum(
                    work[(e, d, t)] for d in days for t in work_slots[(e, d)]
                )

    # Massive bonus for meeting explicit --timeset requests (paired with hard constraints)
    timeset_bonus = sum(TIMESET_BONUS_WEIGHT_LOCAL * assign[(e, d, t, r)] for (e, d, t, r) in forced_assignments)

    model.maximize(
        front_desk_coverage_score +             # Massive weighting baked into coverage score itself
        large_deviation_penalty +               # MASSIVE penalty for 2+ hour deviations (-5000 per person)
        objective_weights.department_target * department_target_score +
        department_large_deviation_penalty +    # Severe penalty for large department deviations
        objective_weights.collaborative_hours * collaborative_hours_score +
        training_overlap_penalty +
        objective_weights.office_coverage * office_coverage_score +
        objective_weights.single_coverage * single_coverage_penalty +
        objective_weights.target_adherence * target_adherence_score +
        objective_weights.department_spread * department_spread_score +
        objective_weights.department_day_coverage * department_day_coverage_score +
        objective_weights.shift_length * shift_length_bonus +
        objective_weights.department_scarcity * department_scarcity_penalty +
        objective_weights.underclassmen_front_desk * underclassmen_preference_score +
        objective_weights.morning_preference * morning_preference_score +
        shift_time_pref_score +                 # Per-employee shift time preferences (morning/afternoon)
        FAVORED_HOURS_BONUS_WEIGHT_LOCAL * favored_hours_bonus +
        objective_weights.department_total * total_department_units +
        timeset_bonus +
        favored_department_bonus +
        favored_fd_bonus +
        favored_emp_dept_bonus +
        training_overlap_bonus +
        equality_penalty
    )

    return {
        "model": model,
        "employees": employees,
        "days": days,
        "T": T,
        "roles": roles,
        "department_roles": department_roles,
        "all_roles_including_forced": all_roles_including_forced,
        "qual": qual,
        "work": work,
        "assign": assign,
        "work_slots": work_slots,
        "work_runs": work_runs,
        "role_slots": role_slots,
        "role_runs": role_runs,
        "works_today": works_today,
        "role_active": role_active,
        "weekly_hour_limits": weekly_hour_limits,
        "target_weekly_hours": target_weekly_hours,
        "unavailable": unavailable,
        "ROLE_DISPLAY_NAMES": ROLE_DISPLAY_NAMES,
        "department_hour_targets": department_hour_targets,
        "department_max_hours": department_max_hours,
        "primary_department_for_employee": primary_department_for_employee,
        "front_desk_enabled": front_desk_enabled,
        "forced_assignments": forced_assignments,
        "forced_employee_days_with_gaps": forced_employee_days_with_gaps,
        "timeset_details": timeset_details,
        "front_desk_unavailable_slots": front_desk_unavailable_slots,
        "training_available_overlap": training_available_overlap,
        "validated_training": validated_training,
        "TRAINING_MIN_SLOTS_LOCAL": TRAINING_MIN_SLOTS_LOCAL,
    }


def solve_schedule(
    staff_csv: Path,
    requirements_csv: Path,
    output_path: Path,
    solver_max_time: int = DEFAULT_SOLVER_MAX_TIME,
    favored_employees: dict[str, float] | None = None,  # employee name -> multiplier
    training_requests: List[TrainingRequest] | None = None,
    favored_departments: dict[str, float] | None = None,
    favored_frontdesk_departments: dict[str, float] | None = None,
    timeset_requests: List[TimesetRequest] | None = None,
    favored_employee_depts: List[FavoredEmployeeDepartment] | None = None,
    shift_time_preferences: List["ShiftTimePreference"] | None = None,
    equality_requests: List[EqualityRequest] | None = None,
    show_progress: bool = False,
    front_desk_enabled: bool = True,
    enforce_min_dept_block: bool = True,
    enforce_favored_two_hour_minimum: bool = True,
    # Settings overrides (from UI Settings panel)
    min_slots_override: int | None = None,
    max_slots_override: int | None = None,
    front_desk_weight_override: int | None = None,
    dept_target_weight_override: int | None = None,
    target_adherence_weight_override: int | None = None,
    collab_weight_override: int | None = None,
    shift_length_weight_override: int | None = None,
    favor_emp_dept_weight_override: int | None = None,
    dept_hour_threshold_override: int | None = None,
    target_hard_delta_override: int | None = None,
    weekly_hour_cap_override: float | None = None,
    office_coverage_weight_override: int | None = None,
    single_coverage_weight_override: int | None = None,
    department_spread_weight_override: int | None = None,
    department_day_coverage_weight_override: float | None = None,
    shift_time_pref_weight_override: int | None = None,
    favored_student_daily_max_hours_override: float | None = None,
    favored_student_min_shift_hours_override: float | None = None,
    favored_student_target_priority_override: float | None = None,
    favored_student_fill_bonus_override: int | None = None,
    underclassmen_front_desk_weight_override: float | None = None,
    department_total_weight_override: float | None = None,
    equality_weight_override: int | None = None,
    travel_buffer_minutes_override: int | None = None,
    default_weekly_max_hours_override: float | None = None,
    default_target_hours_override: float | None = None,
    training_min_hours_override: float | None = None,
    training_overlap_target_percent_override: float | None = None,
    training_overlap_weight_override: int | None = None,
    training_overlap_bonus_override: int | None = None,
    collaboration_min_career_education_hours_override: float | None = None,
    collaboration_min_marketing_hours_override: float | None = None,
    collaboration_min_employer_engagement_hours_override: float | None = None,
    collaboration_min_events_hours_override: float | None = None,
    collaboration_min_data_systems_hours_override: float | None = None,
    favored_department_target_multiplier_override: float | None = None,
    favored_department_focused_bonus_override: int | None = None,
    favored_department_dual_penalty_override: int | None = None,
    favored_frontdesk_dept_bonus_override: int | None = None,
    timeset_bonus_weight_override: int | None = None,
    department_scarcity_weight_override: int | None = None,
    large_deviation_threshold_hours_override: float | None = None,
    employee_large_deviation_penalty_override: int | None = None,
    department_large_deviation_penalty_override: int | None = None,
    year1_target_multiplier_override: float | None = None,
    year2_target_multiplier_override: float | None = None,
    year3_target_multiplier_override: float | None = None,
    year4_target_multiplier_override: float | None = None,
    num_workers: int | None = None,
):
    """Main function to build and solve the scheduling model"""
    built = _build_scheduling_model(
        staff_csv=staff_csv,
        requirements_csv=requirements_csv,
        favored_employees=favored_employees,
        training_requests=training_requests,
        favored_departments=favored_departments,
        favored_frontdesk_departments=favored_frontdesk_departments,
        timeset_requests=timeset_requests,
        favored_employee_depts=favored_employee_depts,
        shift_time_preferences=shift_time_preferences,
        equality_requests=equality_requests,
        front_desk_enabled=front_desk_enabled,
        enforce_min_dept_block=enforce_min_dept_block,
        enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
        min_slots_override=min_slots_override,
        max_slots_override=max_slots_override,
        front_desk_weight_override=front_desk_weight_override,
        dept_target_weight_override=dept_target_weight_override,
        target_adherence_weight_override=target_adherence_weight_override,
        collab_weight_override=collab_weight_override,
        shift_length_weight_override=shift_length_weight_override,
        favor_emp_dept_weight_override=favor_emp_dept_weight_override,
        dept_hour_threshold_override=dept_hour_threshold_override,
        target_hard_delta_override=target_hard_delta_override,
        weekly_hour_cap_override=weekly_hour_cap_override,
        office_coverage_weight_override=office_coverage_weight_override,
        single_coverage_weight_override=single_coverage_weight_override,
        department_spread_weight_override=department_spread_weight_override,
        department_day_coverage_weight_override=department_day_coverage_weight_override,
        shift_time_pref_weight_override=shift_time_pref_weight_override,
        favored_student_daily_max_hours_override=favored_student_daily_max_hours_override,
        favored_student_min_shift_hours_override=favored_student_min_shift_hours_override,
        favored_student_target_priority_override=favored_student_target_priority_override,
        favored_student_fill_bonus_override=favored_student_fill_bonus_override,
        underclassmen_front_desk_weight_override=underclassmen_front_desk_weight_override,
        department_total_weight_override=department_total_weight_override,
        equality_weight_override=equality_weight_override,
        travel_buffer_minutes_override=travel_buffer_minutes_override,
        default_weekly_max_hours_override=default_weekly_max_hours_override,
        default_target_hours_override=default_target_hours_override,
        training_min_hours_override=training_min_hours_override,
        training_overlap_target_percent_override=training_overlap_target_percent_override,
        training_overlap_weight_override=training_overlap_weight_override,
        training_overlap_bonus_override=training_overlap_bonus_override,
        collaboration_min_career_education_hours_override=collaboration_min_career_education_hours_override,
        collaboration_min_marketing_hours_override=collaboration_min_marketing_hours_override,
        collaboration_min_employer_engagement_hours_override=collaboration_min_employer_engagement_hours_override,
        collaboration_min_events_hours_override=collaboration_min_events_hours_override,
        collaboration_min_data_systems_hours_override=collaboration_min_data_systems_hours_override,
        favored_department_target_multiplier_override=favored_department_target_multiplier_override,
        favored_department_focused_bonus_override=favored_department_focused_bonus_override,
        favored_department_dual_penalty_override=favored_department_dual_penalty_override,
        favored_frontdesk_dept_bonus_override=favored_frontdesk_dept_bonus_override,
        timeset_bonus_weight_override=timeset_bonus_weight_override,
        department_scarcity_weight_override=department_scarcity_weight_override,
        large_deviation_threshold_hours_override=large_deviation_threshold_hours_override,
        employee_large_deviation_penalty_override=employee_large_deviation_penalty_override,
        department_large_deviation_penalty_override=department_large_deviation_penalty_override,
        year1_target_multiplier_override=year1_target_multiplier_override,
        year2_target_multiplier_override=year2_target_multiplier_override,
        year3_target_multiplier_override=year3_target_multiplier_override,
        year4_target_multiplier_override=year4_target_multiplier_override,
    )
    model = built["model"]
    employees = built["employees"]
    days = built["days"]
    T = built["T"]
    roles = built["roles"]
    department_roles = built["department_roles"]
    all_roles_including_forced = built["all_roles_including_forced"]
    qual = built["qual"]
    work = built["work"]
    assign = built["assign"]
    weekly_hour_limits = built["weekly_hour_limits"]
    target_weekly_hours = built["target_weekly_hours"]
    unavailable = built["unavailable"]
    ROLE_DISPLAY_NAMES = built["ROLE_DISPLAY_NAMES"]
    department_hour_targets = built["department_hour_targets"]
    department_max_hours = built["department_max_hours"]
    primary_department_for_employee = built["primary_department_for_employee"]
    front_desk_enabled = built["front_desk_enabled"]
    forced_assignments = built["forced_assignments"]
    forced_employee_days_with_gaps = built["forced_employee_days_with_gaps"]
    timeset_details = built["timeset_details"]
    front_desk_unavailable_slots = built["front_desk_unavailable_slots"]
    training_available_overlap = built["training_available_overlap"]
    validated_training = built["validated_training"]
    TRAINING_MIN_SLOTS_LOCAL = built["TRAINING_MIN_SLOTS_LOCAL"]

    # ============================================================================
    # STEP 12: SOLVE THE MODEL
    # ============================================================================

    effective_workers = (
        num_workers if (num_workers is not None and num_workers > 0) else (os.cpu_count() or 1)
    )

    stop_event = threading.Event()
    progress_thread = None
    if show_progress and solver_max_time:
        def _progress():
            start = time.time()
            while not stop_event.is_set():
                elapsed = time.time() - start
                pct = min(100, (elapsed / solver_max_time) * 100) if solver_max_time else 0
                try:
                    print(f"\rProgress: {elapsed:5.1f}s / {solver_max_time}s ({pct:4.1f}%)", end="", flush=True)
                except BrokenPipeError:
                    break  # Pipe closed, exit the progress loop
                stop_event.wait(1)
            try:
                print("\r", end="", flush=True)
            except BrokenPipeError:
                pass  # Ignore if pipe already closed
        progress_thread = threading.Thread(target=_progress, daemon=True)
        progress_thread.start()
    
    print("Solving the scheduling problem...")
    print(f"   - {len(employees)} employees")
    print(f"   - {len(days)} days")
    print(f"   - {len(T)} time slots per day")
    distinct_assign_vars = len({v.index for v in assign.values()})
    if distinct_assign_vars == len(assign):
        print(f"   - {distinct_assign_vars} assignment variables")
    else:
        print(f"   - {distinct_assign_vars} assignment variables ({len(assign)} feasible role-slots)")

    # Debug: Validate model before solving
    validation_errors = model.validate()
    if validation_errors:
        print(f"\n  MODEL VALIDATION ERRORS:")
        print(f"    {validation_errors}")

    # Debug: Print model statistics
    model_proto = model.Proto()
    print(f"   - {len(model_proto.constraints)} constraints")
    print(f"   - {len(model_proto.variables)} total variables")
    print()

    # Track total execution time (including coarse-grid warm start)
    start_time = time.time()
    warm_elapsed, warm_found_hint = _apply_coarse_grid_warm_start(
        built,
        solver_max_time=float(solver_max_time),
        num_workers=num_workers,
        effective_workers=effective_workers,
    )
    if solver_max_time:
        # Deduct warm-start time only when it produced a usable hint; if warm start
        # failed, restore the full budget to the main solve.
        remaining_time = (
            max(0.5, float(solver_max_time) - warm_elapsed)
            if warm_found_hint
            else float(solver_max_time)
        )
    else:
        remaining_time = 0.0

    solver = cp_model.CpSolver()
    _configure_main_solver_parameters(
        solver,
        model=model,
        time_limit=remaining_time,
        num_workers=num_workers,
        effective_workers=effective_workers,
    )
    status = solver.solve(model)
    stop_event.set()
    if progress_thread:
        progress_thread.join(timeout=1)
    end_time = time.time()
    total_time = end_time - start_time

    # ============================================================================
    # STEP 12B: VALIDATE SOLUTION (detect impossible conditions)
    # ============================================================================
    if status in [cp_model.OPTIMAL, cp_model.FEASIBLE]:
        validation_errors = []

        # Check for duplicate role assignments (same employee, same time, multiple roles)
        for e in employees:
            for d in days:
                for t in T:
                    assigned_roles = [
                        r for r in all_roles_including_forced
                        if (e, d, t, r) in assign and solver.value(assign[(e, d, t, r)])
                    ]
                    if len(assigned_roles) > 1:
                        validation_errors.append(
                            f"DUPLICATE: {e} assigned to {assigned_roles} at {d} slot {t} ({SLOT_NAMES[t]})"
                        )

        # Check for shift gaps (non-contiguous work without timeset gaps)
        for e in employees:
            for d in days:
                working_slots = [t for t in T if (e, d, t) in work and solver.value(work[e, d, t])]
                if len(working_slots) >= 2:
                    # Check for gaps
                    sorted_slots = sorted(working_slots)
                    for i in range(len(sorted_slots) - 1):
                        gap = sorted_slots[i + 1] - sorted_slots[i]
                        if gap > 1:
                            # Gap detected - check if this is allowed by timeset
                            if (e, d) not in forced_employee_days_with_gaps:
                                validation_errors.append(
                                    f"GAP: {e} on {d} has gap between slots {sorted_slots[i]} and {sorted_slots[i+1]}"
                                )

        if validation_errors:
            print("\n" + "=" * 60)
            print("VALIDATION ERRORS DETECTED IN SOLUTION")
            print("=" * 60)
            for err in validation_errors[:20]:  # Limit output
                print(f"  {err}")
            if len(validation_errors) > 20:
                print(f"  ... and {len(validation_errors) - 20} more errors")
            print()

    # ============================================================================
    # STEP 13: DISPLAY THE RESULTS
    # ============================================================================
    if status not in [cp_model.OPTIMAL, cp_model.FEASIBLE]:
        print("\n" + "=" * 60)
        print("SCHEDULE COULD NOT BE GENERATED")
        print("=" * 60)
        print("\nThe solver couldn't find a valid schedule. Here's what we found:\n")

        issues_found = False

        # Check for timeset conflicts
        if timeset_details:
            print(f"TIMESETS ACTIVE ({len(timeset_details)} configured)")
            for ts in timeset_details:
                emp = ts["employee"]
                day = ts["day"]
                role = ts["role"]
                start_time = TIME_SLOT_STARTS[ts['slots'][0]]
                end_time = (
                    TIME_SLOT_STARTS[ts['slots'][-1] + 1]
                    if ts['slots'][-1] + 1 < len(TIME_SLOT_STARTS)
                    else f"{DAY_END_MINUTES // 60:02d}:{DAY_END_MINUTES % 60:02d}"
                )
                slot_range = f"{start_time}-{end_time}"
                hours = slots_to_hours(len(ts["slots"]))

                # Check potential issues with this timeset
                issues = []
                if not ts["is_qualified"]:
                    issues.append(f"{emp} is not normally qualified for {role}")

                # Check if this conflicts with other constraints
                emp_max = weekly_hour_limits.get(emp, 0)
                if hours > emp_max:
                    issues.append(f"Timeset ({hours}hrs) exceeds {emp}'s max hours ({emp_max}hrs)")

                # Double-check availability (shouldn't happen if validation passed, but just in case)
                emp_unavail = unavailable.get(emp, {}).get(day, [])
                blocked_slots = [SLOT_NAMES[t] for t in ts["slots"] if t in emp_unavail]
                if blocked_slots:
                    issues.append(f"CONFLICT: {emp} is unavailable on {day} at {', '.join(blocked_slots)}")

                print(f"  - {emp} -> {role} on {day} {slot_range} ({hours}hrs)")
                if issues:
                    issues_found = True
                    for issue in issues:
                        print(f"    WARNING: {issue}")

            # General timeset advice
            print(f"\n  Timesets create HARD constraints that MUST be satisfied.")
            print(f"  If your timeset conflicts with other requirements, the schedule will fail.")
            print(f"  Try removing timesets one at a time to identify the conflict.\n")
            issues_found = True

        # Check for SPECIFIC conflicts - front desk coverage during timesets
        if front_desk_enabled and timeset_details:
            print("CHECKING FRONT DESK COVERAGE DURING TIMESETS")
            # Get all employees qualified for front desk
            fd_qualified = [e for e in employees if FRONT_DESK_ROLE in qual[e]]
            print(f"  Front desk qualified employees: {', '.join(fd_qualified)}")

            # For each timeset that's NOT front desk, check if front desk can be covered
            for ts in timeset_details:
                if ts["role"] == FRONT_DESK_ROLE:
                    continue  # This timeset IS front desk, no conflict

                emp = ts["employee"]
                day = ts["day"]
                slots = ts["slots"]
                start_time = TIME_SLOT_STARTS[slots[0]]
                end_time = (
                    TIME_SLOT_STARTS[slots[-1] + 1]
                    if slots[-1] + 1 < len(TIME_SLOT_STARTS)
                    else f"{DAY_END_MINUTES // 60:02d}:{DAY_END_MINUTES % 60:02d}"
                )

                # Check each slot - who can cover front desk?
                problem_slots = []
                for t in slots:
                    # Find who can cover front desk at this time (excluding the employee doing dept work)
                    available_fd = []
                    for fd_emp in fd_qualified:
                        if fd_emp == emp:
                            continue  # This person is doing dept work
                        # Check if they're available
                        if t not in unavailable.get(fd_emp, {}).get(day, []):
                            # Check if they're not also doing forced dept work at this time
                            is_forced_elsewhere = any(
                                fe == fd_emp and fd == day and ft == t and fr != FRONT_DESK_ROLE
                                for (fe, fd, ft, fr) in forced_assignments
                            )
                            if not is_forced_elsewhere:
                                available_fd.append(fd_emp)

                    if not available_fd:
                        problem_slots.append((t, TIME_SLOT_STARTS[t]))

                if problem_slots:
                    print(f"\n  CONFLICT: {emp} is forced to work {ts['role']} on {day} {start_time}-{end_time}")
                    print(f"    But NO ONE can cover front desk at these times:")
                    for slot, slot_time in problem_slots[:5]:
                        # Show why each FD-qualified person can't cover
                        print(f"      {slot_time}:")
                        for fd_emp in fd_qualified:
                            if fd_emp == emp:
                                print(f"        - {fd_emp}: doing {ts['role']} (this timeset)")
                            elif slot in unavailable.get(fd_emp, {}).get(day, []):
                                print(f"        - {fd_emp}: marked unavailable")
                            else:
                                # Check if forced elsewhere
                                forced_role = None
                                for (fe, fd, ft, fr) in forced_assignments:
                                    if fe == fd_emp and fd == day and ft == slot:
                                        forced_role = fr
                                        break
                                if forced_role:
                                    print(f"        - {fd_emp}: forced to work {forced_role}")
                                else:
                                    print(f"        - {fd_emp}: should be available (check other constraints)")
                    if len(problem_slots) > 5:
                        print(f"      ... and {len(problem_slots) - 5} more time slots")
                    issues_found = True
            print()

        if front_desk_enabled and front_desk_unavailable_slots:
            issues_found = True
            preview = ", ".join(f"{d} {SLOT_NAMES[t]}" for d, t in front_desk_unavailable_slots[:5])
            more = "" if len(front_desk_unavailable_slots) <= 5 else f" (+{len(front_desk_unavailable_slots)-5} more)"
            print(f"FRONT DESK COVERAGE GAP")
            print(f"  No one is available to cover front desk at: {preview}{more}")
            print(f"  Fix: Add more employees with front desk qualification or expand their availability.\n")

        if training_available_overlap:
            for idx, available in training_available_overlap.items():
                req = validated_training[idx]
                if available == 0:
                    issues_found = True
                    print(f"TRAINING PAIR CONFLICT")
                    print(f"  {req['trainee_one']} & {req['trainee_two']} in {req['department']}")
                    print(f"  These employees have no overlapping availability - they can never work together.")
                    print(f"  Fix: Adjust their availability or remove this training pair.\n")
                elif available < TRAINING_MIN_SLOTS_LOCAL:
                    print(f"TRAINING PAIR WARNING")
                    print(f"  {req['trainee_one']} & {req['trainee_two']} in {req['department']}")
                    print(f"  Only {slots_to_hours(available):.1f} hours of overlapping availability (may be insufficient).\n")
        elif validated_training:
            issues_found = True
            print(f"TRAINING PAIR ISSUE")
            print(f"  Training pairs have no overlapping availability detected.")
            print(f"  Fix: Check that both employees are available at the same times.\n")

        # Calculate some helpful stats
        total_employee_target_hours = sum(target_weekly_hours.values())
        total_dept_target_hours = sum(department_hour_targets.values())
        total_available_slots = sum(
            1 for e in employees for d in days for t in T
            if t not in unavailable.get(e, {}).get(d, [])
        )
        total_available_hours = slots_to_hours(total_available_slots)

        print(f"SCHEDULE STATISTICS")
        print(f"  Total employee target hours: {total_employee_target_hours:.1f}")
        print(f"  Total department target hours: {total_dept_target_hours:.1f}")
        print(f"  Total available employee-hours: {total_available_hours:.1f}")
        if total_employee_target_hours > total_available_hours:
            print(f"  WARNING: Target hours ({total_employee_target_hours:.1f}) exceed available hours ({total_available_hours:.1f})!")
            issues_found = True
        print()

        if not issues_found:
            print("NO SPECIFIC ISSUE DETECTED")
            print("  The combination of constraints may be too restrictive.")
            print("  Suggestions:")
            print("    - Reduce employee target hours")
            print("    - Expand employee availability windows")
            print("    - Lower department hour targets")
            print("    - Remove some flags (training pairs, forced assignments, etc.)")
            print("    - Increase solver time limit\n")

        print("=" * 60)

    print_schedule(
        status,
        solver,
        employees,
        days,
        T,
        SLOT_NAMES,
        qual,
        work,
        assign,
        weekly_hour_limits,
        target_weekly_hours,
        total_time,
        roles,
        department_roles,
        ROLE_DISPLAY_NAMES,
        department_hour_targets,
        department_max_hours,
        primary_department_for_employee,
        front_desk_enabled,
        warm_start_time=warm_elapsed,
    )
    export_schedule_to_excel(
        status,
        solver,
        employees,
        days,
        T,
        SLOT_NAMES,
        qual,
        work,
        assign,
        weekly_hour_limits,
        target_weekly_hours,
        roles,
        department_roles,
        ROLE_DISPLAY_NAMES,
        department_hour_targets,
        department_max_hours,
        output_path,
        primary_department_for_employee,
        front_desk_enabled,
    )
    export_formatted_schedule(
        status,
        solver,
        employees,
        days,
        T,
        TIME_SLOT_STARTS,
        SLOT_NAMES,
        qual,
        assign,
        department_roles,
        ROLE_DISPLAY_NAMES,
        department_hour_targets,
        department_max_hours,
        primary_department_for_employee,
        front_desk_enabled,
        output_path,
    )
    return status
