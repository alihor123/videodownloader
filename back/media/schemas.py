from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class MediaRequest(BaseModel):
    """Ссылка на ролик и необязательный идентификатор задачи."""
    url: str = Field(min_length=1, max_length=2048)
    task_id: UUID | None = None


class InfoRequest(MediaRequest):
    """Дополнительные дорожки запрашивают только клиенты с поддержкой видео без звука."""
    include_video_only: bool = False
    include_gallery: bool = False


class DownloadFormat(BaseModel):
    """Параметры выбранного качества, типа медиа и режима скачивания."""
    height: int = Field(ge=1, le=4320)
    fast: bool = False
    kind: Literal["video", "audio", "video_only", "animation", "gallery"] = "video"


class DownloadRequest(MediaRequest):
    """Данные для создания задачи скачивания видео или аудио."""
    format: DownloadFormat


