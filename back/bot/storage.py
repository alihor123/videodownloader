from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

from aiogram.types import User
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, and_, delete, func, inspect, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


EKATERINBURG = timezone(timedelta(hours=5))


def activity_windows() -> tuple[datetime, datetime]:
    local_now = datetime.now(EKATERINBURG)
    today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return today.astimezone(timezone.utc), (local_now - timedelta(days=7)).astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class Role(Base):
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)


class BotUser(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False, default=2)
    username: Mapped[str | None] = mapped_column(String(255))
    first_name: Mapped[str] = mapped_column(String(255), nullable=False)
    last_name: Mapped[str | None] = mapped_column(String(255))
    language_code: Mapped[str | None] = mapped_column(String(32))
    is_bot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatSettings(Base):
    __tablename__ = "chat_settings"

    chat_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    auto_download: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    delete_source: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    show_sender: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    show_title: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    show_source: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")


class BotGroup(Base):
    __tablename__ = "bot_groups"

    chat_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    hide_caption: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class BotBan(Base):
    __tablename__ = "bot_bans"

    # Telegram использует положительные ID для людей и отрицательные для групп.
    target_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)


class DownloadRequest(Base):
    __tablename__ = "download_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    group_id: Mapped[int | None] = mapped_column(ForeignKey("bot_groups.chat_id"))
    platform: Mapped[str] = mapped_column(String(64), nullable=False)
    height: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str | None] = mapped_column(String(32))
    label: Mapped[str | None] = mapped_column(String(255))
    fast: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="started")
    task_id: Mapped[str | None] = mapped_column(String(128))
    mode: Mapped[str | None] = mapped_column(String(32))
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def create_bot_schema(connection: Connection) -> None:
    Base.metadata.create_all(connection)
    columns = inspect(connection).get_columns("download_requests")
    if not any(column["name"] == "group_id" for column in columns):
        # У старых скачиваний нет привязки к группе.
        connection.exec_driver_sql("ALTER TABLE download_requests ADD COLUMN group_id INTEGER REFERENCES bot_groups(chat_id)")
    settings_columns = {column["name"] for column in inspect(connection).get_columns("chat_settings")}
    for name in ("delete_source", "show_sender", "show_title", "show_source"):
        if name not in settings_columns:
            connection.exec_driver_sql(f"ALTER TABLE chat_settings ADD COLUMN {name} BOOLEAN NOT NULL DEFAULT 1")


class Storage:
    def __init__(self, path: Path, owner_id: int):
        self.path = Path(path)
        self.owner_id = owner_id
        self._engine = None
        self._sessions: async_sessionmaker[AsyncSession] | None = None

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._engine = create_async_engine(f"sqlite+aiosqlite:///{self.path}")
        self._sessions = async_sessionmaker(self._engine, expire_on_commit=False)

        async with self._engine.begin() as connection:
            await connection.run_sync(create_bot_schema)

        async with self._sessions() as session:
            for role_id, name in ((1, "admin"), (2, "user")):
                role = await session.get(Role, role_id)
                if role is None:
                    session.add(Role(id=role_id, name=name))

            owner = await session.get(BotUser, self.owner_id)
            if owner is None:
                now = datetime.now(timezone.utc)
                session.add(BotUser(
                    id=self.owner_id,
                    role_id=1,
                    first_name="Owner",
                    is_bot=False,
                    created_at=now,
                    last_seen_at=None,
                ))
            else:
                owner.role_id = 1
            await session.commit()

            # Незавершённые загрузки не переживают перезапуск бота.
            await session.execute(
                update(DownloadRequest)
                .where(DownloadRequest.status == "started")
                .values(status="cancelled", finished_at=datetime.now(timezone.utc))
            )
            await session.commit()

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._sessions = None

    def _session(self) -> AsyncSession:
        if self._sessions is None:
            raise RuntimeError("Storage is not open")
        return self._sessions()

    async def banned_target(self, user_id: int, chat_id: int) -> int | None:
        async with self._session() as session:
            return await session.scalar(
                select(BotBan.target_id).where(BotBan.target_id.in_((user_id, chat_id)))
                .order_by(BotBan.target_id.desc()).limit(1)
            )

    async def set_ban(self, target_id: int, enabled: bool) -> None:
        async with self._session() as session:
            statement = (insert(BotBan).values(target_id=target_id).on_conflict_do_nothing() if enabled
                         else delete(BotBan).where(BotBan.target_id == target_id))
            await session.execute(statement)
            await session.commit()

    async def find_user_ids_by_username(self, username: str) -> list[int]:
        async with self._session() as session:
            matches = await session.scalars(
                select(BotUser.id)
                .where(func.lower(BotUser.username) == username.lower(), BotUser.is_bot.is_(False))
                .limit(2)
            )
            return list(matches)

    async def touch(self, user: User) -> None:
        now = datetime.now(timezone.utc)
        async with self._session() as session:
            statement = insert(BotUser).values(
                id=user.id,
                role_id=1 if user.id == self.owner_id else 2,
                username=user.username,
                first_name=user.first_name,
                last_name=user.last_name,
                language_code=user.language_code,
                is_bot=user.is_bot,
                created_at=now,
                last_seen_at=now,
            )
            await session.execute(statement.on_conflict_do_update(
                index_elements=[BotUser.id],
                set_={
                    "username": statement.excluded.username,
                    "first_name": statement.excluded.first_name,
                    "last_name": statement.excluded.last_name,
                    "language_code": statement.excluded.language_code,
                    "is_bot": statement.excluded.is_bot,
                    "last_seen_at": statement.excluded.last_seen_at,
                },
            ))
            await session.commit()

    async def remember_group(self, chat_id: int, title: str) -> None:
        async with self._session() as session:
            statement = insert(BotGroup).values(chat_id=chat_id, title=title)
            await session.execute(statement.on_conflict_do_nothing(index_elements=[BotGroup.chat_id]))
            await session.commit()

    async def list_groups(self, offset: int, limit: int) -> list[BotGroup]:
        async with self._session() as session:
            result = await session.scalars(
                select(BotGroup).order_by(BotGroup.title, BotGroup.chat_id).offset(offset).limit(limit)
            )
            return list(result)

    async def get_group(self, chat_id: int) -> BotGroup | None:
        async with self._session() as session:
            return await session.get(BotGroup, chat_id)

    async def group_hides_caption(self, chat_id: int) -> bool:
        async with self._session() as session:
            return bool(await session.scalar(select(BotGroup.hide_caption).where(BotGroup.chat_id == chat_id)))

    async def set_group_caption_hidden(self, chat_id: int, hidden: bool) -> bool:
        async with self._session() as session:
            result = await session.execute(
                update(BotGroup).where(BotGroup.chat_id == chat_id).values(hide_caption=hidden)
            )
            await session.commit()
            return bool(result.rowcount)

    async def auto_download_enabled(self, chat_id: int) -> bool:
        async with self._session() as session:
            return bool(await session.scalar(select(ChatSettings.auto_download).where(ChatSettings.chat_id == chat_id)))

    async def get_chat_settings(self, chat_id: int) -> ChatSettings:
        async with self._session() as session:
            row = await session.get(ChatSettings, chat_id)
            return row or ChatSettings(
                chat_id=chat_id, auto_download=False, delete_source=True,
                show_sender=True, show_title=True, show_source=True,
            )

    async def set_chat_setting(self, chat_id: int, setting: str, enabled: bool) -> None:
        if setting not in {"auto_download", "delete_source", "show_sender", "show_title", "show_source"}:
            raise ValueError("Invalid chat setting")
        async with self._session() as session:
            statement = insert(ChatSettings).values(chat_id=chat_id, **{setting: enabled})
            await session.execute(statement.on_conflict_do_update(
                index_elements=[ChatSettings.chat_id],
                set_={setting: enabled},
            ))
            await session.commit()

    async def is_admin(self, user_id: int) -> bool:
        async with self._session() as session:
            role_id = await session.scalar(
                select(BotUser.role_id).where(BotUser.id == user_id)
            )
            return role_id == 1

    async def add_admin(self, user_id: int) -> bool:
        async with self._session() as session:
            user = await session.get(BotUser, user_id)
            if user is None or user.role_id == 1:
                return False
            user.role_id = 1
            await session.commit()
            return True

    async def begin(self, user_id: int, platform: str, item: dict, *, group_id: int | None = None) -> int:
        now = datetime.now(timezone.utc)
        async with self._session() as session:
            request = DownloadRequest(
                user_id=user_id,
                group_id=group_id,
                platform=platform,
                height=item.get("height"),
                kind=item.get("kind"),
                label=item.get("label"),
                fast=bool(item.get("fast", False)),
                created_at=now,
            )
            session.add(request)
            await session.commit()
            return request.id

    async def finish(
        self,
        request_id: int,
        status: str,
        task_id: str | None,
        mode: str | None,
        size: int,
    ) -> None:
        if status not in {"sent", "failed", "cancelled"}:
            raise ValueError("status must be sent, failed, or cancelled")

        async with self._session() as session:
            request = await session.get(DownloadRequest, request_id)
            if request is None:
                raise ValueError(f"Download request {request_id} does not exist")
            request.status = status
            request.task_id = task_id
            request.mode = mode
            request.size = size
            request.finished_at = datetime.now(timezone.utc)
            await session.commit()

    async def _user_counts(self, session: AsyncSession, today_start: datetime, week_start: datetime) -> str:
        total = await session.scalar(select(func.count()).select_from(BotUser))
        today = await session.scalar(select(func.count()).select_from(BotUser).where(BotUser.last_seen_at >= today_start))
        week = await session.scalar(select(func.count()).select_from(BotUser).where(BotUser.last_seen_at >= week_start))
        return f"Пользователи: <b>{total}</b>\nАктивные сегодня: <b>{today}</b>\nАктивные за 7 дней: <b>{week}</b>"

    async def _download_counts(self, session: AsyncSession, today_start: datetime, week_start: datetime):
        download = DownloadRequest
        today = download.finished_at >= today_start
        week = download.finished_at >= week_start
        counts = select(
            func.count().label("total"),
            func.count().filter(today).label("today"),
            func.count().filter(week).label("week"),
            func.count(download.user_id.distinct()).filter(today).label("users_today"),
            func.count(download.user_id.distinct()).filter(week).label("users_week"),
            func.count(download.group_id).label("in_groups"),
            func.count(download.group_id.distinct()).filter(today).label("groups_today"),
            func.count(download.group_id.distinct()).filter(week).label("groups_week"),
            select(func.count()).select_from(BotGroup).scalar_subquery().label("groups"),
        ).where(download.status == "sent")
        return (await session.execute(counts)).one()

    async def users(self) -> str:
        today_start, week_start = activity_windows()
        async with self._session() as session:
            summary = await self._user_counts(session, today_start, week_start)
            totals = await self._download_counts(session, today_start, week_start)
            recent = (await session.scalars(
                select(BotUser).where(BotUser.last_seen_at.is_not(None))
                .order_by(BotUser.last_seen_at.desc(), BotUser.id).limit(10)
            )).all()
            counts = dict((await session.execute(
                select(DownloadRequest.user_id, func.count()).where(
                    DownloadRequest.user_id.in_([user.id for user in recent]),
                    DownloadRequest.status == "sent",
                ).group_by(DownloadRequest.user_id)
            )).all())

            group_downloads = func.count(DownloadRequest.id)
            groups = (await session.execute(
                select(BotGroup.chat_id, BotGroup.title, group_downloads)
                .outerjoin(DownloadRequest, and_(
                    DownloadRequest.group_id == BotGroup.chat_id, DownloadRequest.status == "sent",
                ))
                .group_by(BotGroup.chat_id, BotGroup.title)
                .order_by(group_downloads.desc(), BotGroup.title, BotGroup.chat_id)
                .limit(10)
            )).all()

        lines = [
            "<b>Успешные скачивания</b>",
            f"Всего <b>{totals.total}</b> · Сегодня <b>{totals.today}</b> · За 7 дней <b>{totals.week}</b>",
            "", f"<b>Пользователи</b>\n{summary}",
            f"Скачивали сегодня <b>{totals.users_today}</b> · За 7 дней <b>{totals.users_week}</b>",
            "", "<b>Последние активные пользователи</b>",
        ]
        if not recent:
            lines.append("Пока здесь никого нет.")
        for user in recent:
            name = escape(" ".join(filter(None, (user.first_name, user.last_name)))[:60])
            tag = f" (@{escape(user.username[:32])})" if user.username else ""
            lines.append(f"{name}{tag} · <code>{user.id}</code> · скачиваний {counts.get(user.id, 0)}")

        lines.extend((
            "", "<b>Группы</b>",
            f"Всего групп <b>{totals.groups}</b> · Скачиваний <b>{totals.in_groups}</b>",
            f"Скачивали сегодня <b>{totals.groups_today}</b> · За 7 дней <b>{totals.groups_week}</b>",
        ))
        if groups:
            lines.append("<b>Топ групп по скачиваниям</b>")
            for chat_id, title, count in groups:
                lines.append(f"{escape(title[:60])} · <code>{chat_id}</code> · скачиваний {count}")
        return "\n".join(lines)

    async def stats(self) -> str:
        today_start, week_start = activity_windows()
        async with self._session() as session:
            summary = await self._user_counts(session, today_start, week_start)
            totals = await self._download_counts(session, today_start, week_start)
            failed = await session.scalar(select(func.count()).select_from(DownloadRequest).where(DownloadRequest.status == "failed")) or 0

        return (
            f"<b>Статистика бота</b>\n{summary}\n"
            f"Скачивания: <b>{totals.total}</b>\n"
            f"Группы <b>{totals.groups}</b> · Скачиваний в группах <b>{totals.in_groups}</b>\n"
            f"Ошибки: <b>{failed}</b>\n"
            f"<i>Время: {escape(datetime.now(EKATERINBURG).strftime('%d.%m.%Y %H:%M'))}, Екатеринбург</i>"
        )
