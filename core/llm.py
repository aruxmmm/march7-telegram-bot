from openai import OpenAI
from google import genai
from core.state import user_model, get_state, apply_model_state_update, get_model_name
from core.memory import get_memory, get_long_memory
from core.search import (
    execute_web_search_tool,
    is_gemini_live_search_model,
    retrieve_lore_context,
)
from config import (
    GROQ_API_KEY,
    GEMINI_API_KEY,
    GROK_API_KEY,
    AGNES_API_KEY,
    TAVILY_API_KEY,
    AGNES_BASE_URL,
    OLLAMA_API_KEY,
    OLLAMA_BASE_URL,
    MODEL_LIST,
    DEFAULT_MODELS,
    user_keys,
    user_api_provider,
)
import base64
import importlib
import json
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from collections.abc import Callable, Iterable
from core.state import get_prompt_name

logger = logging.getLogger(__name__)

_STATE_MARKER = re.compile(
    r"\[\[\s*affinity\s*:\s*([+-]?\d+)\s*;\s*emotion\s*:\s*([^\]\r\n;]{1,20})\s*\]\]",
    re.IGNORECASE,
)
_STATE_MARKER_TRAILING = re.compile(r"[\s,，。.!！?？;；:：、]*$")
_EMPTY_REPLY_FALLBACK = "我刚才整理回复时卡住了，没能把答案发完整。你再问我一次好吗？"
_THINK_BLOCK = re.compile(r"\\?<think\b[^>]*>.*?(?:\\?</think\s*>|$)", re.IGNORECASE | re.DOTALL)
_THINK_TAG = re.compile(r"\\?</?think\b[^>]*>", re.IGNORECASE)
_STICKER_MARKER = re.compile(
    r"\[\[\s*sticker\s*:\s*(\d+)\s*\]\]",
    re.IGNORECASE,
)
_EXPLICIT_STICKER_REQUEST = re.compile(
    r"(?:给我|帮我|请)?\s*(?:发|发送|来)\s*(?:我)?\s*(?:一个|一张|个|张)?"
    r"\s*(?:三月七)?(?:的)?\s*(?:贴纸|表情包)"
    r"|(?:贴纸|表情包).{0,6}(?:发一个|发一张|来一个|来一张|给我)"
    r"|\b(?:send|give)\s+(?:me\s+)?(?:a\s+)?(?:sticker|sticker pack)\b",
    re.IGNORECASE,
)
_EXPLICIT_STICKER_OPT_OUT = re.compile(
    r"(?:不要|别|不用|不需要|不想要).{0,8}(?:发|发送|贴纸|表情包)"
    r"|(?:don't|do not)\s+(?:send|give me)\s+(?:a\s+)?sticker",
    re.IGNORECASE,
)


def finalize_reply(reply_text, user_id, state_baseline=None):
    """移除模型的状态标记，并在通过校验后写入用户状态。"""
    if not isinstance(reply_text, str):
        return reply_text

    # Some reasoning models leak their channel delimiters into the returned text.
    reply_text = _THINK_BLOCK.sub("", reply_text)
    reply_text = _THINK_TAG.sub("", reply_text)
    reply_text = _strip_internal_tool_markup(reply_text)
    markers = list(_STATE_MARKER.finditer(reply_text))
    trailing_marker = next(
        (
            marker
            for marker in reversed(markers)
            if _STATE_MARKER_TRAILING.fullmatch(reply_text[marker.end():])
        ),
        None,
    )
    if trailing_marker:
        affinity_delta = int(trailing_marker.group(1))
        if -10 <= affinity_delta <= 10:
            apply_model_state_update(user_id, affinity_delta, trailing_marker.group(2), state_baseline)
        # The only content after a trailing control marker is separator punctuation.
        reply_text = reply_text[:trailing_marker.start()]
    # State markers are internal control data even if malformed or misplaced.
    reply_text = _STATE_MARKER.sub("", reply_text)
    return reply_text.strip()


def _finalize_generated_reply(
    reply_text,
    user_id,
    state_baseline,
    on_sticker,
    user_input,
):
    if not isinstance(reply_text, str):
        return finalize_reply(reply_text, user_id, state_baseline)

    matches = list(_STICKER_MARKER.finditer(reply_text))
    sticker_index = next(
        (int(match.group(1)) for match in matches if 0 <= int(match.group(1)) < 16),
        None,
    )
    if isinstance(user_input, str) and _EXPLICIT_STICKER_OPT_OUT.search(user_input):
        if sticker_index is not None:
            logger.warning("Model selected a sticker despite the user's explicit opt-out")
        sticker_index = None
    elif (
        sticker_index is None
        and isinstance(user_input, str)
        and _EXPLICIT_STICKER_REQUEST.search(user_input)
    ):
        sticker_index = 15
        logger.warning(
            "Model omitted the sticker marker for an explicit request; using fallback sticker index=%s",
            sticker_index,
        )

    if matches:
        reply_text = _STICKER_MARKER.sub("", reply_text).strip()
    if sticker_index is not None and on_sticker:
        on_sticker(sticker_index)
    finalized = finalize_reply(reply_text, user_id, state_baseline)
    return finalized or _EMPTY_REPLY_FALLBACK


# 数据库支持（可选）
try:
    from core.database import get_user_api_keys, set_user_model, set_user_api_provider
    DB_AVAILABLE = True
except ImportError:
    DB_AVAILABLE = False


def _has_personal_api_key(user_id, provider) -> bool:
    if DB_AVAILABLE:
        try:
            keys = get_user_api_keys(user_id) or {}
            return provider in keys and bool(keys[provider])
        except Exception:
            pass
    keys = user_keys.get(user_id, {}) if isinstance(user_keys.get(user_id), dict) else {}
    return provider in keys and bool(keys[provider])


def _persist_auto_switched_model(user_id: int, model_key: str, provider: str) -> None:
    user_model[user_id] = model_key
    user_api_provider[user_id] = provider
    if DB_AVAILABLE:
        try:
            set_user_model(user_id, model_key)
            set_user_api_provider(user_id, provider)
        except Exception as exc:
            logger.debug("自动切换模型持久化失败: %s", exc)


# =========================
# 🔑 获取用户 API Key
# =========================
def get_api_key(user_id, provider):
    if DB_AVAILABLE:
        keys = get_user_api_keys(user_id) or {}
    else:
        keys = user_keys.get(user_id, {}) if isinstance(user_keys.get(user_id), dict) else {}

    # 优先用户 key
    if provider in keys:
        return keys[provider]

    # fallback 公共 key
    if provider == "groq":
        return GROQ_API_KEY
    elif provider == "grok":
        return GROK_API_KEY
    elif provider == "gemini":
        return GEMINI_API_KEY
    elif provider == "ollama":
        return OLLAMA_API_KEY
    elif provider == "agnes":
        return AGNES_API_KEY
    elif provider == "tavily":
        return TAVILY_API_KEY

    return None


# =========================
# 🧠 获取客户端
# =========================
def get_client(provider, api_key):
    if not api_key:
        raise ValueError(f"{provider} API Key 未配置")

    if provider == "gemini":
        return genai.Client(api_key=api_key)

    elif provider == "grok":
        return OpenAI(
            api_key=api_key,
            base_url="https://api.x.ai/v1"
        )

    elif provider == "groq":
        return OpenAI(
            api_key=api_key,
            base_url="https://api.groq.com/openai/v1"
        )

    elif provider == "ollama":
        return OpenAI(
            api_key=api_key,
            base_url=OLLAMA_BASE_URL
        )

    elif provider == "agnes":
        return OpenAI(
            api_key=api_key,
            base_url=AGNES_BASE_URL
        )

    else:
        raise ValueError(f"未知 provider: {provider}")


def _build_fallback_candidates(primary_provider, primary_model_name, user_id):
    """按配额与可用性生成回退模型列表（仅保留已配置 API Key 的候选项）。"""
    candidates = []
    if primary_provider == "gemini":
        lite_key = "gemini_2_5_flash_lite"
        lite_model = MODEL_LIST.get(lite_key, {}).get("model", "gemini-2.5-flash-lite")
        if primary_model_name != lite_model:
            candidates.append(("gemini", lite_model, lite_key, False))
    for prov, key_name in (("agnes", "agnes_fast"), ("groq", "groq_fast")):
        if prov == primary_provider:
            continue
        model_id = MODEL_LIST.get(key_name, {}).get("model")
        if model_id and get_api_key(user_id, prov):
            candidates.append((prov, model_id, key_name, False))
    return candidates


def _is_quota_error(exc: Exception) -> bool:
    err = str(exc).lower()
    return any(
        token in err
        for token in (
            "429",
            "resource_exhausted",
            "quota",
            "rate_limit",
            "rate limit",
            "insufficient_quota",
            "exceeded",
            "billing",
            "credit",
            "balance",
            "402",
        )
    )


def _handle_fallback_success(
    user_id: int,
    primary_provider: str,
    primary_model: str,
    fb_provider: str,
    fb_model: str,
    fb_model_key: str,
    primary_exc: Exception,
    on_fallback: Callable[[dict], None] | None,
) -> None:
    is_quota = _is_quota_error(primary_exc)
    has_personal = _has_personal_api_key(user_id, primary_provider)
    _persist_auto_switched_model(user_id, fb_model_key, fb_provider)
    if on_fallback:
        on_fallback(
            {
                "primary_provider": primary_provider,
                "primary_model": primary_model,
                "used_provider": fb_provider,
                "used_model": fb_model,
                "used_model_key": fb_model_key,
                "reason": "quota" if is_quota else "error",
                "has_personal_key": has_personal,
            }
        )


# =========================
# ✨ 主函数
# =========================
def generate_reply(
    user_input,
    user_id,
    use_memory=True,
    image_data=None,
    image_mime_type="image/jpeg",
    state_baseline=None,
    on_sticker: Callable[[int], None] | None = None,
    on_fallback: Callable[[dict], None] | None = None,
):
    provider, model_name, system_prompt, user_prompt = _build_reply_context(
        user_input,
        user_id,
        use_memory,
        image_data,
    )

    # ===== 4. 调用 =====
    try:
        reply_text = call_model(
            provider,
            model_name,
            user_id,
            system_prompt,
            user_prompt,
            image_data,
            image_mime_type,
        )
        return _finalize_generated_reply(
            reply_text, user_id, state_baseline, on_sticker, user_input
        )

    except Exception as e:
        # ===== fallback =====
        for fb_provider, fb_model, fb_key, fb_search in _build_fallback_candidates(
            provider, model_name, user_id
        ):
            try:
                reply_text = call_model(
                    fb_provider,
                    fb_model,
                    user_id,
                    system_prompt,
                    user_prompt,
                    image_data,
                    image_mime_type,
                    enable_live_search=fb_search,
                )
                _handle_fallback_success(
                    user_id,
                    provider,
                    model_name,
                    fb_provider,
                    fb_model,
                    fb_key,
                    e,
                    on_fallback,
                )
                return _finalize_generated_reply(
                    reply_text, user_id, state_baseline, on_sticker, user_input
                )
            except Exception:
                logger.exception(
                    "Fallback (%s/%s) failed after primary model (%s/%s) failed",
                    fb_provider,
                    fb_model,
                    provider,
                    model_name,
                )

        return handle_error(e)


def _build_reply_context(user_input, user_id, use_memory, image_data):
    # ===== 1. 状态 & 记忆 =====
    state = get_state(user_id)
    memory = get_memory(user_id) if use_memory else "（单次提问模式）"

    # 限制 memory 长度（防炸）
    if len(memory) > 2000:
        memory = memory[-2000:]

    # ===== 2. 模型配置 =====
    model_key = get_model_name(user_id)

    if model_key in DEFAULT_MODELS:
        model_key = DEFAULT_MODELS[model_key]

    fallback_key = DEFAULT_MODELS.get("fast", "gemini_fast")
    config = MODEL_LIST.get(model_key)
    # 动态 Agnes 模型键就是模型 ID；按用户数据库中保存的值即可跨重启继续使用。
    if config is None and isinstance(model_key, str) and model_key.startswith("agnes-"):
        config = {"api": "agnes", "model": model_key}
    config = config or MODEL_LIST.get(fallback_key, MODEL_LIST["gemini_fast"])

    provider = config["api"]
    model_name = config["model"]

    # ===== 3. prompt 拆分 =====
    # 根据用户选择动态加载 prompt 模块（例如 prompt.march7）
    prompt_name = get_prompt_name(user_id) if 'user_id' in locals() or True else 'march7'
    try:
        prompt_mod = importlib.import_module(f"prompt.{prompt_name}")
        system_prompt = prompt_mod.get_prompt(state, memory, "")
    except Exception:
        # 回退到默认的 march7 prompt
        try:
            prompt_mod = importlib.import_module("prompt.march7")
            system_prompt = prompt_mod.get_prompt(state, memory, "")
        except Exception as e:
            raise e
    system_prompt += (
        f"\n\n【当前日期】{_current_local_date()}（北京时间）。"
        "处理‘现在、最近、最新、今年’等问题和构造联网查询时，以这个日期为准；不要沿用训练数据中的旧年份。"
    )
    # ===== 4. 长期记忆档案（剧情进度与防剧透边界）=====
    if use_memory:
        try:
            long_memory = get_long_memory(user_id)
            if long_memory:
                system_prompt += (
                    "\n\n【长期档案（用户剧情进度、偏好与防剧透边界）】\n"
                    f"{long_memory}\n"
                    "请记住以上进度与偏好；若其中注明用户尚未游玩到某章节，严禁主动剧透后续反转。"
                )
        except Exception as exc:
            logger.debug("读取长期记忆失败，已跳过: %s", exc)

    # ===== 5. 前置 Wiki / 词库知识路由 =====
    is_default_media_prompt = bool(
        image_data and user_input in ("请描述这张图片。", "用户发来一个贴纸，请结合图案自然回应。")
    )
    if not is_default_media_prompt:
        try:
            lore_context = retrieve_lore_context(
                user_input=user_input,
                memory=memory if use_memory else "",
                user_id=user_id,
                current_provider=provider,
                current_model_name=model_name,
                get_api_key_fn=get_api_key,
                get_client_fn=get_client,
            )
            if lore_context:
                system_prompt += lore_context
        except Exception as exc:
            logger.debug("前置知识检索异常，已跳过: %s", exc)

    system_prompt += (
        "\n\n【先查清再回答】如果你发现自己不认识用户提到的名词、梗、人物、作品或事件，"
        "或者准备回答‘你说的是什么’‘我不太确定’‘我不知道’这类内容是因为你缺少相关知识，"
        "先使用当前可用的联网搜索能力查找线索，再结合上下文回答。搜索后仍无法确认，或存在多个合理指代时，"
        "再简短询问用户具体指什么。只有用户表达本身确实有歧义、搜索也无法消除时才追问；不要把模型自身没查资料当成用户表达不清。"
    )

    if image_data:
        system_prompt += (
            "\n\n【图片回复】请遵循当前角色设定的性格和说话方式来观察、描述图片，"
            "不要切换成通用的客观解说口吻。用户只发图片或只让你描述图片时，"
            "不要用‘画面中’‘图中是’‘这张照片里’等说法开头或充当句子主语，"
            "直接从具体的人、物、动作或你的即时反应说起，再自然接上一句符合角色性格的评价、反应或好奇；"
            "可以针对具体细节提问，但不要每次都问，也不要只像图像识别报告一样罗列物体。"
            "不要编造图片里看不出的信息；用户附带了问题时，优先回答问题，不要硬加闲聊。"
        )
    system_prompt += """

【表情包发送决策】
你要根据当前对话决定是否发送一张三月七表情包,不要频繁发送表情包。用户明确要求发贴纸或表情包时，必须发送一张最合适的贴纸；用户明确说不要贴纸时，不要发送。其他情况下，只有在贴纸能自然加强互动时才发送；普通问答、严肃或敏感话题、发送会显得突兀时不要发送。
若决定发送，请在正常回复后另起一行输出一个控制标记，格式必须严格为 [[sticker:N]]，N 为以下编号之一；只能选择一张：
0：拍照俏皮眨眼；1：分享糖果、温柔安慰；2：兴奋欢呼；3：拿相机害羞；
4：点赞认可；5：开心戴爱心墨镜；6：闭眼平静微笑；7：兴奋展示战利品；
8：唱歌热情回应；9：哭泣委屈；10：紧张冒汗；11：生气嘟嘴；
12：生日蛋糕庆祝；13：举相机拍照；14：疲惫犯困；15：可爱开心举手。
控制标记只供程序读取，不要解释或在回复正文中展示；若有好感度/情绪标记，sticker 标记必须放在它之前。不发送贴纸时不要输出 sticker 标记。
"""
    return provider, model_name, system_prompt, user_input


def generate_reply_stream(
    user_input,
    user_id,
    on_chunk: Callable[[str], None],
    on_reset: Callable[[], None],
    use_memory=True,
    image_data=None,
    image_mime_type="image/jpeg",
    state_baseline=None,
    on_sticker: Callable[[int], None] | None = None,
    on_fallback: Callable[[dict], None] | None = None,
) -> str:
    """Generate a reply while forwarding text chunks as the model produces them."""
    provider, model_name, system_prompt, user_prompt = _build_reply_context(
        user_input,
        user_id,
        use_memory,
        image_data,
    )

    try:
        reply_text = call_model_stream(
            provider,
            model_name,
            user_id,
            system_prompt,
            user_prompt,
            on_chunk,
            image_data,
            image_mime_type,
        )
        if not isinstance(reply_text, str):
            raise TypeError("The model returned a non-text response")
        return _finalize_generated_reply(
            reply_text, user_id, state_baseline, on_sticker, user_input
        )

    except Exception as e:
        for fb_provider, fb_model, fb_key, fb_search in _build_fallback_candidates(
            provider, model_name, user_id
        ):
            try:
                on_reset()
                reply_text = call_model_stream(
                    fb_provider,
                    fb_model,
                    user_id,
                    system_prompt,
                    user_prompt,
                    on_chunk,
                    image_data,
                    image_mime_type,
                    enable_live_search=fb_search,
                )
                if not isinstance(reply_text, str):
                    raise TypeError("The fallback model returned a non-text response")
                _handle_fallback_success(
                    user_id,
                    provider,
                    model_name,
                    fb_provider,
                    fb_model,
                    fb_key,
                    e,
                    on_fallback,
                )
                return _finalize_generated_reply(
                    reply_text, user_id, state_baseline, on_sticker, user_input
                )
            except Exception:
                logger.exception(
                    "Streaming fallback (%s/%s) failed after primary model (%s/%s) failed",
                    fb_provider,
                    fb_model,
                    provider,
                    model_name,
                )

        return handle_error(e)


def _build_gemini_args(
    model_name,
    system_prompt,
    user_prompt,
    image_data=None,
    image_mime_type="image/jpeg",
    enable_live_search=True,
):
    """构建 Gemini generate_content / generate_content_stream 所需参数。"""
    contents = system_prompt + "\n\n" + user_prompt
    if image_data:
        from google.genai import types
        contents = [
            contents,
            types.Part.from_bytes(data=image_data, mime_type=image_mime_type),
        ]

    kwargs = {"model": model_name, "contents": contents}
    if enable_live_search and is_gemini_live_search_model("gemini", model_name):
        from google.genai import types
        kwargs["config"] = types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())]
        )
    return kwargs


_OPENAI_LORE_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search_lore",
        "description": (
            "联网检索任意主题的公开网页资料，包括时效性信息、事实核查、游戏剧情和社区讨论。"
            "当回答需要最新或无法可靠确认的外部信息时调用；搜索词应保留用户问题所需的上下文。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "简洁、具体且保留上下文的网页搜索查询，可涉及任意主题。",
                }
            },
            "required": ["query"],
        },
    },
}


def _should_enable_openai_lore_tool(provider: str, user_id: int, enable_live_search: bool) -> bool:
    if not enable_live_search or provider not in ("agnes", "grok", "groq"):
        return False
    try:
        return bool(get_api_key(user_id, "tavily") or get_api_key(user_id, "gemini"))
    except Exception:
        return False


def _add_openai_search_instructions(messages: list[dict], attach_tools: bool) -> None:
    """Add tool-use policy at call time, including after automatic model fallback."""
    if not attach_tools or not messages or messages[0].get("role") != "system":
        return
    messages[0]["content"] += (
        "\n\n【本次调用可用的联网搜索工具】web_search_lore。"
        "用户明确要求上网/联网搜索、查网页或核实资料时，必须先调用该工具。"
        "即使用户没有明确说‘搜索’，只要问题涉及当前、最近、昨天、最新、尚未确定的外部事实，"
        "或回答前需要依赖可能过时的记忆猜测，也必须先调用该工具；不要只因用户没说‘上网搜’就跳过。"
        "用户提到不认识的名词、梗、人物、作品或事件时，也先搜索线索再回答。纯闲聊、稳定常识和上下文已足够的问题无需搜索。"
        "把前文对话中的版本号、日期、时间范围和主题带进查询。结果返回后，只有明确对应用户指定版本/时间的来源才能支持结论；"
        "旧版本结果不能回答新版本的问题。资料没有明确说目的地、角色或剧情时，不要根据标题、传闻或模型记忆推测补全，"
        "应说明目前查不到可靠确认。工具没有返回资料时，不要声称已经搜到或核实。"
    )


def _build_openai_kwargs(provider: str, model_name: str, messages: list, stream: bool = False, attach_tools: bool = False) -> dict:
    kwargs = {
        "model": model_name,
        "messages": messages,
        "temperature": 0.8,
    }
    if stream:
        kwargs["stream"] = True
    if provider == "groq":
        kwargs["max_tokens"] = 700
    if attach_tools:
        kwargs["tools"] = [_OPENAI_LORE_TOOL]
    return kwargs


def _latest_user_text(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(part.get("text") or "") for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
    return ""


def _preserve_explicit_version(query: str, user_text: str) -> str:
    """Keep a version explicitly named in the latest user turn in the search query."""
    version_pattern = re.compile(r"(?<![\d.])\d{1,2}\.\d{1,2}(?:\.\d+)?(?![\d.])")
    versions = version_pattern.findall(user_text or "")
    additions = [version for version in versions if version not in query]
    if additions:
        return f"{query} 用户指定版本：{'、'.join(dict.fromkeys(additions))}"
    return query


def _execute_openai_tool_calls(
    tool_calls: list[dict], user_id: int, user_text: str = ""
) -> list[dict]:
    tool_messages = []
    for tc in tool_calls:
        tc_id = tc.get("id") or "call_lore"
        func = tc.get("function") or {}
        name = func.get("name") or ""
        raw_args = func.get("arguments") or "{}"
        query = ""
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                query = str(parsed.get("query") or "").strip()
        except ValueError:
            query = str(raw_args).strip()

        if name == "web_search_lore":
            query = _preserve_explicit_version(query, user_text)
            result = execute_web_search_tool(query, user_id, get_api_key, get_client)
        else:
            result = f"未知工具：{name}"
        tool_messages.append(
            {
                "role": "tool",
                "tool_call_id": tc_id,
                "content": result,
            }
        )
    return tool_messages


def _normalize_tool_call_obj(tc) -> dict:
    if isinstance(tc, dict):
        function = tc.get("function") or {}
        return {
            "id": tc.get("id") or "call_lore",
            "type": "function",
            "function": {
                "name": function.get("name") or "",
                "arguments": function.get("arguments") or "{}",
            },
        }
    func = getattr(tc, "function", None)
    return {
        "id": getattr(tc, "id", None) or "call_lore",
        "type": "function",
        "function": {
            "name": getattr(func, "name", "") or "",
            "arguments": getattr(func, "arguments", "") or "{}",
        },
    }


_TEXT_WEB_SEARCH_CALL_RE = re.compile(
    r"<tool_call\b[^>]*>\s*<function\s*=\s*web_search_lore\b[^>]*>\s*"
    r"<parameter\s*=\s*query\b[^>]*>\s*(.*?)\s*</parameter\s*>\s*"
    r"</function\s*>\s*</tool_call\s*>",
    re.IGNORECASE | re.DOTALL,
)
_ANY_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call\b[^>]*>.*?(?:</tool_call\s*>|$)", re.IGNORECASE | re.DOTALL
)
_TOOL_MARKUP_TAG_RE = re.compile(
    r"</?(?:tool_call|function|parameter)\b[^>]*>", re.IGNORECASE
)
_TOOL_CALL_OPEN_RE = re.compile(r"<tool_call\b[^>]*>", re.IGNORECASE)
_TOOL_CALL_CLOSE_RE = re.compile(r"</tool_call\s*>", re.IGNORECASE)


def _strip_internal_tool_markup(content: str) -> str:
    """Never expose internal textual tool-call syntax as user-facing prose."""
    cleaned = _ANY_TOOL_CALL_BLOCK_RE.sub("", content or "")
    cleaned = _TOOL_MARKUP_TAG_RE.sub("", cleaned)
    return cleaned.strip()


class _ToolMarkupStreamFilter:
    """Hold possible tool-call markup between stream chunks and suppress its body."""

    _OPEN_PREFIX = "<tool_call"

    def __init__(self):
        self.pending = ""
        self.in_tool_call = False

    def feed(self, chunk: str) -> str:
        self.pending += chunk
        visible = []
        while self.pending:
            if self.in_tool_call:
                close = _TOOL_CALL_CLOSE_RE.search(self.pending)
                if close is None:
                    break
                self.pending = self.pending[close.end():]
                self.in_tool_call = False
                continue

            opening = _TOOL_CALL_OPEN_RE.search(self.pending)
            if opening is not None:
                visible.append(self.pending[:opening.start()])
                self.pending = self.pending[opening.end():]
                self.in_tool_call = True
                continue

            lower = self.pending.lower()
            held = 0
            for size in range(1, min(len(lower), len(self._OPEN_PREFIX) - 1) + 1):
                if lower.endswith(self._OPEN_PREFIX[:size]):
                    held = size
            if held:
                visible.append(self.pending[:-held])
                self.pending = self.pending[-held:]
            else:
                visible.append(self.pending)
                self.pending = ""
            break
        return "".join(visible)

    def finish(self) -> str:
        if self.in_tool_call or self.pending.lower().startswith(self._OPEN_PREFIX):
            self.pending = ""
            return ""
        remaining, self.pending = self.pending, ""
        return remaining


def _parse_text_web_search_calls(content: str) -> tuple[str, list[dict]]:
    """Accept legacy textual tool-call markup without exposing it to Telegram."""
    calls = []
    for idx, match in enumerate(_TEXT_WEB_SEARCH_CALL_RE.finditer(content or "")):
        query = match.group(1).strip()
        if not query:
            continue
        calls.append(
            {
                "id": f"call_text_search_{idx}",
                "type": "function",
                "function": {
                    "name": "web_search_lore",
                    "arguments": json.dumps({"query": query}, ensure_ascii=False),
                },
            }
        )
    cleaned = _strip_internal_tool_markup(_TEXT_WEB_SEARCH_CALL_RE.sub("", content or ""))
    return cleaned, calls


def _current_local_date() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y年%m月%d日")


def _is_tool_unsupported_error(exc: Exception) -> bool:
    err = str(exc).lower()
    return any(token in err for token in ("google_search", "search_retrieval", "tool", "tools", "function")) and (
        "unsupported" in err or "not supported" in err or "invalid" in err or "400" in err
    )


def _encode_openai_user_content(user_prompt, image_data=None, image_mime_type="image/jpeg"):
    if not image_data:
        return user_prompt
    encoded_image = base64.b64encode(image_data).decode("ascii")
    return [
        {"type": "text", "text": user_prompt},
        {
            "type": "image_url",
            "image_url": {"url": f"data:{image_mime_type};base64,{encoded_image}"},
        },
    ]


# =========================
# 🤖 调用模型
# =========================
def call_model(
    provider,
    model_name,
    user_id,
    system_prompt,
    user_prompt,
    image_data=None,
    image_mime_type="image/jpeg",
    enable_live_search=True,
):
    api_key = get_api_key(user_id, provider)
    client = get_client(provider, api_key)

    # ===== Gemini =====
    if provider == "gemini":
        kwargs = _build_gemini_args(
            model_name,
            system_prompt,
            user_prompt,
            image_data,
            image_mime_type,
            enable_live_search=enable_live_search,
        )
        try:
            response = client.models.generate_content(**kwargs)
        except Exception as exc:
            if "config" in kwargs and _is_tool_unsupported_error(exc):
                logger.warning("Gemini 模型 %s 拒绝了实时联网工具，已自动降级为无联网生成", model_name)
                kwargs.pop("config", None)
                response = client.models.generate_content(**kwargs)
            else:
                raise
        return response.text

    # ===== OpenAI 兼容协议 =====
    user_content = _encode_openai_user_content(user_prompt, image_data, image_mime_type)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    attach_tools = _should_enable_openai_lore_tool(provider, user_id, enable_live_search)
    _add_openai_search_instructions(messages, attach_tools)
    create_kwargs = _build_openai_kwargs(
        provider, model_name, messages, stream=False, attach_tools=attach_tools
    )
    try:
        response = client.chat.completions.create(**create_kwargs)
    except Exception as exc:
        if attach_tools and _is_tool_unsupported_error(exc):
            logger.warning("%s 模型 %s 不支持 tools，已降级为无工具调用", provider, model_name)
            create_kwargs.pop("tools", None)
            response = client.chat.completions.create(**create_kwargs)
        else:
            raise

    msg = response.choices[0].message
    native_tool_calls = getattr(msg, "tool_calls", None)
    message_content = getattr(msg, "content", None) or ""
    message_content, textual_calls = _parse_text_web_search_calls(message_content)
    if attach_tools and native_tool_calls:
        tool_calls = list(native_tool_calls) + textual_calls
    else:
        tool_calls = textual_calls
        if textual_calls:
            logger.warning(
                "%s returned textual search markup; executing it safely (tool schema attached=%s)",
                provider,
                attach_tools,
            )
    if tool_calls:
        for _ in range(3):
            normalized_calls = [_normalize_tool_call_obj(tc) for tc in tool_calls]
            messages.append(
                {
                    "role": "assistant",
                    "content": message_content,
                    "tool_calls": normalized_calls,
                }
            )
            messages.extend(
                _execute_openai_tool_calls(normalized_calls, user_id, _latest_user_text(messages))
            )
            followup_kwargs = _build_openai_kwargs(
                provider, model_name, messages, stream=False, attach_tools=False
            )
            response = client.chat.completions.create(**followup_kwargs)
            followup_message = response.choices[0].message
            message_content = getattr(followup_message, "content", None) or ""
            message_content, tool_calls = _parse_text_web_search_calls(message_content)
            if not tool_calls:
                return message_content or _EMPTY_REPLY_FALLBACK
            logger.warning("%s requested another textual search after tool results; continuing", provider)
        return _EMPTY_REPLY_FALLBACK

    return message_content


def call_model_stream(
    provider,
    model_name,
    user_id,
    system_prompt,
    user_prompt,
    on_chunk: Callable[[str], None],
    image_data=None,
    image_mime_type="image/jpeg",
    enable_live_search=True,
) -> str:
    api_key = get_api_key(user_id, provider)
    client = get_client(provider, api_key)

    if provider == "gemini":
        generate_content_stream = getattr(client.models, "generate_content_stream", None)
        if not callable(generate_content_stream):
            raise RuntimeError("Installed Google GenAI client does not support content streaming")
        kwargs = _build_gemini_args(
            model_name,
            system_prompt,
            user_prompt,
            image_data,
            image_mime_type,
            enable_live_search=enable_live_search,
        )
        try:
            chunks = generate_content_stream(**kwargs)
        except Exception as exc:
            if "config" in kwargs and _is_tool_unsupported_error(exc):
                logger.warning("Gemini 模型 %s 流式调用拒绝了实时联网工具，已自动降级为普通流式生成", model_name)
                kwargs.pop("config", None)
                chunks = generate_content_stream(**kwargs)
            else:
                raise
        if not isinstance(chunks, Iterable):
            raise TypeError("Google GenAI returned a non-iterable streaming response")
        parts = []
        try:
            for chunk in chunks:
                text = chunk.text
                if text:
                    parts.append(text)
                    on_chunk(text)
        except Exception as exc:
            if not parts and "config" in kwargs and _is_tool_unsupported_error(exc):
                logger.warning("Gemini 模型 %s 流式迭代拒绝了实时联网工具，已自动降级", model_name)
                kwargs.pop("config", None)
                for chunk in generate_content_stream(**kwargs):
                    text = chunk.text
                    if text:
                        parts.append(text)
                        on_chunk(text)
            else:
                raise
        return "".join(parts)

    user_content = _encode_openai_user_content(user_prompt, image_data, image_mime_type)

    chat_api = getattr(client, "chat", None)
    completions_api = getattr(chat_api, "completions", None)
    create_completion = getattr(completions_api, "create", None)
    if not callable(create_completion):
        raise RuntimeError(f"Provider {provider} does not support chat completion streaming")

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    attach_tools = _should_enable_openai_lore_tool(provider, user_id, enable_live_search)
    _add_openai_search_instructions(messages, attach_tools)
    stream_kwargs = _build_openai_kwargs(
        provider, model_name, messages, stream=True, attach_tools=attach_tools
    )
    try:
        chunks = create_completion(**stream_kwargs)
    except Exception as exc:
        if attach_tools and _is_tool_unsupported_error(exc):
            logger.warning("%s 模型 %s 流式不支持 tools，已降级为普通流式", provider, model_name)
            attach_tools = False
            stream_kwargs.pop("tools", None)
            chunks = create_completion(**stream_kwargs)
        else:
            raise
    if not isinstance(chunks, Iterable):
        raise TypeError(f"Provider {provider} returned a non-iterable streaming response")

    parts = []
    markup_filter = _ToolMarkupStreamFilter() if not attach_tools else None
    tool_calls_by_index: dict[int, dict] = {}
    for chunk in chunks:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        text = getattr(delta, "content", None)
        if isinstance(text, str) and text:
            parts.append(text)
            if markup_filter is not None:
                safe_text = markup_filter.feed(text)
                if safe_text:
                    on_chunk(safe_text)
        delta_tools = getattr(delta, "tool_calls", None)
        if attach_tools and delta_tools:
            for tc_delta in delta_tools:
                idx = getattr(tc_delta, "index", 0) or 0
                entry = tool_calls_by_index.setdefault(
                    idx,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if getattr(tc_delta, "id", None):
                    entry["id"] = tc_delta.id
                func_delta = getattr(tc_delta, "function", None)
                if func_delta:
                    if getattr(func_delta, "name", None):
                        entry["function"]["name"] += func_delta.name
                    if getattr(func_delta, "arguments", None):
                        entry["function"]["arguments"] += func_delta.arguments

    ordered_calls = [tool_calls_by_index[idx] for idx in sorted(tool_calls_by_index)]
    first_turn_content, textual_calls = _parse_text_web_search_calls("".join(parts))
    if textual_calls:
        logger.warning(
            "%s streamed textual search markup; executing it safely (tool schema attached=%s)",
            provider,
            attach_tools,
        )
        ordered_calls.extend(textual_calls)
    if markup_filter is not None:
        safe_tail = markup_filter.finish()
        if safe_tail:
            on_chunk(safe_tail)

    if ordered_calls:
        for round_index in range(3):
            for idx, tc in enumerate(ordered_calls):
                if not tc["id"]:
                    tc["id"] = f"call_lore_{round_index}_{idx}"
            messages.append(
                {
                    "role": "assistant",
                    "content": first_turn_content,
                    "tool_calls": ordered_calls,
                }
            )
            messages.extend(
                _execute_openai_tool_calls(ordered_calls, user_id, _latest_user_text(messages))
            )
            followup_kwargs = _build_openai_kwargs(
                provider, model_name, messages, stream=True, attach_tools=False
            )
            followup_chunks = create_completion(**followup_kwargs)
            followup_parts = []
            followup_filter = _ToolMarkupStreamFilter()
            for chunk in followup_chunks:
                if not chunk.choices:
                    continue
                text = getattr(chunk.choices[0].delta, "content", None)
                if isinstance(text, str) and text:
                    followup_parts.append(text)
                    safe_text = followup_filter.feed(text)
                    if safe_text:
                        on_chunk(safe_text)
            safe_tail = followup_filter.finish()
            if safe_tail:
                on_chunk(safe_tail)

            first_turn_content, ordered_calls = _parse_text_web_search_calls(
                "".join(followup_parts)
            )
            if not ordered_calls:
                return first_turn_content or _EMPTY_REPLY_FALLBACK
            logger.warning(
                "%s requested another textual search in follow-up round %s; continuing",
                provider,
                round_index + 1,
            )
        return _EMPTY_REPLY_FALLBACK

    if first_turn_content and attach_tools:
        on_chunk(first_turn_content)
    return first_turn_content


# =========================
# ❌ 错误处理
# =========================
def handle_error(e):
    err = str(e).lower()
    full = str(e)[:300]

    if "401" in err or "unauthorized" in err:
        msg = "「能量块验证失败了…检查一下 /setkey 吧！」"

    elif "403" in err:
        msg = "「这个模型本姑娘用不了呢…换一个试试？」"

    elif "429" in err or "resource_exhausted" in err or "quota" in err:
        msg = (
            "「问太多啦，当前模型公共额度暂时耗尽了…\n"
            "你可以用 /model 切换到其他可用模型，或私聊使用 /setkey 绑定自己的 API Key 获得独立额度！」"
        )

    elif "model" in err and any(
        phrase in err for phrase in ("not found", "does not exist", "unsupported", "invalid model")
    ):
        msg = "「这个模型好像不存在呢，用 /model 看看支持哪些吧！」"

    else:
        msg = "（相机卡住了…）「呜，信号不太好呢…」"

    return f"{msg}\n\n(调试信息: {full})"
