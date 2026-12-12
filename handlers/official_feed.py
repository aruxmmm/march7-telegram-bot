"""Monitor the public HSR Telegram mirror and repost March 7 rewrites."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from html.parser import HTMLParser
from io import BytesIO
import json
import logging
import re
from urllib.parse import urlparse

import httpx
from telegram import InputFile, InputMediaPhoto, Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from config import (
    AGNES_API_KEY,
    AGNES_BASE_URL,
    GEMINI_API_KEY,
)
from core.database import get_bot_setting, set_bot_setting

logger = logging.getLogger(__name__)

SOURCE_CHANNEL = "HSRCN"
SOURCE_URL = f"https://t.me/s/{SOURCE_CHANNEL}"
POLL_SECONDS = 90
_BIND_COMMAND_RE = re.compile(r"^/bindfeed(?:@\w+)?(?:\s|$)", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\d+(?:[,.，]\d+)*(?:%|％)?")
_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_HTML_URL_RE = re.compile(r"url\(['\"]?([^'\")]+)['\"]?\)", re.IGNORECASE)
_STATE_MARKER_RE = re.compile(r"\s*\[\[\s*affinity\s*:[^\]]+\]\]\s*$", re.IGNORECASE)


@dataclass
class FeedPost:
    post_id: int
    text: str = ""
    media_urls: list[str] = field(default_factory=list)

    @property
    def permalink(self) -> str:
        return f"https://t.me/{SOURCE_CHANNEL}/{self.post_id}"


class _TelegramPreviewParser(HTMLParser):
    """Extract message text and photo URLs from Telegram's public preview HTML."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.posts: list[FeedPost] = []
        self.current: FeedPost | None = None
        self.depth = 0
        self.text_depth: int | None = None
        self.text_parts: list[str] = []
        self.anchor_stack: list[tuple[int, str, int]] = []

    def handle_starttag(self, tag, attrs):
        attrs = {key.lower(): (value or "") for key, value in attrs}
        classes = set(attrs.get("class", "").split())
        data_post = attrs.get("data-post", "")
        if self.current is None and tag == "div" and "tgme_widget_message" in classes and data_post:
            match = re.search(r"/(\d+)$", data_post)
            if match:
                self.current = FeedPost(post_id=int(match.group(1)))
                self.depth = 1
                self.text_depth = None
                self.text_parts = []
                self.anchor_stack = []
            return
        if self.current is None:
            return

        self.depth += 1
        if "js-message_text" in classes and self.text_depth is None:
            self.text_depth = self.depth
        if "js-message_photo" in classes or "tgme_widget_message_photo_wrap" in classes:
            match = _HTML_URL_RE.search(attrs.get("style", ""))
            if match:
                url = match.group(1).replace("&amp;", "&")
                if url.startswith("https://") and url not in self.current.media_urls:
                    self.current.media_urls.append(url)
        if self.text_depth is not None:
            if tag in ("br", "p", "li"):
                self.text_parts.append("\n")
            if tag == "a" and attrs.get("href"):
                self.anchor_stack.append((self.depth, attrs["href"], len(self.text_parts)))

    def handle_data(self, data):
        if self.current is not None and self.text_depth is not None:
            self.text_parts.append(data)

    def handle_endtag(self, tag):
        if self.current is None:
            return
        if self.text_depth is not None:
            if tag == "a" and self.anchor_stack:
                anchor_depth, url, start = self.anchor_stack[-1]
                if anchor_depth == self.depth:
                    self.anchor_stack.pop()
                    label = "".join(self.text_parts[start:]).strip()
                    if url.startswith("http") and url not in label:
                        self.text_parts.append(f" ({url})")
            if self.depth == self.text_depth:
                self.text_depth = None
                self.anchor_stack.clear()
                self.text_parts.append("\n")

        if self.depth == 1:
            text = re.sub(r"[ \t]+", " ", "".join(self.text_parts))
            self.current.text = re.sub(r"\n{3,}", "\n\n", text).strip()
            self.posts.append(self.current)
            self.current = None
            self.depth = 0
            self.text_depth = None
            return
        self.depth -= 1


def parse_preview_posts(html: str) -> list[FeedPost]:
    parser = _TelegramPreviewParser()
    parser.feed(html or "")
    return parser.posts


def protect_immutable_tokens(text: str, exact_tokens=()) -> tuple[str, dict[str, str]]:
    """Lock URLs, numbers, and exact literals identified as codes by the model."""
    spans = [
        (match.start(), match.end(), match.group(0))
        for pattern in (_URL_RE, _NUMBER_RE)
        for match in pattern.finditer(text)
    ]
    for token in exact_tokens:
        if not token:
            continue
        start = 0
        while (position := text.find(token, start)) >= 0:
            spans.append((position, position + len(token), token))
            start = position + len(token)

    # Prefer the longest span when a code overlaps with the number inside it.
    selected = []
    for start, end, value in sorted(spans, key=lambda item: (item[0], -(item[1] - item[0]))):
        if selected and start < selected[-1][1]:
            continue
        selected.append((start, end, value))

    protected: dict[str, str] = {}
    pieces = []
    previous_end = 0
    for start, end, value in selected:
        token = f"ZXQKEEP{len(protected):04d}QXZ"
        protected[token] = value
        pieces.extend((text[previous_end:start], token))
        previous_end = end
    pieces.append(text[previous_end:])
    return "".join(pieces), protected


def restore_immutable_tokens(text: str, protected: dict[str, str]) -> str | None:
    restored = text or ""
    for token, original in protected.items():
        if restored.count(token) != 1:
            return None
        restored = restored.replace(token, original)
    return restored.strip()


def _rewrite_with_model(original_text: str) -> str:
    from google import genai
    from google.genai import types
    from openai import OpenAI
    import importlib

    if not original_text.strip():
        return ""

    prompt_module = importlib.import_module("prompt.march7")
    system_prompt = prompt_module.get_prompt(
        {"affinity": 80, "emotion": "开心"},
        "（官方频道内容改写任务，不是私人聊天记忆。）",
        "",
    )
    system_prompt += (
        "\n\n【本次任务：完整转述官方频道内容】\n"
        "把上面的整条内容改写成三月七自然、活泼的口吻，彻底去掉原发布者‘小呜呜’的称呼和口吻。"
        "这是逐条完整转述，不是总结：保留每一条事实、角色/物品名称、区服、兑换条件、有效期、数字、链接、免责声明和段落顺序；"
        "不得补充来源没有写的推测、剧情或宣传信息。ZXQKEEP 开头、QXZ 结尾的字符串是必须逐字原样保留的锁定内容，不得改动、删除、拆分或重复。"
        "输出只包含改写后的正文，不要解释改写过程，不要输出好感度或情绪标记。"
    )

    classify_system = (
        "你负责从游戏公告中识别兑换码。根据语义判断哪些原文片段是兑换码/礼包码，"
        "不要假设固定长度、字符集或格式；不要把普通版本号、日期、角色名当兑换码。"
        "只输出 JSON：{\"codes\":[\"原文中的兑换码\"]}。每个值必须逐字来自原文；没有则返回空数组。"
    )
    classify_user = f"请检查以下帖子并提取兑换码，保持原样：\n\n{original_text}"

    def request_model(system_text, user_text, *, max_tokens):
        errors = []
        if AGNES_API_KEY:
            try:
                client = OpenAI(api_key=AGNES_API_KEY, base_url=AGNES_BASE_URL, timeout=45)
                response = client.chat.completions.create(
                    model="agnes-3.0-flash",
                    messages=[
                        {"role": "system", "content": system_text},
                        {"role": "user", "content": user_text},
                    ],
                    temperature=0.1,
                    max_tokens=max_tokens,
                )
                value = response.choices[0].message.content or ""
                if value.strip():
                    return value
            except Exception as exc:
                errors.append(f"Agnes:{type(exc).__name__}")
        if GEMINI_API_KEY:
            try:
                client = genai.Client(api_key=GEMINI_API_KEY)
                response = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=f"{system_text}\n\n{user_text}",
                    config=types.GenerateContentConfig(temperature=0.1, max_output_tokens=max_tokens),
                )
                value = response.text or ""
                if value.strip():
                    return value
            except Exception as exc:
                errors.append(f"Gemini:{type(exc).__name__}")
        raise RuntimeError("Code identification/rewrite failed: " + (", ".join(errors) or "no model configured"))

    code_response = request_model(classify_system, classify_user, max_tokens=500)
    code_json_match = re.search(r"\{[\s\S]*\}", code_response)
    if not code_json_match:
        raise RuntimeError("Code identification returned invalid JSON")
    try:
        identified = json.loads(code_json_match.group(0)).get("codes", [])
    except (json.JSONDecodeError, AttributeError):
        raise RuntimeError("Code identification returned invalid JSON")
    codes = list(dict.fromkeys(
        item for item in identified
        if isinstance(item, str) and item and item in original_text
    ))
    protected_text, protected = protect_immutable_tokens(original_text, codes)
    prompt_text = (
        "请完整改写下面这条官方频道帖子。保留全部信息和原有顺序，不要压缩总结；兑换码必须原样保留：\n\n"
        + protected_text
    )
    rewritten = request_model(system_prompt, prompt_text, max_tokens=3500)
    rewritten = _STATE_MARKER_RE.sub("", rewritten).strip()
    restored = restore_immutable_tokens(rewritten, protected)
    if restored is None:
        logger.warning("Official post rewrite changed or omitted a protected token; preserving original text")
        return original_text.strip()
    if len(original_text.strip()) >= 160 and len(restored) < int(len(original_text.strip()) * 0.52):
        logger.warning("Official post rewrite was too short; preserving original text")
        return original_text.strip()
    if not restored:
        details = ",".join(errors) or "empty model response"
        raise RuntimeError(f"Official post rewrite failed: {details}")
    return restored


async def bind_notification_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    post = update.channel_post
    if post is None or post.chat.type != ChatType.CHANNEL:
        return
    text = post.text or post.caption or ""
    if not _BIND_COMMAND_RE.match(text.strip()):
        return

    try:
        bot_member = await context.bot.get_chat_member(post.chat.id, context.bot.id)
        if bot_member.status not in ("administrator", "creator"):
            logger.warning("Refusing to bind notification target: bot is not a channel admin")
            return
        await asyncio.to_thread(set_bot_setting, "official_feed_target_chat_id", str(post.chat.id))
        logger.info("Bound official feed target channel chat_id=%s", post.chat.id)
    except Exception:
        logger.exception("Could not bind notification channel")


async def feed_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_chat.type != ChatType.PRIVATE:
        return
    try:
        target = await asyncio.to_thread(get_bot_setting, "official_feed_target_chat_id", "")
        cursor = await asyncio.to_thread(get_bot_setting, "official_feed_last_post_id", "")
    except Exception:
        logger.exception("Could not read official feed status")
        await update.effective_message.reply_text("暂时读不到转发频道状态，请稍后再试。")
        return
    if target:
        await update.effective_message.reply_text(
            f"通知频道已绑定（ID 末尾 {str(target)[-5:]}），源频道：@{SOURCE_CHANNEL}。\n"
            f"最近处理到的帖子：{cursor or '尚未初始化'}。"
        )
    else:
        await update.effective_message.reply_text(
            "通知频道还没绑定。请在目标频道单独发一条 /bindfeed，完成后再用 /feedstatus 检查。"
        )


async def _fetch_preview_page(before: int | None = None) -> list[FeedPost]:
    params = {"before": before} if before else None
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, trust_env=False) as client:
        response = await client.get(SOURCE_URL, params=params)
        response.raise_for_status()
    posts = parse_preview_posts(response.text)
    if not posts:
        raise RuntimeError("The public channel preview returned no parseable posts")
    return posts


async def _collect_new_posts(last_id: int | None) -> list[FeedPost]:
    all_posts: dict[int, FeedPost] = {}
    before = None
    for _ in range(12):
        page = await _fetch_preview_page(before)
        for post in page:
            all_posts[post.post_id] = post
        oldest_id = min(post.post_id for post in page)
        if last_id is None or oldest_id <= last_id:
            break
        before = oldest_id
    return [post for post_id, post in sorted(all_posts.items()) if last_id is None or post_id > last_id]


def _split_text(text: str, limit: int) -> list[str]:
    parts = []
    remaining = (text or "").strip()
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = remaining.rfind("。", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        parts.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        parts.append(remaining)
    return parts


async def _download_photo(url: str) -> InputFile:
    async with httpx.AsyncClient(timeout=25, follow_redirects=True, trust_env=False) as client:
        response = await client.get(url)
        response.raise_for_status()
    suffix = ".jpg"
    path_suffix = urlparse(url).path.rsplit(".", 1)
    if len(path_suffix) == 2 and len(path_suffix[1]) <= 5:
        suffix = "." + path_suffix[1]
    payload = BytesIO(response.content)
    payload.name = f"hsr-post{suffix}"
    return InputFile(payload, filename=payload.name, attach=True)


async def _publish_post(application, target_id: int, post: FeedPost):
    original = post.text.strip()
    rewritten = await asyncio.to_thread(_rewrite_with_model, original) if original else ""
    attribution = f"\n\n原帖：{post.permalink}"
    content = (rewritten + attribution).strip()
    photos = [await _download_photo(url) for url in post.media_urls]
    bot = application.bot

    if photos:
        caption_parts = _split_text(content, 900)
        caption = caption_parts.pop(0) if caption_parts else ""
        for start in range(0, len(photos), 10):
            batch = photos[start:start + 10]
            batch_caption = caption if start == 0 else None
            if len(batch) == 1:
                await bot.send_photo(
                    chat_id=target_id,
                    photo=batch[0],
                    caption=batch_caption,
                )
            else:
                media = [
                    InputMediaPhoto(media=photo, caption=batch_caption if idx == 0 else None)
                    for idx, photo in enumerate(batch)
                ]
                await bot.send_media_group(chat_id=target_id, media=media)
        for part in caption_parts:
            await bot.send_message(chat_id=target_id, text=part)
    elif content:
        for part in _split_text(content, 4000):
            await bot.send_message(chat_id=target_id, text=part)


async def official_feed_poller(application):
    """Poll new public posts, rewrite them once and send to the bound channel."""
    while True:
        try:
            raw_last_id = await asyncio.to_thread(get_bot_setting, "official_feed_last_post_id", "")
            last_id = int(raw_last_id) if raw_last_id else None
            posts = await _collect_new_posts(last_id)
            target = await asyncio.to_thread(get_bot_setting, "official_feed_target_chat_id", "")
            if last_id is None and posts:
                newest_id = max(post.post_id for post in posts)
                await asyncio.to_thread(set_bot_setting, "official_feed_last_post_id", str(newest_id))
                logger.info("Initialized official feed cursor at post %s; no backlog will be reposted", newest_id)
            elif target:
                for post in posts:
                    await _publish_post(application, int(target), post)
                    logger.info("Reposted @%s/%s", SOURCE_CHANNEL, post.post_id)
                    await asyncio.to_thread(set_bot_setting, "official_feed_last_post_id", str(post.post_id))
            elif posts:
                logger.info("Official feed target is not bound; keeping %s unseen posts queued", len(posts))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Official feed check failed: %s", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)
