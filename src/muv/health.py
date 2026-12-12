"""故障画面的公共判定，不把动画变化当成加载进度。"""

import re
import time

NETWORK_ERRORS = (
    "网络连接错误", "网络连接失败", "连接失败", "网络错误", "网络异常",
    "连接超时", "请求超时", "网络超时", "通信超时", "通信错误",
    "连接已断开", "无法连接", "服务器连接", "连接中断",
)
INTERNAL_ERRORS = ("closed Stream", "Cannot access", "NullReference", "Exception")
RETRY_BUTTONS = ("重新连接", "再次连接", "重试")
LOAD_TIMEOUT = 25.0
STUCK_TIMEOUT = 25.0


def is_network_or_internal_error(texts) -> bool:
    """画面是否出现断线 / 连接超时 / 游戏内部错误弹窗。"""
    for text, _ in texts:
        if not text:
            continue
        for kw in (*NETWORK_ERRORS, *INTERNAL_ERRORS, *RETRY_BUTTONS):
            if kw in text:
                return True
    return False


def loading_screen(texts):
    """用于已排除可操作页面的过场，允许角落水印和转圈继续变化。"""
    words = [re.sub(r"\W+", "", text).upper() for text, _ in texts]
    words = [word for word in words if word and word not in ("ERO", "LABS", "EROLABS")]
    return not words or any(
        word in ("LOADING", "NOWLOADING", "加载中", "读取中", "通信中", "连接中")
        for word in words
    )


class LoadingWatch:
    def __init__(self, timeout=LOAD_TIMEOUT):
        self.timeout = timeout
        self.since = None

    def expired(self, loading):
        if not loading:
            self.since = None
            return False
        now = time.monotonic()
        if self.since is None:
            self.since = now
        return now - self.since >= self.timeout


class StuckWatch:
    """非加载页长时间画面文字完全不变（点击/返回均无效）的超时判定。"""

    def __init__(self, timeout=STUCK_TIMEOUT):
        self.timeout = timeout
        self.last_key = ""
        self.since = None

    def reset(self):
        self.last_key = ""
        self.since = None

    def expired(self, key: str) -> bool:
        if not key:
            self.reset()
            return False
        now = time.monotonic()
        if key != self.last_key:
            self.last_key = key
            self.since = now
            return False
        if self.since is None:
            self.since = now
            return False
        return now - self.since >= self.timeout


def check_frame_health(game, image, texts, loading: LoadingWatch) -> str:
    """统一的帧健康检查：返回 'error' | 'loading_timeout' | 'loading' | 'ok'。"""
    blank = getattr(game, "is_blank", lambda _img: False)(image)
    if not blank and is_network_or_internal_error(texts):
        return "error"
    is_loading = blank or loading_screen(texts)
    if loading.expired(is_loading):
        return "loading_timeout"
    if is_loading:
        return "loading"
    return "ok"
