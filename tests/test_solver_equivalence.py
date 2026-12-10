"""Bidirectional equivalence, constraint, diagnostic, and solver regression tests."""

from __future__ import annotations

import io
import random
import re
from collections import defaultdict
from contextlib import redirect_stdout
from pathlib import Path

import pandas as pd
import pytest
from ortools.sat.python import cp_model

from scheduler.cli import main as cli_main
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
    SHIFT_LENGTH_DAILY_COST,
    T_SLOTS,
    TARGET_HARD_DELTA_HOURS,
    TIME_SLOT_STARTS,
    TIMESET_BONUS_WEIGHT,
    TRAINING_MIN_SLOTS,
    TRAINING_OVERLAP_BONUS,
    TRAINING_OVERLAP_WEIGHT,
    TRAINING_TARGET_FRACTION,
    UNIVERSAL_WEEKLY_HOUR_CAP,
    YEAR_TARGET_MULTIPLIERS,
    hours_to_slots,
    legacy_per_slot_weight,
)
from scheduler.data_access.department_loader import load_department_requirements
from scheduler.data_access.staff_loader import load_staff_data
from scheduler.domain.models import (
    EqualityRequest,
    FavoredEmployeeDepartment,
    ShiftTimePreference,
    TimesetRequest,
    TrainingRequest,
    normalize_department_name,
)
from scheduler.engine import solver as solver_mod
from scheduler.engine.solver import (
    _build_scheduling_model,
    _minimum_department_block_slots,
    _minimum_shift_slots,
    _preferred_shift_slots,
    solve_schedule,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
H = 6  # 10-minute slots per hour


def _write_scenario_csvs(
    tmp_path: Path,
    staff: list[tuple[str, str, float, float, int, dict[str, list[tuple[int, int]]]]],
    reqs: list[tuple[str, float, float]],
) -> tuple[Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    staff_csv = tmp_path / "staff.csv"
    req_csv = tmp_path / "req.csv"
    rows = []
    for name, roles, tgt, mx, yr, avail in staff:
        row: dict[str, object] = {
            "name": name,
            "roles": roles,
            "target_hours": tgt,
            "max_hours": mx,
            "year": yr,
        }
        for d in DAY_NAMES:
            allowed: set[int] = set()
            for a, b in avail.get(d, []):
                allowed.update(range(a, b))
            for idx, ts in enumerate(TIME_SLOT_STARTS):
                row[f"{d}_{ts}"] = 1 if idx in allowed else 0
        rows.append(row)
    pd.DataFrame(rows).to_csv(staff_csv, index=False)
    pd.DataFrame(
        [{"department": d, "target_hours": t, "max_hours": m} for d, t, m in reqs]
    ).to_csv(req_csv, index=False)
    return staff_csv, req_csv


def _build_reference_model(
    staff_csv: Path,
    requirements_csv: Path,
    *,
    front_desk_enabled: bool = True,
    enforce_min_dept_block: bool = True,
    enforce_favored_two_hour_minimum: bool = True,
    favored_employees: dict[str, float] | None = None,
    favored_departments: dict[str, float] | None = None,
    favored_frontdesk_departments: dict[str, float] | None = None,
    favored_employee_depts: list[FavoredEmployeeDepartment] | None = None,
    training_requests: list[TrainingRequest] | None = None,
    equality_requests: list[EqualityRequest] | None = None,
    shift_time_preferences: list[ShiftTimePreference] | None = None,
    timeset_requests: list[TimesetRequest] | None = None,
    min_slots_override: int | None = None,
    max_slots_override: int | None = None,
    favored_student_min_shift_hours_override: float | None = None,
    training_min_hours_override: float | None = None,
    year1_target_multiplier_override: float | None = None,
    department_scarcity_weight_override: int | None = None,
) -> tuple[cp_model.CpModel, dict[tuple[str, str, int], int], dict[tuple[str, str, int, str], int]]:
    """Independent, unpruned dense CP-SAT reference built directly from specification rules."""
    min_slots = min_slots_override if min_slots_override is not None else MIN_SLOTS
    max_slots = max_slots_override if max_slots_override is not None else MAX_SLOTS
    fav_min_slots = (
        hours_to_slots(favored_student_min_shift_hours_override)
        if favored_student_min_shift_hours_override is not None
        else FAVORED_MIN_SLOTS
    )
    training_min_slots = (
        hours_to_slots(training_min_hours_override)
        if training_min_hours_override is not None
        else TRAINING_MIN_SLOTS
    )
    year_mults = dict(YEAR_TARGET_MULTIPLIERS)
    if year1_target_multiplier_override is not None:
        year_mults[1] = year1_target_multiplier_override
    scarcity_w = (
        department_scarcity_weight_override
        if department_scarcity_weight_override is not None
        else OBJECTIVE_WEIGHTS.department_scarcity
    )

    staff_data = load_staff_data(staff_csv, travel_buffer_slots=1, front_desk_enabled=front_desk_enabled)
    dept_reqs = load_department_requirements(requirements_csv)

    employees = staff_data.employees
    qual = {e: set(rs) for e, rs in staff_data.qual.items()}
    unavailable = staff_data.unavailable
    weekly_limits = staff_data.weekly_hour_limits
    target_hours_map = staff_data.target_weekly_hours
    emp_year = staff_data.employee_year
    days = DAY_NAMES
    T = T_SLOTS

    department_roles = [r for r in dept_reqs.targets.keys() if r != FRONT_DESK_ROLE]
    roles = ([FRONT_DESK_ROLE] if front_desk_enabled else []) + department_roles
    dept_sizes = {r: sum(1 for e in employees if r in qual[e]) for r in department_roles}
    primary_dept = {
        e: (
            sorted([r for r in department_roles if r in qual[e]], key=lambda r: (dept_sizes[r], r))[0]
            if any(r in qual[e] for r in department_roles)
            else None
        )
        for e in employees
    }

    fav_emps = {k.strip().lower(): v for k, v in (favored_employees or {}).items()}
    fav_depts = {normalize_department_name(k): v for k, v in (favored_departments or {}).items()}
    fav_fd_depts = {normalize_department_name(k): v for k, v in (favored_frontdesk_departments or {}).items()}

    emp_lookup = {e.lower(): e for e in employees}
    day_lookup = {d.lower(): d for d in days}
    forced: set[tuple[str, str, int, str]] = set()
    for req in timeset_requests or []:
        e = emp_lookup[req.employee.strip().lower()]
        d = day_lookup[req.day.strip().lower()]
        r = normalize_department_name(req.department)
        for t in range(req.start_slot, req.end_slot):
            forced.add((e, d, t, r))

    forced_days = {(e, d) for (e, d, _, _) in forced}
    emp_day_forced: dict[tuple[str, str], set[int]] = defaultdict(set)
    for (e, d, t, _) in forced:
        emp_day_forced[(e, d)].add(t)
    gap_days = {
        k
        for k, s in emp_day_forced.items()
        if any(b - a > 1 for a, b in zip(sorted(s), sorted(s)[1:]))
    }
    all_roles = list(set(roles) | {r for (_, _, _, r) in forced})

    model = cp_model.CpModel()

    # Dense unpruned work & assign variables
    work = {(e, d, t): model.new_bool_var(f"ref_w[{e},{d},{t}]") for e in employees for d in days for t in T}
    assign = {
        (e, d, t, r): model.new_bool_var(f"ref_a[{e},{d},{t},{r}]")
        for e in employees
        for d in days
        for t in T
        for r in all_roles
        if r in qual[e] or (e, d, t, r) in forced
    }

    # Forced assignments & unavailability
    for (e, d, t, r) in forced:
        model.add(work[(e, d, t)] == 1)
        model.add(assign[(e, d, t, r)] == 1)
    for e in employees:
        for d in days:
            for t in unavailable.get(e, {}).get(d, []):
                if t in T:
                    model.add(work[(e, d, t)] == 0)

    # Shift contiguity, min/max daily shift length
    works_today = {}
    for e in employees:
        is_fav = e.lower() in fav_emps
        min_shift = _minimum_shift_slots(
            is_favored=is_fav,
            enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
            standard_min_slots=min_slots,
            favored_min_slots=fav_min_slots,
        )
        std_max = FAVORED_MAX_SLOTS if is_fav else max_slots
        for d in days:
            s_vars = [model.new_bool_var(f"rs[{e},{d},{t}]") for t in T]
            e_vars = [model.new_bool_var(f"re[{e},{d},{t}]") for t in T]
            max_blocks = 2 if (e, d) in gap_days else 1
            model.add(sum(s_vars) <= max_blocks)
            model.add(sum(s_vars) == sum(e_vars))
            model.add(work[(e, d, 0)] == s_vars[0])
            for t in T[1:]:
                model.add(work[(e, d, t)] - work[(e, d, t - 1)] == s_vars[t] - e_vars[t - 1])
            model.add(e_vars[T[-1]] == work[(e, d, T[-1])])

            day_tot = sum(work[(e, d, t)] for t in T)
            wt = model.new_bool_var(f"rwt[{e},{d}]")
            works_today[(e, d)] = wt
            model.add(day_tot >= 1).only_enforce_if(wt)
            model.add(day_tot == 0).only_enforce_if(wt.Not())
            if (e, d) not in forced_days:
                model.add(day_tot >= min_shift).only_enforce_if(wt)
            model.add(day_tot <= max(std_max, len(emp_day_forced.get((e, d), ()))))

    # Single role per slot + front desk supervision + front desk max capacity
    for e in employees:
        for d in days:
            for t in T:
                r_vars = [assign[(e, d, t, r)] for r in all_roles if (e, d, t, r) in assign]
                if r_vars:
                    model.add(sum(r_vars) == work[(e, d, t)])
                else:
                    model.add(work[(e, d, t)] == 0)
                if front_desk_enabled:
                    fd_sum = sum(assign.get((emp, d, t, FRONT_DESK_ROLE), 0) for emp in employees)
                    for r in department_roles:
                        if (e, d, t, r) in assign:
                            model.add(fd_sum >= 1).only_enforce_if(assign[(e, d, t, r)])

    # Front desk contiguity & minimum (Step 9B: applies across all slots even when unqualified)
    day_has_forced_fd = {
        d: any(r == FRONT_DESK_ROLE and fd == d for (_, fd, _, r) in forced)
        for d in days
    }
    if front_desk_enabled:
        for e in employees:
            if not any((e, d, t, FRONT_DESK_ROLE) in assign for d in days for t in T):
                continue
            is_fav = e.lower() in fav_emps
            min_fd = fav_min_slots if is_fav else MIN_FRONT_DESK_SLOTS
            for d in days:
                fs = {t: model.new_bool_var(f"rfs[{e},{d},{t}]") for t in T if (e, d, t, FRONT_DESK_ROLE) in assign}
                fe = {t: model.new_bool_var(f"rfe[{e},{d},{t}]") for t in T if (e, d, t, FRONT_DESK_ROLE) in assign}
                model.add(sum(fs.values()) <= 1)
                model.add(sum(fs.values()) == sum(fe.values()))
                model.add(assign.get((e, d, 0, FRONT_DESK_ROLE), 0) == fs.get(0, 0))
                for t in T[1:]:
                    model.add(
                        assign.get((e, d, t, FRONT_DESK_ROLE), 0) - assign.get((e, d, t - 1, FRONT_DESK_ROLE), 0)
                        == fs.get(t, 0) - fe.get(t - 1, 0)
                    )
                model.add(fe.get(T[-1], 0) == assign.get((e, d, T[-1], FRONT_DESK_ROLE), 0))
                has_forced_fd = any(fe_ == e and fd_ == d and fr_ == FRONT_DESK_ROLE for (fe_, fd_, _, fr_) in forced)
                if not has_forced_fd and not day_has_forced_fd[d]:
                    fd_tot = sum(assign.get((e, d, t, FRONT_DESK_ROLE), 0) for t in T)
                    for k in range(1, min_fd):
                        model.add(fd_tot != k)

    # Role contiguity & minimum duration (Step 9C: links only consecutive existing assign vars)
    for e in employees:
        is_fav = e.lower() in fav_emps
        for d in days:
            for r in all_roles:
                present = [t for t in T if (e, d, t, r) in assign]
                if not present:
                    continue
                rs = {t: model.new_bool_var(f"rrs[{e},{d},{t},{r}]") for t in present}
                re_ = {t: model.new_bool_var(f"rre[{e},{d},{t},{r}]") for t in present}
                model.add(sum(rs.values()) <= 1)
                model.add(sum(rs.values()) == sum(re_.values()))
                model.add(assign[(e, d, present[0], r)] == rs[present[0]])
                for t in T[1:]:
                    if (e, d, t, r) in assign and (e, d, t - 1, r) in assign:
                        model.add(assign[(e, d, t, r)] - assign[(e, d, t - 1, r)] == rs[t] - re_[t - 1])
                if (e, d, T[-1], r) in assign:
                    model.add(re_[T[-1]] == assign[(e, d, T[-1], r)])

                has_forced_r = any(fe_ == e and fd_ == d and fr_ == r for (fe_, fd_, _, fr_) in forced)
                fd_exempt = r == FRONT_DESK_ROLE and day_has_forced_fd[d]
                rtot = sum(assign[(e, d, t, r)] for t in present)
                if not has_forced_r and not fd_exempt:
                    for k in range(1, fav_min_slots):
                        model.add(rtot != k)
                if enforce_min_dept_block and r != FRONT_DESK_ROLE and not has_forced_r:
                    min_dept = _minimum_department_block_slots(
                        is_favored=is_fav,
                        enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
                        standard_min_slots=min_slots,
                        favored_min_slots=fav_min_slots,
                    )
                    for k in range(fav_min_slots, min_dept):
                        model.add(rtot != k)

    # Step 9D: cross-department 1h+1h split restriction
    if enforce_min_dept_block:
        for e in employees:
            for d in days:
                one_hr_flags = []
                for r in department_roles:
                    rtot = sum(assign[(e, d, t, r)] for t in T if (e, d, t, r) in assign)
                    flag = model.new_bool_var(f"r1h[{e},{d},{r}]")
                    model.add(rtot == fav_min_slots).only_enforce_if(flag)
                    model.add(rtot != fav_min_slots).only_enforce_if(flag.Not())
                    one_hr_flags.append(flag)
                dtot = sum(work[(e, d, t)] for t in T)
                is_min = model.new_bool_var(f"rmin[{e},{d}]")
                model.add(dtot == min_slots).only_enforce_if(is_min)
                model.add(dtot != min_slots).only_enforce_if(is_min.Not())
                model.add(sum(one_hr_flags) <= 1).only_enforce_if(is_min)

    # Front desk coverage
    fd_cov_score = 0
    if front_desk_enabled:
        for d in days:
            for t in T:
                fd_vars = [assign[(e, d, t, FRONT_DESK_ROLE)] for e in employees if (e, d, t, FRONT_DESK_ROLE) in assign]
                model.add(sum(fd_vars) <= 1)
                has_fd = model.new_bool_var(f"rfd[{d},{t}]")
                model.add(sum(fd_vars) >= 1).only_enforce_if(has_fd)
                model.add(sum(fd_vars) == 0).only_enforce_if(has_fd.Not())
                fd_cov_score += FRONT_DESK_COVERAGE_WEIGHT * has_fd

    # Department effective units, max cap, targets, spread, day coverage, collaboration
    dept_assign = {
        r: sum(assign[(e, d, t, r)] for e in employees for d in days for t in T if (e, d, t, r) in assign)
        for r in department_roles
    }
    fd_by_emp = {
        e: (sum(assign[(e, d, t, FRONT_DESK_ROLE)] for d in days for t in T if (e, d, t, FRONT_DESK_ROLE) in assign) if front_desk_enabled else 0)
        for e in employees
    }
    dual_fd = {
        r: sum(fd_by_emp[e] for e in employees if primary_dept[e] == r)
        for r in department_roles
    }
    dept_units = {r: 2 * dept_assign[r] + dual_fd[r] for r in department_roles}

    dept_target_score = 0
    dept_large_pen = 0
    thresh_u = int(round(DEPARTMENT_HOUR_THRESHOLD * DEPARTMENT_UNITS_PER_HOUR))
    for r in department_roles:
        max_u = int(round(dept_reqs.max_hours[r] * DEPARTMENT_UNITS_PER_HOUR))
        model.add(dept_units[r] <= max_u)
        tgt_h = dept_reqs.targets.get(r)
        if tgt_h is None:
            continue
        cap_h = sum(weekly_limits.get(e, 0) for e in employees if r in qual[e])
        adj_h = min(tgt_h, cap_h, dept_reqs.max_hours.get(r, cap_h))
        tgt_u = int(round(adj_h * DEPARTMENT_UNITS_PER_HOUR))
        over = model.new_int_var(0, 400, f"rdo[{r}]")
        under = model.new_int_var(0, 400, f"rdu[{r}]")
        model.add(dept_units[r] == tgt_u + over - under)
        fm = FAVOR_DEPARTMENT_TARGET_MULTIPLIER * fav_depts[r] if r in fav_depts else 1.0
        dept_target_score -= fm * (over + under)
        lo = model.new_bool_var(f"rdlo[{r}]")
        lu = model.new_bool_var(f"rdlu[{r}]")
        model.add(over >= thresh_u).only_enforce_if(lo)
        model.add(over < thresh_u).only_enforce_if(lo.Not())
        model.add(under >= thresh_u).only_enforce_if(lu)
        model.add(under < thresh_u).only_enforce_if(lu.Not())
        dept_large_pen -= fm * DEPARTMENT_LARGE_DEVIATION_PENALTY * (lo + lu)

    dept_spread = 0
    dept_day_cov = 0
    collab_score = 0
    for r in department_roles:
        c_vars = []
        for d in days:
            day_r = [assign[(e, d, t, r)] for e in employees for t in T if (e, d, t, r) in assign]
            if day_r:
                hd = model.new_bool_var(f"rhd[{r},{d}]")
                model.add(sum(day_r) >= 1).only_enforce_if(hd)
                model.add(sum(day_r) == 0).only_enforce_if(hd.Not())
                dept_day_cov += hd
            for t in T:
                rv = [assign[(e, d, t, r)] for e in employees if (e, d, t, r) in assign]
                if not rv:
                    continue
                hr = model.new_bool_var(f"rhr[{r},{d},{t}]")
                model.add(sum(rv) >= 1).only_enforce_if(hr)
                model.add(sum(rv) == 0).only_enforce_if(hr.Not())
                dept_spread += hr
                hc = model.new_bool_var(f"rhc[{r},{d},{t}]")
                model.add(sum(rv) >= 2).only_enforce_if(hc)
                model.add(sum(rv) <= 1).only_enforce_if(hc.Not())
                c_vars.append(hc)
        cmin = hours_to_slots(COLLABORATION_MINIMUM_HOURS.get(r, 0))
        if cmin > 0:
            uc = model.new_int_var(0, 200, f"ruc[{r}]")
            model.add(sum(c_vars) + uc >= cmin)
            collab_score -= uc

    # Employee weekly bounds, targets, large deviations, shift length, favored fill
    avail_slots = {
        e: len(days) * len(T) - sum(len(unavailable.get(e, {}).get(d, [])) for d in days)
        for e in employees
    }
    total_forced_dept = sum(1 for (_, _, _, r) in forced if r != FRONT_DESK_ROLE)
    num_fd_qual = max(1, sum(1 for e in employees if FRONT_DESK_ROLE in qual[e]))

    target_adh = 0
    emp_large_pen = 0
    shift_len_score = 0
    fav_hours_bonus = 0
    for e in employees:
        tot = sum(work[(e, d, t)] for d in days for t in T)
        tgt_s = hours_to_slots(target_hours_map[e])
        delta_s = hours_to_slots(TARGET_HARD_DELTA_HOURS)
        f_upper = min(tgt_s + delta_s, hours_to_slots(weekly_limits[e]), hours_to_slots(UNIVERSAL_WEEKLY_HOUR_CAP))
        f_lower = min(max(0, tgt_s - delta_s), avail_slots[e], f_upper)
        if forced and f_lower > 0 and front_desk_enabled and total_forced_dept >= hours_to_slots(2):
            if total_forced_dept >= hours_to_slots(15):
                red = f_lower
            elif FRONT_DESK_ROLE in qual[e]:
                red = max(0, f_lower - hours_to_slots(1)) if total_forced_dept >= hours_to_slots(10) else min(f_lower, total_forced_dept // num_fd_qual)
            else:
                red = f_lower // 2 if total_forced_dept >= hours_to_slots(10) else min(f_lower, total_forced_dept // hours_to_slots(5))
            f_lower = max(0, f_lower - red)
        model.add(tot >= f_lower)
        model.add(tot <= f_upper)

        over = model.new_int_var(0, 100, f"reo[{e}]")
        under = model.new_int_var(0, 100, f"reu[{e}]")
        model.add(tot == tgt_s + over - under)
        ym = year_mults.get(emp_year.get(e, 2), 1.0)
        fm = FAVOR_TARGET_MULTIPLIER * fav_emps[e.lower()] if e.lower() in fav_emps else 1.0
        target_adh -= fm * ym * (over + under)
        lo = model.new_bool_var(f"relo[{e}]")
        lu = model.new_bool_var(f"relu[{e}]")
        model.add(over >= LARGE_DEVIATION_SLOT_THRESHOLD).only_enforce_if(lo)
        model.add(over < LARGE_DEVIATION_SLOT_THRESHOLD).only_enforce_if(lo.Not())
        model.add(under >= LARGE_DEVIATION_SLOT_THRESHOLD).only_enforce_if(lu)
        model.add(under < LARGE_DEVIATION_SLOT_THRESHOLD).only_enforce_if(lu.Not())
        emp_large_pen -= fm * EMPLOYEE_LARGE_DEVIATION_PENALTY * (lo + lu)

        if e.lower() in fav_emps:
            fav_hours_bonus += int(fav_emps[e.lower()] * 10) * tot

        std_max = FAVORED_MAX_SLOTS if e.lower() in fav_emps else max_slots
        pref_s = _preferred_shift_slots(std_max)
        for d in days:
            ds = sum(work[(e, d, t)] for t in T)
            wt = works_today[(e, d)]
            dist = model.new_int_var(0, len(T), f"rdist[{e},{d}]")
            model.add_abs_equality(dist, ds - pref_s * wt)
            shift_len_score += ds - SHIFT_LENGTH_DAILY_COST * wt - dist

    # Underclassmen & scarcity
    underclass_score = 0
    scarcity_pen = 0
    if front_desk_enabled:
        for e in employees:
            underclass_score -= emp_year.get(e, 2) * fd_by_emp[e]
            ed = [r for r in qual[e] if r != FRONT_DESK_ROLE and r in department_roles]
            if ed:
                scarcity_pen -= (DEPARTMENT_SCARCITY_BASE_WEIGHT / min(dept_sizes[r] for r in ed)) * fd_by_emp[e]

    # Favored department / FD-dept / employee-dept bonuses
    fav_dept_bonus = 0
    fav_fd_bonus = 0
    for r in department_roles:
        if r in fav_depts:
            fav_dept_bonus += fav_depts[r] * (
                FAVORED_DEPARTMENT_FOCUSED_BONUS * dept_assign[r]
                - FAVORED_DEPARTMENT_DUAL_PENALTY * dual_fd[r]
            )
        if front_desk_enabled and r in fav_fd_depts:
            fav_fd_bonus += fav_fd_depts[r] * FAVORED_FRONT_DESK_DEPT_BONUS * sum(
                fd_by_emp[e] for e in employees if r in qual[e]
            )
    fav_emp_dept_bonus = 0
    for fed in favored_employee_depts or []:
        e = emp_lookup[fed.employee.strip().lower()]
        r = normalize_department_name(fed.department)
        fav_emp_dept_bonus += int((fed.multiplier or 1.0) * FAVORED_EMPLOYEE_DEPT_BONUS) * sum(
            assign[(e, d, t, r)] for d in days for t in T if (e, d, t, r) in assign
        )

    # Independent training workable_slots + overlap (matches spec independent of pruning)
    workable = {}
    for e in employees:
        is_fav = e.lower() in fav_emps
        mlen = _minimum_shift_slots(
            is_favored=is_fav,
            enforce_favored_two_hour_minimum=enforce_favored_two_hour_minimum,
            standard_min_slots=min_slots,
            favored_min_slots=fav_min_slots,
        )
        workable[e] = {}
        for d in days:
            avail = [t for t in T if t not in unavailable.get(e, {}).get(d, [])]
            feas: set[int] = set()
            if avail:
                a = prev = avail[0]
                for s in avail[1:] + [None]:
                    if s is not None and s == prev + 1:
                        prev = s
                        continue
                    if prev - a + 1 >= mlen:
                        feas.update(range(a, prev + 1))
                    if s is not None:
                        a = prev = s
            workable[e][d] = feas

    tr_pen = 0
    tr_bonus = 0
    for idx, tr in enumerate(training_requests or []):
        dept = normalize_department_name(tr.department)
        p1 = emp_lookup[tr.trainee_one.strip().lower()]
        p2 = emp_lookup[tr.trainee_two.strip().lower()]
        min_t = hours_to_slots(min(target_hours_map[p1], target_hours_map[p2]))
        goal = min(max(training_min_slots, int(round(min_t * TRAINING_TARGET_FRACTION))), min_t) if min_t > 0 else 0
        ov_vars = []
        avail_ov = 0
        for d in days:
            for t in T:
                if t not in workable[p1][d] or t not in workable[p2][d]:
                    continue
                if (p1, d, t, dept) not in assign or (p2, d, t, dept) not in assign:
                    continue
                avail_ov += 1
                ov = model.new_bool_var(f"rov[{idx},{d},{t}]")
                model.add(ov <= assign[(p1, d, t, dept)])
                model.add(ov <= assign[(p2, d, t, dept)])
                model.add(ov >= assign[(p1, d, t, dept)] + assign[(p2, d, t, dept)] - 1)
                ov_vars.append(ov)
        if avail_ov > 0:
            goal = min(goal, avail_ov)
        tr_bonus += TRAINING_OVERLAP_BONUS * sum(ov_vars)
        ut = model.new_int_var(0, len(days) * len(T), f"rut[{idx}]")
        model.add(sum(ov_vars) + ut >= goal)
        tr_pen -= TRAINING_OVERLAP_WEIGHT * ut

    # Equality pairs
    eq_pen = 0
    eq_w = legacy_per_slot_weight(200)
    for idx, eq in enumerate(equality_requests or []):
        dept = normalize_department_name(eq.department)
        e1 = emp_lookup[eq.employee1.strip().lower()]
        e2 = emp_lookup[eq.employee2.strip().lower()]
        s1 = sum(assign[(e1, d, t, dept)] for d in days for t in T if (e1, d, t, dept) in assign)
        s2 = sum(assign[(e2, d, t, dept)] for d in days for t in T if (e2, d, t, dept) in assign)
        ad = model.new_int_var(0, len(days) * len(T), f"reqd[{idx}]")
        model.add_abs_equality(ad, s1 - s2)
        eq_pen -= eq_w * ad

    # Office coverage, single coverage, morning & shift time preferences, timeset bonus
    office_cov = sum(work.values()) - len(days) * len(T)
    single_pen = 0
    for d in days:
        for t in T:
            tot_p = sum(work[(e, d, t)] for e in employees)
            o1 = model.new_bool_var(f"ro1[{d},{t}]")
            model.add(tot_p == 1).only_enforce_if(o1)
            model.add(tot_p != 1).only_enforce_if(o1.Not())
            single_pen -= o1

    morning_cut = hours_to_slots(4)
    morning_score = sum(v for (_, _, t), v in work.items() if t < morning_cut)
    sp_score = 0
    sp_w = legacy_per_slot_weight(15)
    for pref in shift_time_preferences or []:
        e = emp_lookup[pref.employee.strip().lower()]
        d = day_lookup[pref.day.strip().lower()]
        slots_p = [work[(e, d, t)] for t in T if (t < morning_cut if pref.preference == "morning" else t >= morning_cut)]
        sp_score += sp_w * sum(slots_p)

    ts_bonus = sum(TIMESET_BONUS_WEIGHT * assign[(e, d, t, r)] for (e, d, t, r) in forced)

    model.maximize(
        fd_cov_score
        + emp_large_pen
        + OBJECTIVE_WEIGHTS.department_target * dept_target_score
        + dept_large_pen
        + OBJECTIVE_WEIGHTS.collaborative_hours * collab_score
        + tr_pen
        + OBJECTIVE_WEIGHTS.office_coverage * office_cov
        + OBJECTIVE_WEIGHTS.single_coverage * single_pen
        + OBJECTIVE_WEIGHTS.target_adherence * target_adh
        + OBJECTIVE_WEIGHTS.department_spread * dept_spread
        + OBJECTIVE_WEIGHTS.department_day_coverage * dept_day_cov
        + OBJECTIVE_WEIGHTS.shift_length * shift_len_score
        + scarcity_w * scarcity_pen
        + OBJECTIVE_WEIGHTS.underclassmen_front_desk * underclass_score
        + OBJECTIVE_WEIGHTS.morning_preference * morning_score
        + sp_score
        + FAVORED_HOURS_BONUS_WEIGHT * fav_hours_bonus
        + OBJECTIVE_WEIGHTS.department_total * sum(dept_units.values())
        + ts_bonus
        + fav_dept_bonus
        + fav_fd_bonus
        + fav_emp_dept_bonus
        + tr_bonus
        + eq_pen
    )

    work_idx = {k: v.index for k, v in work.items()}
    assign_idx = {k: v.index for k, v in assign.items()}
    return model, work_idx, assign_idx


def _copy_proto_model(model: cp_model.CpModel) -> cp_model.CpModel:
    clone = cp_model.CpModel()
    clone.Proto().CopyFrom(model.Proto())
    clone.Proto().ClearField("solution_hint")
    return clone


def _extract_schedule(
    solver: cp_model.CpSolver,
    work_idx: dict[tuple[str, str, int], int],
    assign_idx: dict[tuple[str, str, int, str], int],
) -> dict[tuple[str, str, int], str]:
    sol = solver.response_proto.solution
    sched: dict[tuple[str, str, int], str] = {}
    for (e, d, t, r), idx in assign_idx.items():
        if sol[idx]:
            assert (e, d, t) not in sched, f"Duplicate role assignment at {(e, d, t)}"
            sched[(e, d, t)] = r
    for (e, d, t), idx in work_idx.items():
        assert bool(sol[idx]) == ((e, d, t) in sched), f"work/assign mismatch at {(e, d, t)}"
    return sched


def _fix_and_evaluate(
    model: cp_model.CpModel,
    work_idx: dict[tuple[str, str, int], int],
    assign_idx: dict[tuple[str, str, int, str], int],
    sched: dict[tuple[str, str, int], str],
) -> tuple[int, float | None]:
    clone = _copy_proto_model(model)
    required: dict[int, int] = {}
    for (e, d, t), role in sched.items():
        if (e, d, t) not in work_idx or (e, d, t, role) not in assign_idx:
            return cp_model.INFEASIBLE, None
    for key, idx in work_idx.items():
        val = 1 if key in sched else 0
        if idx in required and required[idx] != val:
            return cp_model.INFEASIBLE, None
        required[idx] = val
    for (e, d, t, r), idx in assign_idx.items():
        val = 1 if sched.get((e, d, t)) == r else 0
        if idx in required and required[idx] != val:
            return cp_model.INFEASIBLE, None
        required[idx] = val
    for idx, val in required.items():
        dom = clone.Proto().variables[idx].domain
        if not (dom[0] <= val <= dom[-1]):
            return cp_model.INFEASIBLE, None
        del dom[:]
        dom.extend([val, val])

    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = 5
    s.parameters.cp_model_probing_level = 0
    st = s.solve(clone)
    return st, (s.objective_value if st in (cp_model.OPTIMAL, cp_model.FEASIBLE) else None)


def _sample_random_schedule(
    model: cp_model.CpModel,
    work_idx: dict[tuple[str, str, int], int],
    assign_idx: dict[tuple[str, str, int, str], int],
    seed: int,
) -> dict[tuple[str, str, int], str] | None:
    clone = _copy_proto_model(model)
    proto = clone.Proto()
    proto.ClearField("objective")
    proto.ClearField("floating_point_objective")
    rng = random.Random(seed)
    for idx in sorted(set(work_idx.values()) | set(assign_idx.values())):
        proto.objective.vars.append(idx)
        proto.objective.coeffs.append(rng.randint(-20, 20))
    s = cp_model.CpSolver()
    s.parameters.max_time_in_seconds = 3
    s.parameters.cp_model_probing_level = 0
    st = s.solve(clone)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    return _extract_schedule(s, work_idx, assign_idx)


def _assert_bidirectional_equivalence(
    tmp_path: Path,
    staff: list[tuple[str, str, float, float, int, dict[str, list[tuple[int, int]]]]],
    reqs: list[tuple[str, float, float]],
    *,
    expect_feasible: bool = True,
    random_samples: int = 1,
    **kwargs,
) -> None:
    staff_csv, req_csv = _write_scenario_csvs(tmp_path, staff, reqs)
    m_ref, w_ref, a_ref = _build_reference_model(staff_csv, req_csv, **kwargs)
    with redirect_stdout(io.StringIO()):
        built = _build_scheduling_model(staff_csv=staff_csv, requirements_csv=req_csv, **kwargs)
    m_new = built["model"]
    w_new = {k: v.index for k, v in built["work"].items()}
    a_new = {k: v.index for k, v in built["assign"].items()}

    s_ref = cp_model.CpSolver()
    s_ref.parameters.max_time_in_seconds = 8
    s_ref.parameters.cp_model_probing_level = 0
    st_ref = s_ref.solve(_copy_proto_model(m_ref))

    s_new = cp_model.CpSolver()
    s_new.parameters.max_time_in_seconds = 8
    s_new.parameters.cp_model_probing_level = 0
    st_new = s_new.solve(_copy_proto_model(m_new))

    if not expect_feasible:
        assert st_ref == cp_model.INFEASIBLE
        assert st_new == cp_model.INFEASIBLE
        return

    assert st_ref in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert st_new in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    if st_ref == cp_model.OPTIMAL and st_new == cp_model.OPTIMAL:
        assert abs(s_ref.objective_value - s_new.objective_value) < 1e-3

    schedules = [
        ("ref-opt", _extract_schedule(s_ref, w_ref, a_ref)),
        ("new-opt", _extract_schedule(s_new, w_new, a_new)),
    ]
    for seed in range(random_samples):
        rs = _sample_random_schedule(m_ref, w_ref, a_ref, 100 + seed)
        if rs is not None:
            schedules.append((f"ref-rand{seed}", rs))
        ns = _sample_random_schedule(m_new, w_new, a_new, 200 + seed)
        if ns is not None:
            schedules.append((f"new-rand{seed}", ns))

    for label, sched in schedules:
        ev_ref, obj_ref = _fix_and_evaluate(m_ref, w_ref, a_ref, sched)
        ev_new, obj_new = _fix_and_evaluate(m_new, w_new, a_new, sched)
        assert ev_ref in (cp_model.OPTIMAL, cp_model.FEASIBLE), f"{label} infeasible in REF"
        assert ev_new in (cp_model.OPTIMAL, cp_model.FEASIBLE), f"{label} infeasible in NEW"
        assert obj_ref is not None and obj_new is not None
        assert abs(obj_ref - obj_new) < 1e-3, f"{label}: ref={obj_ref} vs new={obj_new}"


@pytest.mark.parametrize(
    "scenario_name,staff,reqs,expect_feasible,kwargs",
    [
        (
            "feature_rich_with_unqualified_timeset",
            [
                ("Alice", "front_desk,marketing", 5, 8, 1, {"Mon": [(0, 3 * H), (4 * H, 5 * H)], "Tue": [(0, 4 * H)]}),
                ("Bob", "front_desk,marketing,events", 5, 8, 3, {"Mon": [(0, 5 * H)], "Tue": [(0, 4 * H)]}),
                ("Cara", "marketing,events", 4, 8, 2, {"Mon": [(0, 4 * H)], "Tue": [(H, 4 * H)]}),
                # Dan is NOT qualified for marketing; forced marketing timeset tests unqualified handling
                ("Dan", "front_desk,events", 4, 8, 4, {"Mon": [(0, 4 * H)], "Tue": [(0, 4 * H)]}),
            ],
            [("Marketing", 5, 12), ("Events", 5, 12)],
            True,
            dict(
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
                    TimesetRequest(employee="Dan", day="Mon", department="marketing", start_slot=0, end_slot=H),
                    TimesetRequest(employee="Bob", day="Mon", department="front_desk", start_slot=0, end_slot=H),
                ],
            ),
        ),
        (
            "unqualified_split_dept_timeset_solvable",
            [
                ("Xavi", "front_desk", 4, 8, 2, {"Mon": [(0, 8 * H)]}),
                ("Yara", "front_desk", 4, 8, 2, {"Mon": [(0, 8 * H)]}),
                ("Zed", "marketing,events", 2, 8, 2, {"Tue": [(0, 3 * H)]}),
            ],
            [("marketing", 2, 10), ("events", 2, 10)],
            True,
            dict(
                timeset_requests=[
                    TimesetRequest(employee="Xavi", day="Mon", department="events", start_slot=1 * H, end_slot=2 * H),
                    TimesetRequest(employee="Xavi", day="Mon", department="events", start_slot=4 * H, end_slot=5 * H),
                ],
            ),
        ),
        (
            "training_goal_cap_unsupervised_overlap",
            [
                ("Tia", "marketing", 3, 8, 1, {"Mon": [(0, 3 * H)]}),
                ("Uma", "marketing", 3, 8, 1, {"Mon": [(0, 3 * H)]}),
                ("Vic", "front_desk", 3, 8, 2, {"Mon": [(H, 4 * H)]}),
            ],
            [("marketing", 4, 10)],
            True,
            dict(
                training_requests=[TrainingRequest(department="marketing", trainee_one="Tia", trainee_two="Uma")],
                training_min_hours_override=3,
            ),
        ),
        (
            "negative_dept_and_year_multipliers",
            [
                ("Alice", "front_desk,marketing", 3, 8, 1, {"Mon": [(0, 3 * H)]}),
                ("Bob", "front_desk,events", 3, 8, 3, {"Mon": [(0, 4 * H)]}),
                ("Cara", "marketing,events", 2, 8, 2, {"Mon": [(0, 3 * H)]}),
            ],
            [("marketing", 4, 10), ("events", 4, 10)],
            True,
            dict(
                favored_departments={"marketing": -1.0},
                year1_target_multiplier_override=-1.0,
            ),
        ),
        (
            "cross_dept_split_9d_and_overrides",
            [
                ("Alice", "front_desk", 4, 10, 1, {"Mon": [(0, 4 * H)], "Tue": [(0, 4 * H)]}),
                ("Gus", "marketing,events", 2, 6, 2, {"Mon": [(0, 2 * H)], "Tue": [(H, 3 * H)]}),
                ("Hal", "marketing,events,front_desk", 2, 6, 2, {"Mon": [(H, 3 * H)], "Tue": [(0, 2 * H)]}),
            ],
            [("marketing", 4, 10), ("events", 4, 10)],
            True,
            dict(
                favored_employees={"Gus": 1.0, "Hal": 1.0},
                enforce_favored_two_hour_minimum=False,
                min_slots_override=12,
                max_slots_override=24,
            ),
        ),
        (
            "front_desk_disabled_no_min_block",
            [
                ("Cara", "marketing,events", 4, 8, 2, {"Mon": [(0, 4 * H)], "Tue": [(0, 3 * H)]}),
                ("Eve", "marketing,events", 4, 8, 3, {"Mon": [(0, 4 * H)], "Tue": [(H, 4 * H)]}),
            ],
            [("marketing", 4, 10), ("events", 4, 10)],
            True,
            dict(
                front_desk_enabled=False,
                enforce_min_dept_block=False,
                equality_requests=[EqualityRequest(department="marketing", employee1="Cara", employee2="Eve")],
            ),
        ),
    ],
)
def test_bidirectional_equivalence_against_independent_reference(
    tmp_path, scenario_name, staff, reqs, expect_feasible, kwargs
):
    """Both directions (REF -> NEW and NEW -> REF) preserve feasibility and exact objective."""
    _assert_bidirectional_equivalence(
        tmp_path / scenario_name,
        staff,
        reqs,
        expect_feasible=expect_feasible,
        **kwargs,
    )


def test_infeasible_conflicts_and_training_diagnostics(tmp_path):
    """Preserve INFEASIBLE for conflicting/unsupervised/split-FD timesets and training diagnostics."""
    # 1. Unsupervised forced dept timeset and conflicting two-role timesets -> INFEASIBLE
    staff_csv, req_csv = _write_scenario_csvs(
        tmp_path / "solo",
        [("Solo", "front_desk,marketing", 2, 6, 2, {"Mon": [(0, 3 * H)]})],
        [("Marketing", 2, 6)],
    )
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 5
    for reqs_ts in (
        [TimesetRequest(employee="Solo", day="Mon", department="marketing", start_slot=0, end_slot=5)],
        [
            TimesetRequest(employee="Solo", day="Mon", department="front_desk", start_slot=0, end_slot=5),
            TimesetRequest(employee="Solo", day="Mon", department="marketing", start_slot=0, end_slot=5),
        ],
    ):
        with redirect_stdout(io.StringIO()):
            built = _build_scheduling_model(
                staff_csv=staff_csv,
                requirements_csv=req_csv,
                front_desk_enabled=True,
                timeset_requests=reqs_ts,
            )
        assert solver.solve(built["model"]) == cp_model.INFEASIBLE

    # 2. Split unqualified front_desk timesets must stay INFEASIBLE (Step 9B contiguity)
    _assert_bidirectional_equivalence(
        tmp_path / "split_fd",
        [
            ("Xavi", "marketing", 4, 8, 2, {"Mon": [(0, 6 * H)]}),
            ("Yara", "front_desk,events", 4, 8, 2, {"Mon": [(0, 6 * H)]}),
        ],
        [("marketing", 2, 10), ("events", 2, 10)],
        expect_feasible=False,
        timeset_requests=[
            TimesetRequest(employee="Xavi", day="Mon", department="front_desk", start_slot=0, end_slot=H),
            TimesetRequest(employee="Xavi", day="Mon", department="front_desk", start_slot=3 * H, end_slot=4 * H),
        ],
    )

    # 3. Infeasible run where trainees have overlapping workable availability (even without FD)
    #    must not emit false "no overlapping availability" diagnostics parsed by ResultsTab.tsx.
    diag_dir = tmp_path / "diag"
    diag_dir.mkdir()
    s_diag, r_diag = _write_scenario_csvs(
        diag_dir,
        [
            ("Tia", "marketing", 3, 8, 1, {"Mon": [(0, 3 * H)]}),
            ("Uma", "marketing", 3, 8, 1, {"Mon": [(0, 3 * H)]}),
            ("Vic", "front_desk", 3, 8, 2, {"Mon": [(5 * H, 8 * H)]}),
        ],
        [("marketing", 4, 10)],
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        st = solve_schedule(
            staff_csv=s_diag,
            requirements_csv=r_diag,
            output_path=diag_dir / "out.xlsx",
            solver_max_time=3,
            training_requests=[TrainingRequest(department="marketing", trainee_one="Tia", trainee_two="Uma")],
            timeset_requests=[TimesetRequest(employee="Tia", day="Mon", department="marketing", start_slot=0, end_slot=H)],
        )
    assert st == cp_model.INFEASIBLE
    assert "no overlapping availability" not in buf.getvalue()


def test_zero_favored_min_shift_hours_rejected(tmp_path):
    """Zero or negative favored minimum shift hours are rejected cleanly in solver and CLI."""
    staff_csv, req_csv = _write_scenario_csvs(
        tmp_path,
        [("Alice", "front_desk,marketing", 2, 6, 2, {"Mon": [(0, 3 * H)]})],
        [("Marketing", 2, 6)],
    )
    with pytest.raises(ValueError, match="greater than 0"):
        with redirect_stdout(io.StringIO()):
            _build_scheduling_model(
                staff_csv=staff_csv,
                requirements_csv=req_csv,
                favored_student_min_shift_hours_override=0,
            )
    with pytest.raises(SystemExit) as exc_info:
        cli_main([str(staff_csv), str(req_csv), "--favored-student-min-shift-hours", "0"])
    assert exc_info.value.code == 2


def test_warm_start_failure_keeps_full_main_time_budget(tmp_path, monkeypatch):
    """When coarse-grid warm start fails to produce a hint, main solve keeps the full time budget."""
    staff_csv, req_csv = _write_scenario_csvs(
        tmp_path,
        [("Alice", "marketing", 2, 6, 2, {"Mon": [(0, 3 * H)]})],
        [("Marketing", 2, 6)],
    )
    recorded_limits: list[float] = []
    orig_configure = solver_mod._configure_main_solver_parameters

    def spy_configure(solver, *, model, time_limit, num_workers, effective_workers):
        recorded_limits.append(time_limit)
        orig_configure(
            solver,
            model=model,
            time_limit=time_limit,
            num_workers=num_workers,
            effective_workers=effective_workers,
        )

    monkeypatch.setattr(solver_mod, "_apply_coarse_grid_warm_start", lambda *a, **kw: (3.0, False))
    monkeypatch.setattr(solver_mod, "_configure_main_solver_parameters", spy_configure)

    with redirect_stdout(io.StringIO()):
        st = solve_schedule(
            staff_csv=staff_csv,
            requirements_csv=req_csv,
            output_path=tmp_path / "out.xlsx",
            solver_max_time=10,
            front_desk_enabled=False,
        )
    assert st in {cp_model.OPTIMAL, cp_model.FEASIBLE}
    assert recorded_limits == [10.0]


def test_sample_single_worker_feasible_and_results_tab_log_format(tmp_path):
    """Sample solves quickly with 1 worker, reports warm+main compute time, and matches ResultsTab regexes."""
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
    assert re.search(r"Solver computation time: \d+\.\d+ seconds \(warm start: \d+\.\d+s, main: \d+\.\d+s\)", logs)


def test_department_scarcity_weight_override_scales_linearly(tmp_path):
    """department_scarcity_weight_override must scale scarcity linearly, not quadratically."""
    staff_csv, req_csv = _write_scenario_csvs(
        tmp_path,
        [("Alice", "front_desk,marketing", 1, 4, 2, {"Mon": [(0, H)]})],
        [("Marketing", 1, 4)],
    )
    forced = [TimesetRequest(employee="Alice", day="Mon", department="front_desk", start_slot=0, end_slot=H)]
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

    assert abs((objectives[0] - objectives[5]) - (5 * DEPARTMENT_SCARCITY_BASE_WEIGHT * H)) < 1e-3
    assert abs((objectives[0] - objectives[10]) - (10 * DEPARTMENT_SCARCITY_BASE_WEIGHT * H)) < 1e-3
