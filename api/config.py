# -*- coding: utf-8 -*-
class GlobalConst:
    AESKey = "u2oh6Vu^HWe4_AES"
    COOKIES_PATH = "cookies.txt"

    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="118", "Google Chrome";v="118", "Not=A?Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"'
    }
    VIDEO_HEADERS = {
        "Referer": "https://mooc1.chaoxing.com/ananas/modules/video/index.html?v=2025-0725-1842",
    }
    AUDIO_HEADERS = {
        "Referer": "https://mooc1.chaoxing.com/ananas/modules/audio/index_new.html?v=2025-0725-1842",
    }

    THRESHOLD = 1

    DEEPSEEK_BASE = "https://api.deepseek.com"
    DEEPSEEK_VISION_MODEL = "deepseek-flash"


def load_vision_conf(path: str = "config.ini") -> dict:
    """读取 [vision] 段，缺省给默认值；环境变量优先。"""
    import configparser
    import os

    conf = {
        "enabled": True,
        "model": "",
        "api_key": os.environ.get("DEEPSEEK_API_KEY") or "",
        "api_base": GlobalConst.DEEPSEEK_BASE,
        "fallback_on_unknown_module": True,
        "analyze_question_images": True,
        "analyze_bbs_images": True,
        "max_images_per_job": 3,
        "max_calls_per_chapter": 8,
        "cache_path": "vision_cache.json",
        "timeout": 60,
        "min_confidence": 0.5,
    }
    parser = configparser.ConfigParser()
    try:
        parser.read(path, encoding="utf-8")
        if parser.has_section("vision"):
            for key, value in parser.items("vision"):
                if key in ("enabled", "fallback_on_unknown_module", "analyze_question_images", "analyze_bbs_images"):
                    conf[key] = str(value).strip().lower() in ("1", "true", "yes", "on")
                elif key in ("max_images_per_job", "max_calls_per_chapter", "timeout"):
                    try:
                        conf[key] = int(str(value).strip())
                    except ValueError:
                        pass
                elif key == "min_confidence":
                    try:
                        conf[key] = float(str(value).strip())
                    except ValueError:
                        pass
                else:
                    conf[key] = str(value).strip()
        if not conf.get("api_key") and parser.has_section("tiku"):
            conf["api_key"] = parser.get("tiku", "api_key", fallback="").strip()
    except (configparser.Error, OSError):
        pass
    if os.environ.get("VISION_ENABLED") is not None:
        conf["enabled"] = os.environ["VISION_ENABLED"].strip().lower() in ("1", "true", "yes", "on")
    if os.environ.get("VISION_MODEL"):
        conf["model"] = os.environ["VISION_MODEL"].strip()
    if not conf.get("model"):
        conf["model"] = GlobalConst.DEEPSEEK_VISION_MODEL
    return conf
