"""Поля публичных постов, которые gallery-dl пропускает."""
import json
import re
from html import unescape

from gallery_dl.extractor.twitter import TwitterTweetExtractor

from media.formats import vk_post_text


class TweetPost(TwitterTweetExtractor):
    def _transform_tweet(self, tweet):
        # У нового ответа X full_text переехал в details.
        legacy = tweet.get("legacy", tweet)
        if not legacy.get("full_text") and (text := tweet.get("details", {}).get("full_text")):
            legacy["full_text"] = text
        return super()._transform_tweet(tweet)


def vk_wall_item(page, post_id):
    """VK отдаёт запись в кэше API или в разметке конкретной карточки."""
    for marker in re.finditer(r'"apiPrefetchCache":\s*', page):
        try:
            calls, _ = json.JSONDecoder().raw_decode(page, marker.end())
        except ValueError:
            continue
        for call in calls:
            if call.get("method") != "wall.getById":
                continue
            for item in (call.get("response") or {}).get("items", []):
                if f"{item.get('owner_id')}_{item.get('id')}" == post_id:
                    return item

    body = page.partition(f'id="wpt{post_id}"')[2].partition('class="like_wrap')[0]
    for value in re.findall(r'data-exec="([^"]+)"', body):
        if "PostContentContainer" not in value:
            continue
        try:
            item = json.loads(unescape(value))["PostContentContainer/init"]["item"]
        except (ValueError, KeyError, TypeError):
            continue
        if f"{item.get('owner_id')}_{item.get('id')}" == post_id:
            return item


def vk_post(source, resolve_video):
    domain, owner, number = source.groups
    post_id = f"{owner}_{number}"
    fallback = "com" if domain == "ru" else "ru"
    # VK может вернуть оболочку страницы без данных записи на одном домене.
    for zone in (domain, fallback):
        page = source.request(f"https://vk.{zone}/wall{post_id}", fatal=False)
        if page.ok and (item := vk_wall_item(page.text, post_id)):
            break
    else:
        return None

    assets = []
    title = vk_post_text(item.get("text"))
    for attachment in item.get("attachments") or []:
        kind = attachment.get("type")
        data = attachment.get(kind) or {}
        if kind == "photo":
            sizes = [size for size in data.get("sizes", []) if size.get("url")]
            if original := data.get("orig_photo"):
                sizes.append(original)
            photo = max(sizes, key=lambda s: s.get("width", 0) * s.get("height", 0), default={})
            if photo.get("url"):
                assets.append({"kind": "photo", "url": photo["url"]})
        elif kind == "video" and not data.get("platform"):
            video_id = f"{data.get('owner_id')}_{data.get('id')}"
            if re.fullmatch(r"-?\d+_\d+", video_id):
                if video := resolve_video("https://vk.com/video" + video_id):
                    assets.append(video)
        elif kind == "doc" and data.get("ext", "").lower() == "gif":
            preview = (data.get("preview") or {}).get("video") or {}
            if preview.get("src"):
                assets.append({"kind": "animation", "url": preview["src"]})
            elif data.get("url"):
                assets.append({"kind": "photo", "url": data["url"]})
    if assets:
        return {"title": title, "uploader": None, "assets": assets}
    if title and not item.get("attachments") and not item.get("copy_history"):
        return {"title": title, "text": title, "uploader": None, "assets": []}
