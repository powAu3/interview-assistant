"""Answer task scheduling primitives for the assist pipeline.

This module owns the queueing rules and stale-ASR arbitration.  The pipeline
module keeps the public functions and worker side effects, while this file
keeps the mutable scheduling decisions testable and isolated.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple

from core.config import model_health_fingerprint

TaskImage = Optional[str | list[str]]
TaskPayload = Tuple[str, TaskImage, bool, str, dict[str, Any]]
PendingTask = Tuple[TaskPayload, int, int]

# 并发槽位上限。与 router 侧 1..8 的 clamp 对齐：绕开前端直接手改
# config.json 把 max_parallel_answers 写成 64 时，这里也要夹住，
# 否则单模型的 RPM 会被打爆。
MAX_PARALLEL_SLOTS_CAP = 8

# 「当前没有任何可用模型」的显式信号，专门用于替代以前返回的 0。
# 不能返回 0：上游 `effective_slots >= slots` 里 0 恒真，claim 会永远早返回，
# pending 无限堆积且没人广播错误。负数在 `>=` 比较里同样恒真，但语义上
# 明确是「不可用」而不是「槽位用尽」，上游可以据此区分并广播错误。
#
# 只有「连兜底都用不了」（enabled / API Key / 识图 / 探针 error）才返回它；
# 运行期失败标记不算——那只是「优先避让」，见 model_eligible 与 pick_model_index。
SLOTS_UNAVAILABLE = -1

# 运行期失败标记的默认冷却时间（秒）。到期自动解除，避免一次网络抖动
# 把模型永久拉黑。需要更保守可以调大，或调用 note_model_success 立即恢复。
RUNTIME_FAILURE_TTL_SEC = 60.0

# 运行期失败回写：模型下标 -> (过期时刻 monotonic, 失败原因, 模型身份指纹)。
# 带上指纹是为了防止配置变更（删/调序/改 key）复用了同一个下标：
# 下标仍按 cfg.models 的位置存，读的时候要比对身份，对不上就丢弃该标记
# ——和 api/common/model_health.py 用 fingerprint 保护探针结果同一个理由。
_runtime_failed: dict[int, tuple[float, str, str]] = {}
_runtime_failed_lock = threading.Lock()


@dataclass(frozen=True)
class DispatchClaim:
    task: TaskPayload
    seq: int
    model_idx: int
    session_version: int


@dataclass(frozen=True)
class DispatchStep:
    claim: DispatchClaim | None = None
    skipped_seq: int | None = None
    # True 表示「有题在等，但一个能兜底的模型都没有」，本轮不可能派出任务。
    # 和「槽位恰好用满」（claim 为 None 但 unavailable 为 False）是两回事：
    # 前者要广播错误并停止空转，后者等 worker 结束后自然会继续。
    # 队列为空时不置位——那种情况下没有任何题需要被提醒。
    unavailable: bool = False


def task_meta(task: TaskPayload) -> dict[str, Any]:
    return task[4]


def is_asr_task(task: TaskPayload) -> bool:
    return task_meta(task).get("origin") == "asr"


def is_stale_inflight_asr_task(task: TaskPayload, latest_asr_turn_id: int) -> bool:
    return is_asr_task(task) and int(task_meta(task).get("asr_turn_id", 0)) < latest_asr_turn_id


def key_ok(model) -> bool:
    return bool(model.api_key and model.api_key not in ("", "sk-your-api-key-here"))


def _model_identity(model) -> str:
    """模型在进程内的稳定身份；用来确认某个下标上还是当初那个模型。"""
    if model is None:
        return ""
    try:
        return model_health_fingerprint(model)
    except Exception:  # noqa: BLE001 - 身份算不出来就当未知，退化为按下标处理
        return ""


def _runtime_failure_active(i: int, identity: str = "") -> bool:
    """运行期失败标记是否仍然有效（过期或换了模型就顺手清掉）。"""
    with _runtime_failed_lock:
        entry = _runtime_failed.get(i)
        if entry is None:
            return False
        deadline, _detail, marked = entry
        if marked and identity and marked != identity:
            # 下标被配置变更复用给了另一个模型，旧标记绝不能套在它身上。
            _runtime_failed.pop(i, None)
            return False
        if deadline and deadline <= time.monotonic():
            _runtime_failed.pop(i, None)
            return False
        return True


def note_model_failure(
    model_idx: int,
    detail: str = "",
    *,
    ttl_sec: float = RUNTIME_FAILURE_TTL_SEC,
    model=None,
) -> bool:
    """运行期回写：把某个模型标记为「近期失败」，让调度优先避让它。

    为什么需要这个入口
    ------------------
    `get_model_health()` 的状态只由 `/models/health` 探针写入。运行期的答题
    失败（连不上、鉴权错、5xx、流式空响应）以前完全不回写，于是「未知」被
    当成 tier0 可用且没有重试：主模型真挂了，每题都打在它身上失败，永远切不
    到备用，只能等下一次手动探针。

    调用契约
    --------
    * 上游（answer worker 的失败分支）在**确认是模型侧失败**时调用，例如连接
      异常、401/403、429 持续、5xx。**不要**把业务侧错误（题面为空、被过滤、
      用户取消、上下文超长、会话版本过期）算进来，否则会把正常模型误标成
      不可用。
    * 一次成功请调用 `note_model_success(model_idx, model=...)`；即使不调，
      `ttl_sec` 到期后标记也会自动失效，不会永久拉黑。

    参数
    ----
    model_idx: 模型在 `cfg.models` 里的下标（与 `pick_model_index` 返回的
               是同一套坐标，都不是「第几个可用模型」的序号）；负数忽略。
    detail:    失败原因，仅用于排查，不参与判定。
    ttl_sec:   冷却秒数；<= 0 表示不过期，直到 `note_model_success` 才恢复。
    model:     该下标当时对应的模型对象。强烈建议传（worker 手上的快照）：
               标记会连同模型指纹一起存，配置删/调序/改 key 后旧标记不会
               误伤复用同一下标的新模型。

    返回
    ----
    True 表示已记录（重复调用会刷新冷却时间）。

    生效范围：只写本模块的运行期状态，不写探针结果。`pick_model_index` /
    `model_eligible` / `has_eligible_model` 会把它并进「不可用」判定。
    需要把「当前哪些模型被降级」打出来时用 `runtime_failure_snapshot()`。
    """
    try:
        idx = int(model_idx)
    except (TypeError, ValueError):
        return False
    if idx < 0:
        return False
    try:
        ttl = float(ttl_sec)
    except (TypeError, ValueError):
        ttl = RUNTIME_FAILURE_TTL_SEC
    deadline = time.monotonic() + ttl if ttl > 0 else 0.0
    with _runtime_failed_lock:
        _runtime_failed[idx] = (deadline, str(detail or ""), _model_identity(model))
    return True


def note_model_success(model_idx: int, *, model=None) -> bool:
    """运行期回写：清除 `note_model_failure` 留下的失败标记。

    调用契约：上游在一次答案成功生成后调用（可选）。返回 True 表示确实清掉了
    一个标记；模型本来就正常时返回 False，属正常情况，不要当错误处理。
    """
    try:
        idx = int(model_idx)
    except (TypeError, ValueError):
        return False
    identity = _model_identity(model)
    with _runtime_failed_lock:
        entry = _runtime_failed.get(idx)
        if entry is None:
            return False
        if entry[2] and identity and entry[2] != identity:
            # 标记属于同下标的另一个模型，不该由这次成功来清。
            return False
        _runtime_failed.pop(idx, None)
        return True


def model_failed(
    i: int,
    get_model_health: Callable[[int], Optional[str]],
    model=None,
) -> bool:
    """该模型当前是否应视为「失败」（探针 error ∨ 运行期失败未过期）。

    判定规则：
      * 探针 error → 失败。
      * 运行期失败未过期 → 失败。
      * 探针 None/"checking"（启动空窗）→ 只看运行期标记。「未知」仍算可用，
        否则启动后到首次探测之间会没有候选；但运行期一旦失败过就不再算未知。
      * 探针 ok **不**清除运行期标记。健康检查的结果没有时间戳，无法判断它
        是「失败之后重新探测到的 ok」还是「失败之前就存着的 ok」——而后者是
        常态（启动探测或打开模型页都会写 ok）。早期实现按「ok 就清标记」处理，
        实测等于把标记变成空操作：写完之后第一次 pick 就被抹掉，主模型挂了
        永远切不到备用。恢复只有两条路：TTL 到期，或真的答成一次
        （`note_model_success`）。手动健康检查报 ok 的即时生效由
        `pick_model_index` 的兜底轮保证（没有别的候选时照用）。
    """
    if get_model_health(i) == "error":
        return True
    return _runtime_failure_active(i, _model_identity(model))


def runtime_failure_snapshot() -> dict[int, str]:
    """当前生效的运行期失败标记（模型下标 -> 失败原因），顺带清掉已过期的。

    调用契约：只读诊断用途，供上游把「哪些模型正被降级、为什么」写进日志或
    错误广播；不参与任何判定，也不要拿它做持久化。
    """
    now = time.monotonic()
    with _runtime_failed_lock:
        for i, (deadline, _detail, _identity) in list(_runtime_failed.items()):
            if deadline and deadline <= now:
                _runtime_failed.pop(i, None)
        return {i: detail for i, (_deadline, detail, _identity) in _runtime_failed.items()}


def model_available(i: int, model, need_vision: bool, get_model_health: Callable[[int], Optional[str]]) -> bool:
    """硬性可用：配置层面能不能用，与「最近失败过」无关。

    这一层不参考运行期失败标记，专门用于两件事：
      * `max_parallel_slots` 判断「是不是真的一个模型都没有」（-1 的唯一依据）；
      * `pick_model_index` 的兜底轮——没有其他候选时，宁可重试一个刚失败过的
        模型，也不要让队列静默停摆（否则单模型配置一失败就 60s 不出答案）。
    """
    if not getattr(model, "enabled", True):
        return False
    if get_model_health(i) == "error":
        return False
    if not key_ok(model):
        return False
    if need_vision and not model.supports_vision:
        return False
    return True


def model_eligible(i: int, model, need_vision: bool, get_model_health: Callable[[int], Optional[str]]) -> bool:
    """首选可用：硬性可用，且没有未过期的运行期失败标记。"""
    if not model_available(i, model, need_vision, get_model_health):
        return False
    return not _runtime_failure_active(i, _model_identity(model))


def priority_model_index(cfg) -> int:
    n = len(cfg.models)
    if n <= 0:
        return 0
    try:
        active_model = cfg.get_active_model()
    except Exception:
        return max(0, min(int(cfg.active_model), n - 1))
    for i, model in enumerate(cfg.models):
        if model is active_model:
            return i
    return max(0, min(int(cfg.active_model), n - 1))


def dispatch_model_order(cfg) -> list[int]:
    n = len(cfg.models)
    if n == 0:
        return []
    priority = priority_model_index(cfg)
    return [priority] + [i for i in range(n) if i != priority]


def pick_model_index(
    task: TaskPayload,
    busy: set[int],
    cfg,
    get_model_health: Callable[[int], Optional[str]],
    avoid_models: Optional[set[int]] = None,
) -> Optional[int]:
    """挑一个能接活的模型下标；没有可用模型时返回 None。

    两条原则：

    1. **忙 ≠ 不可用**。答题走无状态 HTTP 流式接口，同一个模型可以并发多次
       调用，配额按 RPM 计。以前把 busy 一票否决，会把并发压力推给次要模型
       （实测 7% 的答案因此落到质量更差的备用模型上），单模型配置下更会直接
       退化成串行。
    2. **主模型钉死，其余只做容灾**。分摊曾经有「并行」这个收益，而现在并行由
       并发槽位提供、同模型并发不会变慢，分摊就只剩副作用：同一场面试里答案
       风格来回切换。所以只要主模型不是明确失败，就一直用它；主模型失败了才
       轮到其他模型。

    层级（tier）从高到低：
      0. 主模型
      1. 其他模型

    已判定失败的模型（探针 error，或运行期回写失败未过期，见
    `note_model_failure`）在常规轮里直接不参与候选。以前把它们放在 tier2/3
    当兜底，实际等于第一顺位就把题交给它——既白等一次超时，又把真实的模型
    故障掩盖成答不出来。主模型失败时自然会落到 tier1 的备用模型。

    只有「所有模型都在运行期冷却里」时才走兜底轮（忽略运行期标记、只保留
    enabled / 探针 / API Key / 识图这些硬性条件）：拿不到候选就等于队列停摆，
    比重试一次失败过的模型更糟。

    同一层内再按两轮挑（尽量不把两个请求压到同一条连接上）：
      空闲 → 复用繁忙

    avoid_models: 历史参数，仅为兼容 `pipeline` / 脚本的既有调用而保留，
    **已不参与任何决策**。物理 busy 的「ASR 避让」在「主模型钉死 + 同模型可
    并发」之后是死代码：外层 tier 先决定候选，同一 tier 里又只剩主模型一条，
    避让要么被兜底轮抹平，要么（改成硬约束时）让单模型配置的 ASR 题无模型
    可用。需要避让时应该靠并发槽位和 stale-ASR 中断，而不是换模型。
    """
    _text, image, _manual, _source, _meta = task
    need_vision = bool(image)

    order = dispatch_model_order(cfg)
    active_idx = order[0] if order else -1

    def tier(i: int) -> int:
        return 0 if i == active_idx else 1

    preferences = (
        lambda i: i not in busy,
        lambda i: True,
    )

    def best(strict: bool) -> Optional[int]:
        for level in (0, 1):
            for prefer in preferences:
                for i in order:
                    if not prefer(i):
                        continue
                    model = cfg.models[i]
                    # strict：常规轮，跳过最近失败过的模型；非 strict 是兜底轮，
                    # 只看硬性可用（enabled / 探针 / API Key / 识图）。
                    ok = (
                        model_eligible(i, model, need_vision, get_model_health)
                        if strict
                        else model_available(i, model, need_vision, get_model_health)
                    )
                    if not ok:
                        continue
                    if tier(i) != level:
                        continue
                    return i
        return None

    picked = best(True)
    if picked is not None:
        return picked
    # 兜底：所有候选都在运行期失败冷却里。此时宁可重试一个刚失败过的模型，
    # 也不要返回 None——返回 None 会让 claim 派不出任何任务，单模型配置下
    # pending 会一直挂着（没有任何定时器会在 TTL 到期后重试），而 seq 不前进
    # 又会把后续答案的落库一起堵死。多模型场景走不到这里（strict 早已命中）。
    return best(False)


def has_available_model(
    cfg,
    get_model_health: Callable[[int], Optional[str]],
    need_vision: bool = False,
) -> bool:
    """是否存在至少一个硬性可用的模型（忽略 busy 与运行期失败标记）。

    这是 `max_parallel_slots` 返回 `SLOTS_UNAVAILABLE` 的唯一依据，也是
    「连兜底都派不出去」的判据：运行期失败标记只是优先避让，不该让整个
    管线停摆（冷却期内没有定时器会重试，停摆等于静默丢题）。
    """
    return any(
        model_available(i, model, need_vision, get_model_health)
        for i, model in enumerate(cfg.models)
    )


def has_eligible_model(
    cfg,
    get_model_health: Callable[[int], Optional[str]],
    need_vision: bool = False,
) -> bool:
    """是否存在至少一个「首选可用」模型（硬性可用且不在运行期冷却里）。

    调用契约：用于「有没有模型能优先接活」的诊断与提交前检查（忽略 busy：
    忙不等于不可用）；判定管线是否停摆请用 `has_available_model`。
      * `max_parallel_slots` 返回 `SLOTS_UNAVAILABLE` 时，本函数必为 False
        （反之不成立：全部在冷却里但硬性可用时仍能兜底派发）。
      * `need_vision=True` 用于识图任务的提交前检查（识图题没有识图模型时
        同样应立即报错，而不是排队等一个永远不会来的派发）。
    """
    return any(
        model_eligible(i, model, need_vision, get_model_health)
        for i, model in enumerate(cfg.models)
    )


def max_parallel_slots(cfg, get_model_health: Callable[[int], Optional[str]]) -> int:
    """并发答题槽位数；连兜底模型都没有时返回 `SLOTS_UNAVAILABLE`（-1）。

    与「可用模型数」解耦：模型可以被并发调用，槽位只由 `max_parallel_answers`
    决定。以前 `min(cap, n_ok)` 会让单模型配置退化成 1 个槽位，第二题必须等
    第一题流完。上界夹到 `MAX_PARALLEL_SLOTS_CAP`（8），与 router 侧 1..8 的
    clamp 一致：手改 config.json 也不能把单模型打到超出 RPM。

    为什么不再返回 0：0 与「槽位刚好用满」在上游的
    `effective_slots >= max_parallel_slots` 里无法区分，0 会让条件恒真，claim
    永远早返回，pending 堆积且没有错误广播。返回 -1 是显式「不可用」信号：
      * `claim_next_dispatch` 据此直接返回 `DispatchStep(unavailable=True)`
        （队列为空时只是一个空步），不把 -1 当槽位数参与 `>=` 比较；
      * `_should_interrupt_stale_asr` 判 `slots <= 0` 后不做中断；
      * 上游据此广播「没有可用的答题模型」，而不是无限重试。

    注意判据是 `has_available_model`（硬性可用），不是 `has_eligible_model`：
    所有模型都只是在运行期冷却里时槽位照常给出，由 `pick_model_index` 的兜底
    轮派发，否则单模型一旦失败就会 60s 静默不出答案。
    """
    if not has_available_model(cfg, get_model_health):
        return SLOTS_UNAVAILABLE
    configured = int(getattr(cfg, "max_parallel_answers", 2) or 1)
    return min(MAX_PARALLEL_SLOTS_CAP, max(1, configured))


def dispatch_snapshot(
    in_flight_tasks: dict[int, tuple[int, TaskPayload]],
    latest_asr_turn_id: int,
) -> tuple[set[int], int]:
    busy_models: set[int] = set()
    effective_slots = 0
    for model_idx, _task in in_flight_tasks.values():
        busy_models.add(model_idx)
        effective_slots += 1
    return busy_models, effective_slots


def physical_busy_models(in_flight_tasks: dict[int, tuple[int, TaskPayload]]) -> set[int]:
    return {model_idx for model_idx, _task in in_flight_tasks.values()}


def begin_asr_turn(
    pending: list[PendingTask],
    latest_asr_turn_id: int,
    *,
    interrupt_pending_asr: bool = True,
) -> tuple[int, list[int]]:
    latest_asr_turn_id += 1
    skipped: list[int] = []
    if not interrupt_pending_asr:
        return latest_asr_turn_id, skipped
    kept: list[PendingTask] = []
    for task, seq, session_version in pending:
        if is_asr_task(task):
            skipped.append(seq)
            continue
        kept.append((task, seq, session_version))
    pending[:] = kept
    return latest_asr_turn_id, skipped


def claim_next_dispatch(
    pending: list[PendingTask],
    in_flight_tasks: dict[int, tuple[int, TaskPayload]],
    latest_asr_turn_id: int,
    max_parallel_slots: int,
    pick_model_index: Callable[[TaskPayload, set[int], Optional[set[int]]], Optional[int]],
    *,
    interrupt_stale_asr: bool = True,
    now_mono: float | None = None,
) -> DispatchStep:
    """按槽位和优先级认领一个任务。

    `max_parallel_slots` 为 `SLOTS_UNAVAILABLE`（-1）或历史调用方传的 0 时，
    表示「连兜底模型都没有」，直接返回 `DispatchStep(unavailable=True)`，
    不要走到派发分支——派发不出去不是「暂时满」，上游应据此广播「没有可用
    模型」。**只有确实有待答任务时才置 unavailable**：空闲 tick（最后一个
    worker 收尾时就会触发一次）没有可抱怨的对象，否则每次答完都会多弹一个
    错误提示。

    注意这里是早返回，pending 不会被 pop：题目保留在队列里，等模型恢复后由
    下一次 dispatch tick 派发，绝不会被静默丢弃。

    physical_busy 仍然算出来并传给 `pick_model_index`，只为兼容既有回调签名；
    默认实现已经忽略它（见 `pick_model_index` 的 avoid_models 说明）。
    """
    if max_parallel_slots <= 0:
        return DispatchStep(unavailable=bool(pending))
    busy_models, effective_slots = dispatch_snapshot(in_flight_tasks, latest_asr_turn_id)
    physical_busy = physical_busy_models(in_flight_tasks)
    if effective_slots >= max_parallel_slots:
        return DispatchStep()

    idx = 0
    while idx < len(pending):
        task, seq, session_version = pending[idx]
        meta = task_meta(task)
        dispatch_after = float(meta.get("dispatch_after_mono", 0.0) or 0.0)
        if now_mono is not None and dispatch_after > now_mono:
            idx += 1
            continue
        if interrupt_stale_asr and is_asr_task(task) and int(meta.get("asr_turn_id", 0)) < latest_asr_turn_id:
            pending.pop(idx)
            return DispatchStep(skipped_seq=seq)
        # 仅为兼容既有 pick 回调签名继续传 physical_busy（默认实现已忽略）。
        avoid_models = physical_busy if is_asr_task(task) else None
        model_idx = pick_model_index(task, busy_models, avoid_models)
        if model_idx is not None:
            pending.pop(idx)
            in_flight_tasks[seq] = (model_idx, task)
            return DispatchStep(
                claim=DispatchClaim(
                    task=task,
                    seq=seq,
                    model_idx=model_idx,
                    session_version=session_version,
                )
            )
        idx += 1
    return DispatchStep()


def drain_commit_queue(
    commit_buffer: dict[int, Callable[[], None]],
    skipped_commit_seqs: set[int],
    next_commit_seq: int,
) -> int:
    while True:
        while next_commit_seq in skipped_commit_seqs:
            skipped_commit_seqs.discard(next_commit_seq)
            next_commit_seq += 1
        apply_fn = commit_buffer.pop(next_commit_seq, None)
        if apply_fn is None:
            return next_commit_seq
        apply_fn()
        next_commit_seq += 1
