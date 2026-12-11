# -*- coding: utf-8 -*-
"""
超星学习通数据解析模块

该模块负责解析超星学习通平台的课程、章节、任务点等各种数据，
并转换为程序内部使用的结构化数据格式。
"""
import html as html_lib
import json
import re
from typing import List, Dict, Tuple, Any, Optional

from bs4 import BeautifulSoup, NavigableString

from api.font_decoder import FontDecoder
from api.logger import logger


def decode_course_list(html_text: str) -> List[Dict[str, str]]:
    """
    解析课程列表页面，提取课程信息
    
    Args:
        html_text: 课程列表页面的HTML内容
        
    Returns:
        课程信息列表，每个课程包含id、title、teacher等信息
    """
    logger.trace("开始解码课程列表...")
    soup = BeautifulSoup(html_text, "lxml")
    raw_courses = soup.select("div.course")
    course_list = []
    
    for course in raw_courses:
        # 已结束/未开放的课程不丢弃, 打上标记交给上层决定是否跳过
        _tip = course.select_one("a.not-open-tip") or course.select_one("div.not-open-tip")
        _tip_text = _tip.get_text(" ", strip=True) if _tip else ""
        _is_ended = ("已结束" in _tip_text) or ("已关闭" in _tip_text)

        course_detail = {
            "id": course.attrs["id"],
            "info": course.attrs["info"],
            "roleid": course.attrs["roleid"],
            "clazzId": course.select_one("input.clazzId").attrs["value"],
            "courseId": course.select_one("input.courseId").attrs["value"],
            "cpi": re.findall(r"cpi=(.*?)&", course.select_one("a").attrs["href"])[0],
            "title": course.select_one("span.course-name").attrs["title"],
            "desc": course.select_one("p.margint10").attrs["title"] if course.select_one("p.margint10") else "",
            "teacher": course.select_one("p.color3").attrs["title"] if course.select_one("p.color3") else "",
            "isEnded": _is_ended,
            "tipText": _tip_text,
        }
        course_list.append(course_detail)
    
    return course_list


def decode_course_folder(html_text: str) -> List[Dict[str, str]]:
    """
    解析二级课程列表页面，提取文件夹信息
    
    Args:
        html_text: 二级课程列表页面的HTML内容
        
    Returns:
        课程文件夹信息列表
    """
    logger.trace("开始解码二级课程列表...")
    soup = BeautifulSoup(html_text, "lxml")
    raw_courses = soup.select("ul.file-list>li")
    course_folder_list = []
    
    for course in raw_courses:
        if not course.attrs.get("fileid"):
            continue
            
        course_folder_detail = {
            "id": course.attrs["fileid"],
            "rename": course.select_one("input.rename-input").attrs["value"]
        }
        course_folder_list.append(course_folder_detail)
    
    return course_folder_list


def decode_course_point(html_text: str) -> Dict[str, Any]:
    """
    解析章节列表页面，提取章节点信息
    
    Args:
        html_text: 章节列表页面的HTML内容
        
    Returns:
        章节信息字典，包含是否锁定状态和章节点列表
    """
    logger.trace("开始解码章节列表...")
    soup = BeautifulSoup(html_text, "lxml")
    course_point = {
        "hasLocked": False,  # 用于判断该课程任务是否是需要解锁
        "points": [],
    }

    for chapter_unit in soup.find_all("div", class_="chapter_unit"):
        points = _extract_points_from_chapter(chapter_unit)
        # 检查是否有锁定内容
        for point in points:
            if point.get("need_unlock", False):
                course_point["hasLocked"] = True
                
        course_point["points"].extend(points)
    
    return course_point


def _extract_points_from_chapter(chapter_unit) -> List[Dict[str, Any]]:
    """
    从章节单元中提取章节点信息
    
    Args:
        chapter_unit: BeautifulSoup对象，表示一个章节单元
        
    Returns:
        章节点信息列表
    """
    point_list = []
    raw_points = chapter_unit.find_all("li")
    
    for raw_point in raw_points:
        point = raw_point.div
        if "id" not in point.attrs:
            continue
            
        point_id = re.findall(r"^cur(\d{1,20})$", point.attrs["id"])[0]
        point_title = point.select_one("a.clicktitle").text.replace("\n", "").strip()
        
        # 提取任务数量
        job_count = 1  # 默认为1
        need_unlock = False
        if point.select_one("input.knowledgeJobCount"):
            job_count = point.select_one("input.knowledgeJobCount").attrs["value"]
        elif point.select_one("span.bntHoverTips") and "解锁" in point.select_one("span.bntHoverTips").text:
            need_unlock = True
            
        # 判断是否已完成
        is_finished = False
        if point.select_one("span.bntHoverTips") and "已完成" in point.select_one("span.bntHoverTips").text:
            is_finished = True
            
        point_detail = {
            "id": point_id,
            "title": point_title,
            "jobCount": job_count,
            "has_finished": is_finished,
            "need_unlock": need_unlock
        }
        point_list.append(point_detail)
        
    return point_list


def decode_course_card(html_text: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    解析任务点列表页面，提取任务点信息
    
    Args:
        html_text: 任务点列表页面的HTML内容
        
    Returns:
        任务点列表和任务信息的元组
    """
    logger.trace("开始解码任务点列表...")
    
    # 检查章节是否未开放
    if "章节未开放" in html_text:
        return [], {"notOpen": True}

    # 提取mArg参数
    temp = re.findall(r"mArg=\{(.*?)\};", html_text.replace(" ", ""))
    if not temp:
        # 部分章节的 cards 页面 mArg 为空（模板未注入 attachments），把页面里的
        # 图片当作视觉证据带回去，避免整章被判「任务点解析为 0」
        _imgs = _collect_inline_images(html_text)
        return [], {
            "needVisual": True,
            "images": _imgs,
            "reason": "mArg 缺失(页面模板未注入 attachments)",
        }

    # 解析JSON数据
    cards_data = json.loads("{" + temp[0] + "}")

    if not cards_data:
        return [], {}

    # 提取任务信息
    job_info = _extract_job_info(cards_data)

    # 处理所有附件任务
    cards = cards_data.get("attachments", [])
    job_list, passed_jobs, _card_images = _process_attachment_cards(cards)
    if passed_jobs:
        job_info["passed_jobs"] = passed_jobs
    if _card_images:
        job_info["images"] = list(dict.fromkeys((job_info.get("images") or []) + _card_images))

    # 平台真正登记为任务点(job/isJob 为真)的附件数量；
    # 为 0 说明这一章只是「纯资源」，完成靠打开学习页(studentstudyAjax)，不靠任何任务点上报
    _real_jobs = sum(
        1 for _c in cards
        if _c.get("job") or (_c.get("property") or {}).get("isJob")
    )
    job_info["realJobCount"] = _real_jobs

    # 讨论模块有两种形态: attachments 里的 insertbbs, 或页面里的 iframe
    _seen = {j.get("jobid") for j in job_list if j.get("jobid")}
    for _job in _process_bbs_cards(html_text):
        if _job.get("jobid") not in _seen:
            _seen.add(_job.get("jobid"))
            job_list.append(_job)

    # 页面有 mArg 但没有任何附件: 平台侧还没挂任务内容, 不是解析失败
    if not job_list and not passed_jobs and not cards:
        job_info["emptyCard"] = True

    # 有附件但都不是真正的任务点(全是纯资源): 走「打开学习页」的完成方式
    if cards and _real_jobs == 0 and not passed_jobs:
        job_info["resourceOnly"] = True

    return job_list, job_info


# 超星 attachments 的 type 字段经常缺失, 只能用 property.module 兜底
_MODULE_TYPE_MAP = {
    "work": "workid",
    "workid": "workid",
    "insertbbs": "bbs",
    "bbs": "bbs",
    "insertvideo": "video",
    "video": "video",
    "insertdoc": "document",
    "document": "document",
    "inserttest": "test",
    "insertimage": "image",
    "insertvote": "vote",
    "vote": "vote",
    "image": "image",
    "insertbook": "",  # 课件/图书资源, 无完成任务接口, 交给学习页登记
}

# 图标/占位图过滤
_IMG_SKIP = ("nullImg", "/icon", "icon_", "logo", "default", "avatar", "loading", "/skin/")


def _normalize_img_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return "https://mooc1.chaoxing.com" + url
    if url.startswith("http"):
        return url
    return ""


def _collect_card_images(card: Dict[str, Any]) -> List[str]:
    """从 property 里多路取图，去重并过滤图标"""
    _prop = card.get("property") or {}
    _cands = []
    for _key in ("imageUrl", "image", "url", "att_image", "attImage", "picUrl"):
        if isinstance(_prop.get(_key), str):
            _cands.append(_prop[_key])
    _oid = _prop.get("objectid") or card.get("objectId")
    if _oid:
        _cands.append(f"https://p.ananas.chaoxing.com/star3/origin/{_oid}.png")
    _out, _seen = [], set()
    for _u in map(_normalize_img_url, _cands):
        if _u and _u not in _seen and not any(_s in _u for _s in _IMG_SKIP):
            _seen.add(_u)
            _out.append(_u)
    return _out


def _collect_inline_images(html_text: str, limit: int = 5) -> List[str]:
    """cards 页面里 <img> 的兜底采集（mArg 缺失时提供视觉证据）"""
    _out, _seen = [], set()
    for _m in re.finditer(r'<img[^>]+(?:data-src|src)="([^"]+)"', html_text):
        _u = _normalize_img_url(_m.group(1))
        if _u and _u not in _seen and not any(_s in _u for _s in _IMG_SKIP):
            _seen.add(_u)
            _out.append(_u)
    return _out[:limit]


def _process_test_task(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """章节内测试（inserttest）：结构未完全确认，先完整带出证据字段"""
    _prop = card.get("property") or {}
    return {
        "type": "test",
        "jobid": str(card.get("jobid") or _prop.get("jobid") or ""),
        "name": _prop.get("title") or _prop.get("name", "章节内测试"),
        "mid": card.get("mid", ""),
        "enc": card.get("enc", ""),
        "otherinfo": card.get("otherInfo", ""),
        "property": _prop,
        "images": _collect_card_images(card),
    }


def _process_image_task(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """插图（insertimage）：多数不是任务点，只有 job/isJob 为真才参与完成判定"""
    _prop = card.get("property") or {}
    _is_job = bool(card.get("job") or _prop.get("isJob") or _prop.get("_jobid"))
    _imgs = _collect_card_images(card)
    if not _is_job:
        # 课件里的普通插图不是任务点, 不参与完成判定(平台侧也没有完成接口)
        logger.debug(f"非任务点插图，忽略: {_prop.get('title') or _prop.get('name') or ''}")
        return None
    return {
        "type": "image",
        "jobid": str(card.get("jobid") or _prop.get("jobid") or ""),
        "name": _prop.get("title") or _prop.get("name", "插图"),
        "images": _imgs,
        "is_job": _is_job,
        "otherinfo": card.get("otherInfo", ""),
        "property": _prop,
    }


def _process_unknown_task(card: Dict[str, Any]) -> Dict[str, Any]:
    """未知模块: 产出 unknown 任务, 由上层视觉判断并计入跳过"""
    _prop = card.get("property") or {}
    return {
        "type": "unknown",
        "jobid": str(card.get("jobid") or _prop.get("jobid") or _prop.get("_jobid") or ""),
        "name": _prop.get("title") or _prop.get("name", "未识别任务"),
        "module": _prop.get("module", ""),
        "mid": card.get("mid") or _prop.get("mid", ""),
        "enc": card.get("enc", ""),
        "otherinfo": card.get("otherInfo", ""),
        "property": _prop,
        "images": _collect_card_images(card),
    }


def _card_type(card: Dict[str, Any]) -> str:
    """取任务类型, type 缺失时用 property.module 映射"""
    _type = str(card.get("type") or "").lower()
    if _type:
        return _type
    _module = str((card.get("property") or {}).get("module") or "").lower()
    if not _module:
        return ""
    _mapped = _MODULE_TYPE_MAP.get(_module)
    if _mapped is None:
        logger.warning(f"未知模块类型，交由视觉兜底: {_module}")
        return "unknown"
    return _mapped


def _process_bbs_attachment(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """attachments 形式出现的讨论任务点"""
    _prop = card.get("property") or {}
    _jobid = str(card.get("jobid") or _prop.get("jobid") or "")
    if not _jobid:
        return None
    if not (card.get("job") or _prop.get("isJob")):
        logger.debug(f"讨论非任务点，跳过: {_prop.get('title', '')}")
        return None
    return {
        "type": "bbs",
        "jobid": _jobid,
        "name": _prop.get("title", "讨论"),
        "mid": card.get("mid") or _prop.get("mid", ""),
        "property": _prop,
        "otherinfo": card.get("otherInfo", ""),
    }


def _process_bbs_cards(html_text: str) -> List[Dict[str, Any]]:
    """解析讨论(insertbbs)模块，只有带 jobid 的才是任务点"""
    job_list = []
    for match in re.finditer(r'<iframe[^>]*module="insertbbs"[^>]*>', html_text):
        data_attr = re.search(r'data=(?:"([^"]*)"|\'([^\']*)\')', match.group(0))
        if not data_attr:
            continue
        try:
            data = json.loads(html_lib.unescape(data_attr.group(1) or data_attr.group(2) or ""))
        except json.JSONDecodeError:
            logger.warning("讨论模块参数解析失败，已跳过")
            continue

        jobid = data.get("jobid") or data.get("_jobid") or ""
        if not jobid:
            logger.debug(f"讨论非任务点，跳过: {data.get('title', '')}")
            continue

        job_list.append({
            "type": "bbs",
            "jobid": str(jobid),
            "name": data.get("title", "讨论"),
            "mid": data.get("mid", ""),
            "property": data,
            "otherinfo": "",
        })
    return job_list


def _extract_job_info(cards_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    从卡片数据中提取任务基本信息
    
    Args:
        cards_data: 卡片数据字典
        
    Returns:
        任务基本信息字典
    """
    defaults = cards_data.get("defaults", {})
    if not defaults:
        return {}
        
    return {
        "ktoken": defaults.get("ktoken", ""),
        "mtEnc": defaults.get("mtEnc", ""),
        "reportTimeInterval": defaults.get("reportTimeInterval", 60),
        "defenc": defaults.get("defenc", ""),
        "cardid": defaults.get("cardid", ""),
        "cpi": defaults.get("cpi", ""),
        "qnenc": defaults.get("qnenc", ""),
        "knowledgeid": defaults.get("knowledgeid", "")
    }


def _process_attachment_cards(
        cards: List[Dict[str, Any]]
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """
    处理所有附件任务卡片，强化直播任务识别逻辑

    Args:
        cards: 附件任务卡片列表

    Returns:
        (待完成任务列表, 已通过任务列表, 插图列表)
    """
    job_list = []
    passed_jobs = []
    images: List[str] = []

    for index, card in enumerate(cards):
        # 已通过的任务不进待办列表，但保留下来：部分章节任务点全通过后平台仍未记为完成，
        # 需要再补报一次才能解锁后续章节
        if card.get("isPassed", False):
            _passed = _process_passed_card(card)
            if _passed:
                passed_jobs.append(_passed)
            continue

        # 阅读任务没有 job 字段, 先单独识别
        read_job = _process_read_task(card)
        if read_job:
            job_list.append(read_job)
            continue

        # 一开始就把超星api的屎山处理掉，不要用一个屎山行为掩盖另一个屎山 (指根据otherInfo中是否有courseId决定url拼接方式😂)
        # 清理otherInfo字段中的无效参数，这里优化了一下(保留了作者原来的注释TAT）
        if "otherInfo" in card:
            logger.trace("Fixing other info...")
            card["otherInfo"] = card["otherInfo"].split("&")[0]
            logger.trace(f"New info: {card['otherInfo']}")

        # 多维度判断是否为直播任务
        card_type = _card_type(card)
        property_data = card.get("property", {})
        prop_type = property_data.get("type", "").lower()
        resource_type = property_data.get("resourceType", "").lower()
        
        # 直播任务特征：包含liveId、streamName等字段，
        # 或类型标识包含live（因为live和video有点类似，怕超星又搞出什么幺蛾子就加了一些关键字识别）
        is_live = (
            "live" in card_type 
            or "live" in prop_type
            or "live" in resource_type
            or "livestream" in card_type
            or property_data.get("liveId") is not None
            or property_data.get("streamName") is not None
            or property_data.get("vdoid") is not None
        )

        # 作业/测试卡没有 job 标记时大部分是没有访问权限的（实测 /mooc-ans/api/work 返回 403），
        # 但也可能是「成绩未达到及格线、需要重做」的测验：平台不再给 jobid，却仍然是任务点。
        # 所以这里不再直接丢弃，而是生成 soft 任务：study_work 先探测，403 就跳过，能拿到题库就重做。
        _job_marked = bool(card.get("job") or property_data.get("isJob"))

        # 根据任务类型处理
        if is_live:
            live_job = _process_live_task(card)
            if live_job:
                job_list.append(live_job)
        elif card_type == "video":
            video_job = _process_video_task(card)
            if video_job:
                job_list.append(video_job)
        elif card_type == "document":
            doc_job = _process_document_task(card)
            if doc_job:
                job_list.append(doc_job)
        elif card_type == "workid":
            work_job = _process_work_task(card)
            if work_job:
                job_list.append(work_job)
        elif card_type == "bbs":
            bbs_job = _process_bbs_attachment(card)
            if bbs_job:
                job_list.append(bbs_job)
        elif card_type == "test":
            _test_job = _process_test_task(card)
            if _test_job:
                job_list.append(_test_job)
            else:
                logger.warning(f"章节内测试解析失败: {property_data.get('title', '')}")
        elif card_type == "image":
            # 插图不是任务点: 平台侧没有完成接口, jobCount 也不把它算进去。
            # 只把图片收进 job_info 供视觉判断, 不生成任务(否则会误报「数量不一致」并多做无用动作)
            images.extend(_collect_card_images(card))
            logger.debug(f"插图(非任务点)，仅作为视觉素材: {property_data.get('title', '')}")
        elif card_type == "vote":
            _vote_job = _process_unknown_task(card)
            _vote_job["type"] = "vote"
            job_list.append(_vote_job)
            logger.debug(f"识别到投票/问卷任务: {_vote_job.get('name', '')}")
        elif card_type == "unknown":
            _unknown_job = _process_unknown_task(card)
            job_list.append(_unknown_job)
            logger.warning(
                f"未识别任务类型，交由视觉兜底: {_unknown_job.get('module') or _unknown_job.get('name')}"
            )
        elif not card_type:
            logger.debug(f"模块无任务标记，跳过: {property_data.get('module', '') or property_data.get('title', '')}")
        else:
            _unknown_job = _process_unknown_task(card)
            _unknown_job["type"] = card_type
            job_list.append(_unknown_job)
            logger.warning(f"未知任务类型，交由视觉兜底: {card_type}")

    # 没有 jobid 的 video/document/workid/live 无法上报, 计入任务只会让整章永远失败
    job_list = [
        _j for _j in job_list
        if _j.get("jobid") or _j.get("type") in ("bbs", "test", "unknown", "image", "vote")
    ]

    return job_list, passed_jobs, images


def _process_passed_card(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """已通过的任务点: 只保留可补报的字段, 供章节未完成时重新上报"""
    try:
        _card = dict(card)
        if _card.get("otherInfo"):
            _card["otherInfo"] = str(_card["otherInfo"]).split("&")[0]
        _type = _card_type(_card)
        if _type == "video":
            return _process_video_task(_card)
        if _type == "document":
            return _process_document_task(_card)
        if _type == "bbs":
            return _process_bbs_attachment(_card)
        if _type == "workid":
            return _process_work_task(_card)
        return None
    except Exception as _e:  # noqa: BLE001
        logger.debug(f"已通过任务解析失败: {_e}")
        return None


def _process_live_task(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """处理直播类型任务，提取所有必要参数"""
    try:
        property_data = card.get("property", {})
        return {
            "type": "live",
            "jobid": card.get("jobid", str(card.get("id", ""))),  # 兼容不同格式的任务ID
            "name": property_data.get("title", property_data.get("name", "未知直播")),
            "otherinfo": card.get("otherInfo", ""),
            "property": property_data,  # 保留完整属性用于后续处理
            "mid": card.get("mid", ""),
            "objectid": card.get("objectId", ""),
            "aid": card.get("aid", ""),
            # 补充直播特有标识
            "liveId": property_data.get("liveId"),
            "streamName": property_data.get("streamName")
        }
    except Exception as e:
        logger.error(f"解析直播任务失败: {str(e)}, 任务数据: {str(card)[:200]}")
        return None
def _process_read_task(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """处理阅读类型任务"""
    if not (card.get("type") == "read" and not card.get("property", {}).get("read", False)):
        return None
        
    return {
        "title": card.get("property", {}).get("title", ""),
        "type": "read",
        "id": card.get("property", {}).get("id", ""),
        "jobid": card.get("jobid", ""),
        "jtoken": card.get("jtoken", ""),
        "mid": card.get("mid", ""),
        "otherinfo": card.get("otherInfo", ""),
        "enc": card.get("enc", ""),
        "aid": card.get("aid", "")
    }


def _process_video_task(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """处理视频类型任务"""
    try:
        _prop = card.get("property") or {}
        # 部分视频卡没有顶层 jobid, 只放在 property.jobid / property._jobid 里
        _jobid = str(card.get("jobid") or _prop.get("jobid") or _prop.get("_jobid") or "")
        return {
            "type": "video",
            "jobid": _jobid,
            "name": _prop.get("name", ""),
            "otherinfo": card.get("otherInfo", ""),
            "mid": card["mid"],  # 必须字段，如果不存在会抛出异常
            "objectid": card.get("objectId", ""),
            "aid": card.get("aid", ""),
            "playTime": card.get("playTime", 0),
            "rt": _prop.get("rt", ""),
            "attDuration": card.get("attDuration", ""),
            "attDurationEnc": card.get("attDurationEnc", ""),
            "videoFaceCaptureEnc": card.get("videoFaceCaptureEnc", ""),
        }
    except KeyError:
        logger.warning("出现转码失败视频，已跳过...")
        return None


def _jobid_of(card: Dict[str, Any]) -> str:
    """jobid 有的在顶层，有的只在 property.jobid / property._jobid 里"""
    _prop = card.get("property") or {}
    return str(card.get("jobid") or _prop.get("jobid") or _prop.get("_jobid") or "")


def _process_document_task(card: Dict[str, Any]) -> Dict[str, Any]:
    """处理文档类型任务"""
    return {
        "type": "document",
        "jobid": _jobid_of(card),
        "otherinfo": card.get("otherInfo", ""),
        "jtoken": card.get("jtoken", ""),
        "mid": card.get("mid", ""),
        "enc": card.get("enc", ""),
        "aid": card.get("aid", ""),
        "objectid": card.get("property", {}).get("objectid", "")
    }


def _process_work_task(card: Dict[str, Any]) -> Dict[str, Any]:
    """处理作业类型任务

    soft=True 表示卡片没有 job 标记：可能是无权限的作业，也可能是「未达到及格线、需要重做」的测验。
    study_work 会先探测，遇到 403 直接跳过，能打开且需要重做时才作答。
    """
    _prop = card.get("property") or {}
    _soft = not bool(card.get("job") or _prop.get("isJob"))
    return {
        "type": "workid",
        "jobid": _jobid_of(card),
        "soft": _soft,
        "otherinfo": card.get("otherInfo", ""),
        "mid": card.get("mid", ""),
        "enc": card.get("enc", ""),
        "aid": card.get("aid", "")
    }


def decode_questions_info(html_content: str) -> Dict[str, Any]:
    """
    解析题目信息，提取表单数据和问题列表
    
    Args:
        html_content: 题目页面HTML内容
        
    Returns:
        包含表单数据和问题列表的字典
    """
    soup = BeautifulSoup(html_content, "lxml")
    form_data = _extract_form_data(soup)
    
    # 检查是否存在字体加密
    has_font_encryption = bool(soup.find("style", id="cxSecretStyle"))
    font_decoder = None
    
    if has_font_encryption:
        font_decoder = FontDecoder(html_content)
    else:
        logger.warning("未找到字体文件，可能是未加密的题目不进行解密")
    
    # 处理所有问题
    questions = []
    form_tag = soup.find("form")
    if form_tag is None:
        # 登录页 / 已结束 / 空壳页面都没有 form, 不能直接 find_all
        logger.warning("题目页缺少 form 表单（登录页、未开放或无题目页面），解析结果为空")
        form_data["questions"] = []
        form_data["answerwqbid"] = ""
        return form_data
    for div_tag in form_tag.find_all("div", class_="singleQuesId"):
        question = _process_question(div_tag, font_decoder)
        if question:
            questions.append(question)
    
    # 更新表单数据
    form_data["questions"] = questions
    form_data["answerwqbid"] = ",".join([q["id"] for q in questions]) + ","
    
    return form_data


def _extract_form_data(soup: BeautifulSoup) -> Dict[str, Any]:
    """从BeautifulSoup对象中提取表单数据"""
    form_data = {}
    form_tag = soup.find("form")
    
    if not form_tag:
        return form_data
    
    # 提取所有非答案字段的input
    for input_tag in form_tag.find_all("input"):
        if "name" not in input_tag.attrs or "answer" in input_tag.attrs["name"]:
            continue
        form_data[input_tag.attrs["name"]] = input_tag.attrs.get("value", "")
    
    return form_data


def _extract_images(div_tag) -> List[str]:
    """提取题目内的图片 URL（src / data-src），供视觉模型 OCR 使用"""
    images = []
    try:
        for img in div_tag.find_all("img"):
            url = img.get("src") or img.get("data-src") or ""
            url = str(url).strip()
            if not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith("/"):
                url = "https://mooc1.chaoxing.com" + url
            if url.startswith("http") and url not in images:
                images.append(url)
    except Exception as e:
        logger.debug(f"解析题目图片失败: {e}")
    return images


def _process_question(div_tag, font_decoder=None) -> Dict[str, Any]:
    """处理单个问题"""
    # 提取问题ID和题目类型
    question_id = div_tag.attrs.get("data", "")
    _timu = div_tag.find("div", class_="TiMu")
    q_type_code = _timu.attrs.get("data", "") if _timu is not None else ""
    q_type = _get_question_type(q_type_code)
    
    # 提取题目内容和选项
    title_div = div_tag.find("div", class_="Zy_TItle")
    options_list = div_tag.find("ul").find_all("li") if div_tag.find("ul") else []
    
    # 解析题目和选项
    q_title = _extract_title(title_div, font_decoder)
    q_options = []
    for li in options_list:
        q_options.append(_extract_choices(li, font_decoder))
    # 排序选项
    q_options.sort()
    q_options = '\n'.join(q_options)
    
    return {
        "id": question_id,
        "title": q_title,
        "options": q_options,
        "type": q_type,
        "images": _extract_images(div_tag),
        "answerField": {
            f"answer{question_id}": "",
            f"answertype{question_id}": q_type_code,
        },
    }


def _get_question_type(type_code: str) -> str:
    """根据题型代码返回题型名称"""
    type_map = {
        "0": "single",      # 单选题
        "1": "multiple",    # 多选题
        "2": "completion",  # 填空题
        "3": "judgement",   # 判断题
        "4": "shortanswer", # 简答题
    }
    
    if type_code in type_map:
        return type_map[type_code]
    
    logger.info(f"未知题型代码 -> {type_code}")
    return "unknown"


def _extract_title(element, font_decoder=None) -> str:
    """提取标题内容，支持解码加密字体"""
    if not element:
        return ""
        
    # 收集元素中的所有文本和图片
    content = []
    for item in element.descendants:
        if isinstance(item, NavigableString):
            content.append(item.string or "")
        elif item.name == "img":
            img_url = item.get("src", "")
            content.append(f'<img src="{img_url}">')
    
    raw_content = "".join(content)
    cleaned_content = raw_content.replace("\r", "").replace("\t", "").replace("\n", "")
    
    # 如果有字体解码器，进行解码
    if font_decoder:
        return font_decoder.decode(cleaned_content)
    
    return cleaned_content

def _extract_choices(element, font_decoder=None) -> str:
    """提取选项内容，支持解码加密字体"""
    if not element:
        return ""
        
    # 提取aria-label属性值作为选项，解决#474
    choice = element.get("aria-label") or element.get_text()
    if not choice:
        return ""

    cleaned_content = re.sub(r"[\r\t\n]", "", choice)

    if font_decoder:
        cleaned_content = font_decoder.decode(cleaned_content)

    cleaned_content = cleaned_content.strip()
    if cleaned_content.endswith("选择"):
        cleaned_content = cleaned_content[:-2].rstrip()

    return cleaned_content
