from loguru import logger
from tqdm import tqdm
import os
import sys

tqdm_stream = sys.stderr

# 多进程同时跑不同账号时, 允许用环境变量区分日志文件, 避免 loguru 轮转抢文件
LOG_FILE = os.environ.get("CX_LOG_FILE") or "chaoxing.log"

def tqdm_sink(msg):
    # 解释器退出阶段 tqdm 的锁可能已释放, 此时写日志会抛 RuntimeError, 直接忽略
    try:
        tqdm.write(msg.rstrip(), file=tqdm_stream)
        tqdm_stream.flush()
    except Exception:
        pass

logger.remove()
_console_handler_id = logger.add(tqdm_sink, colorize=True, enqueue=True, level="INFO")
logger.add(LOG_FILE, rotation="10 MB", level="TRACE")


def configure_console_logger(level: str = "INFO"):
    global _console_handler_id
    logger.remove(_console_handler_id)
    _console_handler_id = logger.add(tqdm_sink, colorize=True, enqueue=True, level=level)
