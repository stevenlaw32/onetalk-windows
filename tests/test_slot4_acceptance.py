import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jieba

from onetalk.web import backend as app


class Slot4AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.hotwords = {
            "boost_terms": ["飞书", "Obsidian", "单点登录"],
            "corrections": [],
        }
        self.original_user_hotwords_file = app.USER_HOTWORDS_FILE
        app.USER_HOTWORDS_FILE = Path(self.tempdir.name) / "user_hotwords.json"
        app.USER_HOTWORDS_FILE.write_text(
            json.dumps(self.hotwords, ensure_ascii=False),
            encoding="utf-8",
        )
        app._sync_jieba_user_dict(self.hotwords["boost_terms"], [])
        app.reset_history_keywords()
        self.client = app.app.test_client()

    def tearDown(self):
        app.reset_history_keywords()
        app._sync_jieba_user_dict([], self.hotwords["boost_terms"])
        app.USER_HOTWORDS_FILE = self.original_user_hotwords_file
        self.tempdir.cleanup()

    def test_slot4_filter_excludes_noise_and_fragments(self):
        words = [
            "Obsidian",
            "继承",
            "模板",
            "是不是",
            "相当于",
            "进来",
            "很好",
            "篇文章",
            "个东西",
        ]

        filtered = app._filter_for_slot4(words)

        self.assertIn("Obsidian", filtered)
        self.assertIn("继承", filtered)
        self.assertIn("模板", filtered)
        self.assertNotIn("是不是", filtered)
        self.assertNotIn("相当于", filtered)
        self.assertNotIn("进来", filtered)
        self.assertNotIn("很好", filtered)
        self.assertNotIn("篇文章", filtered)
        self.assertNotIn("个东西", filtered)

    def test_slot4_context_bundle_builds_three_layers_without_duplicates(self):
        bundle = app._slot_context_bundle(
            {},
            {
                "clipboard_keywords": ["Obsidian", "继承", "模板", "API", "是不是"],
                "history_keywords": ["接口", "飞书"],
                "industry_terms": ["单点登录", "相当于", "进来"],
            },
        )

        self.assertIsNotNone(bundle)
        self.assertIn("# 维度一：核心术语（用户定义，稳态保护）", bundle)
        self.assertIn("飞书, Obsidian, 单点登录", bundle)
        self.assertIn("# 维度二：即时语境（本轮会话动态焦点）", bundle)
        self.assertIn("继承, 模板, API, 接口", bundle)
        self.assertNotIn("飞书, Obsidian, 单点登录\n\n# 维度二：即时语境（本轮会话动态焦点）\n飞书", bundle)
        self.assertIn("# 纠偏指令", bundle)
        self.assertIn("飞书、Obsidian、单点登录、API", bundle)

    def test_slot4_context_bundle_deduplicates_dynamic_keywords(self):
        bundle = app._slot_context_bundle(
            {},
            {
                "clipboard_keywords": ["模板", "API"],
                "history_keywords": [],
                "industry_terms": ["模板", "文档"],
            },
        )

        self.assertIn("# 维度二：即时语境（本轮会话动态焦点）\n模板, API, 文档", bundle)
        self.assertNotIn("模板, API, 模板", bundle)

    def test_prompt_preview_contains_slot4_structure(self):
        preview = app.build_prompt_preview(
            {"system_prompt": "请润色文本"},
            {
                "text": "我们需要实现单点登录和 Obsidian 集成",
                "clipboard_keywords": ["Obsidian", "模板", "API"],
                "history_keywords": ["接口"],
                "industry_terms": [],
            },
        )

        slot4_messages = [m["content"] for m in preview if "# 维度一" in m["content"]]
        self.assertEqual(1, len(slot4_messages))
        slot4 = slot4_messages[0]
        self.assertIn("飞书, Obsidian, 单点登录", slot4)
        self.assertIn("模板, API, 接口", slot4)
        self.assertIn("飞书、Obsidian、单点登录、API", slot4)

    def test_extract_llm_keywords_strips_marker(self):
        refined, keywords = app._extract_llm_keywords(
            "Obsidian 继承接口规范已整理\n[Keywords: Obsidian, 继承, 接口规范]"
        )

        self.assertEqual("Obsidian 继承接口规范已整理", refined)
        self.assertEqual(["Obsidian", "继承", "接口规范"], keywords)

    def test_extract_llm_keywords_drops_hallucinated_terms(self):
        refined, keywords = app._extract_llm_keywords(
            "润色后的文本\n[Keywords: 不存在的术语]"
        )

        self.assertEqual("润色后的文本", refined)
        self.assertIsNone(keywords)

    def test_api_process_text_uses_llm_keywords_when_present(self):
        fake_response = self._fake_llm_response(
            "Obsidian 继承接口规范已整理\n[Keywords: Obsidian, 继承, 接口规范]"
        )

        with patch.object(app, "load_llm_config", return_value=self._fake_llm_config()), \
             patch.object(app, "OpenAI", return_value=self._fake_client(fake_response)), \
             patch.object(app, "get_profile_context", return_value=self._empty_profile_context()), \
             patch.object(app, "update_user_profile"):
            resp = self.client.post(
                "/api/process_text",
                json={
                    "text": "请帮我整理 Obsidian 的继承模板",
                    "clipboard_keywords": ["Obsidian", "继承", "模板", "API"],
                },
            )

        data = resp.get_json()
        self.assertEqual(200, resp.status_code)
        self.assertTrue(data["success"])
        self.assertEqual("Obsidian 继承接口规范已整理", data["refined_text"])
        self.assertNotIn("[Keywords:", data["refined_text"])
        self.assertEqual(
            ["Obsidian", "继承", "接口规范"],
            data["history_keywords"][:3],
        )

    def test_api_process_text_falls_back_to_jieba_without_keywords_tag(self):
        fake_response = self._fake_llm_response("我们需要实现单点登录和 Obsidian 集成")

        with patch.object(app, "load_llm_config", return_value=self._fake_llm_config()), \
             patch.object(app, "OpenAI", return_value=self._fake_client(fake_response)), \
             patch.object(app, "get_profile_context", return_value=self._empty_profile_context()), \
             patch.object(app, "update_user_profile"):
            resp = self.client.post(
                "/api/process_text",
                json={
                    "text": "我们需要实现单点登录和 Obsidian 集成",
                    "clipboard_keywords": ["单点登录", "Obsidian"],
                },
            )

        data = resp.get_json()
        self.assertEqual(200, resp.status_code)
        self.assertTrue(data["success"])
        self.assertNotIn("[Keywords:", data["refined_text"])
        self.assertIn("Obsidian", data["history_keywords"])
        self.assertIn("单点登录", data["history_keywords"])

    def test_save_user_hotwords_syncs_jieba_dictionary(self):
        before_delete = list(jieba.cut("我们需要实现单点登录的功能"))
        self.assertIn("单点登录", before_delete)

        app.save_user_hotwords({"boost_terms": ["飞书", "Obsidian"], "corrections": []})
        after_delete = list(jieba.cut("我们需要实现单点登录的功能"))

        self.assertIn("单点", after_delete)
        self.assertIn("登录", after_delete)
        self.assertNotIn("单点登录", after_delete)

    @staticmethod
    def _fake_llm_config():
        return {
            "api_key": "test-key",
            "base_url": "https://example.com/v1",
            "model_name": "test-model",
            "system_prompt": "请润色文本",
        }

    @staticmethod
    def _fake_llm_response(content):
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=content),
                )
            ],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
        )

    @staticmethod
    def _fake_client(response):
        class _FakeChat:
            def __init__(self, resp):
                self.completions = self
                self._response = resp

            def create(self, **kwargs):
                return self._response

        class _FakeClient:
            def __init__(self, resp):
                self.chat = _FakeChat(resp)

        return _FakeClient(response)

    @staticmethod
    def _empty_profile_context():
        return {
            "top_industries": [],
            "top_words": [],
            "frequent_corrections": [],
            "style_desc": None,
            "top_topics": [],
            "top_errors": [],
        }


if __name__ == "__main__":
    unittest.main(verbosity=2)
