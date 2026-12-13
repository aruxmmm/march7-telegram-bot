"""Optional admin-only text rewrite and broadcast command."""

import asyncio
import logging
import os

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from core.admin import get_admin_user_ids, is_admin
from core.database import get_bot_setting
from handlers.official_feed import _rewrite_with_model, _split_text

logger = logging.getLogger(__name__)


def channel_broadcast_enabled() -> bool:
    enabled = os.getenv("CHANNEL_BROADCAST_ENABLED", "").strip().lower() in {
        "1", "true", "yes", "on"
    }
    return enabled and bool(get_admin_user_ids())


async def tochannel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat:
        return
    if chat.type != ChatType.PRIVATE:
        await message.reply_text("请在私聊里用这个指令，避免把待转述内容发到群里。")
        return

    target = await asyncio.to_thread(get_bot_setting, "official_feed_target_chat_id", "")
    if not target:
        await message.reply_text("通知频道还没绑定，先用 /feedstatus 检查一下。")
        return

    if not is_admin(user.id):
        await message.reply_text("这个指令只对机器人管理员开放。")
        return

    try:
        member = await context.bot.get_chat_member(int(target), user.id)
    except Exception:
        logger.exception("Could not verify channel broadcast user")
        await message.reply_text("暂时无法确认你是否是通知频道管理员，请稍后再试。")
        return
    if member.status not in ("administrator", "creator"):
        await message.reply_text("只有通知频道管理员能用这个转述指令。")
        return

    original = " ".join(context.args).strip()
    if not original and message.reply_to_message:
        replied = message.reply_to_message
        original = (replied.text or replied.caption or "").strip()
    if not original:
        await message.reply_text(
            "回复一条转发文本并发送 /tochannel，或直接发送 /tochannel 要转述的内容。"
        )
        return

    await message.reply_text("收到，我来改成三月七的口吻，再发到通知频道～")
    try:
        rewritten = await asyncio.to_thread(_rewrite_with_model, original)
        if not rewritten.strip():
            raise RuntimeError("模型返回了空内容")
        for part in _split_text(rewritten, 4000):
            await context.bot.send_message(chat_id=int(target), text=part)
        await message.reply_text("已经转述并发到通知频道啦！")
    except Exception:
        logger.exception("Channel broadcast rewrite failed")
        await message.reply_text("这次转述没发出去，检查一下模型额度或网络后再试～")
