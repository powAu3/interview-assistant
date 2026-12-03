"""pytest 全局夹具。

必须在任何测试 import main/core 之前执行：把日志目录指到系统临时目录，
避免测试进程（import main 会触发 setup_logging）把转录/答案/错误日志
写进项目根目录 log/ 污染生产日志。
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

_TEST_LOG_DIR = os.path.join(tempfile.gettempdir(), "ia-test-logs")

import core.logger as _logger  # noqa: E402

_logger.LOG_DIR = _TEST_LOG_DIR

_BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)


@pytest.fixture(autouse=True)
def _reset_pipeline_stop_guard():
    """隔离 stop 测试留下的全局旗标。

    stop_interview_loop 结束时会把 _asr_submit_blocked 置 True（防幽灵答题），
    它属于模块级状态；不重置会让后续用例的 submit_answer_task 直接返回 False，
    表现为与执行顺序相关的假失败。
    """
    try:
        from api.assist import pipeline
    except Exception:
        yield
        return
    pipeline._asr_submit_blocked = False
    try:
        yield
    finally:
        pipeline._asr_submit_blocked = False
