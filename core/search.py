from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from html import unescape
from html.parser import HTMLParser
import json
import logging
import re
import time
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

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

_STUB_HINT_RE = re.compile(
    r"(?:待补充|暂缺|敬请期待|尚未实装|词条尚未完善|暂无内容)"
)
_EXPLICIT_SEARCH_REQUEST_RE = re.compile(
    r"(?:上网|联网|网上|网页|网络).{0,8}(?:搜|搜索|查|找)"
    r"|(?:搜|搜索|查|找).{0,6}(?:一下|一下吧|一下子|看看|网页|网上|联网|网络)"
    r"|(?:帮我|替我|请|麻烦|去).{0,8}(?:搜索|搜一下|搜搜|查一下|查查)"
)
_EXPLICIT_SEARCH_OPT_OUT_RE = re.compile(
    r"(?:别|不要|不用|不必|无需|不需要|先别).{0,10}(?:上网|联网|网上|网页|搜索|搜|查)"
)
_TEMPORAL_SEARCH_CUE_RE = re.compile(
    r"最新|最近|当前|现在|今天|昨天|刚刚|即将|未来|下一站|下一个版本|后续",
    re.IGNORECASE,
)
_VERSION_RE = re.compile(r"(?<![\d.])\d{1,2}\.\d{1,2}(?:\.\d+)?(?![\d.])")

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
    from core.database import get_lore_cache, set_lore_cache
    _LORE_DB_AVAILABLE = True
except ImportError:
    _LORE_DB_AVAILABLE = False

    def get_lore_cache(query_key: str, max_age_hours: int = 168):
        return None

    def set_lore_cache(query_key: str, summary: str, source: str = ""):
        return None


def is_gemini_live_search_model(provider: str | None, model_name: str | None) -> bool:
    """判断模型是否支持 Gemini 原生 Google Search 实时联网。"""
    return (provider or "").lower() == "gemini" and str(model_name or "").startswith("gemini-")


def _should_skip_routing(user_input: str | None) -> bool:
    return not isinstance(user_input, str) or not user_input.strip()


def _has_explicit_search_request(user_input: str | None) -> bool:
    if not isinstance(user_input, str):
        return False
    return bool(
        _EXPLICIT_SEARCH_REQUEST_RE.search(user_input)
        and not _EXPLICIT_SEARCH_OPT_OUT_RE.search(user_input)
    )


def _explicit_search_plan(user_input: str, memory: str) -> dict:
    """Build a safe fallback plan when the user explicitly asked for web search."""
    context = re.sub(r"\s+", " ", (memory or "").strip()[-600:])
    question = re.sub(r"\s+", " ", user_input.strip())
    query = f"{context} {question}".strip()[-900:]
    return {
        "need_search": True,
        "intent": "web_search",
        "game": "通用",
        "entities": [],
        "event_query": query,
        "search_community": False,
        "force_refresh": True,
    }


def _is_stub_summary(text: str) -> bool:
    stripped = (text or "").strip()
    return len(stripped) < 45 or bool(_STUB_HINT_RE.search(stripped))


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
    """由模型判断是否需要检索，并选择词条查询或通用网页搜索。"""
    empty_plan = {
        "need_search": False,
        "intent": "entity",
        "game": "",
        "entities": [],
        "event_query": "",
        "search_community": False,
        "force_refresh": False,
    }
    if _should_skip_routing(user_input):
        return empty_plan

    explicit_search = _has_explicit_search_request(user_input)
    explicit_plan = _explicit_search_plan(user_input, memory) if explicit_search else None
    backend = _pick_router_backend(user_id, current_provider, current_model_name, get_api_key_fn)
    if not backend:
        return explicit_plan or empty_plan

    provider, model_name = backend
    api_key = get_api_key_fn(user_id, provider)
    if not api_key:
        return empty_plan

    recent_memory = (memory or "").strip()[-600:]
    router_prompt = (
        f"当前日期是 {datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y年%m月%d日')}（北京时间）。生成搜索查询时使用这个日期作为‘现在’，不要根据训练记忆猜测年份或月份。\n"
        "你是对话前置知识路由器。阅读对话上下文和用户最新消息，判断回答是否需要外部资料。用户明确要求联网、上网搜索、查网页或核实资料时，必须 need_search=true，并把用户的问题整理成搜索查询；只有用户明确要求不要搜索时才遵从不搜索。其余情况下，根据问题本身是否需要最新信息、可核实的事实或当前上下文无法可靠确定的知识自行判断。不要依赖固定关键词表、预设主题清单，也不要只因为出现专有名词就搜索。任何领域都可能需要搜索，包括用户没有在示例或规则中列出的主题。\n"
        "混合闲聊和事实问题时按事实问题判断；纯寒暄、情绪互动或现有上下文已足够回答时返回 need_search=false。\n"
        "需要搜索时选择意图：\n"
        "- \"entity\"：适合从百科/词条查找的稳定名词或设定，提供 entities。\n"
        "- \"plot_event\"：游戏剧情/社区讨论，提供 event_query。\n"
        "- \"web_search\"：其他需要网页检索的问题，包括时效性信息、非游戏问题、用户未列举的主题；提供完整、可直接搜索的 event_query。\n"
        "字段要求：\n"
        "1. entities：提取 1~3 个最有助于检索的实体或短语；不需要实体时返回空数组。\n"
        "2. event_query：intent 为 \"plot_event\" 或 \"web_search\" 时，生成可直接用于网页搜索的完整查询；其他情况返回空字符串。保留问题中的必要上下文；对于尚未确认的未来信息，要搜索证据而非假定其已确定。\n"
        "3. search_community：当玩家讨论、观点或社区反应能实质性帮助回答时为 true，否则为 false。\n"
        "4. force_refresh：用户要求搜索、询问最新/当前/未来/下一站，或提到明确版本号时为 true；旧缓存不能用于回答这些问题。\n"
        "5. game：填写实体所属游戏；无法判断时填 \"通用\"。\n"
        "仅输出合法 JSON：\n"
        '{"need_search": true/false, "intent": "entity/plot_event/web_search", "game": "游戏名/通用", "entities": ["实体"], "event_query": "...", "search_community": true/false, "force_refresh": true/false}\n\n'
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
        return explicit_plan or empty_plan

    parsed = _extract_json_object(raw_text)
    if explicit_plan:
        # Explicit user intent is a control instruction, not a topic heuristic.
        # Keep the model-generated query when available, but never let its
        # need_search=false decision suppress a direct request to search.
        if parsed:
            query = re.sub(r"\s+", " ", str(parsed.get("event_query") or "").strip())
            if len(query) < 3:
                raw_entities = parsed.get("entities")
                if isinstance(raw_entities, list):
                    query = " ".join(str(item).strip() for item in raw_entities if str(item).strip())
            if len(query) >= 3:
                explicit_plan["event_query"] = query
        logger.info("用户明确要求联网搜索，已强制启用前置搜索")
        return explicit_plan

    if not parsed or parsed.get("need_search") is not True:
        return empty_plan

    game = _normalize_game_name(str(parsed.get("game") or "通用"))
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
    if intent not in ("entity", "plot_event", "web_search"):
        return empty_plan
    if intent in ("plot_event", "web_search") and not event_query and (entities or user_input):
        prefix = "" if game == "通用" else f"{game} "
        event_query = f"{prefix}{' '.join(entities)} {user_input.strip()[:50]}".strip()

    if not entities and not event_query:
        return empty_plan

    requires_freshness = bool(
        _TEMPORAL_SEARCH_CUE_RE.search(user_input)
        or _TEMPORAL_SEARCH_CUE_RE.search(event_query)
        or _VERSION_RE.search(user_input)
        or _VERSION_RE.search(event_query)
    )
    return {
        "need_search": True,
        "intent": intent,
        "game": game,
        "entities": entities,
        "event_query": event_query,
        "search_community": parsed.get("search_community") is True,
        "force_refresh": parsed.get("force_refresh") is True or requires_freshness,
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


def _search_tavily_web(
    query: str,
    user_id: int,
    get_api_key_fn,
) -> tuple[str, str] | None:
    """Search with the dedicated Tavily API, independent of any chat-model quota."""
    api_key = get_api_key_fn(user_id, "tavily")
    if not isinstance(api_key, str) or not api_key.startswith("tvly-"):
        return None

    versions = _VERSION_RE.findall(query)
    search_query = query
    if _TEMPORAL_SEARCH_CUE_RE.search(query):
        today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y年%m月%d日")
        search_query = f"{query} 截至{today} 最新官方公告"

    try:
        with httpx.Client(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=8.0,
            follow_redirects=True,
            trust_env=False,
        ) as client:
            response = client.post(
                "https://api.tavily.com/search",
                json={
                    "query": search_query,
                    "search_depth": "advanced",
                    "topic": "general",
                    "max_results": 5,
                    "include_answer": False,
                    "include_raw_content": False,
                },
            )
            response.raise_for_status()
            payload = response.json()

        lines = []
        for item in payload.get("results") or []:
            title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
            url = str(item.get("url") or "").strip()
            content = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()
            if versions and not any(version in f"{title} {content}" for version in versions):
                continue
            if not (title or content or url):
                continue
            line = f"- {title or '网页'}：{content[:320]}"
            published_date = str(item.get("published_date") or "").strip()
            if published_date:
                line += f" 发布日期：{published_date}"
            if url:
                line += f" 来源：{url}"
            lines.append(line)
            if len(lines) >= 5:
                break

        if lines:
            return "\n".join(lines), "Tavily 实时网页搜索"
        return None
    except Exception as exc:
        logger.warning("Tavily 搜索失败，将尝试备用搜索源: %s", exc)
        return None


def _fallback_gemini_web_search(
    game: str,
    term: str,
    user_id: int,
    get_api_key_fn,
    get_client_fn,
    prefer_community: bool = False,
) -> tuple[str, str]:
    """Use Tavily first, then Gemini Google Search, for current web information."""
    tavily_result = _search_tavily_web(term, user_id, get_api_key_fn)
    if tavily_result:
        return tavily_result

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
                    f"请联网搜索并回答这个问题：{term}。主题属于《{game}》。"
                    "优先查官方公告、官方直播/预告和原始发布页面，再参考可靠社区资料。确认版本号、日期和专有名词；"
                    "只写来源能支持的结论，区分已确认信息与推测，找不到证据时明确说明。中文回答，最多320字。"
                )
            else:
                prompt = (
                    f"请联网搜索并回答这个问题：{term}。主题属于《{game}》。"
                    "优先官方资料，核对版本、日期和专有名词；只写来源能支持的结论，区分事实与推测。中文回答，最多300字。"
                )
        else:
            prompt = (
                f"请联网搜索并回答这个问题：{term}。优先官方公告和原始来源，再参考可靠的近期资料。"
                "核对日期与专有名词，只写来源能支持的结论，区分事实与推测；找不到证据时明确说明。中文回答，最多280字。"
            )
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
        sources = _extract_grounding_sources(response)
        source_suffix = "\n来源：" + "；".join(
            f"{title}（{url}）" if title else url for title, url in sources[:3]
        ) if sources else ""
        summary_limit = max(250, _MAX_SUMMARY_CHARS - len(source_suffix))
        if len(summary) > summary_limit:
            summary = _trim_at_sentence_boundary(summary, summary_limit)
        summary = f"{summary}{source_suffix}"
        source_label = "社区与全网实时检索" if prefer_community else "Google实时检索"
        return (summary, source_label) if summary else ("", "")
    except Exception as exc:
        logger.debug("Gemini 后台检索兜底失败: %s", exc)
        return "", ""


def _extract_grounding_sources(response) -> list[tuple[str, str]]:
    """Extract Google Search grounding links so downstream answers can verify claims."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for candidate in getattr(response, "candidates", None) or []:
        metadata = getattr(candidate, "grounding_metadata", None)
        for chunk in getattr(metadata, "grounding_chunks", None) or []:
            web = getattr(chunk, "web", None)
            url = str(getattr(web, "uri", "") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            title = re.sub(r"\s+", " ", str(getattr(web, "title", "") or "")).strip()
            found.append((title, url))
    return found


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
    include_community: bool = False,
) -> dict | None:
    """优先查本地数据库缓存，未命中再并发查 Wiki，必要时联动社区/全网检索并写入缓存。"""
    cache_key = _normalize_cache_key(game, f"{term}:community" if include_community else term)
    cache_ttl_hours = 24 if include_community else _FULL_CACHE_TTL_HOURS
    if _LORE_DB_AVAILABLE and not force_refresh:
        try:
            cached = get_lore_cache(cache_key, max_age_hours=cache_ttl_hours)
            if not cached and include_community:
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
    wiki_executor = ThreadPoolExecutor(max_workers=len(wiki_specs) + (1 if include_community else 0))
    community_future = None
    try:
        if include_community and not is_gemini_live_search_model(current_provider, current_model_name):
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
            game, term, user_id, get_api_key_fn, get_client_fn, prefer_community=include_community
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
    """供模型按需搜索网页并返回简短参考资料。"""
    clean_query = re.sub(r"\s+", " ", (query or "").strip())
    if not clean_query:
        return "搜索词为空，请提供具体的问题或关键词。"

    result = lookup_event_context(
        "通用",
        clean_query,
        user_id,
        get_api_key_fn,
        get_client_fn,
        # A model-triggered web search is a request for fresh evidence. Never
        # serve the 24-hour event cache for an explicit tool invocation.
        force_refresh=True,
    )
    if result and result.get("summary"):
        return f"[{result.get('source') or '社区与全网实时检索'}] {result['summary']}"
    return "暂未检索到可靠的公开资料；若不确定，请明确保留不确定性。"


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
        "- 若最新检索资料附有来源链接，优先按一手来源中的版本号、日期和结论作答；不要用模型旧记忆覆盖较新的来源。\n"
        "- 只有本轮确实收到前置检索资料或搜索工具结果时，才能说自己查过或核实过；没有结果就坦白说明。\n"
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
    """由前置路由决定是否查询词条或进行网页搜索，执行检索后返回参考资料。"""
    if _should_skip_routing(user_input):
        return ""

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
    prefer_story = plan["intent"] == "plot_event"
    search_community = plan.get("search_community") is True
    force_refresh = plan.get("force_refresh") is True
    if not queries and not event_query:
        return ""

    entries: list[dict] = []
    deadline = time.monotonic() + _TOTAL_LOOKUP_TIMEOUT
    should_run_event = bool(plan["intent"] in ("plot_event", "web_search") and event_query)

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
                    include_community=search_community,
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
