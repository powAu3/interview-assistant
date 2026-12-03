"""Interviewer utterance assembly.

根治「一句话被 VAD 拆成多个问题」：VAD 段只是音频切片，判题单位是 utterance。

两条判定与时间窗口解耦：
- 是否同一句：按语音时间轴（本段起点 - 上段语音终点 <= join_gap），与 STT 快慢、
  队列积压、publish 间隔无关；
- 能否提交：终止标点 + 疑问信号 + 句末静音，三者同时满足才成题。

时间只用于兜底（force_silence / max_voice），不再承担「等多久」的判定职责。
"""

from __future__ import annotations

import functools
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from services.stt.text_utils import (
    is_asr_noise_text,
    looks_like_asr_garbage,
    join_transcription_fragments,
    looks_like_question_tail,
    question_closure,
    starts_with_continuation,
    transcription_significant_len,
)


# 陈述句成题的最低信息量门槛：挡「嗯」「对」「好的」这类纯语气词 + 寒暄碎句。
# 面试官大量提问是陈述式的（「我看你这个 QPS 不高」「这块落地的坑我听听」
# 「你刚才说的方案有个问题」），这些句子没有疑问词但确实该答。产品口径是
# **宁可多出题，也没有「因为它是陈述句就丢掉」这条规则** —— 名词片段成题
# 最多是一次尬答，漏题是当场卡壳。
# 3 → 6（2026-11-18 真机对账）：3 字门槛放过了「哦，好的」「哎，同学你好」
# 「好嘞，嗯，拜拜」这类应答/寒暄碎句（significant_len 3~5 字），各自成题
# 后模型对着「好的」硬答一遍，用户体感就是「重复出题」。6 字下真题全部保留
# （「我看你这个 QPS 不高」11 字、「这块落地的坑我听听」9 字）。
_STATEMENT_MIN_SIG_CHARS = 6

# 只有「人确实停下来」的结算才允许陈述成题：
#   statement —— 句末静音 >= force_silence，面试官把这段话说完了；
#   flush     —— 用户主动结算。
# max_parts / max_voice / gap 都是话说到一半被时间或分段切开，
# 后半句马上还会来，此时把前半段当题会重复出题。
# 「一句话不要出好几题」就靠这一条兜住：陈述句放行放宽的是「什么算内容」，
# 不是「什么时候可以结算」。
_EMITTABLE_STATEMENT_REASONS = ("statement", "flush")


@dataclass
class UtteranceEvent:
    kind: str  # "question" | "statement" | "ignored"
    text: str
    parts: list[str]
    source: str
    reason: str
    voice_sec: float
    quiet_sec: float
    has_question_mark: bool
    incomplete: bool


@dataclass
class _OpenUtterance:
    parts: list[str] = field(default_factory=list)
    first_voice_mono: float = 0.0
    last_voice_mono: float = 0.0
    has_question_mark: bool = False
    source: str = ""


def _cfg_float(cfg, name: str, default: float) -> float:
    try:
        return float(getattr(cfg, name, default))
    except (TypeError, ValueError):
        return default


def _cfg_int(cfg, name: str, default: int) -> int:
    try:
        return int(getattr(cfg, name, default))
    except (TypeError, ValueError):
        return default


def _text_has_question_mark(text: str) -> bool:
    return ("？" in text) or ("?" in text)


# 已闭合的话语后面出现新语音，用「是否超过 join_gap」判定是否换句（见 push）。
# 曾经这里判 0.3s：只要换口气就结算上一句。实测 11-11 / 11-12 两份面试日志里
# 16 次「一题拆两题」，语音间隔全部落在 0.13-1.16s，没有一次是真的换句；
# 拆开后「…负责性能优化，是吧？」这类确认铺垫单独成题，多出一个 400 字的答案。


def _locked(fn):
    """公共入口互斥：内部 _emit/_maybe_emit 从持锁方法重入走的是 RLock，不受阻。"""

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


class UtteranceAssembler:
    """把 VAD 段拼成语义完整的话语，只在闭合时产出可提交事件。"""

    def __init__(self, *, logger, clock: Callable[[], float] = time.monotonic):
        self.logger = logger
        self.clock = clock
        self._open: Optional[_OpenUtterance] = None
        # push/note_voice 由 ASR 发布线程调用，tick 由采集线程调用，reset 由
        # /clear、取消、截图答题等 API 线程调用——不加锁时 reset 与 push 并发，
        # 清除前的半句可能粘进 reset 后新建的话语。RLock：公共入口互斥，
        # _emit/_maybe_emit 从持锁方法内部重入不受阻。
        self._lock = threading.RLock()

    @property
    def pending(self) -> bool:
        with self._lock:
            return self._open is not None

    def reset(self) -> None:
        with self._lock:
            self._open = None

    @_locked
    def push(
        self,
        cfg,
        *,
        text: str,
        source: str,
        seg_start_mono: float,
        seg_end_mono: float,
        now_mono: Optional[float] = None,
        water_mono: Optional[float] = None,
        voice_active: bool = False,
        stt_pending: int = 0,
    ) -> list[UtteranceEvent]:
        """喂入一段 ASR 文本（带该段在语音时间轴上的起止）。

        water_mono：采集侧已经拿到的语音时间水位（含还在排队/转写中的音频）。
        STT 慢于实时时，只用「已转写的最后一段」算静音会把「正在说话」误判成
        「已经安静很久」，进而把半句当陈述丢掉；用采集水位算就不会。

        stt_pending：此刻仍在该段之后的 STT 队列里的段数（不含本段）。>0 表示
        「文本还没到，不代表人已经说完」，静音兜底必须让路。
        """
        now = self.clock() if now_mono is None else float(now_mono)
        cleaned = (text or "").strip()
        if not cleaned:
            return []
        if is_asr_noise_text(cleaned):
            # 设备唤醒/指令误识别（面试场景常见）：只留在转写区，不参与拼句
            self.logger.info("ASR_UTTERANCE_NOISE text=%r", cleaned[:80])
            return []
        start = float(seg_start_mono)
        end = max(start, float(seg_end_mono))
        # 默认 3.0（2026-11-18 真机对账）：2.0 时「说到一半停 2.1s 想词」的
        # 同句两半会被判成换句拆开，前后两题成题间隔仅 0.1~0.2s——用户主诉
        # 「不要一题拆多题」。代价是真换句的前一题要等新句文本 push 才结算
        # （多 1~2s STT 延迟），或由 force_silence 3s 兜底。宁慢不拆。
        join_gap = max(0.3, min(4.0, _cfg_float(cfg, "assist_utterance_join_gap_sec", 3.0)))
        if looks_like_asr_garbage(cleaned):
            # 整段乱码（低信噪比下的 ASR 幻觉）：不进组句、不送 LLM。
            # 语音时间轴照常推进，否则上一句会被算成「已经安静很久」而提前结算；
            # 若乱码段与上一句间隔已超过换句窗口，先把上一句正常结算掉。
            self.logger.info("ASR_UTTERANCE_GARBAGE text=%r", cleaned[:80])
            if self._open is None:
                return []
            if start - self._open.last_voice_mono > join_gap:
                event = self._emit(cfg, min(now, start), reason="gap")
                return [event] if event is not None else []
            self._open.last_voice_mono = max(self._open.last_voice_mono, end)
            return []
        events: list[UtteranceEvent] = []
        max_parts = max(1, min(20, _cfg_int(cfg, "assist_utterance_max_parts", 6)))

        if self._open is not None:
            gap = start - self._open.last_voice_mono
            # 两个都问完整的问题不该拼成一题：面试官问完会停下来等回答，
            # 拼起来会让一题混进多个问题，模型只答最后一问（前面几问白答）。
            # 实测 join_gap=2.0 会把 VAD 间隔 1.6s 的三句独立提问合成一题（parts=3）。
            # 反过来「问句 + 紧接着的补充说明（陈述）」必须粘回去——「QPS 不高，
            # 几十的量级」被拆出去当陈述丢掉，答案前提就全错了。
            # 所以只在「上一句已闭合 且 新段自身也闭合」时才提前断开，
            # 其余情况继续用 join_gap 合并续说。
            # 换句的最小停顿：面试官换口气（0.5~1.2s）接着说的是同一句，
            # 只有真停下来等回答才会超过这个间隔。11-18 两场实测 4 次「一题
            # 拆两题」全是 0.1~1.0s 的换气停顿，没一次是真的换句。
            split_gap = max(
                0.3, min(3.0, _cfg_float(cfg, "assist_utterance_split_gap_sec", 1.2))
            )
            split_now = (
                gap > split_gap
                and self._open_is_closed()
                and question_closure(cleaned)[0] == "closed"
            )
            # 续接词开头（「就比如说…」「换句话说…」）是给上一问补例子/换说法，
            # 不是新问题。2026-11-18 下午场：「我们要防止哪些提示词注入攻击？」
            # +2.1s 停顿 +「就比如说我是一个普通员工，我能不能去问老板明天在
            # 不在公司？」被拆成两题，第二题其实是第一题的举例。
            # 只在「同一句话」的宽松窗口内生效（2×join_gap）：隔了十几秒那句
            # 「就比如」多半已经是新的追问，该断开。
            continuation_merge = (
                gap <= join_gap * 2 and starts_with_continuation(cleaned)
            )
            # 碎片尾句（「结果怎样？」「那你觉得呢？」）：换口气之后只剩 4~8 个
            # 有效字，不可能是新的一问，只可能是上一问的后半截。
            # 2026-11-19 AI 面 19:33:58 实测：「…成功应对过某个让你觉得压力
            # 非常大的任务，当时是如何面对的？」+1.3s 停顿+「结果怎样？」被拆成
            # 两题，两条答案相隔 4ms 同时开答，用户看到的就是「一问两答」。
            # AI 面试官是 TTS，句间停顿稳定在 1.2~1.9s，正好跨过 split_gap=1.2；
            # 真人面试官换句一般 >2s，短句反而少见。
            # 粘回去后立刻结算：前半句往往已经等了 10s+ 的 STT，再等 force_silence
            # （3s）纯属给延迟添堵。
            # 窗口上限夹在 join_gap：超过这个间隔就是真的停下来等回答了，
            # 再短的问句也该独立成题（split_gap 被调到 3.0 时 2× 会到 6s）。
            short_tail = (
                split_now
                and gap <= min(split_gap * 2, join_gap)
                and transcription_significant_len(cleaned) <= 8
            )
            if short_tail:
                self._open.parts.append(cleaned)
                self._open.last_voice_mono = max(self._open.last_voice_mono, end)
                self._open.has_question_mark = (
                    self._open.has_question_mark or _text_has_question_mark(cleaned)
                )
                self._open.source = source
                self.logger.info("ASR_UTTERANCE_TAIL_MERGED gap=%.2fs tail=%r", gap, cleaned[:40])
                event = self._emit(cfg, min(now, start), reason="gap")
                if event is not None:
                    events.append(event)
                return events
            if (gap > join_gap and not continuation_merge) or (split_now and not continuation_merge):
                # 语音断开的间隔超过「同一句话」的窗口，才是真的换句。
                # 窗口内（<= join_gap）即使上一句结构已闭合，也按同句续说拼在一起：
                # 「…负责这个性能优化，是吧？」+「能不能讲一下怎么做性能优化的？」
                # 是面试官换口气说的一句话，拆开会让确认铺垫单独成题、多答一遍。
                # 只有结构闭合的才成题，半句在这里丢弃——紧接着还有新语音，不该抢答残句。
                # quiet 按「新语音起点」算，而不是墙钟 now：STT 迟到时 now 远晚于新语音
                # 开始，用 now 会把新语音的时长也算成静音，ASR_UTTERANCE_CLOSED 里的
                # quiet 虚高（真实静音就是 start - last_voice，即触发换句的那个 gap）。
                event = self._emit(cfg, min(now, start), reason="gap")
                if event is not None:
                    events.append(event)

        if self._open is None:
            self._open = _OpenUtterance(
                parts=[cleaned],
                first_voice_mono=start,
                last_voice_mono=end,
                has_question_mark=_text_has_question_mark(cleaned),
                source=source,
            )
        else:
            self._open.parts.append(cleaned)
            self._open.last_voice_mono = max(self._open.last_voice_mono, end)
            self._open.has_question_mark = (
                self._open.has_question_mark or _text_has_question_mark(cleaned)
            )
            self._open.source = source

        if len(self._open.parts) >= max_parts:
            # 段数到顶：整句一起结算。不能「只结算前 N 段、把当前段另起」——
            # 长问句被这样切开时，前半截常因没有疑问信号被丢弃，只剩尾句成题。
            # 与 _maybe_emit 同源算 quiet：加上采集水位，否则 STT 滞后时日志里的
            # 静音时长会把「文本还没到」算成「人已经安静很久」。
            event = self._emit(
                cfg, now, reason="max_parts", voice_end=self._voice_end(water_mono, now)
            )
            if event is not None:
                events.append(event)
            return events

        event = self._maybe_emit(cfg, now, water_mono, voice_active, stt_pending)
        if event is not None:
            events.append(event)
        return events

    def _open_is_closed(self) -> bool:
        """当前这句话是否已经是结构完整的问题（终止标点 + 疑问信号）。"""
        if self._open is None or not self._open.parts:
            return False
        text = join_transcription_fragments(self._open.parts)
        if not text:
            return False
        return question_closure(text)[0] == "closed"

    @_locked
    def note_voice(
        self,
        cfg,
        *,
        seg_start_mono: float,
        seg_end_mono: float,
        now_mono: Optional[float] = None,
        water_mono: Optional[float] = None,
        voice_active: bool = False,
        stt_pending: int = 0,
    ) -> list[UtteranceEvent]:
        """只有语音、没有文本的段（STT 返回空）也要推进语音时间轴。

        否则下一段与「上一段已转写文本」之间会凭空多出一个大间隔，
        被误判成「换句」，把正在说的句子切开。

        water_mono / voice_active 必须一并传入：空转写段回来时说话人往往已经
        说到下一段，只按「已转写文本的语音结束」算静音会把正在说的句子判成
        说完（与 push 路径保持同一套「可见语音结束」口径）。

        换句判定也必须与 push 一致：空转写段可能落在真实停顿之后（STT 积压时
        尤其常见——文本迟到，但语音时间轴是准的），此时要先把旧句按 gap 结算，
        否则旧句会被后一句的文本跨过大停顿粘上，两问合成一答。
        """
        if self._open is None:
            return []
        start = float(seg_start_mono)
        end = max(start, float(seg_end_mono))
        now = self.clock() if now_mono is None else float(now_mono)
        events: list[UtteranceEvent] = []
        # 默认 3.0（2026-11-18 真机对账）：2.0 时「说到一半停 2.1s 想词」的
        # 同句两半会被判成换句拆开，前后两题成题间隔仅 0.1~0.2s——用户主诉
        # 「不要一题拆多题」。代价是真换句的前一题要等新句文本 push 才结算
        # （多 1~2s STT 延迟），或由 force_silence 3s 兜底。宁慢不拆。
        join_gap = max(0.3, min(4.0, _cfg_float(cfg, "assist_utterance_join_gap_sec", 3.0)))
        if start - self._open.last_voice_mono > join_gap:
            # 与 push 的 gap 分支同一语义：只有结构已闭合的旧句才成题，
            # 半句在这里丢弃——紧接着有新语音，不该抢答残句。
            # quiet 同样按「新语音起点」算，理由见 push 的 gap 分支。
            event = self._emit(cfg, min(now, start), reason="gap")
            if event is not None:
                events.append(event)
            # 旧句已结算。本段没有文本，无法单独成题，也不新开话语，
            # 语音时间轴交给下一段带文本的 push 重新起头，避免把两问再粘回去。
            return events
        self._open.last_voice_mono = max(self._open.last_voice_mono, end)
        event = self._maybe_emit(cfg, now, water_mono, voice_active, stt_pending)
        if event is not None:
            events.append(event)
        return events

    @_locked
    def tick(
        self,
        cfg,
        now_mono: Optional[float] = None,
        water_mono: Optional[float] = None,
        voice_active: bool = False,
        stt_pending: int = 0,
    ) -> list[UtteranceEvent]:
        """静音推进：句末静音够了就闭合，等太久则兜底提交。"""
        now = self.clock() if now_mono is None else float(now_mono)
        event = self._maybe_emit(cfg, now, water_mono, voice_active, stt_pending)
        return [event] if event is not None else []

    @_locked
    def flush(self, cfg, now_mono: Optional[float] = None) -> list[UtteranceEvent]:
        """会话停止/暂停：把打开的话语立刻结算。"""
        if self._open is None:
            return []
        now = self.clock() if now_mono is None else float(now_mono)
        event = self._emit(cfg, now, reason="flush")
        return [event] if event is not None else []

    def _voice_end(self, water_mono: Optional[float], now: float) -> float:
        """可见的语音结束时刻：已转写的最后一段，或采集侧已到达的水位（取更晚者）。"""
        end = self._open.last_voice_mono
        if water_mono is not None:
            # 水位不可能超过当前时刻；夹一下防止时钟抖动导致 quiet 变负
            end = max(end, min(float(water_mono), now))
        return end

    def _maybe_emit(
        self,
        cfg,
        now: float,
        water_mono: Optional[float] = None,
        voice_active: bool = False,
        stt_pending: int = 0,
    ) -> Optional[UtteranceEvent]:
        if self._open is None:
            return None
        text = join_transcription_fragments(self._open.parts)
        state, _reason = question_closure(text)
        voice_end = self._voice_end(water_mono, now)
        quiet = max(0.0, now - voice_end)
        voice = max(0.0, voice_end - self._open.first_voice_mono)
        close_silence = max(
            0.4, min(3.0, _cfg_float(cfg, "assist_utterance_close_silence_sec", 1.2))
        )
        force_silence = max(
            close_silence + 0.1,
            min(10.0, _cfg_float(cfg, "assist_utterance_force_silence_sec", 3.0)),
        )
        max_voice = max(
            10.0, min(60.0, _cfg_float(cfg, "assist_utterance_max_voice_sec", 30.0))
        )
        wall = max(0.0, now - self._open.first_voice_mono)
        # 让路上限：voice_active / stt_pending 都会把 quiet 压成 0，好让「人还在说」
        # 或「文本还没到」不被误判成说完。但这两个信号都可能永久卡住——VAD 的
        # is_speaking 残留 True、STT 队列挂死——此时 voice 不再增长，max_voice
        # 也永远等不到，这句话只能等 stop 的 flush 才提交，中间的提问全部答不了。
        # 所以统一给一个 1.5×max_voice 的 wall 上限：超过就不再让路，照常走
        # force_silence / max_voice 兜底。上限必须远大于 max_voice：真在说话时
        # voice ≈ wall，voice >= max_voice 会先结算（见下方分支），只有「卡住不动」
        # 才会走到上限，因此不会腰斩正在说的长句。
        hold_cap = max_voice * 1.5
        if voice_active and wall < hold_cap:
            # 采集侧确认还在说话：句末静音视为 0。
            # 否则一段连续 8 秒的语音，会因为「最后一段已转写文本结束很久了」
            # 被判成说完，把正在说的句子腰斩。
            quiet = 0.0
        elif stt_pending > 0 and wall < hold_cap:
            # 还有段在 STT 队列里没回来。音频早就喂到水位数完了，但文本没到——
            # 此时 quiet 会虚高（实测豆包单段卡 27s，quiet 冲到 18s），
            # force_silence 会把已经说完整的一句话当中途残句丢掉。
            # 文本没到 ≠ 人已经说完，静音兜底必须让路。
            # wall 上限兜住「STT 永久挂死」：超过 1.5×max_voice 就不再等。
            self.logger.debug(
                "ASR_UTTERANCE_WAIT_STT wall=%.2fs quiet=%.2fs pending=%d text=%r",
                wall,
                quiet,
                stt_pending,
                text[:60],
            )
            quiet = 0.0
        elif voice_active or stt_pending > 0:
            # 让路超时：不再压 quiet，按真实静音走兜底结算。
            # 落这条日志说明采集侧或 STT 已经卡住 1.5×max_voice，值得排查。
            self.logger.warning(
                "ASR_UTTERANCE_HOLD_EXPIRED wall=%.2fs cap=%.2fs quiet=%.2fs active=%s pending=%d text=%r",
                wall,
                hold_cap,
                quiet,
                bool(voice_active),
                stt_pending,
                text[:60],
            )
        if state == "closed" and quiet >= close_silence:
            return self._emit(cfg, now, reason="closed", voice_end=voice_end)
        if state == "statement" and quiet >= force_silence:
            return self._emit(cfg, now, reason="statement", voice_end=voice_end)
        if state == "incomplete" and quiet >= force_silence:
            self.logger.info(
                "ASR_UTTERANCE_FORCE quiet=%.2fs voice=%.2fs active=%s water_age=%.2fs text=%r",
                quiet,
                voice,
                bool(voice_active),
                (now - float(water_mono)) if water_mono else -1.0,
                text[:80],
            )
            return self._emit(cfg, now, reason="force_silence", voice_end=voice_end)
        if voice >= max_voice:
            return self._emit(cfg, now, reason="max_voice", voice_end=voice_end)
        return None

    def _emit(
        self,
        cfg,
        now: float,
        reason: str,
        voice_end: Optional[float] = None,
    ) -> Optional[UtteranceEvent]:
        opened = self._open
        if opened is None:
            return None
        self._open = None
        text = join_transcription_fragments(opened.parts)
        if not text:
            return None
        state, _closure_reason = question_closure(text)
        # quiet / voice 必须与 _maybe_emit 的判定同源：判定用的是 _voice_end
        # （含采集水位），这里若仍按「最后一段已转写文本」算，STT 滞后时会打出
        # 虚高的 quiet（实测冲到 18s），日志与门槛对不上，排查时完全误导。
        end = opened.last_voice_mono
        if voice_end is not None:
            end = max(end, float(voice_end))
        quiet = max(0.0, now - end)
        voice = max(0.0, end - opened.first_voice_mono)
        # gap / max_parts 是「后面还有话」的中途结算：只有闭合的才成题。
        # force_silence / max_voice / flush 是兜底：半句也要结算，但必须确实像问句，
        # 否则长独白、自我介绍会被切成一堆假问题（实测 44s 独白曾被切成 2 题）。
        # 兜底路径只看末句：被时间切断的长文本前文出现疑问词不算在提问
        # （「十几个版本在流转」曾让 26s 独白尾段整段成题）。
        allow_incomplete = reason in ("force_silence", "max_voice", "max_parts", "flush")
        if state == "statement":
            # 陈述式提问（「我看你这个 QPS 不高」「这块的坑我听听」）也是题目。
            # 以前一律 ignored → 明明问了，提词框毫无反应，整题静默消失。
            # 仍然丢三类，避免把噪音和中途切段变成题：
            #   boilerplate —— 寒暄样板（"我们开始吧"），question_closure 已单独标记；
            #   reason 不是静音结算 —— max_parts / max_voice / gap 都是「话没说完先被切开」，
            #     后面还有续句，此时把前半段当陈述题会重复出题（实测 44s 独白被切成 2 题）；
            #   信息量不足 —— 只有「嗯」「对」「好的」这种语气词。
            informative = transcription_significant_len(text) >= _STATEMENT_MIN_SIG_CHARS
            if (
                _closure_reason == "boilerplate"
                or reason not in _EMITTABLE_STATEMENT_REASONS
                or not informative
            ):
                kind = "ignored"
            else:
                kind = "statement"
        elif state == "closed":
            kind = "question"
        elif allow_incomplete and looks_like_question_tail(text):
            kind = "question"
        else:
            kind = "ignored"
        incomplete = kind == "question" and state != "closed"
        if kind == "statement":
            self.logger.info(
                "ASR_UTTERANCE_STATEMENT reason=%s voice=%.2fs quiet=%.2fs text=%r",
                reason,
                voice,
                quiet,
                text[:120],
            )
        if kind == "ignored":
            self.logger.info(
                "ASR_UTTERANCE_IGNORED reason=%s closure=%s voice=%.2fs quiet=%.2fs text=%r",
                reason,
                state,
                voice,
                quiet,
                text[:120],
            )
        return UtteranceEvent(
            kind=kind,
            text=text,
            parts=list(opened.parts),
            source=opened.source,
            reason=reason,
            voice_sec=voice,
            quiet_sec=quiet,
            has_question_mark=opened.has_question_mark,
            incomplete=incomplete,
        )
