import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest

from handlers.official_feed import (
    parse_preview_posts,
    bind_notification_channel,
    protect_immutable_tokens,
    restore_immutable_tokens,
    _split_text,
)


class OfficialFeedParserTests(unittest.TestCase):
    def test_parse_public_channel_text_and_photo(self):
        html = '''
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message js-widget_message" data-post="HSRCN/123">
            <div class="tgme_widget_message_bubble">
              <a class="tgme_widget_message_photo_wrap js-message_photo"
                 style="background-image:url('https://cdn.example/image.jpg')"></a>
              <div class="tgme_widget_message_text js-message_text">
                <b>前瞻直播</b><br/>兑换码：<code>ABCD1234</code>
                <a href="https://www.miyoushe.com/sr/article/1">source</a>
              </div>
            </div>
          </div>
        </div>
        '''
        posts = parse_preview_posts(html)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].post_id, 123)
        self.assertIn("前瞻直播", posts[0].text)
        self.assertIn("ABCD1234", posts[0].text)
        self.assertIn("https://www.miyoushe.com/sr/article/1", posts[0].text)
        self.assertEqual(posts[0].media_urls, ["https://cdn.example/image.jpg"])

    def test_immutable_tokens_restore_exact_codes_numbers_and_urls(self):
        original = "兑换内容 STAR-GIFT_2026/12 星琼×100，截止 2026年12月14日 https://example.com/code"
        code = "STAR-GIFT_2026/12"
        protected, mapping = protect_immutable_tokens(original, [code])
        self.assertNotIn(code, protected)
        self.assertNotIn("2026", protected)
        self.assertNotIn("https://example.com/code", protected)
        self.assertEqual(restore_immutable_tokens(protected, mapping), original)
        self.assertIsNone(restore_immutable_tokens("漏掉锁定字段", mapping))

    def test_split_text_keeps_all_characters(self):
        original = "前瞻直播公告内容" * 100
        parts = _split_text(original, 73)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), original)
        self.assertTrue(all(len(part) <= 73 for part in parts))

    def test_bind_command_stores_admin_channel_id(self):
        post = SimpleNamespace(
            chat=SimpleNamespace(type="channel", id=-1001234567890),
            text="/bindfeed",
            caption=None,
        )
        update = SimpleNamespace(channel_post=post)
        context = SimpleNamespace(
            bot=SimpleNamespace(
                id=777,
                get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator")),
            )
        )
        with patch("handlers.official_feed.set_bot_setting") as save_setting:
            asyncio.run(bind_notification_channel(update, context))
        save_setting.assert_called_once_with("official_feed_target_chat_id", "-1001234567890")


if __name__ == "__main__":
    unittest.main()
