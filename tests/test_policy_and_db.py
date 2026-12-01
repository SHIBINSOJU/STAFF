from __future__ import annotations

import time
from ismb_bot.config import BotSettings, GuildConfig
from ismb_bot.database import Database
from ismb_bot.policy import ActionType, evaluate_staff_member


LADDER = [101, 102, 103, 104, 105, 106, 107]  # 7 ISMB staff ranks


def test_five_warnings_then_demotion_lifecycle() -> None:
    db = Database(":memory:")
    guild_id = 999
    user_id = 42
    t0 = 1_700_000_000.0

    cfg = GuildConfig(
        guild_id=guild_id,
        staff_ladder_role_ids=LADDER,
        demoted_role_id=900,
        inactivity_days=3.0,
        warning_interval_hours=24.0,
        max_warnings=5,
        promotion_interval_days=14.0,
        min_active_events_for_promo=10,
    )
    db.save_guild_config(cfg)
    db.ensure_staff_member(guild_id, user_id, now=t0)

    roles = {103}  # 3rd rank on ISMB ladder

    # Day 2: still within 3-day inactivity window -> no action
    rec = db.get_staff_member(guild_id, user_id)
    assert rec is not None
    dec = evaluate_staff_member(rec, cfg, roles, now=t0 + 2 * 86400)
    assert dec.action == ActionType.NONE

    # Day 3..7: warnings 1 through 5 sent every 24h
    now = t0 + 3 * 86400
    for expected_warn in range(1, 6):
        rec = db.get_staff_member(guild_id, user_id)
        assert rec is not None
        dec = evaluate_staff_member(rec, cfg, roles, now=now)
        assert dec.action == ActionType.SEND_WARNING
        assert dec.warning_number == expected_warn
        assert dec.max_warnings == 5

        db.mark_warning_sent(guild_id, user_id, now=now)

        # Immediately after warning, no duplicate warning or premature demotion
        rec_after = db.get_staff_member(guild_id, user_id)
        assert rec_after is not None
        dec_wait = evaluate_staff_member(rec_after, cfg, roles, now=now + 3600)
        assert dec_wait.action == ActionType.NONE

        now += 24 * 3600

    # After 5th warning + 24h grace period with still no reply -> DEMOTE from 103 to 102
    rec_final = db.get_staff_member(guild_id, user_id)
    assert rec_final is not None
    assert rec_final.warning_count == 5
    dec_demote = evaluate_staff_member(rec_final, cfg, roles, now=now)
    assert dec_demote.action == ActionType.DEMOTE
    assert dec_demote.from_role_id == 103
    assert dec_demote.to_role_id == 102


def test_lowest_rank_demotes_to_demoted_role() -> None:
    db = Database(":memory:")
    t0 = 1_700_000_000.0
    cfg = GuildConfig(
        guild_id=1,
        staff_ladder_role_ids=LADDER,
        demoted_role_id=900,
        inactivity_days=3.0,
        warning_interval_hours=24.0,
        max_warnings=5,
    )
    db.ensure_staff_member(1, 77, now=t0)
    now = t0 + 3 * 86400
    for _ in range(5):
        db.mark_warning_sent(1, 77, now=now)
        now += 24 * 3600

    rec = db.get_staff_member(1, 77)
    assert rec is not None
    dec = evaluate_staff_member(rec, cfg, {101}, now=now)
    assert dec.action == ActionType.DEMOTE
    assert dec.from_role_id == 101
    assert dec.to_role_id == 900


def test_dm_reply_clears_warnings_and_prevents_demotion() -> None:
    db = Database(":memory:")
    t0 = 1_700_000_000.0
    cfg = GuildConfig(guild_id=1, staff_ladder_role_ids=LADDER, max_warnings=5)
    db.ensure_staff_member(1, 55, now=t0)

    # Receives 4 warnings
    now = t0 + 3 * 86400
    for _ in range(4):
        db.mark_warning_sent(1, 55, now=now)
        now += 24 * 3600

    # Staff member replies in DM -> warnings cleared!
    updated, cleared = db.record_activity(1, 55, source="dm_reply", now=now)
    assert cleared is True
    assert updated.warning_count == 0
    assert updated.last_warning_at is None

    dec = evaluate_staff_member(updated, cfg, {102}, now=now + 3600)
    assert dec.action == ActionType.NONE


def test_active_staff_promoted_after_two_weeks_and_cooldown_prevents_spam() -> None:
    db = Database(":memory:")
    t0 = 1_700_000_000.0
    cfg = GuildConfig(
        guild_id=1,
        staff_ladder_role_ids=LADDER,
        promotion_interval_days=14.0,
        min_active_events_for_promo=15,
        activity_cooldown_seconds=300,
    )
    db.ensure_staff_member(1, 88, now=t0)

    # Spamming 20 messages within 10 seconds only yields 1 activity point
    for i in range(20):
        db.record_activity(1, 88, source="message", now=t0 + i, cooldown_seconds=300)
    # One recent check-in on day 13.5 keeps them active, bringing total to 2 points (< 15)
    db.record_activity(1, 88, source="checkin", now=t0 + 13.5 * 86400, cooldown_seconds=300)
    rec = db.get_staff_member(1, 88)
    assert rec is not None
    assert rec.active_points == 2

    # Active at day 14, but insufficient points -> no promotion and no warning
    dec = evaluate_staff_member(rec, cfg, {102}, now=t0 + 14 * 86400)
    assert dec.action == ActionType.NONE

    # Real active participation across 15 cooldown windows (user 89)
    db.ensure_staff_member(1, 89, now=t0)
    for i in range(1, 16):
        db.record_activity(1, 89, source="message", now=t0 + i * 3600 * 12, cooldown_seconds=300)
    db.record_activity(1, 89, source="game", now=t0 + 13.5 * 86400, cooldown_seconds=300)

    rec2 = db.get_staff_member(1, 89)
    assert rec2 is not None
    assert rec2.active_points >= 15

    dec_promo = evaluate_staff_member(rec2, cfg, {102}, now=t0 + 14 * 86400)
    assert dec_promo.action == ActionType.PROMOTE
    assert dec_promo.from_role_id == 102
    assert dec_promo.to_role_id == 103

    # Already at top rank -> no promotion
    dec_top = evaluate_staff_member(rec2, cfg, {107}, now=t0 + 14 * 86400)
    assert dec_top.action == ActionType.NONE


def test_excused_leave_blocks_warnings_and_demotion() -> None:
    db = Database(":memory:")
    t0 = 1_700_000_000.0
    cfg = GuildConfig(guild_id=1, staff_ladder_role_ids=LADDER, inactivity_days=3.0, max_warnings=5)
    db.ensure_staff_member(1, 66, now=t0)
    db.set_leave(1, 66, until_ts=t0 + 10 * 86400, now=t0)

    rec = db.get_staff_member(1, 66)
    assert rec is not None
    dec = evaluate_staff_member(rec, cfg, {104}, now=t0 + 8 * 86400)
    assert dec.action == ActionType.NONE
