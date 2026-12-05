import re
import time

import requests

from utils.config import get_config
from utils.logger import setup_logger

logger = setup_logger("hitokoto")

hitokotoApi = "https://v1.hitokoto.cn/"
_SESSION = None


def _session():
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
    return _SESSION

# 一言的正文/来源/作者里真出现过零宽字符（2026-11-29：`樱花庄的宠物女孩\u200b`）。
# 它们肉眼看不见，却会让"输入读回"的精确比对永远不成立 —— 编辑器存不住零宽字符，
# 读回时把它丢掉，于是"我打的字"与"编辑器里的字"差一个不可见字符，发送端只能拒发。
# 在源头删掉：比在发送链路里逐处补救便宜，也不会把不可见字符真的发给好友。
ZERO_WIDTH_RE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")

allHitokotoTypes = {
    "动画": "a",
    "漫画": "b",
    "游戏": "c",
    "文学": "d",
    "原创": "e",
    "来自网络": "f",
    "其他": "g",
    "影视": "h",
    "诗词": "i",
    "哲学": "k",
    "抖机灵": "l",
}


def request_hitokoto():
    """请求一言 API 获取一句话"""
    config = get_config()

    types = [allHitokotoTypes[t] for t in allHitokotoTypes.keys() if t in config["hitokotoTypes"]]
    api_url = hitokotoApi
    if types:
        api_url += "?" + "&".join(f"c={code}" for code in types)

    data = None
    last_exc = None
    sess = _session()
    for attempt in range(2):
        try:
            getter = getattr(requests, "get", None)
            # 保持对测试 patch("utils.hitokoto.requests.get") 的兼容，未打桩时复用持久连接 Session
            if getter is not None and getattr(getter, "__module__", "") != "requests.api":
                response = getter(api_url, timeout=(3.0, 5.0))
            else:
                response = sess.get(api_url, timeout=(3.0, 5.0))
            response.raise_for_status()
            data = response.json()
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.25)

    if last_exc is not None:
        logger.warning("[一言] 获取失败："
                       f"{type(last_exc).__name__}: "
                       f"{' '.join(str(last_exc).split())[:120]}")
        return ""

    if not isinstance(data, dict):
        logger.warning("[一言] 接口返回的不是 JSON 对象，按取不到处理")
        return ""

    raw_from = data.get("from")
    theFrom = ZERO_WIDTH_RE.sub("", str(raw_from) if raw_from is not None else "")
    theFrom = re.sub(r"\s+", " ", theFrom).strip() or "未知来源"
    raw_who = data.get("from_who")
    theFromWho = ZERO_WIDTH_RE.sub("", str(raw_who) if raw_who is not None else "")
    theFromWho = re.sub(r"\s+", " ", theFromWho).strip() or "未知作者"
    raw_quote = data.get("hitokoto")
    quote = ZERO_WIDTH_RE.sub("", str(raw_quote or ""))
    quote = re.sub(r"\s+", " ", quote).strip()
    if not quote:
        logger.warning("[一言] 接口没返回正文，按取不到处理")
        return ""
    return f"{quote} —— {theFrom} ({theFromWho})"
