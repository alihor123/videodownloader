"""Тексты и клавиатуры Telegram-бота."""

from html import escape
from types import SimpleNamespace

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from media.platforms import is_vk_clip


HELP = (
    "🎬 <b>В личке</b>\n"
    "Пришли ссылку на видео или пост. Фото и видео соберу в альбом. "
    "Если у фотопоста доступна музыка, пришлю её отдельно.\n"
    "Чтобы выбрать качество видео или скачать аудио, отправь <code>all ссылка</code> "
    "или нажми «Выбрать качество» во время загрузки.\n"
    "Настроить подпись к файлу можно в <code>/settings</code>.\n\n"
    "👥 <b>В группе</b>\n"
    '<a href="https://t.me/trueloaderbot?startgroup=true">Добавь меня в группу</a> и отправь команду.\n'
    "<code>/dl@trueloaderbot ссылка</code>: скачать видео или пост\n"
    "<code>/all@trueloaderbot ссылка</code>: выбрать качество видео или скачать аудио\n\n"
    "⚙️ <b>Для админов группы</b>\n"
    "Открой <code>/settings@trueloaderbot</code>, чтобы настроить автоскачивание, "
    "удаление сообщений и подпись к файлу.\n"
    "При включённой приватности нужна админка группы, чтобы я видел обычные ссылки. "
    "Разреши <b>«Удаление сообщений»</b>, чтобы я убирал исходные команды и ссылки после появления карточки.\n\n"
    "🌐 <b>Поддерживаю</b>\n"
    "<b>Видео</b>: YouTube, Instagram, TikTok, VK Видео и Клипы, Rutube, X, Threads\n"
    "<b>Фото</b>: Instagram, TikTok, X, записи VK и Threads\n"
    "<b>Текстовые посты</b>: X, VK и Threads"
)
WELCOME = "👋 <b>Привет! Это trueloader</b>\n\n" + HELP
TOO_LARGE = "Блин, извини! Видео слишком большое. Telegram не позволяет отправить его целиком."
CAPTION = "Скачано с помощью @trueloaderbot"
USER_BLOCKED = "Вы заблокированы системой."
GROUP_BLOCKED = "Эта группа заблокирована системой."
LIMIT = 2000 * 1024 * 1024
CLOUD_LIMIT = 50 * 1024 * 1024
AUTO_LIMIT = 50 * 1024 * 1024
AUTO_UNKNOWN_SIZE_PLATFORMS = {"instagram", "tiktok", "twitter"}
AUTO_UNKNOWN_SIZE_LINKS = {"vk": is_vk_clip}
GROUP_PAGE_SIZE = 8


def error(text: str) -> str:
    """Показывает ошибку обычным текстом и экранирует HTML."""
    return f"❌ {escape(str(text), quote=True)}"


def media_caption(
    title: str | None, sender=None, *, source_url: str | None = None, platform: str | None = None,
    show_signature: bool = True, show_title: bool = True, show_source: bool = True,
) -> str | None:
    lines = []
    title = (title or "").strip()[:300]
    if title and show_title:
        lines.append(f"<b>{escape(title)}</b>")
    source_lines = []
    if sender is not None:
        name = f"@{sender.username}" if sender.username else sender.full_name[:60]
        source_lines.append(f"От {escape(name)}")
    if source_url and show_source:
        platform = "x" if platform == "twitter" else platform
        label = f"Источник ({escape(platform)})" if platform else "Источник"
        source_lines.append(f'<a href="{escape(source_url, quote=True)}">{label}</a>')
    if source_lines:
        lines.append("\n".join(source_lines))
    if show_signature:
        lines.append(CAPTION)
    return "\n\n".join(lines) or None


def caption_preview(chat, show_signature: bool = True) -> str:
    sender = SimpleNamespace(username=None, full_name="Алексей") if chat.chat_id < 0 and chat.show_sender else None
    caption = media_caption(
        "Пример названия видео", sender,
        source_url="https://www.youtube.com/watch?v=jNQXAC9IVRw", platform="youtube",
        show_signature=show_signature, show_title=chat.show_title, show_source=chat.show_source,
    )
    return "<b>Пример подписи</b>\n" + (caption or "Файл будет без подписи.")


def formats(info: dict, limit=LIMIT) -> list[dict]:
    """Возвращает доступные аудио- и видеоформаты в пределах лимита."""
    result = []
    for item in info.get("formats", []):
        if item.get("kind") not in {"audio", "video", "animation", "gallery"}:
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


def allows_unknown_size(platform: str | None, url: str) -> bool:
    if platform in AUTO_UNKNOWN_SIZE_PLATFORMS:
        return True
    matches_link = AUTO_UNKNOWN_SIZE_LINKS.get(platform)
    return matches_link is not None and matches_link(url)


def automatic_index(items: list[dict], platform: str | None = None, url: str = "") -> int | None:
    """Сначала выбираем качество, потом проверяем размер именно этого варианта."""
    candidates = []
    for index, item in enumerate(items):
        resolution = item.get("short_side") or 0
        if item["kind"] == "video" and 360 <= resolution <= 720:
            candidates.append((bool(item.get("fast")), resolution, index))
    if candidates:
        _, _, index = max(candidates)
    else:
        index = next((index for index, item in enumerate(items) if item["kind"] == "animation"), None)
        if index is None:
            return None
    size = items[index]["size_bytes"]
    if size == 0:
        return index if allows_unknown_size(platform, url) else None
    return index if 0 < size <= AUTO_LIMIT else None


def card(info: dict) -> str:
    """Формирует HTML-подпись карточки в пределах лимита Telegram."""
    title = escape(str(info.get("title") or "Видео")[:80], quote=True)
    author = escape(str(info.get("uploader") or "Неизвестный автор")[:25], quote=True)
    platform = escape(str(info.get("platform_name") or info.get("platform") or "Видео")[:20], quote=True)
    duration = info.get("duration")
    views = info.get("views")
    if count := info.get("attachment_count"):
        details = [f"🖼 <b>{title if info.get('title') else 'Фотопост'}</b>", f"🌐 {platform}", f"{'Фото' if count == info.get('photo_count') else 'Вложений'}: {count}"]
        if info.get("uploader"):
            details.insert(1, f"👤 {author}")
    else:
        details = [f"🎬 <b>{title}</b>", f"👤 {author}", f"🌐 {platform}"]
    if duration:
        details.append(f"⏱ {escape(str(duration)[:15], quote=True)}")
    if views:
        details.append(f"👁 {escape(str(views)[:20], quote=True)}")
    return "\n".join(details)


def format_label(item: dict) -> str:
    label = item.get("label") or "Качество"
    if item["kind"] == "audio":
        label = label.replace("Audio", "M4A")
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


def close_settings_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="Закрыть", callback_data="close_settings")


def group_choices(groups, page: int, has_next: bool) -> InlineKeyboardMarkup:
    rows = []
    for group in groups:
        rows.append([InlineKeyboardButton(
            text=group.title[:60],
            callback_data=f"groups:{page}:{group.chat_id}",
        )])
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton(text="Назад", callback_data=f"groups:{page - 1}"))
    if has_next:
        navigation.append(InlineKeyboardButton(text="Дальше", callback_data=f"groups:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([close_settings_button()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def chat_settings_choices(chat, show_signature: bool | None = None) -> InlineKeyboardMarkup:
    private = chat.chat_id > 0
    options = []
    if not private:
        options.extend([
            ("Автоскачивание", "auto_download", chat.auto_download),
            ("Удалять исходное сообщение", "delete_source", chat.delete_source),
            ("Упоминать отправителя", "show_sender", chat.show_sender),
        ])
    options.extend([
        ("Текст публикации", "show_title", chat.show_title),
        ("Источник", "show_source", chat.show_source),
    ])
    if show_signature is not None:
        options.append(("Подпись бота", "signature", show_signature))

    prefix = "caption" if private else "settings"
    rows = []
    for label, key, enabled in options:
        state = "ВКЛ" if enabled else "ВЫКЛ"
        rows.append([InlineKeyboardButton(
            text=f"{label} · {state}",
            callback_data=f"{prefix}:{chat.chat_id}:{key}:{int(not enabled)}",
        )])
    if show_signature is not None:
        rows.append([InlineKeyboardButton(text="К списку групп", callback_data="groups:0")])
    rows.append([InlineKeyboardButton(text="Закрыть", callback_data="close_caption") if private else close_settings_button()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel(key: str, allow_choice=False) -> InlineKeyboardMarkup:
    rows = []
    if allow_choice:
        rows.append([InlineKeyboardButton(text="Выбрать качество", callback_data=f"choose:{key}")])
    rows.append([InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{key}", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def replace(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Скачать после текущей", callback_data=f"queue:{key}")],
        [InlineKeyboardButton(text="Отменить текущую и начать новую", callback_data=f"replace:{key}", style="danger")],
        [InlineKeyboardButton(text="Оставить", callback_data=f"keep:{key}")],
    ])


def retry(key: str, has_formats: bool) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text="🔁 Повторить", callback_data=f"retry:{key}")]
    if has_formats:
        buttons.append(InlineKeyboardButton(text="Выбрать качество", callback_data=f"reset:{key}"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons])
