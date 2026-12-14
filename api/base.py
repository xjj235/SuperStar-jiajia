# -*- coding: utf-8 -*-
import functools
import html as html_lib
import json
import random
import re
import threading
import time
from urllib.parse import urljoin
import uuid
from difflib import SequenceMatcher
from enum import Enum, IntEnum
from hashlib import md5
from typing import Self, Optional, Literal

import requests
from loguru import logger
from requests import RequestException
from requests.adapters import HTTPAdapter

from api.logger import progress_bar

from api.answer import *
from api.answer_check import cut
from api.cipher import AESCipher
from api.config import GlobalConst as gc
from api.cookies import save_cookies, use_cookies
from api.quiz import match_answer, question_key
from api.question_bank import get_bank
from api.decode import (
    decode_course_list,
    decode_course_point,
    decode_course_card,
    decode_course_folder,
    decode_questions_info,
)
from api.exceptions import LoginError, MaxRetryExceeded


def get_timestamp():
    return str(int(time.time() * 1000))


class SessionManager:
    _instance = None
    _init_lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if getattr(self, "_initialized", False):
            return

        with self._init_lock:
            if getattr(self, "_initialized", False):
                return
            self._session = requests.Session()
            self._session.mount("https://", HTTPAdapter(max_retries=10))
            self._session.mount("http://", HTTPAdapter(max_retries=10))
            self._session.request = functools.partial(self._session.request, timeout=5)
            # For debug purposes
            # self._session.verify=False
            self._session.headers.clear()
            self._session.headers.update(gc.HEADERS)
            self._session.cookies.update(use_cookies())
            self._initialized = True

    @classmethod
    def get_instance(cls) -> Self:
        return cls()

    @classmethod
    def get_session(cls) -> requests.Session:
        instance = cls.get_instance()
        return instance._session

    @classmethod
    def update_cookies(cls):
        cls.get_instance()._session.cookies.update(use_cookies())


class Account:
    username = None
    password = None
    last_login = None
    isSuccess = None

    def __init__(self, _username, _password):
        self.username = _username
        self.password = _password


class RateLimiter:
    def __init__(self, call_interval):
        self.last_call = time.time()
        self.lock = threading.Lock()
        self.call_interval = call_interval

    def limit_rate(self, random_time=False, random_min=0.0, random_max=1.0):
        with self.lock:
            now = time.time()
            base_wait = max(self.last_call + self.call_interval - now, 0)
            extra_wait = random.uniform(random_min, random_max) if random_time else 0
            call_wait = base_wait + extra_wait
            self.last_call = now + call_wait

        time.sleep(call_wait)


class StudyResult(Enum):
    SUCCESS = 0
    FORBIDDEN = 1  # 403
    ERROR = 2
    TIMEOUT = 3
    SKIP = 4  # 平台本身不接受上报/无法完成，跳过而不是判失败

    def is_success(self):
        return self == StudyResult.SUCCESS

    def is_skip(self):
        return self == StudyResult.SKIP

    def is_failure(self):
        return self not in (StudyResult.SUCCESS, StudyResult.SKIP)


class SignType(IntEnum):
    NORMAL = 0
    GESTURE = 3
    LOCATION = 4


class ActivityStatus(IntEnum):
    ACTIVE = 1
    INACTIVE = 2


class ActivityType(IntEnum):
    SIGNIN = 2


class Chaoxing:
    def __init__(self, account: Account = None, tiku: Tiku = None, vision_conf: Optional[dict] = None, **kwargs):
        self.account = account
        self.cipher = AESCipher()
        self.tiku = tiku
        self.kwargs = kwargs
        self.rollback_times = 0
        self.rate_limiter = RateLimiter(0.5)  # 其他接口速率限制比较松
        self.video_log_limiter = RateLimiter(2)  # 上报进度极其容易卡验证码，限制2s一次
        self.vision = self._init_vision(vision_conf)
        self.vision_report_path = "vision_report.json"
        self._vision_calls = 0

    @staticmethod
    def _init_vision(vision_conf: Optional[dict]):
        """按配置构造视觉分析器；未启用或没 Key 时返回 None"""
        try:
            from api.config import load_vision_conf
            from api.vision import VisionProber

            conf = vision_conf if vision_conf is not None else load_vision_conf()
            if not conf.get("enabled", True):
                return None
            prober = VisionProber(conf)
            return prober if prober.enabled else None
        except Exception as e:  # 视觉是增强功能, 任何异常都降级
            logger.warning(f"视觉分析初始化失败，已关闭: {e}")
            return None

    def login(self, login_with_cookies=False):
        if login_with_cookies:
            logger.info("Logging in with cookies")
            SessionManager.update_cookies()
            logger.debug(f"Logged in with cookies: {SessionManager.get_instance()._session.cookies}")
            if not self._validate_cookie_session():
                logger.warning("Cookie 登录校验失败，尝试使用账号密码重新登录")
                if self.account and self.account.username and self.account.password:
                    return self.login(login_with_cookies=False)
                return {"status": False, "msg": "cookies 已失效，请更新 cookies 或提供账号密码"}
            logger.info("登录成功...")
            return {"status": True, "msg": "登录成功"}

        _session = requests.Session()
        _url = "https://passport2.chaoxing.com/fanyalogin"
        _data = {
            "fid": "-1",
            "uname": self.cipher.encrypt(self.account.username),
            "password": self.cipher.encrypt(self.account.password),
            "refer": "https%3A%2F%2Fi.chaoxing.com",
            "t": True,
            "forbidotherlogin": 0,
            "validate": "",
            "doubleFactorLogin": 0,
            "independentId": 0,
        }
        logger.trace("正在尝试登录...")
        resp = _session.post(_url, headers=gc.HEADERS, data=_data)
        if resp and resp.json()["status"] == True:
            save_cookies(_session)
            SessionManager.update_cookies()
            logger.info("登录成功...")
            return {"status": True, "msg": "登录成功"}
        else:
            return {"status": False, "msg": str(resp.json()["msg2"])}

    def _validate_cookie_session(self) -> bool:
        session = SessionManager.get_instance()._session
        if not session.cookies.get("_uid"):
            return False

        test_session = requests.Session()
        test_session.headers.update(gc.HEADERS)
        test_session.cookies.update(session.cookies.get_dict())

        try:
            resp = test_session.post(
                "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata",
                data={"courseType": 1, "courseFolderId": 0, "query": "", "superstarClass": 0},
                timeout=8,
            )
        except RequestException as exc:
            logger.debug("Cookie validation request failed: {}", exc)
            return False

        if resp.status_code != 200:
            return False

        if "passport2.chaoxing.com" in resp.text or "login" in resp.text.lower():
            return False

        return True

    def get_fid(self):
        _session = SessionManager.get_session()
        return _session.cookies.get("fid", 1024)

    def get_uid(self):
        s = SessionManager.get_session()
        if "_uid" in s.cookies:
            return s.cookies["_uid"]
        if "UID" in s.cookies:
            return s.cookies["UID"]
        raise ValueError("Cannot get uid !")

    def get_course_list(self):
        _session = SessionManager.get_session()
        _url = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/courselistdata"
        _data = {"courseType": 1, "courseFolderId": 0, "query": "", "superstarClass": 0}
        logger.trace("正在读取所有的课程列表...")

        # 接口突然抽风, 增加headers
        # 有可能只是referer的问题
        _headers = {
            "Referer": "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction?moocDomain=https://mooc1-1.chaoxing.com/mooc-ans",
        }
        _resp = _session.post(_url, headers=_headers, data=_data)
        self._ensure_ok(_resp, "课程列表")
        # logger.trace(f"原始课程列表内容:\n{_resp.text}")
        course_list = decode_course_list(_resp.text)
        if not course_list:
            logger.warning("课程列表解析结果为空，可能是登录态失效或账号下没有课程")
        logger.info("课程列表读取完毕...")

        _interaction_url = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction"
        _interaction_resp = _session.get(_interaction_url)
        course_folder = decode_course_folder(_interaction_resp.text)
        for folder in course_folder:
            _data = {
                "courseType": 1,
                "courseFolderId": folder["id"],
                "query": "",
                "superstarClass": 0,
            }
            _resp = _session.post(_url, data=_data)
            _resp_text = getattr(_resp, "text", "") or ""
            if _resp_text:
                course_list += decode_course_list(_resp_text)
        return course_list

    def get_activity_list(self, course: dict) -> list[dict]:
        s = SessionManager.get_session()
        url = "https://mobilelearn.chaoxing.com/v2/apis/active/student/activelist"
        params = {
            "fid": self.get_fid(),
            "courseId": course["courseId"],
            "classId": course["clazzId"],
            "showNotStartedActive": 0,
            "_": get_timestamp()
        }
        resp = s.get(url, params=params, allow_redirects=False)
        if resp.status_code != 200:
            logger.error("Failed to get activity list, return code: " + str(resp.status_code))
            logger.debug("Request url: " + resp.url)
            return []

        data = resp.json()
        if data["result"] != 1:
            logger.error("Unknown status: {} {}", data["result"], data["errorMsg"])
            logger.debug("Request url: " + resp.url)
            return []

        return data["data"]["activeList"]


    def pre_sign(self, course: dict, activity_id):
        s = SessionManager.get_session()
        params = {
            "general": 1,
            "sys": 1,
            "ls": 1,
            "appType": 15,
            "tid": '',
            "ut": 's',
            "uid": self.get_uid(),
            "activePrimaryId": activity_id,
            "courseId": course["courseId"],
            "classId": course["clazzId"],
        }
        resp = s.get('https://mobilelearn.chaoxing.com/newsign/preSign', params=params)
        resp_txt = resp.text
        logger.debug("Request url" + resp.url)
        if resp.status_code != 200:
            logger.error("Failed to get sign in, return code: " + str(resp.status_code) + "message: " + resp_txt)

        return resp_txt


    def sign_in_normal(self, course: dict, activity_id, name="", obj_id="aaa", lat=-1, lon=-1, type_=SignType.NORMAL):
        s = SessionManager.get_session()
        params = {
            "activeId": activity_id,
            "uid": self.get_uid(),
            "fid": self.get_fid(),
            "courseId": course["courseId"],
            "classId": course["clazzId"],
            "clientip": "",
            "objectId": obj_id,
            "name": name,
            "useragent": "",
            "latitude": lat,
            "longitude": lon,
            "appType": "15",
        }

        resp = s.get("https://mobilelearn.chaoxing.com/pptSign/stuSignajax", params=params)

        resp_txt = resp.text
        if resp.status_code != 200:
            logger.error("Failed to get sign in, return code: " + str(resp.status_code) + "message: " + resp_txt)

        if type_ != SignType.LOCATION:
            return resp_txt

        pattern = r"[^0-9\.]*(.+)米[^0-9\.]*"
        msg = re.match(pattern, resp_txt)
        logger.warning(f"距离签到位置 {msg}m")
        # TOD0: Implement triangulation for location signs
        return resp_txt


    def get_course_point(self, _courseid, _clazzid, _cpi):
        _session = SessionManager.get_session()
        _url = f"https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse?courseid={_courseid}&clazzid={_clazzid}&cpi={_cpi}&ut=s"
        logger.trace("URL: " + _url)
        logger.trace("开始读取课程所有章节...")
        _resp = _session.get(_url)
        self._ensure_ok(_resp, "课程章节")

        logger.trace(f"原始章节列表内容:\n{_resp.text}")
        _decoded = decode_course_point(_resp.text)
        if not _decoded.get("points"):
            logger.warning("课程章节解析结果为空，可能是登录态失效或课程已删除")
        logger.info("课程章节读取成功...")
        return _decoded

    def get_job_list(self, course: dict, point: dict) -> tuple[list[dict], dict]:
        _session = SessionManager.get_session()
        self.rate_limiter.limit_rate()
        job_list = []
        job_info = {}
        cards_params = {
            "clazzid": course["clazzId"],
            "courseid": course["courseId"],
            "knowledgeid": point["id"],
            "ut": "s",
            "cpi": course["cpi"],
            "v": "2025-0424-1038-3",
            "mooc2": 1
        }

        # 学习界面任务卡片数, 很少有3个的, 但是对于章节解锁任务点少一个都不行, 可以从API /mooc-ans/mycourse/studentstudyAjax获取值, 或者干脆直接加, 但二者都会造成额外的请求
        # 平台风控/模板未注入时, num=0 会返回「无 attachments」的占位页;
        # 此时必须退避重试, 否则章节会被误判成「任务点解析为 0」。
        # num>=1 的空页是正常的「没有更多卡片」, 不能重试(纯浪费时间)。
        _empty_streak = 0
        _retry_sleeps = (5, 15, 25)
        for _possible_num in "0123456":
            cards_params.update({"num": _possible_num})
            _job_list, _job_info = [], {}
            _sleeps = _retry_sleeps if _possible_num == "0" else (0,)
            for _attempt, _sleep in enumerate(_sleeps):
                _resp = _session.get("https://mooc1.chaoxing.com/mooc-ans/knowledge/cards",
                                      params=cards_params, timeout=30)
                if _resp.status_code != 200:
                    logger.warning(f"章节卡片请求异常: {_resp.status_code} 重试")
                    time.sleep(_sleep)
                    continue

                _job_list, _job_info = decode_course_card(_resp.text)
                if _job_list or not _job_info.get("needVisual"):
                    break
                # 占位页(风控或模板缺失): 平台的风控窗口通常几十秒, 按 5/15/25 秒退避
                if _attempt < len(_sleeps) - 1:
                    logger.debug("章节卡片为占位页(num={}), {} 秒后重试", _possible_num, _sleep)
                    time.sleep(_sleep)
            else:
                if _possible_num != "0":
                    logger.debug("章节无更多卡片(num={}): {}", _possible_num, point.get("title"))
            if _possible_num == "0" and not _job_list and _job_info.get("needVisual"):
                logger.warning("章节卡片连续返回占位页(num={}): {}", _possible_num, point.get("title"))

            if _job_info.get("notOpen", False):
                # 直接返回, 节省一次请求
                logger.info("该章节未开放")
                return [], _job_info

            job_list += _job_list
            job_info.update(_job_info)

            if _job_list:
                _empty_streak = 0
            else:
                _empty_streak += 1
                # 卡片可能落在较后的 num(实测 num=2 仍有文档任务点), 连续 2 页都空也要读到 num=3 再停
                if _empty_streak >= 2 and _possible_num >= "3":
                    break
            # 降低被风控的概率
            time.sleep(1.0)

        # 解析出真实任务点后, 单页的 resourceOnly/needVisual 标记不再适用于整章
        if job_list:
            for _k in ("resourceOnly", "needVisual", "emptyCard", "reason"):
                job_info.pop(_k, None)

        # 纯资源章节(附件里没有任何 job=true 的任务点): 平台只认「打开过学习页」,
        # 文档/视频这类资源上报一律返回「无效的请求参数」, 直接走 studentstudyAjax
        # 重要: 只要解析出真实任务点(job_list 非空)就按任务点处理;
        # realJobCount 会被后续 num 的空模板页覆盖成 0, 不能据此丢弃已解析的任务点。
        if not job_list:
            logger.info("章节只有资源没有任务点, 打开学习页登记完成: {}", point["title"])
            self.study_emptypage(course, point)
            job_list = []
        elif int(point.get("jobCount") or 0) > 0:
            _expected = int(point["jobCount"])
            if len(job_list) < _expected:
                # 解析出的任务点比平台显示的少 → 可能漏识别，必须查
                logger.warning("章节任务点可能漏识别: {} (平台={}, 解析={})",
                               point["title"], _expected, len(job_list))
            elif len(job_list) > _expected:
                # 平台 jobCount 口径不同(常显示「未完成数」/按任务点组计)，多解析出的属正常
                logger.debug("章节任务点数量多于平台 jobCount: {} (平台={}, 解析={})",
                             point["title"], _expected, len(job_list))

        return job_list, job_info

    def get_enc(self, clazzId, jobid, objectId, playingTime, duration, userid):
        return md5(
            f"[{clazzId}][{userid}][{jobid}][{objectId}][{playingTime * 1000}][d_yHJ!$pdA~5][{duration * 1000}][0_{duration}]"
            .encode()).hexdigest()

    def video_progress_log(
            self,
            _session,
            _course,
            _job,
            _job_info,
            _dtoken,
            _duration,
            _playingTime,
            _type: str = "Video",
            _isdrag: int = 3,
            headers: Optional[dict] = None,
    ) -> tuple[bool, int]:

        if headers is None:
            logger.warning("null headers")
            headers = gc.VIDEO_HEADERS

        self.video_log_limiter.limit_rate(random_time=True, random_max=2)

        if "courseId" in _job["otherinfo"]:
            logger.error(_job["otherinfo"])
            raise RuntimeError("this is not possible")

        enc = self.get_enc(_course["clazzId"], _job["jobid"], _job["objectid"], _playingTime, _duration, self.get_uid())
        params = {
            "clazzId": _course["clazzId"],
            "playingTime": _playingTime,
            "duration": _duration,
            "clipTime": f"0_{_duration}",
            "objectId": _job["objectid"],
            "otherInfo": _job["otherinfo"],
            "courseId": _course["courseId"],
            "jobid": _job["jobid"],
            "userid": self.get_uid(),
            "isdrag": _isdrag,
            "view": "pc",
            "enc": enc,
            "dtype": _type
        }

        _url = (
            f"https://mooc1.chaoxing.com/mooc-ans/multimedia/log/a/"
            f"{_course['cpi']}/"
            f"{_dtoken}"
        )

        face_capture_enc = _job["videoFaceCaptureEnc"]
        att_duration = _job["attDuration"]
        att_duration_enc = _job["attDurationEnc"]

        if face_capture_enc:
            params["videoFaceCaptureEnc"] = face_capture_enc
        if att_duration:
            params["attDuration"] = att_duration
        if att_duration_enc:
            params["attDurationEnc"] = att_duration_enc

        rt = _job['rt']
        if not rt:
            rt_search = re.search(r"-rt_([1d])", _job['otherinfo'])
            if rt_search:
                rt_char = rt_search.group(1)
                rt = "0.9" if rt_char == "d" else "1"
                logger.trace(f"Got rt from otherinfo: {rt}")

        if rt:
            logger.trace(f"Got rt: {rt}")
            _job['rt'] = rt
            params.update({"rt": rt,
                           "_t": get_timestamp()})
            resp = _session.get(_url, params=params, headers=headers)
        else:
            logger.warning("Failed to get rt")
            for rt in [0.9, 1]:
                params.update({"rt": rt,
                               "_t": get_timestamp()})
                resp = _session.get(_url, params=params, headers=headers)
                if resp.status_code == 200:
                    logger.trace(resp.text)
                    return self._passed_of(resp), 200
                # elif resp.ok:
                #    # TODO: 处理验证码
                #    pass
                elif resp.status_code == 403:
                    logger.warning("出现403报错, 正常尝试切换rt")

                else:
                    logger.warning("未知错误 jobid={}, status_code={}, 摘要:\n{}",
                                   _job.get("jobid"),
                                   resp.status_code,
                                   resp.text[:200])
                    break

        if resp.status_code == 200:
            logger.trace(resp.text)
            return self._passed_of(resp), 200

        elif resp.status_code == 403:
            logger.debug(
                "视频进度上报返回403, jobid={}, 摘要={}",
                _job.get("jobid"),
                resp.text[:200],
            )

            # 若出现两个rt参数都返回403的情况, 则跳过当前任务
            logger.warning("视频进度上报403(非任务点或已失效), 跳过当前任务点...")
            logger.error("请求url: {}", resp.url)
            logger.error("请求头: {}", dict(_session.headers) | headers)
            return False, 403

        logger.error(f"未知错误: {resp.status_code}")
        logger.error("请求url:", resp.url)
        logger.error("请求头：", dict(_session.headers) | headers)
        return False, resp.status_code

    def _refresh_video_status(self, session: requests.Session, job: dict, _type: Literal["Video", "Audio"]) \
            -> Optional[dict]:
        self.rate_limiter.limit_rate(random_time=True, random_max=0.2)
        headers = gc.VIDEO_HEADERS if _type == "Video" else gc.AUDIO_HEADERS
        info_url = (
            f"https://mooc1.chaoxing.com/ananas/status/{job['objectid']}?"
            f"k={self.get_fid()}&flag=normal"
        )
        try:
            resp = session.get(info_url, timeout=8, headers=headers)
        except RequestException as exc:
            logger.debug("刷新视频状态失败: {}", exc)
            return None

        if resp.status_code != 200:
            logger.debug("刷新视频状态返回码异常: {}" % resp.status_code)
            logger.debug(resp.text)
            return None

        try:
            data = resp.json()
        except ValueError as exc:
            logger.debug("解析视频状态响应失败: {}", exc)
            return None

        if data.get("status") == "success":
            return data

        return None

    def _recover_after_forbidden(self, session: requests.Session, job: dict, _type: Literal["Video", "Audio"]):
        SessionManager.update_cookies()
        refreshed = self._refresh_video_status(session, job, _type)
        if refreshed:
            return refreshed

        # FIXME: Temporarily disabled for multithreading support
        if False and self.account and self.account.username and self.account.password:
            login_result = self.login(login_with_cookies=False)
            if login_result.get("status"):
                SessionManager.update_cookies()
                return self._refresh_video_status(session, job, _type)
            logger.warning("账号密码登录失败: {}", login_result.get("msg"))

        return None

    def study_video(self, _course, _job, _job_info, _speed: float = 1.0,
                    _type: Literal["Video", "Audio"] = "Video") -> StudyResult:
        _session = SessionManager.get_session()

        headers = gc.VIDEO_HEADERS if _type == "Video" else gc.AUDIO_HEADERS
        _info_url = f"https://mooc1.chaoxing.com/ananas/status/{_job['objectid']}?k={self.get_fid()}&flag=normal"
        _video_info = _session.get(_info_url, headers=headers).json()

        if _video_info["status"] != "success":
            logger.error(f"Unknown status: {_video_info['status']}")
            return StudyResult.ERROR

        _dtoken = _video_info["dtoken"]

        _crc = _video_info["crc"]
        _key = _video_info["key"]

        # Time in the real world: last_iter, gc.THRESHOLD
        # Time in the video (can be scaled with the speed factor): duration, play_time, last_log_time, wait_time

        duration = int(_video_info["duration"])
        play_time = int(_job["playTime"]) // 1000
        last_log_time = 0
        last_iter = time.time()
        wait_time = int(random.uniform(30, 90))

        logger.info(f"开始任务: {_job['name']}, 总时长: {duration}s, 已进行: {play_time}s")

        # 终端用 tqdm 进度条; CI/重定向环境只按 10% 打一行日志(避免每秒钟一行空格和光标符)
        pbar = progress_bar(duration, play_time, _job["name"])

        forbidden_retry = 0
        max_forbidden_retry = 2
        # 只增不减: 平台按“最后上报的进度”记, 上报更小的值会把已完成的视频打回去
        _max_reported = int(play_time)

        passed, state = self.video_progress_log(_session, _course, _job, _job_info, _dtoken, duration, duration,
                                                _type, headers=headers, _isdrag=4)
        if passed:
            pbar.close()
            logger.info("任务瞬间完成: {}", _job['name'])
            return StudyResult.SUCCESS

        _loop_start = time.time()
        _max_wall = max(900, duration * 4)
        while not passed:
            if time.time() - _loop_start > _max_wall:
                logger.error("视频任务超时未完成（已等待 {}s），中止: {}", int(time.time() - _loop_start), _job["name"])
                pbar.close()
                return StudyResult.ERROR
            # Sometimes the last request needs to be sent several times to complete the task
            if play_time - last_log_time >= wait_time or play_time == duration:

                _report_time = max(int(play_time), _max_reported)
                _max_reported = _report_time
                passed, state = self.video_progress_log(_session, _course, _job, _job_info, _dtoken, duration,
                                                        _report_time, _type, headers=headers)

                if state == 403:
                    if forbidden_retry >= max_forbidden_retry:
                        pbar.close()
                        logger.warning("403重试失败, 跳过当前任务")
                        return StudyResult.FORBIDDEN
                    forbidden_retry += 1
                    logger.warning(
                        "出现403报错, 正在尝试刷新会话状态 (第{}次)",
                        forbidden_retry,
                    )
                    time.sleep(random.uniform(2, 4))
                    refreshed_meta = self._recover_after_forbidden(_session, _job, _type)
                    if refreshed_meta:
                        # FIXME: if those keys aren't present, it should be considered an error rather than falling back
                        _dtoken = refreshed_meta.get("dtoken", _dtoken)
                        _duration = refreshed_meta.get("duration", duration)
                        play_time = refreshed_meta.get("playTime", play_time)

                        logger.debug("Refreshed token: {}, duration: {}, play time: {}", _dtoken, _duration, play_time)
                        continue

                elif not passed and state != 200:
                    pbar.close()
                    return StudyResult.ERROR

                wait_time = int(random.uniform(30, 90))
                last_log_time = play_time

                logger.trace("Progress logged")

            # Uploading the progress takes time, we assume that the video is still playing in the background, this manually calculates the time elapsed
            dt = (time.time() - last_iter) * _speed
            last_iter = time.time()
            play_time = min(duration, play_time + dt)

            pbar.n = int(play_time)
            pbar.refresh()
            time.sleep(gc.THRESHOLD)

        pbar.close()
        logger.info("任务完成: {}", _job['name'])
        return StudyResult.SUCCESS

    def study_document(self, _course, _job) -> StudyResult:
        """
        Study a document in Chaoxing platform.

        This method makes a GET request to fetch document information for a given course and job.

        Args:
            _course (dict): Dictionary containing course information with keys:
                - courseId: ID of the course
                - clazzId: ID of the class
            _job (dict): Dictionary containing job information with keys:
                - jobid: ID of the job
                - otherinfo: String containing node information
                - jtoken: Authentication token for the job

        Returns:
            requests.Response: Response object from the GET request

        Note:
            This method requires the following helper functions:
            - init_session(): To initialize a new session
            - get_timestamp(): To get current timestamp
            - re module for regular expression matching
        """
        _session = SessionManager.get_session()
        _url = f"https://mooc1.chaoxing.com/ananas/job/document?jobid={_job['jobid']}&knowledgeid={re.findall(r'nodeId_(.*?)-', _job['otherinfo'])[0]}&courseid={_course['courseId']}&clazzid={_course['clazzId']}&jtoken={_job['jtoken']}&_dc={get_timestamp()}"
        _resp = _session.get(_url)
        if _resp.status_code != 200:
            return StudyResult.ERROR
        # 平台返回 200 不代表任务点上报成功，必须看响应体
        try:
            _body = _resp.json()
        except Exception:
            _body = None
        if isinstance(_body, dict) and _body.get("status") is False:
            logger.warning(
                "文档任务点平台未登记完成: {} (jobid={}, {})",
                _job.get("name") or _job.get("objectid") or "",
                _job.get("jobid", ""),
                _body.get("msg", ""),
            )
            return StudyResult.SKIP
        return StudyResult.SUCCESS

    def study_image(self, _course, _job) -> StudyResult:
        """插图类任务点。is_job=True 才登记完成；否则只做视觉分析，不影响章节统计"""
        if not _job.get("is_job") or not _job.get("jobid"):
            self.vision_log(_course, _job)
            return StudyResult.SUCCESS
        _knowledgeid = re.findall(r"nodeId_(.*?)-", _job.get("otherinfo", ""))
        if not _knowledgeid:
            return StudyResult.ERROR
        _session = SessionManager.get_session()
        _url = (
            f"https://mooc1.chaoxing.com/ananas/job/document?jobid={_job['jobid']}"
            f"&knowledgeid={_knowledgeid[0]}&courseid={_course['courseId']}"
            f"&clazzid={_course['clazzId']}&jtoken={_job.get('jtoken', '')}&_dc={get_timestamp()}"
        )
        _resp = _session.get(_url)
        self.vision_log(_course, _job)
        if _resp.status_code != 200:
            logger.warning("插图任务点上报失败: {} 状态码 {}", _job.get("name", ""), _resp.status_code)
            return StudyResult.ERROR
        try:
            _body = _resp.json()
        except ValueError:
            _body = None
        if not isinstance(_body, dict):
            logger.warning("插图任务点上报返回非 JSON，无法确认是否登记: {}", _job.get("name", ""))
            return StudyResult.SKIP
        if _body.get("status") is False or str(_body.get("status")).lower() in ("false", "0"):
            logger.warning("插图任务点平台未登记完成: {} ({})", _job.get("name", ""), _body.get("msg"))
            return StudyResult.SKIP
        return StudyResult.SUCCESS

    @staticmethod
    def _parse_marg(html_text: str) -> dict:
        """从章节卡片页里抠出 mArg 这个 JS 对象"""
        _m = re.search(r"mArg\s*=\s*(?=\{)", html_text)
        if not _m:
            return {}
        _start = html_text.find("{", _m.end())
        _depth = 0
        for _i in range(_start, len(html_text)):
            if html_text[_i] == "{":
                _depth += 1
            elif html_text[_i] == "}":
                _depth -= 1
                if _depth == 0:
                    try:
                        return json.loads(html_text[_start:_i + 1])
                    except ValueError:
                        return {}
        return {}

    def _vote_jtoken(self, _session, _course, _job_info, _prop) -> str:
        """投票/问卷的 jtoken 只在 attachments 里，按 mid 匹配"""
        _kid = str(_job_info.get("knowledgeid") or "")
        if not _kid:
            return ""
        _params = {
            "clazzid": str(_course["clazzId"]),
            "courseid": str(_course["courseId"]),
            "knowledgeid": _kid,
            "ut": "s",
            "cpi": str(_course["cpi"]),
            "v": "2025-0424-1038-3",
            "mooc2": "1",
            "num": "0",
        }
        try:
            _resp = _session.get("https://mooc1.chaoxing.com/mooc-ans/knowledge/cards", params=_params)
            _marg = self._parse_marg(_resp.text)
        except Exception as _e:  # noqa: BLE001
            logger.debug(f"投票 jtoken 获取失败: {_e}")
            return ""
        _mid = str(_prop.get("mid") or "")
        for _item in _marg.get("attachments") or []:
            _p = _item.get("property") or {}
            if _mid and str(_p.get("mid") or "") == _mid and _item.get("jtoken"):
                return _item["jtoken"]
        for _item in _marg.get("attachments") or []:
            if _item.get("jtoken"):
                return _item["jtoken"]
        return ""

    def study_vote(self, _course, _job, _job_info) -> StudyResult:
        """投票/问卷任务点：自动作答后调 /mooc-ans/job/vote 登记完成"""
        _prop = _job.get("property") or {}
        _active_id = str(_prop.get("id") or "")
        if not _active_id:
            logger.warning(f"投票任务缺少 activeId，跳过: {_job.get('name', '')}")
            return StudyResult.SKIP
        _session = SessionManager.get_session()
        _courseid, _clazzid = str(_course["courseId"]), str(_course["clazzId"])
        _kid = str(_job_info.get("knowledgeid") or "")
        _referer = (
            f"https://mobilelearn.chaoxing.com/page/questionnaire/"
            f"answerQuestionChapter?activeId={_active_id}"
        )
        logger.info(f"投票/问卷任务 -> {_job.get('name', '')} (activeId={_active_id})")
        try:
            _resp = _session.get(
                "https://mobilelearn.chaoxing.com/v2/apis/quiz/quizDetail",
                params={"activeId": _active_id, "moreClassAttendEnc": ""},
                headers={"Referer": _referer},
            )
            _detail = _resp.json()
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"投票详情获取失败: {_e}")
            return StudyResult.SKIP
        if str(_detail.get("result")) != "1":
            logger.warning(f"投票详情获取失败: {_detail.get('msg') or _detail.get('errorMsg')}")
            return StudyResult.SKIP
        _data = _detail.get("data") or {}
        _questions = _data.get("questionlist") or []
        _pairs = [
            ("preventsubmit", "0"),
            ("courseId", _courseid),
            ("classId", _clazzid),
            ("activeId", _active_id),
        ]
        _pairs += [("questionId", str(_q.get("id") or "")) for _q in _questions]
        _answered = 0
        for _q in _questions:
            try:
                _type = int(_q.get("type") or 0)
            except (TypeError, ValueError):
                _type = 0
            if _type not in (0, 1):
                continue
            try:
                _opts = json.loads(_q.get("options") or "[]")
            except ValueError:
                _opts = []
            _names = [
                str(_o.get("name")) for _o in _opts
                if isinstance(_o, dict) and _o.get("name") not in (None, "")
            ]
            if not _names:
                continue
            _pairs.append(("answer" + str(_q.get("id") or ""), _names[0]))
            _answered += 1
        if not _answered:
            logger.warning(f"投票题目无法解析出选项，跳过: {_job.get('name', '')}")
            return StudyResult.SKIP
        try:
            _post = _session.post(
                "https://mobilelearn.chaoxing.com/v2/apis/studentQuestion/doQuestion",
                data=_pairs,
                headers={"Referer": _referer},
            )
            _ret = _post.json()
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"投票提交失败: {_e}")
            return StudyResult.SKIP
        if str(_ret.get("result")) != "1":
            _msg = str(_ret.get("msg") or _ret.get("errorMsg") or "")
            if "已" not in _msg:
                logger.warning(f"投票提交失败: {_msg}")
                return StudyResult.SKIP
        if not _kid:
            _kid = re.findall(r"nodeId_(.*?)-", _job.get("otherinfo", ""))
            _kid = _kid[0] if _kid else ""
        _jtoken = self._vote_jtoken(_session, _course, _job_info, _prop)
        try:
            _fin = _session.get(
                "https://mooc1.chaoxing.com/mooc-ans/job/vote",
                params={
                    "jobid": _job.get("jobid", ""),
                    "knowledgeid": _kid,
                    "courseid": _courseid,
                    "clazzid": _clazzid,
                    "jtoken": _jtoken,
                    "checkMicroTopic": "true",
                    "microTopicId": "",
                },
                headers={"Referer": "https://mooc1.chaoxing.com/ananas/modules/zt/vote/index-pc-new.html"},
            )
            _fin_json = _fin.json()
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"投票完成登记失败: {_e}")
            return StudyResult.SKIP
        if not _fin_json.get("status"):
            logger.warning(f"投票完成登记失败: {_fin_json.get('msg')}")
            return StudyResult.SKIP
        logger.info(f"投票/问卷已完成: {_job.get('name', '')}（作答 {_answered} 题）")
        return StudyResult.SUCCESS

    def vision_probe_point(self, _course, _point, images=None, kind: str = "task_point") -> dict:
        """视觉兜底：对章节点做归类与摘要，结果只用于日志/报告，不改变完成状态"""
        if not self.vision:
            return {}
        try:
            _imgs = list(images or [])
            if not _imgs:
                _imgs = self.vision_wrap_images(_point)
            _got = self.vision.analyze_many(_imgs, kind=kind, limit=self.vision.max_images_per_job)
            if not _got:
                return {}
            _best = max(_got, key=lambda x: float(x.get("confidence") or 0))
            _result = {
                "page_type": _best.get("page_type", "unknown"),
                "need_action": _best.get("need_action", "none"),
                "summary": _best.get("summary", ""),
                "confidence": _best.get("confidence", 0.0),
                "title": _best.get("title", ""),
            }
            self._write_vision_report(
                {
                    "course": _course.get("title", ""),
                    "point": _point.get("title", ""),
                    "source": "point",
                    **_result,
                }
            )
            return _result
        except Exception as e:  # 视觉只是增强, 绝不抛出
            logger.warning(f"视觉兜底分析失败: {e}")
            return {}

    def vision_log(self, _course, _job) -> None:
        """把单任务点的视觉结论写日志与 vision_report.json"""
        if not self.vision:
            return
        try:
            _got = self.vision.analyze_many(_job.get("images") or [], kind="task_point")
            if not _got:
                return
            _best = max(_got, key=lambda x: float(x.get("confidence") or 0))
            logger.info(
                f"视觉分析[{_job.get('type')}] {_job.get('name', '')[:30]}: "
                f"{_best.get('page_type')}/{_best.get('need_action')} "
                f"conf={_best.get('confidence')} {str(_best.get('summary', ''))[:60]}"
            )
            if float(_best.get("confidence") or 0) >= self.vision.min_confidence:
                self._write_vision_report(
                    {
                        "course": _course.get("title", ""),
                        "job": str(_job.get("name", ""))[:80],
                        "job_type": _job.get("type", ""),
                        "page_type": _best.get("page_type"),
                        "need_action": _best.get("need_action"),
                        "summary": _best.get("summary"),
                        "action_hint": _best.get("action_hint", ""),
                        "confidence": _best.get("confidence"),
                    }
                )
        except Exception as e:
            logger.warning(f"视觉分析失败: {e}")

    @staticmethod
    def vision_wrap_images(_point) -> list:
        """章节点自身没有图片字段时返回空（保留扩展位）"""
        return []

    def _write_vision_report(self, entry: dict) -> None:
        """append 一行 JSON 到 vision_report.json，便于人工核对"""
        try:
            import json as _json

            with open(self.vision_report_path, "a", encoding="utf-8") as _f:
                _f.write(_json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    @staticmethod
    def _answered_state(text: str) -> str:
        """判断章节测验页面的作答状态: answered(已完成且有成绩) / pending(已交卷待批阅) / fresh(未作答)"""
        if not text:
            return "fresh"
        if "function reediter(" in text or "function reediter (" in text:
            return "answered"
        if ("本次成绩" in text or "我的成绩" in text) and "重做" in text:
            return "answered"
        if "待批阅" in text or "已交卷" in text:
            return "pending"
        return "fresh"

    def study_work(self, _course, _job, _job_info) -> StudyResult:
        # FIXME: 这一块可以单独搞一个类出来了，方法里面又套方法，每一次调用都会创建新的方法，十分浪费
        if self.tiku.DISABLE or not self.tiku:
            return StudyResult.SUCCESS
        _ORIGIN_HTML_CONTENT = ""  # 用于配合输出网页源码, 帮助修复#391错误
        # 低分重做轮：让题库忽略旧的 AI/缓存答案，重新作答（避免每轮提交同一份错答案）
        try:
            self.tiku._force_refresh = getattr(self, "_redo_depth", 0) > 0
        except Exception:
            pass

        def random_answer(options: str) -> str:
            answer = ""
            if not options:
                return answer

            if q["type"] == "multiple":
                logger.debug(f"当前选项列表[cut前] -> {options}")
                _op_list = multi_cut(options)
                logger.debug(f"当前选项列表[cut后] -> {_op_list}")

                if not _op_list:
                    logger.error(
                        "选项为空, 未能正确提取题目选项信息! 请反馈并提供以上信息"
                    )
                    return answer

                available_options = len(_op_list)
                select_count = 0

                # 根据可用选项数量调整可能选择的选项数
                if available_options <= 1:
                    select_count = available_options
                else:
                    max_possible = min(4, available_options)
                    min_possible = min(2, available_options)

                    weights_map = {
                        2: [1.0],
                        3: [0.3, 0.7],
                        4: [0.1, 0.5, 0.4],
                        5: [0.1, 0.4, 0.3, 0.2],
                    }

                    weights = weights_map.get(max_possible, [0.3, 0.4, 0.3])
                    possible_counts = list(range(min_possible, max_possible + 1))

                    weights = weights[:len(possible_counts)]

                    weights_sum = sum(weights)
                    if weights_sum > 0:
                        weights = [w / weights_sum for w in weights]

                    select_count = random.choices(possible_counts, weights=weights, k=1)[0]

                selected_options = random.sample(_op_list, select_count) if select_count > 0 else []

                for option in selected_options:
                    answer += option[:1]  # 取首字为答案，例如A或B

                answer = "".join(sorted(answer))
            elif q["type"] == "single":
                answer = random.choice(options.split("\n"))[:1]  # 取首字为答案, 例如A或B
            # 判断题处理
            elif q["type"] == "judgement":
                # answer = self.tiku.jugement_select(_answer)
                answer = "true" if random.choice([True, False]) else "false"
            logger.info(f"随机选择 -> {answer}")
            return answer

        def multi_cut(answer: str):
            """
            将多选题答案字符串按特定字符进行切割, 并返回切割后的答案列表

            参数:
            answer(str): 多选题答案字符串.

            返回:
            list[str]: 切割后的答案列表,如果无法切割, 则返回默认的选项列表None

            注意:
            如果无法从网页中提取题目信息,将记录警告日志并返回None
            """
            # cut_char = [',','，','|','\n','\r','\t','#','*','-','_','+','@','~','/','\\','.','&',' ']    # 多选答案切割符
            # ',' 在常规被正确划分的, 选项中出现, 导致 multi_cut 无法正确划分选项 #391
            # IndexError: Cannot choose from an empty sequence #391
            # 同时为了避免没有考虑到的 case, 应该先按照 '\n' 匹配, 匹配不到再按照其他字符匹配
            cut_char = [
                "\n",
                ",",
                "，",
                "|",
                "\r",
                "\t",
                "#",
                "*",
                "-",
                "_",
                "+",
                "@",
                "~",
                "/",
                "\\",
                ".",
                "&",
                " ",
                "、",
            ]  # 多选答案切割符
            res = cut(answer)
            if res is None:
                logger.warning(
                    f"未能从网页中提取题目信息, 以下为相关信息：\n\t{answer}\n\n{_ORIGIN_HTML_CONTENT}\n"
                )  # 尝试输出网页内容和选项信息
                logger.warning("未能正确提取题目选项信息! 请反馈并提供以上信息")
                return None
            else:
                return res

        def clean_res(res):
            cleaned_res = []
            if isinstance(res, str):
                res = [res]
            for c in res:
                # 仅在字符串长度大于1时才尝试去除开头的字母编号，防止误删单个字母答案
                cleaned = re.sub(r'^[A-Za-z]\s*[.、:：)?）]?\s*|[.,!?;:，。！？；：]', '', c) if len(c) > 1 else c
                cleaned_res.append(cleaned.strip())

            return cleaned_res

        def normalize_text(text: str) -> str:
            if not isinstance(text, str):
                text = str(text)
            # 统一常见异体字符，降低“风/⻛”类差异导致的匹配失败。
            char_map = str.maketrans({
                '⻛': '风',
                '⻔': '门',
                '⻋': '车',
                '⻢': '马',
            })
            normalized = text.translate(char_map)
            normalized = re.sub(r'^[A-Za-z]\s*[.、:：)?）]?\s*', '', normalized)
            normalized = re.sub(r'\s+', '', normalized)
            normalized = re.sub(r'[，。！？；：,.!?;:()（）\[\]【】"“”‘’\-_/\\|]', '', normalized)
            return normalized.lower()

        def get_option_text(option: str) -> str:
            return re.sub(r'^[A-Za-z]\s*[.、:：)?）]?\s*', '', option).strip()

        def best_option_by_similarity(target: str, options: list, threshold: float = 0.8) -> str:
            if not target or not options:
                return ""
            target_norm = normalize_text(target)
            if not target_norm:
                return ""

            best_letter = ""
            best_score = 0.0
            for option in options:
                option_text = get_option_text(option)
                option_norm = normalize_text(option_text)
                if not option_norm:
                    continue
                score = SequenceMatcher(None, target_norm, option_norm).ratio()
                if score > best_score:
                    best_score = score
                    best_letter = option[:1]

            if best_score >= threshold:
                logger.info(f"相似度兜底匹配成功: {best_letter} (score={best_score:.2f}, threshold={threshold:.2f})")
                return best_letter
            return ""

        def is_subsequence(a, o):
            iter_o = iter(o)
            return all(c in iter_o for c in a)

        # FIXME: Use tenacity for retrying
        def with_retry(max_retries=3, delay=1):
            def decorator(func):
                def wrapper(*args, **kwargs):
                    retries = 0
                    while retries < max_retries:
                        try:
                            _resp = func(*args, **kwargs)

                            # 未创建完成该测验则不进行答题，目前遇到的情况是未创建完成等同于没题目
                            if '教师未创建完成该测验' in _resp.text:
                                raise PermissionError("教师未创建完成该测验")

                            questions = decode_questions_info(_resp.text)

                            if _resp.status_code == 200 and questions.get("questions"):
                                return (_resp, questions)

                            logger.warning(
                                f"无效响应 (Code: {getattr(_resp, 'status_code', 'Unknown')}), 重试中... ({retries + 1}/{max_retries})")

                        except requests.exceptions.RequestException as e:
                            logger.warning(f"请求失败: {str(e)[:50]}, 重试中... ({retries + 1}/{max_retries})")
                        retries += 1
                        time.sleep(delay * (2 ** retries))
                    raise MaxRetryExceeded(f"超过最大重试次数 ({max_retries})")

                return wrapper

            return decorator

        # 学习通这里根据参数差异能重定向至两个不同接口, 需要定向至https://mooc1.chaoxing.com/mooc-ans/workHandle/handle
        _session = SessionManager.get_session()

        _url = "https://mooc1.chaoxing.com/mooc-ans/api/work"

        _work_params = {
            "api": "1",
            "workId": _job["jobid"].replace("work-", ""),
            "jobid": _job["jobid"],
            "originJobId": _job["jobid"],
            "needRedirect": "true",
            "skipHeader": "true",
            "knowledgeid": str(_job_info["knowledgeid"]),
            "ktoken": _job_info["ktoken"],
            "cpi": _job_info["cpi"],
            "ut": "s",
            "clazzId": _course["clazzId"],
            "type": "",
            "enc": _job["enc"],
            "mooc2": "1",
            "courseid": _course["courseId"],
        }

        # 已提交过的测验会 302 到批阅页，此时不该重复作答，按已完成处理
        try:
            _probe = _session.get(_url, params=_work_params)
            if _probe.status_code == 403:
                if _job.get("soft"):
                    logger.info(f"作业/测验无访问权限(非任务点)，忽略: {_job.get('name', '')}")
                    return StudyResult.SUCCESS
                logger.warning(f"章节测验无访问权限(403)，跳过: {_job.get('name', '')}")
                return StudyResult.SKIP
            _probe_url = str(getattr(_probe, "url", "") or "")
            _probe_text = getattr(_probe, "text", "") or ""
            if "selectWorkQuestionYiPiYue" in _probe_url or "查看已批阅作业" in _probe_text:
                logger.info(f"章节测验已提交(已批阅)，跳过作答: {_job.get('name', '')}")
                return StudyResult.SUCCESS
            # 已完成/已交卷的测验默认不再重做: 超星按“最后一次提交”记分，重做答低会把 100 分覆盖掉
            # 但「未达到及格线、需要重做」的测验会重新出题（URL 带 workAnswerId），属于可作答状态
            if "workAnswerId" in _probe_url and ("TiMu" in _probe_text or "answer" in _probe_text):
                _state = "fresh"
            else:
                _state = self._answered_state(_probe_text)
            if _state == "answered":
                if not getattr(self.tiku, "ALLOW_RETAKE", False):
                    logger.info(f"章节测验已作答且有成绩，默认跳过以免覆盖已有成绩（allow_retake=true 可强制重做）: {_job.get('name', '')}")
                    return StudyResult.SUCCESS
                logger.warning(f"允许重做，将重新作答并覆盖原成绩: {_job.get('name', '')}")
            elif _state == "pending":
                logger.warning(f"章节测验已交卷待老师批阅，批阅前不计完成，跳过: {_job.get('name', '')}")
                return StudyResult.SKIP
            # 已作答页面只给「重做」入口, 平台仍可能拒绝重做(次数用尽/已截止), 此时再提交必然失败
            # 低分重做页(workAnswerId)本身已确认可重做，不需要再走这里
            if "workAnswerId" not in _probe_url and (
                "function reediter(" in _probe_text or "function reediter (" in _probe_text
            ):
                _redo = re.search(
                    r'function\s+reediter\s*\(\s*\)\s*\{[^}]*?location\.href\s*=\s*"([^"]+)"', _probe_text
                )
                if _redo:
                    try:
                        _redo_resp = _session.get(
                            urljoin("https://mooc1.chaoxing.com", _redo.group(1)),
                            headers={"Referer": _probe_url or _url},
                        )
                        _redo_text = getattr(_redo_resp, "text", "") or ""
                        if "提交失败" in _redo_text or "已截止" in _redo_text or "不允许" in _redo_text:
                            logger.warning(
                                f"章节测验已提交且平台拒绝重做（{_job.get('name') or _job.get('jobid', '')}），跳过"
                            )
                            return StudyResult.SKIP
                    except RequestException:
                        pass
        except RequestException:
            pass

        @with_retry(max_retries=3, delay=1)
        def fetch_response():
            return _session.get(_url, params=_work_params)

        final_resp = {}
        questions = {}

        try:
            final_resp, questions = fetch_response()
        except Exception as e:
            logger.error(f"请求失败: {e}")
            # 页面 200 但没有题目卡片（未开放、已截止、空壳页）, 记跳过而不是反复重试
            _plain = None
            try:
                _plain = _session.get(_url, params=_work_params)
            except RequestException:
                _plain = None
            if _plain is not None and getattr(_plain, "status_code", 0) == 403:
                if _job.get("soft"):
                    logger.info(f"作业/测验无访问权限(非任务点)，忽略: {_job.get('name', '')}")
                    return StudyResult.SUCCESS
                logger.warning(f"章节测验无访问权限(403)，跳过: {_job.get('name', '')}")
                return StudyResult.SKIP
            if _plain is not None and getattr(_plain, "status_code", 0) == 200:
                _text = getattr(_plain, "text", "") or ""
                if not self._has_question_body(_text):
                    logger.warning(
                        f"章节测验页面无题目（可能未开放/已截止/已批阅），跳过: {_job.get('name', '')}"
                    )
                    return StudyResult.SKIP
            return StudyResult.ERROR

        if not questions.get("questions"):
            logger.warning(f"章节测验解析到 0 道题，跳过: {_job.get('name', '')}")
            return StudyResult.SKIP

        _ORIGIN_HTML_CONTENT = final_resp.text  # 用于配合输出网页源码, 帮助修复#391错误

        # 搜题
        total_questions = len(questions["questions"])
        found_answers = 0
        batch = uuid.uuid4().hex
        bank = getattr(self.tiku, "BANK", None)
        submitted = []
        for q in questions["questions"]:
            logger.debug(f"当前题目信息 -> {q}")
            # 添加搜题延迟 #428 - 默认0s延迟
            query_delay = self.kwargs.get("query_delay", 0)
            time.sleep(query_delay)
            qkey = question_key(q.get("title"), q.get("type"))
            res = self.tiku.query(q)
            answer = ""
            if res:
                mr = match_answer(res, q, self.tiku.true_list, self.tiku.false_list)
                if mr.ok:
                    answer = mr.value
                    logger.debug(f"答案匹配方式={mr.method} 置信度={mr.confidence:.2f} {mr.detail}")
                else:
                    logger.warning(f"答案无法映射到选项，已丢弃 -> {str(res)[:40]!r}")

            if answer:
                q[f'answerSource{q["id"]}'] = "cover"
                found_answers += 1
                logger.info(f"获取到答案：{q['title']} -> {answer}")
            else:
                q[f'answerSource{q["id"]}'] = "random"
                if getattr(self.tiku, "GUESS_WHEN_UNRESOLVED", True):
                    answer = random_answer(q["options"])
                    logger.warning(f"未匹配到答案 -> {q['title']}，本次随机填 {answer}")
                else:
                    logger.warning(f"未匹配到答案 -> {q['title']}，留空不猜")

            q["answerField"][f'answer{q["id"]}'] = answer
            submitted.append((qkey, answer, q[f'answerSource{q["id"]}']))
            logger.info(f'{q["title"]} 填写答案为 {answer}')
        cover_rate = (found_answers / total_questions * 100) if total_questions else 100.0
        logger.info(f"章节检测题库覆盖率： {cover_rate:.0f}%")
        # 提交模式  现在与题库绑定,留空直接提交, 1保存但不提交
        if self.tiku.get_submit_params() == "1":
            questions["pyFlag"] = "1"
        elif cover_rate >= self.tiku.COVER_RATE * 100 or self.rollback_times >= 1:
            questions["pyFlag"] = ""
        elif getattr(self.tiku, "SUBMIT_ON_LOW_COVER", True):
            questions["pyFlag"] = ""
            logger.warning(
                f"章节检测覆盖率 {cover_rate:.0f}% 低于阈值，按 submit_on_low_cover 强制提交（否则章节无法完成）")
        else:
            questions["pyFlag"] = "1"
            logger.warning(f"章节检测覆盖率低于{self.tiku.COVER_RATE * 100:.0f}%，只保存不提交（章节可能无法完成）")
        # 组建提交表单
        if questions["pyFlag"] == "1":
            for q in questions["questions"]:
                questions.update(
                    {
                        f'answer{q["id"]}':
                            q["answerField"][f'answer{q["id"]}'] if q[f'answerSource{q["id"]}'] == "cover" else '',
                        f'answertype{q["id"]}': q["answerField"][f'answertype{q["id"]}'],
                    }
                )
        else:
            for q in questions["questions"]:
                questions.update(
                    {
                        f'answer{q["id"]}': q["answerField"][f'answer{q["id"]}'],
                        f'answertype{q["id"]}': q["answerField"][f'answertype{q["id"]}'],
                    }
                )

        del questions["questions"]

        # 有的页面（重做/批阅页）不输出隐藏域, 提交前按当前课程信息补齐必需字段
        for _key, _val in (
            ("courseId", _course["courseId"]),
            ("classId", _course["clazzId"]),
            ("knowledgeid", str(_job_info.get("knowledgeid", ""))),
            ("cpi", _job_info.get("cpi", "")),
            ("enc", _job.get("enc", "")),
            ("mooc2", "1"),
            ("api", "1"),
            ("ut", "s"),
            ("type", ""),
        ):
            if not questions.get(_key):
                questions[_key] = _val

        res = _session.post(
            "https://mooc1.chaoxing.com/mooc-ans/work/addStudentWorkNew",
            data=questions,
            headers={
                "Host": "mooc1.chaoxing.com",
                "sec-ch-ua-platform": '"Windows"',
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36 Edg/129.0.0.0",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "sec-ch-ua": '"Microsoft Edge";v="129", "Not=A?Brand";v="8", "Chromium";v="129"',
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "sec-ch-ua-mobile": "?0",
                "Origin": "https://mooc1.chaoxing.com",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
                # "Referer": "https://mooc1.chaoxing.com/mooc-ans/work/doHomeWorkNew?courseId=246831735&workAnswerId=52680423&workId=37778125&api=1&knowledgeid=913820156&classId=107515845&oldWorkId=07647c38d8de4c648a9277c5bed7075a&jobid=work-07647c38d8de4c648a9277c5bed7075a&type=&isphone=false&submit=false&enc=1d826aab06d44a1198fc983ed3d243b1&cpi=338350298&mooc2=1&skipHeader=true&originJobId=work-07647c38d8de4c648a9277c5bed7075a",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6,ja;q=0.5",
            },
        )
        if res.status_code == 200:
            res_json = res.json()
            if res_json["status"]:
                logger.info(f'{"提交" if questions["pyFlag"] == "" else "保存"}答题成功 -> {res_json["msg"]}')
            else:
                _msg = str(res_json.get("msg") or "")
                # 作业/测验已过期、已截止、已结束属于平台侧状态，重试也不会成功，记为跳过
                if any(_k in _msg for _k in ("已过期", "已截止", "已结束", "已关闭", "已作废", "未开放", "不在开放", "无效的参数", "code-2")):
                    logger.warning(f"作业/测验已失效，跳过: {_msg}")
                    if bank is not None and submitted:
                        bank.record_submissions(batch, submitted)
                    return StudyResult.SKIP
                logger.error(f'{"提交" if questions["pyFlag"] == "" else "保存"}答题失败 -> {_msg}')
                if bank is not None and submitted:
                    bank.record_submissions(batch, submitted)
                return StudyResult.ERROR
        else:
            logger.error(f'{"提交" if questions["pyFlag"] == "" else "保存"}答题失败 -> {res.text}')
            if bank is not None and submitted:
                bank.record_submissions(batch, submitted)
            return StudyResult.ERROR

        # 提交后回读作业页，抓标准答案纠错题库（迭代学习）
        if bank is not None and submitted:
            bank.record_submissions(batch, submitted)
            if questions.get("pyFlag") == "" and getattr(self.tiku, "BANK_LEARN_AFTER_SUBMIT", True):
                try:
                    time.sleep(2)
                    # 提交后作业页会 302 到「已批阅」页，那里没有题目卡片，
                    # 不能走带校验的 fetch_response，用同样的参数裸取一次
                    _review_resp = _session.get(_url, params=_work_params)
                    learned = bank.learn_from_html(_review_resp.text)
                    fixed = bank.settle(batch, learned)
                    if learned:
                        logger.info(f"题库学习：识别 {len(learned)} 题标准答案，纠错 {fixed} 题")
                except Exception as e:
                    logger.warning(f"题库学习失败，跳过: {e}")
                    bank.settle(batch, {})

        # 低分重做：平台允许重做时会重新出题，提交后若章节仍未记为完成就再答一轮（最多 2 轮）
        # 每一轮都会从「已批阅」页学到上一轮错题的标准答案，所以正确率逐轮提高
        _depth = getattr(self, "_redo_depth", 0)
        if _depth < 2:
            try:
                time.sleep(2)
                _pts = self.get_course_point(_course["courseId"], _course["clazzId"], _course["cpi"])
                _pt = next(
                    (
                        x
                        for x in _pts.get("points", [])
                        if str(x.get("id")) == str(_job_info.get("knowledgeid"))
                    ),
                    None,
                )
            except Exception as _e:  # noqa: BLE001
                logger.debug(f"重做前复核章节状态失败，忽略: {_e}")
                _pt = None
            if _pt is not None and not _pt.get("has_finished"):
                logger.warning(
                    f"提交后章节仍未记为完成（多为成绩未达及格线），自动重做第 {_depth + 1} 轮: {_job.get('name', _job.get('jobid', ''))}"
                )
                self._redo_depth = _depth + 1
                try:
                    return self.study_work(_course, _job, _job_info)
                finally:
                    self._redo_depth = _depth
        return StudyResult.SUCCESS

    def study_bbs(self, _course, _job, _job_info) -> StudyResult:
        """讨论任务：进入话题页并回复一条内容"""
        _session = SessionManager.get_session()
        _title = _job.get("name", "")
        _mid = _job.get("mid", "")
        _jobid = str(_job.get("jobid") or "")
        _knowledgeid = _job.get("knowledgeid") or _job_info.get("knowledgeid") or ""

        try:
            _resp = _session.get(
                url="https://mooc1.chaoxing.com/mooc-ans/bbscircle/chapter",
                params={
                    "mtopicid": _mid,
                    "jobid": _jobid,
                    "isPortal": "false",
                    "knowledgeid": _knowledgeid,
                    "ut": "s",
                    "clazzId": _course["clazzId"],
                    "courseid": _course["courseId"],
                    "isJob": "true" if _jobid else "false",
                },
                headers={"Referer": "https://mooc1.chaoxing.com/"},
            )
            _match = re.search(r'id="topicMainDiv"[^>]*data="([^"]+)"', _resp.text)
            if not _match:
                logger.error(f"讨论话题入口获取失败: {_title}")
                return StudyResult.ERROR
            _topic_url = html_lib.unescape(_match.group(1))

            _topic_page = _session.get(_topic_url, headers={"Referer": "https://mooc1.chaoxing.com/"})
            _html = _topic_page.text
        except RequestException as e:
            logger.error(f"讨论任务请求失败: {e}")
            return StudyResult.ERROR

        _uuid = self._pick(r'"uuid"\s*:\s*"([0-9a-zA-Z]{32})"', _html)
        _bbsid = self._pick(r'"bbsid"\s*:\s*"([0-9a-zA-Z]{32})"', _html)
        _token = self._pick(r"urlToken\s*[:=]\s*['\"]([0-9a-zA-Z]+)['\"]", _html)
        if not (_uuid and _bbsid and _token):
            logger.error(f"讨论话题参数缺失: {_title}")
            return StudyResult.ERROR

        _ids = self._identity_ids(_html)
        if re.search(r'"lock_reply"\s*:\s*"?1"?(?!\d)', _html):
            if _ids and self._has_replied(_session, _bbsid, _uuid, _ids):
                logger.info(f"讨论已回复过（话题已锁定）: {_title}")
                return StudyResult.SUCCESS
            logger.warning(f"讨论已锁定且未查到本人回复，平台不允许再回复: {_title}")
            return StudyResult.SKIP

        if _ids and self._has_replied(_session, _bbsid, _uuid, _ids):
            logger.info(f"讨论已回复过，跳过: {_title}")
            return StudyResult.SUCCESS

        _min_word = int(_job.get("property", {}).get("replywordnum") or 0)
        _content = (self.tiku.answer_discussion(_title, _course.get("title", "")) or "").strip()
        if not _content:
            _content = (
                f"关于“{_title}”，我的体会是：把这节课的核心思路用到自己的学习里，"
                f"先明确目标再拆解步骤，遇到难点及时回看讲义并动手练习，"
                f"最后用自己的话总结一遍，效果会扎实很多。"
            )
            logger.warning(f"讨论回复改用通用文案（大模型未返回）: {_title}")
        if _min_word and len(_content) < _min_word:
            _content = _content + "，另外也需要注意把知识串起来，多实践、多反思，才能真正内化。" * 2
            _content = _content[: max(_min_word, len(_content))]

        try:
            # uuid 是服务端的去重键：必须每次全新随机，否则同话题只返回旧楼层
            _json = {}
            for _attempt in range(2):
                _reply_uuid = uuid.uuid4().hex
                _ret = _session.post(
                    url=f"https://groupweb.chaoxing.com/pc/invitation/{_uuid}/addReplys",
                    data={
                        "courseId": _course["courseId"],
                        "classId": _course["clazzId"],
                        "replyId": "",
                        "uuid": _reply_uuid,
                        "topic_content": _content,
                        "files_url": "",
                        "files_attr": "",
                        "anonymous": "0",
                        "urlToken": _token,
                        "bbsid": _bbsid,
                    },
                    headers={"Referer": _topic_url, "X-Requested-With": "XMLHttpRequest"},
                )
                _json = _ret.json()
                _msg = str(_json.get("msg") or "")
                _reply = ((_json.get("datas") or {}).get("reply") or {})
                _author = _reply.get("createrPuid") or _reply.get("puid") or _reply.get("uid")
                if _json.get("status") and (not _author or str(_author) in {str(_x) for _x in _ids}):
                    if self._wait_replied(_session, _bbsid, _uuid, _ids):
                        logger.info(f"讨论回复成功: {_title}")
                        return StudyResult.SUCCESS
                    if "最多回复" in _msg or "已经回复" in _msg:
                        logger.warning(f"讨论已达回复上限且未查到本人楼层，无法完成: {_title}")
                        return StudyResult.ERROR
                    logger.warning(f"讨论回复返回成功但未查到本人楼层，换 uuid 重试: {_title}")
                    continue
                if "最多回复" in _msg or "已经回复" in _msg:
                    break
        except (RequestException, ValueError) as e:
            logger.error(f"讨论回复失败: {e}")
            return StudyResult.ERROR

        _msg = str(_json.get("msg") or "")
        if self._wait_replied(_session, _bbsid, _uuid, _ids):
            logger.info(f"讨论回复成功（回读确认）: {_title}")
            return StudyResult.SUCCESS
        if "最多回复" in _msg or "已经回复" in _msg:
            logger.warning(f"讨论已达回复上限且未查到本人楼层，无法完成: {_title}")
            return StudyResult.ERROR
        logger.error(f"讨论回复失败: {_msg}")
        return StudyResult.ERROR

    @staticmethod
    def _passed_of(_resp) -> bool:
        """安全读取视频进度上报的 isPassed, 避免 KeyError 把进程带崩"""
        try:
            _body = _resp.json()
        except ValueError:
            logger.warning("视频进度上报返回非 JSON, 按未通过处理: {}", (getattr(_resp, "text", "") or "")[:120])
            return False
        if not isinstance(_body, dict):
            return False
        if "isPassed" not in _body:
            logger.warning("视频进度上报响应缺少 isPassed 字段: {}", str(_body.get("msg", ""))[:80])
            return False
        return bool(_body.get("isPassed"))

    @staticmethod
    def _ensure_ok(_resp, _what: str):
        """校验响应真的是业务页面，而不是登录页/错误页"""
        _code = getattr(_resp, "status_code", 0)
        _text = (getattr(_resp, "text", "") or "")[:20000]
        if _code != 200:
            raise LoginError(f"{_what}请求失败, 状态码 {_code}")
        if "passport2.chaoxing.com" in _text and "login" in _text.lower():
            raise LoginError(f"{_what}返回登录页, 登录态可能已失效")
        if "请先登录" in _text or "用户登录" in _text:
            raise LoginError(f"{_what}提示需要登录, 登录态可能已失效")

    @staticmethod
    def _pick(pattern: str, text: str) -> str:
        _match = re.search(pattern, text)
        return _match.group(1) if _match else ""

    @staticmethod
    def _has_question_body(text: str) -> bool:
        """页面里是否真的有题目卡片"""
        return bool(text) and ("singleQuesId" in text or 'class="TiMu' in text)

    def _has_replied(self, _session, _bbsid: str, _uuid: str, _identity) -> bool:
        """翻回复列表, 看有没有本人的楼层"""
        _raw = _identity if isinstance(_identity, (list, tuple, set)) else [_identity]
        _ids = {str(_x) for _x in _raw if _x}
        if not _ids:
            return False
        _last = 0
        for _ in range(8):
            try:
                _resp = _session.get(
                    url="https://groupweb.chaoxing.com/pc/invitation/getReplyList",
                    params={"bbsid": _bbsid, "uuid": _uuid, "order": 1, "lastValue": _last},
                    headers={"Referer": "https://groupweb.chaoxing.com/"},
                )
                _data = _resp.json()
            except (RequestException, ValueError):
                return False
            _list = _data.get("datas") or []
            for _item in _list:
                for _key in ("puid", "uid", "createrPuid", "createrUid"):
                    if _item.get(_key) is not None and str(_item.get(_key)) in _ids:
                        return True
            if not _list:
                return False
            _poff = _data.get("poff")
            _next = _poff.get("lastValue") if isinstance(_poff, dict) else 0
            if not _next:
                _next = _last + len(_list)
            if _next <= _last:
                return False
            _last = _next
        return False

    def _wait_replied(self, _session, _bbsid: str, _uuid: str, _identity, attempts: int = 3,
                      delay: float = 2.5) -> bool:
        """回复列表有刷新延迟, 多等几次再判定, 避免刚发完就误判失败"""
        for _i in range(attempts):
            if self._has_replied(_session, _bbsid, _uuid, _identity):
                return True
            if _i + 1 < attempts:
                time.sleep(delay)
        return False

    @staticmethod
    def _identity_ids(_html: str) -> list:
        """从话题页 window.obj 里取本人标识(puid/uid), 页面里其他用户的 puid 不能算"""
        _html = _html or ""
        _m = re.search(r"window\.obj\s*=\s*\{", _html)
        if not _m:
            return []
        _seg = _html[_m.end(): _m.end() + 4000]
        _ids = []
        for _key in ("puid", "uid"):
            _mm = re.search(rf'"{_key}"\s*:\s*"?(\d+)', _seg)
            if _mm and _mm.group(1) not in _ids:
                _ids.append(_mm.group(1))
        return _ids

    def study_read(self, _course, _job, _job_info) -> StudyResult:
        """
        阅读任务学习, 仅完成任务点, 并不增长时长
        """
        _session = SessionManager.get_session()
        _resp = _session.get(
            url="https://mooc1.chaoxing.com/ananas/job/readv2",
            params={
                "jobid": _job["jobid"],
                "knowledgeid": _job_info["knowledgeid"],
                "jtoken": _job["jtoken"],
                "courseid": _course["courseId"],
                "clazzid": _course["clazzId"],
            },
        )
        if _resp.status_code != 200:
            logger.error(f"阅读任务学习失败 -> [{_resp.status_code}]{_resp.text}")
            return StudyResult.ERROR
        else:
            try:
                _resp_json = _resp.json()
            except Exception:
                _resp_json = {}
            _msg = str(_resp_json.get("msg", ""))
            logger.info(f"阅读任务学习 -> {_msg}")
            if _resp_json.get("status") is False or "失败" in _msg or "无效" in _msg:
                return StudyResult.SKIP
            return StudyResult.SUCCESS

    def study_emptypage(self, _course, point):
        _session = SessionManager.get_session()
        # &cpi=0&verificationcode=&mooc2=1&microTopicId=0&editorPreview=0
        _resp = _session.get(
            url="https://mooc1.chaoxing.com/mooc-ans/mycourse/studentstudyAjax",
            params={
                "courseId": _course["courseId"],
                "clazzid": _course["clazzId"],
                "chapterId": point["id"],
                "cpi": _course["cpi"],
                "verificationcode": "",
                "mooc2": 1,
                "microTopicId": 0,
                "editorPreview": 0,
            },
        )
        if _resp.status_code != 200:
            logger.error(f"空页面任务失败 -> [{_resp.status_code}]{point['title']}")
            return StudyResult.ERROR
        else:
            logger.info(f"空页面任务完成 -> {point['title']}")
            return StudyResult.SUCCESS
