"""每日进度重置调度器 + 定时提醒"""

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from nonebot.log import logger
from sqlalchemy import select, update

from .database import get_session
from .models import BusinessDayState, ReminderSetting, User
from .timeutil import SHANGHAI, ensure_business_day, shanghai_now_naive, set_reset_hour
from .webui.reminder import build_reminder_message
from .webui.render import maybe_render

_scheduler: AsyncIOScheduler | None = None
_scheduled_reset_hour: int | None = None


async def _reset_checkin_status() -> None:
    """执行幂等业务日结转。"""
    logger.info("[代肝追踪] 执行每日打卡状态重置...")
    async with get_session() as session:
        await ensure_business_day(session)
        state = (
            await session.execute(select(BusinessDayState).where(BusinessDayState.id == 1))
        ).scalar_one()
        effective_hour = state.effective_hour
    apply_reset_hour_after_commit(effective_hour)
    logger.info("[代肝追踪] 打卡状态与当日备注已重置")


async def _check_business_day() -> None:
    """分钟级补偿，保证 cron 漏触发/重启后仍会结转。"""
    async with get_session() as session:
        await ensure_business_day(session)
        state = (
            await session.execute(select(BusinessDayState).where(BusinessDayState.id == 1))
        ).scalar_one()
        effective_hour = state.effective_hour
    apply_reset_hour_after_commit(effective_hour)


async def _send_reminders() -> None:
    """按每个用户的推送时间发送每日代肝提醒"""
    now = shanghai_now_naive()
    hhmm = now.strftime("%H:%M")

    try:
        import nonebot

        bot = nonebot.get_bot()
    except Exception:
        return

    # 先收集目标用户
    targets: list[tuple] = []
    async with get_session() as session:
        today = await ensure_business_day(session, now)
        rows = (
            await session.execute(
                select(ReminderSetting, User)
                .join(User, ReminderSetting.user_id == User.id)
                .where(
                    ReminderSetting.enabled == True,
                    ReminderSetting.push_time == hhmm,
                )
            )
        ).all()
        for rs, user in rows:
            if not user.qq_id or rs.last_sent_date == today:
                continue
            targets.append((rs.id, user.id, user.qq_id))
        state = (
            await session.execute(select(BusinessDayState).where(BusinessDayState.id == 1))
        ).scalar_one()
        effective_hour = state.effective_hour

    apply_reset_hour_after_commit(effective_hour)

    if not targets:
        return

    # 逐个渲染并发送
    for rs_id, user_id, qq_id in targets:
        try:
            async with get_session() as session:
                user = (
                    await session.execute(select(User).where(User.id == user_id))
                ).scalar_one()
                today = await ensure_business_day(session)
                message = await build_reminder_message(session, user)
                # ensure/build may have rolled over and taken SQLite's writer lock.
                # End that transaction before rendering or sending anything.
                await session.commit()
                payload = await maybe_render(message, "reminder", session)
            await bot.send_private_msg(user_id=qq_id, message=payload or message)
            async with get_session() as session:
                await session.execute(
                    update(ReminderSetting)
                    .where(ReminderSetting.id == rs_id)
                    .values(last_sent_date=today)
                )
        except Exception as e:
            logger.warning(f"[代肝追踪] 提醒推送失败 user_id={user_id}: {e}")


def start_scheduler(reset_hour: int = 4) -> None:
    """启动调度器"""
    global _scheduler, _scheduled_reset_hour

    _scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
    _scheduled_reset_hour = max(0, min(23, int(reset_hour)))
    _scheduler.add_job(
        _reset_checkin_status,
        trigger=CronTrigger(hour=reset_hour, minute=0, second=0, timezone=SHANGHAI),
        id="daily_reset",
        replace_existing=True,
    )
    _scheduler.add_job(
        _check_business_day,
        trigger=CronTrigger(minute="*", timezone=SHANGHAI),
        id="business_day_check",
        replace_existing=True,
    )
    _scheduler.add_job(
        _send_reminders,
        trigger=CronTrigger(minute="*", timezone=SHANGHAI),
        id="reminder_check",
        replace_existing=True,
    )
    _scheduler.start()
    logger.info(
        f"[代肝追踪] 调度器已启动，每日 {reset_hour:02d}:00 重置打卡状态，每分钟检查定时提醒"
    )


def stop_scheduler() -> None:
    """停止调度器"""
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("[代肝追踪] 调度器已停止")


def reschedule_reset(reset_hour: int) -> None:
    """运行时修改每日重置时间（无需重启）。"""
    global _scheduler, _scheduled_reset_hour
    reset_hour = max(0, min(23, int(reset_hour)))
    set_reset_hour(reset_hour)
    if _scheduled_reset_hour == reset_hour:
        return
    if _scheduler and _scheduler.get_job("daily_reset"):
        _scheduler.reschedule_job(
            "daily_reset",
            trigger=CronTrigger(hour=reset_hour, minute=0, second=0, timezone=SHANGHAI),
        )
        _scheduled_reset_hour = reset_hour
        logger.info(f"[代肝追踪] 每日重置时间已更新为 {reset_hour:02d}:00")


def apply_reset_hour_after_commit(reset_hour: int) -> None:
    """保存/结转事务提交后调用，更新有效小时缓存和 cron。"""
    reschedule_reset(reset_hour)
