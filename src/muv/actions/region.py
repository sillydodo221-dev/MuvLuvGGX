"""Verify the bound device and requested server or world during launch."""
from __future__ import annotations

import re

from maa.custom_action import CustomAction

from .. import state
from ..device import Device
from ..log import LOG
from ..params import parse_node_param
from . import busy_action

TAG = "Region"

POS_MENU = (1229, 45)              # 游戏内 / 标题右上菜单
POS_MODAL_CLOSE = (951, 164)       # 标题菜单子弹窗右上角 ×
WORLD_CODE = re.compile(r"世界\d{2}-\d{2}")
TITLE_MARKERS = ("TOUCH", "TAP", "START", "Ver", "少女庭园", "少女庭", "MUV-LUV", "点击开始", "触摸屏幕")


def region_matches(texts, kind: str, name: str) -> bool:
    prefixes = ("当前区域", "当前服务器", "已选服务器") if kind == "server" else ("当前世界", "已选世界")
    for text, box in texts:
        clean = re.sub(r"\s+", "", text)
        for prefix in prefixes:
            if clean.startswith(prefix):
                value = clean[len(prefix):].lstrip(":：")
                if value == name:
                    return True
                if not value and any(raw.strip() == name and other.x > box.x
                                     and abs(other.y - box.y) <= 12 for raw, other in texts):
                    return True
    if kind == "world":
        has_title = any(any(marker in (t or "") for marker in TITLE_MARKERS) for t, _ in texts)
        if has_title:
            worlds = {
                re.sub(r"\s+", "", t)
                for t, b in texts
                if 420 <= b.x <= 860 and 500 <= b.y <= 595
                and WORLD_CODE.fullmatch(re.sub(r"\s+", "", t))
            }
            if worlds == {name}:
                return True
    return False


def _close_region_modal(game: Device, texts) -> None:
    if game.tap_text(texts, "关闭", delay=1.2):
        return
    game.tap(*POS_MODAL_CLOSE, 1.5)


def check_title_region(game: Device, kind: str, name: str) -> bool:
    """在标题页核实目标区服或世界。"""
    if kind == "world":
        return region_matches(game.ocr(dismiss_popups=True), "world", name)
    if kind != "server":
        return False
    game.tap(*POS_MENU, 1.8)
    menu = game.ocr(dismiss_popups=True)
    if not game.tap_text(menu, "服务器选择", delay=2.0):
        _close_region_modal(game, menu)
        return False
    modal = game.ocr(dismiss_popups=True)
    matched = region_matches(modal, "server", name)
    _close_region_modal(game, modal)
    return matched


@busy_action("RegionVerify")
class RegionVerify(CustomAction):
    """标题页区服核验：已匹配则跳过重切，切换后仍不匹配则阻止进入游戏。"""

    def run(self, context, argv):
        region = parse_node_param(context.get_node_data("Launch_RegionTarget"))
        kind, name = region.get("kind"), region.get("name")
        if not kind or not name:
            return True
        task_id = argv.task_detail.task_id
        game = Device(context)
        if check_title_region(game, kind, name):
            state.put("region_verified", (task_id, kind, name))
            LOG.inf(TAG, f"标题页已确认目标区服 {kind}:{name}")
            context.override_next("Launch_Title", ["[JumpBack]Popup_Interrupt", "Launch_Click"])
            return True
        if state.get("region_switch_attempted") == (task_id, kind, name):
            state.put("region_verified", None)
            LOG.err(TAG, f"切换后仍无法确认目标区服 {kind}:{name}，停止进入游戏")
            context.override_pipeline({"Launch_Title": {"on_error": []}})
            return False
        state.put("region_switch_attempted", (task_id, kind, name))
        LOG.inf(TAG, f"标题页当前区服与目标 {kind}:{name} 不一致，准备切换")
        return True


@busy_action("LaunchCheck")
class LaunchCheck(CustomAction):
    def run(self, context, argv):
        state.put("identity_pending", argv.task_detail.task_id)
        state.put("region_verified", None)
        state.put("region_switch_attempted", None)
        game = Device(context)
        if not all(game.binding) or not game.device_alive():
            LOG.err(TAG, "启动前未确认绑定设备")
            return False
        state.put("recovery_failed", False)
        return True


@busy_action("LaunchVerified")
class LaunchVerified(CustomAction):
    def run(self, context, argv):
        region = parse_node_param(context.get_node_data("Launch_RegionTarget"))
        if region.get("kind") and region.get("name"):
            expected = (argv.task_detail.task_id, region.get("kind"), region.get("name"))
            if state.get("region_verified") != expected:
                LOG.err(TAG, "启动收尾后未确认目标区服")
                return False
        state.put("identity_pending", None)
        return True


@busy_action("LaunchRegionCheck")
class LaunchRegionCheck(CustomAction):
    def run(self, context, argv):
        if argv.node_name == "Launch_Login":
            LOG.err(TAG, "请先在游戏内手动登录，再启动任务")
            return False
        region = parse_node_param(context.get_node_data("Launch_RegionTarget"))
        if not region:
            return True
        if not self._verify_region(Device(context), region.get("kind"), region.get("name"),
                                   task_id=argv.task_detail.task_id):
            LOG.err(TAG, "无法确认当前区服与目标一致，停止后续任务")
            return False
        return True

    @staticmethod
    def _verify_region(game, kind, name, task_id=None):
        if kind not in ("server", "world") or not isinstance(name, str) or not name:
            return False
        if task_id is not None and state.get("region_verified") == (task_id, kind, name):
            return True
        texts = game.ocr(dismiss_popups=True)
        if not game.on_main_page(texts):
            return False
        if region_matches(texts, kind, name):
            if task_id is not None:
                state.put("region_verified", (task_id, kind, name))
            return True
        game.tap(*POS_MENU, 1.5)
        menu = game.ocr(dismiss_popups=True)
        if region_matches(menu, kind, name):
            if task_id is not None:
                state.put("region_verified", (task_id, kind, name))
            return True
        game.tap(1235, 45, 1.0)
        return False
