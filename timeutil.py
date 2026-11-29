"""业务日工具。

业务日按 Asia/Shanghai 划分。有效小时只对当前业务日结束点生效，变更请求
写入 desired_hour，等现行业务日结束后才升为 effective_hour。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

SHANGHAI = ZoneInfo("Asia/Shanghai")
_reset_hour: int | None = None


def _clamp_hour(hour: int) -> int:
    return max(0, min(23, int(hour)))


def _as_shanghai(now: datetime | None = None) -> datetime:
    now = now or datetime.now(SHANGHAI)
    if now.tzinfo is None:
        # Existing code/tests commonly pass naive local wall time. Treat it as Shanghai.
        return now.replace(tzinfo=SHANGHAI)
    return now.astimezone(SHANGHAI)


def shanghai_now_naive() -> datetime:
    """返回上海本地墙钟 naive datetime，兼容现有 DateTime (timezone=False) 列。"""
    return datetime.now(SHANGHAI).replace(tzinfo=None)


def set_reset_hour(hour: int) -> int:
    """设置当前有效小时缓存（不更新持久化 desired hour）。"""
    global _reset_hour
    _reset_hour = _clamp_hour(hour)
    return _reset_hour


def get_reset_hour() -> int:
    """返回生效小时；尚未初始化时回退到插件配置。"""
    if _reset_hour is not None:
        return _reset_hour
    from nonebot import get_plugin_config

    from .config import Config

    return _clamp_hour(get_plugin_config(Config).commision_tracker_reset_hour)


def business_date_str(reset_hour: int, now: datetime | None = None) -> str:
    """返回指定上海时间所属的基础业务日（尚未包含持久化防回退保护）。"""
    local_now = _as_shanghai(now)
    day = local_now - timedelta(days=1) if local_now.hour < _clamp_hour(reset_hour) else local_now
    return day.strftime("%Y-%m-%d")


def current_business_date_str(now: datetime | None = None) -> str:
    """兼容同步调用的业务日计算；状态敏感读写应调用 await ensure_business_day。"""
    return business_date_str(get_reset_hour(), now)


def _day_end(day: str, hour: int) -> datetime:
    date = datetime.strptime(day, "%Y-%m-%d").date()
    date += timedelta(days=1)
    return datetime(date.year, date.month, date.day, _clamp_hour(hour), tzinfo=SHANGHAI)


def _day_start_naive(day: str, hour: int) -> datetime:
    """Naive wall-time boundary for legacy timezone=False timestamp columns."""
    date = datetime.strptime(day, "%Y-%m-%d").date()
    return datetime(date.year, date.month, date.day, _clamp_hour(hour))


async def _load_or_create_state(session: AsyncSession, now: datetime):
    """加载或原子初始化业务日状态。调用者应处在事务中。"""
    from .models import BusinessDayState, SystemSettings

    state = (
        await session.execute(
            select(BusinessDayState).where(BusinessDayState.id == 1)
        )
    ).scalar_one_or_none()
    if state:
        return state

    settings = (
        await session.execute(select(SystemSettings).where(SystemSettings.id == 1))
    ).scalar_one_or_none()
    configured = _clamp_hour(settings.reset_hour if settings and settings.reset_hour is not None else get_reset_hour())
    day = business_date_str(configured, now)
    # SQLite singleton insert with conflict-ignore, so concurrent first requests do
    # not require rolling back any unrelated work in the caller's transaction.
    inserted = await session.execute(
        sqlite_insert(BusinessDayState)
        .values(
            id=1,
            active_day=day,
            effective_hour=configured,
            desired_hour=configured,
        )
        .on_conflict_do_nothing(index_elements=[BusinessDayState.id])
    )
    if inserted.rowcount == 1:
        # Legacy rows have no day marker other than last_checked_in_at. Preserve
        # checks timestamped in this business day, but clear stale or undated flags.
        # Cumulative completed_count and notes are intentionally untouched.
        from .models import Commission

        start = _day_start_naive(day, configured)
        await session.execute(
            update(Commission)
            .where(
                Commission.checked_in.is_(True),
                or_(
                    Commission.last_checked_in_at.is_(None),
                    Commission.last_checked_in_at < start,
                ),
            )
            .values(checked_in=False)
        )
    return (
        await session.execute(
            select(BusinessDayState).where(BusinessDayState.id == 1)
        )
    ).scalar_one()


async def ensure_business_day(
    session: AsyncSession,
    now: datetime | None = None,
    *,
    for_write: bool = False,
) -> str:
    """确保今天的结转已完成并返回持久化业务日字符串。

    事务内操作：不同调用者可重复执行；条件更新保证只有一个调用者推动状态。
    即便定时任务漏触发，下次读/写也会补结转。不会清除 completed_count，只重置
    checked_in，并删除非新业务日的备注。
    """
    from .models import BusinessDayState, Commission, DailyNote

    if for_write:
        # UPDATE obtains SQLite's writer reservation before reading state or sampling
        # the clock. It is intentionally a no-op on the singleton; when the row is
        # absent, the statement still starts the write transaction before lazy insert.
        # Do not keep this session open across network/rendering I/O.
        await session.execute(
            update(BusinessDayState)
            .where(BusinessDayState.id == 1)
            .values(id=BusinessDayState.id)
        )
        local_now = _as_shanghai(now) if now is not None else _as_shanghai()
        await _load_or_create_state(session, local_now)
    else:
        local_now = _as_shanghai(now)

    for _ in range(4):
        state = await _load_or_create_state(session, local_now)
        active_day = state.active_day
        effective_hour = _clamp_hour(state.effective_hour)
        desired_hour = _clamp_hour(state.desired_hour)

        # Current day completes at its *original* boundary. At/after the boundary,
        # advance one day at a time, adopting desired hour for the newly-open day.
        if local_now < _day_end(active_day, effective_hour):
            return active_day

        next_day = (datetime.strptime(active_day, "%Y-%m-%d").date() + timedelta(days=1)).isoformat()
        next_effective = desired_hour
        # A delayed job may have missed several boundaries. Simulate the calendar
        # forward; every opened day uses the last persisted desired hour.
        while local_now >= _day_end(next_day, next_effective):
            next_day = (
                datetime.strptime(next_day, "%Y-%m-%d").date() + timedelta(days=1)
            ).isoformat()

        result = await session.execute(
            update(BusinessDayState)
            .where(
                BusinessDayState.id == 1,
                BusinessDayState.active_day == active_day,
                BusinessDayState.effective_hour == effective_hour,
                BusinessDayState.desired_hour == desired_hour,
            )
            .values(active_day=next_day, effective_hour=next_effective)
        )
        if result.rowcount != 1:
            # Another session advanced first; refresh stale identity-map values.
            await session.refresh(state)
            continue

        # The reset and state transition commit together with caller's transaction.
        await session.execute(update(Commission).values(checked_in=False))
        await session.execute(delete(DailyNote).where(DailyNote.note_date != next_day))
        return next_day

    # Under sustained concurrency, a fresh read ensures return value is never behind.
    session.expire_all()
    state = await _load_or_create_state(session, local_now)
    return state.active_day


async def save_reset_hour(
    session: AsyncSession, hour: int, now: datetime | None = None
) -> int:
    """在调用方事务内保存目标小时，返回当前有效小时（尚不安排任务）。

    先结转已到期业务日，再记 desired hour，避免重设已在进行中的一天的结束点。
    必须由调用方提交事务后再调用 scheduler.apply_reset_hour_after_commit。
    """
    from .models import BusinessDayState, SystemSettings

    desired = _clamp_hour(hour)
    await ensure_business_day(session, now, for_write=True)
    state = None
    for _ in range(4):
        result = await session.execute(
            select(BusinessDayState).where(BusinessDayState.id == 1)
        )
        state = result.scalar_one()
        changed = await session.execute(
            update(BusinessDayState)
            .where(
                BusinessDayState.id == 1,
                BusinessDayState.active_day == state.active_day,
                BusinessDayState.effective_hour == state.effective_hour,
                BusinessDayState.desired_hour == state.desired_hour,
            )
            .values(desired_hour=desired)
        )
        if changed.rowcount == 1:
            break
        await session.refresh(state)
    else:
        raise RuntimeError("业务日设置并发更新失败，请重试")

    settings_result = await session.execute(select(SystemSettings).where(SystemSettings.id == 1))
    settings = settings_result.scalar_one_or_none()
    if not settings:
        settings = SystemSettings(id=1)
        session.add(settings)
        await session.flush()
    settings.reset_hour = desired  # Existing API field represents desired configuration.
    return _clamp_hour(state.effective_hour)


async def init_reset_hour(default: int) -> int:
    """初始化/迁移时区状态；返回当前有效小时供现有调用端兼容。"""
    from .database import get_session
    from .models import BusinessDayState, SystemSettings

    fallback = _clamp_hour(default)
    async with get_session() as session:
        settings = (
            await session.execute(select(SystemSettings).where(SystemSettings.id == 1))
        ).scalar_one_or_none()
        if not settings:
            settings = SystemSettings(id=1, reset_hour=fallback)
            session.add(settings)
            await session.flush()
        elif settings.reset_hour is None:
            settings.reset_hour = fallback
            await session.flush()

        configured = _clamp_hour(settings.reset_hour)
        # The same atomic first-state path is used here and by request-time guards,
        # including the legacy stale-check migration.
        await _load_or_create_state(session, _as_shanghai())
        # Do not recalculate active_day using a possibly changed configured hour:
        # once persisted, its original boundary completes the day.
        await ensure_business_day(session)
        state = (
            await session.execute(
                select(BusinessDayState).where(BusinessDayState.id == 1)
            )
        ).scalar_one()
        effective = _clamp_hour(state.effective_hour)
        set_reset_hour(effective)
        return effective
