import asyncio
import logging
import os
import time
from telegram import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats, MenuButtonCommands, Update
from telegram.error import NetworkError, TelegramError
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, CallbackQueryHandler, TypeHandler, ApplicationHandlerStop, filters
from telegram.request import HTTPXRequest
from config import TELEGRAM_TOKEN
from handlers.commands import start_cmd, ask_cmd, reset_cmd, memory_cmd, state_cmd, resetquota_cmd, clearcache_cmd, model_cmd, model_callback, set_key, prompt_cmd
from handlers.help import help_cmd
from handlers.chat import handle_normal_chat, regenerate_cmd
from handlers.stats import stats_cmd
from handlers.official_feed import bind_notification_channel, feed_status_cmd, official_feed_poller
from handlers.channel_broadcast import channel_broadcast_enabled, tochannel_cmd

# 启动时初始化数据库和加载数据
try:
    from core.migration import migrate_data_to_db, load_data_from_db_to_memory
    print("初始化数据库...")
    migrate_data_to_db()
    load_data_from_db_to_memory()
except Exception as e:
    print(f"警告：数据库初始化失败: {e}")

# 日志配置
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)

COMMANDS = [
    BotCommand("start", "启动本姑娘"),
    BotCommand("help", "查看帮助手册"),
    BotCommand("ask", "单次快捷提问"),
    BotCommand("reset", "重置记忆和状态"),
    BotCommand("clearcache", "刷新剧情百科缓存"),
    BotCommand("memory", "查看当前记忆"),
    BotCommand("regenerate", "重新生成上一条回复"),
    BotCommand("state", "查看当前好感度与情绪"),
    BotCommand("resetquota", "重置为公共额度"),
    BotCommand("model", "切换大脑模型"),
    BotCommand("prompt", "切换/查看/预览角色 prompt"),
    BotCommand("setkey", "配置 API Token"),
    BotCommand("stats", "查看统计数据"),
    BotCommand("feedstatus", "查看自动转述状态"),
]
if channel_broadcast_enabled():
    COMMANDS.append(BotCommand("tochannel", "转述文本并发到通知频道"))

async def post_init(application):
    # 启动连接自检：第一时间明确网络路径是否可用，避免静默失联
    try:
        me = await application.bot.get_me()
        logger.info("Telegram 连接自检通过: @%s", me.username)
    except TelegramError:
        proxy = os.environ.get("TELEGRAM_PROXY", "").strip()
        if proxy:
            logger.exception("无法连接 Telegram（代理 %s）。请检查代理是否运行且可用", proxy)
        else:
            logger.exception("无法连接 Telegram（直连路径，未设置 TELEGRAM_PROXY）。请检查网络（如 WARP），或设置 TELEGRAM_PROXY（例如 http://127.0.0.1:7890）走代理")
    try:
        await _sync_bot_commands(application)
    except TelegramError:
        logger.exception("Could not sync Telegram commands during startup; the bot will still start")
        application.create_task(_retry_bot_command_sync(application), name="retry-bot-command-sync")
    application.bot_data["official_feed_task"] = asyncio.create_task(
        official_feed_poller(application), name="official-feed-poller"
    )


async def ignore_bot_senders(update, context):
    """Prevent messages from other bots from starting bot-to-bot reply loops."""
    user = update.effective_user
    if user and user.is_bot:
        logger.info("Ignoring update from bot sender user_id=%s", user.id)
        raise ApplicationHandlerStop


async def post_shutdown(application):
    task = application.bot_data.pop("official_feed_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def log_incoming_update(update, _context):
    message = update.effective_message
    text = message.text if message else None
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text and text.startswith("/") else None
    if update.channel_post:
        update_kind = "channel_post"
    elif update.edited_channel_post:
        update_kind = "edited_channel_post"
    else:
        update_kind = "command" if command else "message" if message else "callback" if update.callback_query else "other"
    chat_id = update.effective_chat.id if update.effective_chat else None
    logger.info(
        "Received Telegram update id=%s kind=%s command=%s chat_id=%s",
        update.update_id,
        update_kind,
        command,
        chat_id,
    )


async def log_update_error(update, context):
    error = context.error
    if isinstance(error, NetworkError):
        if update is None:
            logger.warning("Network error while polling (auto-retrying): %s", error)
        else:
            logger.warning(
                "Telegram network error while processing update id=%s: %s",
                update.update_id,
                error,
            )
    else:
        logger.error(
            "Unhandled error while processing Telegram update id=%s",
            update.update_id if update else None,
            exc_info=(type(error), error, error.__traceback__) if error else None,
        )


async def log_completed_update(update, _context):
    logger.info("Finished processing Telegram update id=%s", update.update_id)


async def _sync_bot_commands(application):
    await application.bot.set_my_commands(COMMANDS)
    await application.bot.set_my_commands(COMMANDS, scope=BotCommandScopeAllPrivateChats())
    await application.bot.set_my_commands(COMMANDS, scope=BotCommandScopeAllGroupChats())
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def _retry_bot_command_sync(application):
    while True:
        await asyncio.sleep(5)
        if not application.running:
            return
        try:
            await _sync_bot_commands(application)
        except TelegramError:
            logger.exception("Could not sync Telegram commands; retrying in 5 seconds")
        else:
            logger.info("Telegram commands synced successfully")
            return


def build_telegram_requests():
    """构建 bot 使用的两个请求实例（普通 API 请求 / get_updates 长轮询请求）。

    - 默认：强制直连（trust_env=False），忽略系统代理/环境变量代理，
      走操作系统默认路由（本机通常是 WARP TUN 透明代理），避免 httpx
      悄悄捡走系统代理（如 127.0.0.1:7890）导致长轮询随代理抖动断连。
    - 设置了 TELEGRAM_PROXY（如 http://127.0.0.1:7890）：显式使用该代理。
    """
    proxy = os.environ.get("TELEGRAM_PROXY", "").strip()
    if proxy:
        logger.info("Telegram 网络路径: 显式代理 %s", proxy)
        request = HTTPXRequest(proxy=proxy)
        get_updates_request = HTTPXRequest(proxy=proxy, connection_pool_size=2, pool_timeout=5)
    else:
        logger.info("Telegram 网络路径: 直连（已忽略系统/环境变量代理，未设置 TELEGRAM_PROXY）")
        request = HTTPXRequest(httpx_kwargs={"trust_env": False})
        get_updates_request = HTTPXRequest(
            httpx_kwargs={"trust_env": False},
            connection_pool_size=2,
            pool_timeout=5,
        )
    return request, get_updates_request


def _probe_telegram(proxy: str) -> bool:
    """用一次性客户端做连通性探测（与 bot 相同的网络配置，但绝不碰 bot 自己的连接池）。

    注意：不能用 bot 的 HTTPXRequest 对象跑探测再交给 PTB 用——
    跨事件循环复用 httpx 连接池会触发 'Event loop is closed'。
    """
    import httpx
    if proxy:
        client = httpx.Client(proxy=proxy, timeout=8.0)
    else:
        client = httpx.Client(trust_env=False, timeout=8.0)
    with client:
        r = client.get("https://api.telegram.org/")
        return 200 <= r.status_code < 400


def wait_for_telegram():
    """启动前可达性检查：当前网络路径不通就每 15 秒重试，等网络恢复后自动放行。

    PTB 自身的 bootstrap（bot.initialize 里的 get_me）不重试网络错误，
    网络没就绪时直接让进程崩溃，所以必须在这之前挡住。
    """
    import httpx
    proxy = os.environ.get("TELEGRAM_PROXY", "").strip()
    attempt = 0
    while True:
        attempt += 1
        try:
            if _probe_telegram(proxy):
                if attempt > 1:
                    logger.info("Telegram 已可达（第 %d 次检查通过），继续启动", attempt)
                return
            raise httpx.ConnectError("probe returned non-2xx/3xx")
        except httpx.HTTPError:
            if proxy:
                logger.warning(
                    "代理 %s 连不通 Telegram（第 %d 次检查），15 秒后重试，Ctrl+C 退出。"
                    "请确认代理软件正在运行且节点可用",
                    proxy, attempt,
                )
            else:
                logger.warning(
                    "直连连不通 Telegram（第 %d 次检查）：WARP 没开？15 秒后重试，Ctrl+C 退出。"
                    "也可用 TELEGRAM_PROXY=http://127.0.0.1:端口 重启走代理",
                    attempt,
                )
            time.sleep(15)


def _enable_webhook_health_routes():
    """给 PTB 的 webhook 服务补 /healthcheck 和 / 路由（GET → 200），供 Render 等平台做健康检查。

    PTB 内置的 Tornado 服务默认只注册 /{token} 这一条 webhook 路由（且只收 POST），
    其余路径全 404。Render 的部署校验/健康检查需要一个返回 200 的端点，
    所以在起服务前把补丁注入进去。
    同时按节流间隔异步触发一次轻量的 SELECT 1，防止 Supabase 免费版因长期无查询而休眠。
    """
    import telegram.ext._updater as _updater
    from tornado.web import RequestHandler
    from core.database import ping_db

    if getattr(_updater, "_march7_health_patched", False):
        return
    _OrigApp = _updater.WebhookAppClass
    keepalive_interval = max(60, int(os.environ.get("DB_KEEPALIVE_INTERVAL_SECONDS", "3600")))
    ping_state = {"last_ping": 0.0, "in_flight": False}

    def _run_background_db_ping():
        try:
            ping_db()
        finally:
            ping_state["in_flight"] = False

    class _HealthCheckHandler(RequestHandler):
        async def get(self):
            if self.get_query_argument("db", None) == "1":
                ok = await asyncio.to_thread(ping_db)
                ping_state["last_ping"] = time.monotonic()
                if ok:
                    self.set_status(200)
                    self.write("ok (db=up)")
                else:
                    self.set_status(503)
                    self.write("degraded (db=down)")
                return

            now = time.monotonic()
            if not ping_state["in_flight"] and (now - ping_state["last_ping"]) >= keepalive_interval:
                ping_state["in_flight"] = True
                ping_state["last_ping"] = now
                asyncio.get_running_loop().run_in_executor(None, _run_background_db_ping)

            self.set_status(200)
            self.write("ok")

    class _March7WebhookApp(_OrigApp):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.add_handlers(
                r".*",
                [(r"/healthcheck", _HealthCheckHandler), (r"/$", _HealthCheckHandler)],
            )

    _updater.WebhookAppClass = _March7WebhookApp
    _updater._march7_health_patched = True


def main():
    if ":" not in TELEGRAM_TOKEN:
        logger.warning("TELEGRAM_TOKEN 格式异常，Telegram Bot 未启动。")
        return

    request, get_updates_request = build_telegram_requests()
    wait_for_telegram()  # 网络路径没就绪就先等，别带着 200 行堆栈崩给用户看
    app = (
        ApplicationBuilder()
        .token(TELEGRAM_TOKEN)
        .request(request)
        .get_updates_request(get_updates_request)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Drop bot-authored updates before any command or chat handler can respond.
    app.add_handler(TypeHandler(Update, ignore_bot_senders), group=-3)

    # 指令 Handler (必须在 MessageHandler 之前)
    app.add_handler(TypeHandler(Update, bind_notification_channel), group=-2)
    app.add_handler(TypeHandler(Update, log_incoming_update), group=-1)
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("ask", ask_cmd))
    app.add_handler(CommandHandler("reset", reset_cmd))
    app.add_handler(CommandHandler("clearcache", clearcache_cmd))
    app.add_handler(CommandHandler("memory", memory_cmd))
    app.add_handler(CommandHandler("regenerate", regenerate_cmd))
    app.add_handler(CommandHandler("state", state_cmd))
    app.add_handler(CommandHandler("resetquota", resetquota_cmd))
    app.add_handler(CommandHandler("model", model_cmd))
    app.add_handler(CommandHandler("prompt", prompt_cmd))
    app.add_handler(CallbackQueryHandler(model_callback, pattern=r"^(?:model_select:|model_api:|model_cancel|model_back|prompt_cancel|prompt_show|prompt_select:)") )
    app.add_handler(CommandHandler("setkey", set_key))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("feedstatus", feed_status_cmd))
    if channel_broadcast_enabled():
        app.add_handler(CommandHandler("tochannel", tochannel_cmd))

    # 普通聊天 Handler
    chat_filters = (filters.TEXT & (~filters.COMMAND)) | filters.PHOTO | filters.Document.IMAGE | filters.Sticker.ALL
    app.add_handler(MessageHandler(chat_filters, handle_normal_chat))
    app.add_handler(TypeHandler(Update, log_completed_update), group=99)
    app.add_error_handler(log_update_error)

    print("三月七 Bot 已就位，拍照模式开启！📷")
    webhook_url = os.environ.get("WEBHOOK_URL", "").rstrip("/")
    port = int(os.environ.get("PORT", 8080))
    if webhook_url:
        _enable_webhook_health_routes()  # 补 /healthcheck 路由，让 Render 健康检查能过
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            webhook_url=f"{webhook_url}/{TELEGRAM_TOKEN}",
            url_path=TELEGRAM_TOKEN,
        )
    else:
        # 本地开发没有设置 WEBHOOK_URL 时回退到 polling
        app.run_polling()

if __name__ == '__main__':
    main()
