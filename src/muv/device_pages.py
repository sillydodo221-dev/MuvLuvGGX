"""首页和登录标题画面的识别与导航。"""

from .env import MAIN_TABS
from .stop import sleep

# 标题界面实测坐标（1280x720，OCR 校验过）
TITLE_ENTER_POS = (639, 628)      # 「TOUCH TO START」文本中心



def home_menu_open(texts) -> bool:
    words = ("各项设置", "个人资料设置", "输入兑换码", "返回标题界面", "登出")
    return sum(any(word in text for text, _ in texts) for word in words) >= 2

def on_main_page(self, texts=None) -> bool:
    """主界面判定：只看 **UI 布局**，不看壁纸 / 立绘 / 活动图。

    主界面（首页）的稳定特征：
    * 底部导航 8 个页签：首页 / 社团 / 剧情 / 关卡 / 学员 / 道具 / 招募 / 商店；
    * 顶栏「总战力 / RANK」；
    * 右侧竖排「任务 / 礼物 / 好友 / 智能设备」。

    换壁纸、换主角立绘、换活动 banner 都不会影响这些控件，
    所以不再用「礼物 + 好友」这种容易因人而异的组合。
    """
    texts = texts if texts is not None else self.ocr(dismiss_popups=True)
    if self.home_menu_open(texts):
        return False
    tabs = sum(1 for word in MAIN_TABS if self.has(texts, word))
    header = self.has(texts, "总战力", "RANK")
    side = self.has(texts, "礼物", "好友", "任务")
    return tabs >= 4 and header and side

def title_ratio(image) -> float:
    """标题界面特征：画面下方那条「世界XX-YY」粉色条（截图是 BGR）。"""
    try:
        patch = image[538:578, 420:880].reshape(-1, 3).astype(int)
        b, g, r = patch[:, 0], patch[:, 1], patch[:, 2]
        return float(((r > 190) & (g < 150) & (b > 100) & (b < 200)).mean())
    except Exception:
        return 0.0

def on_title(self, texts=None, image=None) -> bool:
    if image is not None and self.title_ratio(image) > 0.30:
        return True
    texts = texts if texts is not None else self.ocr(dismiss_popups=True)
    if self.has(texts, "TOUCH TO START", "TAP TO START", "TOUCH TO", "TAP TO", "点击开始", "点击屏幕", "触摸屏幕"):
        return True
    # 标题页左下有版本号 + ID，中部下方有「世界01-02」但没有主界面底部导航
    if not self.on_main_page(texts) and self.has(texts, "ID:点击显示", "ID：点击显示", "Ver"):
        return True
    return False

def title_enter(self, texts=None, delay: float = 5.0) -> bool:
    """点标题界面的「进入」：先 OCR 定位，认不到再回退固定坐标。"""
    words = ("TOUCH TO START", "TAP TO START", "TOUCH TO", "TAP TO", "点击开始", "点击屏幕")
    texts = texts if texts is not None else self.ocr(dismiss_popups=True)
    box = self.find(texts, *words)
    if box is None:
        sleep(1.2)                     # 标题淡入动画期间 OCR 常抓不到
        box = self.find(self.ocr(dismiss_popups=True), *words)
    if box is not None:
        cx, cy = box.center()
        if cy < 520:                        # 认错到上半屏 → 回退固定坐标
            cx, cy = TITLE_ENTER_POS
        self.tap(cx, cy, delay)
        self.log.inf(f"点「进入」@({cx},{cy})")
        return True
    self.tap(*TITLE_ENTER_POS, delay)
    self.log.wrn(f"未识别到进入文字，回退点击 {TITLE_ENTER_POS}")
    return False
