"""Тексты и клавиатуры Telegram-бота."""

from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


WELCOME = (
    "👋 <b>Привет! Это a4loader</b>\n\n"
    "Пришли ссылку на видео, и я покажу доступные варианты скачивания."
)
HELP = (
    "ℹ️ <b>Как скачать видео</b>\n\n"
    "1. Пришли ссылку на опубликованное видео.\n"
    "2. Выбери качество или аудио.\n"
    "3. Нажми «Скачать».\n\n"
    "Поддерживаются YouTube, Rutube, VK Видео, X / Twitter, TikTok и Instagram.\n"
    "Доступные варианты зависят от источника."
)
TOO_LARGE = "Блин, извини! Видео слишком большое. Telegram не позволяет отправить его целиком."
CAPTION = "Скачано с помощью @trueloaderbot"
LIMIT = 2000 * 1024 * 1024
CLOUD_LIMIT = 50 * 1024 * 1024


def menu() -> InlineKeyboardMarkup:
    """Клавиатура приветствия и справки."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
        InlineKeyboardButton(text="🏠 На главную", callback_data="home"),
    ]])


def error(text: str) -> str:
    """Возвращает безопасный HTML-текст ошибки в виде цитаты."""
    return f"❌ <blockquote>{escape(str(text), quote=True)}</blockquote>"


def formats(info: dict, limit=LIMIT) -> list[dict]:
    """Возвращает доступные аудио- и видеоформаты в пределах лимита."""
    result = []
    for item in info.get("formats", []):
        if item.get("kind") not in {"audio", "video"}:
            continue
        size_bytes = item.get("size_bytes") or 0
        try:
            size_bytes = int(size_bytes)
        except (TypeError, ValueError):
            size_bytes = 0
        if size_bytes > limit:
            continue
        result.append({**item, "size_bytes": size_bytes})
    return result


def card(info: dict) -> str:
    """Формирует HTML-подпись карточки в пределах лимита Telegram."""
    title = escape(str(info.get("title") or "Видео")[:80], quote=True)
    author = escape(str(info.get("uploader") or "Неизвестный автор")[:25], quote=True)
    platform = escape(str(info.get("platform_name") or info.get("platform") or "Видео")[:20], quote=True)
    duration = info.get("duration")
    views = info.get("views")
    details = [f"🎬 <b>{title}</b>", f"👤 {author}", f"🌐 {platform}"]
    if duration:
        details.append(f"⏱ {escape(str(duration)[:15], quote=True)}")
    if views:
        details.append(f"👁 {escape(str(views)[:20], quote=True)}")
    return "\n".join(details)


def choices(items: list[dict], key: str, selected: int | None = None) -> InlineKeyboardMarkup:
    """Строит клавиатуру выбора качества и действий."""
    rows = []
    for index, item in enumerate(items):
        label = str(item.get("label") or "Качество")
        if item["kind"] == "audio":
            label = label.replace("Audio", "MP3")
        size = item.get("size")
        if size:
            size = str(size).replace(" GB", " ГБ").replace(" MB", " МБ")
            size = size.replace(" KB", " КБ").replace(" B", " Б")
            label = f"{label} ({size})"
        if item.get("fast"):
            label = f"{label} │ Fast"
        rows.append([InlineKeyboardButton(
            text=label, callback_data=f"pick:{key}:{index}",
            style="primary" if selected == index else None,
        )])
    if selected is not None:
        rows.append([
            InlineKeyboardButton(text="⬇️ Скачать", callback_data=f"get:{key}", style="success"),
            InlineKeyboardButton(text="↩️ Сбросить", callback_data=f"reset:{key}"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✖️ Отмена", callback_data=f"cancel:{key}", style="danger"),
    ]])


def replace(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏹ Отменить текущую и начать новую", callback_data=f"replace:{key}", style="danger")],
        [InlineKeyboardButton(text="Оставить", callback_data=f"keep:{key}")],
    ])


def retry(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔁 Повторить", callback_data=f"retry:{key}"),
        InlineKeyboardButton(text="↩️ Сбросить", callback_data=f"reset:{key}"),
    ]])
