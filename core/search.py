from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from html import unescape
from html.parser import HTMLParser
import json
import logging
import re
import time
import urllib.parse

import httpx

from config import MODEL_LIST

logger = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_FANDOM_ZH_API = "https://honkai-star-rail.fandom.com/zh/api.php"
_MOEGIRL_BASE_URL = "https://mzh.moegirl.org.cn/"
_BWIKI_SR_API = "https://wiki.biligame.com/sr/api.php"
_HUIJI_SR_API = "https://starrail.huijiwiki.com/api.php"
_WIKIPEDIA_ZH_API = "https://zh.wikipedia.org/w/api.php"

_TRIVIAL_MESSAGE_RE = re.compile(
    r"^(?:"
    r"你好|您好|早|早安|午安|晚安|睡了|醒了|在吗|在不在|忙吗|"
    r"吃饭了吗|吃了吗|睡了吗|在干嘛|在干什么|好累|好困|抱抱|摸摸头|拍张照|"
    r"谢谢|感谢|辛苦了|好的|好呀|好哦|嗯+|哦+|啊+|哈哈+|嘿嘿+|"
    r"贴纸|表情包|发个贴纸|发张表情包|hi|hello|hey|ok|okay|thx|thanks"
    r")[!！?？~～.。…呀啦呢吧\s]*$",
    re.IGNORECASE,
)

_NON_GAME_LIVE_RE = re.compile(
    r"(?:(?:今天|明天|后天|最近)?.*?天气|天气预报|汇率|股价|股票|几点了|今日新闻|热搜|帮我翻译|翻译成|写个代码|报错|traceback)",
    re.IGNORECASE,
)

_FORCE_REFRESH_RE = re.compile(
    r"(?:再查一下|重新查|刷新.*?(?:缓存|百科|资料)|查一下最新的|刚更新)"
)

_STUB_HINT_RE = re.compile(
    r"(?:待补充|暂缺|敬请期待|尚未实装|词条尚未完善|暂无内容)"
)

_QUERY_WRAPPER_RE = re.compile(
    r"(?:是谁|是什么|是啥|怎么回事|怎么样|介绍一下|介绍下|科普一下|了解一下|呢|啊|呀|吗|[?？!！。.~～\s])+$"
)

_PLOT_HINT_RE = re.compile(
    r"(?:剧情|故事|主线|支线|反转|结局|身世|剧透|发生了什么|怎么回事|为什么)"
)

_COMMUNITY_HINT_RE = re.compile(
    r"(?:社区|论坛|贴吧|nga|b站|米游社|评价|风评|大家怎么|玩家|吐槽|热议|前瞻|pv|实机|刚出|最新|新版本|4\.\d)",
    re.IGNORECASE,
)

_PLOT_CAUSAL_RE = re.compile(
    r"(?:为什么|为啥|怎么会|最后|到底|结局|反转|发生了什么|变成|成为|背叛|死了|复活|真正目的|什么关系)"
)

_SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>",
    re.IGNORECASE | re.DOTALL,
)
_SUP_TOC_RE = re.compile(
    r"<(?:sup|div)[^>]*(?:id=[\"']toc[\"']|class=[\"'][^\"']*(?:toc|reference|navbox)[^\"']*[\"'])[^>]*>.*?</(?:sup|div)>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

_BWIKI_BOILERPLATE_PATTERNS = (
    re.compile(r"^编\s*刷\s*历\s*短\s*阅\s*"),
    re.compile(r"首页\s*>\s*星海纪闻\s*>\s*\S+\s*"),
    re.compile(r"如果是第一次来，按\"Ctrl\+D\".*?修改页面内容。\s*"),
    re.compile(r"「这片银河，容得下任何可能性。」\s*社区\s*"),
    re.compile(r"需要更多\s*关于此页面的信息！.*?未指定原因\s*"),
    re.compile(r"概览\s*战斗\s*故事\s*语音\s*对话\s*媒体\s*"),
    re.compile(r"愿此行，终抵群星。.*?萌娘百科祝各位开拓者在本站度过愉快的时光！\s*"),
    re.compile(r"游戏数据或信息的著作权属于上海米哈游.*?仅以介绍为目的引用，请勿作他用。\s*"),
)

_MAX_SUMMARY_CHARS = 850
_MAX_SECTION_STORE_CHARS = 800
_MAX_STORED_SECTIONS = 15
_MAX_TOTAL_CONTEXT_CHARS = 2100
_FULL_CACHE_TTL_HOURS = 168
_STUB_CACHE_TTL_HOURS = 6
_WIKI_HTTP_TIMEOUT = 3.0
_TOTAL_LOOKUP_TIMEOUT = 9.0

_SKIP_TAGS = {"script", "style", "noscript", "sup", "nav"}
_SKIP_CLASS_TOKENS = (
    "toc",
    "navbox",
    "mw-editsection",
    "page-header",
    "fandom-community-header",
    "reference",
    "noprint",
    "mw-jump-link",
)
_IGNORED_SECTION_TITLES = {
    "目录",
    "导航",
    "画廊",
    "媒体",
    "注释",
    "参考资料",
    "参考",
    "外部链接",
    "注释与参考",
}
_HIGH_VALUE_SECTION_HINTS = (
    "故事",
    "剧情",
    "简介",
    "介绍",
    "概览",
    "历史",
    "背景",
    "任务",
    "活动",
    "命途",
    "设定",
    "关系",
    "身份",
    "经历",
)
_LOW_VALUE_SECTION_HINTS = (
    "配音",
    "光锥",
    "突破",
    "技能",
    "行迹",
    "星魂",
    "词源",
    "琐事",
    "更新历史",
    "版本",
    "语音",
    "材料",
)
_HEADING_EDIT_SUFFIX_RE = re.compile(r"(?:\[\s*(?:编辑|edit)?\s*\])+$", re.IGNORECASE)
_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

try:
    from core.database import get_lore_cache, list_lore_cache_entries, set_lore_cache
    _LORE_DB_AVAILABLE = True
except ImportError:
    _LORE_DB_AVAILABLE = False

    def get_lore_cache(query_key: str, max_age_hours: int = 168):
        return None

    def list_lore_cache_entries(limit: int = 100, max_age_hours: int = 168):
        return []

    def set_lore_cache(query_key: str, summary: str, source: str = ""):
        return None


def is_gemini_live_search_model(provider: str | None, model_name: str | None) -> bool:
    """判断模型是否支持 Gemini 原生 Google Search 实时联网。"""
    return (provider or "").lower() == "gemini" and str(model_name or "").startswith("gemini-")


def _should_skip_routing(
    user_input: str | None,
    current_provider: str = "",
    current_model_name: str = "",
) -> bool:
    if not isinstance(user_input, str):
        return True
    stripped = user_input.strip()
    if len(stripped) < 3:
        return True
    if _TRIVIAL_MESSAGE_RE.match(stripped):
        return True
    if is_gemini_live_search_model(current_provider, current_model_name) and _NON_GAME_LIVE_RE.search(stripped):
        return True
    return False


def _is_force_refresh_requested(user_input: str | None) -> bool:
    return bool(isinstance(user_input, str) and _FORCE_REFRESH_RE.search(user_input))


def _is_stub_summary(text: str) -> bool:
    stripped = (text or "").strip()
    return len(stripped) < 45 or bool(_STUB_HINT_RE.search(stripped))


def _match_exact_cached_lore(
    user_input: str,
    prefer_story: bool,
) -> dict | None:
    """对“白厄是谁？”这类直接问已缓存词条的短消息走 0ms 缓存快路径，免去路由模型调用。"""
    if not _LORE_DB_AVAILABLE or not isinstance(user_input, str):
        return None
    candidate = _QUERY_WRAPPER_RE.sub("", user_input.strip()).strip().lower()
    if len(candidate) < 2:
        return None
    try:
        entries = list_lore_cache_entries(limit=100, max_age_hours=_FULL_CACHE_TTL_HOURS)
    except Exception:
        return None

    for item in entries:
        qkey = item.get("query_key", "")
        _, _, cached_term = qkey.partition(":")
        if cached_term and cached_term == candidate:
            rendered = _render_lore_summary(item.get("summary", ""), user_input, cached_term, prefer_story)
            if rendered and not _is_stub_summary(rendered):
                return {
                    "term": cached_term,
                    "summary": rendered,
                    "source": f"{item.get('source', '')}（缓存快路径）".strip(),
                }
    return None


def _normalize_cache_key(game: str, term: str) -> str:
    clean_game = re.sub(r"\s+", " ", (game or "通用").strip().lower())
    clean_term = re.sub(r"\s+", " ", (term or "").strip().lower())
    return f"{clean_game}:{clean_term}"


def _clean_text_chunk(text: str) -> str:
    cleaned = _SPACE_RE.sub(" ", unescape(text or "")).strip()
    for pattern in _BWIKI_BOILERPLATE_PATTERNS:
        cleaned = pattern.sub("", cleaned).strip()
    return cleaned


class _WikiSectionParser(HTMLParser):
    """按 HTML 标题拆分 Wiki 正文并剔除目录、导航框和引用角标。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._skip_stack: list[bool] = []
        self._aside_depth = 0
        self._heading_level: int | None = None
        self._heading_buf: list[str] = []
        self._heading_path: dict[int, str] = {}
        self._current_title = "概览"
        self._text_buf: list[str] = []
        self._infobox_buf: list[str] = []
        self.sections: list[dict[str, str]] = []

    def _should_skip_element(self, tag: str, attrs_dict: dict[str, str]) -> bool:
        if tag in _SKIP_TAGS:
            return True
        elem_id = (attrs_dict.get("id") or "").lower()
        if elem_id == "toc":
            return True
        classes = (attrs_dict.get("class") or "").lower().split()
        return any(
            token in cls for cls in classes for token in _SKIP_CLASS_TOKENS
        )

    def _flush_current_section(self):
        body = _clean_text_chunk(" ".join(self._text_buf))
        self._text_buf.clear()
        title = _HEADING_EDIT_SUFFIX_RE.sub("", _clean_text_chunk(self._current_title)).strip() or "概览"
        if len(body) >= 20 and title not in _IGNORED_SECTION_TITLES:
            self.sections.append({"title": title, "text": body})

    def handle_starttag(self, tag: str, attrs):
        tag = tag.lower()
        attrs_dict = {k.lower(): (v or "") for k, v in attrs}
        skip_this = self._skip_depth > 0 or self._should_skip_element(tag, attrs_dict)
        self._skip_stack.append(skip_this)
        if skip_this:
            self._skip_depth += 1
            return

        if tag == "aside":
            self._aside_depth += 1
            return

        if tag in ("h1", "h2", "h3", "h4"):
            self._heading_level = int(tag[1])
            self._heading_buf.clear()
            return

        if tag in ("p", "br", "li", "tr", "div"):
            target = self._infobox_buf if self._aside_depth > 0 else self._text_buf
            target.append(" ")

    def handle_endtag(self, tag: str):
        tag = tag.lower()
        if self._skip_stack:
            was_skipped = self._skip_stack.pop()
            if was_skipped:
                self._skip_depth = max(0, self._skip_depth - 1)
                return

        if tag == "aside":
            if self._aside_depth > 0:
                self._aside_depth -= 1
                if self._aside_depth == 0:
                    info_text = _clean_text_chunk(" ".join(self._infobox_buf))
                    self._infobox_buf.clear()
                    if len(info_text) >= 15:
                        self.sections.append({"title": "概览信息", "text": info_text})
            return

        if self._heading_level is not None and tag == f"h{self._heading_level}":
            heading_text = _HEADING_EDIT_SUFFIX_RE.sub(
                "", _clean_text_chunk("".join(self._heading_buf))
            ).strip()
            level = self._heading_level
            self._heading_level = None
            self._heading_buf.clear()
            if heading_text:
                self._flush_current_section()
                self._heading_path[level] = heading_text
                for deeper in [lvl for lvl in self._heading_path if lvl > level]:
                    del self._heading_path[deeper]
                ordered = [self._heading_path[lvl] for lvl in sorted(self._heading_path)]
                self._current_title = " > ".join(ordered[-2:])

    def handle_data(self, data: str):
        if self._skip_depth > 0:
            return
        if self._heading_level is not None:
            self._heading_buf.append(data)
        elif self._aside_depth > 0:
            self._infobox_buf.append(data)
        else:
            self._text_buf.append(data)

    def finalize(self) -> list[dict[str, str]]:
        self._flush_current_section()
        return self.sections


def _parse_wiki_sections(raw_html: str) -> list[dict[str, str]]:
    if not raw_html:
        return []
    parser = _WikiSectionParser()
    parser.feed(raw_html)
    parser.close()
    sections = parser.finalize()
    if sections:
        return sections
    fallback = _clean_wiki_html(raw_html)
    return [{"title": "概览", "text": fallback}] if fallback else []


def _extract_query_tokens(user_input: str, term: str) -> set[str]:
    tokens: set[str] = set()
    for source in (user_input or "", term or ""):
        for match in _ALNUM_TOKEN_RE.findall(source.lower()):
            tokens.add(match)
        for run in _CJK_RUN_RE.findall(source):
            tokens.add(run)
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def _trim_at_sentence_boundary(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    window = text[: limit - 1]
    for sep in ("。", "！", "？", "；", ". "):
        pos = window.rfind(sep)
        if pos >= int(limit * 0.5):
            return window[: pos + len(sep)].strip()
    return window.rstrip() + "…"


def _score_wiki_section(
    section: dict[str, str],
    tokens: set[str],
    user_input: str,
    prefer_story: bool,
) -> float:
    title = section.get("title", "")
    body = section.get("text", "")
    title_lower = title.lower()
    body_lower = body.lower()

    title_hits = sum(1 for tok in tokens if tok in title_lower)
    body_hits = sum(1 for tok in tokens if tok in body_lower)
    score = title_hits * 4.0 + min(body_hits, 10) * 1.2

    if prefer_story and any(hint in title for hint in _HIGH_VALUE_SECTION_HINTS):
        score += 3.5
    elif title in ("概览信息", "概览", "简介", "介绍"):
        score += 1.5

    user_lower = (user_input or "").lower()
    if any(hint in title for hint in _LOW_VALUE_SECTION_HINTS) and not any(
        hint in user_lower for hint in _LOW_VALUE_SECTION_HINTS
    ):
        score -= 4.0

    return score


def _select_relevant_sections(
    sections: list[dict[str, str]],
    user_input: str,
    term: str,
    prefer_story: bool,
    max_chars: int = _MAX_SUMMARY_CHARS,
) -> str:
    if not sections:
        return ""

    tokens = _extract_query_tokens(user_input, term)
    selected: list[dict[str, str]] = []
    used_indices: set[int] = set()

    # 优先保留一段简明概览（如果有）
    overview_idx = next(
        (
            i
            for i, sec in enumerate(sections)
            if sec.get("title") in ("概览信息", "概览", "简介", "介绍")
        ),
        None,
    )
    if overview_idx is not None:
        used_indices.add(overview_idx)
        selected.append(sections[overview_idx])

    ranked = sorted(
        ((i, _score_wiki_section(sec, tokens, user_input, prefer_story)) for i, sec in enumerate(sections)),
        key=lambda item: item[1],
        reverse=True,
    )
    for idx, _ in ranked:
        if idx in used_indices:
            continue
        selected.append(sections[idx])
        used_indices.add(idx)
        if len(selected) >= 3:
            break

    parts: list[str] = []
    remaining = max_chars
    for i, sec in enumerate(selected):
        if remaining < 60:
            break
        per_cap = 220 if (i == 0 and sec.get("title") in ("概览信息", "概览")) else min(360, remaining)
        snippet = _trim_at_sentence_boundary(sec["text"], min(per_cap, remaining))
        chunk = f"[{sec['title']}] {snippet}"
        parts.append(chunk)
        remaining -= len(chunk) + 2

    return "\n  ".join(parts)


def _serialize_lore_sections(sections: list[dict[str, str]]) -> str:
    compact = [
        {
            "title": sec["title"][:40],
            "text": _trim_at_sentence_boundary(sec["text"], _MAX_SECTION_STORE_CHARS),
        }
        for sec in sections[:_MAX_STORED_SECTIONS]
        if sec.get("text")
    ]
    return json.dumps({"v": 1, "sections": compact}, ensure_ascii=False)


def _render_lore_summary(raw_summary: str, user_input: str, term: str, prefer_story: bool) -> str:
    if not raw_summary:
        return ""
    stripped = raw_summary.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
            sections = payload.get("sections") if isinstance(payload, dict) else None
            if isinstance(sections, list) and sections:
                return _select_relevant_sections(sections, user_input, term, prefer_story)
        except ValueError:
            pass
    return _trim_at_sentence_boundary(stripped, _MAX_SUMMARY_CHARS)


def _clean_wiki_html(raw_html: str, max_chars: int = _MAX_SUMMARY_CHARS) -> str:
    if not raw_html:
        return ""
    text = _SCRIPT_STYLE_RE.sub(" ", raw_html)
    text = _SUP_TOC_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = _clean_text_chunk(text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _extract_json_object(raw_text: str) -> dict | None:
    if not isinstance(raw_text, str):
        return None
    cleaned = _CODE_FENCE_RE.sub("", raw_text.strip())
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _pick_router_backend(
    user_id: int,
    current_provider: str,
    current_model_name: str,
    get_api_key_fn,
) -> tuple[str, str] | None:
    candidates = [
        ("gemini", MODEL_LIST.get("gemini_2_5_flash_lite", {}).get("model", "gemini-2.5-flash-lite")),
        ("gemini", MODEL_LIST.get("gemini_fast", {}).get("model", "gemini-2.5-flash")),
        ("groq", MODEL_LIST.get("groq_fast", {}).get("model", "qwen/qwen3.8-27b")),
        ("agnes", MODEL_LIST.get("agnes_fast", {}).get("model", "agnes-2.5-flash")),
        (current_provider, current_model_name),
    ]
    seen = set()
    for provider, model_name in candidates:
        if not provider or not model_name or (provider, model_name) in seen:
            continue
        seen.add((provider, model_name))
        try:
            if get_api_key_fn(user_id, provider):
                return provider, model_name
        except Exception as exc:
            logger.debug("前置路由读取 %s API Key 失败，跳过该候选: %s", provider, exc)
    return None


def _normalize_game_name(game: str | None) -> str:
    raw = (game or "").strip()
    lowered = raw.lower()
    if not raw or any(k in lowered for k in ("崩坏", "星穹", "崩铁", "星铁", "star rail", "hsr")):
        if "3rd" in lowered or "崩坏3" in lowered or "星穹" in lowered or "崩铁" in lowered or "星铁" in lowered or "star rail" in lowered or "hsr" in lowered:
            return "崩坏：星穹铁道"
        if raw == "崩坏":
            return "崩坏：星穹铁道"
    return raw or "崩坏：星穹铁道"


def route_lore_plan(
    user_input: str,
    memory: str,
    user_id: int,
    current_provider: str,
    current_model_name: str,
    get_api_key_fn,
    get_client_fn,
) -> dict:
    """双轨前置路由：区分实体百科查询 (entity) 与剧情事件检索 (plot_event)。"""
    empty_plan = {"intent": "entity", "game": "", "entities": [], "event_query": ""}
    if _should_skip_routing(user_input, current_provider, current_model_name):
        return empty_plan

    backend = _pick_router_backend(user_id, current_provider, current_model_name, get_api_key_fn)
    if not backend:
        return empty_plan

    provider, model_name = backend
    api_key = get_api_key_fn(user_id, provider)
    if not api_key:
        return empty_plan

    recent_memory = (memory or "").strip()[-600:]
    router_prompt = (
        "你是对话前置知识路由器。请判断用户最新消息是否涉及需要查阅资料才能准确理解的游戏剧情、专有名词、角色、地点、势力、版本活动或梗。\n"
        "普通日常闲聊、问候、情绪倾诉、要求发贴纸/拍照、无需外部知识就能接上的对话，一律返回 need_search=false。\n"
        "如果需要检索，请区分两种意图：\n"
        "- \"entity\"：单纯询问某个人物/名词/地点是什么（例如“白厄是谁”“二相乐园是什么”）。\n"
        "- \"plot_event\"：询问剧情因果、为什么、最后发生了什么、结局反转、人物关系变化（例如“最后阿哈为什么要让归寂变成星神”）。\n"
        "字段要求：\n"
        "1. entities：提取 1~3 个适合查 Wiki 的简短专有名词（如 [\"阿哈\", \"归寂\"]）。\n"
        "2. event_query：当 intent 为 \"plot_event\" 时，生成 1 条适合直接上搜索引擎/社区搜最新剧情的完整短句（带游戏名、核心角色和事件因果，如 \"崩坏星穹铁道 二相乐园 阿哈 归寂 成为星神 剧情解析\"）；entity 模式留空 \"\"。\n"
        "3. game：属于《崩坏：星穹铁道》（含二相乐园、翁法罗斯、星神、阿哈、归寂、绝灭大君等）必须填 \"崩坏：星穹铁道\"（不要写成“崩坏：星穹3rd”）；其他游戏填对应游戏名；否则填 \"通用\"。\n"
        "仅输出合法 JSON：\n"
        '{"need_search": true/false, "intent": "entity/plot_event", "game": "崩坏：星穹铁道", "entities": ["词条1"], "event_query": "..."}\n\n'
        f"【最近对话片段】\n{recent_memory or '（无）'}\n\n"
        f"【用户最新消息】\n{user_input.strip()}"
    )

    try:
        client = get_client_fn(provider, api_key)
        if provider == "gemini":
            from google.genai import types

            response = client.models.generate_content(
                model=model_name,
                contents=router_prompt,
                config=types.GenerateContentConfig(temperature=0.1, max_output_tokens=220),
            )
            raw_text = response.text or ""
        else:
            response = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": router_prompt}],
                temperature=0.1,
                max_tokens=220,
            )
            raw_text = response.choices[0].message.content or ""
    except Exception as exc:
        logger.debug("前置路由判断失败，已降级跳过: %s", exc)
        return empty_plan

    parsed = _extract_json_object(raw_text)
    if not parsed or not parsed.get("need_search"):
        return empty_plan

    game = _normalize_game_name(str(parsed.get("game") or "崩坏：星穹铁道"))
    raw_entities = parsed.get("entities")
    if not isinstance(raw_entities, list):
        raw_entities = parsed.get("queries")
    if not isinstance(raw_entities, list):
        raw_entities = []

    entities: list[str] = []
    seen_terms = set()
    for item in raw_entities:
        term = re.sub(r"\s+", " ", str(item or "").strip())
        if len(term) < 2 or term.lower() in seen_terms:
            continue
        seen_terms.add(term.lower())
        entities.append(term)
        if len(entities) >= 3:
            break

    intent = str(parsed.get("intent") or "entity").strip().lower()
    event_query = re.sub(r"\s+", " ", str(parsed.get("event_query") or "").strip())
    if _PLOT_CAUSAL_RE.search(user_input or "") and (entities or event_query):
        intent = "plot_event"
    if intent == "plot_event" and not event_query and (entities or user_input):
        prefix = "" if game == "通用" else f"{game} "
        event_query = f"{prefix}{' '.join(entities)} {user_input.strip()[:50]}".strip()

    if not entities and not event_query:
        return empty_plan

    return {
        "intent": intent if intent in ("entity", "plot_event") else "entity",
        "game": game,
        "entities": entities,
        "event_query": event_query,
    }


def route_lore_queries(
    user_input: str,
    memory: str,
    user_id: int,
    current_provider: str,
    current_model_name: str,
    get_api_key_fn,
    get_client_fn,
) -> tuple[str, list[str]]:
    """兼容旧接口：返回 (game, entity_queries)。"""
    plan = route_lore_plan(
        user_input,
        memory,
        user_id,
        current_provider,
        current_model_name,
        get_api_key_fn,
        get_client_fn,
    )
    return plan["game"], plan["entities"]


def _fetch_mediawiki_parse(
    client: httpx.Client,
    api_url: str,
    page_title: str,
) -> list[dict[str, str]]:
    response = client.get(
        api_url,
        params={
            "action": "parse",
            "page": page_title,
            "prop": "text",
            "redirects": "1",
            "format": "json",
            "utf8": "1",
        },
    )
    response.raise_for_status()
    payload = response.json()
    raw_html = payload.get("parse", {}).get("text", {}).get("*", "")
    return _parse_wiki_sections(raw_html)


def _is_title_relevant(term: str, title: str) -> bool:
    clean_term = re.sub(r"\s+", "", (term or "").lower())
    clean_title = re.sub(r"\s+", "", (title or "").lower())
    base_title = re.sub(r"/(?:故事|剧情|语音|战斗|媒体)$", "", clean_title)
    if not clean_term or not base_title:
        return False
    if clean_term in base_title or base_title in clean_term:
        return True
    term_tokens = _extract_query_tokens("", term)
    title_tokens = _extract_query_tokens("", base_title)
    if not term_tokens or not title_tokens:
        return False
    overlap = term_tokens & title_tokens
    return len(overlap) >= max(2, len(term_tokens) // 2 + 1)


def _search_fandom_hsr(
    term: str,
    client: httpx.Client,
    prefer_story: bool = False,
) -> tuple[list[dict[str, str]], str]:
    response = client.get(
        _FANDOM_ZH_API,
        params={
            "action": "query",
            "list": "search",
            "srsearch": term,
            "srlimit": "4",
            "format": "json",
            "utf8": "1",
        },
    )
    response.raise_for_status()
    hits = response.json().get("query", {}).get("search", [])
    if not hits:
        return [], ""

    titles = [
        item.get("title", "")
        for item in hits
        if item.get("title") and _is_title_relevant(term, item.get("title", ""))
    ]
    if not titles:
        return [], ""

    chosen_title = titles[0]
    story_title = (
        next((t for t in titles if t.endswith("/故事") or t.endswith("/剧情")), None)
        if prefer_story
        else None
    )
    if story_title:
        chosen_title = story_title

    sections = _fetch_mediawiki_parse(client, _FANDOM_ZH_API, chosen_title)
    if not sections and chosen_title != titles[0]:
        sections = _fetch_mediawiki_parse(client, _FANDOM_ZH_API, titles[0])
        chosen_title = titles[0]

    return (sections, f"Fandom Wiki:{chosen_title}") if sections else ([], "")


def _search_moegirl_zh(term: str, client: httpx.Client) -> tuple[list[dict[str, str]], str]:
    clean_term = (term or "").strip()
    if not clean_term:
        return [], ""
    url = _MOEGIRL_BASE_URL + urllib.parse.quote(clean_term)
    response = client.get(url)
    if response.status_code != 200:
        return [], ""
    html = response.text or ""
    if not html or "本页面目前没有内容" in html or "此页面目前没有文本" in html:
        return [], ""

    # 截取正文章节容器避免页面外壳菜单干扰
    body_start = html.find('id="mw-content-text"')
    if body_start != -1:
        html = html[body_start:]
    footer_pos = html.find('class="printfooter"')
    if footer_pos != -1:
        html = html[:footer_pos]

    sections = [
        sec
        for sec in _parse_wiki_sections(html)
        if not (sec.get("title") == "概览" and "萌娘百科" in sec.get("text", "") and len(sec.get("text", "")) < 180)
    ]
    return (sections, f"萌娘百科:{clean_term}") if sections else ([], "")


def _search_bwiki_hsr(term: str, client: httpx.Client) -> tuple[list[dict[str, str]], str]:
    response = client.get(
        _BWIKI_SR_API,
        params={"action": "opensearch", "search": term, "limit": "3", "format": "json"},
    )
    response.raise_for_status()
    payload = response.json()
    titles = payload[1] if isinstance(payload, list) and len(payload) > 1 and isinstance(payload[1], list) else []
    relevant_titles = [t for t in titles if _is_title_relevant(term, t)]
    if not relevant_titles:
        return [], ""

    chosen_title = relevant_titles[0]
    sections = _fetch_mediawiki_parse(client, _BWIKI_SR_API, chosen_title)
    filtered = [
        sec
        for sec in sections
        if "本页面内容待补充完善" not in sec.get("text", "")
        and not (
            sec.get("text", "").startswith("星海纪闻")
            and "编年史导航" in sec.get("text", "")
            and len(sec.get("text", "")) < 260
        )
    ]
    return (filtered, f"BWIKI:{chosen_title}") if filtered else ([], "")


def _search_huiji_hsr(term: str, client: httpx.Client) -> tuple[list[dict[str, str]], str]:
    response = client.get(
        _HUIJI_SR_API,
        params={
            "action": "query",
            "list": "search",
            "srsearch": term,
            "srlimit": "3",
            "format": "json",
            "utf8": "1",
        },
    )
    response.raise_for_status()
    hits = response.json().get("query", {}).get("search", [])
    relevant_titles = [
        item.get("title", "")
        for item in hits
        if item.get("title") and _is_title_relevant(term, item.get("title", ""))
    ]
    if not relevant_titles:
        return [], ""
    chosen_title = relevant_titles[0]
    sections = _fetch_mediawiki_parse(client, _HUIJI_SR_API, chosen_title)
    return (sections, f"灰机Wiki:{chosen_title}") if sections else ([], "")


def _search_wikipedia_zh(term: str, client: httpx.Client) -> tuple[list[dict[str, str]], str]:
    response = client.get(
        _WIKIPEDIA_ZH_API,
        params={
            "action": "query",
            "list": "search",
            "srsearch": term,
            "srlimit": "3",
            "format": "json",
            "utf8": "1",
        },
    )
    response.raise_for_status()
    hits = response.json().get("query", {}).get("search", [])
    relevant_titles = [
        item.get("title", "")
        for item in hits
        if item.get("title") and _is_title_relevant(term, item.get("title", ""))
    ]
    if not relevant_titles:
        return [], ""

    title = relevant_titles[0]

    extract_resp = client.get(
        _WIKIPEDIA_ZH_API,
        params={
            "action": "query",
            "prop": "extracts",
            "exintro": "1",
            "explaintext": "1",
            "redirects": "1",
            "titles": title,
            "format": "json",
            "utf8": "1",
        },
    )
    extract_resp.raise_for_status()
    pages = extract_resp.json().get("query", {}).get("pages", {})
    for page in pages.values():
        extract = _SPACE_RE.sub(" ", str(page.get("extract") or "")).strip()
        if extract:
            return [{"title": "维基百科简介", "text": extract}], f"维基百科:{title}"
    return [], ""


def _fallback_gemini_web_search(
    game: str,
    term: str,
    user_id: int,
    get_api_key_fn,
    get_client_fn,
    prefer_community: bool = False,
) -> tuple[str, str]:
    """当 Wiki 未收录或需要社区最新讨论时，借用 Gemini Google Search 检索社区与全网信息并入库。"""
    gemini_key = get_api_key_fn(user_id, "gemini")
    if not gemini_key:
        return "", ""

    try:
        from google.genai import types

        client = get_client_fn("gemini", gemini_key)
        model_name = MODEL_LIST.get("gemini_2_5_flash_lite", {}).get("model", "gemini-2.5-flash-lite")
        if game and game != "通用":
            if prefer_community:
                prompt = (
                    f"请联网检索《{game}》中关于「{term}」的官方设定以及米游社、B站、NGA、贴吧等玩家社区最新剧情讨论、梗和热议观点"
                    "（320字以内，重点提炼最新剧情脉络与社区共识，只要客观信息，不要寒暄）："
                )
            else:
                prompt = (
                    f"请联网检索并总结「{game}」中「{term}」的核心设定、身份或最新剧情要点"
                    "（若百科未收录，请参考米游社、B站、NGA等玩家社区讨论，300字以内，只要客观事实）："
                )
        else:
            prompt = f"请联网总结「{term}」的核心含义、近期讨论或最新背景（280字以内，只要客观事实）："
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.2,
                max_output_tokens=380,
            ),
        )
        summary = _SPACE_RE.sub(" ", (response.text or "")).strip()
        if len(summary) > _MAX_SUMMARY_CHARS:
            summary = _trim_at_sentence_boundary(summary, _MAX_SUMMARY_CHARS)
        source_label = "社区与全网实时检索" if prefer_community else "Google实时检索"
        return (summary, source_label) if summary else ("", "")
    except Exception as exc:
        logger.debug("Gemini 后台检索兜底失败: %s", exc)
        return "", ""


def _is_hsr_topic(game: str) -> bool:
    lowered = (game or "").lower()
    return not lowered or any(k in lowered for k in ("崩坏", "星穹铁道", "star rail", "hsr"))


def lookup_lore_entry(
    game: str,
    term: str,
    user_id: int,
    current_provider: str,
    current_model_name: str,
    get_api_key_fn,
    get_client_fn,
    prefer_story: bool = False,
    user_input: str = "",
    force_refresh: bool = False,
) -> dict | None:
    """优先查本地数据库缓存，未命中再并发查 Wiki，必要时联动社区/全网检索并写入缓存。"""
    prefer_community = bool(_COMMUNITY_HINT_RE.search(user_input or ""))
    cache_key = _normalize_cache_key(game, f"{term}:community" if prefer_community else term)
    cache_ttl_hours = 24 if prefer_community else _FULL_CACHE_TTL_HOURS
    if _LORE_DB_AVAILABLE and not force_refresh:
        try:
            cached = get_lore_cache(cache_key, max_age_hours=cache_ttl_hours)
            if not cached and prefer_community:
                cached = None
            if cached and cached.get("summary"):
                rendered = _render_lore_summary(cached["summary"], user_input, term, prefer_story)
                max_stub_ttl = _STUB_CACHE_TTL_HOURS
                if rendered and (
                    not _is_stub_summary(rendered)
                    or get_lore_cache(cache_key, max_age_hours=max_stub_ttl) is not None
                ):
                    return {
                        "term": term,
                        "summary": rendered,
                        "source": f"{cached.get('source', '')}（缓存）".strip(),
                    }
        except Exception as exc:
            logger.debug("读取 lore_cache 失败，继续在线查询: %s", exc)

    sections: list[dict[str, str]] = []
    source = ""
    is_hsr = _is_hsr_topic(game)

    wiki_specs = (
        [
            lambda c: _search_fandom_hsr(term, c, prefer_story=prefer_story),
            lambda c: _search_moegirl_zh(term, c),
            lambda c: _search_bwiki_hsr(term, c),
            lambda c: _search_huiji_hsr(term, c),
            lambda c: _search_wikipedia_zh(term, c),
        ]
        if is_hsr
        else [
            lambda c: _search_moegirl_zh(term, c),
            lambda c: _search_wikipedia_zh(term, c),
            lambda c: _search_fandom_hsr(term, c, prefer_story=prefer_story),
        ]
    )

    def _run_wiki_fetcher(fn):
        with httpx.Client(
            headers=_DEFAULT_HEADERS,
            timeout=_WIKI_HTTP_TIMEOUT,
            follow_redirects=True,
            trust_env=False,
        ) as client:
            return fn(client)

    wiki_deadline = time.monotonic() + _WIKI_HTTP_TIMEOUT + 0.4
    wiki_executor = ThreadPoolExecutor(max_workers=len(wiki_specs) + (1 if prefer_community else 0))
    community_future = None
    try:
        if prefer_community and not is_gemini_live_search_model(current_provider, current_model_name):
            community_future = wiki_executor.submit(
                _fallback_gemini_web_search,
                game,
                term,
                user_id,
                get_api_key_fn,
                get_client_fn,
                True,
            )

        wiki_futures = [wiki_executor.submit(_run_wiki_fetcher, fn) for fn in wiki_specs]
        for future in wiki_futures:
            remaining = max(0.05, wiki_deadline - time.monotonic())
            try:
                found_sections, found_source = future.result(timeout=remaining)
                rendered_candidate = _select_relevant_sections(
                    found_sections, user_input, term, prefer_story
                )
                if len(rendered_candidate) >= 25:
                    sections = found_sections
                    source = found_source
                    break
            except (FuturesTimeoutError, Exception) as exc:
                logger.debug("Wiki 查询失败 (%s): %s", term, exc)

        community_summary = ""
        community_source = ""
        if community_future is not None:
            try:
                community_summary, community_source = community_future.result(
                    timeout=max(0.5, _TOTAL_LOOKUP_TIMEOUT - _WIKI_HTTP_TIMEOUT)
                )
            except (FuturesTimeoutError, Exception) as exc:
                logger.debug("社区并发检索失败 (%s): %s", term, exc)
    finally:
        wiki_executor.shutdown(wait=False, cancel_futures=True)

    cache_payload = ""
    summary = ""
    if sections and community_summary:
        wiki_text = _select_relevant_sections(sections, user_input, term, prefer_story, max_chars=480)
        summary = f"{wiki_text}\n  [社区最新讨论] {community_summary[:350]}"
        source = f"{source} + {community_source}"
        cache_payload = summary
    elif community_summary:
        summary = community_summary
        source = community_source
        cache_payload = summary
    elif sections:
        summary = _select_relevant_sections(sections, user_input, term, prefer_story)
        cache_payload = _serialize_lore_sections(sections)
    elif not is_gemini_live_search_model(current_provider, current_model_name):
        summary, source = _fallback_gemini_web_search(
            game, term, user_id, get_api_key_fn, get_client_fn, prefer_community=prefer_community
        )
        cache_payload = summary

    if len(summary) < 25:
        return None

    if _LORE_DB_AVAILABLE and cache_payload:
        try:
            set_lore_cache(cache_key, cache_payload, source)
        except Exception as exc:
            logger.debug("写入 lore_cache 失败: %s", exc)

    return {"term": term, "summary": summary, "source": source}


def lookup_event_context(
    game: str,
    event_query: str,
    user_id: int,
    get_api_key_fn,
    get_client_fn,
    force_refresh: bool = False,
) -> dict | None:
    """针对剧情因果/最新反转，直接通过社区与全网实时检索并缓存 24 小时。"""
    clean_query = re.sub(r"\s+", " ", (event_query or "").strip())
    if len(clean_query) < 3:
        return None

    cache_key = _normalize_cache_key("event", clean_query)
    if _LORE_DB_AVAILABLE and not force_refresh:
        try:
            cached = get_lore_cache(cache_key, max_age_hours=24)
            if cached and cached.get("summary") and not _is_stub_summary(cached["summary"]):
                return {
                    "term": clean_query,
                    "summary": cached["summary"],
                    "source": f"{cached.get('source', '')}（缓存）".strip(),
                    "is_event": True,
                }
        except Exception as exc:
            logger.debug("读取事件缓存失败，继续在线检索: %s", exc)

    summary, source = _fallback_gemini_web_search(
        game,
        clean_query,
        user_id,
        get_api_key_fn,
        get_client_fn,
        prefer_community=True,
    )
    if len(summary) < 25:
        return None

    if _LORE_DB_AVAILABLE:
        try:
            set_lore_cache(cache_key, summary, source)
        except Exception as exc:
            logger.debug("写入事件缓存失败: %s", exc)

    return {"term": clean_query, "summary": summary, "source": source, "is_event": True}


def execute_web_search_tool(
    query: str,
    user_id: int,
    get_api_key_fn,
    get_client_fn,
) -> str:
    """供 OpenAI 兼容模型（Agnes / Groq / Grok）自主追搜最新剧情与社区讨论的工具函数。"""
    clean_query = re.sub(r"\s+", " ", (query or "").strip())
    if not clean_query:
        return "搜索词为空，请提供具体的角色名或剧情关键词。"

    result = lookup_event_context(
        "崩坏：星穹铁道",
        clean_query,
        user_id,
        get_api_key_fn,
        get_client_fn,
        force_refresh=False,
    )
    if result and result.get("summary"):
        return f"[{result.get('source') or '社区与全网实时检索'}] {result['summary']}"
    return "暂未检索到更明确的最新公开剧情资料；若不确定，请顺着用户描述自然接话，不要强行否定用户。"


def format_lore_context(entries: list[dict]) -> str:
    """将查到的最新事件与 Wiki 词条整理成不破坏角色扮演的参考块。"""
    if not entries:
        return ""

    ordered = sorted(entries, key=lambda item: 0 if item.get("is_event") else 1)
    blocks = []
    total_len = 0
    for entry in ordered:
        prefix = "🔥 [最新剧情/社区解析]" if entry.get("is_event") else f"【{entry['term']}】"
        line = f"- {prefix}（{entry.get('source') or 'Wiki'}）：\n  {entry['summary']}"
        if total_len + len(line) > _MAX_TOTAL_CONTEXT_CHARS and blocks:
            break
        blocks.append(line)
        total_len += len(line)

    if not blocks:
        return ""

    return (
        "\n\n【前置检索参考资料（最新剧情/社区解析 + Wiki 词条，仅供背景理解）】\n"
        + "\n".join(blocks)
        + "\n\n【参考资料使用规则】\n"
        "- 请把以上内容自然消化成你自己知道或听过的事情，用当前角色的口吻聊出来。\n"
        "- 若早期 Wiki 词条简介与“最新剧情/社区解析”存在后续反转或推进，以最新剧情进展为准，不要拿旧设定去否定用户。\n"
        "- 禁止说出“根据搜索结果”“Wiki显示”“资料中提到”等出戏表达，也不要整段复读原文。\n"
        "- 顺着用户当前聊到的剧情进度回应，不要主动剧透用户还没提到的后续反转。\n"
        "- 若参考资料与用户说法仍有差异或信息不足，不要硬编。"
    )


def retrieve_lore_context(
    user_input: str,
    memory: str,
    user_id: int,
    current_provider: str,
    current_model_name: str,
    get_api_key_fn,
    get_client_fn,
) -> str:
    """双轨前置路由 + 并发查 Wiki 与剧情事件/社区讨论，超时或异常时静默降级返回空字符串。"""
    if _should_skip_routing(user_input, current_provider, current_model_name):
        return ""

    prefer_story = bool(_PLOT_HINT_RE.search(user_input or ""))
    force_refresh = _is_force_refresh_requested(user_input)

    if not force_refresh and not _PLOT_CAUSAL_RE.search(user_input or "") and not _COMMUNITY_HINT_RE.search(user_input or ""):
        fast_hit = _match_exact_cached_lore(user_input, prefer_story)
        if fast_hit:
            return format_lore_context([fast_hit])

    plan = route_lore_plan(
        user_input,
        memory,
        user_id,
        current_provider,
        current_model_name,
        get_api_key_fn,
        get_client_fn,
    )
    game = plan["game"]
    queries = plan["entities"]
    event_query = plan["event_query"]
    if not queries and not event_query:
        return ""

    entries: list[dict] = []
    deadline = time.monotonic() + _TOTAL_LOOKUP_TIMEOUT
    should_run_event = bool(
        plan["intent"] == "plot_event"
        and event_query
        and current_model_name != MODEL_LIST.get("gemini_2_5_flash_lite", {}).get("model", "gemini-2.5-flash-lite")
    )

    worker_count = max(1, min(4, len(queries) + (1 if should_run_event else 0)))
    executor = ThreadPoolExecutor(max_workers=worker_count)
    try:
        futures = []
        if should_run_event:
            futures.append(
                executor.submit(
                    lookup_event_context,
                    game,
                    event_query,
                    user_id,
                    get_api_key_fn,
                    get_client_fn,
                    force_refresh,
                )
            )
        for term in queries:
            futures.append(
                executor.submit(
                    lookup_lore_entry,
                    game,
                    term,
                    user_id,
                    current_provider,
                    current_model_name,
                    get_api_key_fn,
                    get_client_fn,
                    prefer_story,
                    user_input,
                    force_refresh,
                )
            )
        for future in futures:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                result = future.result(timeout=remaining)
                if result:
                    entries.append(result)
            except (FuturesTimeoutError, Exception) as exc:
                logger.debug("前置知识检索任务超时或失败: %s", exc)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return format_lore_context(entries)
