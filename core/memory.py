# 对话记忆存储（由数据库管理）
import logging
import re

from core.database import get_user_memory as db_get_user_memory
from core.database import append_user_memory as db_append_user_memory
from core.database import set_user_memory as db_set_user_memory
from core.database import clear_user_memory as db_clear_user_memory
from core.database import get_user_long_memory as db_get_user_long_memory
from core.database import set_user_long_memory as db_set_user_long_memory
from core.database import clear_user_long_memory as db_clear_user_long_memory
from core.state import get_prompt_name, get_model_name
from config import DEFAULT_MODELS, MODEL_LIST

logger = logging.getLogger(__name__)

# 保留这个字典用于向后兼容和缓存
memory_db = {}
long_memory_db = {}

_LONG_MEMORY_TRIGGER_RE = re.compile(
    r"(?:"
    r"主线|支线|版本|刚打完|打到|推到|过完|还没打|别剧透|不要剧透|防剧透|"
    r"第[一二三四五六七八九十\d]+章|\b[1-5]\.\d\b|"
    r"我叫|叫我|我喜欢|我最喜欢|我推|本命|XP|抽了|歪了|没抽|记住|以后记得|生日"
    r")",
    re.IGNORECASE,
)

def get_memory(user_id):
    """获取用户的对话记忆，优先从数据库读取"""
    try:
        prompt_name = get_prompt_name(user_id)
        try:
            return db_get_user_memory(user_id, prompt_name)
        except TypeError:
            # db_get_user_memory 仍保持向后兼容的旧签名
            return db_get_user_memory(user_id)
    except:
        # 降级到内存存储
        # 内存级别改为按 prompt 键保存：{(user_id, prompt): text}
        prompt_name = get_prompt_name(user_id)
        return memory_db.get((user_id, prompt_name), "（这是本姑娘和你的新冒险！）")

def update_memory(user_id, text):
    """更新用户的对话记忆"""
    try:
        prompt_name = get_prompt_name(user_id)
        db_append_user_memory(user_id, text, prompt_name)
    except TypeError:
        db_append_user_memory(user_id, text)
    except:
        # 降级到内存存储
        prompt_name = get_prompt_name(user_id)
        key = (user_id, prompt_name)
        if key not in memory_db:
            memory_db[key] = ""
        lines = memory_db[key].split('\n')[-6:]
        lines.append(text)
        memory_db[key] = "\n".join(lines)

def replace_memory_entry(user_id, old_text, new_text):
    """Replace the latest matching conversation entry without duplicating it."""
    prompt_name = get_prompt_name(user_id)
    current_memory = db_get_user_memory(user_id, prompt_name)
    placeholder = "（这是本姑娘和你的新冒险！）"
    lines = [] if current_memory == placeholder else current_memory.split("\n")
    old_lines = old_text.split("\n") if old_text else []
    new_lines = new_text.split("\n")

    match_start = None
    if old_lines:
        for start in range(len(lines) - len(old_lines), -1, -1):
            if lines[start:start + len(old_lines)] == old_lines:
                match_start = start
                break

    if match_start is None:
        lines = lines[-6:] + new_lines
    else:
        lines[match_start:match_start + len(old_lines)] = new_lines

    updated_memory = "\n".join(lines)
    db_set_user_memory(user_id, updated_memory, prompt_name)
    memory_db[(user_id, prompt_name)] = updated_memory

def clear_memory(user_id, prompt_name=None):
    """清空用户的对话记忆。可选按 prompt 清空"""
    try:
        if prompt_name:
            try:
                db_clear_user_memory(user_id, prompt_name)
            except TypeError:
                db_clear_user_memory(user_id)
        else:
            db_clear_user_memory(user_id)
    except:
        # 降级到内存存储
        if prompt_name:
            key = (user_id, prompt_name)
            if key in memory_db:
                memory_db[key] = ""
        else:
            # 清空该用户所有 prompt 的内存记录
            keys = [k for k in list(memory_db.keys()) if isinstance(k, tuple) and k[0] == user_id]
            for k in keys:
                memory_db[k] = ""


def get_long_memory(user_id) -> str:
    """获取用户的长期记忆档案（剧情进度、防剧透边界与个人偏好）。"""
    prompt_name = get_prompt_name(user_id)
    try:
        return db_get_user_long_memory(user_id, prompt_name) or ""
    except Exception:
        return long_memory_db.get((user_id, prompt_name), "")


def set_long_memory(user_id, profile_text: str):
    """保存用户的长期记忆档案。"""
    prompt_name = get_prompt_name(user_id)
    clean_text = (profile_text or "").strip()[:800]
    try:
        db_set_user_long_memory(user_id, clean_text, prompt_name)
    except Exception:
        pass
    long_memory_db[(user_id, prompt_name)] = clean_text


def clear_long_memory(user_id, prompt_name=None):
    """清空用户的长期记忆档案。"""
    try:
        db_clear_user_long_memory(user_id, prompt_name)
    except Exception:
        pass
    if prompt_name:
        long_memory_db.pop((user_id, prompt_name), None)
    else:
        for key in [k for k in list(long_memory_db.keys()) if isinstance(k, tuple) and k[0] == user_id]:
            long_memory_db.pop(key, None)


def should_extract_long_memory(user_input: str | None) -> bool:
    return bool(isinstance(user_input, str) and _LONG_MEMORY_TRIGGER_RE.search(user_input))


def maybe_update_long_memory(user_id, user_input: str, reply_text: str = "") -> str:
    """在后台提炼并更新用户的剧情进度与偏好档案（不阻塞主回复流）。"""
    if not should_extract_long_memory(user_input):
        return ""

    existing = get_long_memory(user_id)
    prompt = (
        "你是对话长期记忆整理助手。请从用户最新发言中提取值得长期保留的信息"
        "（仅限：游戏当前剧情进度、明确的防剧透边界、用户喜欢的角色/偏好/称呼）。\n"
        "要求：\n"
        "1. 与【现有档案】合并去重，若已有新进度则覆盖旧进度（例如从 3.0 更新到 3.2）。\n"
        "2. 用极简短的中文条目列出（每行一条，用 `- ` 开头，总字数不超过 400 字）。\n"
        "3. 不要记录一次性闲聊、天气或无意义废话；若本轮没有任何新长期信息，原样输出：NO_CHANGE\n\n"
        f"【现有档案】\n{existing or '（空）'}\n\n"
        f"【用户最新发言】\n{user_input.strip()}\n\n"
        f"【机器人回复摘要】\n{(reply_text or '')[:200]}"
    )

    try:
        from core.llm import get_api_key, get_client
        from core.search import _pick_router_backend

        model_key = get_model_name(user_id)
        model_key = DEFAULT_MODELS.get(model_key, model_key)
        cfg = MODEL_LIST.get(model_key, MODEL_LIST.get(DEFAULT_MODELS.get("fast", "gemini_fast"), MODEL_LIST["gemini_fast"]))
        backend = _pick_router_backend(user_id, cfg["api"], cfg["model"], get_api_key)
        if not backend:
            return existing

        provider, model_name = backend
        api_key = get_api_key(user_id, provider)
        if not api_key:
            return existing
        client = get_client(provider, api_key)

        if provider == "gemini":
            from google.genai import types

            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.1, max_output_tokens=260),
            )
            result = (resp.text or "").strip()
        else:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=260,
            )
            result = (resp.choices[0].message.content or "").strip()
    except Exception as exc:
        logger.debug("长期记忆提炼失败，保持现有档案不变: %s", exc)
        return existing

    if not result or "NO_CHANGE" in result.upper():
        return existing

    set_long_memory(user_id, result)
    return result