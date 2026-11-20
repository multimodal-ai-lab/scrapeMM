import logging
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse
import sqlite3

from bs4 import BeautifulSoup, Tag

from ezmm import MultimodalSequence, Image, Item, Video
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel, User, MessageMediaPhoto, MessageMediaDocument, Photo

from scrapemm.common.exceptions import TargetUnavailableError, RateLimitError, RetrievalFailed
from scrapemm.common.scraping_response import ScrapedContent, utc_iso
from scrapemm.server.download.common import HEADERS
from scrapemm.server.download.images import decode_image
from scrapemm.server.download.util import report_omitted
from scrapemm.server.download.videos import is_too_small_video
from scrapemm.server.secrets import get_secret
from scrapemm.server.integrations.base import RetrievalIntegration
from scrapemm.server.paths import TELEGRAM_SESSION_PATH
from scrapemm.server.util import to_scraped_content
from scrapemm.server.workers import run_light

logger = logging.getLogger("scrapeMM")


class Telegram(RetrievalIntegration):
    """The Telegram integration for retrieving post contents from Telegram channels and groups."""

    name = "Telegram"
    post_media = True
    domains = ["t.me", "telegram.me"]
    session_path = str(TELEGRAM_SESSION_PATH)

    client: Optional[TelegramClient] = None

    async def _still_connected(self) -> bool:
        """Telethon knows locally whether its socket is up, so this costs nothing."""
        return self.client is not None and self.client.is_connected()

    async def _connect(self):
        api_id = int(get_secret("telegram_api_id")) if get_secret("telegram_api_id") else None
        api_hash = get_secret("telegram_api_hash")
        bot_token = get_secret("telegram_bot_token")

        if not (api_id and api_hash and bot_token):
            self.connected = False
            logger.warning("❌ Telegram integration not configured: Missing API keys.")
            return

        # An existing client owns the session file. Opening a second one on top of it is
        # what produced "database is locked", so the old one is closed first -- there is
        # never more than one client per session.
        await self._disconnect()

        try:
            self.client = TelegramClient(self.session_path, api_id, api_hash)
            await self.client.start(bot_token=bot_token)  # Coroutine: a loop exists already
        except sqlite3.OperationalError:
            # A previous run was interrupted and left its journal behind. Clearing it and
            # retrying once beats failing every retrieval until somebody deletes it.
            logger.warning("Telegram's session database was locked; clearing the stale "
                           "journal and retrying.", exc_info=True)
            await self._disconnect()
            Path(self.session_path + ".session-journal").unlink(missing_ok=True)
            self.client = TelegramClient(self.session_path, api_id, api_hash)
            await self.client.start(bot_token=bot_token)

        self.connected = True
        logger.info("✅ Successfully connected to Telegram.")

    async def _disconnect(self) -> None:
        """Releases the session file, best-effort: a client that is already gone is
        disconnected by definition."""
        client, self.client = self.client, None
        if client is None:
            return
        try:
            result = client.disconnect()
            if result is not None:
                await result
        except Exception:
            logger.debug("Could not disconnect the previous Telegram client.",
                         exc_info=True)

    async def _get(self, url: str, **kwargs) -> ScrapedContent:
        """Retrieves content from a Telegram post URL, or a channel's public web preview."""
        parsed = urlparse(url)
        path_parts = parsed.path.strip("/").split("/")
        if path_parts[0] == "s":  # The web preview: t.me/s/channel_name[/post_id]
            path_parts = path_parts[1:]
        channel_name = path_parts[0]

        if len(path_parts) < 2 or not path_parts[1].isdigit():
            # A channel page (t.me/s/channel?before=N): its public preview lists its posts
            query = f"?{parsed.query}" if parsed.query else ""
            return await self._from_web(f"https://t.me/s/{channel_name}{query}", url, **kwargs)

        post_id = int(path_parts[1])
        try:
            channel = await self.client.get_entity(channel_name)
            # The bot reads only channels' posts: a group's (also a public one's) are
            # members-only for bots, so these come back empty
            message = (await self.client.get_messages(channel, ids=post_id)
                       if isinstance(channel, Channel) and not channel.megagroup else None)
        except FloodWaitError as e:
            raise RateLimitError(f"Telegram rate limit reached. Please wait {e.seconds} seconds.") from e
        except ValueError:  # No such username, or one the bot may not resolve
            message = None
        if not message:
            # What a browser shows: the post's embed widget, which also says if it is gone
            return await self._from_web(
                f"https://t.me/{channel_name}/{post_id}?embed=1&mode=tme", url, **kwargs)

        try:
            max_video_size = kwargs.get("max_video_size")
            media = await self._get_media_from_message(channel, message, max_video_size=max_video_size)
        except FloodWaitError as e:
            raise RateLimitError(f"Telegram rate limit reached. Please wait {e.seconds} seconds.") from e

        author = message.sender
        author_type = type(author).__name__
        if isinstance(author, Channel):
            name = f'"{author.title}"'
            if author.username:
                name += f" (@{author.username})"
        elif isinstance(author, User):
            if author.bot:
                author_type = "Bot"
            name = f"{author.first_name} {author.last_name}" if author.last_name else author.first_name
            if author.username:
                name += f" (@{author.username})"
            if author.phone:
                name += f", Phone: {author.phone}"
            if author.verified:
                name += " (Verified)"
        else:
            name = "Unknown"

        edit_text = "\nEdit date: " + message.edit_date.strftime("%Y-%m-%d %H:%M UTC") if message.edit_date else ""
        reactions_text = "\nReactions: " + message.reactions.stringify() if message.reactions else ""

        text = f"""**Telegram Post**
Author: {author_type} {name}
Posted: {message.date.strftime("%Y-%m-%d %H:%M UTC")}{edit_text}
Views: {message.views}
Forwards: {message.forwards}{reactions_text}

{' '.join(m.reference for m in media)}
{message.text}"""

        return ScrapedContent(multimodal=MultimodalSequence(text), published_at=utc_iso(message.date))

    async def _get_media_from_message(self, chat, original_post, max_amp=10, max_video_size=None) -> list[Item]:
        """
        Searches for Telegram posts that are part of the same group of uploads.
        The search is conducted around the id of the original post with an amplitude
        of `max_amp` both ways.
        Returns a list of [post] where each post has media and is in the same grouped_id.
        """
        # Gather posts that may belong to the same group
        if original_post.grouped_id is None:
            posts = [original_post]
        else:
            search_ids = list(range(original_post.id - max_amp, original_post.id + max_amp + 1))
            posts = await self.client.get_messages(chat, ids=search_ids)

        # Download media of posts that belong to the same group
        media = []
        for post in posts:
            if post is None or post.grouped_id != original_post.grouped_id or not post.media:
                continue
            medium = post.media
            post_url = f"https://t.me/{chat.username}/{post.id}"
            is_photo = isinstance(medium, MessageMediaPhoto) and isinstance(medium.photo, Photo)
            # A document with video attributes: a video, a GIF, a round video
            is_video = isinstance(medium, MessageMediaDocument) and post.video is not None
            if not (is_photo or is_video):
                # A link preview (also an empty or pending one), a poll, a location, a
                # contact, audio, a file, ...: not the post's media; its text stands alone
                logger.debug(f"Skipping the {type(medium).__name__} of {post_url}.")
                continue
            medium_bytes = await self.client.download_media(post, file=bytes)
            if not medium_bytes:
                continue
            if is_photo:
                # Held to the minimum size like any image (see `MIN_MEDIA_SIDE`)
                item = await decode_image(medium_bytes, source_url=post_url)
            else:
                item = Video(binary_data=medium_bytes, source_url=post_url)
                if max_video_size is not None and item.size > max_video_size:
                    logger.info(f"Removing video {item.reference} because it exceeds the maximum size "
                                f"of {max_video_size / 1024 / 1024:.2f} MB.")
                    report_omitted(post_url, max_video_size, item.size)
                    item = None
                elif is_too_small_video(item):
                    logger.info(f"Removing video {item.reference} because it is smaller "
                                f"than the minimum size.")
                    item = None
            if item is not None:  # Too small, or a video too large
                media.append(item)

        return media

    async def _from_web(self, web_url: str, url: str, **kwargs) -> ScrapedContent:
        """The posts as Telegram's public web preview shows them: a post's embed widget
        or a channel's preview page (t.me/s/...). Needs no account, and shows public
        groups' posts too, which the bot cannot read."""
        session = kwargs["session"]
        async with session.get(web_url, headers=HEADERS, allow_redirects=True) as response:
            if response.status == 404:
                raise TargetUnavailableError(f"{url} does not exist on Telegram.")
            if response.status != 200:
                raise RetrievalFailed(f"Telegram's web preview answered HTTP {response.status} "
                                      f"for {web_url}.")
            html = await response.text()
        posts = await run_light(_widget_posts, html)
        if not posts:
            soup = BeautifulSoup(html, "html.parser")
            error = soup.select_one(".tgme_widget_message_error")
            if error is not None:  # "Post not found"
                raise TargetUnavailableError(f"{url} is not available on Telegram: "
                                             f"{error.get_text(strip=True)}.")
            raise TargetUnavailableError(f"{url} shows no public posts on Telegram: the channel "
                                         f"is private, does not exist, or has no web preview.")

        parts = []
        for header, body, _ in posts:
            content = await to_scraped_content(body, session=session, url=web_url,
                                               output_format="multimodal")
            parts += [header, content.multimodal or "", "\n\n"]
        multimodal = MultimodalSequence(parts)
        # A post's date; a channel page's posts have one each
        date = posts[0][2] if len(posts) == 1 else None
        return ScrapedContent(multimodal=multimodal, markdown=str(multimodal),
                              published_at=utc_iso(date) if date else None)


def _widget_posts(html: str) -> list[tuple[str, str, Optional[datetime]]]:
    """The posts of a Telegram web widget page: per post, a header (author, date, views,
    the channel it was forwarded from), the HTML of its media and text, and its date."""
    soup = BeautifulSoup(html, "html.parser")
    posts = []
    for message in soup.select(".tgme_widget_message[data-post]"):
        if "service_message" in message.get("class", []):
            continue  # "Channel created", "Message pinned", ...: no post
        author = (_text(message, ".tgme_widget_message_author_name")
                  or _text(message, ".tgme_widget_message_owner_name") or "Unknown")
        time_tag = message.select_one(".tgme_widget_message_date time[datetime]")
        date = datetime.fromisoformat(time_tag["datetime"]) if time_tag else None
        lines = [f"**Telegram Post** (https://t.me/{message['data-post']})", f"Author: {author}"]
        if date:
            lines.append(f"Posted: {date.strftime('%Y-%m-%d %H:%M UTC')}")
        if views := _text(message, ".tgme_widget_message_views"):
            lines.append(f"Views: {views}")
        if forwarded := _text(message, ".tgme_widget_message_forwarded_from_name"):
            lines.append(f"Forwarded from: {forwarded}")
        parts = message.select(".tgme_widget_message_photo_wrap, "
                               "video.tgme_widget_message_video, .tgme_widget_message_text")
        # Without the parts nested in another (a quoted text's div sits in the text's)
        ids = {id(e) for e in parts}
        body = "".join(str(e) for e in parts if not any(id(p) in ids for p in e.parents))
        posts.append(("\n".join(lines) + "\n\n", body, date))
    return posts


def _text(element: Tag, selector: str) -> str:
    found = element.select_one(selector)
    return found.get_text(" ", strip=True) if found else ""
