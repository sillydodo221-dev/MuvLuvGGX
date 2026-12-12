"""剧情分支选项：选最上面的选项。

剧情关里会出现粉红色选项条（「今天请多指教」/「就靠你了」这类），不选剧情就
卡住不动。先确认粉色横条，再点条上的选项；CAUTION 提示不能算选项。
"""

from __future__ import annotations

from maa.context import Context
from maa.custom_action import CustomAction

from ..device import Device
from ..log import LOG
from ..quest import story_choices
from . import busy_action

TAG = "Story"

@busy_action("StoryPickChoice")
class StoryPickChoice(CustomAction):
    """剧情分支：选最上面的选项。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        log = LOG.tagged(TAG)
        game = Device(context)
        image = game.shot()
        texts = game.ocr(image, dismiss_popups=False)
        candidates = story_choices(image, texts)

        if not candidates:
            log.wrn("未确认粉色选项条上的文字，不点击警告标题")
            return True

        content, box = candidates[0]
        cx, cy = box.center()
        game.tap(cx, cy, 1.5)
        log.inf(f"选择剧情选项「{content}」@({cx},{cy})")
        return True
