from __future__ import annotations

import logging
import re
import time
from typing import Iterable

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .config import BotSettings, GuildConfig
from .database import Database, StaffRecord
from .game_webhook import GameWebhookServer
from .policy import (
    ActionType,
    MemberDecision,
    compute_next_role_down,
    compute_next_role_up,
    evaluate_staff_member,
    find_current_ladder_index,
)

logger = logging.getLogger(__name__)


def extract_game_activity_user_ids(
    message_content: str,
    mentioned_user_ids: Iterable[int],
    game_links: list[tuple[str, int]],
) -> set[int]:
    """Resolve Discord user IDs mentioned by ID or linked game username in a game log message."""
    matched: set[int] = set(mentioned_user_ids)
    lowered = message_content.lower()
    for game_username, user_id in game_links:
        pattern = rf"(?<![a-z0-9_]){re.escape(game_username.lower())}(?![a-z0-9_])"
        if re.search(pattern, lowered):
            matched.add(user_id)
    return matched


class CheckInView(discord.ui.View):
    """Persistent button attached to warnings so staff can check in with one click."""

    def __init__(self, bot: ISMBStaffBot) -> None:
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="I'm Active (Check In)",
        style=discord.ButtonStyle.success,
        custom_id="ismb:checkin",
    )
    async def checkin_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[CheckInView],
    ) -> None:
        updated_guilds = await self.bot.handle_checkin(
            user_id=interaction.user.id,
            guild_id=interaction.guild_id,
            source="checkin",
        )
        if not updated_guilds:
            await interaction.response.send_message(
                "You are not currently listed on an ISMB staff ladder in any configured server.",
                ephemeral=True,
            )
            return

        guild_names = ", ".join(updated_guilds)
        await interaction.response.send_message(
            f"Check-in recorded for **{guild_names}**! Any active inactivity warnings have been cleared.",
            ephemeral=True,
        )


class ISMBStaffBot(commands.Bot):
    """Discord bot managing ISMB staff activity, DM warnings, admin notices, and rank changes."""

    def __init__(self, settings: BotSettings, db: Database) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.messages = True
        intents.message_content = True
        intents.voice_states = True
        intents.dm_messages = True

        super().__init__(command_prefix="!", intents=intents)
        self.settings = settings
        self.db = db
        self.webhook_server = GameWebhookServer(
            db=db,
            port=settings.game_webhook_port,
            secret=settings.game_webhook_secret,
        )
        self._register_commands()

    async def setup_hook(self) -> None:
        self.add_view(CheckInView(self))
        await self.webhook_server.start()

        if self.settings.test_guild_id:
            guild_obj = discord.Object(id=self.settings.test_guild_id)
            self.tree.copy_global_to(guild=guild_obj)
            await self.tree.sync(guild=guild_obj)
            logger.info("Synced slash commands to test guild %s", self.settings.test_guild_id)
        else:
            await self.tree.sync()
            logger.info("Synced global slash commands")

        self.staff_lifecycle_loop.start()

    async def close(self) -> None:
        if self.staff_lifecycle_loop.is_running():
            self.staff_lifecycle_loop.cancel()
        await self.webhook_server.stop()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("ISMB Staff Bot logged in as %s (ID: %s)", self.user, self.user.id if self.user else "?")

    # ------------------------------------------------------------------
    # Activity listeners
    # ------------------------------------------------------------------
    async def on_message(self, message: discord.Message) -> None:
        if self.user and message.author.id == self.user.id:
            return

        # 1. DM reply from a staff member -> clear warnings & record check-in
        if message.guild is None:
            if message.author.bot:
                return
            updated_guilds = await self.handle_checkin(
                user_id=message.author.id,
                guild_id=None,
                source="dm_reply",
            )
            if updated_guilds:
                await message.channel.send(
                    f"Thanks {message.author.mention}! Your ISMB staff check-in was recorded for "
                    f"**{', '.join(updated_guilds)}**, and any active warnings have been cleared."
                )
            return

        cfg = self.db.get_guild_config(message.guild.id)

        # 2. Optional game log channel (can be posted by webhooks or game bridge bots)
        if cfg.game_log_channel_id and message.channel.id == cfg.game_log_channel_id:
            links = self.db.list_game_links(message.guild.id)
            matched_ids = extract_game_activity_user_ids(
                message.content or "",
                [m.id for m in message.mentions],
                links,
            )
            now = time.time()
            for uid in matched_ids:
                member = message.guild.get_member(uid)
                if member and self._is_on_ladder(member, cfg):
                    _, cleared = self.db.record_activity(
                        message.guild.id,
                        uid,
                        source="game",
                        now=now,
                        cooldown_seconds=cfg.activity_cooldown_seconds,
                    )
                    if cleared:
                        await self._send_log(
                            message.guild,
                            cfg,
                            f"🎮 <@{uid}> showed in-game activity; inactivity warnings cleared.",
                        )

        # 3. Normal Discord message from a human staff member
        if not message.author.bot and isinstance(message.author, discord.Member):
            if self._is_on_ladder(message.author, cfg):
                now = time.time()
                _, cleared = self.db.record_activity(
                    message.guild.id,
                    message.author.id,
                    source="message",
                    now=now,
                    cooldown_seconds=cfg.activity_cooldown_seconds,
                )
                if cleared:
                    self.db.add_audit_log(
                        message.guild.id,
                        message.author.id,
                        "WARNINGS_CLEARED",
                        "Staff member sent a Discord message; warnings cleared",
                        now,
                    )
                    await self._send_log(
                        message.guild,
                        cfg,
                        f"💬 <@{message.author.id}> became active in chat; warnings cleared.",
                    )

        await self.process_commands(message)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        _before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return
        if after.channel is None:
            return
        if member.guild.afk_channel and after.channel.id == member.guild.afk_channel.id:
            return
        if after.self_deaf:
            return

        cfg = self.db.get_guild_config(member.guild.id)
        if self._is_on_ladder(member, cfg):
            now = time.time()
            _, cleared = self.db.record_activity(
                member.guild.id,
                member.id,
                source="voice",
                now=now,
                cooldown_seconds=cfg.activity_cooldown_seconds,
            )
            if cleared:
                await self._send_log(
                    member.guild,
                    cfg,
                    f"🎙️ <@{member.id}> joined voice channel; warnings cleared.",
                )

    # ------------------------------------------------------------------
    # Background lifecycle scheduler
    # ------------------------------------------------------------------
    @tasks.loop(minutes=15)
    async def staff_lifecycle_loop(self) -> None:
        await self.wait_until_ready()
        for guild in self.guilds:
            try:
                await self.evaluate_guild(guild, dry_run=False)
            except Exception:
                logger.exception("Error evaluating staff lifecycle for guild %s", guild.id)

    async def handle_checkin(
        self,
        user_id: int,
        guild_id: int | None,
        source: str,
    ) -> list[str]:
        """Record check-in / DM reply for one guild or all guilds where user is staff."""
        now = time.time()
        target_guilds: list[discord.Guild] = []
        if guild_id is not None:
            g = self.get_guild(guild_id)
            if g is not None:
                target_guilds.append(g)
        else:
            target_guilds = list(self.guilds)

        updated_names: list[str] = []
        for guild in target_guilds:
            cfg = self.db.get_guild_config(guild.id)
            member = guild.get_member(user_id)
            if member is None or not self._is_on_ladder(member, cfg):
                continue
            _, cleared = self.db.record_activity(
                guild.id,
                user_id,
                source=source,
                now=now,
                cooldown_seconds=cfg.activity_cooldown_seconds,
            )
            self.db.add_audit_log(
                guild.id,
                user_id,
                source.upper(),
                f"Staff member checked in ({source}); warnings_cleared={cleared}",
                now,
            )
            if cleared:
                await self._send_log(
                    guild,
                    cfg,
                    f"✅ <@{user_id}> responded via **{source}**; warnings cleared.",
                )
            updated_names.append(guild.name)
        return updated_names

    def _is_on_ladder(self, member: discord.Member, cfg: GuildConfig) -> bool:
        if not cfg.staff_ladder_role_ids:
            return False
        role_ids = {r.id for r in member.roles}
        return find_current_ladder_index(cfg.staff_ladder_role_ids, role_ids) is not None

    def _record_active_voice_members(self, guild: discord.Guild, cfg: GuildConfig, now: float) -> None:
        if not cfg.staff_ladder_role_ids:
            return
        for vc in guild.voice_channels:
            if guild.afk_channel and vc.id == guild.afk_channel.id:
                continue
            for member in vc.members:
                if member.bot or (member.voice and member.voice.self_deaf):
                    continue
                if self._is_on_ladder(member, cfg):
                    self.db.record_activity(
                        guild.id,
                        member.id,
                        source="voice",
                        now=now,
                        cooldown_seconds=cfg.activity_cooldown_seconds,
                    )

    async def evaluate_guild(self, guild: discord.Guild, dry_run: bool = False) -> list[str]:
        """Evaluate every staff member on the guild's ladder and execute decisions."""
        cfg = self.db.get_guild_config(guild.id)
        if not cfg.staff_ladder_role_ids:
            return []

        now = time.time()
        if not dry_run:
            self._record_active_voice_members(guild, cfg, now)

        summaries: list[str] = []
        for member in guild.members:
            if member.bot:
                continue
            member_role_ids = {r.id for r in member.roles}
            if find_current_ladder_index(cfg.staff_ladder_role_ids, member_role_ids) is None:
                continue

            record = self.db.ensure_staff_member(guild.id, member.id, now)
            decision = evaluate_staff_member(record, cfg, member_role_ids, now)
            if decision.action == ActionType.NONE:
                continue

            if dry_run:
                summaries.append(f"[DRY RUN] {member.display_name}: {decision.action.value} — {decision.reason}")
                continue

            result_line = await self._execute_decision(guild, member, cfg, decision, now)
            if result_line:
                summaries.append(result_line)

        return summaries

    async def _execute_decision(
        self,
        guild: discord.Guild,
        member: discord.Member,
        cfg: GuildConfig,
        decision: MemberDecision,
        now: float,
    ) -> str:
        if decision.action == ActionType.SEND_WARNING:
            return await self._send_warning(guild, member, cfg, decision, now)
        if decision.action == ActionType.DEMOTE:
            return await self._apply_role_change(
                guild=guild,
                member=member,
                cfg=cfg,
                from_role_id=decision.from_role_id,
                to_role_id=decision.to_role_id,
                is_promotion=False,
                reason=decision.reason,
                now=now,
            )
        if decision.action == ActionType.PROMOTE:
            return await self._apply_role_change(
                guild=guild,
                member=member,
                cfg=cfg,
                from_role_id=decision.from_role_id,
                to_role_id=decision.to_role_id,
                is_promotion=True,
                reason=decision.reason,
                now=now,
            )
        return ""

    async def _send_warning(
        self,
        guild: discord.Guild,
        member: discord.Member,
        cfg: GuildConfig,
        decision: MemberDecision,
        now: float,
    ) -> str:
        warn_num = decision.warning_number
        max_warn = decision.max_warnings
        embed = discord.Embed(
            title=f"⚠️ ISMB Staff Inactivity Warning ({warn_num}/{max_warn})",
            description=(
                f"Hello {member.mention}, you have been inactive on **{guild.name}** "
                f"(Discord and in-game) for more than **{cfg.inactivity_days:g} days**.\n\n"
                f"**Come back to the server, reply to this DM, or click Check In below** "
                f"before your next weekly warning.\n"
                f"If you remain inactive for **one more week after this second warning**, "
                f"you will be demoted by one staff rank."
                if warn_num == max_warn
                else f"**Come back to the server, reply to this DM, or click Check In below** "
                f"before your next warning in **{cfg.warning_interval_hours / 24:g} days**. "
                f"If you remain inactive through the next two weeks, you will be demoted by one staff rank."
            ),
            color=discord.Color.orange() if warn_num < max_warn else discord.Color.red(),
        )
        embed.set_footer(text=f"Warning {warn_num} of {max_warn}")

        dm_sent = False
        try:
            await member.send(embed=embed, view=CheckInView(self))
            dm_sent = True
        except (discord.Forbidden, discord.HTTPException):
            dm_sent = False

        self.db.mark_warning_sent(guild.id, member.id, now)
        detail = f"Warning {warn_num}/{max_warn} sent by DM (dm={dm_sent})"
        self.db.add_audit_log(guild.id, member.id, "WARNING_SENT", detail, now)
        await self._send_log(guild, cfg, f"⚠️ Inactivity warning **{warn_num}/{max_warn}** issued to <@{member.id}> by DM (DM delivered: {dm_sent}).")
        return f"⚠️ {member.display_name}: {detail}"

    async def _apply_role_change(
        self,
        guild: discord.Guild,
        member: discord.Member,
        cfg: GuildConfig,
        from_role_id: int | None,
        to_role_id: int | None,
        is_promotion: bool,
        reason: str,
        now: float,
    ) -> str:
        from_role = guild.get_role(from_role_id) if from_role_id else None
        to_role = guild.get_role(to_role_id) if to_role_id else None

        try:
            if from_role and from_role in member.roles:
                await member.remove_roles(from_role, reason=reason)
            if to_role and to_role not in member.roles:
                await member.add_roles(to_role, reason=reason)
        except discord.Forbidden:
            err = f"Missing permission or role hierarchy too low to update roles for {member.display_name}"
            logger.warning("%s in guild %s", err, guild.id)
            self.db.add_audit_log(guild.id, member.id, "ROLE_CHANGE_FAILED", err, now)
            await self._send_log(guild, cfg, f"❌ {err}")
            return f"❌ {member.display_name}: {err}"

        from_name = from_role.name if from_role else "None"
        to_name = to_role.name if to_role else "Removed from staff"

        if is_promotion:
            self.db.mark_promoted(guild.id, member.id, now)
            action_key = "PROMOTED"
            summary = f"🎉 Promoted <@{member.id}>: **{from_name}** → **{to_name}** ({reason})"
            dm_text = f"🎉 Congratulations! You have been promoted to **{to_name}** in **{guild.name}** ISMB staff for staying active!"
        else:
            self.db.mark_demoted(guild.id, member.id, now)
            action_key = "DEMOTED"
            summary = f"🔻 Demoted <@{member.id}>: **{from_name}** → **{to_name}** ({reason})"
            dm_text = f"🔻 Your ISMB staff rank in **{guild.name}** has been demoted from **{from_name}** to **{to_name}** due to inactivity after unanswered warnings."

        self.db.add_audit_log(guild.id, member.id, action_key, f"{from_name} -> {to_name}: {reason}", now)
        await self._send_log(guild, cfg, summary)

        try:
            await member.send(dm_text)
        except (discord.Forbidden, discord.HTTPException):
            pass

        return summary

    async def _send_log(self, guild: discord.Guild, cfg: GuildConfig, content: str) -> None:
        if not cfg.log_channel_id:
            return
        channel = guild.get_channel(cfg.log_channel_id)
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send(content)
            except (discord.Forbidden, discord.HTTPException):
                pass

    # ------------------------------------------------------------------
    # Slash Commands
    # ------------------------------------------------------------------
    def _register_commands(self) -> None:
        @self.command(name="sync")
        @commands.has_permissions(administrator=True)
        async def prefix_sync(ctx: commands.Context[ISMBStaffBot]) -> None:
            if ctx.guild is None:
                return
            self.tree.copy_global_to(guild=ctx.guild)
            synced = await self.tree.sync(guild=ctx.guild)
            await ctx.send(f"Synced {len(synced)} slash commands to **{ctx.guild.name}**.")

        @self.tree.command(
            name="setup_ladder",
            description="Set the ISMB staff role ladder ordered from lowest rank to highest rank.",
        )
        @app_commands.default_permissions(manage_roles=True)
        @app_commands.describe(
            role1="Lowest staff rank",
            role2="2nd rank (higher than role1)",
            role3="3rd rank",
            role4="4th rank",
            role5="5th rank",
            role6="6th rank",
            role7="7th rank",
            role8="8th (highest) rank",
        )
        async def setup_ladder(
            interaction: discord.Interaction,
            role1: discord.Role,
            role2: discord.Role | None = None,
            role3: discord.Role | None = None,
            role4: discord.Role | None = None,
            role5: discord.Role | None = None,
            role6: discord.Role | None = None,
            role7: discord.Role | None = None,
            role8: discord.Role | None = None,
        ) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return

            roles = [r for r in (role1, role2, role3, role4, role5, role6, role7, role8) if r is not None]
            seen: set[int] = set()
            deduped: list[discord.Role] = []
            for r in roles:
                if r.id not in seen:
                    seen.add(r.id)
                    deduped.append(r)

            cfg = self.db.get_guild_config(interaction.guild.id)
            cfg.staff_ladder_role_ids = [r.id for r in deduped]
            self.db.save_guild_config(cfg)

            now = time.time()
            synced_count = 0
            for member in interaction.guild.members:
                if not member.bot and self._is_on_ladder(member, cfg):
                    self.db.ensure_staff_member(interaction.guild.id, member.id, now)
                    synced_count += 1

            ladder_text = "\n".join(f"{i + 1}. {r.mention}" for i, r in enumerate(deduped))
            await interaction.response.send_message(
                f"✅ Saved ISMB staff ladder (lowest → highest):\n{ladder_text}\n\n"
                f"Detected **{synced_count}** current staff members.",
                ephemeral=True,
            )

        @self.tree.command(name="ladder_view", description="View the current ISMB staff role ladder.")
        async def ladder_view(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            cfg = self.db.get_guild_config(interaction.guild.id)
            if not cfg.staff_ladder_role_ids:
                await interaction.response.send_message(
                    "No ISMB staff ladder configured yet. An admin can run `/setup_ladder`.",
                    ephemeral=True,
                )
                return
            lines = []
            for idx, rid in enumerate(cfg.staff_ladder_role_ids):
                role = interaction.guild.get_role(rid)
                lines.append(f"{idx + 1}. {role.mention if role else f'Unknown({rid})'}")
            demoted_txt = f"<@&{cfg.demoted_role_id}>" if cfg.demoted_role_id else "Remove staff role"
            await interaction.response.send_message(
                f"**ISMB Staff Ladder (lowest → highest):**\n" + "\n".join(lines) + f"\n\nDemote fallback: {demoted_txt}",
                ephemeral=True,
            )

        @self.tree.command(
            name="config",
            description="View or update ISMB warning, demotion, and promotion rules.",
        )
        @app_commands.default_permissions(manage_roles=True)
        async def config_cmd(
            interaction: discord.Interaction,
            inactivity_days: app_commands.Range[float, 0.05, 90.0] | None = None,
            max_warnings: app_commands.Range[int, 1, 10] | None = None,
            warning_interval_hours: app_commands.Range[float, 0.1, 168.0] | None = None,
            promotion_interval_days: app_commands.Range[float, 1.0, 90.0] | None = None,
            min_active_events_for_promo: app_commands.Range[int, 1, 500] | None = None,
            log_channel: discord.TextChannel | None = None,
            game_log_channel: discord.TextChannel | None = None,
            demoted_role: discord.Role | None = None,
            auto_promote: bool | None = None,
            auto_demote: bool | None = None,
        ) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return

            cfg = self.db.get_guild_config(interaction.guild.id)
            if inactivity_days is not None:
                cfg.inactivity_days = float(inactivity_days)
            if max_warnings is not None:
                cfg.max_warnings = int(max_warnings)
            if warning_interval_hours is not None:
                cfg.warning_interval_hours = float(warning_interval_hours)
            if promotion_interval_days is not None:
                cfg.promotion_interval_days = float(promotion_interval_days)
            if min_active_events_for_promo is not None:
                cfg.min_active_events_for_promo = int(min_active_events_for_promo)
            if log_channel is not None:
                cfg.log_channel_id = log_channel.id
            if game_log_channel is not None:
                cfg.game_log_channel_id = game_log_channel.id
            if demoted_role is not None:
                cfg.demoted_role_id = demoted_role.id
            if auto_promote is not None:
                cfg.auto_promote = bool(auto_promote)
            if auto_demote is not None:
                cfg.auto_demote = bool(auto_demote)

            self.db.save_guild_config(cfg)

            embed = discord.Embed(title="⚙️ ISMB Staff Bot Configuration", color=discord.Color.blurple())
            embed.add_field(name="Inactivity Threshold", value=f"{cfg.inactivity_days:g} days", inline=True)
            embed.add_field(name="Max Warnings", value=f"{cfg.max_warnings} warnings", inline=True)
            embed.add_field(name="Warning Interval", value=f"{cfg.warning_interval_hours:g} hours", inline=True)
            embed.add_field(name="Promotion Interval", value=f"{cfg.promotion_interval_days:g} days", inline=True)
            embed.add_field(name="Min Activity Points", value=f"{cfg.min_active_events_for_promo} events", inline=True)
            embed.add_field(
                name="Automation",
                value=f"Auto-Promote: `{cfg.auto_promote}` | Auto-Demote: `{cfg.auto_demote}`",
                inline=True,
            )
            embed.add_field(
                name="Channels",
                value=(
                    f"Staff warnings: DM\n"
                    f"Admin notices: {f'<#{cfg.log_channel_id}>' if cfg.log_channel_id else 'Not set'}\n"
                    f"Game Logs: {f'<#{cfg.game_log_channel_id}>' if cfg.game_log_channel_id else 'Not set'}"
                ),
                inline=False,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(name="checkin", description="Check in as an active ISMB staff member and clear warnings.")
        async def checkin_cmd(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command inside the ISMB server.", ephemeral=True)
                return
            updated = await self.handle_checkin(interaction.user.id, interaction.guild.id, source="checkin")
            if not updated:
                await interaction.response.send_message(
                    "You are not currently on the configured ISMB staff ladder.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                "✅ Check-in recorded! Your activity timer is refreshed and any active warnings are cleared.",
                ephemeral=True,
            )

        @self.tree.command(name="link_game", description="Link your in-game username to your Discord account for game activity tracking.")
        async def link_game_cmd(
            interaction: discord.Interaction,
            game_username: str,
            member: discord.Member | None = None,
        ) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            target = member or interaction.user
            if (
                member is not None
                and member.id != interaction.user.id
                and isinstance(interaction.user, discord.Member)
                and not interaction.user.guild_permissions.manage_roles
            ):
                await interaction.response.send_message(
                    "Only staff managers with Manage Roles can link another member's username.",
                    ephemeral=True,
                )
                return

            self.db.link_game_username(interaction.guild.id, game_username, target.id)
            await interaction.response.send_message(
                f"🎮 Linked in-game name `{game_username.strip()}` to {target.mention}.",
                ephemeral=True,
            )

        @self.tree.command(name="leave", description="Put a staff member on excused leave (0 days clears leave).")
        @app_commands.default_permissions(manage_roles=True)
        async def leave_cmd(
            interaction: discord.Interaction,
            member: discord.Member,
            days: app_commands.Range[int, 0, 90],
        ) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            now = time.time()
            until_ts = None if days == 0 else now + days * 86400.0
            self.db.set_leave(interaction.guild.id, member.id, until_ts, now)
            if until_ts is None:
                self.db.add_audit_log(interaction.guild.id, member.id, "LEAVE_CLEARED", f"By {interaction.user.id}", now)
                await interaction.response.send_message(f"✅ Cleared excused leave for {member.mention}.", ephemeral=True)
            else:
                self.db.add_audit_log(interaction.guild.id, member.id, "LEAVE_SET", f"{days} days by {interaction.user.id}", now)
                await interaction.response.send_message(
                    f"🛫 {member.mention} is on excused leave until <t:{int(until_ts)}:D>.",
                    ephemeral=True,
                )

        @self.tree.command(name="staff_status", description="Show activity, warning counts, and promotion readiness for ISMB staff.")
        async def staff_status_cmd(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            cfg = self.db.get_guild_config(interaction.guild.id)
            if not cfg.staff_ladder_role_ids:
                await interaction.response.send_message(
                    "No staff ladder configured yet. Run `/setup_ladder` first.",
                    ephemeral=True,
                )
                return

            now = time.time()
            lines: list[str] = []
            for member in interaction.guild.members:
                if member.bot:
                    continue
                role_ids = {r.id for r in member.roles}
                idx = find_current_ladder_index(cfg.staff_ladder_role_ids, role_ids)
                if idx is None:
                    continue
                rec = self.db.ensure_staff_member(interaction.guild.id, member.id, now)
                role = interaction.guild.get_role(cfg.staff_ladder_role_ids[idx])
                role_name = role.name if role else f"Rank {idx + 1}"
                leave_tag = (
                    f" | 🛫 Leave until <t:{int(rec.on_leave_until)}:d>"
                    if rec.on_leave_until and rec.on_leave_until > now
                    else ""
                )
                lines.append(
                    f"• {member.mention} (**{role_name}**) — Active: <t:{int(rec.last_active_at)}:R> | "
                    f"Points: `{rec.active_points}/{cfg.min_active_events_for_promo}` | "
                    f"Warnings: `{rec.warning_count}/{cfg.max_warnings}`{leave_tag}"
                )

            if not lines:
                await interaction.response.send_message("No members currently hold an ISMB staff ladder role.", ephemeral=True)
                return

            embed = discord.Embed(
                title=f"📋 ISMB Staff Status ({len(lines)} members)",
                description="\n".join(lines[:25]),
                color=discord.Color.green(),
            )
            if len(lines) > 25:
                embed.set_footer(text=f"Showing first 25 of {len(lines)} staff members")
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(name="run_check", description="Run the ISMB inactivity warning, demotion, and promotion check now.")
        @app_commands.default_permissions(manage_roles=True)
        async def run_check_cmd(interaction: discord.Interaction, dry_run: bool = False) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            results = await self.evaluate_guild(interaction.guild, dry_run=dry_run)
            if not results:
                await interaction.followup.send("No warnings, promotions, or demotions due right now.", ephemeral=True)
                return
            await interaction.followup.send("\n".join(results[:20]), ephemeral=True)

        @self.tree.command(name="promote", description="Manually promote a staff member up one rank on the ISMB ladder.")
        @app_commands.default_permissions(manage_roles=True)
        async def promote_cmd(interaction: discord.Interaction, member: discord.Member) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            cfg = self.db.get_guild_config(interaction.guild.id)
            from_id, to_id = compute_next_role_up(cfg.staff_ladder_role_ids, {r.id for r in member.roles})
            if from_id is None or to_id is None:
                await interaction.response.send_message(
                    "Member is not on the staff ladder or is already at the highest rank.",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=True)
            msg = await self._apply_role_change(
                interaction.guild,
                member,
                cfg,
                from_id,
                to_id,
                is_promotion=True,
                reason=f"Manual promotion by {interaction.user}",
                now=time.time(),
            )
            await interaction.followup.send(msg, ephemeral=True)

        @self.tree.command(name="demote", description="Manually demote a staff member down one rank on the ISMB ladder.")
        @app_commands.default_permissions(manage_roles=True)
        async def demote_cmd(interaction: discord.Interaction, member: discord.Member) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            cfg = self.db.get_guild_config(interaction.guild.id)
            from_id, to_id = compute_next_role_down(
                cfg.staff_ladder_role_ids,
                {r.id for r in member.roles},
                cfg.demoted_role_id,
            )
            if from_id is None:
                await interaction.response.send_message(
                    "Member does not hold any role on the ISMB staff ladder.",
                    ephemeral=True,
                )
                return
            await interaction.response.defer(ephemeral=True)
            msg = await self._apply_role_change(
                interaction.guild,
                member,
                cfg,
                from_id,
                to_id,
                is_promotion=False,
                reason=f"Manual demotion by {interaction.user}",
                now=time.time(),
            )
            await interaction.followup.send(msg, ephemeral=True)

        @self.tree.command(name="audit_log", description="View recent ISMB staff warnings, promotions, and demotions.")
        @app_commands.default_permissions(manage_roles=True)
        async def audit_log_cmd(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await interaction.response.send_message("Use this command in a server.", ephemeral=True)
                return
            entries = self.db.get_audit_logs(interaction.guild.id, limit=15)
            if not entries:
                await interaction.response.send_message("No audit log entries recorded yet.", ephemeral=True)
                return
            lines = [
                f"• <t:{int(float(e['created_at']))}:R> **{e['action']}** (<@{e['user_id']}>) — {e['details']}"
                for e in entries
            ]
            embed = discord.Embed(
                title="📜 ISMB Staff Audit Log",
                description="\n".join(lines),
                color=discord.Color.dark_teal(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
