"""在调用方的业务日事务中登记一次打卡，不做先读再写。"""
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Commission
from .timeutil import shanghai_now_naive

Outcome = Literal['checked', 'already', 'missing', 'paused']


async def register_checkin(
    session: AsyncSession,
    user_id: int,
    game_id: int,
    count: int,
    *,
    only_unchecked: bool = False,
    skip_paused: bool = False,
) -> Outcome:
    """登记一次打卡。

    only_unchecked=True 跳过今日已打卡项；skip_paused=True 跳过已暂停项
    （仅管理端批量打卡使用，避免旧页面在暂停后仍补打卡）。
    """
    if count <= 0:
        raise ValueError('打卡次数必须大于零')
    key = (Commission.user_id == user_id, Commission.game_id == game_id)
    stmt = update(Commission).where(*key)
    if only_unchecked:
        stmt = stmt.where(Commission.checked_in.is_(False))
    if skip_paused:
        # 迁移后的旧列可能为 NULL，NULL 视为未暂停
        stmt = stmt.where(Commission.paused.is_not(True))
    result = await session.execute(stmt.values(
        completed_count=Commission.completed_count + count,
        checked_in=True, last_checked_in_at=shanghai_now_naive(),
    ))
    if result.rowcount == 1:
        return 'checked'

    # 未命中：区分“记录不存在”与“被跳过”，避免把跳过当成缺失。
    if skip_paused:
        row = (
            await session.execute(
                select(Commission.checked_in, Commission.paused).where(*key)
            )
        ).one_or_none()
        if row is None:
            return 'missing'
        if row.paused:
            return 'paused'
        if only_unchecked and row.checked_in:
            return 'already'
        return 'missing'
    if only_unchecked and await session.scalar(select(Commission.id).where(*key)) is not None:
        return 'already'
    return 'missing'
