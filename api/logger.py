import os
import re
import sys

from loguru import logger
from tqdm import tqdm

tqdm_stream = sys.stderr

# 多进程同时跑不同账号时, 允许用环境变量区分日志文件, 避免 loguru 轮转抢文件
LOG_FILE = os.environ.get("CX_LOG_FILE") or "chaoxing.log"

# ANSI 颜色/光标控制符: 非终端环境(CI、重定向)必须清掉, 否则日志里全是转义和空白
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\r\x0b\x0c\x1b]")


def _is_tty() -> bool:
    try:
        return bool(sys.stderr.isatty())
    except Exception:
        return False


def _use_color() -> bool:
    if os.environ.get("CX_NO_COLOR", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    return _is_tty()


def progress_enabled() -> bool:
    """只有真终端才画进度条; CI/重定向一律用按步长打的单行日志。"""
    if os.environ.get("CX_PROGRESS", "").strip().lower() in {"0", "false", "no", "off"}:
        return False
    return _is_tty()


def _clean(msg: str) -> str:
    return _CTRL_RE.sub("", _ANSI_RE.sub("", msg)).rstrip()


def tqdm_sink(msg):
    # 解释器退出阶段 tqdm 的锁可能已释放, 此时写日志会抛 RuntimeError, 直接忽略
    try:
        tqdm.write(_clean(msg), file=tqdm_stream)
        tqdm_stream.flush()
    except Exception:
        pass


logger.remove()
_console_handler_id = logger.add(tqdm_sink, colorize=_use_color(), enqueue=True, level="INFO")
logger.add(LOG_FILE, rotation="10 MB", level="TRACE")


def configure_console_logger(level: str = "INFO"):
    global _console_handler_id
    logger.remove(_console_handler_id)
    _console_handler_id = logger.add(tqdm_sink, colorize=_use_color(), enqueue=True, level=level)


class _LogProgress:
    """非终端环境下的进度条替身: 每跨过一个 step% 打一行日志, 不刷屏。"""

    def __init__(self, total=0, initial=0, desc="", step=10):
        self.total = max(int(total or 0), 0)
        self.n = max(int(initial or 0), 0)
        self.desc = desc or "任务"
        self.step = max(1, int(step))
        self._next = self._next_threshold()
        self._closed = False

    def _percent(self) -> int:
        if not self.total:
            return 0
        return min(100, int(self.n * 100 / self.total))

    def _next_threshold(self) -> int:
        pct = self._percent()
        return (pct // self.step + 1) * self.step

    def _maybe_log(self):
        if not self.total:
            return
        pct = self._percent()
        while pct >= self._next and self._next <= 100:
            logger.info("[{}] 进度 {}% ({}/{})", self.desc, self._next, self.n, self.total)
            self._next += self.step
        if pct >= 100:
            self._next = 101

    def update(self, n=1):
        self.n += n
        if self.total:
            self.n = min(self.n, self.total)
        self._maybe_log()

    def refresh(self):
        self._maybe_log()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._maybe_log()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def progress_bar(total=0, initial=0, desc="", **kwargs):
    """终端: tqdm；CI/重定向: 只打百分比日志（不画条、不刷 \r、不产生空格）。"""
    if progress_enabled():
        kwargs.setdefault("leave", False)
        kwargs.setdefault("mininterval", 1.0)
        kwargs.setdefault("unit_scale", True)
        kwargs.setdefault("bar_format", "{l_bar}{bar}| {n_fmt}/{total_fmt}")
        return tqdm(total=total, initial=initial, desc=desc, **kwargs)
    return _LogProgress(total, initial, desc)
