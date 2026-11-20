"""面板的视图模型 —— 把只读数据装成 B 的模板与前端轮询契约需要的形状。

为什么单独一层
--------------
面板的 HTML/JS/CSS 是从 B（``halfwaystudent/douyin-sparkflow``）**原样搬过来**的：
``static/app.js`` 每 10 秒拉一次 ``/api/ops/overview``，然后按**固定的键名**把数字写进
``[data-overview-value]`` / ``[data-account-overview]`` 那些节点。键名对不上，页面不会报错，
只会静静地停在初始值 —— 这种 bug 非常难查。

所以把「C 的运行记录/配置 → B 的键」这一步收进本模块：纯函数、可离线单测，
模板和 JSON 接口共用同一份视图模型，两边永远一致。

键名契约（改动前先看 ``static/app.js`` 的 ``render()``）
--------------------------------------------------------
``summary``   ``total, confirmed, pageEcho, receiptOnly, attention, pending,
              unprocessed, remaining, sentTotal, progressPercent, lastConfirmedAt,
              mixedRuns, runCount``
              （``mixedRuns`` 是「各账号各自最近一次」那句话的开关：首屏按它选口径，
              轮询就得跟着选同一句；``runCount`` 是那句话里的轮数）
``accounts[]`` ``uniqueId, state, stateCss, stateLabel, chip, runMissing, ownRunText,
              sendWindow, sendState, sendStateText, hasMessage, messageLines,
              total, confirmed, pageEcho, attention, pending``
              （``stateLabel``/``chip`` 不跟着发，账号从「已发送」翻成「已跳过/失败」时
              卡片会变成红边框 + 旧文字；``send*``/``message*`` 是发送时间那一行与内容摘要）
``task``      ``running, stale, ageSeconds``
``schedule``  ``nextTriggerAt, nextTriggerText, label, remainingTargets,
              hasWorkNextTrigger, dispatcher, timerStallText, timerActiveState``
              （``timerStallText`` 内含恢复用 ``systemctl`` 命令，轮询漏发它就会把
              首屏给的诊断换成一句「只能手动点立即运行」）

C 与 B 的口径差异（务必保持诚实，不许凑数）
------------------------------------------
* B 有「仅回执未确认」（``receiptOnly``）这一档：靠 HTTP 回执就认为发出去的。
  C **没有**这种成功 —— 回执在 C 里只是证据之一，归属不明时判失败。
  故 ``receiptOnly`` 恒为 0，页面上也不给它渲染卡片。
* B 有「已处理但未确认」（``unprocessed``）：账号级阻断导致本轮根本没试。
  C 每轮对每个目标都是「试了并给出裁决」，没试的目标直接算「待发送」，
  故 ``unprocessed`` 恒为 0，待发送的目标全部计入 ``pending``（不重复计数）。
* 因此每个目标恰好落在 ``confirmed`` / ``pageEcho`` / ``attention`` / ``pending`` 之一。
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from webui import store
from core import maintenance, msg_preview, proxy as proxy_mod, schedule, streak as streak_core

__all__ = [
    "DRY_RUN_LEVELS",
    "DRY_RUN_LABELS",
    "DRY_RUN_HINTS",
    "SEGMENTS",
    "STATE_LABELS",
    "STATE_CSS",
    "DISK_DANGER_FREE_BYTES",
    "DISK_WARN_FREE_BYTES",
    "account_cards",
    "age_seconds",
    "build",
    "config_rows",
    "disk_usage_view",
    "maintenance_view",
    "profile_rows",
    "prune_view",
    "entry_bucket",
    "human_left",
    "hydrate_account_cards",
    "message_lines",
    "overview_payload",
    "percent",
    "progress_pair",
    "next_due",
    "run_row",
    "schedule_fields",
    "summarize",
    "until_text",
]

# ---------------------------------------------------------------- 常量

#: 试运行三档 —— 取值必须与 ``core.douyin_im`` 的 ``DRY_RUN_OFF/SELECT/FULL`` 一致。
DRY_RUN_LEVELS: Tuple[str, ...] = ("off", "select", "full")

DRY_RUN_LABELS: Dict[str, str] = {
    "off": "真实发送",
    "select": "只选中不发送",
    "full": "输入后清空",
}

DRY_RUN_HINTS: Dict[str, str] = {
    "off": "真的把消息发出去，会改变对方的聊天记录。",
    "select": "只走到「选中好友」为止，验证会话能不能定位，不发消息。",
    "full": "把消息真的敲进编辑器、读回校验，然后清空草稿，唯独不点发送。",
}

#: 每种横幅配一个 lucide 图标名（必须存在于 ``static/lucide.min.js``）。
BANNER_ICONS: Dict[str, str] = {
    "cooldown": "hourglass",
    "quiet_window": "moon",
    "browser": "puzzle",
    "running": "loader-circle",
    "lock": "lock",
    "skipped": "circle-slash",
    "blocked": "octagon-alert",
    # 火花断签（issue #15）：这是唯一一条"已经发生、且不会自己恢复"的提醒。
    "streak": "flame",
}

#: 判定原因码（``core.strict_verify`` 的 ``R_*`` 与回执判定的码）说人话。
REASON_LABELS: Dict[str, str] = {
    "no_conv_id": "DOM 里没有选中任何会话",
    "conv_id_unreadable": "有选中态，但读不到会话 id",
    "identity_unknown": "身份信息不足以强校验",
    "identity_mismatch": "选中的是另一个人（身份对不上）",
    "title_mismatch": "选中项标题与目标不符",
    "conv_mismatch": "网络信号指向目标，但选中的不是它",
    "no_evidence": "两边都没观察到发送证据",
    # core/strict_verify.py::verify_receipt() 的三个回执级码
    "receipt_wrong_conv": "回执对上了，但选中的会话不是目标（可能发错人）",
    "receipt_failed": "页面与回执两边都说没发出去",
    "receipt_unconfirmed": "没有拿到能确认发送的回执",
    # core/douyin_im.py 输入框（Draft.js）相关的码
    "editor_missing": "页面上找不到可用的输入框（结构可能变了）",
    "editor_text_mismatch": "输入框里的字与要发的内容对不上",
    "editor_not_cleared": "输入框里上一次的字没清干净，这条先不发（免得叠着发两遍）",
    "editor_residue": "输入框里发现上一条消息的残留，这条先不发",
    # core/douyin_im.py 的登录态复检（2026-10-09 示例号 掉登录那次加的）：
    # 页面还长着 IM 的样子，回执却永远不来 —— 这不是"没发出去"，是"没登录"。
    "login_lost": "登录已失效（要重新扫码登录）",
    # 2026-10-20：回执不是信封而是 `{"decision": "KICK"}` —— 服务端把这个会话踢了。
    # 与 `login_lost` 分开说：页面看着还登录着，用户不会自己去想着重扫。
    "session_kicked": "会话被服务端踢下线（要重新扫码登录）",
}

#: 运行记录里「整轮跳过」的 ``skip_reason``（`core/tasks.py::_skip()` 的那几个码）。
#: 与 REASON_LABELS 分开：那套是「某条消息为什么没发出去」，这套是「这一轮为什么
#: 根本没干活」。原来面板直接打印英文码，中文界面里冒出一句
#: 「整轮跳过：already_sent」—— 用户看不懂，也不知道该不该管。
#: 不认识的码仍然原样带出去（不编故事），见 ``_skip_text()``。
SKIP_LABELS: Dict[str, str] = {
    "cooldown": "风控冷却还没结束",
    "quiet_window": "落在禁跑时间窗里",
    "no_such_account": "指定的账号不在配置里",
    "account_stopped": "账号都已停用",
    "already_sent": "今天已经发过了",
    "locked": "另一轮还没跑完（运行锁被占着）",
}

#: 回执来源（``core.douyin_im`` 的 ``via`` 字段）。
#: 注意 `http` 这一档的措辞：`_wait_receipt` 拿到 HTTP 回执后**最多再等 1 秒**
#: 就收工（`core/douyin_im.py` 里 `if http and time.time() - t0 > 1.0: break`），
#: 所以"只有 HTTP"不等于"会话回显里没有这条" —— 它也可能是"没等到/没采到"。
#: 写成「仅 HTTP 回执」会让用户以为另一侧看过且不认，面板不能这么暗示。
VIA_LABELS: Dict[str, str] = {
    "http+dom": "HTTP 回执 + 会话回显",
    "http": "HTTP 回执（会话回显没等到）",
    "dom": "仅会话回显（没拿到 HTTP 回执）",
    "dry-run": "试运行：输入后清空",
    # 被拦下的那两条（输入框清不干净 / 发现上一条的残留）从来没点过发送，
    # 所以既没有回执也没有回显 —— 别让页面上只显示一个 "none"。
    "none": "没发送（先拦下了）",
}

#: 证据级别（``core.strict_verify`` 的 ``LEVEL_*``）。
LEVEL_LABELS: Dict[str, str] = {
    "strong": "已送达",
    "medium": "可能已送达",
    "conflict": "反证",
    "none": "无证据",
}

SEGMENTS: Tuple[Tuple[str, str], ...] = (
    ("success", "已送达"),
    ("weak", "可能已送达"),
    ("failed", "发送失败"),
    ("pending", "待发送"),
)

#: C 的四种账号状态。B 的 CSS 只给 ``.account-console`` 写了三档配色
#: （``state-attention``/``state-paused`` 红、``state-warning``/``state-pending`` 黄、
#: ``state-healthy`` 绿），这里映射过去，不新增 B 没有的类名。
STATE_LABELS: Dict[str, str] = {
    "healthy": "正常",
    "attention": "发送失败",
    "blocked": "账号阻断",
    "idle": "尚未运行",
    "orphan": "已不在配置里",
    # 人自己在面板上停用的账号（`TASKS[].enabled=false`）。它不是故障，
    # 所以配色要"安静"，但状态文字必须显眼 —— 否则"今天怎么没发"会被当成 bug 去查。
    "stopped": "已停用",
}

STATE_CSS: Dict[str, str] = {
    "healthy": "healthy",
    "attention": "attention",
    "blocked": "paused",
    "idle": "pending",
    "orphan": "pending",
    "stopped": "stopped",
}

#: ``status-chip`` 的配色（B 的三档）。
STATE_CHIP: Dict[str, str] = {
    "healthy": "success",
    "attention": "danger",
    "blocked": "danger",
    "idle": "warning",
    "orphan": "info",
    "stopped": "info",
}

_LEVEL_STRONG = "strong"
_LEVEL_MEDIUM = "medium"

#: 登录状态通过时的状态码（见 ``core.douyin_im`` 的 ``STATUS_*``）。
_GATE_OK = "READY"

#: "重新登录后会自动补发"的统一说法。补发由 ``webui/app.py::_requeue_after_relogin`` 做，
#: 它**只对"今天一条都没成功发出去"的账号撤记账**（已经发过的账号不重复补发），
#: 所以文案必须带上这个前提，否则用户会以为"重扫一次今天就会再发一遍"。
_REQUEUE_NOTE = "（今天还没成功发出去的话，登录成功后会自动补发一次）"


# ---------------------------------------------------------------- 小工具


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """同时支持 dataclass（``store.RunRecord`` 等）与普通 dict —— 单测可以只喂字典。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _jsonable(info: Any) -> Dict[str, Any]:
    """``quiet_window.check()`` 的结果里带 ``datetime.time`` 元组，不能直接进 JSON/运行记录。

    ``core.quiet_window.summary()`` 已经是白名单版本；这里再兜一层，
    免得将来 ``check()`` 多出别的不可序列化字段时又在写运行记录那一步炸掉。
    """
    if not isinstance(info, dict):
        return {}
    return {
        key: ("" if value is None else value)
        for key, value in info.items()
        if isinstance(value, (str, int, float, bool)) or value is None
    }


def percent(part: Any, total: Any) -> int:
    """半向上取整的百分比 —— 与 B 的模板/JS 用**同一个**算法，避免两处数字打架。"""
    try:
        part_value = float(part or 0)
        total_value = float(total or 0)
    except (TypeError, ValueError):
        return 0
    if total_value <= 0:
        return 0
    return int((part_value * 100.0 / total_value) + 0.5)


def progress_pair(confirmed: Any, sent: Any, total: Any) -> Tuple[int, int]:
    """返回 ``(已送达百分比, 可能已送达百分比)``；两段加起来不超过 100。"""
    strong = percent(confirmed, total)
    weak = max(0, percent(sent, total) - strong)
    return strong, weak


def entry_bucket(entry: Dict[str, Any]) -> str:
    """一条发送明细归到哪个模式：``success`` / ``weak`` / ``failed``。"""
    if not bool(entry.get("ok")):
        return "failed"
    return "success" if _text(entry.get("level")) == _LEVEL_STRONG else "weak"


def _reason_text(reason: str) -> str:
    """判定原因说人话；不认识的码原样带出去（不编故事）。"""
    if not reason:
        return ""
    if reason in REASON_LABELS:
        return REASON_LABELS[reason]
    return reason


def _skip_text(reason: str) -> str:
    """整轮跳过的人话（同上：不认识的码原样带出去）。"""
    if not reason:
        return ""
    return SKIP_LABELS.get(reason, reason)


def _segment_row(target: str, bucket: str, **extra: Any) -> Dict[str, Any]:
    """明细行的统一形状：模板直接读，不用为缺失键做兼容。"""
    row: Dict[str, Any] = {
        "target": _text(target, "（未命名目标）"),
        "ok": False,
        "level": "",
        "level_text": "",
        "reason": "",
        "reason_text": "",
        "via": "",
        "via_text": "",
        "at_text": "",
        "message_id": "",
        "dry_run": "",
        "rate_limited": False,
        "bucket": bucket,
    }
    row.update(extra)
    return row


def _target_rows(entries: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for entry in entries:
        reason = _text(entry.get("reason"))
        via = _text(entry.get("via"))
        level = _text(entry.get("level"))
        ok = bool(entry.get("ok"))
        rows.append(
            {
                "target": _text(entry.get("target"), "（未命名目标）"),
                "ok": ok,
                "level": level,
                "level_text": LEVEL_LABELS.get(level, level or "—"),
                "reason": reason,
                "reason_text": _reason_text(reason),
                "via": via,
                "via_text": VIA_LABELS.get(via, via or "—"),
                "at_text": _text(entry.get("at_text")),
                "message_id": _text(entry.get("message_id")),
                "dry_run": _text(entry.get("dry_run")),
                "rate_limited": bool(entry.get("rate_limited")),
                "bucket": "success" if ok and level == _LEVEL_STRONG else ("weak" if ok else "failed"),
            }
        )
    return rows


# ---------------------------------------------------------------- 账号卡


def _record_account(record: Any, snapshot: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """在某一轮记录里找这个账号的结果（先按 unique_id、再按用户名）。"""
    unique_id = _text(snapshot.get("unique_id"))
    username = _text(snapshot.get("username"))
    for account in _get(record, "accounts") or []:
        if not isinstance(account, dict):
            continue
        if unique_id and _text(account.get("unique_id")) == unique_id:
            return account
        if username and _text(account.get("username")) == username:
            return account
    return None


def _account_state(
    *,
    ready: bool,
    gate: str,
    status: str,
    attempted: int,
    failed: int,
) -> str:
    """账号整体状态。判定顺序就是「先看能不能跑，再看跑得怎么样」。

    * ``blocked`` —— 根本没法干活：没 cookie、登录状态没过（登录失效等）、
      上一轮被整账号跳过，或者失败了但**一条都没发出去**（浏览器没起来之类）。
    * ``attention`` —— 干了活但有失败的目标，或者整轮异常结束（error）。
    * ``healthy`` —— 有成功（已送达或可能已送达）。
    * ``idle`` —— 还没跑过。
    """
    if not ready:
        return "blocked"
    if gate and gate != _GATE_OK:
        return "blocked"
    if status == "skipped":
        return "blocked"
    if status == "error" and attempted <= 0:
        return "blocked"
    if status == "error":
        # ★ 「整轮 error」不许算 healthy。error 是**这一轮异常结束**（浏览器崩了、
        # 账号级异常），而 `core/schedule.py::select` 只把 `skipped` 当"当天名额还在"
        # —— 已经记账的 error 意味着**剩余目标当天不会再重试**。
        # 老判定只看 failed：一条失败都没有、发出去了几条，就画成绿色健康，
        # 屏幕上和"整轮跑完"长得一模一样（2026-10-11 线上就这样骗过一次）。
        return "attention"
    if failed > 0:
        return "attention"
    if attempted > 0:
        return "healthy"
    return "idle"


def _account_state_for(data: Dict[str, Any], *, ready: bool, gate: str, status: str,
                       attempted: int, failed: int, login_lost: bool = False) -> str:
    """和 ``_account_state`` 一样，只是先认「只在运行记录里、配置里已经没了」这一档。"""
    if data.get("orphan"):
        return "orphan"
    # 运行期掉登录：页面上一切正常、发送却永远拿不到回执，最后一条都没发出去。
    # 这既不是"干了活有几个失败"（attention），也不是登录状态没过（gate 仍是 READY），
    # 而是**根本上没法干活** —— 按 blocked 处理，卡片给出重新扫码的指引。
    if login_lost:
        return "blocked"
    return _account_state(
        ready=ready, gate=gate, status=status, attempted=attempted, failed=failed
    )


def schedule_fields(unique_id: str, send_time: str = "", *, when=None,
                    enabled: bool = True) -> Dict[str, Any]:
    """一个账号「什么时候发」的展示行 —— 面板上的时间输入框与今日状态都用它。

    ★ 判定逻辑**一律走 `core.schedule`**，这里只把结果翻成人话。面板写着
    "今天 08:07 发"、调度就真的在 08:07 发，必须是同一份计算 ——
    否则用户看到的和实际发生的对不上，是最伤信任的一类 bug。

    读状态文件是每张卡一次小文件读（≤10 个账号、只在渲染首页时发生），
    刻意不做缓存：缓存要么跨请求读到旧状态，要么得引入失效逻辑，
    都比这一次 `open()` 贵。

    ``enabled=False`` 是**人自己停用的**（`TASKS[].enabled=false`）：调度器根本不把它
    放进 `due`（见 `core/schedule.py` 的 `paused` 那一堆），所以这里不能再写
    "等 17:20 到点"——那会让人以为到点就会发。仍算出 `due_text`，是为了说明
    "本来该在什么时候发"，方便判断要不要恢复。
    """
    uid = _text(unique_id)
    when = when or schedule.now()
    if not uid:
        # 没有抖音号就没有 key —— 无从谈起"今天发过没有"，别假装知道。
        return {
            "send_time": "", "send_time_custom": False, "send_window": "",
            "send_due": "", "send_state": "unknown", "send_state_text": "没有抖音号，无法排期",
            "send_sent_at": "",
        }
    # ★ jitter 必须跟定时任务用同一个来源（`core/tasks.py` 传的是
    # `config["scheduleJitterMinutes"]`，落盘就是 `SCHEDULE_JITTER_MINUTES`）。
    # 不传的话 `plan_for` 吃默认 15 分钟，而 `core/schedule.py` 把 span 算进了
    # 浮动哈希 —— 只要用户把浮动调成别的值，面板写的时刻就和真正发送的时刻
    # 对不上（默认值恰好相等，所以这个 bug 平时隐身）。
    plan = schedule.plan_for(
        {"unique_id": uid, "time": _text(send_time)},
        when=when,
        jitter=schedule.jitter_minutes_env(),
    )
    if not enabled:
        return {
            "send_time": plan["time"],
            "send_time_custom": bool(plan["custom"]),
            "send_window": schedule.window_text(plan),
            "send_due": plan["due_text"],
            "send_state": "stopped",
            "send_state_text": f"已停用：不会自动发送（本来该在 {plan['due_text']} 前后）",
            "send_status": "",
            "send_sent_at": "",
        }
    state = schedule.load_state()
    record = schedule.entry_for(state, uid, when)
    status = str((record or {}).get("status") or "")
    if record and status == schedule.STATUS_SKIPPED:
        # 「跳过」= 登录状态没过 / 命中风控，一条都没发出去，当天名额还在，
        # 下一次定时检查会再试（见 core.schedule.select）。文案必须和「已发」区分开，
        # 否则用户以为今天已经发过了，其实一条都没有。
        #
        # ★ 但"下一次定时检查会重试"只到**试满上限**为止（`SCHEDULE_SKIP_RETRY_MAX`，
        #   默认 6 次）：到上限后 `select()` 当天不再踹它，面板再写"会重试"就是骗人。
        #   判定一律复用 `schedule.skip_retry_exhausted()`（上限可能被 env 改，
        #   别在这里比数字）；老记录没有 `attempts` 字段 → 它按"没到上限"处理，
        #   文案与从前完全一致。
        clock = str(record.get("sent_at") or "")[11:16]
        state_key = "due"
        if schedule.skip_retry_exhausted(record, day=schedule.day_of(when)):
            try:
                tries = max(0, int(float(record.get("attempts") or 0)))
            except (TypeError, ValueError, OverflowError):
                # 计数写坏时显示上限值：能走到这个分支说明判定已经认为"到上限了"。
                tries = schedule.skip_retry_max_env()
            state_text = (
                f"今天 {clock} 起已经试了 {tries} 次都没发出去，今天不再自动重试；"
                "明天会照常重试，现在重新扫码登录可以马上补发"
            )
        else:
            state_text = f"今天 {clock} 试过一次但没发出去，5 分钟内会自动重试"
    elif record:
        clock = str(record.get("sent_at") or "")[11:16]
        label = schedule.STATUS_LABELS.get(status, "已处理")
        # 配色必须跟结论走：记成 error 的那天再涂成「已发」的绿色，等于把
        # 「今天发过了」这句假话又说了一遍（issue #21）。认不出的状态用中性色。
        if status == schedule.STATUS_ERROR:
            state_key = "error"
        elif status == schedule.STATUS_OK:
            state_key = "sent"
        else:
            state_key = "unknown"
        # 来源翻译成中文（timer → 定时任务）。这里从前直接印 `record['source']`，
        # 页面上就出现「今天 17:30 已发（timer）」。
        state_text = f"今天 {clock} {label}（{store.source_text(record.get('source') or '手动')}）"
    elif when >= plan["due_at"]:
        # 到点了但还没发：只有"今天一个定时检查都没敲到"或"刚跨过时间点"才会看到，
        # 文案要说明"不用管，下一轮定时检查就发"，否则用户会以为卡住了。
        state_key = "due"
        state_text = f"该发了（{plan['due_text']}），等下一次自动检查"
    else:
        state_key = "waiting"
        state_text = f"等 {plan['due_text']} 到点"
    return {
        "send_time": plan["time"],
        "send_time_custom": bool(plan["custom"]),
        "send_window": schedule.window_text(plan),
        "send_due": plan["due_text"],
        "send_state": state_key,
        "send_state_text": state_text,
        "send_status": status,
        "send_sent_at": str((record or {}).get("sent_at") or ""),
    }


def next_due(accounts: Sequence[Any] = (), *, when=None) -> Optional[Dict[str, Any]]:
    """全部账号里最近的一个"今天还没发"的到点时刻 —— 面板的"下次自动触发"显示它。

    timer 现在每 5 分钟敲一次门（`OnCalendar=*:0/5`），照抄 timer 的心跳等于什么
    都没说（永远是"5 分钟内"）。真正有意义的是**下一个发出去的会是谁、几点**。

    返回 ``None`` 表示今天没有账号还会发了（都发过了）—— 面板要能说出这句话，
    而不是继续画一个明天的时间让人以为今天还有。
    """
    when = when or schedule.now()
    state = schedule.load_state()
    best: Optional[Dict[str, Any]] = None
    for item in accounts or []:
        uid = _text(_get(item, "unique_id"))
        if not uid:
            continue
        if not bool(_get(item, "enabled", True)):
            # 停用的账号根本不进派发（`core/schedule.py` 的 `paused` 那一堆）。
            # 把它算进"下一个"会让面板永远指着一个不会发生的时刻，用户守着等。
            continue
        # 今天已经记过账的账号不会再发 —— 不排除掉的话"下次"会一直指向一个
        # 已经发生过、且今天不会再发生的时间。
        #
        # ★ 口径必须与定时任务一致（`core.schedule.select`）：`skipped` 是
        #   "登录状态没过 / 命中风控，一条都没发出去"，当天名额还在、下一次定时检查还会再试。
        #   把它算成"今天发过了"，面板就会一边显示该账号「下一次定时检查会重试」、
        #   一边在顶上写「今天该发的都发完了」（2026-10-09 示例号 掉登录时就是这样）。
        record = schedule.entry_for(state, uid, when)
        exhausted = False
        if record is not None:
            if _text(record.get("status")) != schedule.STATUS_SKIPPED:
                continue
            # ★ 试满上限的 `skipped` 当天**不再 due**（与 `select()` 同一判定）：它今天
            #   不会再被定时检查踹起来，所以"下一个"要落到**明天**。仍按今天算的话，面板
            #   会写"等下一次检查就发"——而那个检查今天根本不会发生。
            exhausted = schedule.skip_retry_exhausted(record, day=schedule.day_of(when))
        # jitter 同 `schedule_fields`：面板的"下次自动触发"必须和定时任务同一口径，
        # 否则用户按面板的时间守着，实际却被抖到别的时刻。
        plan = schedule.plan_for(
            {"unique_id": uid, "username": _text(_get(item, "username")),
             "time": _text(_get(item, "send_time"))},
            when=when + timedelta(days=1) if exhausted else when,
            jitter=schedule.jitter_minutes_env(),
        )
        if exhausted:
            plan["exhausted"] = True
        if best is None or plan["due_at"] < best["due_at"]:
            best = plan
    if best is None:
        return None
    name = _text(best.get("username")) or _text(best.get("unique_id"))
    due = best["due_at"]
    imminent = when >= due
    exhausted = bool(best.get("exhausted"))
    return {
        "name": name,
        "at": due.isoformat(timespec="seconds"),
        "due_text": best["due_text"],
        "imminent": imminent,
        # 明天才轮到的账号（今天试满上限了）不能沿用"今天 HH:MM"的文案。
        "exhausted": exhausted,
        # 过点了还没发是常态（定时检查每 5 分钟才响一次），文案要把这件事说清楚，
        # 否则用户会以为卡住了、去点"立即运行"。
        "text": (
            f"下一个 {name}：今天已经试到上限，明天 {best['due_text']} 再试"
            if exhausted else
            f"下一个 {name}：已过 {best['due_text']}，下一次自动检查就会发"
            if imminent else
            f"下一个 {name}：今天 {best['due_text']}"
        ),
    }


def build_account(snapshot: Any, record: Any = None) -> Dict[str, Any]:
    """把「配置里的账号」与「最近一轮的运行结果」合成一张账号卡。"""
    data = snapshot.as_dict() if hasattr(snapshot, "as_dict") else dict(snapshot or {})
    account = _record_account(record, data)

    entries_raw = list((account or {}).get("entries") or [])
    entries = _target_rows(entries_raw)
    buckets: Dict[str, List[Dict[str, Any]]] = {"success": [], "weak": [], "failed": [], "pending": []}
    for row in entries:
        buckets[entry_bucket(row)].append(row)

    confirmed = len(buckets["success"])
    weak = len(buckets["weak"])
    failed = len(buckets["failed"])

    sent_ok = _get(account, "sent_ok")
    sent_fail = _get(account, "sent_fail")
    truncated = bool(_get(account, "entries_truncated"))
    if truncated:
        # 明细被 ENTRY_CAP 截断时以运行记录的汇总数为准（否则数字会显得比实际好）
        confirmed = max(confirmed, _int(sent_ok))
        failed = max(failed, _int(sent_fail))

    # 会话列表里没出现的目标、以及选中失败的目标，都没有 entry —— 单独补进「发送失败」
    for name, reason in (
        (
            _get(account, "missing") or [],
            "没在会话列表里出现（可能已不是好友，或备注名变了）",
        ),
        (_get(account, "select_failed") or [], "选中失败（DOM 里定位不到这个会话）"),
    ):
        for item in name:
            label = _text(item)
            if not label:
                continue
            failed += 1
            buckets["failed"].append(
                _segment_row(label, "failed", reason=reason, reason_text=reason)
            )

    targets = [_text(item) for item in (data.get("targets") or []) if _text(item)]
    run_targets = [_text(item) for item in (_get(account, "targets") or []) if _text(item)]
    total = max(len(targets), len(run_targets), _int(data.get("target_count")))
    # 配置里的目标数可能比运行记录里的少（上一轮发完，回头把 TASKS 改小了），
    # 那时分母会出现「已发送 380/2」这种超过 100% 的怪数。分母至少得容得下这一轮
    # 真正处理过的目标数——四个模式加起来仍然恰好等于 total，进度条也不会超过 100%。
    total = max(total, confirmed + weak + failed)

    # 「待发送」以减法为准（每个目标恰好落在一档里，四个数加起来必然等于 total）；
    # 能点名到具体目标的就写进 pending 模式，点不出名字的只计数、不编名字。
    attempted = confirmed + weak + failed
    pending = max(0, total - attempted)
    covered = {row["target"] for row in entries}
    for name in list(targets) + [item for item in run_targets if item not in targets]:
        if len(buckets["pending"]) >= pending:
            break
        if name not in covered:
            buckets["pending"].append(_segment_row(name, "pending", level_text="待发送"))
            covered.add(name)

    sent = confirmed + weak
    strong_pct, weak_pct = progress_pair(confirmed, sent, total)

    ready = bool(data.get("ready"))
    gate = _text(data.get("gate")).upper()
    status = _text(data.get("status")).lower()
    orphan = bool(data.get("orphan"))
    # 人自己停用的账号（`TASKS[].enabled=false`，缺键 = 启用）。停用的账号照旧有
    # 配置、cookie 和上一轮的结果 —— 只是调度器不再自动发它。
    enabled = bool(data.get("enabled", True))
    # 「运行期掉登录」/「一条都没送达」只写在运行记录的账号结果里
    # （`core/tasks.py` 的 `out["error"]`），配置快照 `data` 上没有这个字段
    # —— 必须从 `account` 上取。
    account_error = str(_get(account, "error") or "")
    login_lost = account_error.startswith("login_lost")
    # 服务端把会话踢下线（回执 `{"decision": "KICK"}`）：和掉登录一样是"账号级、
    # 今天别再试"，但原因不同 —— 页面还长着 IM 的样子，是服务端单方面踢了这个会话。
    kicked = account_error.startswith("session_kicked")
    nothing_sent = account_error.startswith("nothing_sent")
    # 登录状态阶段就判出「登录态已死」的那一档（core/tasks.py 的 GATE_DEAD_STATUSES）：
    # 一条都没发出去、当天也不会再重试 —— 和 login_lost 一样是"根本上没法干活"。
    login_dead = account_error.startswith("login_dead")
    state = _account_state_for(
        data, ready=ready, gate=gate, status=status, attempted=attempted, failed=failed,
        login_lost=login_lost or kicked or nothing_sent or login_dead,
    )
    if not enabled and not orphan:
        # 停用压过一切运行态：那些"需要处理/账号阻断"讲的是**停用之前**发生的事，
        # 而这张卡现在要回答的是"今天为什么没发" —— 答案是"我把它停了"。
        # 上一轮的问题仍然在 issues 里列着，恢复后照旧看得见。
        state = "stopped"

    issues: List[Dict[str, str]] = []
    # orphan 卡不往 issues 里塞东西：模板在卡头下面已经有一段说明，
    # 这里只保留"上一轮到底怎么了"的事实（登录状态、被跳过），标题也换成"它上一轮的情况"。
    if not ready and not orphan:
        issues.append(
            {
                "level": "danger",
                "text": _text(data.get("cookie_message")) or "没有可用的 cookie，该账号会被跳过",
            }
        )
    if gate and gate != _GATE_OK:
        text = f"上次登录状态：{_text(data.get('gate_text'), gate)}"
        if gate in ("EXPIRED", "LOGGED_OUT"):
            # 登录失效是**唯一**能一眼看出该怎么办的登录状态失败：重新扫码。
            # 只说"上次登录状态：登录已失效"用户还得自己猜下一步做什么。
            text += " —— 到下面「扫码登录」用这个账号重新扫一次即可" + _REQUEUE_NOTE
        if login_dead:
            # 登录态已死时定时器**当天不会再拿这份 cookie 重开浏览器**
            # （core/tasks.py 的 GATE_DEAD_STATUSES）。用户会看到"今天不再试了"，
            # 得说清楚为什么、以及"重新登录后当天照样补发"，否则会以为整天报废了。
            text += "；本轮一条都没发出去，今天不会再重试（拿失效的登录态反复开浏览器只会喂大风控）"
        issues.append({"level": "danger", "text": text})
    if login_lost:
        # 与"登录状态没过"分开说：登录状态是**操作前**就看出来的，这条是**发送时**才暴露的
        # ——页面还长着 IM 的样子（列表、输入框、发送按钮都在），点击也"成功"，
        # 但服务端不认这个登录态，于是每条都拿不到回执，一条也没发出去。
        # 发送中途才失效时，前面几条是真的发出去了：文案不能一律说"一条都没发出去"
        # （core/tasks.py 记的是「本轮发送成功 N 条」，面板得跟运行记录对得上）。
        sent_note = (f"本轮已送达 {sent}/{total} 条，剩下的没发出去" if sent
                     else "一条都没发出去")
        issues.append({
            "level": "danger",
            "text": f"上一轮登录已失效（服务器不认这次登录），{sent_note} —— "
                    "到下面「扫码登录」用这个账号重新扫一次即可；"
                    "重新登录成功后会自动补发一次（不用手点「立即运行」，但只补"
                    "今天还没成功发出去的账号）",
        })
    elif kicked:
        # 与「掉登录」分开说：这一档是**服务端单方面把会话踢下线**（回执
        # `{"decision": "KICK"}`），页面还长着 IM 的样子、点发送也"成功"，但回执
        # 永远不来。当成普通失败重试只会白等 20 秒再烧掉一条名额
        # （2026-10-20 两个账号整天没发出去就是这个形状）。
        sent_note = (f"本轮被踢之前已送达 {sent}/{total} 条，剩下的没发出去" if sent
                     else "一条都没发出去")
        issues.append({
            "level": "danger",
            "text": f"上一轮被服务器踢下线，{sent_note} —— "
                    "这个账号的登录态已经作废，到下面「扫码登录」重新扫一次即可" + _REQUEUE_NOTE,
        })
    elif nothing_sent:
        # 更隐蔽的一档：登录状态当时还是 READY、校验全 strong、输入也对，抖音那边
        # 一条都不收（响应体是空的，或者解不出 code）—— 页面看着一切正常。
        # 2026-10-10 🌈示例号🌈 就是这样：运行记录里 sent_ok=0 / sent_fail=3。
        issues.append({
            "level": "danger",
            "text": "上一轮一条都没送达（每个目标都没拿到服务器回执，而当时登录状态还是正常的）—— "
                    "通常是登录已被服务端作废或风控拦截；"
                    "到下面「扫码登录」重新扫一次" + _REQUEUE_NOTE,
        })
    if status == "error" and not orphan and not (login_lost or kicked or nothing_sent or login_dead):
        # 整轮异常结束（浏览器崩了 / 账号级异常）—— 和"被跳过""登录失效"分开说。
        # 已经发出去的部分算数，剩下的目标**当天不会再重试**（`core/schedule.py::select`
        # 只把 skipped 当"名额还在"，error 等同于"今天办过了"）。
        # 文案要给出"发了几条、还剩几条+怎么办"，只说"本轮异常"用户既不知道
        # 已经发出去多少、也不知道要不要手动补一轮。
        failed_note = f"，其中 {failed} 条失败" if failed else ""
        issues.append({
            "level": "danger",
            "text": f"本轮异常结束：已发 {sent}/{total}{failed_note}，剩余目标没有重试"
                    " —— 确认账号状态后再点「立即运行」补一轮",
        })
    if status == "skipped":
        issues.append({"level": "warning", "text": "上一轮该账号被跳过"})
    if truncated:
        issues.append(
            {
                "level": "warning",
                "text": f"这一轮的明细只记录了前 {len(entries_raw)} 条（超出上限），总数以运行记录里的汇总为准",
            }
        )

    return {
        # ---- 配置与凭据（不含任何 cookie 值）
        "unique_id": _text(data.get("unique_id")),
        "username": _text(data.get("username"), "未命名账号"),
        "fingerprint": _text(data.get("fingerprint")),
        "targets": targets or run_targets,
        "target_count": total,
        "cookie_configured": _int(data.get("cookie_configured")),
        "cookie_names": [_text(item) for item in (data.get("cookie_names") or [])],
        "cookie_message": _text(data.get("cookie_message")),
        # 账号专属发送内容（空串 = 没配过，走全局模板）。面板把它填进输入框；
        # 顺手给一个布尔，模板里就不用再写一次判断。
        "message": _text(data.get("message")),
        "has_message": bool(_text(data.get("message"))),
        "message_lines": message_lines(_text(data.get("message"))),
        # 发送时间（每账号可自定义，见 core/schedule.py）。
        **schedule_fields(data.get("unique_id"), _text(data.get("send_time")),
                          enabled=enabled),
        "ready": ready,
        "orphan": orphan,
        "enabled": enabled,
        # 这个账号的出口原文（TASKS[].proxy，issue #18）。只给 _attach_proxy 算遮掩版
        # 与"改回全局"按钮用；模板与轮询只准读 proxy_text / proxy_mask。
        "proxy": _text(data.get("proxy")),
        "gate": gate,
        "gate_text": _text(data.get("gate_text"), store.gate_label(gate)),
        "status": status,
        "status_text": _text(data.get("status_text"), store.status_label(status)),
        "last_run_id": _text(data.get("last_run_id")),
        "last_run_text": _text(data.get("last_run_text")),
        # ---- 本轮（数字来自哪一轮也一并带出去，避免"这是哪次的数据"说不清）
        "run_id": _text(_get(record, "run_id")),
        "run_text": _text(_get(record, "started_text")) or _text(_get(record, "run_id")),
        # 这一轮里没有它：每个账号可以有自己的发送时间，所以"最近一轮里没有这个账号"
        # 是常态。模板据此说明"不是它没发，而是这一轮没轮到它"，别让 0 装作事实。
        "run_missing": record is not None and account is None,
        "own_run_id": "",
        "own_run_text": "",
        "dry_run": _text(_get(record, "dry_run"), "off"),
        "dry_run_text": DRY_RUN_LABELS.get(_text(_get(record, "dry_run"), "off"), ""),
        # ---- 计数（每个目标恰好落在一档里）
        "total": total,
        "confirmed": confirmed,
        "weak": weak,
        "pageEcho": weak,
        "failed": failed,
        "attention": failed,
        "pending": pending,
        "sent": sent,
        "strong_pct": strong_pct,
        "weak_pct": weak_pct,
        "sent_pct": percent(sent, total),
        # ---- 状态与配色
        "state": state,
        "state_label": STATE_LABELS[state],
        "state_css": STATE_CSS[state],
        "chip": STATE_CHIP[state],
        # ---- 明细
        "segments": buckets,
        "segment_counts": {key: len(buckets[key]) for key, _label in SEGMENTS},
        "issues": issues,
    }


def _snapshot_dict(snapshot: Any) -> Dict[str, Any]:
    if hasattr(snapshot, "as_dict"):
        return dict(snapshot.as_dict())
    return dict(snapshot or {})


def _own_record(pool: Sequence[Any], data: Dict[str, Any]) -> Any:
    """池子里（新→旧）**第一条出现过这个账号**的轮次 —— 也就是它自己的最近一次。"""
    for item in pool:
        if _record_account(item, data) is not None:
            return item
    return None


def account_cards(
    snapshots: Sequence[Any],
    record: Any = None,
    *,
    records: Sequence[Any] = (),
    per_account: bool = False,
) -> List[Dict[str, Any]]:
    """把账号列表变成卡片。

    ``per_account=True``（总览页）：每张卡取**它自己最近参与过的那一轮**。每个账号
    可以有自己的发送时间（`core/schedule.py` 的定时任务每 5 分钟只为当时到点的账号跑
    一轮），于是"全局最近一轮"里通常只有一两个账号。2026-10-07 线上就这么骗了用户
    一回：示例号 17:35 已经 4/4 已送达，20:35 那一轮只跑了别的账号，它的卡立刻变成
    「待发送 4 / 还没跑过」。

    ``per_account=False``（运行记录页）：所有卡冻在 ``record`` 那一轮 —— 那一页讲的
    就是"选中的那一轮"。两种情况都会去 ``records`` 里找出账号**自己**的那一轮，写进
    ``own_run_id``/``own_run_text``，好让模板解释"这一轮没有轮到它"。
    """
    pool = [item for item in (records or ()) if item is not None]
    cards: List[Dict[str, Any]] = []
    for snapshot in snapshots or []:
        data = _snapshot_dict(snapshot)
        own = _own_record(pool, data)
        chosen = own if (per_account and own is not None) else record
        if chosen is None and pool:
            chosen = pool[0]
        card = build_account(snapshot, chosen)
        if own is not None and own is not chosen:
            card["own_run_id"] = _text(_get(own, "run_id"))
            card["own_run_text"] = _text(_get(own, "started_text")) or _text(_get(own, "run_id"))
        cards.append(card)
    return cards


# ---------------------------------------------------------------- 连续天数（issue #15）


def _attach_proxy(cards: List[Dict[str, Any]], cfg: Any, state: Any) -> Dict[str, Any]:
    """给每张账号卡挂上"这个号走哪个出口"（issue #18），并算出"谁和谁共用一个出口"。

    卡上只放遮掩后的形态：`proxy_text` 是 host:port（或「直连」），`proxy_mask` 是带
    `***` 的完整地址（只用作输入框的 placeholder）—— 出口地址里通常带口令，页面上
    不能出现第二份明文。`card["proxy"]` 是原文，只给保存/自检链路用，模板不许渲染它。

    返回值不是"直连的账号数"（旧写法只统计直连，配了全局代理的两个号共用同一个出口
    反而一条提醒都没有 —— issue #20），而是**人最多的那一组共用出口**：

        {count: n, kind: "direct"|"proxy", label: host:port, key: 隐藏键}

    `count < 2` 表示没有可提醒的共用；`key` 只随出口变化（出口换了，提醒该重新出现）。
    """
    global_raw = proxy_mod.normalize(_get(cfg, "proxyAddress"))
    groups: Dict[str, int] = {}
    for card in cards:
        own = proxy_mod.normalize(card.get("proxy"))
        effective = own or global_raw
        card["proxy_text"] = proxy_mod.describe(effective)
        card["proxy_mask"] = proxy_mod.mask(own)
        card["proxy_source"] = proxy_mod.source_text(own, global_raw)
        record = proxy_mod.state_for(card.get("unique_id"), state)
        ip = _text(record.get("ip"))
        at = _text(record.get("at"))
        at_text = store.fmt_stamp(at) if at else ""
        card["proxy_check_ip"] = ip
        if ip:
            card["proxy_check_text"] = (
                f"上次自检 {ip}（{at_text}）" if at_text else f"上次自检 {ip}"
            )
        else:
            card["proxy_check_text"] = "还没自检过：点「自检」看这个出口现在是什么 IP"
        if card.get("orphan") or not card.get("enabled", True):
            # 停用/孤儿账号不会真的发出去，不参与"共用出口"的判断。
            continue
        groups[effective] = groups.get(effective, 0) + 1
    best_effective, count = "", 0
    for effective, size in groups.items():
        if size > count:        # 人最多的一组；同票保持插入顺序（先配的先算）
            best_effective, count = effective, size
    if count < 2:
        return {"count": 0, "kind": "direct", "label": "", "key": ""}
    kind = "proxy" if best_effective else "direct"
    label = proxy_mod.describe(best_effective)
    return {
        "count": count,
        "kind": kind,
        "label": label,
        "key": f"proxy_shared:{kind}:{label}",
    }

def _attach_streak(cards: Sequence[Dict[str, Any]], data: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 core.streak 的结果贴到账号卡上（一张卡一份）。

    连续天数只能从运行记录算，而运行记录是「这个账号自己最近一轮」之外的另一条数据源 ——
    所以它不参与 build_account（那里只讲一轮的成败），单独挂一个 streak 子树。
    core.streak 返回的 item 只有结构化字段，这里补一个现成的一句话 text：
    模板与 10 秒轮询（/api/ops/overview 的 streakTargets[].text）必须用同一句话，
    否则首屏写「断签 2 天（上次 10-21）」、轮询后变成另一种写法，用户会以为数据变了。
    """
    accounts = (data or {}).get("accounts") or {}
    for card in cards:
        info = accounts.get(_text(card.get("unique_id"))) or {}
        targets: List[Dict[str, Any]] = []
        for item in info.get("targets") or ():
            row = dict(item)
            row["text"] = streak_core.streak_text(row)
            targets.append(row)
        card["streak"] = {
            # has=False：这个账号在运行记录里一次成功都没有（新扫的号就是这种）
            "has": bool(info),
            "targets": targets,
            "current": _int(info.get("current")),
            "longest": _int(info.get("longest")),
            "broken": _int(info.get("broken")),
            "broken_labels": [_text(name) for name in (info.get("broken_labels") or [])],
            "unknown": _int(info.get("unknown")),
            "text": _text(info.get("text")),
        }
    return list(cards)


def _attach_message_preview(cards: Sequence[Dict[str, Any]], cfg: Any) -> None:
    """Attach offline message preview and source label onto each account card."""
    global_template = _text(_get(cfg, "message_template"))
    for card in cards:
        own = _text(card.get("message"))
        card["message_preview"] = msg_preview.preview(own or global_template)
        card["message_preview_source"] = (
            "这个账号单独配置" if card.get("has_message") else "全局模板"
        )


def hydrate_account_cards(
    cards: List[Dict[str, Any]],
    *,
    cfg: Any = None,
    proxy_state: Any = None,
    streak: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Attach streak, proxy metadata, and message previews onto built account cards."""
    streak_view = streak if isinstance(streak, dict) else {}
    _attach_streak(cards, streak_view)
    proxy_shared = _attach_proxy(cards, cfg, proxy_state if isinstance(proxy_state, dict) else {})
    _attach_message_preview(cards, cfg)
    return proxy_shared


# ---------------------------------------------------------------- 汇总


def summarize(cards: Sequence[Dict[str, Any]], last_at: str = "") -> Dict[str, Any]:
    """把账号卡汇总成 B 的 ``summary``（每个目标恰好落在一档里）。

    ``orphan`` 卡（只活在上一轮运行记录里、`TASKS` 里已经没有的账号）**不计入**：
    下一轮根本不会碰它们，计进去只会让"共 N 个目标"和"账号被阻断"对不上实际。
    """
    live = [card for card in cards if not card.get("orphan")]
    # 停用的账号**不进计数**：它不会被派发，目标数计进去会让"待发送 N"永远归不了零，
    # 看着像"还有活没干完"，其实是"这个账号被关掉了"。
    active = [card for card in live if card.get("enabled", True)]
    stopped = len(live) - len(active)
    total = sum(_int(card.get("total")) for card in active)
    confirmed = sum(_int(card.get("confirmed")) for card in active)
    weak = sum(_int(card.get("weak")) for card in active)
    failed = sum(_int(card.get("failed")) for card in active)
    pending = sum(_int(card.get("pending")) for card in active)
    blocked_targets = sum(_int(card.get("total")) for card in active if card.get("state") == "blocked")
    sent = confirmed + weak
    strong_pct, weak_pct = progress_pair(confirmed, sent, total)
    # 页头那行「· N 个账号，共 M 个目标」里的 N。M（total）只算启用的账号，
    # N 若还按「活着的账号」写，全停用时就成了「2 个账号，共 0 个目标」——
    # 数字互相打脸，也看不出是停用造成的。轮询要重画这一格，措辞只在这里定。
    if stopped and not active:
        accounts_text = f"{stopped} 个账号全部已停用"
    else:
        accounts_text = f"{len(active)} 个账号"
        if stopped:
            accounts_text += f"（另有 {stopped} 个已停用）"

    return {
        "total": total,
        "confirmed": confirmed,
        "weak": weak,
        "pageEcho": weak,
        # C 里不存在"只看回执就记账"的成功，恒为 0（不渲染这张卡片）
        "receiptOnly": 0,
        "failed": failed,
        "attention": failed,
        "pending": pending,
        # 见模块 docstring：C 没有"已处理但未确认"的中间态，待发送的目标全在 pending 里
        "unprocessed": 0,
        "remaining": pending,
        "sentTotal": sent,
        "sent": sent,
        "sent_pct": percent(sent, total),
        "strong_pct": strong_pct,
        "weak_pct": weak_pct,
        "blocked_targets": blocked_targets,
        "accounts": len(live),
        "accounts_active": len(active),
        # 与 total 同一分母口径的账号数（含「另有 N 个已停用」的说明），
        # 供页头那行与 10 秒轮询共用。
        "accounts_text": accounts_text,
        # 停用的账号：不进上面的分母，但必须单独报出来 —— 否则"共 N 个目标"会
        # 凭空空掉一块，用户在页面上找不到原因（卡片本身也会写"已停用"）。
        "accounts_stopped": stopped,
        "accounts_blocked": sum(1 for card in active if card.get("state") == "blocked"),
        "accounts_attention": sum(1 for card in active if card.get("state") == "attention"),
        "accounts_orphan": len(cards) - len(live),
        # 这一格叫「最近已送达」，说明文字是"回执 ok 且能点名收件人（发送后就停在目标
        # 会话）"—— 别写成"双确认"：收件人校验不过只会把证据降级成可能已送达（ok 仍为
        # True），说得比实际严就会误导用户判断这条到底算不算发出去。
        # 只有可能已送达（只拿到页面回显）时不能点亮它，否则数字和说明互相打脸；
        # 那时由 lastWeakAt 单独承载，模板用一句"只有可能已送达"来讲。
        "lastConfirmedAt": last_at if confirmed else "",
        "lastWeakAt": last_at if (not confirmed and weak) else "",
    }


# ---------------------------------------------------------------- 运行状态


def run_row(record: Any) -> Dict[str, Any]:
    """运行记录里的一轮 → 「运行记录」页表格的一行。"""
    status = _text(_get(record, "status"), "ok").lower()
    counts = _get(record, "counts") or {}
    return {
        "run_id": _text(_get(record, "run_id")),
        "started_text": _text(_get(record, "started_text")) or _text(_get(record, "started_at")),
        "finished_text": _text(_get(record, "finished_text")),
        "duration_text": _text(_get(record, "duration_text")),
        "status": status,
        "status_text": _text(_get(record, "status_text"), store.status_label(status)),
        "chip": {
            "ok": "success",
            "error": "danger",
            "limited": "danger",
            "skipped": "warning",
            # 没干活的两档：整轮跳过、账号全被拦下、没有任何账号结果，都不算成功
            "empty": "warning",
            "blocked": "warning",
        }.get(status, "warning"),
        "dry_run": _text(_get(record, "dry_run"), "off"),
        "dry_run_text": DRY_RUN_LABELS.get(_text(_get(record, "dry_run"), "off"), ""),
        "source": _text(_get(record, "source")),
        "source_text": _text(_get(record, "source_text"), store.source_text(_text(_get(record, "source")))),
        "rate_limited": bool(_get(record, "rate_limited")),
        "skip_reason": _text(_get(record, "skip_reason")),
        # 模板优先用这一格；老运行记录里没有映射的码由它原样兜回英文。
        "skip_reason_text": _skip_text(_text(_get(record, "skip_reason"))),
        "skip_until": _text(_get(record, "skip_until")),
        "note": _text(_get(record, "note")),
        "accounts": _int(_get(counts, "accounts")),
        "sent_ok": _int(_get(counts, "sent_ok")),
        "sent_fail": _int(_get(counts, "sent_fail")),
        "entries": _int(_get(counts, "entries")),
        "is_latest": False,
    }


def until_text(until: Any, seconds_left: Any = 0) -> str:
    """把"截止时间"渲染成胶囊里的短文案（``还剩 27 分`` / ``至 21:00``）。"""
    text = _text(until)
    if not text:
        return ""
    seconds = _int(seconds_left)
    if seconds > 0:
        return "还剩 " + human_left(seconds)
    try:
        deadline = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return "至 " + deadline.strftime("%H:%M")


def human_left(seconds: int) -> str:
    """秒数转人话：``27 分 12 秒`` / ``2 小时 3 分``。"""
    seconds = max(0, _int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def render_message(template: Any) -> str:
    """把 ``.env`` 里的模板渲染成"实际会发出去的样子"。

    规则照抄 ``core/douyin_im.split_message_lines()``（那一侧的单元测试是权威）：
    字面 ``\\r\\n`` → 字面 ``\\n`` → 真换行，再收掉裸露的 ``\\r``。
    面板只用它来预览；真正切分永远由 core 做。
    """
    text = _text(template)
    if not text:
        return ""
    return (
        text.replace("\\r\\n", "\\n")
        .replace("\\n", "\n")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


def message_lines(template: Any) -> int:
    """模板实际会发几行（空行不算）。"""
    text = render_message(template)
    if not text:
        return 0
    return len([line for line in text.splitlines() if line.strip()])


def age_seconds(started_at: Any, now: Optional[datetime] = None) -> int:
    """锁已经持有了多少秒；算不出来就返回 0。

    B 的轮询器会把 ``task.ageSeconds`` 写进横幅（"已运行约 N 秒"），
    所以这个值必须是真的 —— 恒 0 会让人以为任务刚起来。
    """
    text = _text(started_at)
    if not text:
        return 0
    try:
        started = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    seconds = int((current - started).total_seconds())
    return seconds if seconds > 0 else 0


def _task_state(lock: Any) -> Dict[str, Any]:
    running = bool(_get(lock, "running"))
    dry_run = _text(_get(lock, "dry_run"), "off")
    started_at = _get(lock, "started_at")
    return {
        "running": running,
        # 锁文件在不在：只有"文件在、进程不在"才值得提示一句；
        # 文件本来就没有时 store 也会给个 reason（"锁文件不存在"），别拿它当横幅。
        "exists": bool(_get(lock, "exists")),
        "pid": _get(lock, "pid"),
        "run_id": _text(_get(lock, "run_id")),
        "dry_run": dry_run,
        "dry_run_text": DRY_RUN_LABELS.get(dry_run, dry_run),
        "source": _text(_get(lock, "source")),
        "source_text": store.source_text(_text(_get(lock, "source"))),
        "started_text": store.fmt_stamp(started_at) if started_at else "",
        "reason": _text(_get(lock, "reason")),
        # C 的锁只要进程活着就不算陈旧（见 core.run_ledger.lock_info）：
        # 「跑了很久」不等于「卡死」，页面上不吓唬人。
        "stale": False,
        "ageSeconds": age_seconds(started_at) if running else 0,
    }


def _quiet_clash(spec: str, timer_times: Sequence[str]) -> Dict[str, Any]:
    """禁跑时间窗会不会把定时器的时间整个盖掉。

    盖掉的后果不是"晚一点发"，而是**到点整轮跳过、一条都不发**，而且只有翻运行记录
    才看得出来（2026-10-01 改定时时间时就差点踩上：`.env` 没写 QUIET_WINDOW、
    代码默认窗 20:20-21:00，正好把新的 20:30 包住）。面板必须提前说。
    """
    spec = _text(spec)
    times = [_text(item) for item in (timer_times or []) if _text(item)]
    if not spec or not times:
        return {}
    from core import quiet_window  # 函数内 import：core 不在 webui 的 import 期出现

    # 关掉的写法（off/none/…）与不合法的写法都会被 parse 判成 None —— 后者由
    # `check()` 负责放行并报出 spec，这里不必再判一遍。
    window = quiet_window.parse(spec)
    if window is None:
        return {}
    clash: List[str] = []
    for item in times:
        hour, _, minute = item.partition(":")
        try:
            at = datetime(2000, 1, 1, int(hour), int(minute))
        except (TypeError, ValueError):
            continue
        if quiet_window.in_window(at, window):
            clash.append(item)
    if not clash:
        return {}
    return {
        "spec": spec,
        "times": clash,
        "text": f"禁跑时间窗 {spec} 盖住了定时器的 {'、'.join(clash)} —— 到点会整轮跳过，一条都不会发。",
    }


def _schedule_state(records: Sequence[Any], pending: int, next_run: Any, schedules: Sequence[str],
                    timer: Optional[Dict[str, Any]] = None,
                    quiet: Optional[Dict[str, Any]] = None,
                    next_due: Optional[Dict[str, Any]] = None,
                    stopped: int = 0, accounts_total: int = 0) -> Dict[str, Any]:
    labels = [_text(item) for item in (schedules or []) if _text(item)]
    timer = dict(timer or {})
    # 新架构：timer 是每 N 分钟敲一次门的**定时任务**，`OnCalendar` 里没有"几点发"。
    # 这时候不能再按 `.env` 的 TASK_SCHEDULE_TIMES 画一个"下次自动触发" ——
    # 那个值现在的含义只是"没单独配时间的账号用几点"。
    dispatch = _int(timer.get("dispatchMinutes"))
    # 值槽（26px 大字）只放得下一行数字 —— 定时任务模式下把"下一个是谁、几点"
    # 压成短句（`示例号 · 已过 17:20`）给值槽用，整句话（`nextTriggerText`）
    # 留给提示行。短句拼不出来时前端回落到整句话，只是字号小一号。
    next_short = ""
    # "已启用"只说明开机自启；被 `systemctl stop` 过或者 failed 的 timer 仍然是
    # enabled 的，到点一样不会跑 —— 所以运行态（`activeState`，由一次只读的
    # `systemctl is-active` 得到；拿不到时是空串＝不知道，保持原有判断）也要看。
    active_state = _text(timer.get("activeState"))
    stalled = active_state not in ("", "active", "activating")
    # `.env` 里的 TASK_SCHEDULE_TIMES 只描述"打算几点跑"；真正会不会跑、几点跑
    # 由 systemd timer 说了算。timer 是 disabled 的时候，面板绝不能画一个不会
    # 发生的"下次自动触发"。
    armed = _text(timer.get("state")) in ("enabled", "") and not stalled
    timer_times = [_text(item) for item in (timer.get("onCalendar") or []) if _text(item)]
    # 单元文件里的时间才是真的；`.env` 和它对不上就明说，别让两个地方各说各话。
    mismatch = bool(armed and timer_times and labels and timer_times != labels)
    if dispatch:
        label = f"每 {dispatch} 分钟检查一次，各账号按自己的时间发"
        if next_due:
            next_iso = _text(_get(next_due, "at"))
            next_text = _text(_get(next_due, "text"))
            name = _text(_get(next_due, "name"))
            due_text = _text(_get(next_due, "due_text"))
            if name and due_text:
                overdue = "已过 " if _get(next_due, "imminent") else ""
                # 试满上限的账号今天不动了（`next_due` 给的是明天的计划），值槽里必须
                # 带"明天"，否则一个大写的 "21:47" 看着就像今天还有一轮。
                overdue = "明天 " if _get(next_due, "exhausted") else overdue
                next_short = f"{name} · {overdue}{due_text}"
        else:
            next_iso = ""
            # "今天该发的都发完了"在**全部停用**时是句假话：不是发完了，是没人要发。
            # 停用账号不进 next_due（见 `next_due()`），所以没有它这句话会骗人，
            # 用户会以为程序还在正常跑，只是今天没事干。
            if stopped and accounts_total and stopped >= accounts_total:
                next_text = "所有账号都已停用，不会再自动发送"
            elif stopped:
                next_text = f"今天该发的都发完了（另有 {stopped} 个账号已停用）"
            else:
                next_text = "今天该发的都发完了"
    elif next_run is not None:
        label = "每日 " + "、".join(labels) if labels else "已配置定时"
        next_iso = next_run.isoformat()
        next_text = store.fmt_stamp(next_iso)
    else:
        label = "未配置定时任务"
        next_iso = ""
        next_text = ""
    if not armed:
        label = "定时器未启用"
        next_text = ""
        next_iso = ""
        next_short = ""
    elif timer_times:
        label = "系统定时器：" + "、".join(timer_times)
        if timer.get("jitterText"):
            label += f"（{timer['jitterText']}）"
    return {
        "times": labels,
        "label": label,
        "nextTriggerAt": next_iso,
        "nextTriggerText": next_text,
        # 值槽里那一行（"示例号 · 已过 17:20"）：面板的值槽是 26px 大字，塞整句话
        # 会撑成两三行、把整条概览拉高；拼不出来时是空串，前端回落到上面那句。
        "nextTriggerShort": next_short,
        "remainingTargets": pending,
        "hasWorkNextTrigger": pending > 0 and armed,
        # 定时任务模式（timer 每 N 分钟敲一次门、各账号按自己的时间发）：上面那两个
        # 键讲的是"上一轮还剩几个目标没走到"，跟"下一次触发会不会发"没关系 ——
        # 前端要靠这个标志改用 nextTriggerText 说话。
        "dispatcher": bool(dispatch),
        "lastRunId": _text(_get(records[0], "run_id")) if records else "",
        "timer": timer,
        "armed": armed,
        "timerTimes": timer_times,
        "timerMismatch": mismatch,
        "quietClash": _quiet_clash(
            _text(_get(quiet or {}, "spec")), timer_times if armed else []
        ),
        "timerText": {
            "enabled": "定时器已启用",
            "disabled": "定时器未启用",
            "missing": "没装定时器单元",
        }.get(_text(timer.get("state")), "定时器状态未知"),
        # 面板上说的"下次自动触发"会不会真发生：启用但没在跑（stop 过 / failed）
        # 必须显式说出来，否则用户以为到点会发，实际不会。
        "timerStallText": (
            f"定时器已启用，但 systemd 里当前是 {active_state}"
            "（可能被 stop 过或启动失败），到点不会触发"
            if stalled and _text(timer.get("state")) == "enabled"
            else ""
        ),
        "timerActiveState": active_state,
    }


def _shared_proxy_group(value: Any) -> Optional[Dict[str, Any]]:
    """把 `_attach_proxy()` 的结果（或旧版的整数）归一成横幅要用的那一组。

    整数是旧接口（="直连的账号数"）：留着它是因为调用方可能还在传，
    也方便测试直接构造"两个号共用出口"这种局面。
    """
    if isinstance(value, dict):
        count = _int(value.get("count"))
        if count < 2:
            return None
        kind = "proxy" if _text(value.get("kind")) == "proxy" else "direct"
        label = _text(value.get("label")) or ("代理" if kind == "proxy" else "直连")
        return {
            "count": count,
            "kind": kind,
            "label": label,
            "key": _text(value.get("key")) or f"proxy_shared:{kind}:{label}",
        }
    count = _int(value)
    if count < 2:
        return None
    return {"count": count, "kind": "direct", "label": "直连",
            "key": "proxy_shared:direct:直连"}


def _banners(
    *,
    cooldown: Dict[str, Any],
    quiet: Dict[str, Any],
    task: Dict[str, Any],
    summary: Dict[str, Any],
    missing_browser: Sequence[str],
    blocked_reason: str,
    last_skip: str = "",
    last_skip_until: str = "",
    newest_note: str = "",
    selected_missing: str = "",
    streak_labels: Sequence[str] = (),
    proxy_shared: Any = 0,
) -> List[Dict[str, Any]]:
    """页面顶部的状态横幅（B 的 ``status-banner``）。顺序 = 紧急程度。"""
    banners: List[Dict[str, Any]] = []
    if cooldown.get("active"):
        keyword = cooldown.get("keyword") or "（未记录关键词）"
        banners.append(
            {
                "kind": "cooldown",
                "level": "warning",
                "title": "风控冷却中",
                "text": f"命中关键词「{keyword}」，冷却至 {cooldown.get('until_text') or cooldown.get('until')}；"
                "冷却期间任何触发（含定时任务）都会整轮跳过。",
                "until": cooldown.get("until") or "",
                "secondsLeft": _int(cooldown.get("seconds_left")),
            }
        )
    if quiet.get("active"):
        banners.append(
            {
                "kind": "quiet_window",
                "level": "warning",
                "title": "禁跑时间窗内",
                "text": f"{quiet.get('reason') or '当前处于禁跑时间窗'}；"
                "这段时间整轮不发。到「运行配置」里改 QUIET_WINDOW 可调整窗口，"
                "设 QUIET_WINDOW_OVERRIDE=1 可强行放行。",
                "until": quiet.get("until") or "",
                "secondsLeft": 0,
            }
        )
    if missing_browser:
        banners.append(
            {
                "kind": "browser",
                "level": "warning",
                "title": "缺少浏览器依赖",
                "text": f"本机找不到 {' / '.join(missing_browser)}，无法执行任务；查看类功能不受影响。",
                "until": "",
                "secondsLeft": 0,
            }
        )
    if task.get("running"):
        banners.append(
            {
                "kind": "running",
                "level": "info",
                "title": "正在运行",
                "text": f"run_id={task.get('run_id')} · {task.get('dry_run_text')}"
                f" · 来源 {task.get('source_text')} · 起始 {task.get('started_text') or '—'}",
                "until": "",
                "secondsLeft": 0,
            }
        )
    if task.get("exists") and task.get("reason") and not task.get("running"):
        banners.append(
            {
                "kind": "lock",
                "level": "info",
                "title": "运行锁未释放",
                "text": _text(task.get("reason")),
                "until": "",
                "secondsLeft": 0,
            }
        )
    if summary.get("accounts_blocked"):
        banners.append(
            {
                "kind": "blocked",
                "level": "warning",
                "title": f"{summary['accounts_blocked']} 个账号被阻断",
                "text": f"共 {summary.get('blocked_targets')} 个目标本轮发不出去，"
                "通常是登录失效或缺 cookie；下面「账号与目标好友」里每个账号都写了原因。",
                "until": "",
                "secondsLeft": 0,
            }
        )
    if newest_note:
        banners.append(
            {
                "kind": "newest",
                "level": "warning",
                "title": "最新一轮没发出去",
                "text": newest_note,
                "until": "",
                "secondsLeft": 0,
            }
        )
    if selected_missing:
        banners.append(
            {
                "kind": "selected_missing",
                "level": "info",
                "title": "找不到你点的那一轮",
                "text": selected_missing,
                "until": "",
                "secondsLeft": 0,
            }
        )
    if last_skip:
        detail = f"原因：{_skip_text(last_skip)}"
        if last_skip_until:
            detail += f"（跳过至 {last_skip_until}）"
        banners.append(
            {
                "kind": "skipped",
                "level": "warning",
                "title": "上一轮整轮跳过",
                "text": f"{detail}。这一轮没有对任何账号做操作。",
                "until": "",
                "secondsLeft": 0,
            }
        )

    if streak_labels:
        # 断签是"已经发生的事"，不是"等一下会好的事"：它必须出现在首屏，
        # 否则用户要先滚到某张账号卡才能发现自己漏了一天。
        labels = [_text(item) for item in streak_labels if _text(item)]
        shown = "、".join(labels[:4])
        more = f" 等 {len(labels)} 个目标" if len(labels) > 4 else ""
        banners.append(
            {
                "kind": "streak",
                "level": "warning",
                "title": "有目标断签了",
                "text": f"{shown}{more} 上一次成功发送在前天以前（火花已经断了）。"
                "到下面的账号卡点「补发今天」可以让它今天再发一次；"
                "连续天数不会因此恢复，但今天这一格能接上。",
                "until": "",
                "secondsLeft": 0,
            }
        )
    group = _shared_proxy_group(proxy_shared)
    if group:
        # 共用出口是**已知的风控面**（README/FAQ：掉登录的头号起因是出口 IP 变了）。
        # 单账号时直连反而最稳，所以只在两个以上账号走同一个出口时才提醒 ——
        # 但"同一个出口"既包括都直连，也包括都走同一个代理（issue #20：旧写法把
        # 后者漏掉了，而它恰恰是更危险的那种：代理一挂，两个号一起掉线）。
        # 顺序上排在断签之后：断签是"已经发生的事"，这条是"长期建议"。
        if group["kind"] == "proxy":
            text = (
                f"{group['count']} 个账号都走同一个代理 {group['label']}。"
                "代理换 IP 或不通用的时候，这几个账号会一起受影响；"
                "要给某个账号单独走一个出口，在它的账号卡里填「出口」。"
            )
        else:
            text = (
                f"{group['count']} 个账号都是直连，用的是同一个出口 IP。"
                "出口 IP 一变（换宽带、换网络、换城市）就可能要重新扫码登录；"
                "要给某个账号单独走一个出口，在它的账号卡里填「出口」。"
            )
        banners.append(
            {
                "kind": "proxy_shared",
                "level": "info",
                "title": "多个账号共用一个出口",
                "text": text,
                "until": "",
                "secondsLeft": 0,
                # 出口不常变，这条提醒却会一直挂在首页 —— 给一个"知道了"的出口。
                # 键里带出口本身：换过代理/换过宽带，提醒会自己回来。
                "dismissKey": group["key"],
            }
        )
    if blocked_reason and not banners:
        banners.append(
            {
                "kind": "blocked",
                "level": "info",
                "title": "当前不能立即运行",
                "text": blocked_reason,
                "until": "",
                "secondsLeft": 0,
            }
        )
    for banner in banners:
        banner["icon"] = BANNER_ICONS.get(banner["kind"], "info")
        banner["untilText"] = until_text(banner.get("until"), banner.get("secondsLeft", 0))
    return banners


# ---------------------------------------------------------------- 配置项

# 可改的那些行不在这里：它们在 `webui/settings.py` 的白名单里，值取自 `.env` 原文，
# 由首页的「运行配置」表单渲染与保存。这里只剩**只读**的行 —— 它们不是"配置项"，
# 而是"事实"：定时时间由 systemd 决定，另外几个是文件位置。
def config_rows(cfg: Any, paths: Optional[Dict[str, str]] = None,
                schedule: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """只读配置行（定时时间 + 文件位置 + 账号配置错误）。"""
    schedule = dict(schedule or {})
    timer_times = [_text(item) for item in (schedule.get("timerTimes") or []) if _text(item)]
    # 这一行的值必须写"真正会跑的时间"：`.env` 里的 TASK_SCHEDULE_TIMES 只是意图，
    # 定时器没启用时它一秒都不会触发（真机上就这么误导过用户）。
    if timer_times:
        when = "、".join(timer_times)
    else:
        when = _text(_get(cfg, "schedule_text"), "未配置")
    schedule_hint = "由 systemd 定时器决定"
    if not schedule.get("armed", True):
        when += "（系统定时器未启用，实际不会自动跑）"
    elif schedule.get("timerMismatch"):
        when = f"{when}（.env 里写的是 {_text(_get(cfg, 'schedule_text'), '未配置')}）"
    rows: List[Dict[str, str]] = [
        {"label": "定时时间", "value": when, "hint": schedule_hint},
    ]
    for label, value in (paths or {}).items():
        if _text(value):
            rows.append({"label": label, "value": _text(value), "hint": "文件位置"})
    error = _text(_get(cfg, "tasks_error"))
    if error:
        rows.append({"label": "账号配置", "value": error, "hint": "读配置时就失败了"})
    return rows


# ---------------------------------------------------------------- 总装


def build(
    *,
    records: Sequence[Any] = (),
    accounts: Sequence[Any] = (),
    lock: Any = None,
    rate_limit: Any = None,
    cfg: Any = None,
    next_run: Any = None,
    schedules: Sequence[str] = (),
    quiet: Optional[Dict[str, Any]] = None,
    missing_browser: Sequence[str] = (),
    timer: Optional[Dict[str, Any]] = None,
    next_due: Optional[Dict[str, Any]] = None,
    user: str = "",
    default_dry_run: str = "off",
    cooldown_minutes: str = "",
    paths: Optional[Dict[str, str]] = None,
    selected: Any = None,
    selected_requested: str = "",
    per_account: bool = False,
    streak: Optional[Dict[str, Any]] = None,
    proxy_state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """一次请求的完整视图模型（模板与 ``/api/ops/overview`` 共用）。

    ``per_account=True``：账号卡各取各的最近一轮（总览页 —— 每个账号有自己的发送
    时间）。运行记录页传 False，那边讲的是"选中的那一轮"。

    streak：core.streak.compute() 的结果（火花连续天数，issue #15）。它是从**整份运行记录**
    算出来的，与"这一轮"无关，所以由调用方算好传进来 —— 视图层不读文件。

    proxy_state：core.proxy.read_state() 的原文（上一次出口自检的 IP，issue #18）。
    同样由调用方读文件传进来。
    """
    records = list(records or [])
    if selected is None:
        selected = next((r for r in records if _get(r, "accounts")), None)
    if selected is None and records:
        selected = records[0]
    # 上面这套回落是**故意**的：账号卡要讲"这个号最近一次真跑起来的那一轮"，否则
    # 一轮在起浏览器前就被跳过（锁被占 / 配置读不进来 / 整轮跳过）时，每张卡都会
    # 瞬间变成「还没跑过」。代价是 KPI 可能来自更早那一轮 —— 所以必须在这里补一句
    # 话，明说"最新一轮什么都没发、下面这些数字不是它的"（2026-10 审计：事故②⑦）。
    latest = records[0] if records else None
    # 用户点名要看某一轮、而那一轮已经滚出窗口（只读最近 store.MAX_RECORDS 轮）时，
    # 上面的回落会**静默**换成别的轮次：页面数字全变，却没有任何一个字说明这件事。
    # 这里记下来，由 `_banners()` 明说一句（2026-10 审计）。
    requested = _text(selected_requested)
    selected_missing = ""
    if requested and _text(_get(selected, "run_id")) != requested:
        selected_missing = (
            f"运行记录只留最近 {store.MAX_RECORDS} 轮，你点的那一轮（{requested}）"
            "已经不在里面了；下面显示的是别的轮次，不是它。要翻更早的记录，"
            "去「日志」页下载运行记录文件。"
        )
    newest_note = ""
    if latest is not None and latest is not selected:
        latest_counts = _get(latest, "counts") or {}
        if not _int(_get(latest_counts, "accounts")):
            row = run_row(latest)
            reason = row["skip_reason_text"] or row["note"] or row["status_text"] or "没有账号结果"
            when = row["started_text"] or row["run_id"] or "最新一轮"
            newest_note = (
                f"{when} 那一轮一条消息都没发出去（{reason}）。"
                "下面的统计数字来自它之前那次真正跑起来的轮次，不是最新这一轮的成绩。"
            )

    cards = account_cards(accounts, selected, records=records, per_account=per_account)
    streak_view = streak if isinstance(streak, dict) else {}
    proxy_shared = hydrate_account_cards(
        cards, cfg=cfg, proxy_state=proxy_state, streak=streak_view
    )
    finished = _text(_get(selected, "finished_at"))
    summary = summarize(cards, last_at=store.fmt_stamp(finished) if finished else "")
    # 这一版的数字来自哪一轮、那一轮是真发还是试运行 —— 直接写在 KPI 旁边，
    # 免得"确认成功 5"看上去像真发出去了 5 条（试运行的确认只是排练）。
    summary["run_id"] = _text(_get(selected, "run_id"))
    summary["dry_run"] = _text(_get(selected, "dry_run"), "off")
    summary["dry_run_text"] = DRY_RUN_LABELS.get(summary["dry_run"], summary["dry_run"])
    # 各账号各算各的时候，"数字来自哪一轮"可能不止一轮：这时不能挑一个 run_id 顶上，
    # 否则接口读到的那个 ID 只对其中一张卡是真的。同理，模式（真发/试运行）也必须
    # 所有卡一致才敢在 KPI 旁边写一句全局的话 —— 不一致就明说不一致。
    card_runs = {_text(card.get("run_id")) for card in cards if _text(card.get("run_id"))}
    card_dry = {
        _text(card.get("dry_run"), "off") for card in cards if not card.get("orphan")
    }
    summary["run_count"] = len(card_runs)
    summary["newest_run_id"] = _text(_get(latest, "run_id"))
    summary["newest_is_selected"] = bool(latest is not None and latest is selected)
    summary["selected_missing"] = bool(selected_missing)
    summary["mixed_runs"] = bool(per_account and len(card_runs) > 1)
    if summary["mixed_runs"]:
        summary["run_id"] = ""
    if per_account:
        if len(card_dry) > 1:
            summary["dry_run"] = "mixed"
            summary["dry_run_text"] = "各账号模式不一致"
        elif card_dry:
            only = _text(next(iter(card_dry)), "off")
            summary["dry_run"] = only
            summary["dry_run_text"] = DRY_RUN_LABELS.get(only, only)

    # 断签的目标点名说出来（横幅用）：光说"有 2 个目标断签"用户还得自己找是哪两个。
    broken_labels: List[str] = []
    for card in cards:
        broken_labels.extend((card.get("streak") or {}).get("broken_labels") or [])
    summary["streak_broken"] = len(broken_labels)
    summary["streak_broken_labels"] = broken_labels
    summary["streak_window_text"] = _text(streak_view.get("window_text"))

    rate = rate_limit
    cooldown = rate.as_dict() if hasattr(rate, "as_dict") else dict(rate or {})
    quiet_info = _jsonable(quiet)
    task = _task_state(lock)
    schedule = _schedule_state(
        records, summary["pending"], next_run, schedules, timer=timer, quiet=quiet_info,
        next_due=next_due,
        stopped=summary.get("accounts_stopped", 0),
        accounts_total=summary.get("accounts", 0),
    )

    level = _text(default_dry_run, "off").lower()
    if level not in DRY_RUN_LEVELS:
        level = "off"

    browsers_missing = [_text(name) for name in (missing_browser or []) if _text(name)]
    blockers: List[str] = []
    if task["running"]:
        blockers.append(f"已有一轮任务在运行（run_id={task['run_id']}）")
    if cooldown.get("active"):
        blockers.append(f"风控冷却中，至 {cooldown.get('until_text') or cooldown.get('until')}")
    if quiet_info.get("active"):
        blockers.append(quiet_info.get("reason") or "当前处于禁跑时间窗")
    if browsers_missing:
        blockers.append(f"缺少浏览器依赖：{' / '.join(browsers_missing)}")

    last_run = run_row(selected) if selected is not None else None
    if last_run is not None:
        last_run["is_latest"] = bool(records) and selected is records[0]

    runs = [run_row(record) for record in records[:50]]
    if runs:
        runs[0]["is_latest"] = True

    template = _text(_get(cfg, "message_template"))

    return {
        "accounts": cards,
        "summary": summary,
        # 连续天数这块的窗口说明（模板要写"只统计最近 N 天"：运行记录只从尾部读 4 MB，
        # 天数不是"从开天辟地以来"的连续，不写清楚就等于把窗口说成历史）。
        "streak": {
            "window_text": _text(streak_view.get("window_text")),
            "window_days": _int(streak_view.get("window_days")),
            "broken": len(broken_labels),
        },
        "task": task,
        "schedule": schedule,
        "cooldown": cooldown,
        "quiet_window": quiet_info,
        "banners": _banners(
            cooldown=cooldown,
            quiet=quiet_info,
            task=task,
            summary=summary,
            missing_browser=browsers_missing,
            blocked_reason=blockers[0] if blockers else "",
            last_skip=_text(_get(selected, "skip_reason")),
            last_skip_until=_text(_get(selected, "skip_until")),
            newest_note=newest_note,
            selected_missing=selected_missing,
            streak_labels=broken_labels,
            proxy_shared=proxy_shared,
        ),
        "blockers": blockers,
        "can_run": not blockers,
        "config_rows": config_rows(cfg, paths, schedule),
        "message_template": template,
        "message_template_rendered": render_message(template),
        "message_template_lines": message_lines(template),
        "message_template_preview": msg_preview.preview(template),
        "dry_run": {
            "levels": list(DRY_RUN_LEVELS),
            "labels": dict(DRY_RUN_LABELS),
            "hints": dict(DRY_RUN_HINTS),
            "default": level,
        },
        "segments": [{"key": key, "label": label} for key, label in SEGMENTS],
        "last_run": last_run,
        "runs": runs,
        "selected_run_id": _text(_get(selected, "run_id")),
        "user": user,
        "missing_browser": browsers_missing,
        "has_records": bool(records),
        "has_entries": any(card["segment_counts"]["success"] for card in cards)
        or any(card["segment_counts"]["weak"] for card in cards),
    }


def overview_payload(view: Dict[str, Any], *, now_iso: str = "", tz: str = "") -> Dict[str, Any]:
    """``/api/ops/overview`` —— 键名必须与 B 的 ``static/app.js`` 完全一致。"""
    summary = view.get("summary") or {}
    task = view.get("task") or {}
    schedule = view.get("schedule") or {}
    login = view.get("login") or {}
    login_session = login.get("session") or {}
    accounts = view.get("accounts") or []
    return {
        "ok": True,
        "now": now_iso,
        "tz": tz,
        "summary": {
            "total": summary.get("total", 0),
            # 页头「· N 个账号」这一格：模板首屏与 10 秒轮询必须同一个口径，
            # 否则停用账号一多，页头的账号数与目标数会各说各的。
            "accountsText": _text(summary.get("accounts_text")),
            "confirmed": summary.get("confirmed", 0),
            "pageEcho": summary.get("pageEcho", 0),
            "receiptOnly": summary.get("receiptOnly", 0),
            "attention": summary.get("attention", 0),
            "pending": summary.get("pending", 0),
            "unprocessed": summary.get("unprocessed", 0),
            "remaining": summary.get("remaining", 0),
            "sentTotal": summary.get("sentTotal", 0),
            "progressPercent": percent(summary.get("sentTotal"), summary.get("total")),
            "lastConfirmedAt": summary.get("lastConfirmedAt", ""),
            "lastWeakAt": summary.get("lastWeakAt", ""),
            # 各账号各跑各的时候，首屏写的是"各账号各自最近一次的结果（共 N 轮）"，
            # 这个口径由 mixed_runs / run_count 决定。轮询漏发它，前端只能无条件按
            # "上一轮"重画 —— 数字一个没变，口径却被悄悄改错，用户无从察觉。
            "mixedRuns": bool(summary.get("mixed_runs")),
            "runCount": _int(summary.get("run_count")),
            # 这一版的数字是"排练"还是"真发" —— 同一个毛病：药丸与那两句说明原来
            # 由模板的 {% if %} 决定在不在页面上，首屏若是 off 档就永远不出现，
            # 之后切成试运行跑一轮，页面就把排练讲成了发送（2026-10-18 issue #9）。
            # 键名与 static/app.js 里那两处消费必须逐字一致。
            "dryRun": _text(summary.get("dry_run"), "off"),
            "dryRunText": _text(summary.get("dry_run_text")),
        },
        # 顶部状态横幅（风控冷却 / 禁跑时间窗 / 缺依赖 / 运行中 / 运行锁 / 账号阻断 /
        # 上一轮整轮跳过）。它们当中好几条会**自己开始**：时钟走进禁跑窗、上一轮命中
        # 风控、定时器每 5 分钟敲一次门。原来只有首屏渲染一遍，于是"盯着页面反而看不见
        # 冷却开始"，那枚倒计时也永远等不到它的横幅（2026-10-18 issue #10）。
        # 文案只有 viewmodel._banners() 一处来源，前端按同一套字段重画，不许自己再编一句。
        "banners": [
            {
                "kind": _text(banner.get("kind")),
                "level": _text(banner.get("level"), "info"),
                "title": _text(banner.get("title")),
                "text": _text(banner.get("text")),
                "icon": _text(banner.get("icon"), "info"),
                "until": _text(banner.get("until")),
                "untilText": _text(banner.get("untilText")),
                # 「知道了」的键：不带出去的话，首屏还在、10 秒后轮询一刷新
                # 按钮就没了（而用户刚关掉的横幅又会自己回来）。
                "dismissKey": _text(banner.get("dismissKey")),
            }
            for banner in (view.get("banners") or [])
        ],
        "task": {
            "running": bool(task.get("running")),
            "stale": bool(task.get("stale")),
            "ageSeconds": _int(task.get("ageSeconds")),
        },
        # 扫码会话是否开着。首屏把它写成按钮上的 data-login-active，轮询原来拿不到
        # 这份状态，于是会话取消/结束后「重新登录」按钮**永远**是灰的，必须手动
        # 刷新页面才解锁（2026-10-20 用户报的真实缺陷）。键名与 static/app.js
        # 里那处消费必须逐字一致。
        "login": {
            "active": bool(login_session.get("active")),
        },
        "cooldown": {
            "active": bool((view.get("cooldown") or {}).get("active")),
        },
        "schedule": {
            "nextTriggerAt": schedule.get("nextTriggerAt", ""),
            "label": schedule.get("label", ""),
            # 定时任务模式下这句才是"下一次触发会干什么"的真话（"下一个 示例号：今天
            # 17:20" / "今天该发的都发完了"），前端要拿它写 KPI 下面那行小字。
            "nextTriggerText": schedule.get("nextTriggerText", ""),
            # 值槽那一行的短句（"示例号 · 已过 17:20"）；空串＝前端回落到整句话。
            "nextTriggerShort": schedule.get("nextTriggerShort", ""),
            "remainingTargets": schedule.get("remainingTargets", 0),
            "hasWorkNextTrigger": bool(schedule.get("hasWorkNextTrigger")),
            # 定时任务模式：前端不许拿"上一轮剩几个目标"当"下次触发还有活干"。
            "dispatcher": bool(schedule.get("dispatcher")),
            # 定时器是 disabled 的时候，前端**不能**把"下次触发"画成一个时间：
            # 到点什么都不会发生（真机上就是这么骗了用户一回）。
            "armed": bool(schedule.get("armed", True)),
            "timerText": schedule.get("timerText", ""),
            "timerMismatch": bool(schedule.get("timerMismatch")),
            "timerTimes": list(schedule.get("timerTimes") or []),
            # 定时器"启用着、但 systemd 里已经 failed/inactive"的完整诊断，模板把它
            # 挂在 nextTriggerHint 上。它是唯一说明坏在哪的信号；漏发就等于 10 秒后
            # 亲手把诊断擦掉，只留一句"只能手动点立即运行"。
            "timerStallText": schedule.get("timerStallText", ""),
            "timerActiveState": schedule.get("timerActiveState", ""),
        },
        "accounts": [
            {
                "uniqueId": card.get("unique_id", ""),
                "state": card.get("state", "idle"),
                # 前端要按 state_css 上色（"orphan" 这种状态没有对应的配色规则），
                # 也要知道上一轮是不是试运行 —— 否则轮询一刷新就把服务端写的标记抹掉。
                "stateCss": card.get("state_css", ""),
                # 状态那枚 chip 的文字与配色也必须能重画：只发 stateCss 的话，账号
                # 从"已发送"翻成"已跳过/失败"时边框会变红、文字却还停在"已发送"
                # —— 红边的卡上写着成功，是最容易骗人的一种。
                "stateLabel": card.get("state_label", ""),
                "chip": card.get("chip", ""),
                "total": card.get("total", 0),
                "confirmed": card.get("confirmed", 0),
                "pageEcho": card.get("pageEcho", 0),
                "attention": card.get("attention", 0),
                "pending": card.get("pending", 0),
                "dryRun": card.get("dry_run", "off"),
                "dryRunText": card.get("dry_run_text", ""),
                # 这一轮没有它时的说明块（"本轮没有它的记录"，含它最近一次是哪一轮）。
                # 账号在不在某一轮里每轮都可能变，不给信号前端就没法让它出现/消失。
                "runMissing": bool(card.get("run_missing")),
                "ownRunText": card.get("own_run_text", ""),
                # 发送时间那一行：send_state 会随时间与轮次变（等 17:20 → 该发了 →
                # 已发送），不跟着轮询重画就会"卡上是已发送、时间那行还写着到点"。
                "sendWindow": card.get("send_window", ""),
                "sendState": card.get("send_state", ""),
                "sendStateText": card.get("send_state_text", ""),
                # 内容摘要（单独配了几行 / 用全局模板）。
                "hasMessage": bool(card.get("has_message")),
                "messageLines": _int(card.get("message_lines")),
                # 出口（issue #18）：只发遮掩后的 host:port 与来源，口令永远不进 JSON。
                "proxyText": _text(card.get("proxy_text")),
                "proxySource": _text(card.get("proxy_source")),
                "proxyCheckText": _text(card.get("proxy_check_text")),
                # 火花连续天数（issue #15）：断签是**每天都会变**的事实（昨天没发，
                # 今天这张卡就该变红），不给轮询发这份数据的话，页面会一直停在
                # 首屏那次的"连续 5 天"，而实际上昨天已经断了。
                "streakText": _text((card.get("streak") or {}).get("text")),
                "streakBroken": _int((card.get("streak") or {}).get("broken")),
                "streakTargets": [
                    {
                        "key": _text(item.get("key")),
                        "label": _text(item.get("label")),
                        "text": _text(item.get("text")),
                        "broken": bool(item.get("broken")),
                        "known": bool(item.get("known")),
                    }
                    for item in ((card.get("streak") or {}).get("targets") or ())
                ],
            }
            for card in accounts
        ],
    }


# ---------------------------------------------------------------- 磁盘与资料目录
#
# 这一块是 `core.maintenance` 的**展示层**：清理规则、安全线（读不到名单一个都不删、
# 在册账号永不删、默认只预演）全在那边，这里只把它的结果翻成面板要的形状 ——
# 逻辑留在一处，面板和 CLI（`python -m core.maintenance`）才不会各说各话。

#: 磁盘剩余低于这个数就报红。这**不是**"性能提示"：磁盘满 = 起不了浏览器、
#: 写不了运行记录 = 当天的火花直接断（2026-10-14 盘点时只剩 25G，`logs/` 已占 1.1G 还在涨）。
DISK_DANGER_FREE_BYTES = 1 * 1024 ** 3

#: 低于这个数报黄：还够跑，但该清一清了。
DISK_WARN_FREE_BYTES = 5 * 1024 ** 3

#: 孤儿目录的宽限期（天）。只用于文案，真正的判定在 `core.maintenance`。
ORPHAN_GRACE_DAYS = maintenance.ORPHAN_GRACE_DAYS


def disk_usage_view(path: Any = None) -> Dict[str, Any]:
    """资料目录所在分区的剩余空间（``shutil.disk_usage``，标准库，不加依赖）。

    路径不存在时**往上找最近的存在的祖先**再问：``disk_usage()`` 对不存在的路径
    直接抛 OSError，而"还没登录过任何账号、资料目录还没建"恰恰是第一次打开面板的
    常态 —— 不能因为少一个目录，就把整块打成错误。
    """
    target = Path(str(path)) if path else maintenance.profile_root()
    probe = target
    try:
        # `Path.exists()` 对没有权限的父目录返回 False，循环会把 probe 一路推到根，
        # 到根还不行就让它去 `disk_usage` 抛异常 —— 两条路都不会死循环。
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        usage = shutil.disk_usage(str(probe))
    except OSError as exc:
        return {
            "ok": False,
            "error": f"读不到磁盘剩余空间：{exc}",
            "path": str(target),
            "free_bytes": 0,
            "total_bytes": 0,
            "human_free": "",
            "human_total": "",
            "used_pct": 0,
            "level": "unknown",
            "text": "",
            "tail": "磁盘剩余读不到",
        }
    free = int(getattr(usage, "free", 0) or 0)
    total = int(getattr(usage, "total", 0) or 0)
    used_pct = int(round((total - free) * 100 / total)) if total else 0
    if free < DISK_DANGER_FREE_BYTES:
        level = "danger"
    elif free < DISK_WARN_FREE_BYTES:
        level = "warning"
    else:
        level = "ok"
    text = (
        f"磁盘剩余 {maintenance.human_size(free)}"
        f"（共 {maintenance.human_size(total)}，已用 {used_pct}%）"
    )
    if level == "danger":
        text += " —— 空间不够了：磁盘满会让发送直接失败，先清缓存或孤儿目录"
    elif level == "warning":
        text += " —— 该清一清了"
    return {
        "ok": True,
        "error": "",
        "path": str(target),
        "free_bytes": free,
        "total_bytes": total,
        "human_free": maintenance.human_size(free),
        "human_total": maintenance.human_size(total),
        "used_pct": used_pct,
        "level": level,
        "text": text,
        # 折叠状态下 summary 那一行只放得下很短的一句：展开前也能看见"还剩多少"，
        # 就不用为了看一眼空间把整块点开（点开要递归扫一遍资料目录）。
        "tail": f"剩余 {maintenance.human_size(free)}",
    }


def profile_rows(
    report: Any = None, names: Any = None, *, grace_days: Any = None
) -> List[Dict[str, Any]]:
    """``core.maintenance.profile_report()`` 的每个资料目录 → 面板的一行。

    ``names`` 是 ``{unique_id: 昵称}``（可选）：资料目录名就是抖音号，配上昵称
    才认得出是哪个账号。**这里不自己读配置** —— 名单的真源是 ``TASKS``
    （清理判定用的也是它），展示层只接受调用方递进来的映射。
    """
    lookup = {str(key): str(value) for key, value in dict(names or {}).items()}
    try:
        grace = ORPHAN_GRACE_DAYS if grace_days is None else float(grace_days)
    except (TypeError, ValueError):
        grace = float(ORPHAN_GRACE_DAYS)
    rows: List[Dict[str, Any]] = []
    for item in (report or {}).get("profiles") or []:
        item = dict(item or {})
        name = _text(item.get("name"))
        scratch = bool(item.get("is_scratch")) or name == maintenance.SCRATCH_PROFILE_NAME
        orphan = bool(item.get("is_orphan")) and not scratch
        in_use = bool(item.get("in_use"))
        nickname = lookup.get(name, "")
        if scratch:
            label = "临时资料目录（扫码登录前的落脚点，不属于任何账号）"
        elif nickname:
            label = f"{nickname}（{name}）"
        else:
            label = name or "（目录名读不到）"
        try:
            idle_days = round(float(item.get("idle_days") or 0.0), 1)
        except (TypeError, ValueError):
            idle_days = 0.0
        idle_text = "刚刚动过" if idle_days <= 0.05 else f"{idle_days:.1f} 天没动"
        tags: List[str] = ["临时" if scratch else ("孤儿（不在账号名单里）" if orphan else "在册")]
        if in_use:
            tags.append("正在跑")
        # 每行都提前说清"这一行能不能动"，否则用户只能靠点「执行」去试 ——
        # 而"执行"是要删东西的，不该拿来当探针。
        if in_use:
            hint = "正在跑：本轮跳过（等它跑完再清）"
        elif scratch:
            hint = "临时目录：只清缓存，目录本身不删"
        elif orphan:
            left = grace - idle_days
            hint = (
                f"孤儿目录：闲置够 {grace:g} 天，可以删"
                if left <= 0
                else f"孤儿目录：还差 {left:.1f} 天才到 {grace:g} 天宽限期"
            )
        else:
            hint = "在册账号：永不删除，只清可再生缓存"
        rows.append(
            {
                "name": name,
                "label": label,
                "nickname": nickname,
                "human_bytes": _text(item.get("human_bytes"), "0 B"),
                "human_cache_bytes": _text(item.get("human_cache_bytes"), "0 B"),
                "bytes": int(item.get("bytes") or 0),
                "cache_bytes": int(item.get("cache_bytes") or 0),
                "idle_days": idle_days,
                "idle_text": idle_text,
                "is_orphan": orphan,
                "is_scratch": scratch,
                "in_use": in_use,
                "tags": tags,
                "hint": hint,
            }
        )
    return rows


def _auto_prune_text(auto: Any) -> str:
    """「自动清理」那一行的人话（面板与 CLI 同一套口径，见 core/maintenance.py）。

    刻意把"关掉了"与"还没清过"分开说：前者是用户的决定，后者是刚上线还没到点 ——
    混成一句会让人以为开关没生效。状态读不到也要说话，否则那一行会空着，
    看着像功能坏了。
    """
    data = dict(auto or {})
    if not data:
        return "自动清理：状态读不到（不影响手动清理）"
    if not data.get("enabled"):
        return "自动清理：已关闭（MAINTENANCE_AUTO_PRUNE_HOURS=0）—— 需要时手动点下面的按钮"
    try:
        span = maintenance.human_duration(float(data.get("hours") or 0) * 3600.0)
    except (TypeError, ValueError):
        span = ""
    head = f"自动清理：每 {span}一次" if span else "自动清理：已开启"
    parts = [head]
    if data.get("last_at"):
        parts.append(f"上次 {_text(data.get('last_ago_text'))}"
                     f"（回收 {_text(data.get('last_freed_text'), '0 B')}）")
    else:
        parts.append("还没清过")
    next_text = _text(data.get("next_text"), "定时检查时再清")
    if next_text.startswith("约"):
        parts.append(f"下次 {next_text}")
    elif "定时检查" in next_text or "定时检查" in next_text:
        parts.append("下次定时检查时再清")
    else:
        parts.append(f"下次 {next_text}")
    error = _text(data.get("last_error"))
    if error:
        parts.append(f"上次出错：{error}")
    return " · ".join(parts)


def maintenance_view(
    root: Any = None,
    ids: Any = None,
    *,
    names: Any = None,
    report: Any = None,
    disk: Any = None,
    grace_days: Any = None,
) -> Dict[str, Any]:
    """「磁盘与资料目录」区块要显示的全部东西（**JSON 可序列化**）。

    刻意做成"展开时才拉一次"的独立接口：``profile_report()`` 会把每个资料目录
    递归走一遍（线上两个目录就一千多 MB、几万个缓存文件），并进首页渲染等于
    每次翻页都白扫一遍盘。

    ``ok`` = 账号名单读到了（``core.maintenance`` 的安全线 1）：为 False 时
    面板**必须**把错误显示出来并禁用「执行」——名单读不到时它自己一个都不会删，
    但按钮还亮着会让用户以为"点了没用"。
    """
    data = dict(report) if report is not None else maintenance.profile_report(root=root, ids=ids)
    error = _text(data.get("error"))
    rows = profile_rows(data, names, grace_days=grace_days)
    exists = bool(data.get("exists"))
    disk_payload = disk if disk is not None else disk_usage_view(data.get("root") or root)
    notice = "" if exists else "资料目录还不存在：这台机器上还没有账号扫码登录过。"
    if error:
        # 名单读不到时，逐个目录的判定**整片是错的**：`core.maintenance` 是按
        # "不在名单里"判孤儿的，名单为空等于把在册账号也标成"孤儿（可删）"。
        # 安全线保证它一个都不会真删（见 core.maintenance 的三条安全线），但把错的
        # 判定画出来只会诱导用户去点「执行」；宁可不显示，只显示错误。
        # 同理，"孤儿有多少字节"这个数字这时也没有意义。
        rows = []
        data["orphan_bytes"] = 0
        data["human_orphan"] = "0 B"
    totals = {
        "count": len(rows),
        "total_bytes": int(data.get("total_bytes") or 0),
        "cache_bytes": int(data.get("cache_bytes") or 0),
        "orphan_bytes": int(data.get("orphan_bytes") or 0),
        "human_total": _text(data.get("human_total"), "0 B"),
        "human_cache": _text(data.get("human_cache"), "0 B"),
        "human_orphan": _text(data.get("human_orphan"), "0 B"),
    }
    totals["text"] = (
        f"资料目录合计 {totals['human_total']}"
        f"（其中可再生缓存 {totals['human_cache']}，孤儿目录 {totals['human_orphan']}）"
    )
    try:
        auto = maintenance.auto_prune_status()
    except Exception:  # noqa: BLE001 —— 状态文件读不到不该让整块盘点结果跟着挂
        auto = {}
    return {
        # 名单读不到 → ok=False：面板要显示 error，并且不许点「执行」。
        "ok": not error,
        "error": error,
        # 自动清理（定时器顺带做的那一步）的状态：开着、上次清了什么、下次什么时候。
        "auto": auto,
        "auto_text": _auto_prune_text(auto),
        "root": _text(data.get("root")),
        "exists": exists,
        "known_ids": [str(item) for item in data.get("known_ids") or []],
        "rows": rows,
        "totals": totals,
        "disk": disk_payload,
        "grace_days": ORPHAN_GRACE_DAYS if grace_days is None else float(grace_days),
        "notice": notice,
    }


def prune_view(result: Any, *, what: str = "") -> Dict[str, Any]:
    """``core.maintenance.prune_caches/prune_orphans`` 的结果 → 面板能画的东西。

    两个函数的 ``removed`` 项目形状不一样（缓存是 ``profile`` + ``path``，孤儿是
    ``name``），这里统一成 ``label``；"跳过了哪些、为什么跳过"也统一成四类键名，
    前端只认一套。文案复用 ``core.maintenance.prune_lines()`` —— 面板和 CLI
    说同样的话。
    """
    data = dict(result or {})
    applied = bool(data.get("applied"))
    removed: List[Dict[str, Any]] = []
    for item in data.get("removed") or []:
        item = dict(item or {})
        path = _text(item.get("path"))
        label = _text(item.get("name")) or f"{_text(item.get('profile'))}/{path.rsplit('/', 1)[-1]}"
        removed.append({"label": label, "human_bytes": _text(item.get("human_bytes"), "0 B")})
    lines = maintenance.prune_lines(data, what=what or "缓存")

    def _names(key: str) -> List[str]:
        return [str(value) for value in data.get(key) or []]

    return {
        "ok": bool(data.get("ok")),
        "error": _text(data.get("error")),
        "applied": applied,
        "dry_run": not applied,
        "what": what,
        "removed": removed,
        "removed_count": len(removed),
        "freed_bytes": int(data.get("freed_bytes") or 0),
        "human_freed": _text(data.get("human_freed"), "0 B"),
        "kept": _names("kept"),
        "skipped_recent": _names("skipped_recent"),
        "skipped_in_use": _names("skipped_in_use"),
        "skipped_symlink": _names("skipped_symlink"),
        # `prune_caches()` 的返回里没有 grace_days（它不涉及宽限期），而前端只认
        # 一套键名：缺了就补默认值，别让页面显示「还在 undefined 天宽限期内」。
        "grace_days": (
            data.get("grace_days")
            if data.get("grace_days") is not None
            else ORPHAN_GRACE_DAYS
        ),
        "headline": lines[0] if lines else "",
        "lines": lines,
    }
