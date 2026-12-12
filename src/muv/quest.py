"""主线页面判定：剧情控件只能在剧情画面操作。"""
import re

from .device import Device, Box


def level_page(texts):
    return any(text.strip() == '主线关卡' and 700 <= box.x < 1060 and 250 <= box.y < 360
               for text, box in texts)


def detail_page(texts):
    title = any('主线关卡' in text and box.y < 90 for text, box in texts)
    start = any(any(word in text for word in ('开始关卡', '播放剧情')) and box.y >= 600 for text, box in texts)
    return title and start


def prep_page(texts):
    return any('关卡准备' in text and box.y < 90 for text, box in texts) and any(
        any(word in text for word in ('出击', '一键编队')) and box.y > 580 for text, box in texts)


def stage_id(texts, *, prep=False):
    # 详情页只读开始按钮上方的关卡号，准备页只读右上标题及同一行的编号。
    for text, box in texts:
        if prep:
            if not (700 <= box.x < 1220 and 100 <= box.y < 210):
                continue
            text = re.sub(r'^主线关卡\s*(?:【[^】]*】)?', '', text.strip())
        elif not (1000 <= box.x < 1280 and 570 <= box.y < 650):
            continue
        match = re.fullmatch(r'(\d{1,2})\s*[-－]\s*(\d{1,3})', text.strip())
        if match:
            return f'{int(match[1])}-{int(match[2])}'
    return None


def stage_advances(current, previous):
    try:
        return tuple(map(int, current.split('-'))) > tuple(map(int, previous.split('-')))
    except (AttributeError, ValueError):
        return False


def stage_node(texts, stage):
    """主线底部时间轴中的关卡节点，排除右侧详情里的相同关卡号。"""
    return next((box for text, box in texts
                 if text.strip() == stage and box.x < 1000 and 650 <= box.y < 715), None)


def story_page(image, texts):
    if level_page(texts) or detail_page(texts) or prep_page(texts) or Device.home_menu_open(texts):
        return False
    if any(any(t in text for t in ('主线关卡', '关卡准备', '战斗报告', '总战力')) for text, _ in texts):
        return False
    controls = sum(Device.has(texts, word) for word in ('跳过', '自动', '记录', '隐藏'))
    if controls >= 2:
        return True
    # 剧情右上蓝色圆钮 + 台词。普通页面右上三条菜单线不能单独触发剧情操作。
    corner = image[:85, 1190:1280, :3].astype(int)
    blue = ((corner[:, :, 0] > 150) & (corner[:, :, 1] > 80) & (corner[:, :, 2] < 140)).mean()
    dialogue = any(len(text.strip()) >= 4 and 480 <= box.y < 700 and box.x < 1100 for text, box in texts)
    return blue > .02 and dialogue


def story_choices(image, texts):
    """选项必须位于粉色横条上；警告标题、红色提示、水印均不能作为选项。"""
    out = []
    for text, box in texts:
        content = text.strip()
        if not content or len(content) > 24 or not (600 <= box.x < 1150 and 230 <= box.y < 500):
            continue
        if any(word in content.upper() for word in ('CAUTION', '跳过', '自动', '记录', '设置', '隐藏', '关闭', 'SKIP', 'AUTO', 'LOG')):
            continue
        cy = box.center()[1]
        band = image[max(0, cy-8):cy+9, 620:1190, :3].astype(int)
        if not band.size:
            continue
        b, g, r = band[:, :, 0], band[:, :, 1], band[:, :, 2]
        if ((r > 135) & (r > g * 1.25) & (b > g * 1.1) & (b > 75)).mean() >= .35:
            out.append((content, box))
    if not out:
        # 文字完全漏读时仍定位真实粉色条，不能回退到 CAUTION 或固定高度。
        area = image[230:500, 620:1190, :3].astype(int)
        b, g, r = area[:, :, 0], area[:, :, 1], area[:, :, 2]
        rows = ((r > 135) & (r > g * 1.25) & (b > g * 1.1) & (b > 75)).mean(axis=1) >= .55
        start = None
        for y in range(len(rows) + 1):
            active = y < len(rows) and rows[y]
            if active and start is None:
                start = y
            elif not active and start is not None:
                if y - start >= 24:
                    out.append(('剧情选项（文字未识别）', Box([620, 230+start, 570, y-start])))
                start = None
    return sorted(out, key=lambda item: (item[1].y, item[1].x))
