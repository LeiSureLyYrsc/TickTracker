"""数据库引擎与会话工厂"""
import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .models import Base

_engine = None
_async_session_factory = None

# 针对已存在表的增量迁移：表名 -> [(列名, 列定义)]
COLUMN_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "users": [
        ("role", "VARCHAR(16) DEFAULT 'user'"),
        ("password_hash", "VARCHAR(256)"),
        ("email", "VARCHAR(128)"),
        ("email_verified", "BOOLEAN DEFAULT 0"),
        ("avatar_path", "VARCHAR(128)"),
        ("login_disabled", "BOOLEAN DEFAULT 0"),
        ("persistent_note", "TEXT"),
    ],
    "commissions": [
        # 旧库补列：与模型一致，NOT NULL DEFAULT 0 表示未置顶 / 未暂停
        ("pinned", "BOOLEAN NOT NULL DEFAULT 0"),
        ("paused", "BOOLEAN NOT NULL DEFAULT 0"),
        ("persistent_note", "TEXT"),
    ],
    "auth_settings": [
        ("admin_name", "VARCHAR(64) DEFAULT 'admin'"),
        ("admin_avatar_path", "VARCHAR(128)"),
        ("admin_email", "VARCHAR(128)"),
        ("admin_email_verified", "BOOLEAN DEFAULT 0"),
    ],
    "system_settings": [
        ("allow_avatar_upload", "BOOLEAN DEFAULT 0"),
        ("smtp_host", "VARCHAR(128)"),
        ("smtp_port", "INTEGER DEFAULT 587"),
        ("smtp_user", "VARCHAR(128)"),
        ("smtp_password", "VARCHAR(256)"),
        ("smtp_from", "VARCHAR(128)"),
        ("smtp_security", "VARCHAR(16) DEFAULT 'starttls'"),
        ("allow_email_binding", "BOOLEAN DEFAULT 0"),
        ("allow_forgot_password", "BOOLEAN DEFAULT 0"),
        ("passkey_enabled", "BOOLEAN DEFAULT 0"),
        ("passkey_rp_ids", "TEXT DEFAULT '[]'"),
        ("passkey_allow_http", "BOOLEAN DEFAULT 0"),
        ("reminder_template", "TEXT"),
        ("render_enabled_help", "BOOLEAN DEFAULT 0"),
        ("render_enabled_list", "BOOLEAN DEFAULT 0"),
        ("render_enabled_progress", "BOOLEAN DEFAULT 0"),
        ("render_enabled_reminder", "BOOLEAN DEFAULT 0"),
        ("render_template", "VARCHAR(16) DEFAULT 'shadcn'"),
        ("render_font", "VARCHAR(128) DEFAULT ''"),
        ("render_font_dir", "VARCHAR(256) DEFAULT './data/fonts'"),
        ("pinned_user_ids", "TEXT DEFAULT '[]'"),
        # 业务日分界/每日重置小时（旧库补列后为 NULL，启动时用配置值回填）
        ("reset_hour", "INTEGER"),
    ],
}


def _migrate_columns(conn) -> None:
    """为已存在的表补充新增列（SQLite 轻量迁移）"""
    for table, cols in COLUMN_MIGRATIONS.items():
        exists = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if not exists:
            continue
        existing = {
            row[1]
            for row in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
        }
        for name, ddl in cols:
            if name not in existing:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


async def _ensure_admin_user(session) -> None:
    """把遗留 AuthSettings 中的管理员迁移为 role='admin' 的 User 行（统一用户系统）"""
    from .models import AuthSettings, OidcBinding, PasskeyCredential, User

    legacy = (
        await session.execute(select(AuthSettings).where(AuthSettings.id == 1))
    ).scalar_one_or_none()

    result = await session.execute(select(User).where(User.role == "admin"))
    admin = result.scalars().first()

    if not admin:
        admin = User(
            name=(legacy.admin_name if legacy else None) or "admin",
            role="admin",
            password_hash=legacy.admin_password_hash if legacy else None,
            avatar_path=legacy.admin_avatar_path if legacy else None,
            email=legacy.admin_email if legacy else None,
            email_verified=bool(legacy and legacy.admin_email_verified),
        )
        session.add(admin)
        await session.flush()
    elif legacy:
        changed = False
        if not admin.password_hash and legacy.admin_password_hash:
            admin.password_hash = legacy.admin_password_hash
            changed = True
        if not admin.avatar_path and legacy.admin_avatar_path:
            admin.avatar_path = legacy.admin_avatar_path
            changed = True
        if not admin.email and legacy.admin_email:
            admin.email = legacy.admin_email
            admin.email_verified = bool(legacy.admin_email_verified)
            changed = True
        if changed:
            await session.flush()

    # 迁移遗留管理员 Passkey / OIDC 绑定到 Admin 用户
    await session.execute(
        update(PasskeyCredential)
        .where(
            PasskeyCredential.is_admin == True,
            PasskeyCredential.user_id.is_(None),
        )
        .values(user_id=admin.id, is_admin=False)
    )
    await session.execute(
        update(OidcBinding)
        .where(
            OidcBinding.is_admin == True,
            OidcBinding.user_id.is_(None),
        )
        .values(user_id=admin.id, is_admin=False)
    )
    await session.flush()


async def _enable_sqlite_foreign_keys_async(connection) -> None:
    """Set and verify FK enforcement on a raw aiosqlite connection."""
    async with connection.execute("PRAGMA foreign_keys=ON"):
        pass
    async with connection.execute("PRAGMA foreign_keys") as cursor:
        enabled = await cursor.fetchone()
    if enabled is None or enabled[0] != 1:
        raise RuntimeError("SQLite failed to enable foreign-key enforcement")


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    """Enable FK enforcement before SQLite starts a transaction on this connection."""
    # SQLite ignores PRAGMA foreign_keys changes inside an active transaction. The
    # SQLAlchemy ``connect`` event runs as the aiosqlite DBAPI connection is created,
    # so execute it here rather than from an ``engine.begin()`` startup block.
    # aiosqlite's adapted synchronous cursor returns awaitables for result access,
    # so use SQLAlchemy's run_async bridge rather than calling fetchone directly.
    dbapi_connection.run_async(_enable_sqlite_foreign_keys_async)


def _find_orphaned_user_references(conn) -> tuple[list[str], int]:
    """Return diagnostics for persisted user_id values that have no users row.

    Query the mapped ownership columns directly instead of relying only on
    ``PRAGMA foreign_key_check``: older databases may have these columns but no
    actual FK constraint, and those rows could otherwise be adopted by a reused
    user ID.
    """
    user_table = Base.metadata.tables["users"]
    existing_tables = {
        row[0]
        for row in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    diagnostics: list[str] = []
    highest_orphaned_id = 0

    for table in Base.metadata.tables.values():
        if table.name not in existing_tables:
            continue

        # An older/incomplete schema may not yet have this mapped column.
        quoted_name = table.name.replace('"', '""')
        existing_columns = {
            row[1]
            for row in conn.exec_driver_sql(
                f'PRAGMA table_info("{quoted_name}")'
            ).fetchall()
        }
        for foreign_key in table.foreign_keys:
            if foreign_key.target_fullname != "users.id":
                continue
            owner_column = foreign_key.parent
            if owner_column.name not in existing_columns:
                continue

            orphan_join = table.outerjoin(
                user_table, owner_column == user_table.c.id
            )
            orphan_filter = owner_column.is_not(None) & user_table.c.id.is_(None)
            count, highest_id = conn.execute(
                select(func.count(), func.max(owner_column))
                .select_from(orphan_join)
                .where(orphan_filter)
            ).one()
            if not count:
                continue
            highest_orphaned_id = max(highest_orphaned_id, highest_id)

            sample_ids = conn.execute(
                select(owner_column)
                .select_from(orphan_join)
                .where(orphan_filter)
                .distinct()
                .limit(5)
            ).scalars().all()
            diagnostics.append(
                f"{table.name}.{owner_column.name}: {count} row(s), "
                f"orphan user_id sample={list(sample_ids)}"
            )

    return diagnostics, highest_orphaned_id


def _ensure_user_id_sequence(conn) -> None:
    """Create/seed a durable high-water mark for user IDs.

    A side table avoids rebuilding an existing ``users`` table just to add
    SQLite's AUTOINCREMENT keyword. Once initialized, user IDs allocated by the
    ORM remain consumed even after their user rows are deleted. On an old DB,
    only the largest still-present user ID can be recovered; deleted IDs from
    before this mechanism existed are unknowable unless separately recorded.
    """
    conn.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS user_id_sequence ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "last_id INTEGER NOT NULL CHECK (last_id >= 0))"
    )
    conn.exec_driver_sql(
        "INSERT OR IGNORE INTO user_id_sequence (id, last_id) "
        "VALUES (1, (SELECT COALESCE(MAX(id), 0) FROM users))"
    )
    # Respect explicitly inserted IDs and old schema data without ever moving
    # the persistent high-water mark backwards.
    conn.exec_driver_sql(
        "UPDATE user_id_sequence "
        "SET last_id = MAX(last_id, (SELECT COALESCE(MAX(id), 0) FROM users)) "
        "WHERE id = 1"
    )


def _reserve_user_id(_mapper, connection, user) -> None:
    """Assign and persist a never-reused ID for a newly inserted ORM user."""
    if user.id is None:
        result = connection.exec_driver_sql(
            "UPDATE user_id_sequence SET last_id = last_id + 1 "
            "WHERE id = 1 AND last_id < 9223372036854775807"
        )
        if result.rowcount != 1:
            raise RuntimeError(
                "User ID sequence is missing or exhausted; restart database "
                "initialization or inspect user_id_sequence"
            )
        user.id = connection.exec_driver_sql(
            "SELECT last_id FROM user_id_sequence WHERE id = 1"
        ).scalar_one()
        return

    # Permit explicit IDs only above the high-water mark. Re-accepting any
    # lower ID could revive ownership/old JWT subjects, even if the user row
    # itself has since been deleted.
    result = connection.exec_driver_sql(
        "UPDATE user_id_sequence SET last_id = ? "
        "WHERE id = 1 AND last_id < ?",
        (user.id, user.id),
    )
    if result.rowcount != 1:
        raise RuntimeError(
            f"User ID {user.id} is already reserved or the user ID sequence is "
            "missing; initialize the database and allocate a new ID"
        )


def get_engine():
    return _engine


def get_session_factory():
    return _async_session_factory


async def init_db(db_path: str) -> None:
    """初始化数据库引擎，创建所有表"""
    global _engine, _async_session_factory

    # 确保数据目录存在
    db_dir = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(db_dir, exist_ok=True)

    db_url = f"sqlite+aiosqlite:///{db_path}"
    _engine = create_async_engine(db_url, echo=False)
    event.listen(_engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    _async_session_factory = async_sessionmaker(
        _engine, class_=AsyncSession, expire_on_commit=False
    )

    try:
        # 创建所有表、轻量迁移后，在任何新用户（包括管理员）创建前检查
        # 旧数据。不能自动删除 orphan：阻止启动，避免新账号复用 user_id 后
        # 继承旧账号数据，并让运维明确备份、审查和处理遗留记录。
        async with _engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_migrate_columns)
            await conn.run_sync(_ensure_user_id_sequence)
            orphaned_references, highest_orphaned_id = await conn.run_sync(
                _find_orphaned_user_references
            )
            if highest_orphaned_id:
                # Orphan IDs are evidence of prior user-owned history. Persist
                # the high-water mark even though startup fails, so after an
                # operator archives/reconciles that history we still do not
                # issue one of those former IDs again.
                await conn.exec_driver_sql(
                    "UPDATE user_id_sequence "
                    "SET last_id = MAX(last_id, ?) WHERE id = 1",
                    (highest_orphaned_id,),
                )
            # The transaction commits before raising below so any reserved IDs
            # from orphaned history survive the fail-closed startup.
        if orphaned_references:
            raise RuntimeError(
                "SQLite contains orphaned user references; database startup "
                "was stopped to prevent a new account from inheriting them. "
                "No historical rows were deleted. Operational steps: stop the "
                "service; back up the database; inspect the listed tables and "
                "sample IDs; explicitly archive/reconcile the affected rows "
                "without discarding required history; then retry startup. "
                "Details: "
                + "; ".join(orphaned_references)
            )
    except Exception:
        # Startup can be retried in-process after an operator repairs the database.
        await _engine.dispose()
        _engine = None
        _async_session_factory = None
        raise

    from .models import User

    # Register once per process. The connection-local counter update and user
    # insert share one transaction, so committed IDs cannot be reused on delete.
    if not event.contains(User, "before_insert", _reserve_user_id):
        event.listen(User, "before_insert", _reserve_user_id)

    # 统一用户系统：确保存在 role='admin' 的管理员账号（从遗留 AuthSettings 迁移）
    from .webui.auth import hash_password
    import random
    import string
    from nonebot.log import logger

    async with get_session_factory()() as session:
        await _ensure_admin_user(session)
        await session.commit()
        admin = (
            await session.execute(select(User).where(User.role == "admin"))
        ).scalars().first()
        if admin and not admin.password_hash:
            # 首次运行生成 8 位随机密码
            initial_password = "".join(random.choices(string.ascii_letters + string.digits, k=8))
            admin.password_hash = hash_password(initial_password)
            await session.commit()

            # 使用高亮打印到控制台
            logger.opt(colors=True).info(
                f"<y>============== 代肝追踪 WebUI ==============</y>\n"
                f"<y>检测到初次启动，已生成初始管理员密码：</y><b><r>{initial_password}</r></b>\n"
                f"<y>请使用此密码登录 WebUI。登录后建议尽快修改密码。</y>\n"
                f"<y>============================================</y>"
            )


async def close_db() -> None:
    """关闭数据库连接"""
    global _engine, _async_session_factory
    if _engine:
        await _engine.dispose()
        _engine = None
    _async_session_factory = None


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """获取异步数据库会话（上下文管理器）"""
    if _async_session_factory is None:
        raise RuntimeError("数据库尚未初始化，请先调用 init_db()")
    async with _async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception as e:
            from nonebot.exception import FinishedException
            if isinstance(e, FinishedException):
                await session.commit()
            else:
                await session.rollback()
            raise
