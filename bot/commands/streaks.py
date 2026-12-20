"""Reading streak commands (``/streak ...``).

Members register a daily goal, log their reading, and keep a streak alive.
Admins can point the feature at a channel and backfill missed days.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date as _date, datetime, timedelta
from typing import Literal

import discord
from discord import app_commands

from ..notifications import announce_level_up, announce_streak_closed
from ..services import streaks as streak_service
from ..services.coupons import DEFAULT_FALLBACK_IMAGE
from ..services.level_rewards import sync_member_roles
from ..services.members import resolve_members
from ..services.streaks import (
    LEVEL_THRESHOLD,
    RESCUE_GOLDEN,
    STATUS_CLOSED,
    Streak,
    StreakGoal,
    StreakLog,
    display_level,
    valid_timezone,
)
from ..services.embeds import new_embed, set_transparent_image
from ..services.channels import resolve_updates_channel
from ..client import bot_of
from ..texts import t, t_choice
from .autocomplete import timezone_autocomplete
from .checks import in_admin_test_channel, require_admin
from .listing import placement, set_author
from .views import (
    ExpiringView,
    ensure_author,
    message_author_id,
    track_view,
    tracked_check,
    tracked_row,
    tracked_row_if_present,
    update_interaction_state,
)

RESCUE_CUSTOM_ID = "streaks:rescue"
LOG_CUSTOM_ID = "streaks:log"
TODAY_CUSTOM_ID = "streaks:today"
EDIT_CUSTOM_ID = "streaks:edit"
LEADERBOARD_ONGOING_CUSTOM_ID = "streaks:leaderboard:ongoing"
LEADERBOARD_ALL_TIME_CUSTOM_ID = "streaks:leaderboard:all"

STREAK_ACTION_LIFETIME_SECONDS = 2 * 60 * 60
STREAK_LEADERBOARD_LIFETIME_SECONDS = 120
STREAK_ACTION_VIEW_KIND = "streak_actions"
STREAK_LOG_VIEW_KIND = "streak_log"
STREAK_LEADERBOARD_VIEW_KIND = "streak_leaderboard"

logger = logging.getLogger(__name__)

streaks_group = app_commands.Group(
    name="streak",
    description=t("streaks.group_description"),
)

channel_group = app_commands.Group(
    name="channel",
    description=t("streaks.channel.group_description"),
    parent=streaks_group,
)

admin_group = app_commands.Group(
    name="admin",
    description=t("streaks.admin.group_description"),
    parent=streaks_group,
)


BOOK_MAX_LENGTH = 100


def _service(interaction: discord.Interaction) -> streak_service.StreakService:
    return bot_of(interaction).streaks


def _icons() -> dict[str, str]:
    return {key: t(f"streaks.icons.{key}") for key in (
        "upcoming",
        "success",
        "success_today",
        "partial",
        "zero",
        "rescue",
        "golden",
    )}


def _format_hour(hour: int) -> str:
    key = "components.time.hour_am" if hour < 12 else "components.time.hour_pm"
    return t(key, hour=hour % 12 or 12)


def _reminder_text(goal: StreakGoal) -> str:
    hour = _format_hour(goal.custom_hour) if goal.custom_hour else ""
    return t(f"streaks.shared.reminder.{goal.reminder}", hour=hour)


def _format_date(day: _date) -> str:
    return streak_service.format_date(day)


def _format_date_short(day: _date) -> str:
    return t(
        "components.date.month_day_year",
        month=t(f"components.months_short.{day.month}"),
        day=f"{day.day:02d}",
        year=day.year,
    )


def _format_local_datetime(now: datetime) -> str:
    key = (
        "components.time.short_am"
        if now.hour < 12
        else "components.time.short_pm"
    )
    return (
        f"{_format_date_short(now.date())} "
        + t(key, hour=now.hour % 12 or 12, minute=f"{now.minute:02d}")
    )


def _format_local_now(timezone: str) -> str:
    return _format_local_datetime(
        streak_service.local_now(streak_service.utcnow(), timezone)
    )


def _dry_marker(client: discord.Client) -> str:
    service = getattr(client, "streaks", None)
    if service is not None and service.dry_run:
        return t("streaks.info.dry_icon") + " ‎ "
    return ""


def _slots(
    streak: Streak, logs: list[StreakLog], goal: StreakGoal, *, highlight: bool
) -> str:
    today = streak_service.local_date(streak_service.utcnow(), goal.timezone)
    slots = streak_service.window_slots(
        logs,
        days_logged=streak.days_logged,
        highlight_today=highlight,
        today=today,
        icons=_icons(),
    )
    return "# " + " \u200e ".join(slots)


def _window_successes(streak: Streak, logs: list[StreakLog]) -> int:
    remainder = streak.days_logged % LEVEL_THRESHOLD
    window = logs[-remainder:] if remainder else []
    return sum(1 for entry in window if entry.outcome == "success")


def _add_goal_fields(embed: discord.Embed, goal: StreakGoal) -> None:
    embed.add_field(
        name=t("streaks.shared.goal_field"),
        value=t("streaks.shared.per_day", amount=goal.amount, unit=goal.unit),
        inline=True,
    )
    embed.add_field(
        name=t("streaks.shared.timezone_field"),
        value=t(
            "streaks.shared.timezone_value",
            timezone=goal.timezone,
            current=_format_local_now(goal.timezone),
        ),
        inline=True,
    )
    embed.add_field(
        name=t("streaks.shared.notification_field"),
        value=_reminder_text(goal),
        inline=True,
    )


async def _channel_guard(interaction: discord.Interaction) -> bool:
    channel_id = _service(interaction).channel_id
    if (
        channel_id is None
        or interaction.channel_id == channel_id
        or in_admin_test_channel(interaction)
    ):
        return True
    await interaction.response.send_message(
        t("streaks.errors.wrong_channel", channel=f"<#{channel_id}>"),
        ephemeral=True,
    )
    return False


def _coupon_awards(
    progress: streak_service.LevelProgress,
) -> list[streak_service.LevelAward]:
    """Every cleared level needs a coupon, even if awards were not recorded."""
    if progress.awards:
        return progress.awards
    if progress.leveled:
        return [
            streak_service.LevelAward(
                level=progress.level, xp=progress.xp_awarded
            )
        ]
    return []


def _will_generate_coupons(
    interaction: discord.Interaction,
    progress: streak_service.LevelProgress,
) -> bool:
    return (
        bool(_coupon_awards(progress))
        and getattr(interaction.client, "coupons", None) is not None
    )


async def _generate_coupons(
    interaction: discord.Interaction,
    member: discord.Member | discord.User,
    goal: StreakGoal,
    progress: streak_service.LevelProgress,
) -> list:
    """Render and upload one coupon per cleared level, in award order."""
    coupons = getattr(interaction.client, "coupons", None)
    awards = _coupon_awards(progress)
    if not awards or coupons is None:
        return []
    on_date = streak_service.local_date(streak_service.utcnow(), goal.timezone)
    fallback = getattr(
        interaction.client, "coupon_fallback_image", DEFAULT_FALLBACK_IMAGE
    )
    coupon_results = []
    for award in awards:
        coupon = await coupons.generate(
            display_name=member.display_name,
            level=award.level,
            on_date=on_date,
            xp=award.xp,
            fallback_image=fallback,
            frozen=progress.xp_frozen,
        )
        coupon_results.append(coupon)
    return coupon_results


def _coupon_embed(client: discord.Client, url: str, color: int | None = None) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t("streaks.coupon.title")
    embed.set_image(url=url)
    if color is not None:
        embed.colour = discord.Colour(color)
    return embed


async def _handle_progress(
    interaction: discord.Interaction,
    progress: streak_service.LevelProgress,
    member: discord.Member | discord.User,
    *,
    coupon_urls: list[str] | None = None,
    coupon_colors: list[int | None] | None = None,
    coupons_embedded: int = 0,
) -> None:
    """Apply XP reward roles, celebrate milestones and send extra coupons."""
    if not progress.leveled and not progress.awards:
        return
    if progress.anniversary:
        embed = new_embed(interaction.client)
        embed.title = t("streaks.anniversary.title")
        embed.description = t(
            "streaks.anniversary.content",
            user_id=member.id,
            days=progress.level * LEVEL_THRESHOLD,
        )
        embed.set_footer(text=t("streaks.anniversary.footer"))
        embed.set_image(url=t_choice("streaks.anniversary.images"))
        await interaction.followup.send(embed=embed)
    if (
        not progress.dry_run
        and progress.xp_new_level is not None
        and progress.xp_new_level != progress.xp_old_level
        and interaction.guild is not None
    ):
        await sync_member_roles(
            interaction.guild,
            member,
            progress.xp_new_level,
            bot_of(interaction).level_rewards,
        )
        await announce_level_up(
            interaction.channel, member, progress.xp_new_level
        )
    urls = coupon_urls or []
    colors = coupon_colors or []
    for idx, url in enumerate(urls[coupons_embedded:]):
        color = colors[coupons_embedded + idx] if len(colors) > coupons_embedded + idx else None
        await interaction.followup.send(embed=_coupon_embed(interaction.client, url, color=color))


def _register_step_embed(
    client: discord.Client, amount: int, unit: str, timezone: str
) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t("streaks.register.step_title")
    embed.description = t(
        "streaks.register.step_description",
        amount=amount,
        unit=unit,
        timezone=timezone,
        options=t(
            "streaks.shared.reminder_options",
            none_emoji=t("streaks.shared.reminder_none_emoji"),
            custom_emoji=t("streaks.shared.reminder_custom_emoji"),
            last_emoji=t("streaks.shared.reminder_last_emoji"),
            both_emoji=t("streaks.shared.reminder_both_emoji")
        ),
    )
    set_transparent_image(embed, client)
    return embed


def _edit_menu_embed(client: discord.Client) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t("streaks.edit.title")
    embed.description = t("streaks.edit.menu_description")
    set_transparent_image(embed, client)
    return embed


def _edit_confirmation_embed(
    client: discord.Client, goal: StreakGoal, confirmation_key: str
) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t("streaks.edit.confirmed_title")
    embed.description = t(f"streaks.edit.{confirmation_key}")
    _add_goal_fields(embed, goal)
    set_transparent_image(embed, client)
    return embed


def _reminders_prompt_embed(client: discord.Client) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t("streaks.edit.reminders_title")
    embed.description = t(
        "streaks.edit.reminders_description",
        options=t(
            "streaks.shared.reminder_options",
            none_emoji=t("streaks.shared.reminder_none_emoji"),
            custom_emoji=t("streaks.shared.reminder_custom_emoji"),
            last_emoji=t("streaks.shared.reminder_last_emoji"),
            both_emoji=t("streaks.shared.reminder_both_emoji")
        ),
    )
    set_transparent_image(embed, client)
    return embed


def _register_confirmed_embed(
    client: discord.Client, goal: StreakGoal
) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t("streaks.register.confirmed_title")
    embed.description = t("streaks.register.confirmed_description", mention=goal.user_id)
    _add_goal_fields(embed, goal)
    set_transparent_image(embed, client)
    return embed


def _hour_embed(client: discord.Client) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t("streaks.register.custom_title")
    embed.description = t("streaks.register.custom_description")
    set_transparent_image(embed, client)
    return embed


def _level_progress_text(progress: streak_service.LevelProgress) -> str:
    """Describe how the streak XP moved the member's normal level."""
    if progress.xp_frozen:
        return t("streaks.shared.xp_frozen")
    if (
        progress.xp_old_level is None
        or progress.xp_new_level is None
        or progress.xp_progress_start is None
        or progress.xp_progress_end is None
        or progress.xp_needed is None
    ):
        return ""
    if progress.xp_old_level == progress.xp_new_level:
        return t(
            "streaks.shared.level_progress",
            l=progress.xp_old_level,
            n1=progress.xp_progress_start,
            n2=progress.xp_progress_end,
            needed=progress.xp_needed,
        )
    return t(
        "streaks.shared.level_progress_up",
        l1=progress.xp_old_level,
        l2=progress.xp_new_level,
        n1=progress.xp_progress_start,
        n2=progress.xp_progress_end,
        needed=progress.xp_needed,
    )


def _log_embed(
    client: discord.Client,
    member: discord.abc.User,
    result: streak_service.LogResult,
    coupon_url: str | None = None,
    coupon_color: int | None = None,
    book: str | None = None,
) -> discord.Embed:
    goal = result.goal
    log = result.log
    embed = new_embed(client)
    set_author(embed, member, member.display_name)
    embed.title = t("streaks.log.title")
    embed.description = _slots(result.streak, result.logs, goal, highlight=True)
    embed.add_field(
        name=t("streaks.shared.date_field"),
        value=_format_date(log.log_date),
        inline=True,
    )
    amount_value = t("streaks.log.amount_value", amount=log.amount, unit=goal.unit)
    if book:
        amount_value += t("streaks.log.book_line", book=book)
    embed.add_field(
        name=t("streaks.log.amount_field"), value=amount_value, inline=True
    )
    embed.add_field(
        name=t("streaks.shared.level_field"),
        value=t(
            "streaks.shared.level_value",
            level=str(display_level(result.streak.days_logged)),
            emoji=t("streaks.icons.level_emoji"),
        ),
        inline=True,
    )

    if log.outcome == streak_service.OUTCOME_SUCCESS:
        achievement_value = t(
            "streaks.log.achievement_success_value",
            percent=log.percent,
            amount=goal.amount,
            unit=goal.unit,
        )
    else:
        achievement_value = t("streaks.log.achievement_failure_value")

    embed.add_field(
        name=t("streaks.log.achievement_field"),
        value=achievement_value,
        inline=False,
    )

    level_progress = _level_progress_text(result.progress)
    if result.progress.leveled:
        content = t(
            "streaks.log.level_up_content",
            days=result.streak.days_logged,
            level=result.progress.level,
            level_emoji=t("streaks.icons.level_emoji"),
            rescue_emoji=t("streaks.icons.rescue"),
            xp=result.progress.xp_awarded,
            level_progress=level_progress,
        )

        if result.progress.anniversary:
            content += t(
                "streaks.log.level_up_anniversary",
                rescue_emoji=t("streaks.icons.golden"),
                level_progress=level_progress,
            )

        if result.progress.golden_granted >= 1:
            content += t("streaks.log.level_up_50th", rescue_emoji=t("streaks.icons.golden"))

        embed.add_field(
            name=t("streaks.log.level_up_title"), value=content, inline=False
        )
    if result.progress.top_up and result.progress.xp_awarded > 0:
        embed.add_field(
            name=t("streaks.log.top_up_title"),
            value=t(
                "streaks.log.top_up_content",
                xp=result.progress.xp_awarded,
                level_progress=level_progress,
            ),
            inline=False,
        )
    if (
        result.progress.dry_run
        and not result.progress.xp_frozen
        and result.progress.xp_awarded > 0
    ):
        embed.add_field(
            name=t("streaks.info.dry_run_field"),
            value=t("streaks.log.dry_run", xp=result.progress.xp_awarded),
            inline=False,
        )
    if coupon_url:
        embed.set_image(url=coupon_url)
        if coupon_color is not None:
            embed.colour = discord.Colour(coupon_color)
    elif result.progress.anniversary:
        embed.set_image(url=t_choice("streaks.anniversary.images"))
    else:
        set_transparent_image(embed, client)
    return embed


async def _perform_log(
    interaction: discord.Interaction,
    amount: str,
    *,
    book: str | None = None,
    ephemeral: bool = False,
    reply_to: discord.Message | None = None,
) -> None:
    book = (book or "").strip() or None
    try:
        result = await _service(interaction).log_daily(
            user_id=interaction.user.id, amount_raw=amount, book=book
        )
    except streak_service.StreakError as exc:
        await interaction.response.send_message(
            t(exc.key, **exc.variables), ephemeral=True
        )
        return

    view = None
    if result.rescuable is not None:
        kind = streak_service.rescue_kind_for_closed(
            result.rescuable.end_date,
            result.goal.timezone,
            streak_service.utcnow(),
        )
        view = StreakRescueView(kind or streak_service.RESCUE_NORMAL)
    generating = _will_generate_coupons(interaction, result.progress)
    as_new_message = (
        reply_to is not None
        or interaction.type is discord.InteractionType.modal_submit
    )
    if as_new_message:
        await interaction.response.defer(thinking=True, ephemeral=True)
    elif generating:
        await interaction.response.defer(ephemeral=ephemeral)
    coupons = await _generate_coupons(
        interaction, interaction.user, result.goal, result.progress
    )
    coupon_url = coupons[0].url if coupons else None
    embed = _log_embed(
        interaction.client,
        interaction.user,
        result,
        coupon_url=coupon_url,
        coupon_color=getattr(coupons[0], "color", None) if coupons else None,
        book=book,
    )
    if as_new_message:
        message = await _reply_to_alert(interaction, reply_to, embed, view)
    elif generating:
        message = await interaction.edit_original_response(embed=embed, view=view)
    elif view is None:
        message = await interaction.response.send_message(
            embed=embed, ephemeral=ephemeral
        )
    else:
        message = await interaction.response.send_message(
            embed=embed, view=view, ephemeral=ephemeral
        )
    if result.progress.leveled:
        await _react_level_cleared(message)
    await _handle_progress(
        interaction,
        result.progress,
        interaction.user,
        coupon_urls=[c.url for c in coupons],
        coupon_colors=[getattr(c, "color", None) for c in coupons],
        coupons_embedded=1 if coupons else 0,
    )
    if result.closed is not None:
        channel = await resolve_updates_channel(
            interaction.client, interaction.guild
        )
        await announce_streak_closed(
            interaction.client, channel, closed=[result.closed]
        )


async def _reply_to_alert(
    interaction: discord.Interaction,
    alert: discord.Message | None,
    embed: discord.Embed,
    view: discord.ui.View | None,
) -> discord.Message | None:
    """Post the log as a reply so the alert message is left untouched."""
    message = None
    if alert is not None:
        try:
            message = await interaction.channel.send(
                embed=embed,
                view=view,
                reference=alert,
                mention_author=False,
            )
        except discord.HTTPException:
            logger.warning("Could not reply to a streak alert", exc_info=True)
    if message is None:
        try:
            message = await interaction.channel.send(embed=embed, view=view)
        except discord.HTTPException:
            logger.warning("Could not post a streak log", exc_info=True)
            message = await interaction.edit_original_response(
                embed=embed, view=view
            )
            if view is not None:
                view.message = message
            return message
    if view is not None:
        view.message = message
    try:
        await interaction.delete_original_response()
    except discord.HTTPException:
        logger.debug("Could not clear a deferred streak log", exc_info=True)
    return message


async def _react_level_cleared(message: discord.Message | None) -> None:
    """Acknowledge the single log that announced a completed streak level."""
    if message is None:
        return
    for emoji in (
        t("streaks.icons.level_cleared_clap"),
        t("streaks.icons.level_cleared_check"),
    ):
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            logger.warning("Could not react to a streak log", exc_info=True)


def _view_embed(
    client: discord.Client,
    member: discord.abc.User,
    goal: StreakGoal,
    streak: Streak | None,
    logs: list[StreakLog],
    *,
    rescuable: bool = False,
    rescued: streak_service.ReviveResult | None = None,
    coupon_url: str | None = None,
    coupon_color: int | None = None,
    xp_frozen: bool = False,
) -> discord.Embed:
    embed = new_embed(client)
    set_author(embed, member, member.display_name)
    embed.title = t(
        "streaks.view.title",
        user=discord.utils.escape_markdown(member.display_name),
    )
    if streak is None:
        embed.description = t("streaks.view.no_streak")
        _add_goal_fields(embed, goal)
        set_transparent_image(embed, client)
        return embed

    if streak.status == STATUS_CLOSED:
        if not rescuable:
            # The streak is beyond saving: show the goal but hide the streak.
            embed.description = t("streaks.view.streak_gone")
            _add_goal_fields(embed, goal)
            set_transparent_image(embed, client)
            return embed
        # A rescuable closed streak: no progress, just the facts.
        _add_goal_fields(embed, goal)
        embed.add_field(
            name=t("streaks.info.started_field"),
            value=t(
                "streaks.info.started_value",
                date=_format_date_short(streak.start_date),
                days=streak.days_logged,
                s="" if streak.days_logged == 1 else "s",
            ),
            inline=True,
        )
        embed.add_field(
            name=t("streaks.info.rescues_field"),
            value=t(
                "streaks.info.rescues_value",
                normal=streak.rescues_available,
                golden=streak.golden_available,
                normal_used=streak.rescues_used,
                golden_used=streak.golden_used,
                rescue_emoji=t("streaks.icons.rescue"),
                golden_emoji=t("streaks.icons.golden"),
            ),
            inline=True,
        )
        if streak.end_date is not None:
            embed.add_field(
                name=t("streaks.info.closed_field"),
                value=t(
                    "streaks.info.closed_rescuable_value",
                    date=_format_date(streak.end_date),
                ),
                inline=True,
            )
        last_log = streak.last_log_date or streak.start_date
        embed.add_field(
            name=t("streaks.info.logged_field"),
            value=_format_date_short(last_log),
            inline=True,
        )
        embed.add_field(
            name=t("streaks.shared.level_field"),
            value=t(
                "streaks.shared.level_value",
                level=str(display_level(streak.days_logged)),
                emoji=t("streaks.icons.level_emoji")
            ),
            inline=True,
        )
        set_transparent_image(embed, client)
        return embed

    tz = goal.timezone
    embed.description = _slots(streak, logs, goal, highlight=False)
    _add_goal_fields(embed, goal)
    embed.add_field(
        name=t("streaks.info.started_field"),
        value=t(
            "streaks.info.started_value",
            date=_format_date_short(streak.start_date),
            days=streak.days_logged,
            s="" if streak.days_logged == 1 else "s",
        ),
        inline=True,
    )
    embed.add_field(
        name=t("streaks.info.rescues_field"),
        value=t(
            "streaks.info.rescues_value",
            normal=streak.rescues_available,
            golden=streak.golden_available,
            normal_used=streak.rescues_used,
            golden_used=streak.golden_used,
            rescue_emoji=t("streaks.icons.rescue"),
            golden_emoji=t("streaks.icons.golden"),
        ),
        inline=True,
    )
    if streak.last_log_date:
        closes = streak_service.streak_deadline(streak.last_log_date, tz)
        embed.add_field(
            name=t("streaks.info.closes_field"),
            value=t("streaks.info.closes_value", ts=int(closes.timestamp())),
            inline=True,
        )
    today = streak_service.local_date(streak_service.utcnow(), tz)
    last_log = streak.last_log_date or streak.start_date
    embed.add_field(
        name=t("streaks.info.logged_field"),
        value=t(
            "streaks.info.logged_yes"
            if streak.last_log_date == today
            else "streaks.info.logged_no",
            date=_format_date_short(last_log),
        ),
        inline=True,
    )
    yesterday_log = next(
        (entry for entry in logs if entry.log_date == today - timedelta(days=1)),
        None,
    )
    if yesterday_log is not None:
        value = t(
            "streaks.info.yesterday_value",
            amount=yesterday_log.amount,
            unit=goal.unit,
        )
        if yesterday_log.outcome == streak_service.OUTCOME_SUCCESS:
            value += "\n" + t(
                "streaks.info.yesterday_percent", percent=yesterday_log.percent
            )
        embed.add_field(
            name=t("streaks.info.yesterday_field"),
            value=value,
            inline=True,
        )

    embed.add_field(
        name=t("streaks.shared.level_field"),
        value=t(
            "streaks.shared.level_value",
            level=str(display_level(streak.days_logged)),
            emoji=t("streaks.icons.level_emoji"),
        ),
        inline=True,
    )
    if streak.last_xp_at is not None:
        embed.add_field(
            name=t("streaks.info.coupon_field"),
            value=t(
                "streaks.info.coupon_value",
                date=_format_date(streak_service.local_date(streak.last_xp_at, tz)),
            ),
            inline=True,
        )
    else:
        embed.add_field(
            name=t("streaks.info.coupon_field"),
            value=t("streaks.info.coupon_none"),
            inline=True,
        )
    marker = _dry_marker(client)
    embed.add_field(
        name=t("streaks.info.total_xp_field"),
        value=t(
            "streaks.info.total_xp_value",
            xp=f"{marker}{0 if xp_frozen else streak.last_xp_amount}",
        ),
        inline=True,
    )
    if streak.status == streak_service.STATUS_ONGOING:
        projected = streak_service.on_track_xp(
            streak.level, streak.days_logged, _window_successes(streak, logs)
        )
        embed.add_field(
            name=t("streaks.info.on_track_field"),
            value=t(
                "streaks.info.on_track_frozen_value"
                if xp_frozen
                else "streaks.info.on_track_value",
                xp=f"{marker}{projected}",
            ),
            inline=True,
        )
    if rescued is not None and rescued.progress.leveled:
        emoji = (
            t("streaks.icons.golden")
            if rescued.rescue_type == RESCUE_GOLDEN
            else t("streaks.icons.rescue")
        )
        key = (
            "streaks.rescue.content_one"
            if rescued.patched_days == 1
            else "streaks.rescue.content"
        )
        embed.add_field(
            name=t("streaks.rescue.title"),
            value=t(
                key,
                emoji=emoji,
                days=rescued.patched_days,
                level=rescued.progress.level,
                level_emoji=t("streaks.icons.level_emoji"),
                xp=rescued.progress.xp_awarded,
                level_progress=_level_progress_text(rescued.progress),
            ),
            inline=False,
        )
        if (
            rescued.progress.dry_run
            and not rescued.progress.xp_frozen
            and rescued.progress.xp_awarded > 0
        ):
            embed.add_field(
                name=t("streaks.info.dry_run_field"),
                value=t("streaks.log.dry_run", xp=rescued.progress.xp_awarded),
                inline=False,
            )
    if coupon_url:
        embed.set_image(url=coupon_url)
        if coupon_color is not None:
            embed.colour = discord.Colour(coupon_color)
    else:
        set_transparent_image(embed, client)
    return embed


def _leaderboard_embed(
    client: discord.Client,
    rows: list[tuple[Streak, StreakGoal]],
    members: list[discord.Member | None],
    *,
    ongoing: bool,
) -> discord.Embed:
    embed = new_embed(client)
    embed.title = t(
        "streaks.leaderboard.ongoing_title"
        if ongoing
        else "streaks.leaderboard.all_time_title"
    )
    lines = [
        t(
            "streaks.leaderboard.ongoing_desc"
            if ongoing
            else "streaks.leaderboard.all_time_desc"
        ),
        ""
    ]
    for index, ((streak, _goal), member) in enumerate(zip(rows, members)):
        place = placement(index)
        mention = member.mention if member else f"<@{streak.user_id}>"
        latest = streak.last_log_date or streak.start_date
        lines.append(
            t("streaks.leaderboard.entry", place=place, mention=mention)
        )
        lines.append(
            t(
                "streaks.leaderboard.days_details",
                days=streak.days_logged,
                level=display_level(streak.days_logged),
                date=_format_date(latest),
                s="" if streak.days_logged == 1 else "s",
            )
        )
    embed.description = "\n".join(lines)
    set_transparent_image(embed, client)
    return embed


class _HourSelect(discord.ui.Select):
    def __init__(self) -> None:
        options = [
            discord.SelectOption(label=_format_hour(hour), value=str(hour))
            for hour in range(
                streak_service.CUSTOM_HOUR_MIN,
                streak_service.CUSTOM_HOUR_MAX + 1,
            )
        ]
        super().__init__(
            placeholder=t("streaks.register.custom_placeholder"),
            options=options,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.save(interaction, int(self.values[0]))  # type: ignore[attr-defined]


ReminderSaver = Callable[
    [discord.Interaction, str, int | None], Awaitable[StreakGoal]
]
SavedHandler = Callable[[discord.Interaction, StreakGoal], Awaitable[None]]


class _HourSelectView(ExpiringView):
    def __init__(
        self,
        author_id: int,
        reminder: str,
        save_reminder: ReminderSaver,
        on_saved: SavedHandler,
    ) -> None:
        super().__init__(timeout=180)
        self.author_id = author_id
        self.reminder = reminder
        self.save_reminder = save_reminder
        self.on_saved = on_saved
        self.add_item(_HourSelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await ensure_author(interaction, self.author_id)

    async def save(self, interaction: discord.Interaction, hour: int) -> None:
        try:
            goal = await self.save_reminder(interaction, self.reminder, hour)
        except streak_service.StreakError as exc:
            await interaction.response.send_message(
                t(exc.key, **exc.variables), ephemeral=True
            )
            return
        self.stop()
        await self.on_saved(interaction, goal)


class _ReminderChoiceView(ExpiringView):
    def __init__(
        self,
        author_id: int,
        save_reminder: ReminderSaver,
        on_saved: SavedHandler,
    ) -> None:
        super().__init__(timeout=180)
        self.author_id = author_id
        self.save_reminder = save_reminder
        self.on_saved = on_saved

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await ensure_author(interaction, self.author_id)

    async def _save(self, interaction: discord.Interaction, reminder: str) -> None:
        try:
            goal = await self.save_reminder(interaction, reminder, None)
        except streak_service.StreakError as exc:
            await interaction.response.send_message(
                t(exc.key, **exc.variables), ephemeral=True
            )
            return
        self.stop()
        await self.on_saved(interaction, goal)

    def _hour_view(self, reminder: str) -> _HourSelectView:
        return _HourSelectView(
            self.author_id, reminder, self.save_reminder, self.on_saved
        )

    async def _show_hours(
        self, interaction: discord.Interaction, reminder: str
    ) -> None:
        view = self._hour_view(reminder)
        view.message = interaction.message
        self.stop()
        await interaction.response.edit_message(
            embed=_hour_embed(interaction.client), view=view
        )

    @discord.ui.button(
        emoji=t("streaks.shared.reminder_none_emoji"),
        style=discord.ButtonStyle.secondary,
    )
    async def none(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._save(interaction, "none")

    @discord.ui.button(
        emoji=t("streaks.shared.reminder_custom_emoji"),
        style=discord.ButtonStyle.secondary,
    )
    async def custom(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._show_hours(interaction, "custom")

    @discord.ui.button(
        emoji=t("streaks.shared.reminder_last_emoji"),
        style=discord.ButtonStyle.secondary,
    )
    async def last_chance(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._save(interaction, "last_chance")

    @discord.ui.button(
        emoji=t("streaks.shared.reminder_both_emoji"),
        style=discord.ButtonStyle.secondary,
    )
    async def both(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._show_hours(interaction, "both")


async def _edit_save_reminder(
    interaction: discord.Interaction, reminder: str, custom_hour: int | None
) -> StreakGoal:
    service = _service(interaction)
    goal = await service.get_goal(interaction.user.id)
    if goal is None:
        raise streak_service.NotRegistered()
    return await service.save_goal(
        user_id=interaction.user.id,
        amount=goal.amount,
        unit=goal.unit,
        timezone=goal.timezone,
        reminder=reminder,
        custom_hour=custom_hour,
    )


def _register_saved(original: discord.Interaction) -> SavedHandler:
    async def save(
        interaction: discord.Interaction, goal: StreakGoal
    ) -> None:
        await interaction.response.send_message(
            embed=_register_confirmed_embed(interaction.client, goal)
        )
        try:
            await original.delete_original_response()
        except discord.HTTPException:
            pass

    return save


async def _edit_reminder_saved(
    interaction: discord.Interaction, goal: StreakGoal
) -> None:
    await _show_edit_menu(interaction, goal, "reminders_confirmation")


async def _show_edit_menu(
    interaction: discord.Interaction,
    goal: StreakGoal,
    confirmation_key: str,
) -> None:
    view = StreakEditView(interaction.user.id)
    view.message = interaction.message
    await interaction.response.edit_message(
        embeds=[
            _edit_confirmation_embed(
                interaction.client, goal, confirmation_key
            ),
            _edit_menu_embed(interaction.client),
        ],
        view=view,
    )


class _AmountUnitModal(discord.ui.Modal):
    def __init__(
        self, goal: StreakGoal, view: discord.ui.View | None = None
    ) -> None:
        super().__init__(title=t("streaks.edit.amount_modal_title"))
        self.view = view
        self.amount = discord.ui.TextInput(
            label=t("streaks.edit.amount_param"), default=str(goal.amount)
        )
        self.unit = discord.ui.TextInput(
            label=t("streaks.edit.unit_param"), default=goal.unit
        )
        self.add_item(self.amount)
        self.add_item(self.unit)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.amount.value).strip()
        try:
            amount = int(raw)
        except ValueError:
            await interaction.response.send_message(
                t("streaks.errors.invalid_amount", raw=raw), ephemeral=True
            )
            return
        if amount <= 0:
            await interaction.response.send_message(
                t("streaks.errors.amount_positive"), ephemeral=True
            )
            return
        unit = str(self.unit.value).strip()
        if not unit:
            await interaction.response.send_message(
                t("streaks.errors.invalid_amount", raw=unit), ephemeral=True
            )
            return
        service = _service(interaction)
        goal = await service.get_goal(interaction.user.id)
        if goal is None:
            await interaction.response.send_message(
                t("streaks.errors.not_registered"), ephemeral=True
            )
            return
        goal = await service.save_goal(
            user_id=interaction.user.id,
            amount=amount,
            unit=unit,
            timezone=goal.timezone,
            reminder=goal.reminder,
            custom_hour=goal.custom_hour,
        )
        if self.view is not None:
            self.view.stop()
        await _show_edit_menu(interaction, goal, "amount_confirmation")


class _TimezoneModal(discord.ui.Modal):
    def __init__(
        self, goal: StreakGoal, view: discord.ui.View | None = None
    ) -> None:
        super().__init__(title=t("streaks.edit.timezone_modal_title"))
        self.view = view
        self.timezone = discord.ui.TextInput(
            label=t("streaks.edit.timezone_param"), default=goal.timezone
        )
        self.add_item(self.timezone)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        zone = valid_timezone(str(self.timezone.value))
        if zone is None:
            await interaction.response.send_message(
                t(
                    "streaks.errors.invalid_timezone",
                    timezone=str(self.timezone.value),
                ),
                ephemeral=True,
            )
            return
        service = _service(interaction)
        goal = await service.get_goal(interaction.user.id)
        if goal is None:
            await interaction.response.send_message(
                t("streaks.errors.not_registered"), ephemeral=True
            )
            return
        goal = await service.save_goal(
            user_id=interaction.user.id,
            amount=goal.amount,
            unit=goal.unit,
            timezone=zone,
            reminder=goal.reminder,
            custom_hour=goal.custom_hour,
        )
        if self.view is not None:
            self.view.stop()
        await _show_edit_menu(interaction, goal, "timezone_confirmation")


class StreakEditView(ExpiringView):
    def __init__(self, author_id: int) -> None:
        super().__init__(timeout=180)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await ensure_author(interaction, self.author_id)

    async def _goal(self, interaction: discord.Interaction) -> StreakGoal | None:
        goal = await _service(interaction).get_goal(interaction.user.id)
        if goal is None:
            await interaction.response.send_message(
                t("streaks.errors.not_registered"), ephemeral=True
            )
        return goal

    @discord.ui.button(
        label=t("streaks.edit.amount_unit_button"),
        emoji=t("streaks.edit.amount_unit_button_emoji"),
        style=discord.ButtonStyle.secondary,
    )
    async def amount_unit(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        goal = await self._goal(interaction)
        if goal is None:
            return
        await interaction.response.send_modal(_AmountUnitModal(goal, self))

    @discord.ui.button(
        label=t("streaks.edit.timezone_button"),
        emoji=t("streaks.edit.timezone_button_emoji"),
        style=discord.ButtonStyle.secondary,
    )
    async def timezone(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        goal = await self._goal(interaction)
        if goal is None:
            return
        await interaction.response.send_modal(_TimezoneModal(goal, self))

    @discord.ui.button(
        label=t("streaks.edit.reminders_button"),
        emoji=t("streaks.edit.reminders_button_emoji"),
        style=discord.ButtonStyle.secondary,
    )
    async def reminders(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        view = _ReminderChoiceView(
            self.author_id,
            _edit_save_reminder,
            _edit_reminder_saved,
        )
        view.message = interaction.message
        self.stop()
        await interaction.response.edit_message(
            embed=_reminders_prompt_embed(interaction.client),
            view=view,
        )


async def _do_rescue(interaction: discord.Interaction) -> None:
    service = _service(interaction)
    found = await service.rescuable_for_user(interaction.user.id)
    if found is None:
        await interaction.response.send_message(
            t("streaks.errors.cant_rescue"), ephemeral=True
        )
        return
    streak, _goal = found
    try:
        result = await service.revive(
            streak_id=streak.id, user_id=interaction.user.id
        )
    except streak_service.StreakError:
        await interaction.response.send_message(
            t("streaks.errors.cant_rescue"), ephemeral=True
        )
        return
    view = getattr(interaction, "view", None)
    if view is not None and not getattr(view, "is_fallback", False):
        view.stop()
    generating = _will_generate_coupons(interaction, result.progress)
    if generating:
        await interaction.response.defer()
    coupons = await _generate_coupons(
        interaction, interaction.user, result.goal, result.progress
    )
    embed = _view_embed(
        interaction.client,
        interaction.user,
        result.goal,
        result.streak,
        result.logs,
        rescuable=False,
        rescued=result,
        coupon_url=coupons[0].url if coupons else None,
        coupon_color=getattr(coupons[0], "color", None) if coupons else None,
        xp_frozen=result.progress.xp_frozen,
    )
    view = _ViewActions(rescue=False, edit=True, log=True)
    view.message = interaction.message
    extra = [
        _coupon_embed(
            interaction.client, c.url, color=getattr(c, "color", None)
        )
        for c in coupons[1:]
    ]
    if generating:
        if extra:
            await interaction.edit_original_response(
                embeds=[embed, *extra], view=view
            )
        else:
            await interaction.edit_original_response(embed=embed, view=view)
    elif extra:
        await interaction.response.edit_message(
            embeds=[embed, *extra], view=view
        )
    else:
        await interaction.response.edit_message(embed=embed, view=view)
    await _handle_progress(
        interaction,
        result.progress,
        interaction.user,
        coupon_urls=[c.url for c in coupons],
        coupon_colors=[getattr(c, "color", None) for c in coupons],
        coupons_embedded=1 if coupons else 0,
    )


class _RescueButton(discord.ui.Button):
    def __init__(self, kind: str = streak_service.RESCUE_NORMAL) -> None:
        icon = (
            t("streaks.icons.golden")
            if kind == RESCUE_GOLDEN
            else t("streaks.icons.rescue")
        )
        super().__init__(
            label=t("streaks.shared.rescue_button"),
            emoji=icon,
            style=discord.ButtonStyle.secondary,
            custom_id=RESCUE_CUSTOM_ID,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _do_rescue(interaction)


class StreakRescueView(discord.ui.View):
    """Persistent "repair streak" button; works after restarts."""

    def __init__(
        self,
        kind: str = streak_service.RESCUE_NORMAL,
        *,
        is_fallback: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.is_fallback = is_fallback
        self.add_item(_RescueButton(kind))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed, _ = await tracked_row_if_present(interaction)
        return allowed


class _LogModal(discord.ui.Modal):
    def __init__(
        self,
        *,
        reply_to: discord.Message | None = None,
        last_book: str | None = None,
    ) -> None:
        super().__init__(title=t("streaks.log.modal_title"))
        self.reply_to = reply_to
        self.amount = discord.ui.TextInput(
            label=t("streaks.log.modal_amount"),
            placeholder=t("streaks.log.modal_placeholder"),
        )
        self.add_item(self.amount)
        self.book = discord.ui.TextInput(
            label=t("streaks.log.modal_book"),
            placeholder=t("streaks.log.modal_book_placeholder"),
            required=False,
            max_length=BOOK_MAX_LENGTH,
            default=last_book,
        )
        self.add_item(self.book)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _perform_log(
            interaction,
            str(self.amount.value),
            book=str(self.book.value),
            reply_to=self.reply_to or interaction.message,
        )


async def _today_message(
    service: streak_service.StreakService, user_id: int
) -> str:
    """The status text behind ``/streak today`` and the reminder button."""
    try:
        status = await service.today_status(user_id)
    except streak_service.StreakError:
        return t("streaks.today.not_registered")

    goal = status.goal
    if status.logged:
        message = t(
            "streaks.today.yes",
            amount=status.amount,
            unit=goal.unit,
            date=_format_date(status.last_date),
        )
    else:
        message = t("streaks.today.no_first")

    after_five = streak_service.local_hour(
        streak_service.utcnow(), goal.timezone
    ) >= 17
    if not status.logged and after_five and status.closes_at is not None:
        if goal.amount > 1:
            this = t("streaks.today.these")
        else:
            this = t("streaks.today.this")

        message += "\n" + t(
            "streaks.today.hurry",
            this=this,
            amount=goal.amount,
            unit=goal.unit,
            closes=f"<t:{int(status.closes_at.timestamp())}:R>",
        )
    return message


class _LogButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(
            label=t("streaks.log.button"),
            emoji=t("streaks.log.button_emoji"),
            style=discord.ButtonStyle.secondary,
            custom_id=LOG_CUSTOM_ID,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        goal = await _service(interaction).get_goal(interaction.user.id)
        await interaction.response.send_modal(
            _LogModal(
                reply_to=interaction.message,
                last_book=goal.last_book if goal else None,
            )
        )


class _TodayButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(
            label=t("streaks.today.button"),
            emoji=t("streaks.today.button_emoji"),
            style=discord.ButtonStyle.secondary,
            custom_id=TODAY_CUSTOM_ID,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        message = await _today_message(
            bot_of(interaction).streaks, interaction.user.id
        )
        await interaction.response.send_message(message, ephemeral=True)


class StreakLogView(ExpiringView):
    def __init__(
        self, *, timeout: float | None = STREAK_ACTION_LIFETIME_SECONDS
    ) -> None:
        super().__init__(timeout=timeout)
        self.add_item(_LogButton())
        self.add_item(_TodayButton())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await tracked_check(interaction)


class _EditButton(discord.ui.Button):
    def __init__(self) -> None:
        super().__init__(
            label=t("streaks.edit.button_on_view"),
            emoji=t("streaks.edit.button_on_view_emoji"),
            style=discord.ButtonStyle.secondary,
            custom_id=EDIT_CUSTOM_ID,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = StreakEditView(interaction.user.id)
        await interaction.response.send_message(
            embed=_edit_menu_embed(interaction.client),
            view=view,
            ephemeral=True,
        )
        view.message = await interaction.original_response()


class StreakEditButtonView(discord.ui.View):
    """Persistent edit button on a member's streak overview."""

    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(_EditButton())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await tracked_check(interaction)


class _ViewActions(ExpiringView):
    def __init__(
        self,
        *,
        rescue: bool,
        edit: bool,
        log: bool = False,
        rescue_kind: str = streak_service.RESCUE_NORMAL,
    ) -> None:
        super().__init__(timeout=STREAK_ACTION_LIFETIME_SECONDS)
        if rescue:
            self.add_item(_RescueButton(rescue_kind))
        if log:
            self.add_item(_LogButton())
        if edit:
            self.add_item(_EditButton())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await tracked_check(interaction)


async def _leaderboard_data(
    interaction: discord.Interaction, ongoing: bool
) -> tuple[list, list, discord.Embed]:
    rows = await _service(interaction).leaderboard(ongoing=ongoing)
    members = await resolve_members(
        interaction.guild, [streak.user_id for streak, _ in rows]
    )
    embed = _leaderboard_embed(
        interaction.client, rows, members, ongoing=ongoing
    )
    return rows, members, embed


class _LeaderboardView(ExpiringView):
    def __init__(
        self,
        author_id: int | None,
        ongoing: bool = True,
        *,
        timeout: float | None = STREAK_LEADERBOARD_LIFETIME_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.ongoing = ongoing
        self._refresh()

    def _refresh(self) -> None:
        self.ongoing_button.disabled = self.ongoing
        self.all_time_button.disabled = not self.ongoing

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed, row = await tracked_row(interaction)
        if not allowed:
            return False
        author_id = (
            self.author_id
            or getattr(row, "author_id", None)
            or message_author_id(interaction.message)
        )
        if author_id is None:
            return True
        return await ensure_author(interaction, author_id)

    async def _show(self, interaction: discord.Interaction, ongoing: bool) -> None:
        self.ongoing = ongoing
        self._refresh()
        await interaction.response.defer()
        _rows, _members, embed = await _leaderboard_data(interaction, ongoing)
        await interaction.edit_original_response(embed=embed, view=self)
        await update_interaction_state(interaction, {"ongoing": ongoing})

    @discord.ui.button(
        label=t("streaks.leaderboard.ongoing_button"),
        emoji=t("streaks.leaderboard.ongoing_emoji"),
        style=discord.ButtonStyle.secondary,
        custom_id=LEADERBOARD_ONGOING_CUSTOM_ID,
    )
    async def ongoing_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._show(interaction, True)

    @discord.ui.button(
        label=t("streaks.leaderboard.all_time_button"),
        emoji=t("streaks.leaderboard.all_time_emoji"),
        style=discord.ButtonStyle.secondary,
        custom_id=LEADERBOARD_ALL_TIME_CUSTOM_ID,
    )
    async def all_time_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._show(interaction, False)


class StreakLeaderboardFallbackView(discord.ui.View):
    """Persistent fallback for the streak leaderboard toggles."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed, row = await tracked_row(interaction)
        if not allowed:
            return False
        author_id = (
            getattr(row, "author_id", None)
            or message_author_id(interaction.message)
        )
        if author_id is None:
            return True
        return await ensure_author(interaction, author_id)

    async def _show(self, interaction: discord.Interaction, ongoing: bool) -> None:
        # Rebuilding the embed refetches uncached members, which can take
        # longer than the three seconds Discord allows for a first response.
        await interaction.response.defer()
        _rows, _members, embed = await _leaderboard_data(interaction, ongoing)
        author_id = (
            message_author_id(interaction.message) or interaction.user.id
        )
        view = _LeaderboardView(
            author_id,
            ongoing=ongoing,
            timeout=STREAK_LEADERBOARD_LIFETIME_SECONDS,
        )
        view.message = await interaction.edit_original_response(
            embed=embed, view=view
        )
        await update_interaction_state(interaction, {"ongoing": ongoing})

    @discord.ui.button(
        label=t("streaks.leaderboard.ongoing_button"),
        emoji=t("streaks.leaderboard.ongoing_emoji"),
        style=discord.ButtonStyle.secondary,
        custom_id=LEADERBOARD_ONGOING_CUSTOM_ID,
    )
    async def ongoing_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._show(interaction, True)

    @discord.ui.button(
        label=t("streaks.leaderboard.all_time_button"),
        emoji=t("streaks.leaderboard.all_time_emoji"),
        style=discord.ButtonStyle.secondary,
        custom_id=LEADERBOARD_ALL_TIME_CUSTOM_ID,
    )
    async def all_time_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._show(interaction, False)


@streaks_group.command(
    name="register", description=t("streaks.register.description")
)
@app_commands.describe(
    amount=t("streaks.register.param_amount"),
    unit=t("streaks.register.param_unit"),
    timezone=t("streaks.register.param_timezone"),
)
async def register(
    interaction: discord.Interaction, amount: int, unit: str, timezone: str
) -> None:
    if not await _channel_guard(interaction):
        return
    if await _service(interaction).get_goal(interaction.user.id) is not None:
        await interaction.response.send_message(
            t("streaks.errors.already_registered"), ephemeral=True
        )
        return
    if amount <= 0:
        await interaction.response.send_message(
            t("streaks.errors.amount_positive"), ephemeral=True
        )
        return
    zone = valid_timezone(timezone)
    if zone is None:
        await interaction.response.send_message(
            t("streaks.errors.invalid_timezone", timezone=timezone), ephemeral=True
        )
        return
    clean_unit = unit.strip()
    if not clean_unit:
        await interaction.response.send_message(
            t("streaks.errors.invalid_amount", raw=unit), ephemeral=True
        )
        return

    async def save_reminder(
        inner: discord.Interaction, reminder: str, custom_hour: int | None
    ) -> StreakGoal:
        return await _service(inner).save_goal(
            user_id=inner.user.id,
            amount=amount,
            unit=clean_unit,
            timezone=zone,
            reminder=reminder,
            custom_hour=custom_hour,
        )

    view = _ReminderChoiceView(
        interaction.user.id, save_reminder, _register_saved(interaction)
    )
    await interaction.response.send_message(
        embed=_register_step_embed(interaction.client, amount, clean_unit, zone),
        view=view,
        ephemeral=True,
    )
    view.message = await interaction.original_response()


register.autocomplete("timezone")(timezone_autocomplete)


@streaks_group.command(name="edit", description=t("streaks.edit.description"))
async def edit(interaction: discord.Interaction) -> None:
    if not await _channel_guard(interaction):
        return
    if await _service(interaction).get_goal(interaction.user.id) is None:
        await interaction.response.send_message(
            t("streaks.errors.not_registered"), ephemeral=True
        )
        return
    view = StreakEditView(interaction.user.id)
    await interaction.response.send_message(
        embed=_edit_menu_embed(interaction.client),
        view=view,
        ephemeral=True,
    )
    view.message = await interaction.original_response()


async def _book_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    goal = await _service(interaction).get_goal(interaction.user.id)
    last = goal.last_book if goal else None
    if not last or current.strip().lower() not in last.lower():
        return []
    return [app_commands.Choice(name=last, value=last)]


@streaks_group.command(name="log", description=t("streaks.log.description"))
@app_commands.describe(
    amount=t("streaks.log.param_amount"), book=t("streaks.log.param_book")
)
async def log(
    interaction: discord.Interaction,
    amount: str,
    book: app_commands.Range[str, 1, BOOK_MAX_LENGTH] | None = None,
) -> None:
    if not await _channel_guard(interaction):
        return
    await _perform_log(interaction, amount, book=book)


log.autocomplete("book")(_book_autocomplete)


@streaks_group.command(name="today", description=t("streaks.today.description"))
async def today(interaction: discord.Interaction) -> None:
    if not await _channel_guard(interaction):
        return
    message = await _today_message(_service(interaction), interaction.user.id)
    await interaction.response.send_message(message, ephemeral=True)


@streaks_group.command(name="view", description=t("streaks.view.description"))
@app_commands.describe(user=t("streaks.view.param_user"))
async def view(
    interaction: discord.Interaction, user: discord.User | None = None
) -> None:
    if not await _channel_guard(interaction):
        return
    target = user or interaction.user
    try:
        goal, streak, logs = await _service(interaction).view(target.id)
    except streak_service.StreakError:
        await interaction.response.send_message(
            t("streaks.errors.not_registered"), ephemeral=True
        )
        return
    is_self = target.id == interaction.user.id
    now = streak_service.utcnow()
    can_rescue = streak is not None and streak_service.is_rescuable(
        streak, goal.timezone, now
    )
    kind = (
        streak_service.rescue_kind_for_closed(streak.end_date, goal.timezone, now)
        if can_rescue
        else None
    )
    show_rescue = can_rescue and is_self
    actions = (
        _ViewActions(
            rescue=show_rescue,
            edit=is_self,
            log=is_self,
            rescue_kind=kind or streak_service.RESCUE_NORMAL,
        )
        if (show_rescue or is_self)
        else None
    )
    await interaction.response.send_message(
        embed=_view_embed(
            interaction.client,
            target,
            goal,
            streak,
            logs,
            rescuable=can_rescue,
            xp_frozen=await _service(interaction).is_xp_frozen(target.id),
        ),
        view=actions or discord.utils.MISSING,
    )
    if actions is not None:
        actions.message = await interaction.original_response()
        await track_view(
            interaction.client,
            actions.message,
            kind=STREAK_ACTION_VIEW_KIND,
            lifetime=STREAK_ACTION_LIFETIME_SECONDS,
        )


@streaks_group.command(
    name="leaderboard", description=t("streaks.leaderboard.description")
)
async def leaderboard(interaction: discord.Interaction) -> None:
    if not await _channel_guard(interaction):
        return
    # Resolving uncached members can outlast the three-second response window.
    await interaction.response.defer()
    rows = await _service(interaction).leaderboard(ongoing=True)
    if not rows:
        await interaction.followup.send(
            t("streaks.leaderboard.empty"), ephemeral=True
        )
        return
    members = await resolve_members(
        interaction.guild, [streak.user_id for streak, _ in rows]
    )
    view = _LeaderboardView(interaction.user.id)
    view.message = await interaction.edit_original_response(
        embed=_leaderboard_embed(
            interaction.client, rows, members, ongoing=True
        ),
        view=view,
    )
    await track_view(
        interaction.client,
        view.message,
        kind=STREAK_LEADERBOARD_VIEW_KIND,
        lifetime=STREAK_LEADERBOARD_LIFETIME_SECONDS,
        state={"ongoing": True},
        author_id=interaction.user.id,
    )


@channel_group.command(
    name="set", description=t("streaks.channel.set.description")
)
@app_commands.describe(channel=t("streaks.channel.set.param_channel"))
async def set_channel(
    interaction: discord.Interaction, channel: discord.TextChannel
) -> None:
    if not await require_admin(interaction):
        return
    await _service(interaction).set_channel(channel.id)
    await interaction.response.send_message(
        t("streaks.channel.set.success", channel=channel.mention), ephemeral=True
    )


@admin_group.command(
    name="dryrun", description=t("streaks.admin.dryrun.description")
)
@app_commands.describe(state=t("streaks.admin.dryrun.param_state"))
async def dryrun(
    interaction: discord.Interaction, state: Literal["on", "off"]
) -> None:
    if not await require_admin(interaction):
        return
    await _service(interaction).set_dry_run(state == "on")
    await interaction.response.send_message(
        t(f"streaks.admin.dryrun.{state}")
    )


@admin_group.command(
    name="log", description=t("streaks.admin.log.description")
)
@app_commands.describe(
    user=t("streaks.admin.log.param_user"),
    amount=t("streaks.admin.log.param_amount"),
    date=t("streaks.admin.log.param_date"),
)
async def admin_log(
    interaction: discord.Interaction,
    user: discord.Member,
    amount: str,
    date: str | None = None,
) -> None:
    if not await require_admin(interaction):
        return
    when: _date | None = None
    if date is not None:
        try:
            when = _date.fromisoformat(date)
        except ValueError:
            await interaction.response.send_message(
                t("streaks.errors.invalid_date", raw=date), ephemeral=True
            )
            return
    try:
        result = await _service(interaction).admin_log(
            user_id=user.id, amount_raw=amount, log_date=when
        )
    except streak_service.StreakError as exc:
        await interaction.response.send_message(
            t(exc.key, **exc.variables), ephemeral=True
        )
        return
    message = t(
        "streaks.admin.log.success_reopened"
        if result.reopened
        else "streaks.admin.log.success",
        amount=result.log.amount,
        user=user.mention,
        date=result.log.log_date.isoformat(),
    )
    level_progress = _level_progress_text(result.progress)
    if level_progress and result.progress.xp_awarded > 0:
        message += t(
            "streaks.admin.log.xp_reward",
            user=user.mention,
            xp=result.progress.xp_awarded,
            level_progress=level_progress,
        )
    await interaction.response.send_message(message)
    coupons = await _generate_coupons(
        interaction, user, result.goal, result.progress
    )
    await _handle_progress(
        interaction,
        result.progress,
        user,
        coupon_urls=[c.url for c in coupons],
        coupon_colors=[getattr(c, "color", None) for c in coupons],
        coupons_embedded=0,
    )
