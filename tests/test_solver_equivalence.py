"""Semantic equivalence, constraint, and single-worker regression tests for the CP-SAT solver."""

from __future__ import annotations

import io
import re
from contextlib import redirect_stdout
from pathlib import Path

import pandas as pd
from ortools.sat.python import cp_model

from scheduler.config import (
    COLLABORATION_MINIMUM_HOURS,
    DAY_NAMES,
    DEPARTMENT_HOUR_THRESHOLD,
    DEPARTMENT_LARGE_DEVIATION_PENALTY,
    DEPARTMENT_SCARCITY_BASE_WEIGHT,
    DEPARTMENT_UNITS_PER_HOUR,
    EMPLOYEE_LARGE_DEVIATION_PENALTY,
    FAVOR_DEPARTMENT_TARGET_MULTIPLIER,
    FAVOR_TARGET_MULTIPLIER,
    FAVORED_DEPARTMENT_DUAL_PENALTY,
    FAVORED_DEPARTMENT_FOCUSED_BONUS,
    FAVORED_EMPLOYEE_DEPT_BONUS,
    FAVORED_FRONT_DESK_DEPT_BONUS,
    FAVORED_HOURS_BONUS_WEIGHT,
    FAVORED_MAX_SLOTS,
    FAVORED_MIN_SLOTS,
    FRONT_DESK_COVERAGE_WEIGHT,
    FRONT_DESK_ROLE,
    LARGE_DEVIATION_SLOT_THRESHOLD,
    MAX_SLOTS,
    MIN_FRONT_DESK_SLOTS,
    MIN_SLOTS,
    OBJECTIVE_WEIGHTS,
    TIME_SLOT_STARTS,
    TIMESET_BONUS_WEIGHT,
    TRAINING_MIN_SLOTS,
    TRAINING_OVERLAP_BONUS,
    TRAINING_OVERLAP_WEIGHT,
    TRAINING_TARGET_FRACTION,
    YEAR_TARGET_MULTIPLIERS,
    hours_to_slots,
    legacy_per_slot_weight,
)
from scheduler.domain.models import (
    EqualityRequest,
    FavoredEmployeeDepartment,
    ShiftTimePreference,
    TimesetRequest,
    TrainingRequest,
)
from scheduler.engine.solver import (
    _build_scheduling_model,
    _minimum_department_block_slots,
    _minimum_shift_slots,
    _preferred_shift_slots,
    _shift_length_day_score,
    solve_schedule,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_employee_row(
    name: str,
    roles: str,
    target_hours: float,
    max_hours: float,
    year: int,
    avail_by_day: dict[str, set[int]],
) -> dict[str, object]:
    row: dict[str, object] = {
        "name": name,
        "roles": roles,
        "target_hours": target_hours,
        "max_hours": max_hours,
        "year": year,
    }
    for day in DAY_NAMES:
        allowed = avail_by_day.get(day, set())
        for idx, time_str in enumerate(TIME_SLOT_STARTS):
            row[f"{day}_{time_str}"] = 1 if idx in allowed else 0
    return row


def _contiguous_blocks(slots: list[int]) -> list[tuple[int, int]]:
    if not slots:
        return []
    blocks: list[tuple[int, int]] = []
    start = prev = slots[0]
    for s in slots[1:]:
        if s == prev + 1:
            prev = s
        else:
            blocks.append((start, prev))
            start = prev = s
    blocks.append((start, prev))
    return blocks


def _evaluate_schedule_reference(
    built: dict,
    solver: cp_model.CpSolver,
    *,
    staff_rows: list[dict[str, object]],
    favored_employees: dict[str, float] | None = None,
    favored_departments: dict[str, float] | None = None,
    favored_frontdesk_departments: dict[str, float] | None = None,
    favored_employee_depts: list[FavoredEmployeeDepartment] | None = None,
    shift_time_preferences: list[ShiftTimePreference] | None = None,
    equality_requests: list[EqualityRequest] | None = None,
    enforce_min_dept_block: bool = True,
    enforce_favored_two_hour_minimum: bool = True,
) -> float:
    """Independently verify hard constraints and compute the exact reference objective."""
    employees = built["employees"]
    days = built["days"]
    T = built["T"]
    department_roles = built["department_roles"]
    all_roles = built["all_roles_including_forced"]
    qual = built["qual"]
    work = built["work"]
    assign = built["assign"]
    unavailable = built["unavailable"]
    forced_assignments = built["forced_assignments"]
    forced_days = {(e, d) for (e, d, _, _) in forced_assignments}
    forced_gap_days = built["forced_employee_days_with_gaps"]
    front_desk_enabled = built["front_desk_enabled"]
    primary_dept = built["primary_department_for_employee"]
    dept_targets = built["department_hour_targets"]
    dept_max = built["department_max_hours"]
    weekly_limits = built["weekly_hour_limits"]
    target_hours_map = built["target_weekly_hours"]

    fav_emps = {k.strip().lower(): v for k, v in (favored_employees or {}).items()}
    fav_depts = {k.strip().lower(): v for k, v in (favored_departments or {}).items()}
    fav_fd_depts = {k.strip().lower(): v for k, v in (favored_frontdesk_departments or {}).items()}
    years = {str(r["name"]): int(r["year"]) for r in staff_rows}

    # Extract boolean assignment grid
    assigned: dict[tuple[str, str, int], list[str]] = {}
    working: dict[tuple[str, str, int], int] = {}
    for e in employees:
        for d in days:
            for t in T:
                roles_here = [
                    r for r in all_roles
                    if (e, d, t, r) in assign and solver.value(assign[(e, d, t, r)])
                ]
                w_val = int(solver.value(work[(e, d, t)])) if (e, d, t) in work else 0
                assert len(roles_here) <= 1, f"Multiple roles for {e} on {d} slot {t}: {roles_here}"
                assert w_val == len(roles_here), f"work/assign mismatch for {e} on {d} slot {t}"
                if w_val:
                    assert t not in unavailable.get(e, {}).get(d, []), f"Unavailable work for {e} on {d} slot {t}"
                    role = roles_here[0]
                    assert role in qual[e] or (e, d, t, role) in forced_assignments
                assigned[(e, d, t)] = roles_here
                working[(e, d, t)] = w_val

    for (e, d, t, r) in forced_assignments:
        assert assigned[(e, d, t)] == [r], f"Forced timeset missing: {(e, d, t, r)}"

    # Front desk capacity and supervision
    if front_desk_enabled:
        for d in days:
            for t in T:
                fd_count = sum(1 for e in employees if FRONT_DESK_ROLE in assigned[(e, d, t)])
                assert fd_count <= 1
                any_work = sum(working[(e, d, t)] for e in employees)
                if any_work > 0:
                    assert fd_count == 1, f"Unsupervised work at {d} slot {t}"

    # Shift & role contiguity and min/max lengths
    day_has_forced_fd = {
        d: any(r == FRONT_DESK_ROLE and fd == d for (_, fd, _, r) in forced_assignments)
        for d in days
    }
    for e in employees:
        is_fav = e.lower() in fav_emps
        min_shift = _minimum_shift_slots(
            is_favored=is_fav,
            enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
            standard_min_slots=MIN_SLOTS,
            favored_min_slots=FAVORED_MIN_SLOTS,
        )
        std_max = FAVORED_MAX_SLOTS if is_fav else MAX_SLOTS
        for d in days:
            w_slots = [t for t in T if working[(e, d, t)]]
            if w_slots:
                blocks = _contiguous_blocks(w_slots)
                max_blocks = 2 if (e, d) in forced_gap_days else 1
                assert len(blocks) <= max_blocks
                forced_cnt = sum(1 for (fe, fd, _, _) in forced_assignments if fe == e and fd == d)
                assert len(w_slots) <= max(std_max, forced_cnt)
                if (e, d) not in forced_days:
                    assert len(w_slots) >= min_shift

            for r in all_roles:
                r_slots = [t for t in T if r in assigned[(e, d, t)]]
                if not r_slots:
                    continue
                r_blocks = _contiguous_blocks(r_slots)
                assert len(r_blocks) == 1
                has_forced_r = any(fe == e and fd == d and fr == r for (fe, fd, _, fr) in forced_assignments)
                if r == FRONT_DESK_ROLE:
                    if not has_forced_r and not day_has_forced_fd[d]:
                        min_fd = FAVORED_MIN_SLOTS if is_fav else MIN_FRONT_DESK_SLOTS
                        assert len(r_slots) >= max(FAVORED_MIN_SLOTS, min_fd)
                elif not has_forced_r:
                    if enforce_min_dept_block:
                        min_d = _minimum_department_block_slots(
                            is_favored=is_fav,
                            enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
                            standard_min_slots=MIN_SLOTS,
                            favored_min_slots=FAVORED_MIN_SLOTS,
                        )
                        assert len(r_slots) >= max(FAVORED_MIN_SLOTS, min_d)
                    else:
                        assert len(r_slots) >= FAVORED_MIN_SLOTS

    # Compute exact reference objective
    score = 0.0

    # 1. Front desk coverage
    if front_desk_enabled:
        fd_covered = sum(
            1
            for d in days
            for t in T
            if any(FRONT_DESK_ROLE in assigned[(e, d, t)] for e in employees)
        )
        score += FRONT_DESK_COVERAGE_WEIGHT * fd_covered

    # 2. Department metrics
    dept_focused = {
        r: sum(1 for e in employees for d in days for t in T if r in assigned[(e, d, t)])
        for r in department_roles
    }
    fd_slots_by_emp = {
        e: (
            sum(1 for d in days for t in T if FRONT_DESK_ROLE in assigned[(e, d, t)])
            if front_desk_enabled
            else 0
        )
        for e in employees
    }
    dept_dual = {
        r: sum(fd_slots_by_emp[e] for e in employees if primary_dept.get(e) == r)
        for r in department_roles
    }
    dept_eff_units = {r: 2 * dept_focused[r] + dept_dual[r] for r in department_roles}

    # Department total units
    score += OBJECTIVE_WEIGHTS.department_total * sum(dept_eff_units.values())

    # Department targets & large deviations
    thresh_u = int(round(DEPARTMENT_HOUR_THRESHOLD * DEPARTMENT_UNITS_PER_HOUR))
    for r in department_roles:
        assert dept_eff_units[r] <= int(round(dept_max[r] * DEPARTMENT_UNITS_PER_HOUR))
        target_h = dept_targets.get(r)
        if target_h is None:
            continue
        cap_h = sum(weekly_limits.get(e, 0) for e in employees if r in qual[e])
        adj_h = min(target_h, cap_h, dept_max.get(r, cap_h))
        target_u = int(round(adj_h * DEPARTMENT_UNITS_PER_HOUR))
        over = max(0, dept_eff_units[r] - target_u)
        under = max(0, target_u - dept_eff_units[r])
        favor_mult = FAVOR_DEPARTMENT_TARGET_MULTIPLIER * fav_depts[r] if r in fav_depts else 1.0
        score -= OBJECTIVE_WEIGHTS.department_target * favor_mult * (over + under)
        score -= favor_mult * DEPARTMENT_LARGE_DEVIATION_PENALTY * (int(over >= thresh_u) + int(under >= thresh_u))

    # Department spread, day coverage, collaboration
    for r in department_roles:
        spread = sum(
            1 for d in days for t in T if any(r in assigned[(e, d, t)] for e in employees)
        )
        score += OBJECTIVE_WEIGHTS.department_spread * spread
        days_cov = sum(
            1 for d in days if any(r in assigned[(e, d, t)] for e in employees for t in T)
        )
        score += OBJECTIVE_WEIGHTS.department_day_coverage * days_cov
        if r in COLLABORATION_MINIMUM_HOURS and COLLABORATION_MINIMUM_HOURS[r] > 0:
            collab_min = hours_to_slots(COLLABORATION_MINIMUM_HOURS[r])
            collab_cnt = sum(
                1 for d in days for t in T
                if sum(1 for e in employees if r in assigned[(e, d, t)]) >= 2
            )
            score -= OBJECTIVE_WEIGHTS.collaborative_hours * max(0, collab_min - collab_cnt)

    # Employee targets, large deviations, shift length, favored fill bonus
    for e in employees:
        tot = sum(working[(e, d, t)] for d in days for t in T)
        t_slots = hours_to_slots(target_hours_map[e])
        over = max(0, tot - t_slots)
        under = max(0, t_slots - tot)
        y_mult = YEAR_TARGET_MULTIPLIERS.get(years[e], 1.0)
        f_mult = FAVOR_TARGET_MULTIPLIER * fav_emps[e.lower()] if e.lower() in fav_emps else 1.0
        score -= OBJECTIVE_WEIGHTS.target_adherence * f_mult * y_mult * (over + under)
        score -= f_mult * EMPLOYEE_LARGE_DEVIATION_PENALTY * (
            int(over >= LARGE_DEVIATION_SLOT_THRESHOLD) + int(under >= LARGE_DEVIATION_SLOT_THRESHOLD)
        )
        if e.lower() in fav_emps:
            score += FAVORED_HOURS_BONUS_WEIGHT * int(fav_emps[e.lower()] * 10) * tot

        std_max = FAVORED_MAX_SLOTS if e.lower() in fav_emps else MAX_SLOTS
        pref_slots = _preferred_shift_slots(std_max)
        for d in days:
            d_slots = sum(working[(e, d, t)] for t in T)
            score += OBJECTIVE_WEIGHTS.shift_length * _shift_length_day_score(d_slots, preferred_slots=pref_slots)

    # Front desk scarcity & underclassmen
    if front_desk_enabled:
        dept_sizes = {r: sum(1 for e in employees if r in qual[e]) for r in department_roles}
        for e in employees:
            score -= OBJECTIVE_WEIGHTS.underclassmen_front_desk * years[e] * fd_slots_by_emp[e]
            e_depts = [r for r in qual[e] if r != FRONT_DESK_ROLE and r in department_roles]
            if e_depts:
                min_sz = min(dept_sizes[r] for r in e_depts)
                score -= OBJECTIVE_WEIGHTS.department_scarcity * (DEPARTMENT_SCARCITY_BASE_WEIGHT / min_sz) * fd_slots_by_emp[e]

    # Favored department / front-desk dept / employee-dept bonuses
    for r, mult in fav_depts.items():
        score += mult * (FAVORED_DEPARTMENT_FOCUSED_BONUS * dept_focused[r] - FAVORED_DEPARTMENT_DUAL_PENALTY * dept_dual[r])
    if front_desk_enabled:
        for r, mult in fav_fd_depts.items():
            fd_sum = sum(fd_slots_by_emp[e] for e in employees if r in qual[e])
            score += mult * FAVORED_FRONT_DESK_DEPT_BONUS * fd_sum
    for fed in favored_employee_depts or []:
        cnt = sum(1 for d in days for t in T if fed.department in assigned[(fed.employee, d, t)])
        score += int((fed.multiplier or 1.0) * FAVORED_EMPLOYEE_DEPT_BONUS) * cnt

    # Training overlap
    for idx, tr in enumerate(built["validated_training"]):
        dept = tr["department"]
        p1, p2 = tr["trainee_one"], tr["trainee_two"]
        overlap = sum(
            1 for d in days for t in T
            if dept in assigned[(p1, d, t)] and dept in assigned[(p2, d, t)]
        )
        avail_ov = built["training_available_overlap"].get(idx, 0)
        goal = min(tr["goal_slots"], avail_ov) if avail_ov > 0 else tr["goal_slots"]
        score += TRAINING_OVERLAP_BONUS * overlap
        score -= TRAINING_OVERLAP_WEIGHT * max(0, goal - overlap)

    # Equality pairs
    eq_w = legacy_per_slot_weight(200)
    for eq in equality_requests or []:
        c1 = sum(1 for d in days for t in T if eq.department in assigned[(eq.employee1, d, t)])
        c2 = sum(1 for d in days for t in T if eq.department in assigned[(eq.employee2, d, t)])
        score -= eq_w * abs(c1 - c2)

    # Office coverage, single coverage, morning preference, shift time preferences
    total_work = sum(working.values())
    score += OBJECTIVE_WEIGHTS.office_coverage * (total_work - len(days) * len(T))
    single_cnt = sum(
        1 for d in days for t in T if sum(working[(e, d, t)] for e in employees) == 1
    )
    score -= OBJECTIVE_WEIGHTS.single_coverage * single_cnt
    morning_cutoff = hours_to_slots(4)
    morning_cnt = sum(working[(e, d, t)] for e in employees for d in days for t in T if t < morning_cutoff)
    score += OBJECTIVE_WEIGHTS.morning_preference * morning_cnt
    shift_pref_w = legacy_per_slot_weight(15)
    for pref in shift_time_preferences or []:
        if pref.preference == "morning":
            cnt = sum(working[(pref.employee, pref.day, t)] for t in T if t < morning_cutoff)
        else:
            cnt = sum(working[(pref.employee, pref.day, t)] for t in T if t >= morning_cutoff)
        score += shift_pref_w * cnt

    # Timeset bonus
    score += TIMESET_BONUS_WEIGHT * len(forced_assignments)
    return score


def test_slim_model_hard_constraints_and_exact_objective(tmp_path):
    """Compact feature-rich fixture (FD enabled + disabled) matches independent reference semantics."""
    staff_csv = tmp_path / "staff.csv"
    req_csv = tmp_path / "req.csv"

    # Include short unworkable availability fragments (< 2h), multi-role staff, and gaps
    staff_rows = [
        _make_employee_row(
            "Alice", "front_desk,marketing", 6, 10, 1,
            {"Mon": set(range(0, 18)) | set(range(24, 30)), "Tue": set(range(0, 24)), "Wed": set(range(0, 18))},
        ),
        _make_employee_row(
            "Bob", "front_desk,marketing,events", 6, 10, 3,
            {"Mon": set(range(0, 30)), "Tue": set(range(0, 24)), "Wed": set(range(0, 6)) | set(range(12, 30))},
        ),
        _make_employee_row(
            "Cara", "marketing,events", 4, 8, 2,
            {"Mon": set(range(0, 24)), "Tue": set(range(6, 24)), "Thu": set(range(0, 18))},
        ),
        _make_employee_row(
            "Dan", "front_desk,events", 4, 8, 4,
            {"Mon": set(range(0, 24)), "Tue": set(range(0, 24)), "Thu": set(range(0, 18))},
        ),
    ]
    pd.DataFrame(staff_rows).to_csv(staff_csv, index=False)
    pd.DataFrame([
        {"department": "Marketing", "target_hours": 6, "max_hours": 14},
        {"department": "Events", "target_hours": 6, "max_hours": 14},
    ]).to_csv(req_csv, index=False)

    kwargs = dict(
        favored_employees={"Alice": 1.5},
        favored_departments={"marketing": 1.2},
        favored_frontdesk_departments={"events": 1.1},
        favored_employee_depts=[FavoredEmployeeDepartment(employee="Bob", department="marketing", multiplier=1.5)],
        training_requests=[TrainingRequest(department="marketing", trainee_one="Alice", trainee_two="Cara")],
        equality_requests=[EqualityRequest(department="events", employee1="Bob", employee2="Dan")],
        shift_time_preferences=[
            ShiftTimePreference(employee="Alice", day="Mon", preference="morning"),
            ShiftTimePreference(employee="Cara", day="Tue", preference="afternoon"),
        ],
        timeset_requests=[
            # Split-shift gap timeset for Bob on Mon + forced FD coverage + unqualified role
            TimesetRequest(employee="Bob", day="Mon", department="marketing", start_slot=0, end_slot=5),
            TimesetRequest(employee="Bob", day="Mon", department="events", start_slot=12, end_slot=17),
            TimesetRequest(employee="Dan", day="Mon", department="front_desk", start_slot=0, end_slot=17),
        ],
    )

    with redirect_stdout(io.StringIO()):
        built = _build_scheduling_model(staff_csv=staff_csv, requirements_csv=req_csv, front_desk_enabled=True, **kwargs)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 10
    status = solver.solve(built["model"])
    assert status in {cp_model.OPTIMAL, cp_model.FEASIBLE}

    ref_obj = _evaluate_schedule_reference(
        built,
        solver,
        staff_rows=staff_rows,
        favored_employees=kwargs["favored_employees"],
        favored_departments=kwargs["favored_departments"],
        favored_frontdesk_departments=kwargs["favored_frontdesk_departments"],
        favored_employee_depts=kwargs["favored_employee_depts"],
        shift_time_preferences=kwargs["shift_time_preferences"],
        equality_requests=kwargs["equality_requests"],
    )
    assert abs(solver.objective_value - ref_obj) < 1e-3

    # Also verify front_desk_enabled=False + enforce_min_dept_block=False branch
    staff_no_fd = [
        _make_employee_row("Cara", "marketing,events", 4, 8, 2, {"Mon": set(range(0, 24)), "Tue": set(range(0, 18))}),
        _make_employee_row("Eve", "marketing,events", 4, 8, 3, {"Mon": set(range(0, 24)), "Tue": set(range(0, 18))}),
    ]
    staff_no_fd_csv = tmp_path / "staff_no_fd.csv"
    pd.DataFrame(staff_no_fd).to_csv(staff_no_fd_csv, index=False)
    with redirect_stdout(io.StringIO()):
        built_no_fd = _build_scheduling_model(
            staff_csv=staff_no_fd_csv,
            requirements_csv=req_csv,
            front_desk_enabled=False,
            enforce_min_dept_block=False,
            equality_requests=[EqualityRequest(department="marketing", employee1="Cara", employee2="Eve")],
        )
    solver_no_fd = cp_model.CpSolver()
    solver_no_fd.parameters.max_time_in_seconds = 5
    status_no_fd = solver_no_fd.solve(built_no_fd["model"])
    assert status_no_fd in {cp_model.OPTIMAL, cp_model.FEASIBLE}
    ref_no_fd = _evaluate_schedule_reference(
        built_no_fd,
        solver_no_fd,
        staff_rows=staff_no_fd,
        equality_requests=[EqualityRequest(department="marketing", employee1="Cara", employee2="Eve")],
        enforce_min_dept_block=False,
    )
    assert abs(solver_no_fd.objective_value - ref_no_fd) < 1e-3


def test_infeasible_timeset_conflicts_remain_infeasible(tmp_path):
    """Variable pruning must preserve INFEASIBLE for unsupervised or unavailable forced timesets."""
    staff_csv = tmp_path / "staff.csv"
    req_csv = tmp_path / "req.csv"

    pd.DataFrame([
        _make_employee_row("Solo", "front_desk,marketing", 2, 6, 2, {"Mon": set(range(0, 18))}),
    ]).to_csv(staff_csv, index=False)
    pd.DataFrame([
        {"department": "Marketing", "target_hours": 2, "max_hours": 6},
    ]).to_csv(req_csv, index=False)

    # 1. Forced department timeset when no one else can supervise front desk
    with redirect_stdout(io.StringIO()):
        built_unsup = _build_scheduling_model(
            staff_csv=staff_csv,
            requirements_csv=req_csv,
            front_desk_enabled=True,
            timeset_requests=[TimesetRequest(employee="Solo", day="Mon", department="marketing", start_slot=0, end_slot=5)],
        )
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(built_unsup["model"]) == cp_model.INFEASIBLE

    # 2. Conflicting forced timesets assigning the same employee to two roles at once
    with redirect_stdout(io.StringIO()):
        built_conflict = _build_scheduling_model(
            staff_csv=staff_csv,
            requirements_csv=req_csv,
            front_desk_enabled=True,
            timeset_requests=[
                TimesetRequest(employee="Solo", day="Mon", department="front_desk", start_slot=0, end_slot=5),
                TimesetRequest(employee="Solo", day="Mon", department="marketing", start_slot=0, end_slot=5),
            ],
        )
    assert solver.solve(built_conflict["model"]) == cp_model.INFEASIBLE


def test_sample_single_worker_feasible_and_results_tab_log_format(tmp_path):
    """Sample instance solves quickly with 1 worker and keeps ResultsTab.tsx stdout contract."""
    sample_staff = REPO_ROOT / "electron-app" / "samples" / "employees.csv"
    sample_req = REPO_ROOT / "electron-app" / "samples" / "requirements.csv"
    out_xlsx = tmp_path / "sample-1w.xlsx"

    buf = io.StringIO()
    with redirect_stdout(buf):
        status = solve_schedule(
            staff_csv=sample_staff,
            requirements_csv=sample_req,
            output_path=out_xlsx,
            solver_max_time=12,
            num_workers=1,
            show_progress=False,
        )
    logs = buf.getvalue()

    assert status in {cp_model.OPTIMAL, cp_model.FEASIBLE}
    assert out_xlsx.exists()

    # Verify every parseSolverStats regex from electron-app/src/renderer/components/tabs/ResultsTab.tsx
    assert re.search(r"- (\d+) employees", logs)
    assert re.search(r"- (\d+) days", logs)
    assert re.search(r"- (\d+) time slots per day", logs)
    assert re.search(r"- (\d+) assignment variables", logs)
    c_match = re.search(r"- ([\d,]+) constraints", logs)
    v_match = re.search(r"- ([\d,]+) total variables", logs)
    assert c_match and v_match
    total_vars = int(v_match.group(1).replace(",", ""))
    assert total_vars < 12000, f"Expected slimmed model (<12k vars), got {total_vars}"


def test_department_scarcity_weight_override_scales_linearly(tmp_path):
    """department_scarcity_weight_override must scale scarcity linearly, not quadratically."""
    staff_csv = tmp_path / "staff.csv"
    req_csv = tmp_path / "req.csv"

    # Alice is forced onto front_desk for 6 slots and is the sole Marketing member (min_dept_size = 1).
    pd.DataFrame([
        _make_employee_row("Alice", "front_desk,marketing", 1, 4, 2, {"Mon": set(range(0, 6))}),
    ]).to_csv(staff_csv, index=False)
    pd.DataFrame([
        {"department": "Marketing", "target_hours": 1, "max_hours": 4},
    ]).to_csv(req_csv, index=False)

    forced = [TimesetRequest(employee="Alice", day="Mon", department="front_desk", start_slot=0, end_slot=6)]
    objectives = {}
    for w in (0, 5, 10):
        with redirect_stdout(io.StringIO()):
            built = _build_scheduling_model(
                staff_csv=staff_csv,
                requirements_csv=req_csv,
                front_desk_enabled=True,
                timeset_requests=forced,
                department_scarcity_weight_override=w,
            )
        solver = cp_model.CpSolver()
        assert solver.solve(built["model"]) == cp_model.OPTIMAL
        objectives[w] = solver.objective_value

    # Expected penalty per slot: w * (DEPARTMENT_SCARCITY_BASE_WEIGHT / 1) * 6 slots = 60 * w
    assert abs((objectives[0] - objectives[5]) - (5 * DEPARTMENT_SCARCITY_BASE_WEIGHT * 6)) < 1e-3
    assert abs((objectives[0] - objectives[10]) - (10 * DEPARTMENT_SCARCITY_BASE_WEIGHT * 6)) < 1e-3

