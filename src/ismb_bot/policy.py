from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .config import GuildConfig
from .database import StaffRecord


class ActionType(str, Enum):
    NONE = "none"
    SEND_WARNING = "send_warning"
    DEMOTE = "demote"
    PROMOTE = "promote"


@dataclass(frozen=True)
class MemberDecision:
    """Result of evaluating one staff member against ISMB guild rules."""

    action: ActionType
    reason: str
    warning_number: int = 0
    max_warnings: int = 0
    from_role_id: int | None = None
    to_role_id: int | None = None


def find_current_ladder_index(ladder: list[int], member_role_ids: set[int]) -> int | None:
    """Return the highest staff ladder index held by the member, or None if not on ladder."""
    highest_idx: int | None = None
    for idx, role_id in enumerate(ladder):
        if role_id in member_role_ids:
            highest_idx = idx
    return highest_idx


def compute_next_role_up(
    ladder: list[int],
    member_role_ids: set[int],
) -> tuple[int | None, int | None]:
    """Return (current_role_id, next_higher_role_id) or (current, None) if already at top."""
    idx = find_current_ladder_index(ladder, member_role_ids)
    if idx is None:
        return None, None
    current_role = ladder[idx]
    if idx + 1 >= len(ladder):
        return current_role, None
    return current_role, ladder[idx + 1]


def compute_next_role_down(
    ladder: list[int],
    member_role_ids: set[int],
    demoted_role_id: int | None = None,
) -> tuple[int | None, int | None]:
    """Return (current_role_id, next_lower_role_id_or_demoted_role)."""
    idx = find_current_ladder_index(ladder, member_role_ids)
    if idx is None:
        return None, None
    current_role = ladder[idx]
    if idx > 0:
        return current_role, ladder[idx - 1]
    return current_role, demoted_role_id


def evaluate_staff_member(
    record: StaffRecord,
    config: GuildConfig,
    member_role_ids: set[int],
    now: float,
) -> MemberDecision:
    """Decide whether a staff member needs a warning, demotion, promotion, or no action."""
    ladder_idx = find_current_ladder_index(config.staff_ladder_role_ids, member_role_ids)
    if ladder_idx is None:
        return MemberDecision(ActionType.NONE, "Member does not hold any staff ladder role")

    if record.on_leave_until is not None and record.on_leave_until > now:
        return MemberDecision(ActionType.NONE, "Staff member is on excused leave")

    inactive_seconds = max(0.0, now - record.last_active_at)
    inactivity_threshold = config.inactivity_days * 86400.0
    warning_interval = config.warning_interval_hours * 3600.0

    if inactive_seconds >= inactivity_threshold:
        if record.warning_count < config.max_warnings:
            due_for_warning = (
                record.last_warning_at is None
                or (now - record.last_warning_at) >= warning_interval
            )
            if due_for_warning:
                next_warn = record.warning_count + 1
                return MemberDecision(
                    action=ActionType.SEND_WARNING,
                    reason=(
                        f"Inactive for {inactive_seconds / 86400:.1f} days; "
                        f"sending warning {next_warn}/{config.max_warnings}"
                    ),
                    warning_number=next_warn,
                    max_warnings=config.max_warnings,
                    from_role_id=config.staff_ladder_role_ids[ladder_idx],
                )
            return MemberDecision(
                ActionType.NONE,
                f"Warning {record.warning_count}/{config.max_warnings} already sent recently",
            )

        # All warnings have been sent; wait one final grace interval before demoting
        grace_elapsed = (
            record.last_warning_at is not None
            and (now - record.last_warning_at) >= warning_interval
        )
        if not grace_elapsed:
            return MemberDecision(
                ActionType.NONE,
                f"Final warning {record.warning_count}/{config.max_warnings} sent; waiting grace period",
            )

        if not config.auto_demote:
            return MemberDecision(
                ActionType.NONE,
                "Reached max warnings, but auto_demote is disabled",
            )

        from_role, to_role = compute_next_role_down(
            config.staff_ladder_role_ids,
            member_role_ids,
            config.demoted_role_id,
        )
        return MemberDecision(
            action=ActionType.DEMOTE,
            reason=(
                f"No reply or activity after {record.warning_count}/{config.max_warnings} warnings; "
                f"demoting role"
            ),
            warning_number=record.warning_count,
            max_warnings=config.max_warnings,
            from_role_id=from_role,
            to_role_id=to_role,
        )

    # Member is active; evaluate promotion eligibility
    if not config.auto_promote:
        return MemberDecision(ActionType.NONE, "Active (auto_promote disabled)")

    promo_threshold = config.promotion_interval_days * 86400.0
    time_since_promo = now - record.last_promoted_at
    if (
        time_since_promo >= promo_threshold
        and record.active_points >= config.min_active_events_for_promo
        and record.warning_count == 0
    ):
        from_role, to_role = compute_next_role_up(config.staff_ladder_role_ids, member_role_ids)
        if to_role is not None:
            return MemberDecision(
                action=ActionType.PROMOTE,
                reason=(
                    f"Active for {time_since_promo / 86400:.1f} days with "
                    f"{record.active_points} activity points; promoting"
                ),
                from_role_id=from_role,
                to_role_id=to_role,
            )

    return MemberDecision(ActionType.NONE, "Active and within normal schedule")
