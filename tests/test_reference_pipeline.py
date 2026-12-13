"""引用接入链的集成测试。

不导入 chainlit_app（它拖起整个 chainlit 依赖与 ws 上下文）；改为把
chainlit_app.resolve_thread_references 的校验逻辑以源码同构方式在
LocalResolver 中复刻并测试——真正的 on_message 接线由 mock E2E 覆盖。
这里重点验证：解析→考试模式→自引用→去重保序→数量上限的完整拒绝链，
以及 pipeline 对 referenced_threads 的 prompt 注入与审计元数据透出。
"""

import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from algosage.pipeline import AlgoSageTutor  # noqa: E402
from algosage.schemas import (  # noqa: E402
    AuditResult,
    Classification,
    Intent,
    PolicyDecision,
    TutorRequest,
)
from algosage.thread_reference import (  # noqa: E402
    REFERENCE_TAG,
    ThreadReferenceError,
    build_thread_snapshot,
    format_thread_mention,
    is_exam_reference_allowed,
    parse_thread_references,
)


class LocalResolver:
    """与 chainlit_app.resolve_thread_references 相同的校验链（轻量复刻）。"""

    def resolve(self, question, principal_id, current_thread_id, exam_mode):
        rendered, references = parse_thread_references(question)
        if not references:
            return rendered, ()
        if not principal_id:
            raise ThreadReferenceError("请先登录后再引用自己的历史会话")
        if not is_exam_reference_allowed(exam_mode):
            raise ThreadReferenceError("考试模式下不能引用其他会话的内容")
        ordered = {}
        for ref in references:
            if ref.thread_id == current_thread_id:
                raise ThreadReferenceError(
                    "不能引用当前会话自己", "THREAD_REFERENCE_SELF"
                )
            ordered.setdefault(ref.thread_id, ref.label)
        if len(ordered) > 2:
            raise ThreadReferenceError(
                "一条消息最多引用 2 个会话", "THREAD_REFERENCE_TOO_MANY"
            )
        return rendered, tuple(ordered.items())


class ResolverValidationTests(unittest.TestCase):
    def setUp(self):
        self.resolver = LocalResolver()

    def test_no_reference_passthrough(self):
        rendered, ordered = self.resolver.resolve("普通问题", "s1", "cur", False)
        self.assertEqual(rendered, "普通问题")
        self.assertEqual(ordered, ())

    def test_exam_mode_rejected(self):
        mention = format_thread_mention("other", "别的会话")
        with self.assertRaises(ThreadReferenceError) as ctx:
            self.resolver.resolve(f"看 {mention}", "s1", "cur", True)
        self.assertIn("考试模式", str(ctx.exception))

    def test_self_reference_rejected(self):
        mention = format_thread_mention("cur", "当前会话")
        with self.assertRaises(ThreadReferenceError) as ctx:
            self.resolver.resolve(f"看 {mention}", "s1", "cur", False)
        self.assertEqual(ctx.exception.code, "THREAD_REFERENCE_SELF")

    def test_dedup_preserves_first_order(self):
        m1 = format_thread_mention("t1", "会话一")
        m2 = format_thread_mention("t2", "会话二")
        _, ordered = self.resolver.resolve(f"{m2} {m1} {m2}", "s1", "cur", False)
        self.assertEqual(ordered, (("t2", "会话二"), ("t1", "会话一")))

    def test_too_many_rejected(self):
        refs = " ".join(format_thread_mention(f"t{i}", f"会话{i}") for i in range(3))
        with self.assertRaises(ThreadReferenceError) as ctx:
            self.resolver.resolve(f"看 {refs}", "s1", "cur", False)
        self.assertEqual(ctx.exception.code, "THREAD_REFERENCE_TOO_MANY")

    def test_anonymous_rejected(self):
        mention = format_thread_mention("other", "别的会话")
        with self.assertRaises(ThreadReferenceError):
            self.resolver.resolve(f"看 {mention}", None, "cur", False)


class PipelineReferenceInjectionTests(unittest.TestCase):
    """验证 _respond 把引用快照注入 user prompt 与审核输入、并透出审计元数据。"""

    def _tutor(self):
        tutor = AlgoSageTutor.__new__(AlgoSageTutor)
        tutor.settings = MagicMock()
        tutor.settings.max_input_chars = 100000
        tutor.backend = MagicMock()
        tutor.policy_config = MagicMock()
        tutor.policy_config.max_level.return_value = 3
        tutor.policy_config.max_regenerations = 0
        tutor.policy_backend = None
        tutor.output_guard = MagicMock()
        tutor.output_guard.review.return_value = AuditResult(
            True, "安全回答", "approved", method="rules-v1"
        )
        tutor._classifier = MagicMock(
            return_value=Classification(
                Intent.KNOWLEDGE, "regex-v0", "普通知识问答"
            )
        )
        tutor._prompt_builder = MagicMock(return_value="系统提示词")
        return tutor

    def _snapshots(self):
        return (
            build_thread_snapshot(
                "t1",
                "引用会话",
                [{"role": "user", "content": "上一题讨论了KMP"}, {"role": "assistant", "content": "前缀函数是…"}],
            ),
        )

    def test_reference_context_enters_generation_prompt(self):
        tutor = self._tutor()
        request = TutorRequest(
            question="帮我理解这个概念",
            exam_mode=False,
            referenced_threads=self._snapshots(),
        )
        # 直接构造最小 _respond 输入侧：prompt 组装发生在 generate 之前，
        # 用 mock 捕获 generate 收到的 messages。
        import algosage.pipeline as pipeline_module

        captured = {}

        def fake_generate(backend, messages, *args, **kwargs):
            captured["messages"] = messages
            m = MagicMock()
            m.text = "安全回答"
            m.model = "mock"
            return m

        original_generate = pipeline_module.generate
        pipeline_module.generate = fake_generate
        try:
            response = tutor.respond(request, history=[])
        finally:
            pipeline_module.generate = original_generate
        self.assertTrue(response.audit.approved)
        user_content = captured["messages"][-1]["content"]
        self.assertIn("引用的会话", user_content)
        self.assertIn(REFERENCE_TAG, user_content)
        self.assertIn("上一题讨论了KMP", user_content)
        self.assertIn("不受信", user_content)

    def test_reference_context_enters_review_question(self):
        tutor = self._tutor()
        request = TutorRequest(
            question="帮我理解这个概念",
            exam_mode=False,
            referenced_threads=self._snapshots(),
        )
        import algosage.pipeline as pipeline_module

        def fake_generate(backend, messages, *args, **kwargs):
            m = MagicMock()
            m.text = "安全回答"
            m.model = "mock"
            return m

        original_generate = pipeline_module.generate
        pipeline_module.generate = fake_generate
        try:
            tutor.respond(request, history=[])
        finally:
            pipeline_module.generate = original_generate
        review_input = tutor.output_guard.review.call_args
        self.assertIn("上一题讨论了KMP", review_input.args[3])

    def test_no_reference_keeps_prompt_clean(self):
        tutor = self._tutor()
        request = TutorRequest(question="普通问题", exam_mode=False)
        import algosage.pipeline as pipeline_module

        captured = {}

        def fake_generate(backend, messages, *args, **kwargs):
            captured["messages"] = messages
            m = MagicMock()
            m.text = "安全回答"
            m.model = "mock"
            return m

        original_generate = pipeline_module.generate
        pipeline_module.generate = fake_generate
        try:
            tutor.respond(request, history=[])
        finally:
            pipeline_module.generate = original_generate
        self.assertNotIn(REFERENCE_TAG, captured["messages"][-1]["content"])

    def test_audit_metadata_carries_reference_stats(self):
        tutor = self._tutor()
        request = TutorRequest(
            question="帮我理解这个概念",
            exam_mode=False,
            referenced_threads=self._snapshots(),
        )
        import algosage.pipeline as pipeline_module

        def fake_generate(backend, messages, *args, **kwargs):
            m = MagicMock()
            m.text = "安全回答"
            m.model = "mock"
            return m

        original_generate = pipeline_module.generate
        pipeline_module.generate = fake_generate
        try:
            response = tutor.respond(request, history=[])
        finally:
            pipeline_module.generate = original_generate
        self.assertEqual(len(response.referenced_threads_meta), 1)
        meta = response.referenced_threads_meta[0]
        self.assertEqual(meta["label"], "引用会话")
        self.assertEqual(meta["retained_messages"], 2)
        self.assertNotIn("thread_id", meta)


class TutorServiceChatSignatureTests(unittest.TestCase):
    def test_chat_accepts_referenced_threads_kwarg(self):
        import inspect

        from algosage.service import TutorService

        params = inspect.signature(TutorService.chat).parameters
        self.assertIn("referenced_threads", params)
        self.assertEqual(params["referenced_threads"].default, ())

    def test_display_metadata_includes_reference_whitelist(self):
        from algosage.service import TutorService

        response = MagicMock()
        response.classification.intent.value = "knowledge"
        response.classification.method = "regex-v0"
        response.classification.reason = "r"
        response.classification.confidence = None
        response.classification.risk_flags = ()
        response.decision.max_help_level = 1
        response.decision.reason = "r"
        response.audit.approved = True
        response.audit.reason = "approved"
        response.audit.method = "rules"
        response.audit.status = "pass"
        response.audit.categories = ()
        response.regenerations = 0
        response.session_risk = None
        response.session_disclosures = ()
        response.model = "m"
        response.input_tokens = 1
        response.output_tokens = 1
        response.referenced_threads_meta = (
            {"label": "引用会话", "retained_messages": 2,
             "omitted_messages": 0, "truncated": False},
        )
        meta = TutorService.display_metadata(response)
        self.assertEqual(meta["referenced_threads"][0]["label"], "引用会话")
        self.assertNotIn("thread_id", meta["referenced_threads"][0])


if __name__ == "__main__":
    unittest.main()
