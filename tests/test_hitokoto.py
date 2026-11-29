"""utils.hitokoto 的纯逻辑单测：一言内容清洗（不联网）。

★ 为什么钉住零宽字符：2026-11-29 真机事故的直接起因就是一言来源里带了一个
  `\u200b`（`樱花庄的宠物女孩\u200b`）。编辑器存不住零宽字符，读回时把它丢掉，
  于是"我打的字"与"编辑器里的字"差一个不可见字符 —— 发送端的精确相等判据
  永远不成立，只能拒发（那一轮 3 个目标只发出去 1 个）。
  在源头删掉是这条链路上最便宜的一环，必须有测试守住。
"""
import unittest

from unittest import mock

from utils import hitokoto


class HitokotoCleanTests(unittest.TestCase):
    """接口返回 → 拼成一行文案：零宽字符删掉、空字段回落、正文缺失返回空串。"""

    def _call(self, payload):
        resp = mock.Mock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = payload
        with mock.patch.object(hitokoto.requests, "get", return_value=resp), \
                mock.patch.object(hitokoto, "get_config",
                                  return_value={"hitokotoTypes": ["动画"]}):
            return hitokoto.request_hitokoto()

    def test_zero_width_in_from_is_removed(self):
        got = self._call({"hitokoto": "无聊的并不是时间。",
                          "from": "樱花庄的宠物女孩\u200b",
                          "from_who": "樱花庄的宠物女孩"})
        self.assertNotIn("\u200b", got)
        self.assertEqual(got, "无聊的并不是时间。 —— 樱花庄的宠物女孩 (樱花庄的宠物女孩)")

    def test_zero_width_in_quote_is_removed(self):
        got = self._call({"hitokoto": "早\u200b安", "from": "出处", "from_who": "作者"})
        self.assertEqual(got, "早安 —— 出处 (作者)")

    def test_missing_fields_fall_back(self):
        self.assertEqual(self._call({"hitokoto": "甲"}), "甲 —— 未知来源 (未知作者)")

    def test_empty_quote_returns_empty_string(self):
        """正文缺失时返回空串：绝不能返回一句"看起来像正文"的东西真发出去。"""
        self.assertEqual(self._call({"hitokoto": None, "from": "x", "from_who": "y"}), "")


if __name__ == "__main__":
    unittest.main()