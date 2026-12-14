# -*- coding: utf-8 -*-
import argparse
import configparser
import enum
import os
import sys
import threading
import time
import traceback
from concurrent.futures.thread import ThreadPoolExecutor
from dataclasses import dataclass, field
from queue import PriorityQueue
from threading import RLock
from typing import Any, Optional

from tqdm import tqdm

from api.answer import Tiku
from api.base import Chaoxing, Account, StudyResult
from api.exceptions import LoginError, InputFormatError
from api.logger import configure_console_logger, logger
from api.notification import Notification
from api.live import Live
from api.live_process import LiveProcessor

class ChapterResult(enum.Enum):
    SUCCESS=0,
    ERROR=1,
    NOT_OPEN=2,
    PENDING=3,
    SKIPPED=4


# 全局章节统计，用于最后决定退出码
_TOTAL_STATS = {"success": 0, "locked": 0, "skipped": 0, "failed": 0}


def log_error(func):
    def wrapper(*args, **kwargs):
        try:
            func(*args, **kwargs)
        except BaseException as e:
            logger.error(f"Error in thread {threading.current_thread().name}: {e}")
            traceback.print_exception(type(e), e, e.__traceback__)
            raise

    return wrapper


def str_to_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_args():
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description="Samueli924/chaoxing",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument("--use-cookies", action="store_true", help="使用cookies登录")

    parser.add_argument(
        "-c", "--config", type=str, default=None, help="使用配置文件运行程序"
    )
    parser.add_argument("-u", "--username", type=str, default=None, help="手机号账号")
    parser.add_argument("-p", "--password", type=str, default=None, help="登录密码")
    parser.add_argument(
        "-l", "--list", type=str, default=None, help="要学习的课程ID列表, 以 , 分隔; 不传则学习账号下全部未结束课程"
    )
    parser.add_argument(
        "-s", "--speed", type=float, default=1.0, help="视频播放倍速 (默认1, 最大2)"
    )
    parser.add_argument(
        "-j", "--jobs", type=int, default=4, help="同时进行的章节数 (默认4, 如果一个章节有多个任务点，不会限制同时处理任务点的数量)"
    )

    parser.add_argument(
        "-v",
        "--verbose",
        "--debug",
        action="store_true",
        help="启用调试模式, 输出DEBUG级别日志",
    )
    parser.add_argument(
        "-a", "--notopen-action", type=str, default="retry", 
        choices=["retry", "ask", "continue"],
        help="遇到关闭任务点时的行为: retry-重试, ask-询问, continue-继续"
    )

    parser.add_argument("--auto-sign", action="store_true", help="自动签到")

    # 在解析之前捕获 -h 的行为
    if len(sys.argv) == 2 and sys.argv[1] in {"-h", "--help"}:
        parser.print_help()
        sys.exit(0)

    return parser.parse_args()


def load_config_from_file(config_path):
    """从配置文件加载设置"""
    config = configparser.ConfigParser()
    config.read(config_path, encoding="utf8")
    
    common_config: dict[str, Any] = {}
    tiku_config: dict[str, Any] = {}
    notification_config: dict[str, Any] = {}
    
    # 检查并读取common节
    if config.has_section("common"):
        common_config = dict(config.items("common"))
        # 处理course_list，将字符串转换为列表
        if "course_list" in common_config and common_config["course_list"]:
            common_config["course_list"] = [item.strip() for item in common_config["course_list"].split(",") if item.strip()]
        # 处理speed，将字符串转换为浮点数
        if "speed" in common_config:
            common_config["speed"] = float(common_config["speed"])
        if "jobs" in common_config:
            common_config["jobs"] = int(common_config["jobs"])
        # 处理notopen_action，设置默认值为retry
        if "notopen_action" not in common_config:
            common_config["notopen_action"] = "retry"
        if "use_cookies" in common_config:
            common_config["use_cookies"] = str_to_bool(common_config["use_cookies"])
        if "username" in common_config and common_config["username"] is not None:
            common_config["username"] = common_config["username"].strip()
        if "password" in common_config and common_config["password"] is not None:
            common_config["password"] = common_config["password"].strip()
        if "verbose" in common_config:
            common_config["verbose"] = str_to_bool(common_config["verbose"])

    # 检查并读取tiku节
    if config.has_section("tiku"):
        tiku_config = dict(config.items("tiku"))
        # 处理数值类型转换
        for key in ["delay", "cover_rate"]:
            if key in tiku_config:
                tiku_config[key] = float(tiku_config[key])

    # 检查并读取notification节
    if config.has_section("notification"):
        notification_config = dict(config.items("notification"))
    
    return common_config, tiku_config, notification_config


def build_config_from_args(args):
    """从命令行参数构建配置，缺省时回退到环境变量（方便 GitHub Actions）"""
    username = args.username or os.environ.get("CHAOXING_USERNAME")
    password = args.password or os.environ.get("CHAOXING_PASSWORD")
    course_list = args.list or os.environ.get("CHAOXING_COURSE_LIST")
    common_config = {
        "use_cookies": args.use_cookies,
        "username": username,
        "password": password,
        "course_list": [item.strip() for item in course_list.split(",") if item.strip()] if course_list else None,
        "speed": args.speed if args.speed else 1.0,
        "jobs": args.jobs,
        "notopen_action": args.notopen_action if args.notopen_action else "retry",
        "verbose": args.verbose,
    }
    # 题库相关环境变量（GitHub Actions 无 config.ini 时使用）；没有 Key 时题库仍可用
    tiku_config: dict[str, Any] = {"provider": os.environ.get("TIKU_PROVIDER") or "TikuDeepSeek"}
    for env_key, conf_key in (("TIKU_SUBMIT", "submit"), ("TIKU_COVER_RATE", "cover_rate")):
        value = os.environ.get(env_key)
        if value:
            tiku_config[conf_key] = value
    return common_config, tiku_config, {}


def init_config():
    """初始化配置"""
    args = parse_args()

    if args.config:
        common_config, tiku_config, notification_config = load_config_from_file(args.config)
        # 让题库/服务器读到用户指定的配置路径（修复 -c 参数不生效）
        Tiku.CONFIG_PATH = os.path.abspath(args.config)
        if args.verbose:
            common_config["verbose"] = True
        return common_config, tiku_config, notification_config
    else:
        return build_config_from_args(args)



def init_chaoxing(common_config, tiku_config):
    """初始化超星实例"""
    username = common_config.get("username", "")
    password = common_config.get("password", "")
    use_cookies = common_config.get("use_cookies", False)
    
    # 如果没有提供用户名密码，从命令行获取
    if (not username or not password) and not use_cookies:
        if sys.stdin and sys.stdin.isatty():
            username = username or input("请输入你的手机号, 按回车确认\n手机号:")
            password = password or input("请输入你的密码, 按回车确认\n密码:")
        else:
            raise InputFormatError("非交互环境必须在 config.ini 或参数/环境变量中提供账号密码")
    
    account = Account(username, password)
    
    # 设置题库
    tiku = Tiku()
    tiku.config_set(tiku_config)  # 载入配置
    tiku = tiku.get_tiku_from_config()  # 载入题库
    tiku.init_tiku()  # 初始化题库

    # 自迭代题库统计
    _bank = getattr(tiku, "BANK", None)
    if _bank is not None:
        _st = _bank.stats()
        if _st.get("enabled"):
            logger.info(f"题库统计 -> 题目 {_st['questions']} | 答案 {_st['answers']} | 已验证 {_st['verified']}")
    
    # 获取查询延迟设置
    
    # 检查大模型连接（如果使用的是大模型题库）
    # 根据配置文件中的 provider 判断是否为大模型题库
    provider = tiku_config.get('provider', '')
    provider_list = [name.strip() for name in provider.split(',') if name.strip()]
    if any(name in ['AI', 'SiliconFlow', 'TikuDeepSeek'] for name in provider_list):
        check_connection = tiku_config.get('check_llm_connection', 'true').lower() == 'true'
        if check_connection and not getattr(tiku, 'DISABLE', False):
            logger.info(f'正在验证大模型配置 (provider={provider})...')
            if not tiku.check_llm_connection():
                logger.error('大模型连接检查失败')
                if sys.stdin and sys.stdin.isatty():
                    choice = input('大模型连接检查失败，无法准确答题，是否继续运行？(Y/n): ').strip().lower()
                    if choice not in ('', 'y', 'yes'):
                        raise RuntimeError('用户取消运行')
                    logger.info('用户选择继续运行...')
                else:
                    logger.warning('非交互环境，默认继续运行（可用 check_llm_connection=false 关闭检查）')

    query_delay = tiku_config.get("delay", 0)

    # 视觉分析（可选，失败自动降级）
    try:
        from api.config import load_vision_conf

        vision_conf = load_vision_conf(getattr(Tiku, "CONFIG_PATH", "config.ini"))
    except Exception:
        vision_conf = None

    # 实例化超星API
    chaoxing = Chaoxing(account=account, tiku=tiku, vision_conf=vision_conf, query_delay=query_delay)
    
    return chaoxing

def process_job(chaoxing: Chaoxing, course: dict, job: dict, job_info: dict, speed: float) -> StudyResult:
    """处理单个任务点"""
    # 视频任务
    if job["type"] == "video":
        logger.trace(f"识别到视频任务, 任务章节: {course['title']} 任务ID: {job['jobid']}")
        # 超星的接口没有返回当前任务是否为Audio音频任务
        video_result = chaoxing.study_video(
            course, job, job_info, _speed=speed, _type="Video"
        )
        if video_result.is_failure():
            logger.warning("当前任务非视频任务, 正在尝试音频任务解码")
            video_result = chaoxing.study_video(
                course, job, job_info, _speed=speed, _type="Audio")
        if video_result.is_failure():
            logger.warning(
                f"出现异常任务 -> 任务章节: {course['title']} 任务ID: {job['jobid']}, 已跳过"
            )
        return video_result
    # 文档任务
    elif job["type"] == "document":
        logger.trace(f"识别到文档任务, 任务章节: {course['title']} 任务ID: {job['jobid']}")
        return chaoxing.study_document(course, job)
    # 测验任务
    elif job["type"] == "workid":
        logger.trace(f"识别到章节检测任务, 任务章节: {course['title']}")
        return chaoxing.study_work(course, job, job_info)
    # 阅读任务
    elif job["type"] == "read":
        logger.trace(f"识别到阅读任务, 任务章节: {course['title']}")
        return chaoxing.study_read(course, job, job_info)
    # 讨论任务
    elif job["type"] == "bbs":
        logger.trace(f"识别到讨论任务, 任务章节: {course['title']}")
        return chaoxing.study_bbs(course, job, job_info)
    # 插图任务（视觉兜底）
    elif job["type"] == "image":
        logger.trace(f"识别到插图任务, 任务章节: {course['title']}")
        return chaoxing.study_image(course, job)
    # 章节内测试：结构未确认，明确报错而不是静默跳过
    elif job["type"] in ("test", "unknown"):
        _hint = "章节内测试" if job["type"] == "test" else "未识别任务类型"
        logger.warning(f"{_hint}，尝试视觉判断: 任务章节: {course['title']} 标题: {job.get('name', '')}")
        try:
            chaoxing.vision_probe_point(course, job_info, images=job.get("images"), kind="task_point")
        except Exception as _e:  # noqa: BLE001
            logger.debug(f"视觉判断失败: {_e}")
        return StudyResult.SKIP
    # 投票/问卷任务
    elif job["type"] == "vote":
        logger.trace(f"识别到投票任务, 任务章节: {course['title']}")
        return chaoxing.study_vote(course, job, job_info)
    # 直播任务
    elif job["type"] == "live":
        logger.trace(f"识别到直播任务, 任务章节: {course['title']} 任务ID: {job['jobid']}")
        try:
            # 准备直播所需参数
            defaults = {
                "userid": chaoxing.get_uid(),
                "clazzId": course.get("clazzId"),
                "knowledgeid": job_info.get("knowledgeid")
            }
            
            # 创建直播对象
            live = Live(
                attachment=job,
                defaults=defaults,
                course_id=course.get("courseId")
            )
            
            # 启动直播处理线程
            _box: dict[str, Any] = {"error": None}

            def _run_live() -> None:
                try:
                    LiveProcessor.run_live(live, speed)
                except BaseException as _exc:  # noqa: BLE001
                    _box["error"] = _exc
                    logger.error(f"直播任务执行失败: {type(_exc).__name__}: {_exc}")

            thread = threading.Thread(target=_run_live, daemon=True)
            thread.start()
            thread.join()  # 等待直播处理完成
            if _box["error"] is not None:
                return StudyResult.ERROR
            return StudyResult.SUCCESS
        except Exception as e:
            logger.error(f"处理直播任务时出错: {str(e)}")
            return StudyResult.ERROR

    logger.warning(f"未知任务类型，尝试视觉判断: {job['type']} 任务章节: {course['title']}")
    try:
        chaoxing.vision_probe_point(course, job_info, images=job.get("images"), kind="task_point")
    except Exception as _e:  # noqa: BLE001
        logger.debug(f"视觉判断失败: {_e}")
    return StudyResult.SKIP


@dataclass(order=True)
class ChapterTask:
    index: int
    point: dict[str, Any] = field(compare=False)
    result: ChapterResult = field(default=ChapterResult.PENDING, compare=False)
    tries: int = field(default=0, compare=False)

class JobProcessor:
    STOP_POINT = {"__stop__": True}

    def __init__(self, chaoxing: Chaoxing, course: dict[str, Any], tasks: list[ChapterTask], config: dict[str, Any], has_locked: bool = False):
        if "jobs" not in config or not config["jobs"]:
            config["jobs"] = 4

        self.chaoxing = chaoxing
        self.course = course
        self.speed = config["speed"]
        self.max_tries = 5
        self.notopen_max_tries = int(config.get("notopen_max_tries") or 8)
        self.tasks = tasks
        self.failed_tasks: list[ChapterTask] = []
        self.locked_tasks: list[ChapterTask] = []
        self.skipped_tasks: list[ChapterTask] = []
        self.task_queue: PriorityQueue[ChapterTask] = PriorityQueue()
        self.threads: list[threading.Thread] = []
        self.worker_num = config["jobs"]
        self.config = config
        self.finished_indexes: set[int] = set()
        self.failed_indexes: set[int] = set()
        self.locked_indexes: set[int] = set()
        self.skipped_indexes: set[int] = set()
        self.in_queue: set[int] = set()
        # 闯关课程必须按顺序解锁, 并发只会让后面的章节全部撞上「需完成之前闯关任务点」
        if has_locked and self.worker_num > 1:
            logger.info("检测到闯关课程，切换为顺序解锁模式")
            self.worker_num = 1

    def _stop_task(self) -> ChapterTask:
        return ChapterTask(index=sys.maxsize, point=self.STOP_POINT)

    @staticmethod
    def _is_stop_task(task: ChapterTask) -> bool:
        return task.point.get("__stop__") is True

    def run(self):
        for task in self.tasks:
            self.in_queue.add(task.index)
            self.task_queue.put(task)

        for i in range(self.worker_num):
            thread = threading.Thread(target=self.worker_thread, daemon=True)
            self.threads.append(thread)
            thread.start()

        self.task_queue.join()

        for _ in self.threads:
            self.task_queue.put(self._stop_task())

        for thread in self.threads:
            thread.join()

        self._report()


    def worker_thread(self):
        while True:
            task = self.task_queue.get()
            self.in_queue.discard(task.index)
            if self._is_stop_task(task):
                self.task_queue.task_done()
                logger.debug("Queue worker stopped")
                return

            try:
                task.result = process_chapter(self.chaoxing, self.course, task.point, self.speed)
            except BaseException as _e:  # noqa: BLE001
                # 章节处理抛异常也必须 task_done, 否则 task_queue.join() 永久阻塞
                logger.error("章节处理异常，按失败处理: {} | {}: {}",
                             task.point["title"], type(_e).__name__, _e)
                traceback.print_exc()
                self.failed_tasks.append(task)
                self.failed_indexes.add(task.index)
                try:
                    self.task_queue.task_done()
                except ValueError:
                    pass
                continue

            match task.result:
                case ChapterResult.SUCCESS:
                    logger.debug("Task success: {}", task.point["title"])
                    self.finished_indexes.add(task.index)
                    self.task_queue.task_done()

                case ChapterResult.NOT_OPEN:
                    action = self.config["notopen_action"]
                    if action == "ask" and sys.stdin and sys.stdin.isatty():
                        choice = input(
                            f"章节未开启: {task.point['title']}，是否跳过？(y/N): ").strip().lower()
                        action = "continue" if choice in ("y", "yes") else "retry"
                    if action == "continue":
                        logger.warning("章节未开启: {}, 已跳过", task.point["title"])
                        self.locked_tasks.append(task)
                        self.locked_indexes.add(task.index)
                        self.task_queue.task_done()
                        continue

                    # 闯关课程: 真正的阻塞者是前面还没完成的章节, 先把它拉回来做
                    blocker = self._find_blocker(task.index)
                    if blocker is not None:
                        task.tries += 1
                        if task.tries >= self.notopen_max_tries:
                            logger.warning("章节未开启: {}（已尝试 {} 次，先跳过）", task.point["title"], task.tries)
                            self.locked_tasks.append(task)
                            self.locked_indexes.add(task.index)
                            self.task_queue.task_done()
                            continue
                        if blocker.index not in self.in_queue and blocker.index not in self.finished_indexes:
                            logger.warning("章节 {} 被前置章节「{}」阻塞，先处理前置章节",
                                           task.point["title"], blocker.point["title"])
                            self.in_queue.add(blocker.index)
                            self.task_queue.put(blocker)
                        self.in_queue.add(task.index)
                        self.task_queue.put(task)
                        self.task_queue.task_done()
                        continue

                    # 前面章节都完成了还不开 -> 多半是定时开放, 短暂退避再确认一次
                    task.tries += 1
                    if task.tries >= min(2, self.notopen_max_tries):
                        logger.warning(
                            "章节未开启: {}（前置章节均已完成，确认 {} 次后跳过，可能是定时开放或教师锁定）",
                            task.point["title"], task.tries)
                        self.locked_tasks.append(task)
                        self.locked_indexes.add(task.index)
                        self.task_queue.task_done()
                        continue
                    delay = 30 * 2 ** (task.tries - 1)
                    logger.warning("章节未开启: {}（前置已完成，{} 秒后再试）", task.point["title"], delay)
                    time.sleep(delay)
                    self.in_queue.add(task.index)
                    self.task_queue.put(task)
                    self.task_queue.task_done()

                case ChapterResult.ERROR:
                    task.tries += 1
                    if task.tries >= self.max_tries:
                        logger.error("任务失败（已重试 {} 次）: {}", task.tries, task.point["title"])
                        self.failed_tasks.append(task)
                        self.failed_indexes.add(task.index)
                        self.task_queue.task_done()
                        continue
                    delay = min(60, 5 * 2 ** (task.tries - 1))
                    logger.warning("重试任务 {}（{}/{}，{} 秒后）",
                                   task.point["title"], task.tries, self.max_tries, delay)
                    time.sleep(delay)
                    self.in_queue.add(task.index)
                    self.task_queue.put(task)
                    self.task_queue.task_done()

                case ChapterResult.SKIPPED:
                    logger.warning("章节含平台无法上报的任务点，跳过: {}", task.point["title"])
                    self.skipped_tasks.append(task)
                    self.skipped_indexes.add(task.index)
                    self.task_queue.task_done()

                case _:
                    logger.error("Invalid task state {} for task {}", task.result, task.point["title"])
                    self.failed_tasks.append(task)
                    self.failed_indexes.add(task.index)
                    self.task_queue.task_done()

    def _find_blocker(self, index: int) -> Optional[ChapterTask]:
        """找 index 之前最近一个还没完成的章节"""
        candidate = None
        for task in self.tasks:
            if task.index >= index:
                break
            if (task.index in self.finished_indexes or task.index in self.failed_indexes
                    or task.index in self.locked_indexes or task.index in self.skipped_indexes):
                # 跳过/失败/锁定/已完成的章节都不再作为阻塞者，避免无限互相拉起
                continue
            candidate = task
        return candidate

    def _report(self):
        total = len(self.tasks)
        locked = len(self.locked_tasks)
        failed = len(self.failed_tasks)
        skipped = len(self.skipped_tasks)
        success = max(0, total - locked - failed - skipped)
        _TOTAL_STATS["success"] += success
        _TOTAL_STATS["locked"] += locked
        _TOTAL_STATS["failed"] += failed
        _TOTAL_STATS["skipped"] += skipped
        logger.info("章节统计: 成功 {} / 未开启 {} / 跳过 {} / 失败 {}（共 {}）", success, locked, skipped, failed, total)
        for task in self.locked_tasks:
            logger.warning("未开启章节: {}", task.point["title"])
        for task in self.failed_tasks:
            logger.error("失败章节: {}", task.point["title"])
        for task in self.skipped_tasks:
            logger.warning("跳过章节（平台无法上报的任务点）: {}", task.point["title"])
        if locked:
            logger.warning(
                "未开启章节通常是上一章节的章节检测未提交，设置 TIKU_SUBMIT=true 可自动提交；"
                "若章节已过截止时间则无法完成")


def process_chapter(chaoxing: Chaoxing, course:dict[str, Any], point:dict[str, Any], speed:float) -> ChapterResult:
    """处理单个章节"""
    logger.info(f'当前章节: {point["title"]}')
    if point["has_finished"]:
        logger.info(f'章节：{point["title"]} 已完成所有任务点')
        return ChapterResult.SUCCESS
    
    # 随机等待，避免请求过快
    chaoxing.rate_limiter.limit_rate(random_time=True,random_min=0, random_max=0.2)
    
    # 获取当前章节的所有任务点
    job_info = None
    jobs, job_info = chaoxing.get_job_list(course, point)

    # 平台风控时章节卡片会返回占位页(没有 attachments), 表现为「任务点解析为 0」。
    # 这类失败是瞬时的: 等几秒重读一次, 大多数能恢复, 避免整章被误判失败。
    if not jobs and int(point.get("jobCount") or 0) > 0:
        logger.warning(f"章节任务点首次解析为空，等待后重读: {point['title']}")
        time.sleep(6)
        try:
            jobs, job_info = chaoxing.get_job_list(course, point)
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"重读章节任务点失败: {_e}")

    # 文档任务点走 study_document 上报(平台有 4~6 秒延迟, 结果复核逻辑会等)
    _doc_jobs = [j for j in jobs if j.get("type") == "document"]
    if _doc_jobs:
        logger.debug(f"本章含文档任务点 {len(_doc_jobs)} 个: {point['title']}")

    # 发现未开放章节, 根据配置处理
    if job_info.get("notOpen", False):
        # 课程列表说该章节可进入(need_unlock 为假)但卡片页说未开放: 先确认平台是否已判完成
        if not point.get("need_unlock"):
            try:
                _pt = chaoxing.get_course_point(course["courseId"], course["clazzId"], course["cpi"])
                _fresh = next((x for x in _pt["points"] if str(x.get("id")) == str(point.get("id"))), None)
            except Exception:
                _fresh = None
            if _fresh and _fresh.get("has_finished"):
                logger.info(f"章节已由平台判定完成（卡片页滞后未开放）: {point['title']}")
                return ChapterResult.SUCCESS
        return ChapterResult.NOT_OPEN

    # 任务点识别为 0 但章节要求有任务点: 不能直接当空章节, 也不能盲目判失败
    _expected = int(point.get("jobCount") or 0)
    if _expected > 0 and not jobs:
        # 任务点全部已通过、平台却没记章节完成: 重新上报一次才能解锁后续章节
        _passed_jobs = job_info.get("passed_jobs") or []
        if _passed_jobs:
            logger.info(f"章节任务点均已通过但未完成, 补报 {len(_passed_jobs)} 个任务点: {point['title']}")
            for _job in _passed_jobs:
                try:
                    _r = process_job(chaoxing, course, _job, job_info, speed)
                    logger.debug(f"补报 {_job.get('type')} -> {_r}")
                except Exception as _e:  # noqa: BLE001
                    logger.warning(f"补报任务点失败: {_e}")
            time.sleep(3)

        # 先按平台真实状态判断: 已全部通过的任务点不会出现在任务列表里
        time.sleep(2)
        try:
            _pt = chaoxing.get_course_point(course["courseId"], course["clazzId"], course["cpi"])
            _fresh = next((x for x in _pt["points"] if str(x.get("id")) == str(point.get("id"))), None)
        except Exception:
            _fresh = None
        if _fresh and _fresh.get("has_finished"):
            logger.info(f"章节已由平台判定完成（任务点均已通过）: {point['title']}")
            return ChapterResult.SUCCESS

        # 所有任务点都已通过、也补报过, 平台仍不认账: 属于平台数据异常, 记跳过而不是失败重跑
        if _passed_jobs:
            logger.warning(
                f"任务点均已通过但平台未记完成（平台数据异常），已跳过统计: {point['title']}"
                f"（jobCount={_expected}, 任务点={len(_passed_jobs)}）"
            )
            return ChapterResult.SKIPPED

        # 页面确实没有任何附件: 平台还没挂任务内容, 记为跳过而不是失败
        if job_info.get("emptyCard"):
            logger.warning(
                f"章节页面无任务内容（平台未挂载任务点，jobCount={_expected}），已跳过统计: {point['title']}"
            )
            return ChapterResult.SKIPPED

        # 只有资源没有任务点: 已打开学习页登记, 平台仍没记完成就跳过, 不是程序失败
        if job_info.get("resourceOnly"):
            logger.warning(
                f"章节只有资源没有任务点（jobCount={_expected}），已打开学习页但平台未记完成，跳过统计: {point['title']}"
            )
            return ChapterResult.SKIPPED

        # 用视觉兜底判断页面到底是什么状态，避免盲目重试
        _vision = {}
        if job_info.get("needVisual") or job_info.get("images"):
            _vision = chaoxing.vision_probe_point(
                course, point, images=job_info.get("images"), kind="task_point"
            )
        # 多次退避重读仍是占位页: 属于平台风控/页面未生成, 下次运行会重试, 不该判本章失败
        logger.warning(
            "章节任务点解析为 0（应有 {} 个，疑似平台风控占位页），跳过本章待下次运行: {} | 视觉: {}",
            _expected,
            point["title"],
            _vision or "未提供页面图片",
        )
        return ChapterResult.SKIPPED

    # TODO: 个别章节很恶心，多到5个点，可以并行处理，将来会让不同课程不同章节的所有任务点共享一个队列，从而实现全局并行
    job_results:list[StudyResult]=[]
    with ThreadPoolExecutor(max_workers=5) as executor:
        for result in executor.map(lambda job: process_job(chaoxing, course, job, job_info, speed), jobs):
            job_results.append(result)

    # 全部失败都是「平台不接受上报」时按跳过处理，避免把平台限制当成程序失败
    if job_results and all(r.is_skip() or r.is_success() for r in job_results) and any(r.is_skip() for r in job_results):
        logger.warning("章节含平台无法上报的任务点，已跳过统计: {}", point["title"])
        return ChapterResult.SKIPPED

    for result in job_results:
        if result.is_failure():
            return ChapterResult.ERROR

    # 工具判定通过 ≠ 平台已记完成: 复核一次, 避免假成功让后续章节永远锁死
    for _attempt in range(2):
        time.sleep(3)
        try:
            _pt2 = chaoxing.get_course_point(course["courseId"], course["clazzId"], course["cpi"])
            _fin = next((x for x in _pt2["points"] if str(x.get("id")) == str(point.get("id"))), None)
        except Exception as _e:  # noqa: BLE001
            logger.warning("章节完成状态复核失败，按跳过处理: {} | {}", point["title"], _e)
            return ChapterResult.SKIPPED
        if _fin is None:
            logger.warning("复核时查不到该章节，按跳过处理: {}", point["title"])
            return ChapterResult.SKIPPED
        if _fin.get("has_finished"):
            return ChapterResult.SUCCESS
        if _attempt == 0:
            continue
        logger.warning(
            "任务点已上报但平台仍未记为完成（多为成绩未达及格线/需重做）: {}", point["title"]
        )
        return ChapterResult.SKIPPED

    return ChapterResult.SUCCESS



def process_course(chaoxing: Chaoxing, course:dict[str, Any], config: dict):
    """处理单个课程"""
    logger.info(f"开始学习课程: {course['title']}")
    
    # 获取当前课程的所有章节
    point_list = chaoxing.get_course_point(
        course["courseId"], course["clazzId"], course["cpi"]
    )

    # 章节为空: 多半是课程已结课/未开放/无权限, 直接跳过而不是空跑
    if not point_list.get("points"):
        logger.warning("课程没有可学习的章节（可能已结课或未开放），跳过: {}", course["title"])
        return

    # 为了支持课程任务回滚, 采用下标方式遍历任务点

    _old_format_sizeof = tqdm.format_sizeof
    tqdm.format_sizeof = format_time
    tqdm.set_lock(RLock())

    tasks=[]

    for i, point in enumerate(point_list["points"]):
        task = ChapterTask(point=point, index=i)
        tasks.append(task)
    p = JobProcessor(chaoxing, course, tasks, config, has_locked=point_list.get("hasLocked", False))
    p.run()


    tqdm.format_sizeof = _old_format_sizeof

def filter_courses(all_course, course_list):
    """过滤要学习的课程: 不传ID=全部, 传ID=只学这些; 已结束课程自动跳过"""
    # 课程列表可能重复(主列表 + 文件夹列表), 按 courseId 去重; 只要有未结束的条目就保留它
    _active_map, _ended_map = {}, {}
    for _c in all_course:
        # 同一门课可能因重修/多教学班出现多次(courseId 相同, clazzId 不同), 必须都学
        _cid = (_c["courseId"], str(_c.get("clazzId") or ""))
        if _c.get("isEnded"):
            _ended_map.setdefault(_cid, _c)
        else:
            _active_map.setdefault(_cid, _c)
    for _cid in list(_ended_map):
        if _cid in _active_map:
            del _ended_map[_cid]
    _active = list(_active_map.values())
    _ended = list(_ended_map.values())
    if _ended:
        _names = "、".join(c["title"] for c in _ended[:5])
        logger.warning(
            "有 {} 门课程已结束，自动跳过: {}{}", len(_ended), _names,
            " 等" if len(_ended) > 5 else "")

    if not course_list:
        # 非交互环境(如 CI / 后台运行)无法输入, 直接学习全部课程
        if not (sys.stdin and sys.stdin.isatty()):
            logger.warning("未指定课程ID，将学习全部未结束课程（共 {} 门）", len(_active))
            return _active
        # 手动输入要学习的课程ID列表
        print("*" * 10 + "课程列表" + "*" * 10)
        for course in _active:
            print(f"ID: {course['courseId']} 课程名: {course['title']}")
        print("*" * 28)
        try:
            course_list = input(
                "请输入想要学习的课程列表,以逗号分隔,例: 2151141,189191,198198\n（直接回车=学习全部）\n"
            ).split(",")
        except (EOFError, KeyboardInterrupt):
            logger.warning("未输入课程ID，将学习全部未结束课程（共 {} 门）", len(_active))
            return _active
        except Exception as e:
            raise InputFormatError("输入格式错误") from e

    course_list = [str(course_id).strip() for course_id in course_list if str(course_id).strip()]
    if not course_list:
        logger.warning("未指定课程ID，将学习全部未结束课程（共 {} 门）", len(_active))
        return _active

    _active_ids = {c["courseId"] for c in _active}
    _ended_ids = {c["courseId"] for c in _ended}
    _want = list(dict.fromkeys(course_list))
    _miss_ended = [i for i in _want if i in _ended_ids]
    _miss_none = [i for i in _want if i not in _active_ids and i not in _ended_ids]
    if _miss_ended:
        logger.warning("指定课程已结束，跳过: {}", ", ".join(_miss_ended))

    if _miss_none:
        logger.warning("指定课程ID不存在或无权限，已忽略: {}", ", ".join(_miss_none))

    course_task = [c for c in _active if c["courseId"] in set(_want)]
    if not course_task:
        logger.warning("没有可学习的课程（指定的课程均已结束或不存在），本次不做任何操作")
        return []
    return course_task


def format_time(num, suffix='', divisor=''):
    total_time = round(num)
    sec = total_time % 60
    mins = (total_time % 3600) // 60
    hrs = total_time // 3600

    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{sec:02d}"

    return f"{mins:02d}:{sec:02d}"


def main():
    """主程序入口"""
    try:
        # 初始化配置
        common_config, tiku_config, notification_config = init_config()
        _verbose = bool(common_config.get("verbose", False)) or str(
            os.environ.get("CX_VERBOSE", "")).lower() in ("1", "true", "yes", "on")
        configure_console_logger("DEBUG" if _verbose else "INFO")
        
        # 强制播放按照配置文件调节
        common_config["speed"] = min(2.0, max(1.0, common_config.get("speed", 1.0)))
        common_config["notopen_action"] = common_config.get("notopen_action", "retry")
        
        # 初始化超星实例
        chaoxing = init_chaoxing(common_config, tiku_config)
        
        # 设置外部通知
        notification = Notification()
        notification.config_set(notification_config)
        notification = notification.get_notification_from_config()
        notification.init_notification()
        
        # 检查当前登录状态
        _login_state = chaoxing.login(login_with_cookies=common_config.get("use_cookies", False))
        if not _login_state["status"]:
            raise LoginError(_login_state["msg"])
        
        # 获取所有的课程列表
        all_course = chaoxing.get_course_list()
        
        # 过滤要学习的课程
        course_task = filter_courses(all_course, common_config.get("course_list"))
        
        # 开始学习
        logger.info(f"课程列表过滤完毕, 当前课程任务数量: {len(course_task)}")
        if not course_task:
            logger.warning("没有需要学习的课程（已结束 / ID 不存在 / 账号下无课程），本次结束")
            notification.send("chaoxing : 没有需要学习的课程")
            return
        for course in course_task:
            process_course(chaoxing, course, common_config)
        
        _s = _TOTAL_STATS["success"]
        _l = _TOTAL_STATS["locked"]
        _k = _TOTAL_STATS["skipped"]
        _f = _TOTAL_STATS["failed"]
        logger.info("本次运行结束: 成功 {} / 未开启 {} / 跳过 {} / 失败 {}", _s, _l, _k, _f)
        if _f:
            logger.error(
                "本次有 {} 个章节失败，退出码设为 2，让 Actions 显式标红（避免绿勾掩盖失败）", _f)
            notification.send(
                f"chaoxing : 运行结束，有 {_f} 个章节失败（成功 {_s} / 未开启 {_l} / 跳过 {_k}）")
            raise SystemExit(2)
        if _l or _k:
            logger.warning("有 {} 个未开启、{} 个跳过章节，请检查日志", _l, _k)
            notification.send(
                f"chaoxing : 运行结束，成功 {_s} 个章节；未开启 {_l}；跳过 {_k}")
        else:
            logger.info("所有课程学习任务已完成")
            notification.send("chaoxing : 所有课程学习任务已完成")

    except SystemExit as e:
        if e.code != 0:
            logger.error(f"错误: 程序异常退出, 返回码: {e.code}")
        sys.exit(e.code)
    except KeyboardInterrupt as e:
        logger.error(f"错误: 程序被用户手动中断, {e}")
        sys.exit(130)
    except BaseException as e:
        logger.error(f"错误: {type(e).__name__}: {e}")
        logger.error(traceback.format_exc())
        try:
            notification.send(f"chaoxing : 出现错误 {type(e).__name__}: {e}\n{traceback.format_exc()}")
        except Exception:
            pass  # 如果通知发送失败，忽略异常
        raise e


if __name__ == "__main__":
    main()
