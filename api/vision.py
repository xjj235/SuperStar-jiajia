"""DeepSeek 视觉能力封装：只做归类 / 摘要 / 是否需要交互 / 图内文字，绝不用于标记完成。"""

import base64
import hashlib
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

import requests
from loguru import logger

from api.config import GlobalConst

_PROMPTS = {
    "task_point": (
        "你是学习通章节页面分析器。下面是一张章节任务点区域/题目区域的截图。"
        "请只输出一个 JSON 对象，不要输出 markdown 代码块、不要输出任何解释文字。JSON 结构：\n"
        '{"page_type":"video|document|read|work|bbs|live|test|image|unknown",'
        '"title":"页面标题或任务点名称，取不到填空字符串",'
        '"summary":"40 字以内的内容摘要",'
        '"need_action":"none|click|answer|reply",'
        '"action_hint":"如果需要作答/回复，给出要做什么；否则填空字符串",'
        '"confidence":0.0}\n'
        "page_type 只能取枚举里的值；need_action 为 answer 表示需要做题，reply 表示需要发讨论回复，"
        "click 表示需要点击展开/播放，none 表示只看即可。confidence 是你的把握，0~1。"
    ),
    "question": (
        "你是学习通题目配图识别器。请提取图片中的全部文字与公式（保留换行，公式用普通文本近似表示）。"
        "只输出识别到的文字本身，不要任何解释。若图内没有文字，输出“无”。"
    ),
    "bbs": (
        "你是学习通讨论区截图分析器。请只输出一个 JSON 对象："
        '{"title":"讨论标题","summary":"40 字以内摘要","need_action":"none|reply","confidence":0.0}'
        "，不要输出任何解释文字。"
    ),
    "ocr": (
        "提取图片中的全部文字（保留换行）。只输出文字本身，不要解释；没有文字输出“无”。"
    ),
}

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


class VisionProber:
    def __init__(self, conf: Optional[dict] = None):
        conf = conf or {}
        self.conf = conf
        self.enabled = bool(conf.get("enabled", True))
        self.api_base = (conf.get("api_base") or GlobalConst.DEEPSEEK_BASE).rstrip("/")
        self.api_key = conf.get("api_key") or os.environ.get("DEEPSEEK_API_KEY") or ""
        self.model = conf.get("model") or GlobalConst.DEEPSEEK_VISION_MODEL
        self.timeout = int(conf.get("timeout") or 60)
        self.max_images_per_job = int(conf.get("max_images_per_job") or 3)
        self.max_calls_per_chapter = int(conf.get("max_calls_per_chapter") or 8)
        self.min_confidence = float(conf.get("min_confidence") or 0.5)
        self.cache_path = conf.get("cache_path") or "vision_cache.json"
        self._lock = threading.RLock()
        self._cache: Dict[str, dict] = {}
        self._calls = 0
        self._load_cache()
        if not self.api_key:
            self.enabled = False
            logger.warning("视觉分析未配置 DeepSeek API Key，已关闭")

    # ---------- 公共接口 ----------
    def analyze(self, image: str, kind: str = "task_point", extra_hint: str = "") -> Optional[dict]:
        if not self.enabled:
            return None
        data_url = self._normalize_image(image)
        if not data_url:
            return None
        key = self._cache_key(data_url, kind)
        with self._lock:
            if key in self._cache:
                cached = dict(self._cache[key])
                cached["source"] = "cache"
                return cached
        prompt = _PROMPTS.get(kind, _PROMPTS["task_point"])
        if extra_hint:
            prompt = f"{prompt}\n补充信息：{extra_hint}"
        text = self._call(prompt, data_url, max_tokens=1024)
        if not text:
            return None
        parsed = self._parse_json(text) if kind != "ocr" else {"text": text.strip()}
        if not parsed:
            return None
        parsed["source"] = "model"
        with self._lock:
            self._cache[key] = parsed
            self._calls += 1
            self._save_cache()
        return parsed

    def ocr(self, image: str) -> str:
        if not self.enabled:
            return ""
        data_url = self._normalize_image(image)
        if not data_url:
            return ""
        key = self._cache_key(data_url, "ocr")
        with self._lock:
            if key in self._cache:
                return str(self._cache[key].get("text") or "")
        text = self._call(_PROMPTS["ocr"], data_url, max_tokens=1024)
        if not text:
            return ""
        text = text.strip()
        with self._lock:
            self._cache[key] = {"text": text}
            self._calls += 1
            self._save_cache()
        return text

    def analyze_many(self, images: List[str], kind: str = "task_point", limit: int = 0) -> List[dict]:
        limit = limit or self.max_images_per_job
        out = []
        for url in (images or [])[:limit]:
            got = self.analyze(url, kind=kind)
            if got:
                out.append(got)
        return out

    def budget_left(self) -> int:
        return max(0, self.max_calls_per_chapter - self._calls)

    # ---------- 内部 ----------
    def _call(self, prompt: str, data_url: str, max_tokens: int = 1024) -> Optional[str]:
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            "max_tokens": max_tokens,
            "temperature": 0.1,
        }
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        try:
            resp = requests.post(
                f"{self.api_base}/chat/completions",
                headers=headers,
                json=payload,
                timeout=self.timeout,
                verify=False,
            )
        except requests.RequestException as e:
            logger.warning(f"视觉请求失败: {e}")
            return None
        if resp.status_code == 429:
            time.sleep(20)
            return None
        if resp.status_code != 200:
            logger.warning(f"视觉接口返回 {resp.status_code}: {resp.text[:200]}")
            return None
        try:
            data = resp.json()
            return (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        except ValueError:
            logger.warning("视觉接口返回非 JSON")
            return None

    def _normalize_image(self, image: str) -> Optional[str]:
        image = (image or "").strip()
        if not image:
            return None
        if image.startswith("data:image/"):
            return image
        if os.path.isfile(image):
            try:
                with open(image, "rb") as f:
                    return "data:image/png;base64," + base64.b64encode(f.read()).decode()
            except OSError:
                return None
        if image.startswith(("http://", "https://")):
            raw = self._fetch(image)
            if not raw:
                return None
            return "data:image/png;base64," + base64.b64encode(raw).decode()
        return None

    @staticmethod
    def _fetch(url: str) -> Optional[bytes]:
        try:
            from api.base import SessionManager

            session = SessionManager.get_session()
        except Exception:
            session = requests
        try:
            resp = session.get(url, timeout=30, headers={"Referer": "https://mooc1.chaoxing.com/"})
            if resp.status_code == 200 and len(resp.content) > 1024:
                return resp.content
            logger.warning(f"图片下载失败 {resp.status_code}: {url[:80]}")
        except requests.RequestException as e:
            logger.warning(f"图片下载异常: {e}")
        return None

    def _parse_json(self, text: str) -> Optional[dict]:
        text = (text or "").strip()
        if not text:
            return None
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        if "page_type" in data:
            allowed = {"video", "document", "read", "work", "bbs", "live", "test", "image", "unknown"}
            if data.get("page_type") not in allowed:
                data["page_type"] = "unknown"
            data.setdefault("need_action", "none")
            data.setdefault("title", "")
            data.setdefault("summary", "")
            data.setdefault("action_hint", "")
            try:
                data["confidence"] = float(data.get("confidence") or 0)
            except (TypeError, ValueError):
                data["confidence"] = 0.0
        return data

    def _cache_key(self, data_url: str, kind: str) -> str:
        return hashlib.sha1(f"{kind}:{data_url[:4096]}".encode("utf-8")).hexdigest()[:20]

    def _load_cache(self) -> None:
        try:
            if os.path.isfile(self.cache_path):
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._cache = data
        except (OSError, ValueError):
            self._cache = {}

    def _save_cache(self) -> None:
        try:
            tmp = f"{self.cache_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._cache, f, ensure_ascii=False)
            os.replace(tmp, self.cache_path)
        except OSError:
            pass
