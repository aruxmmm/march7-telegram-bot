import asyncio
import logging
import pkgutil
from html import escape
import prompt
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from telegram.error import BadRequest
from core.state import get_state, user_model, user_state, get_prompt_name, set_prompt_name, get_model_name
from core.search import is_gemini_live_search_model
from core.memory import memory_db, get_memory, get_long_memory, update_memory, clear_long_memory
from config import user_keys
from config import MODEL_LIST, DEFAULT_MODELS, refresh_ollama_models
from handlers.help import help_cmd

AVAILABLE_PROMPTS = sorted([name for _, name, _ in pkgutil.iter_modules(prompt.__path__)])
logger = logging.getLogger(__name__)

# 导入数据库函数
try:
    from core.database import get_user_api_keys, set_user_api_key, set_user_api_provider
    DB_AVAILABLE = True
except ImportError:
    DB_AVAILABLE = False

# Agnes 的模型目录依 Key 动态变化；只缓存本次菜单能用的模型键。
_AGNES_DISCOVERED_MODEL_KEYS = set()


async def set_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    if update.effective_chat.type != "private":
        await update.message.reply_text("（小声）「这种私密的事情，来私聊本姑娘再说啦！万一被别人看见你的能量块（Token）怎么办！」")
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "用法错误呢～请告诉本姑娘你要配置哪个 API 的密钥：\n\n"
            "<b>Groq:</b> <code>/setkey groq gsk_xxxxxx</code>\n"
            "<b>Gemini:</b> <code>/setkey gemini AI_xxxxxx</code>\n"
            "<b>Grok (xAI):</b> <code>/setkey grok xai-xxxxxx</code>\n\n"
            "<b>Agnes AI:</b> <code>/setkey agnes your_api_key</code>\n"
            "<b>Tavily 搜索:</b> <code>/setkey tavily tvly-xxxxxx</code>\n"
            "<b>Ollama:</b> 本地服务无需 Key，请直接启动 Ollama。\n\n"
            "开拓者，可以同时配置多个哦！",
            parse_mode="HTML"
        )
        return

    api_type = context.args[0].lower()
    new_key = context.args[1]
    
    if api_type == "groq":
        if new_key.startswith("gsk_"):
            if DB_AVAILABLE:
                set_user_api_key(user_id, "groq", new_key)
            if user_id not in user_keys:
                user_keys[user_id] = {}
            if not isinstance(user_keys[user_id], dict):
                user_keys[user_id] = {}
            user_keys[user_id]["groq"] = new_key
            await update.message.reply_text("「好咧！本姑娘已经记住你的 Groq 能量块了～」")
        else:
            await update.message.reply_text("「唔...这个 Groq Key 看起来怪怪的，真的没填错吗？」")
    
    elif api_type == "gemini":
        if len(new_key) > 20:
            if DB_AVAILABLE:
                set_user_api_key(user_id, "gemini", new_key)
            if user_id not in user_keys:
                user_keys[user_id] = {}
            if not isinstance(user_keys[user_id], dict):
                user_keys[user_id] = {}
            user_keys[user_id]["gemini"] = new_key
            await update.message.reply_text("「好咧！本姑娘已经记住你的 Gemini 能量块了～」")
        else:
            await update.message.reply_text("「唔...这个 Gemini Key 看起来怪怪的，真的没填错吗？」")
    
    elif api_type == "grok":          # ← 新增 Grok 支持
        if new_key.startswith("xai-"):
            if DB_AVAILABLE:
                set_user_api_key(user_id, "grok", new_key)
            if user_id not in user_keys:
                user_keys[user_id] = {}
            if not isinstance(user_keys[user_id], dict):
                user_keys[user_id] = {}
            user_keys[user_id]["grok"] = new_key
            await update.message.reply_text("「好咧！本姑娘已经记住你的 Grok (xAI) 能量块了～ 三月七最强形态已就绪！」")
        else:
            await update.message.reply_text("「唔...这个 Grok Key 看起来怪怪的，应该是以 xai- 开头的哦～」")

    elif api_type == "agnes":
        if len(new_key) > 20:
            if DB_AVAILABLE:
                set_user_api_key(user_id, "agnes", new_key)
            if user_id not in user_keys or not isinstance(user_keys[user_id], dict):
                user_keys[user_id] = {}
            user_keys[user_id]["agnes"] = new_key
            await update.message.reply_text("「好咧！本姑娘已经记住你的 Agnes AI 能量块了～」")
        else:
            await update.message.reply_text("「这个 Agnes AI Key 好像太短了，请检查一下哦～」")

    elif api_type == "tavily":
        if new_key.startswith("tvly-") and len(new_key) > 15:
            if DB_AVAILABLE:
                set_user_api_key(user_id, "tavily", new_key)
            if user_id not in user_keys or not isinstance(user_keys[user_id], dict):
                user_keys[user_id] = {}
            user_keys[user_id]["tavily"] = new_key
            await update.message.reply_text("「Tavily 搜索钥匙绑定好啦！之后查网页就不用占 Gemini 的额度了～」")
        else:
            await update.message.reply_text("「这个 Tavily Key 格式不对哦，通常以 tvly- 开头。」")

    elif api_type == "ollama":
        await update.message.reply_text("「Ollama 是本地模型，不需要 API Key！启动 Ollama 后直接用 /model 选择就好啦～」")
    
    else:
        await update.message.reply_text("「现在支持 groq、gemini、grok、agnes、tavily 和 ollama 哦～」")


# 下面几个函数基本不变，只保留必要部分（已确认无冲突）
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("(跳到你面前，举起相机) 「咔嚓！嘿嘿，新朋友的样子记录下来啦！」")
    await help_cmd(update, context)

async def ask_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_input = " ".join(context.args)
    if not user_input:
        await update.message.reply_text("「提问也要带上内容哦，不然本姑娘猜不到呢！」")
        return
    
    from handlers.chat import _send_contextual_sticker, send_fallback_notice, stream_reply_text
    fallback_events = []
    reply_text, sticker_index = await stream_reply_text(
        update,
        context,
        user_input,
        update.message.from_user.id,
        use_memory=False,
        on_fallback=fallback_events.append,
    )
    # 模型输出属于不可信文本；不用 HTML 解析，避免 '<'、'&' 等字符导致发送失败。
    sent_message = await update.message.reply_text(f"[单次提问]\n{reply_text}")
    if update.effective_chat:
        await _send_contextual_sticker(
            context.bot,
            update.effective_chat.id,
            sent_message.message_id,
            sticker_index,
        )
        if fallback_events:
            await send_fallback_notice(
                context.bot,
                update.effective_chat.id,
                update.effective_chat.type == "private",
                fallback_events[-1],
            )

async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from core.memory import clear_memory
    user_id = update.message.from_user.id
    from handlers.chat import forget_latest_chats
    await forget_latest_chats(user_id)
    
    # 默认行为：重置记忆和状态
    if user_id in memory_db:
        memory_db[user_id] = ""
    user_state[user_id] = {"affinity": 80, "emotion": "开心"}
    if DB_AVAILABLE:
        from core.database import clear_user_memory, update_user_state
        clear_memory(user_id)
        clear_long_memory(user_id)
        update_user_state(user_id, 80, "开心")
    else:
        clear_long_memory(user_id)
    await update.message.reply_text("(清空了相册) 「呼...虽然有点舍不得，但我们要重新开始咯！」")


async def memory_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """查看当前角色对应的近期对话记忆与长期档案。"""
    user_id = update.message.from_user.id
    memory = get_memory(user_id)
    long_memory = get_long_memory(user_id)
    has_short = bool(memory and memory != "（这是本姑娘和你的新冒险！）")
    if not has_short and not long_memory:
        await update.message.reply_text("「我们还没有共同记忆呢，先聊几句吧～」")
        return

    parts = []
    if long_memory:
        parts.append(f"<b>长期档案（剧情进度与偏好）</b>\n<pre>{escape(long_memory[-1200:])}</pre>")
    if has_short:
        parts.append(f"<b>近期对话记忆</b>\n<pre>{escape(memory[-2400:])}</pre>")

    await update.message.reply_text(
        "\n\n".join(parts),
        parse_mode=ParseMode.HTML
    )


async def state_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """查看当前角色的好感度与情绪状态。"""
    user_id = update.effective_user.id
    state, current_prompt = await asyncio.gather(
        asyncio.to_thread(get_state, user_id),
        asyncio.to_thread(get_prompt_name, user_id),
    )

    await update.message.reply_text(
        f"<b>当前状态（{escape(current_prompt)}）</b>\n\n"
        f"❤️ 好感度：<code>{state.get('affinity', 80)}</code> / 200\n"
        f"🎭 当前情绪：<code>{escape(str(state.get('emotion', '开心')))}</code>",
        parse_mode=ParseMode.HTML
    )


async def resetquota_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """重置为使用公共额度"""
    user_id = update.message.from_user.id
    
    if DB_AVAILABLE:
        from core.database import reset_user_to_public_quota
        reset_user_to_public_quota(user_id)
    else:
        # 回退到内存中的操作
        from config import user_api_provider, user_keys
        if user_id in user_api_provider:
            del user_api_provider[user_id]
        if user_id in user_keys:
            del user_keys[user_id]
    await update.message.reply_text("(清空了私密配置) 「所有个人密钥已删除，现在使用公共额度啦～」")


async def clearcache_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """清空前置 Wiki/剧情百科缓存，使后续对话重新在线查询最新资料。"""
    if DB_AVAILABLE:
        from core.database import clear_lore_cache
        await asyncio.to_thread(clear_lore_cache)
    await update.message.reply_text(
        "（把小本本翻到全新的一页）「好咧！旧的剧情百科缓存已经清空啦，下次聊到新名词我会重新去查最新资料哦～」"
    )

def prettify_model_name(model_name: str) -> str:
    parts = model_name.split("-")
    formatted = []
    for part in parts:
        if part.isupper() or part.isdigit():
            formatted.append(part)
        elif part.replace('.', '', 1).isdigit():
            formatted.append(part)
        else:
            formatted.append(part.capitalize())
    return " ".join(formatted)


def _persist_model_choice(user_id: int, selected_model: str, provider: str) -> None:
    if DB_AVAILABLE:
        from core.database import set_user_model, set_user_api_provider
        set_user_model(user_id, selected_model)
        set_user_api_provider(user_id, provider)
    else:
        from config import user_api_provider
        user_api_provider[user_id] = provider


async def model_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from config import MODEL_LIST

    user_id = update.message.from_user.id

    if not context.args:
        help_text, reply_markup = await asyncio.to_thread(build_provider_menu, user_id)
        await update.message.reply_text(
            help_text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup
        )
        return

    m = context.args[0].lower()
    if m in MODEL_LIST or (m.startswith("agnes-") and "image" not in m and "video" not in m):
        MODEL_LIST.setdefault(m, {"api": "agnes", "model": m})
        user_model[user_id] = m
        api_type = MODEL_LIST[m]["api"]
        real_model = MODEL_LIST[m]["model"]
        capability = _describe_model_capability(api_type, real_model)
        await asyncio.gather(
            asyncio.to_thread(_persist_model_choice, user_id, m, api_type),
            update.message.reply_text(
                f"切换成功！本姑娘现在用 {api_type.upper()} 的 <b>{m}</b>（{real_model}）模式呢～\n"
                f"💡 联网/剧情能力：{capability}",
                parse_mode=ParseMode.HTML
            ),
        )
    else:
        await update.message.reply_text("「本姑娘还没装那个模型呢！用 /model 查看可用的哦～」")


async def prompt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """切换、查看或预览 prompt 角色"""
    user_id = update.message.from_user.id
    args = [arg.lower() for arg in context.args]

    if not args:
        help_text, reply_markup = build_prompt_menu(user_id)
        await update.message.reply_text(help_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        return

    action = args[0]
    if action in ["list", "available"]:
        available = ", ".join(AVAILABLE_PROMPTS)
        await update.message.reply_text(
            f"可用 prompt：{available}",
            parse_mode=ParseMode.HTML
        )
        return

    if action in ["show", "preview"]:
        target = args[1].lower() if len(args) > 1 else get_prompt_name(user_id)
        if target not in AVAILABLE_PROMPTS:
            available = ", ".join(AVAILABLE_PROMPTS)
            await update.message.reply_text(
                f"未知的 prompt 名称。目前支持：{available}",
                parse_mode=ParseMode.HTML
            )
            return

        try:
            mod = __import__(f"prompt.{target}", fromlist=["get_prompt"]) if target else None
            sample = mod.get_prompt({"affinity": 80, "emotion": "开心"}, "（这是本姑娘和你的新冒险！）", "你好") if mod else ""
        except Exception:
            sample = "示例不可用。"

        await update.message.reply_text(
            f"Prompt：<b>{target}</b>\n\n示例节选：\n{sample[:1000]}",
            parse_mode=ParseMode.HTML
        )
        return

    if action in AVAILABLE_PROMPTS:
        set_prompt_name(user_id, action)
        await update.message.reply_text(
            f"切换成功！当前角色为 <b>{action}</b>，记忆将被保留。",
            parse_mode=ParseMode.HTML
        )
        return

    if len(args) > 1 and args[0] in ["set", "switch"] and args[1] in AVAILABLE_PROMPTS:
        selected = args[1]
        set_prompt_name(user_id, selected)
        await update.message.reply_text(
            f"切换成功！当前角色为 <b>{selected}</b>，记忆将被保留。",
            parse_mode=ParseMode.HTML
        )
        return

    available = ", ".join(AVAILABLE_PROMPTS)
    await update.message.reply_text(
        f"命令无效。可用 prompt：{available}\n使用 /prompt <name> 切换，/prompt show 预览。",
        parse_mode=ParseMode.HTML
    )


def build_prompt_menu(user_id: int):
    current_prompt = get_prompt_name(user_id)
    help_text = (
        f"当前角色：<b>{current_prompt}</b>\n"
        "请选择要切换的角色（点击按钮即可切换）："
    )

    # 将按钮排成两列，当前角色带上 ✅ 标记
    keyboard = []
    row = []
    for name in AVAILABLE_PROMPTS:
        label = f"{name} {'✅' if name == current_prompt else ''}".strip()
        row.append(InlineKeyboardButton(label, callback_data=f"prompt_select:{name}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    # 底部操作按钮
    keyboard.append([
        InlineKeyboardButton("🔍 预览当前角色", callback_data="prompt_show"),
        InlineKeyboardButton("取消 ❌", callback_data="prompt_cancel")
    ])

    return help_text, InlineKeyboardMarkup(keyboard)


def _describe_model_capability(provider: str, model_name: str) -> str:
    if is_gemini_live_search_model(provider, model_name):
        return "实时全网搜索 + 前置 Wiki 路由 + 词条数据库缓存"
    return "前置 Wiki 路由 + 词条数据库缓存（绑定 Tavily 后可独立实时搜索）"


def build_provider_menu(user_id: int):
    current_model_key = get_model_name(user_id)
    current_real_model = DEFAULT_MODELS.get(current_model_key, current_model_key)
    fallback_key = DEFAULT_MODELS.get("fast", "gemini_fast")
    model_info = MODEL_LIST.get(current_real_model)
    if model_info is None and isinstance(current_real_model, str) and current_real_model.startswith("agnes-"):
        model_info = {"api": "agnes", "model": current_real_model}
    model_info = model_info or MODEL_LIST.get(fallback_key, MODEL_LIST["gemini_fast"])
    current_api = model_info["api"].upper()
    current_raw_model = model_info["model"]
    current_model_name = prettify_model_name(current_raw_model)
    capability_note = (
        "🌐 实时全网搜索 + 前置 Wiki 路由 + 词条缓存"
        if is_gemini_live_search_model(model_info["api"], current_raw_model)
        else "📚 前置 Wiki 路由 + 词条数据库缓存（可绑定 Tavily 独立搜索）"
    )

    help_text = (
        "请选择希望使用的 API 供应商：\n\n"
        f"当前模型：<b>{current_api} {current_model_name}</b>\n"
        f"当前能力：{capability_note}\n\n"
        "💡 <b>模型能力提示：</b>\n"
        "• <b>Gemini</b>（默认）：支持<b>实时上网</b>聊最新情报，同时自带前置 Wiki 路由与词条缓存。\n"
        "• <b>其他模型</b>（Groq / Grok / Agnes / Ollama）：配置 Tavily 搜索 Key 后可使用独立实时网页搜索；未配置时仍使用<b>前置 Wiki 路由 + 数据库缓存</b>。"
    )
    keyboard = [
        [InlineKeyboardButton("Gemini（默认 · 实时联网）", callback_data="model_api:gemini")],
        [InlineKeyboardButton("Groq（Wiki 路由 + 缓存）", callback_data="model_api:groq")],
        [InlineKeyboardButton("Grok（Wiki 路由 + 缓存）", callback_data="model_api:grok")],
        [InlineKeyboardButton("Agnes AI（Wiki 路由 + 缓存）", callback_data="model_api:agnes")],
        [InlineKeyboardButton("Ollama（本地 · Wiki 路由 + 缓存）", callback_data="model_api:ollama")],
        [InlineKeyboardButton("取消 ❌", callback_data="model_cancel")],
    ]
    return help_text, InlineKeyboardMarkup(keyboard)


def _discover_agnes_models(user_id: int):
    """读取当前用户 Agnes Key 可见的文字对话模型。"""
    from core.llm import get_api_key, get_client

    api_key = get_api_key(user_id, "agnes")
    if not api_key:
        return []
    models = get_client("agnes", api_key).models.list().data
    discovered = []
    for item in models:
        model_id = getattr(item, "id", "")
        if not model_id or any(tag in model_id.lower() for tag in ("image", "video")):
            continue
        MODEL_LIST[model_id] = {"api": "agnes", "model": model_id}
        discovered.append(model_id)
    return discovered


def build_model_menu(provider: str, user_id: int | None = None):
    if provider == "ollama":
        refresh_ollama_models()
    filtered = [k for k, v in MODEL_LIST.items() if v.get("api") == provider]
    discovery_note = ""
    if provider == "agnes" and user_id is not None:
        try:
            discovered = _discover_agnes_models(user_id)
            _AGNES_DISCOVERED_MODEL_KEYS.clear()
            _AGNES_DISCOVERED_MODEL_KEYS.update(discovered)
            filtered = discovered
            if not filtered:
                discovery_note = "\n\n这个 Key 暂时没有返回可用于文字对话的模型。"
        except Exception as exc:
            logger.warning("Agnes 模型列表获取失败: %s", type(exc).__name__)
            discovery_note = "\n\n暂时无法读取 Key 的模型列表，下面显示内置模型。"
    if not filtered:
        return None, None

    if provider == "gemini":
        provider_hint = (
            "💡 标有 🌐 的 Gemini 系列支持<b>实时全网搜索 + 前置 Wiki 路由 + 数据库缓存</b>；"
            "Gemma 系列仅使用前置 Wiki 路由与数据库缓存。"
        )
    else:
        provider_hint = (
            "💡 该系列不支持原生实时联网，但会自动使用<b>前置 Wiki 路由 + 数据库词条缓存</b>来理解游戏新剧情；"
            "需要实时全网搜索时可切换回 Gemini。"
        )

    help_text = (
        f"已选择 <b>{provider.upper()}</b>，现在请选择具体模型：\n\n"
        f"{provider_hint}{discovery_note}"
    )
    keyboard = []
    for k in filtered:
        raw_model = MODEL_LIST[k]["model"]
        label = prettify_model_name(raw_model)
        if provider == "gemini":
            badge = "🌐 " if is_gemini_live_search_model(provider, raw_model) else "📚 "
            label = f"{badge}{label}"
        keyboard.append([InlineKeyboardButton(label, callback_data=f"model_select:{k}")])
    keyboard.append([
        InlineKeyboardButton("返回 API 选择", callback_data="model_back"),
        InlineKeyboardButton("取消 ❌", callback_data="model_cancel")
    ])
    return help_text, InlineKeyboardMarkup(keyboard)


async def model_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    data = query.data or ""
    try:
        await query.answer()
    except BadRequest as exc:
        if "query is too old" not in str(exc).lower():
            raise
        if query.message:
            await query.message.reply_text("这个菜单已经过期啦，请重新发送 /model 或 /prompt。")
        return

    if data == "model_cancel":
        await query.edit_message_text("「已取消模型切换，保持当前设置不变喽～」")
        return

    if data == "model_back":
        help_text, reply_markup = await asyncio.to_thread(build_provider_menu, query.from_user.id)
        await query.edit_message_text(help_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        return

    if data.startswith("model_api:"):
        provider = data.split(":", 1)[1]
        if provider in ("ollama", "agnes"):
            help_text, reply_markup = await asyncio.to_thread(build_model_menu, provider, query.from_user.id)
        else:
            help_text, reply_markup = build_model_menu(provider)
        if help_text is None:
            await query.edit_message_text("这个 API 目前没有可选的模型了。")
            return
        await query.edit_message_text(help_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        return

    if data.startswith("model_select:"):
        selected_model = data.split(":", 1)[1]
        if selected_model not in MODEL_LIST:
            await query.edit_message_text("「这个模型好像不存在了，请重新 /model 选择一次～」")
            return

        user_id = query.from_user.id
        user_model[user_id] = selected_model
        raw_api = MODEL_LIST[selected_model]["api"]
        api_type = raw_api.upper()
        real_model = MODEL_LIST[selected_model]["model"]
        readable = prettify_model_name(real_model)
        capability = _describe_model_capability(raw_api, real_model)

        await asyncio.gather(
            asyncio.to_thread(_persist_model_choice, user_id, selected_model, raw_api),
            query.edit_message_text(
                f"切换成功！本姑娘现在用 {api_type} 的 <b>{readable}</b> 模式啦～\n"
                f"💡 联网/剧情能力：{capability}",
                parse_mode=ParseMode.HTML
            ),
        )
        return

    if data == "prompt_cancel":
        await query.edit_message_text("「已取消 prompt 选择，保持当前角色不变～」")
        return

    if data == "prompt_show":
        target = get_prompt_name(query.from_user.id)
        try:
            mod = __import__(f"prompt.{target}", fromlist=["get_prompt"]) if target else None
            sample = mod.get_prompt({"affinity": 80, "emotion": "开心"}, "（这是本姑娘和你的新冒险！）", "你好") if mod else ""
        except Exception:
            sample = "示例不可用。"

        await query.edit_message_text(
            f"Prompt：<b>{target}</b>\n\n示例节选：\n{sample[:1000]}",
            parse_mode=ParseMode.HTML
        )
        return

    if data.startswith("prompt_select:"):
        selected_prompt = data.split(":", 1)[1]
        if selected_prompt not in AVAILABLE_PROMPTS:
            await query.edit_message_text("这个 prompt 好像不存在了，请重新点击 /prompt。")
            return

        set_prompt_name(query.from_user.id, selected_prompt)
        await query.edit_message_text(
            f"切换成功！当前角色为 <b>{selected_prompt}</b>，记忆将被保留。",
            parse_mode=ParseMode.HTML
        )
        return

    await query.edit_message_text("「我听不懂这个按钮呐，重新 /model 试试吧～」")
