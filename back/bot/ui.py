"""Тексты и клавиатуры Telegram-бота."""

from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from media.platforms import is_vk_clip


HELP = (
    "🎬 Пришли ссылку на видео. Я подберу качество и начну загрузку.\n"
    "Файлы до 50 МБ скачиваю сразу. Для Instagram, TikTok и VK Клипов попробую скачивание и без данных о размере. "
    "Для крупных файлов и остальных ссылок с неизвестным размером покажу варианты.\n\n"
    "<b>Хочешь выбрать качество или скачать MP3?</b>\n"
    "Напиши <code>all</code> или <code>/all</code> перед ссылкой. Можно также нажать «Выбрать качество» во время загрузки.\n\n"
    "<code>all https://youtu.be/...</code>\n\n"
    "<b>В личке и группах</b>\n"
    "Отправь <code>/dl ссылка</code> или <code>dl ссылка</code>.\n"
    "В группе с включённой приватностью используй <code>/dl@trueloaderbot ссылка</code> "
    "или <code>/all@trueloaderbot ссылка</code>.\n"
    "После появления карточки я удалю команду <code>dl</code> или ссылку, принятую в режиме <code>/dlon</code>. "
    "Для этого в группе добавь меня в админы и разреши удалять сообщения.\n"
    "Админы группы и videoloader могут включить скачивание по обычным ссылкам командой <code>/dlon</code> "
    "и выключить командой <code>/dloff</code>.\n\n"
    "<b>Поддерживаемые сервисы</b>\n"
    "YouTube, Rutube, VK Видео, X / Twitter, TikTok и Instagram."
)
WELCOME = "👋 <b>Привет! Это videoloader</b>\n\n" + HELP
TOO_LARGE = "Блин, извини! Видео слишком большое. Telegram не позволяет отправить его целиком."
CAPTION = "Скачано с помощью @trueloaderbot"
LIMIT = 2000 * 1024 * 1024
CLOUD_LIMIT = 50 * 1024 * 1024
AUTO_LIMIT = 50 * 1024 * 1024
AUTO_UNKNOWN_SIZE = {"instagram", "tiktok"}
GROUP_PAGE_SIZE = 8


def error(text: str) -> str:
    """Показывает ошибку обычным текстом и экранирует HTML."""
    return f"❌ {escape(str(text), quote=True)}"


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


def automatic_index(items: list[dict], platform: str | None = None, url: str = "") -> int | None:
    """Сначала выбираем качество, потом проверяем размер именно этого варианта."""
    candidates = []
    for index, item in enumerate(items):
        resolution = item.get("short_side") or 0
        if item["kind"] == "video" and 360 <= resolution <= 720:
            candidates.append((bool(item.get("fast")), resolution, index))
    if not candidates:
        return None

    _, _, index = max(candidates)
    size = items[index]["size_bytes"]
    if size == 0:
        allow_unknown = platform in AUTO_UNKNOWN_SIZE or (platform == "vk" and is_vk_clip(url))
        return index if allow_unknown else None
    return index if 0 < size <= AUTO_LIMIT else None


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


def format_label(item: dict) -> str:
    label = item.get("label") or "Качество"
    if item["kind"] == "audio":
        label = label.replace("Audio", "MP3")
    if item.get("size"):
        size = item["size"].replace(" GB", " ГБ").replace(" MB", " МБ")
        size = size.replace(" KB", " КБ").replace(" B", " Б")
        label = f"{label} ({size})"
    if item.get("fast"):
        label += " │ Fast"
    return label


def choices(items: list[dict], key: str) -> InlineKeyboardMarkup:
    """Каждая кнопка запускает скачивание указанного формата."""
    rows = []
    for index, item in enumerate(items):
        rows.append([InlineKeyboardButton(
            text=format_label(item), callback_data=f"pick:{key}:{index}",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def group_choices(groups, page: int, has_next: bool) -> InlineKeyboardMarkup:
    rows = []
    for group in groups:
        state = "без подписи" if group.hide_caption else "с подписью"
        next_state = int(not group.hide_caption)
        rows.append([InlineKeyboardButton(
            text=f"{group.title[:42]} · {state}",
            callback_data=f"groups:{page}:{group.chat_id}:{next_state}",
        )])
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton(text="Назад", callback_data=f"groups:{page - 1}"))
    if has_next:
        navigation.append(InlineKeyboardButton(text="Дальше", callback_data=f"groups:{page + 1}"))
    if navigation:
        rows.append(navigation)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel(key: str, allow_choice=False) -> InlineKeyboardMarkup:
    rows = []
    if allow_choice:
        rows.append([InlineKeyboardButton(text="Выбрать качество", callback_data=f"choose:{key}")])
    rows.append([InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{key}", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def replace(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отменить текущую и начать новую", callback_data=f"replace:{key}", style="danger")],
        [InlineKeyboardButton(text="Оставить", callback_data=f"keep:{key}")],
    ])


def retry(key: str, has_formats: bool) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text="🔁 Повторить", callback_data=f"retry:{key}")]
    if has_formats:
        buttons.append(InlineKeyboardButton(text="Выбрать качество", callback_data=f"reset:{key}"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons])
