"""模拟战队列：勾选分支 → 按布局顺序挑战 → 返回列表 → 下一分支。"""

from maa.custom_action import CustomAction

from ..device import Device
from ..diagnostics import save_frame
from ..health import is_network_or_internal_error
from ..log import LOG
from ..params import parse_cfg
from ..spending import operation_id, spend_record
from ..sim import (BY_KEY, TEAM_LABELS, on_branch_page, on_stage_page, branch_status,
                   resolve_selection, resolve_team_settings, resolve_main_limit,
                   daily_remaining, detect_battle_result, team_empty, party_power)
from ..stop import check_stop
from . import busy_action

SIM_STATE = {}


def finish_branch():
    key = SIM_STATE.get("current")
    if not key:
        return
    reason = SIM_STATE.get("skip_reason") or SIM_STATE.get("stop_reason") or "已达到配置次数"
    count = SIM_STATE.get("attempts", {}).get(key, 0)
    LOG.inf("Sim", f"分支结束：{BY_KEY[key].label}，挑战 {count} 次；{reason}")
    SIM_STATE.setdefault("completed" if count else "skipped", []).append(key)
    SIM_STATE["index"] += 1
    SIM_STATE["current"] = None


@busy_action("SimPlan")
class SimPlan(CustomAction):
    def run(self, context, argv):
        task_id = operation_id(context, argv)
        if SIM_STATE.get("task_id") != task_id:
            cfg = parse_cfg(argv)
            selected = resolve_selection(context, cfg)
            teams = resolve_team_settings(context, cfg)
            main_limit = resolve_main_limit(context, cfg)
            SIM_STATE.clear()
            SIM_STATE.update(task_id=task_id, queue=selected, index=0, current=None,
                             finished=False, skipped=[], teams=teams, completed=[], skip_reason=None,
                             main_limit=main_limit, attempts={}, remaining={}, result=None, stop_reason=None)
            LOG.inf("Sim", "分支执行顺序：" + (" → ".join(BY_KEY[key].label for key in selected) or "未勾选，跳过"))
            LOG.inf("Sim", f"主分支最多推 {main_limit} 关；四个属性分支读每日剩余次数，战败即结束当前分支")
        if SIM_STATE["finished"] or not SIM_STATE["queue"] or spend_record(context, argv, "sim").exhausted:
            SIM_STATE["finished"] = True
            return context.set_anchor("Sim_RecoverHome", "Sim_Finish")
        game = Device(context)
        target = "Sim_SelectNext" if on_branch_page(game.ocr(dismiss_popups=True)) else "Sim_RecoverHome"
        return context.set_anchor("Sim_RecoverHome", target)


def reconcile_sim_pending(record, key: str, remaining: int | None) -> None:
    """在恢复重入或准备出击前核销未确认的 sim.pending（模拟战不消耗钻石）。"""
    if record.pending is None:
        return
    p_key, _, p_remaining = record.pending
    if p_key != key:
        LOG.wrn("Sim", f"清理跨分支遗留出击记录：{p_key} != {key}")
        record.pending = None
        return
    if key == "main":
        attempts = SIM_STATE.setdefault("attempts", {})
        attempts["main"] = attempts.get("main", 0) + 1
        record.confirm()
        LOG.inf("Sim", f"主分支恢复核销未确认出击，保守计为第 {attempts['main']} 次")
        return
    if remaining is None:
        return
    if p_remaining is not None and remaining < p_remaining:
        record.confirm()
        attempts = SIM_STATE.setdefault("attempts", {})
        attempts[key] = attempts.get(key, 0) + 1
        SIM_STATE.setdefault("remaining", {})[key] = remaining
        LOG.inf("Sim", f"{BY_KEY[key].label} 核销出击：剩余次数 {p_remaining} → {remaining}，累计 {attempts[key]} 次")
    else:
        record.pending = None
        LOG.inf("Sim", f"{BY_KEY[key].label} 剩余次数未减少（{p_remaining} → {remaining}），清除未生效出击标记")


@busy_action("SimSelectBranch")
class SimSelectBranch(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        record = spend_record(context, argv, "sim")
        # 弹窗清理可能更换画面，重新截图，保证开放状态与 OCR 使用同一帧。
        for _ in range(3):
            image = game.shot()
            if not game.dismiss_popup(image):
                break
        image = game.shot()
        texts = game.ocr(image, dismiss_popups=False)
        if is_network_or_internal_error(texts):
            LOG.wrn("Sim", "模拟战分支页检测到断线 / 错误弹窗 → 交由恢复重启")
            return False
        if not on_branch_page(texts):
            LOG.err("Sim", "没有确认模拟战分支列表，不点击入口")
            return False
        state = SIM_STATE
        while state["index"] < len(state["queue"]):
            check_stop()
            branch = BY_KEY[state["queue"][state["index"]]]
            # 恢复链重进列表时仍保留停止判定，不能把败关重新当作未执行分支。
            limit = state.get("main_limit", 1) if branch.key == "main" else 10
            if state.get("current") == branch.key and (
                state.get("skip_reason") or state.get("stop_reason")
                or state.get("result") in ("loss", "unknown")
                or state.get("attempts", {}).get(branch.key, 0) >= limit
            ):
                finish_branch()
                continue
            status, reason = branch_status(image, game.ocr(image, roi=list(branch.roi), dismiss_popups=True), branch)
            if status == "closed":
                if record.pending is not None and record.pending[0] == branch.key:
                    record.pending = None
                LOG.inf("Sim", f"跳过未开放分支：{branch.label}（{reason}）")
                state["skipped"].append(branch.key)
                state["index"] += 1
                continue
            if status != "open":
                LOG.err("Sim", f"{branch.label}：{reason}，不能把未执行分支计为完成")
                return False
            for _ in range(2):
                LOG.inf("Sim", f"进入分支：{branch.label}")
                game.tap(*branch.point, 2.0)
                after = game.ocr(dismiss_popups=True)
                if on_stage_page(after):
                    state["current"] = branch.key
                    state["skip_reason"] = None
                    state["stop_reason"] = None
                    state["result"] = None
                    rem = daily_remaining(after) if branch.key != "main" else None
                    reconcile_sim_pending(record, branch.key, rem)
                    if branch.key != "main" and rem == 0:
                        state["skip_reason"] = "关卡页显示今日还剩 0 次"
                        return context.set_anchor("Sim_ClickStage", "Sim_ReturnBranches")
                    if branch.key == "main" and state.get("attempts", {}).get("main", 0) >= state.get("main_limit", 1):
                        state["skip_reason"] = "已达到本次挑战次数上限"
                        return context.set_anchor("Sim_ClickStage", "Sim_ReturnBranches")
                    return context.set_anchor("Sim_ClickStage", "Sim_ClickStage")
                if not on_branch_page(after):
                    break
            LOG.err("Sim", f"{branch.label} 没有进入关卡列表")
            return False
        state["finished"] = True
        LOG.inf("Sim", f"已处理全部勾选分支：战斗 {sum(state.get('attempts', {}).values())} 次，跳过 {len(state['skipped'])} 个分支，返回首页")
        return context.set_anchor("Sim_ClickStage", "Sim_Finish")


@busy_action("SimReturnBranches")
class SimReturnBranches(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        for _ in range(6):
            check_stop()
            texts = game.ocr(dismiss_popups=True)
            if is_network_or_internal_error(texts):
                LOG.wrn("Sim", "返回模拟战列表时检测到断线 / 错误弹窗 → 交由恢复重启")
                return False
            key = SIM_STATE.get("current")
            # 部分败北页只有「返回主页」。先结束该分支，再从关卡入口继续其余分支。
            if key and SIM_STATE.get("result") and game.on_main_page(texts):
                finish_branch()
                return context.set_anchor("Sim_SelectNext", "Sim_ToLevel")
            # 胜利后通常先回关卡列表。只有确认胜利且没到上限，才能继续同一分支。
            if key and on_stage_page(texts) and not SIM_STATE.get("skip_reason"):
                count = SIM_STATE.get("attempts", {}).get(key, 0)
                limit = SIM_STATE.get("main_limit", 1) if key == "main" else 10
                if key != "main" and daily_remaining(texts) == 0:
                    SIM_STATE["stop_reason"] = "关卡页显示今日还剩 0 次"
                elif SIM_STATE.get("result") == "win" and not SIM_STATE.get("stop_reason") and count < limit:
                    LOG.inf("Sim", f"{BY_KEY[key].label} 已完成 {count} 次，继续下一关并重新检查次数")
                    return context.set_anchor("Sim_SelectNext", "Sim_ClickStage")
            if on_branch_page(texts):
                finish_branch()
                return context.set_anchor("Sim_SelectNext", "Sim_SelectNext")
            if game.has(texts, "TURN", "SKIP"):
                LOG.err("Sim", "战斗仍在运行，不能提前切换分支")
                return False
            if game.has(texts, "战斗报告", "VICTORY", "DEFEAT", "下一步"):
                # 恢复途中碰到结算页也必须记录胜负，不能直接点走后重试败关。
                if not record_result(game, texts, spend_record(context, argv, "sim")):
                    return False
            else:
                game.back(1.5)
        LOG.err("Sim", "未返回分支列表，不继续点击下一个分支")
        return False


@busy_action("SimPrepareTeam")
class SimPrepareTeam(CustomAction):
    def run(self, context, argv):
        from .team import apply_team

        game = Device(context)
        key = SIM_STATE.get("current")
        if key not in BY_KEY:
            LOG.err("Sim", "没有当前分支，不能执行配队")
            return False
        record = spend_record(context, argv, "sim")
        kind = SIM_STATE.get("teams", {}).get(key, "default")
        texts = game.ocr(dismiss_popups=True)
        reason = None
        limit = SIM_STATE.get("main_limit", 1) if key == "main" else 10
        remaining = None
        if key == "main":
            reconcile_sim_pending(record, key, None)
        else:
            remaining = daily_remaining(texts)
            if remaining is None:
                remaining = daily_remaining(game.ocr(roi=[900, 580, 380, 110], dismiss_popups=True))
            reconcile_sim_pending(record, key, remaining)
        if SIM_STATE.get("attempts", {}).get(key, 0) >= limit:
            reason = "已达到本次挑战次数上限"
        elif key != "main":
            previous = SIM_STATE.setdefault("remaining", {}).get(key)
            if remaining is None:
                reason = "未识别到今日剩余次数，停止本分支"
            elif remaining == 0:
                reason = "今日挑战次数已用完"
            elif previous is not None and SIM_STATE.get("result") == "win" and remaining >= previous:
                reason = f"剩余次数未减少（{previous} → {remaining}），停止重复挑战"
            else:
                SIM_STATE["remaining"][key] = remaining
                LOG.inf("Sim", f"{BY_KEY[key].label} 今日还剩 {remaining} 次")
        if not reason and kind != "default":
            LOG.inf("Sim", f"{BY_KEY[key].label} → 战前一键编队：{TEAM_LABELS[kind]}")
            if not apply_team(game, kind):
                reason = "一键编队未完成"
            texts = game.ocr(dismiss_popups=True)
            if team_empty(texts):
                reason = "一键编队后仍无可出击学员"
        elif not reason and team_empty(texts):
            reason = "未勾选战前一键编队，且本分支队伍为空"
        elif not reason:
            LOG.inf("Sim", f"{BY_KEY[key].label} → 沿用已有编队")
        if reason:
            SIM_STATE["skip_reason"] = reason
            LOG.wrn("Sim", f"{BY_KEY[key].label}：{reason}，返回列表继续其它分支")
            return context.set_anchor("Sim_ClickGo", "Sim_ReturnBranches")
        SIM_STATE["result"] = None
        power = party_power(texts)
        LOG.inf("Sim", f"编队检查通过，战力={power if power is not None else '由游戏出击按钮确认'}")
        return context.set_anchor("Sim_ClickGo", "Sim_ClickGo")


@busy_action("SimSortie")
class SimSortie(CustomAction):
    def run(self, context, argv):
        key = SIM_STATE.get("current")
        if key not in BY_KEY:
            return False
        record = spend_record(context, argv, "sim")
        if record.pending is not None:
            LOG.err("Sim", "Sim_ClickGo 上次出击未确认，暂停模拟战")
            return False
        game = Device(context)
        texts = game.ocr(dismiss_popups=False)
        button = next((box for text, box in texts
                       if text.strip() == "出击" and box.x >= 950 and box.y >= 580), None)
        remaining = daily_remaining(texts) if key != "main" else None
        if game.has(texts, "次数不足") or (key != "main" and remaining == 0):
            record.exhausted = True
            LOG.inf("Sim", "挑战次数不足，结束模拟战")
            return context.override_next("Sim_ClickGo", ["Sim_Finish"])
        if not button or not game.has(texts, "关卡准备", "出击准备", "一键编队"):
            LOG.err("Sim", "Sim_ClickGo 未确认准备页出击按钮")
            return False
        if key != "main" and remaining is None:
            remaining = SIM_STATE.get("remaining", {}).get(key)
            if remaining is None or remaining <= 0:
                return False
        check_stop()
        record.pending = (key, 0, remaining)
        game.tap(*button.center(), 4.0)
        return True


def record_result(game, texts, spending=None):
    """在点掉结算前记录结果；未确认胜利也停止，避免战败后无限重试。"""
    key = SIM_STATE.get("current")
    if key not in BY_KEY:
        return False
    if SIM_STATE.get("result") is None:
        result, image, texts = detect_battle_result(
            game, getattr(game, "context", None), "Sim_ResultVictory", texts=texts,
        )
        SIM_STATE["result"] = result
        attempts = SIM_STATE.setdefault("attempts", {})
        attempts[key] = attempts.get(key, 0) + 1
        if result != "win":
            SIM_STATE["stop_reason"] = "战败，停止此分支" if result == "loss" else "未确认胜利，停止此分支"
        LOG.inf("Sim", f"{BY_KEY[key].label} 第 {attempts[key]} 次结算：{result}；OCR={game.texts(texts)}")
        if getattr(getattr(game, "settings", None), "step_shots", False):
            save_frame(image, f"sim_{key}_result.png", LOG.tagged("Sim"))
    if spending is not None and SIM_STATE.get("result") in ("win", "loss"):
        spending.confirm()
    # 败北页右下可能是「再次挑战」，绝不能当「下一步」盲点。
    button = next((box for text, box in texts if text.strip() == "下一步"), None)
    if button is None:
        button = next((box for text, box in texts if text.strip() == "返回主页"), None)
    if button is None:
        LOG.err("Sim", "结算页未识别到下一步或返回主页，不点击再次挑战")
        return False
    game.tap(*button.center(), 2.5)
    return True


@busy_action("SimBattleResult")
class SimBattleResult(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        texts = game.ocr(dismiss_popups=True)
        if not game.has(texts, "战斗报告", "VICTORY", "DEFEAT", "下一步", "败北", "失败", "胜利"):
            LOG.err("Sim", "未确认战斗结算页，不能提前记录结果")
            return False
        return record_result(game, texts, spend_record(context, argv, "sim"))


@busy_action("SimNoResource")
class SimNoResource(CustomAction):
    def run(self, context, argv):
        record = spend_record(context, argv, "sim")
        record.pending = None
        record.exhausted = True
        LOG.inf("Sim", "游戏提示挑战次数不足，结束模拟战")
        game = Device(context)
        texts = game.ocr(dismiss_popups=False)
        close = next((box for text, box in texts if text.strip() in ("取消", "关闭") and box.y >= 465), None)
        if close:
            game.tap(*close.center(), 1.0)
        return True
