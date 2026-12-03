from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from api.assist import scheduler  # noqa: E402


def _asr_task(text: str, turn_id: int) -> scheduler.TaskPayload:
    return (text, None, False, "conversation_mic", {"origin": "asr", "asr_turn_id": turn_id})


def _manual_task(text: str) -> scheduler.TaskPayload:
    return (text, None, True, "manual_text", {"origin": "manual"})


def test_begin_asr_turn_drops_pending_asr_only():
    pending: list[scheduler.PendingTask] = [
        (_asr_task("旧 ASR", 1), 0, 3),
        (_manual_task("手动问题"), 1, 3),
    ]

    latest_turn, skipped = scheduler.begin_asr_turn(pending, 1)

    assert latest_turn == 2
    assert skipped == [0]
    assert pending == [(_manual_task("手动问题"), 1, 3)]


def test_begin_asr_turn_keeps_pending_asr_when_interrupt_disabled():
    pending: list[scheduler.PendingTask] = [
        (_asr_task("旧 ASR", 1), 0, 3),
        (_manual_task("手动问题"), 1, 3),
    ]

    latest_turn, skipped = scheduler.begin_asr_turn(
        pending,
        1,
        interrupt_pending_asr=False,
    )

    assert latest_turn == 2
    assert skipped == []
    assert pending == [
        (_asr_task("旧 ASR", 1), 0, 3),
        (_manual_task("手动问题"), 1, 3),
    ]


def test_claim_next_dispatch_avoids_physical_busy_model_for_asr():
    pending: list[scheduler.PendingTask] = [(_asr_task("最新问题", 2), 2, 7)]
    in_flight = {1: (2, _asr_task("旧问题", 1))}
    calls: list[tuple[set[int], set[int] | None]] = []

    def pick_model(_task, busy, avoid_models=None):
        calls.append((set(busy), set(avoid_models or set())))
        return 0

    step = scheduler.claim_next_dispatch(
        pending,
        in_flight,
        latest_asr_turn_id=2,
        max_parallel_slots=2,
        pick_model_index=pick_model,
    )

    assert step.claim is not None
    assert step.claim.model_idx == 0
    assert step.claim.seq == 2
    assert pending == []
    assert in_flight[2] == (0, _asr_task("最新问题", 2))
    assert calls == [({2}, {2})]


def test_claim_next_dispatch_can_keep_stale_asr_when_interrupt_disabled():
    pending: list[scheduler.PendingTask] = [(_asr_task("旧问题", 1), 2, 7)]
    in_flight: dict[int, tuple[int, scheduler.TaskPayload]] = {}

    step = scheduler.claim_next_dispatch(
        pending,
        in_flight,
        latest_asr_turn_id=2,
        max_parallel_slots=2,
        pick_model_index=lambda _task, _busy, _avoid_models=None: 0,
        interrupt_stale_asr=False,
    )

    assert step.claim is not None
    assert step.claim.seq == 2
    assert step.skipped_seq is None
    assert pending == []


def test_claim_next_dispatch_waits_for_deferred_task():
    task = (
        "稍后分发",
        None,
        False,
        "conversation_mic",
        {"origin": "asr", "asr_turn_id": 2, "dispatch_after_mono": 10.0},
    )
    pending: list[scheduler.PendingTask] = [(task, 2, 7)]
    in_flight: dict[int, tuple[int, scheduler.TaskPayload]] = {}

    early = scheduler.claim_next_dispatch(
        pending,
        in_flight,
        latest_asr_turn_id=2,
        max_parallel_slots=2,
        pick_model_index=lambda _task, _busy, _avoid_models=None: 0,
        now_mono=9.5,
    )
    ready = scheduler.claim_next_dispatch(
        pending,
        in_flight,
        latest_asr_turn_id=2,
        max_parallel_slots=2,
        pick_model_index=lambda _task, _busy, _avoid_models=None: 0,
        now_mono=10.0,
    )

    assert early.claim is None
    assert pending == []
    assert ready.claim is not None
    assert ready.claim.seq == 2


def test_drain_commit_queue_skips_then_drains_in_order():
    committed: list[str] = []
    commit_buffer = {
        1: lambda: committed.append("seq1"),
        2: lambda: committed.append("seq2"),
    }
    skipped_commit_seqs = {0}

    next_seq = scheduler.drain_commit_queue(
        commit_buffer,
        skipped_commit_seqs,
        next_commit_seq=0,
    )

    assert committed == ["seq1", "seq2"]
    assert next_seq == 3
    assert commit_buffer == {}
    assert skipped_commit_seqs == set()


def test_pick_model_index_respects_priority_and_vision():
    cfg = SimpleNamespace(
        models=[
            SimpleNamespace(enabled=True, api_key="k0", supports_vision=False),
            SimpleNamespace(enabled=True, api_key="k1", supports_vision=True),
        ],
        active_model=0,
        get_active_model=lambda: None,
    )
    cfg.get_active_model = lambda: cfg.models[cfg.active_model]
    task: scheduler.TaskPayload = (
        "看图题",
        "data:image/png;base64,xxx",
        False,
        "server_screen_code",
        {},
    )

    picked = scheduler.pick_model_index(
        task,
        busy=set(),
        cfg=cfg,
        get_model_health=lambda _idx: None,
    )

    assert picked == 1


def _cfg_single(max_parallel: int = 3):
    cfg = SimpleNamespace(
        models=[SimpleNamespace(enabled=True, api_key="k0", supports_vision=False)],
        active_model=0,
        max_parallel_answers=max_parallel,
    )
    cfg.get_active_model = lambda: cfg.models[cfg.active_model]
    return cfg


def test_single_model_can_serve_multiple_tasks_concurrently():
    """单模型 + 多槽位：第二题复用同一模型，不再排队等第一题流完。"""
    cfg = _cfg_single(max_parallel=3)
    health = lambda _idx: "ok"
    pick = lambda task, busy, avoid=None: scheduler.pick_model_index(
        task, busy, cfg, health, avoid
    )

    assert scheduler.max_parallel_slots(cfg, health) == 3

    pending: list[scheduler.PendingTask] = [
        (_asr_task("第一题", 2), 0, 1),
        (_asr_task("第二题", 2), 1, 1),
    ]
    in_flight: dict[int, tuple[int, scheduler.TaskPayload]] = {}

    first = scheduler.claim_next_dispatch(pending, in_flight, 2, 3, pick)
    second = scheduler.claim_next_dispatch(pending, in_flight, 2, 3, pick)

    assert first.claim is not None and first.claim.model_idx == 0
    assert second.claim is not None and second.claim.model_idx == 0
    assert len(in_flight) == 2

    # 第三个仍能进；第四个才因为槽位满被挡
    pending.append((_asr_task("第三题", 2), 2, 1))
    third = scheduler.claim_next_dispatch(pending, in_flight, 2, 3, pick)
    assert third.claim is not None

    pending.append((_asr_task("第四题", 2), 3, 1))
    fourth = scheduler.claim_next_dispatch(pending, in_flight, 2, 3, pick)
    assert fourth.claim is None
    assert len(pending) == 1


def test_slots_not_capped_by_model_count():
    """槽位只由 max_parallel_answers 决定，不再被可用模型数压到 1。"""
    cfg = _cfg_single(max_parallel=3)
    assert scheduler.max_parallel_slots(cfg, lambda _i: "ok") == 3

    cfg_one = _cfg_single(max_parallel=1)
    assert scheduler.max_parallel_slots(cfg_one, lambda _i: "ok") == 1

    # 没有可用模型时返回 -1 而不是 0：
    # 0 与「槽位已满」同值，上游 `effective_slots >= 0` 恒真，会静默空转。
    # 这里写死 -1（而不是 scheduler.SLOTS_UNAVAILABLE）：常量被改成 0/2 时，
    # 拿常量跟自己比永远成立，等于没测。
    cfg_dead = _cfg_single(max_parallel=3)
    cfg_dead.models[0].api_key = ""
    assert scheduler.max_parallel_slots(cfg_dead, lambda _i: "ok") == -1
    assert scheduler.has_available_model(cfg_dead, lambda _i: "ok") is False


def test_unavailable_slots_are_not_treated_as_full_slots():
    """`-1` 必须走「不可用」分支，不能被当成普通槽位数参与 `>=` 比较。

    -1 若被当槽位数：`effective_slots >= -1` 恒真 → claim 永远早返回，题目
    静默堆积；反过来如果空队列也报 unavailable，每轮 tick（最后一个 worker
    收尾时会跑一次）都会弹一次「没有可用模型」。
    """
    pending: list[scheduler.PendingTask] = [(_manual_task("待答题"), 0, 1)]

    step = scheduler.claim_next_dispatch(pending, {}, 0, -1, lambda *_args: 0)

    assert step.unavailable is True
    assert step.claim is None
    # 早返回不能 pop：模型恢复后还要能派出去
    assert pending == [(_manual_task("待答题"), 0, 1)]

    # 模型恢复：同一题必须真的派出去，而不只是「还躺在队列里」
    recovered = scheduler.claim_next_dispatch(pending, {}, 0, 2, lambda *_args: 0)
    assert recovered.unavailable is False
    assert recovered.claim is not None
    assert recovered.claim.seq == 0
    assert pending == []

    idle = scheduler.claim_next_dispatch([], {}, 0, -1, lambda *_args: 0)
    assert idle.unavailable is False


def test_busy_active_model_is_reused_instead_of_spreading():
    """主模型忙时复用它，不再分摊到备用模型；主模型失败才轮到备用。

    分摊原本是为了「并行」，而现在并行由并发槽位提供、同模型并发不会变慢，
    分摊就只剩「同一场面试里答案风格来回切换」这个副作用。
    """
    cfg = SimpleNamespace(
        models=[
            SimpleNamespace(enabled=True, api_key="k0", supports_vision=False),
            SimpleNamespace(enabled=True, api_key="k1", supports_vision=False),
        ],
        active_model=0,
        max_parallel_answers=3,
    )
    cfg.get_active_model = lambda: cfg.models[cfg.active_model]

    # 都空闲 → 主模型
    idle = scheduler.pick_model_index(_asr_task("题", 2), set(), cfg, lambda _i: "ok")
    assert idle == 0

    # 主模型忙、备用空闲 → 仍然复用主模型，不分摊
    reuse = scheduler.pick_model_index(_asr_task("题", 2), {0}, cfg, lambda _i: "ok")
    assert reuse == 0

    # 两个都忙 → 也是主模型
    both = scheduler.pick_model_index(_asr_task("题", 2), {0, 1}, cfg, lambda _i: "ok")
    assert both == 0

    # 主模型明确失败 → 才切备用（容灾保留）
    health = {0: "error", 1: "ok"}
    fallback = scheduler.pick_model_index(
        _asr_task("题", 2), set(), cfg, lambda i: health.get(i)
    )
    assert fallback == 1


def test_known_ok_model_beats_unprobed_model_even_when_busy():
    """启动空窗：active 已探测可用且正忙，备用网关尚未探测。

    必须复用已验证的模型，而不是把第二题派去一个还没验证过、可能根本
    连不上的网关（实测内网网关 10s 超时）。
    """
    cfg = SimpleNamespace(
        models=[
            SimpleNamespace(enabled=True, api_key="k0", supports_vision=False),  # 未探测
            SimpleNamespace(enabled=True, api_key="k1", supports_vision=False),  # 未探测
            SimpleNamespace(enabled=True, api_key="k2", supports_vision=False),  # 已 ok
        ],
        active_model=2,
        max_parallel_answers=3,
    )
    cfg.get_active_model = lambda: cfg.models[cfg.active_model]
    health = {2: "ok"}

    picked = scheduler.pick_model_index(
        _asr_task("第二题", 2), {2}, cfg, lambda i: health.get(i)
    )
    assert picked == 2

    # 备用模型探测失败后也仍然选 2
    health[0] = "error"
    health[1] = "error"
    again = scheduler.pick_model_index(
        _asr_task("第三题", 2), {2}, cfg, lambda i: health.get(i)
    )
    assert again == 2
