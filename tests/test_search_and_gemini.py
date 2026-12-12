import importlib
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


class LoreCacheDatabaseTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_db_path = os.environ.get("DB_PATH")
        self._old_db_url = os.environ.get("DATABASE_URL")
        os.environ["DB_PATH"] = str(Path(self._tmpdir.name) / "test_lore.db")
        os.environ["DATABASE_URL"] = ""
        import dotenv

        self._patcher = patch.object(dotenv, "load_dotenv", return_value=False)
        self._patcher.start()
        if "core.database" in sys.modules:
            self.db = importlib.reload(sys.modules["core.database"])
        else:
            import core.database as db

            self.db = db

    def tearDown(self):
        self._patcher.stop()
        if self._old_db_path is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._old_db_path
        if self._old_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_db_url
        importlib.reload(self.db)
        self._tmpdir.cleanup()

    def test_default_provider_is_gemini_and_lore_cache_ttl(self):
        self.assertEqual(self.db.get_user_api_provider(123456), "gemini")

        self.db.set_lore_cache("崩坏：星穹铁道:白厄", "白厄是翁法罗斯黄金裔之一。", "Fandom Wiki:白厄")
        cached = self.db.get_lore_cache("崩坏：星穹铁道:白厄", max_age_hours=24)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["summary"], "白厄是翁法罗斯黄金裔之一。")

        # 过期后应返回 None
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="seconds")
        conn = self.db.sqlite3.connect(self.db.DB_PATH)
        conn.execute(
            "UPDATE lore_cache SET updated_at = ? WHERE query_key = ?",
            (expired_ts, "崩坏：星穹铁道:白厄"),
        )
        conn.commit()
        conn.close()
        self.assertIsNone(self.db.get_lore_cache("崩坏：星穹铁道:白厄", max_age_hours=24))

        # 长期档案 CRUD 与清理
        self.db.set_user_long_memory(123456, "- 主线进度：3.1\n- 不要剧透3.2后续", "march7")
        self.assertIn("3.1", self.db.get_user_long_memory(123456, "march7"))
        self.db.clear_user_long_memory(123456, "march7")
        self.assertEqual(self.db.get_user_long_memory(123456, "march7"), "")

        self.db.set_user_api_key(123456, "tavily", "tvly-test-search-key")
        self.assertEqual(self.db.get_user_api_keys(123456)["tavily"], "tvly-test-search-key")


class ConfigDefaultModelTests(unittest.TestCase):
    def test_default_models_prefer_gemini_when_key_present(self):
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TOKEN": "123456:ABCDEF",
                "GEMINI_API_KEY": "AIza-test-key",
                "GROQ_API_KEY": "gsk_test",
            },
            clear=False,
        ):
            import dotenv

            with patch.object(dotenv, "load_dotenv", return_value=False):
                import config

                reloaded = importlib.reload(config)
                self.assertEqual(reloaded.DEFAULT_MODELS["fast"], "gemini_fast")
                self.assertEqual(reloaded.DEFAULT_MODELS["smart"], "gemini_smart")


class SearchRouterAndWikiTests(unittest.TestCase):
    def test_tavily_search_returns_cited_results_without_gemini(self):
        import core.search as search

        response = MagicMock()
        response.json.return_value = {
            "results": [
                {
                    "title": "测试项目 Release-R 官方预告",
                    "url": "https://example.com/official",
                    "content": "测试列车下一站是虚构星区 Atlas。",
                }
            ]
        }
        client = MagicMock()
        client.__enter__.return_value = client
        client.post.return_value = response

        with patch.object(search.httpx, "Client", return_value=client) as mock_client:
            result = search._fallback_gemini_web_search(
                "通用",
                "测试项目 Release-R 下一站",
                1,
                lambda uid, provider: "tvly-test-search-key" if provider == "tavily" else None,
                MagicMock(),
            )

        self.assertIsNotNone(result)
        summary, source = result
        self.assertIn("虚构星区 Atlas", summary)
        self.assertIn("https://example.com/official", summary)
        self.assertEqual(source, "Tavily 实时网页搜索")
        mock_client.assert_called_once()

    def test_tavily_rejects_results_for_a_different_explicit_version(self):
        import core.search as search

        response = MagicMock()
        response.json.return_value = {
            "results": [{
                "title": "测试项目 Release-Q 前瞻",
                "url": "https://example.com/4-8",
                "content": "下一站将前往某地。",
            }]
        }
        client = MagicMock()
        client.__enter__.return_value = client
        client.post.return_value = response
        with patch.object(search.httpx, "Client", return_value=client):
            result = search._search_tavily_web(
                "测试项目 Release-R 下一站",
                1,
                lambda uid, provider: "tvly-test-search-key",
            )
        self.assertIsNone(result)

    def test_web_search_tool_bypasses_stale_event_cache(self):
        import core.search as search

        with patch.object(
            search,
            "lookup_event_context",
            return_value={"source": "Tavily", "summary": "version-specific search evidence"},
        ) as lookup:
            result = search.execute_web_search_tool(
                "测试项目 Release-R 下一站", 1, MagicMock(), MagicMock()
            )
        self.assertIn("version-specific search evidence", result)
        self.assertTrue(lookup.call_args.kwargs["force_refresh"])

    def test_openai_search_tool_keeps_user_specified_version(self):
        import core.llm as llm

        tool_call = {
            "id": "call-1",
            "function": {"name": "web_search_lore", "arguments": '{"query":"星穹铁道 下一站"}'},
        }
        with patch.object(llm, "execute_web_search_tool", return_value="evidence") as search_tool:
            llm._execute_openai_tool_calls([tool_call], 1, "我是说 Release-R 会去哪个星区")
        self.assertIn("Release-R", search_tool.call_args.args[0])
    def test_explicit_search_request_overrides_router_no_search_and_refreshes(self):
        import core.search as search

        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            text=(
                '{"need_search": false, "intent": "entity", "game": "通用", '
                '"entities": [], "event_query": ""}'
            )
        )
        plan = search.route_lore_plan(
            user_input="昨天的前瞻直播已经有了啊，你上网搜搜就知道了",
            memory="用户：二相乐园之后下一站去哪颗星球？",
            user_id=1,
            current_provider="gemini",
            current_model_name="gemini-2.5-flash",
            get_api_key_fn=lambda uid, provider: "fake-key" if provider == "gemini" else None,
            get_client_fn=lambda provider, key: fake_client,
        )

        self.assertTrue(plan["need_search"])
        self.assertEqual(plan["intent"], "web_search")
        self.assertTrue(plan["force_refresh"])
        self.assertIn("二相乐园", plan["event_query"])
        self.assertIn("上网搜搜", plan["event_query"])
        self.assertTrue(search._has_explicit_search_request("你去搜搜能搜到吗"))
        self.assertFalse(search._has_explicit_search_request("不用上网搜，按你知道的回答"))

    def test_grounding_sources_are_preserved_for_answer_context(self):
        from core.search import _extract_grounding_sources

        response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    grounding_metadata=SimpleNamespace(
                        grounding_chunks=[
                            SimpleNamespace(
                                web=SimpleNamespace(title="官方公告", uri="https://example.com/official")
                            ),
                            SimpleNamespace(
                                web=SimpleNamespace(title="官方公告", uri="https://example.com/official")
                            ),
                        ]
                    )
                )
            ]
        )
        self.assertEqual(
            _extract_grounding_sources(response),
            [("官方公告", "https://example.com/official")],
        )

    def test_router_only_skips_empty_messages_and_cleans_html(self):
        from core.search import (
            _clean_wiki_html,
            _parse_wiki_sections,
            _select_relevant_sections,
            _should_skip_routing,
        )

        self.assertTrue(_should_skip_routing(""))
        self.assertFalse(_should_skip_routing("早安！"))
        self.assertFalse(_should_skip_routing("发个贴纸"))
        self.assertFalse(_should_skip_routing("刚过完翁法罗斯主线，白厄那里好虐"))

        cleaned = _clean_wiki_html(
            '<script>evil()</script><div>编 刷 历 短 阅 如果是第一次来，按"Ctrl+D"可以收藏随时查看更新~觉得WIKI好玩的话，请推荐给朋友哦～(◕ω＜)☆ 按右上角“WIKI功能→编辑”即可修改页面内容。 <p>白厄是<b>翁法罗斯</b>的救世主。</p></div>'
        )
        self.assertEqual(cleaned, "白厄是 翁法罗斯 的救世主。")

        sample_html = (
            '<div id="toc"><h2>目录</h2><p>1 介绍 2 角色故事</p></div>'
            '<aside class="portable-infobox"><p>真名 卡厄斯兰那 阵营 黄金裔</p></aside>'
            '<h2>外貌<span class="mw-editsection">[编辑]</span></h2>'
            '<p>银白短发与蓝色双眸，身穿奥赫玛风格长袍的少年战士。</p>'
            '<h2>配音</h2><p>中文配音演员信息与录制花絮说明列表。</p>'
            '<h2>角色故事</h2>'
            '<h3>角色故事·四</h3>'
            '<p>白厄在无数次轮回中独自承担了火种与盗火行者的宿命，最终在哀丽秘榭的火光中做出了救世的抉择。</p>'
            '<table class="navbox"><tr><td>全部角色导航栏</td></tr></table>'
        )
        sections = _parse_wiki_sections(sample_html)
        titles = [sec["title"] for sec in sections]
        self.assertIn("概览信息", titles)
        self.assertIn("角色故事 > 角色故事·四", titles)
        self.assertNotIn("目录", titles)
        self.assertFalse(any("全部角色导航栏" in sec["text"] for sec in sections))

        selected = _select_relevant_sections(
            sections,
            user_input="白厄和盗火行者在轮回里的抉择太虐了",
            term="白厄",
            prefer_story=True,
        )
        self.assertIn("卡厄斯兰那", selected)
        self.assertIn("盗火行者", selected)
        self.assertNotIn("录制花絮", selected)

    def test_route_and_lookup_uses_cache_then_wiki(self):
        import core.search as search

        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            text='```json\n{"need_search": true, "game": "崩坏：星穹铁道", "queries": ["白厄"]}\n```'
        )

        game, queries = search.route_lore_queries(
            user_input="白厄的真实身份是什么",
            memory="",
            user_id=1,
            current_provider="groq",
            current_model_name="qwen/qwen3.8-27b",
            get_api_key_fn=lambda uid, prov: "fake-key" if prov == "gemini" else None,
            get_client_fn=lambda prov, key: fake_client,
        )
        self.assertEqual(game, "崩坏：星穹铁道")
        self.assertEqual(queries, ["白厄"])

        # Cache hit skips all network calls
        with (
            patch.object(search, "_LORE_DB_AVAILABLE", True),
            patch.object(
                search,
                "get_lore_cache",
                return_value={"summary": "白厄来自哀丽秘榭，是翁法罗斯的重要角色。", "source": "Fandom Wiki:白厄"},
            ),
            patch.object(search, "_search_fandom_hsr") as mock_fandom,
        ):
            entry = search.lookup_lore_entry(
                "崩坏：星穹铁道",
                "白厄",
                1,
                "groq",
                "qwen/qwen3.8-27b",
                lambda uid, prov: "fake-key",
                lambda prov, key: fake_client,
            )
            self.assertIsNotNone(entry)
            self.assertIn("哀丽秘榭", entry["summary"])
            mock_fandom.assert_not_called()

    def test_preview_followup_obeys_llm_search_decision(self):
        import core.search as search

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            SimpleNamespace(
                text=(
                    '{"need_search": true, "intent": "plot_event", "game": "崩坏：星穹铁道", '
                    '"entities": ["二相乐园"], "event_query": "崩坏星穹铁道 二相乐园 后续目的地", '
                    '"search_community": true, "force_refresh": false}'
                )
            ),
            SimpleNamespace(
                text=(
                    '{"need_search": true, "intent": "plot_event", "game": "崩坏：星穹铁道", '
                    '"entities": ["二相乐园"], "event_query": "崩坏星穹铁道 二相乐园 后续目的地", '
                    '"search_community": true, "force_refresh": false}'
                )
            ),
            SimpleNamespace(
                text='{"need_search": false, "intent": "entity", "game": "通用", "entities": [], "event_query": ""}'
            ),
        ]

        plan = search.route_lore_plan(
            user_input="你昨天看前瞻了吗，二相乐园之后要去哪里啊",
            memory="",
            user_id=1,
            current_provider="agnes",
            current_model_name="agnes-2.5-flash",
            get_api_key_fn=lambda uid, provider: "fake-key" if provider == "gemini" else None,
            get_client_fn=lambda provider, key: fake_client,
        )

        self.assertEqual(plan["game"], "崩坏：星穹铁道")
        self.assertEqual(plan["intent"], "plot_event")
        self.assertIn("二相乐园", plan["event_query"])
        self.assertTrue(plan["search_community"])

        with (
            patch.object(
                search,
                "lookup_event_context",
                return_value={
                    "term": plan["event_query"],
                    "summary": "最新前瞻提到后续目的地。",
                    "source": "社区与全网实时检索",
                    "is_event": True,
                },
            ) as mock_event,
            patch.object(search, "lookup_lore_entry", return_value=None),
        ):
            context = search.retrieve_lore_context(
                user_input="你昨天看前瞻了吗，二相乐园之后要去哪里啊",
                memory="",
                user_id=1,
                current_provider="agnes",
                current_model_name="agnes-2.5-flash",
                get_api_key_fn=lambda uid, provider: "fake-key" if provider == "gemini" else None,
                get_client_fn=lambda provider, key: fake_client,
            )

        mock_event.assert_called_once()
        self.assertIn("最新前瞻提到后续目的地", context)

        no_search_plan = search.route_lore_plan(
            user_input="你昨天看前瞻了吗，二相乐园之后要去哪里啊",
            memory="",
            user_id=1,
            current_provider="agnes",
            current_model_name="agnes-2.5-flash",
            get_api_key_fn=lambda uid, provider: "fake-key" if provider == "gemini" else None,
            get_client_fn=lambda provider, key: fake_client,
        )
        self.assertFalse(no_search_plan["need_search"])
        self.assertEqual(no_search_plan["entities"], [])
        self.assertEqual(no_search_plan["event_query"], "")

    def test_non_gemini_falls_back_to_gemini_search_when_wiki_misses_and_caches(self):
        import core.search as search

        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            text="这是最新版本的剧情要点补充说明，长度足够通过最小字符阈值检查。"
        )
        written = {}

        with (
            patch.object(search, "_LORE_DB_AVAILABLE", True),
            patch.object(search, "get_lore_cache", return_value=None),
            patch.object(search, "set_lore_cache", side_effect=lambda k, s, src: written.update({"k": k, "s": s, "src": src})),
            patch.object(search, "_search_fandom_hsr", return_value=([], "")),
            patch.object(search, "_search_moegirl_zh", return_value=([], "")),
            patch.object(search, "_search_bwiki_hsr", return_value=("", "")),
            patch.object(search, "_search_huiji_hsr", return_value=("", "")),
            patch.object(search, "_search_wikipedia_zh", return_value=("", "")),
        ):
            entry = search.lookup_lore_entry(
                "崩坏：星穹铁道",
                "超新词条",
                1,
                "groq",
                "qwen/qwen3.8-27b",
                lambda uid, prov: "fake-gemini-key" if prov == "gemini" else "fake-groq",
                lambda prov, key: fake_client,
            )
            self.assertIsNotNone(entry)
            self.assertEqual(entry["source"], "Google实时检索")
            self.assertEqual(written["k"], "崩坏：星穹铁道:超新词条")
            self.assertEqual(written["src"], "Google实时检索")

    def test_stub_ttl_force_refresh_and_fast_path_cache(self):
        import core.search as search

        # 1) stub 短缓存超过 6h 自动过期重拉
        with (
            patch.object(search, "_LORE_DB_AVAILABLE", True),
            patch.object(
                search,
                "get_lore_cache",
                side_effect=[
                    {"summary": "词条待补充", "source": "BWIKI:新词条"},
                    None,
                ],
            ),
            patch.object(
                search,
                "_search_fandom_hsr",
                return_value=([{"title": "简介", "text": "这是一段已经补全的详细角色设定与剧情介绍，信息完整丰富。"}], "Fandom Wiki:新词条"),
            ),
            patch.object(search, "set_lore_cache"),
        ):
            entry = search.lookup_lore_entry(
                "崩坏：星穹铁道",
                "新词条",
                1,
                "groq",
                "qwen/qwen3.8-27b",
                lambda uid, prov: "fake-key",
                lambda prov, key: MagicMock(),
            )
            self.assertIsNotNone(entry)
            self.assertIn("已经补全", entry["summary"])

        # 2) Let the model decide whether to search before consulting the cache.
        with (
            patch.object(search, "_LORE_DB_AVAILABLE", True),
            patch.object(
                search,
                "route_lore_plan",
                return_value={
                    "need_search": True,
                    "intent": "entity",
                    "game": "崩坏：星穹铁道",
                    "entities": ["白厄"],
                    "event_query": "",
                    "search_community": False,
                    "force_refresh": False,
                },
            ) as mock_router,
            patch.object(
                search,
                "get_lore_cache",
                return_value={
                    "summary": "白厄是翁法罗斯的重要角色，来自哀丽秘榭，也是黄金裔中的救世主。",
                    "source": "Fandom Wiki:白厄",
                },
            ),
        ):
            ctx = search.retrieve_lore_context(
                "白厄是谁？",
                "",
                1,
                "groq",
                "qwen/qwen3.8-27b",
                lambda uid, prov: "fake-key",
                lambda prov, key: MagicMock(),
            )
            self.assertIn("哀丽秘榭", ctx)
            mock_router.assert_called_once()

        # The model's refresh decision controls whether a cached entry is reused.
        with (
            patch.object(
                search,
                "route_lore_plan",
                return_value={
                    "need_search": True,
                    "intent": "entity",
                    "game": "崩坏：星穹铁道",
                    "entities": ["白厄"],
                    "event_query": "",
                    "search_community": False,
                    "force_refresh": True,
                },
            ),
            patch.object(search, "_LORE_DB_AVAILABLE", True),
            patch.object(search, "get_lore_cache") as mock_cache,
            patch.object(
                search,
                "_search_fandom_hsr",
                return_value=(
                    [{"title": "简介", "text": "白厄是翁法罗斯的重要角色和救世主。"}],
                    "Fandom Wiki:白厄",
                ),
            ),
            patch.object(search, "_search_moegirl_zh", return_value=([], "")),
            patch.object(search, "_search_bwiki_hsr", return_value=("", "")),
            patch.object(search, "_search_huiji_hsr", return_value=("", "")),
            patch.object(search, "_search_wikipedia_zh", return_value=([], "")),
        ):
            search.retrieve_lore_context(
                "任意表达，不依赖固定的刷新词",
                "",
                1,
                "groq",
                "qwen/qwen3.8-27b",
                lambda uid, prov: "fake-key",
                lambda prov, key: MagicMock(),
            )
            mock_cache.assert_not_called()

        # 3) Router no longer uses fixed keywords to exclude live-information questions.
        self.assertFalse(search._should_skip_routing("今天上海天气怎么样"))

        # 4) 标题相关性校验：防止 Fandom 搜索用无关页面误拦截
        self.assertFalse(search._is_title_relevant("二相乐园", "石心十人"))
        self.assertTrue(search._is_title_relevant("白厄", "白厄/故事"))

        # 5) A router-selected community lookup can supplement wiki results.
        with (
            patch.object(search, "_LORE_DB_AVAILABLE", False),
            patch.object(
                search,
                "_search_fandom_hsr",
                return_value=([{"title": "简介", "text": "基础世界观介绍，描述星穹列车抵达新世界的开端。"}], "Fandom Wiki:新世界"),
            ),
            patch.object(search, "_search_moegirl_zh", return_value=([], "")),
            patch.object(search, "_search_bwiki_hsr", return_value=([], "")),
            patch.object(search, "_search_huiji_hsr", return_value=([], "")),
            patch.object(search, "_search_wikipedia_zh", return_value=([], "")),
            patch.object(
                search,
                "_fallback_gemini_web_search",
                return_value=("米游社和B站玩家普遍认为这段剧情反转很惊艳。", "社区与全网实时检索"),
            ),
        ):
            entry = search.lookup_lore_entry(
                "崩坏：星穹铁道",
                "新世界",
                1,
                "agnes",
                "agnes-2.5-flash",
                lambda uid, prov: "fake-key",
                lambda prov, key: MagicMock(),
                user_input="米游社社区大家怎么看新世界最新剧情？",
                include_community=True,
            )
            self.assertIsNotNone(entry)
            self.assertIn("社区最新讨论", entry["summary"])
            self.assertIn("社区与全网实时检索", entry["source"])

    def test_dual_track_plot_event_runs_event_search_even_when_wiki_matches(self):
        import core.search as search

        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            text='{"need_search": true, "intent": "plot_event", "game": "崩坏：星穹3rd", "entities": ["阿哈", "归寂"], "event_query": "崩坏星穹铁道 阿哈 归寂 变成星神 剧情解析"}'
        )

        plan = search.route_lore_plan(
            user_input="最后阿哈到底为什么要让归寂变成星神啊",
            memory="",
            user_id=1,
            current_provider="agnes",
            current_model_name="agnes-2.5-flash",
            get_api_key_fn=lambda u, p: "fake-key" if p == "gemini" else None,
            get_client_fn=lambda p, k: fake_client,
        )
        self.assertEqual(plan["game"], "崩坏：星穹铁道")
        self.assertEqual(plan["intent"], "plot_event")
        self.assertEqual(plan["entities"], ["阿哈", "归寂"])
        self.assertIn("归寂", plan["event_query"])

        with (
            patch.object(search, "route_lore_plan", return_value=plan),
            patch.object(
                search,
                "lookup_lore_entry",
                side_effect=lambda *a, **kw: {"term": a[1], "summary": f"{a[1]}基础Wiki设定介绍。", "source": "Fandom"},
            ),
            patch.object(
                search,
                "lookup_event_context",
                return_value={
                    "term": plan["event_query"],
                    "summary": "二相乐园后续主线揭晓了阿哈与归寂之间的深层渊源及神的面具秘密。",
                    "source": "社区与全网实时检索",
                    "is_event": True,
                },
            ) as mock_event,
        ):
            ctx = search.retrieve_lore_context(
                "最后阿哈到底为什么要让归寂变成星神啊",
                "",
                1,
                "agnes",
                "agnes-2.5-flash",
                lambda u, p: "fake-key",
                lambda p, k: MagicMock(),
            )
            mock_event.assert_called_once()
            self.assertIn("最新剧情/社区解析", ctx)
            self.assertLess(ctx.find("最新剧情/社区解析"), ctx.find("基础Wiki设定介绍"))


class GeminiLiveSearchAndMenuTests(unittest.TestCase):
    def test_gemini_live_search_tool_enabled_only_for_gemini_models(self):
        import core.llm as llm

        self.assertTrue(llm.is_gemini_live_search_model("gemini", "gemini-2.5-flash"))
        self.assertFalse(llm.is_gemini_live_search_model("gemini", "gemma-4-31b-it"))
        self.assertFalse(llm.is_gemini_live_search_model("groq", "gemini-2.5-flash"))

        with patch.object(
            llm,
            "get_api_key",
            side_effect=lambda user_id, provider: "tvly-test-key" if provider == "tavily" else None,
        ):
            self.assertTrue(llm._should_enable_openai_lore_tool("agnes", 1, True))

        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = SimpleNamespace(text="嘿嘿，我知道！")
        with (
            patch.object(llm, "get_api_key", return_value="fake-gemini-key"),
            patch.object(llm, "get_client", return_value=mock_client),
        ):
            reply = llm.call_model("gemini", "gemini-2.5-flash", 1, "sys", "usr")
            self.assertEqual(reply, "嘿嘿，我知道！")
            kwargs = mock_client.models.generate_content.call_args.kwargs
            self.assertIn("config", kwargs)
            self.assertTrue(kwargs["config"].tools)

            mock_client.models.generate_content.reset_mock()
            llm.call_model("gemini", "gemma-4-31b-it", 1, "sys", "usr")
            kwargs_gemma = mock_client.models.generate_content.call_args.kwargs
            self.assertNotIn("config", kwargs_gemma)

    def test_build_reply_context_injects_lore_for_other_models(self):
        import core.llm as llm

        with (
            patch.object(llm, "get_state", return_value={"affinity": 80, "emotion": "开心"}),
            patch.object(llm, "get_memory", return_value=""),
            patch.object(llm, "get_long_memory", return_value="- 主线进度：刚推到3.1，不要剧透3.2"),
            patch.object(llm, "get_model_name", return_value="groq_smart"),
            patch.object(llm, "get_prompt_name", return_value="march7"),
            patch.object(llm, "retrieve_lore_context", return_value="\n\n【前置检索参考资料】\n- 【白厄】：测试简介"),
        ):
            provider, model_name, system_prompt, _ = llm._build_reply_context(
                "白厄是谁啊", 1, use_memory=True, image_data=None
            )
            self.assertEqual(provider, "groq")
            self.assertIn("前置检索参考资料", system_prompt)
            self.assertIn("刚推到3.1", system_prompt)
            self.assertIn("当前日期", system_prompt)

    def test_long_memory_extraction_and_clearcache_command(self):
        import asyncio
        import core.memory as memory
        import handlers.commands as commands

        self.assertFalse(memory.should_extract_long_memory("早安呀"))
        self.assertTrue(memory.should_extract_long_memory("我刚推到3.1主线，别剧透后面的"))

        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = SimpleNamespace(
            text="- 主线进度：3.1\n- 防剧透：不要剧透3.2及后续反转"
        )
        saved = {}
        with (
            patch("core.llm.get_api_key", return_value="fake-key"),
            patch("core.llm.get_client", return_value=fake_client),
            patch.object(memory, "get_long_memory", return_value=""),
            patch.object(memory, "set_long_memory", side_effect=lambda uid, txt: saved.update({"uid": uid, "txt": txt})),
        ):
            updated = memory.maybe_update_long_memory(42, "我刚推到3.1主线，别剧透3.2", "好的放心！")
            self.assertIn("3.1", updated)
            self.assertEqual(saved["uid"], 42)
            self.assertIn("不要剧透3.2", saved["txt"])

        mock_reply = MagicMock()

        async def fake_reply_text(text, **kwargs):
            mock_reply(text)

        fake_update = SimpleNamespace(message=SimpleNamespace(reply_text=fake_reply_text))
        with patch("core.database.clear_lore_cache") as mock_clear:
            asyncio.run(commands.clearcache_cmd(fake_update, SimpleNamespace()))
            mock_clear.assert_called_once()
            self.assertIn("缓存已经清空", mock_reply.call_args.args[0])

    def test_gemini_429_auto_switches_model_and_sends_notice(self):
        import asyncio
        import core.llm as llm
        from handlers.chat import send_fallback_notice

        # 1) 不支持 tool 时 call_model 自动去掉 config 降级
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            RuntimeError("400 google_search tool is unsupported"),
            SimpleNamespace(text="降级后正常回答！"),
        ]
        with (
            patch.object(llm, "get_api_key", return_value="fake-key"),
            patch.object(llm, "get_client", return_value=mock_client),
        ):
            res = llm.call_model("gemini", "gemini-2.5-flash", 1, "sys", "usr")
            self.assertEqual(res, "降级后正常回答！")
            self.assertNotIn("config", mock_client.models.generate_content.call_args.kwargs)

        # 2) 主模型 429 时 generate_reply_stream 自动切换备用模型、持久化并触发 on_fallback
        fallback_payloads = []
        persisted = {}
        with (
            patch.object(llm, "_build_reply_context", return_value=("gemini", "gemini-2.5-flash", "sys", "你好")),
            patch.object(llm, "get_api_key", return_value="fake-key"),
            patch.object(llm, "_has_personal_api_key", return_value=False),
            patch.object(llm, "_persist_auto_switched_model", side_effect=lambda u, k, p: persisted.update({"u": u, "k": k, "p": p})),
            patch.object(
                llm,
                "call_model_stream",
                side_effect=[RuntimeError("429 RESOURCE_EXHAUSTED"), "备用模型正常回复！"],
            ),
        ):
            out = llm.generate_reply_stream(
                "你好",
                99,
                on_chunk=lambda c: None,
                on_reset=lambda: None,
                on_fallback=fallback_payloads.append,
            )
            self.assertEqual(out, "备用模型正常回复！")
            self.assertEqual(persisted, {"u": 99, "k": "gemini_2_5_flash_lite", "p": "gemini"})
            self.assertEqual(len(fallback_payloads), 1)
            self.assertEqual(fallback_payloads[0]["reason"], "quota")
            self.assertFalse(fallback_payloads[0]["has_personal_key"])

        # 3) send_fallback_notice 在主回复后单独发一条包含 /setkey 引导的提示
        sent_messages = []

        async def fake_send_message(chat_id, text, parse_mode=None):
            sent_messages.append((chat_id, text, parse_mode))

        fake_bot = SimpleNamespace(send_message=fake_send_message)
        asyncio.run(send_fallback_notice(fake_bot, 555, True, fallback_payloads[0]))
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("/setkey", sent_messages[0][1])
        self.assertIn("公共额度", sent_messages[0][1])

        # 4) Groq 请求携带 max_tokens=700 避开 OTPM 限制
        groq_client = MagicMock()
        groq_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
        )
        with (
            patch.object(llm, "get_api_key", return_value="fake-groq"),
            patch.object(llm, "get_client", return_value=groq_client),
        ):
            llm.call_model("groq", "openai/gpt-oss-20b", 1, "sys", "usr")
            self.assertEqual(groq_client.chat.completions.create.call_args.kwargs.get("max_tokens"), 700)

    def test_openai_compatible_tool_calling_chase_search(self):
        import core.llm as llm

        tool_call_obj = SimpleNamespace(
            id="call_1",
            function=SimpleNamespace(name="web_search_lore", arguments='{"query": "二相乐园 阿哈 归寂"}'),
        )
        first_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tool_call_obj]))]
        )
        second_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="哦哦我想起来了，二相乐园那段！", tool_calls=None))]
        )
        agnes_client = MagicMock()
        agnes_client.chat.completions.create.side_effect = [first_resp, second_resp]

        with (
            patch.object(llm, "get_api_key", return_value="fake-key"),
            patch.object(llm, "get_client", return_value=agnes_client),
            patch.object(llm, "execute_web_search_tool", return_value="二相乐园最新剧情总结...") as mock_exec,
        ):
            res = llm.call_model("agnes", "agnes-2.5-flash", 1, "sys", "阿哈和归寂怎么回事")
            self.assertEqual(res, "哦哦我想起来了，二相乐园那段！")
            mock_exec.assert_called_once()
            self.assertEqual(agnes_client.chat.completions.create.call_count, 2)
            first_system_prompt = agnes_client.chat.completions.create.call_args_list[0].kwargs["messages"][0]["content"]
            self.assertIn("web_search_lore", first_system_prompt)
            self.assertIn("用户明确要求上网/联网搜索", first_system_prompt)
            self.assertIn("可能过时的记忆猜测", first_system_prompt)

    def test_textual_tool_markup_is_executed_and_not_returned(self):
        import core.llm as llm

        markup = (
            "<tool_call><function=web_search_lore><parameter=query>"
            "测试项目当前版本 下一站地点 官方"
            "</parameter></function></tool_call>"
        )
        first_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=markup, tool_calls=None))]
        )
        second_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="查到了，目的地是虚构星区 Atlas。", tool_calls=None))]
        )
        client = MagicMock()
        client.chat.completions.create.side_effect = [first_resp, second_resp]

        with (
            patch.object(llm, "get_api_key", side_effect=lambda uid, provider: "tvly-test-key" if provider == "tavily" else None),
            patch.object(llm, "get_client", return_value=client),
            patch.object(llm, "execute_web_search_tool", return_value="官方资料：目的地是虚构星区 Atlas。") as mock_search,
        ):
            reply = llm.call_model("agnes", "agnes-2.5-flash", 1, "sys", "下一站是谁？上网搜搜")

        self.assertEqual(reply, "查到了，目的地是虚构星区 Atlas。")
        mock_search.assert_called_once()
        self.assertEqual(
            mock_search.call_args.args[:2],
            ("测试项目当前版本 下一站地点 官方", 1),
        )
        self.assertEqual(client.chat.completions.create.call_count, 2)
        self.assertNotIn("<tool_call>", reply)

    def test_textual_tool_markup_is_executed_when_tool_schema_is_not_attached(self):
        import core.llm as llm

        markup = (
            "<tool_call>\n<function=web_search_lore>\n<parameter=query>\n"
            "示例游戏 Release-Q 之后的下一处地点 Release-R 官方"
            "\n</parameter>\n</function>\n</tool_call>"
        )
        client = MagicMock()
        client.chat.completions.create.side_effect = [
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=markup, tool_calls=None))]
            ),
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="查到了，地点是虚构星区 Atlas。", tool_calls=None))]
            ),
        ]

        with (
            patch.object(llm, "get_api_key", return_value=None),
            patch.object(llm, "get_client", return_value=client),
            patch.object(llm, "execute_web_search_tool", return_value="搜索结果：虚构星区 Atlas") as mock_search,
        ):
            reply = llm.call_model("agnes", "agnes-2.5-flash", 1, "sys", "你看了前瞻了吗？")

        self.assertEqual(reply, "查到了，地点是虚构星区 Atlas。")
        self.assertFalse(client.chat.completions.create.call_args_list[0].kwargs.get("tools"))
        mock_search.assert_called_once()
        self.assertEqual(mock_search.call_args.args[0], "示例游戏 Release-Q 之后的下一处地点 Release-R 官方")
        self.assertNotIn("<tool_call>", reply)

    def test_streamed_textual_tool_markup_is_not_shown_to_user(self):
        import core.llm as llm

        markup = (
            "<tool_call><function=web_search_lore><parameter=query>"
            "测试项目当前日期 最新发布 官方"
            "</parameter></function></tool_call>"
        )
        first_stream = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=markup, tool_calls=None))])
        ]
        second_stream = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="现在线索找到了。", tool_calls=None))])
        ]
        client = MagicMock()
        client.chat.completions.create.side_effect = [first_stream, second_stream]
        chunks = []

        with (
            patch.object(llm, "get_api_key", side_effect=lambda uid, provider: "tvly-test-key" if provider == "tavily" else None),
            patch.object(llm, "get_client", return_value=client),
            patch.object(llm, "execute_web_search_tool", return_value="官方搜索结果"),
        ):
            reply = llm.call_model_stream(
                "agnes", "agnes-2.5-flash", 1, "sys", "下一站是谁？上网搜搜", chunks.append
            )

        self.assertEqual(reply, "现在线索找到了。")
        self.assertEqual("".join(chunks), reply)
        self.assertNotIn("<tool_call>", "".join(chunks))

    def test_streamed_textual_tool_markup_is_hidden_when_tool_schema_is_not_attached(self):
        import core.llm as llm

        first_stream = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="我先查一下：<tool_", tool_calls=None))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="call>\n<function=web_search_lore>\n<parameter=query>示例游戏 Release-Q 之后地点 Release-R\n</parameter></function></tool_call>", tool_calls=None))]),
        ]
        second_stream = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="有线索啦。", tool_calls=None))])
        ]
        client = MagicMock()
        client.chat.completions.create.side_effect = [first_stream, second_stream]
        chunks = []

        with (
            patch.object(llm, "get_api_key", return_value=None),
            patch.object(llm, "get_client", return_value=client),
            patch.object(llm, "execute_web_search_tool", return_value="搜索结果") as mock_search,
        ):
            reply = llm.call_model_stream(
                "agnes", "agnes-2.5-flash", 1, "sys", "去搜一下", chunks.append
            )

        self.assertEqual(reply, "有线索啦。")
        visible = "".join(chunks)
        self.assertNotIn("<tool_", visible)
        self.assertNotIn("<function", visible)
        mock_search.assert_called_once()

    def test_streamed_followup_search_call_continues_until_user_facing_text(self):
        import core.llm as llm

        def stream(text):
            return [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))])]

        first_markup = (
            "<tool_call><function=web_search_lore><parameter=query>"
            "示例游戏 Release-Q 之后的地点"
            "</parameter></function></tool_call>"
        )
        second_markup = (
            "<tool_call><function=web_search_lore><parameter=query>"
            "示例游戏 Release-Q 后续地点官方"
            "</parameter></function></tool_call>"
        )
        client = MagicMock()
        client.chat.completions.create.side_effect = [
            stream(first_markup),
            stream(second_markup),
            stream("我查到啦，后续地点是虚构星区 Atlas。"),
        ]
        visible_chunks = []

        with (
            patch.object(llm, "get_api_key", side_effect=lambda uid, provider: "tvly-test-key" if provider == "tavily" else None),
            patch.object(llm, "get_client", return_value=client),
            patch.object(llm, "execute_web_search_tool", return_value="官方结果") as mock_search,
        ):
            reply = llm.call_model_stream(
                "agnes", "agnes-2.5-flash", 1, "sys", "搜一下", visible_chunks.append
            )

        self.assertEqual(reply, "我查到啦，后续地点是虚构星区 Atlas。")
        self.assertNotIn("<tool_call>", "".join(visible_chunks))
        self.assertEqual(mock_search.call_count, 2)

    def test_streamed_followup_search_loops_when_tool_schema_is_not_attached(self):
        import core.llm as llm

        def stream(text):
            return [SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text, tool_calls=None))])]

        markup_one = (
            "<tool_call><function=web_search_lore><parameter=query>"
            "示例游戏 Release-Q 后续"
            "</parameter></function></tool_call>"
        )
        markup_two = (
            "<tool_call><function=web_search_lore><parameter=query>"
            "示例游戏 Release-Q 目的地官方"
            "</parameter></function></tool_call>"
        )
        client = MagicMock()
        client.chat.completions.create.side_effect = [
            stream(markup_one),
            stream(markup_two),
            stream("我查到啦，官方目前没有确认后续地点。"),
        ]
        visible_chunks = []

        with (
            patch.object(llm, "get_api_key", return_value=None),
            patch.object(llm, "get_client", return_value=client),
            patch.object(llm, "execute_web_search_tool", return_value="暂未找到官方确认") as mock_search,
        ):
            reply = llm.call_model_stream(
                "agnes", "agnes-2.5-flash", 1, "sys", "示例项目之后去哪儿？", visible_chunks.append
            )

        self.assertEqual(reply, "我查到啦，官方目前没有确认后续地点。")
        self.assertEqual(mock_search.call_count, 2)
        self.assertNotIn("<tool_call", "".join(visible_chunks))
        self.assertNotIn("<function", "".join(visible_chunks))

    def test_finalizer_returns_nonempty_fallback_for_internal_only_output(self):
        import core.llm as llm

        internal_only = (
            "<think>内部推理</think>"
            "[[affinity:1; emotion:开心]], </think>"
        )
        with patch.object(llm, "apply_model_state_update"):
            reply = llm._finalize_generated_reply(
                internal_only, 123, None, None, "普通问题"
            )

        self.assertEqual(reply, llm._EMPTY_REPLY_FALLBACK)

    def test_finalize_reply_removes_state_marker_before_stray_think_close(self):
        import core.llm as llm

        with patch.object(llm, "apply_model_state_update") as update_state:
            reply = llm.finalize_reply(
                "答案在这里。[[affinity:1; emotion:开心]], </think>", 123
            )

        self.assertEqual(reply, "答案在这里。")
        update_state.assert_called_once_with(123, 1, "开心", None)

        # 流式 tool_calls 追搜测试
        stream_turn_1 = [
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id="call_s1",
                                    function=SimpleNamespace(name="web_search_lore", arguments='{"query": "二相乐园"}'),
                                )
                            ],
                        )
                    )
                ]
            )
        ]
        stream_turn_2 = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="我想起来啦！", tool_calls=None))])
        ]
        agnes_stream_client = MagicMock()
        agnes_stream_client.chat.completions.create.side_effect = [stream_turn_1, stream_turn_2]
        streamed = []
        with (
            patch.object(llm, "get_api_key", return_value="fake-key"),
            patch.object(llm, "get_client", return_value=agnes_stream_client),
            patch.object(llm, "execute_web_search_tool", return_value="社区最新剧情总结") as mock_exec_stream,
        ):
            out = llm.call_model_stream(
                "agnes",
                "agnes-2.5-flash",
                1,
                "sys",
                "阿哈和归寂",
                on_chunk=streamed.append,
            )
            self.assertEqual(out, "我想起来啦！")
            self.assertEqual("".join(streamed), "我想起来啦！")
            mock_exec_stream.assert_called_once()

    def test_model_menu_contains_capability_hints(self):
        import handlers.commands as commands

        with patch.object(commands, "get_model_name", return_value="gemini_fast"):
            provider_text, _ = commands.build_provider_menu(1)
            self.assertIn("实时上网", provider_text)
            self.assertIn("前置 Wiki 路由", provider_text)

        gemini_text, gemini_markup = commands.build_model_menu("gemini")
        self.assertIn("实时全网搜索", gemini_text)
        button_texts = [btn.text for row in gemini_markup.inline_keyboard for btn in row]
        self.assertTrue(any("🌐" in t for t in button_texts))
        self.assertTrue(any("📚" in t for t in button_texts))

        groq_text, _ = commands.build_model_menu("groq")
        self.assertIn("前置 Wiki 路由 + 数据库词条缓存", groq_text)


if __name__ == "__main__":
    unittest.main()
