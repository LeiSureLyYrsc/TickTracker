"""在调用方的业务日事务中登记一次打卡，不做先读再写。"""
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Commission
from .timeutil import shanghai_now_naive


async def register_checkin(
    session: AsyncSession, user_id: int, game_id: int, count: int, *, only_unchecked: bool = False,
) -> Literal['checked', 'already', 'missing']:
    if count <= 0:
        raise ValueError('打卡次数必须大于零')
    key = (Commission.user_id == user_id, Commission.game_id == game_id)
    stmt = update(Commission).where(*key)
    if only_unchecked:
        stmt = stmt.where(Commission.checked_in.is_(False))
    result = await session.execute(stmt.values(
        completed_count=Commission.completed_count + count,
        checked_in=True, last_checked_in_at=shanghai_now_naive(),
    ))
    if result.rowcount == 1:
        return 'checked'
    if only_unchecked and await session.scalar(select(Commission.id).where(*key)) is not None:
        return 'already'
    return 'missing'
