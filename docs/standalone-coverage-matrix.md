# 独立版覆盖矩阵与迁移对照

> **历史与当前说明**：早期 [test_matrix_52.py](../tests/standalone/test_matrix_52.py)（13 任务 × 4 场景）现仅作**历史基线**保留。当前回归矩阵已扩展为 [test_matrix_56.py](../tests/standalone/test_matrix_56.py)（**14 任务 × 4 场景**三层矩阵，新增 `event` 活动任务、真实 Worker 子进程 `daily_harvest` 回放归因、能力标签校验）。

## 当前能力与边界（P0–P1）

- **14 项任务注册表**：`launch` / `recover` / `rank` / `dig` / `activity` / `enhance` / `exercise` / `group` / `quest` / `sim` / `daily` / `date` / `maze` / `event`。
- **每日补做授权模型**：`daily.params.allow_children` 默认为空（关闭补做）。开启任意子项（`sim_main`、`dig_normal`、`activity`、`enhance`）须同时具备 `daily.allow_children` 能力授权及对应子任务 `allowed_tasks` 授权；子任务每轮至多执行一次，且需要帧号递增的双帧一致缺口核对。快速采掘、迷宫交易与自动升级默认禁用。
- **公开版资源声明**：公开便携包 `game_images=false`，仅附带校验后的 OCR 模型与原图标，不含游戏图像模板或角色头像；部分依赖模板的导航、战斗、采掘与约会识别会在运行前标注为“受限”。
- **运行中监看策略**：实时预览仅允许已确认游戏前台画面发布，未知/非游戏/敏感前台立即遮盖并清空通道与识别缓存；3 秒停更遮盖、10 秒清空旧帧；默认保留整图 OCR 路径，双 ROI 局部预检仅作只读等待辅助（不直接决定点击或付款）。
- **离线验证与实机签收分离**：全部 56 单元场景及 P0/P1 反例已在离线环境验证；真实模拟器/账号实跑验收（含压制战、迷宫、限时活动窗口）单独记录，不在 CI 中自动执行。

## 历史 13 任务 × 4 场景矩阵（存档对照）

| # | 任务键 | 正常成功 | 跳过 / 预算 / 禁区阻断 | 离线 / 未知 / 识别中断 | 协作取消（STOPPED） |
|---:|---|---|---|---|---|
| 1 | `launch` | 冷启动→标题核区→双帧首页 (`SUCCESS`) | 登录框阻断 (`BLOCKED`) | 未识别帧 (`RECOGNITION`) | 取消 (`STOPPED`) |
| 2 | `recover` | `wait` 模式双帧恢复 (`SUCCESS`) | 登录框阻断 (`BLOCKED`) | 断线未恢复 (`UNKNOWN`/`RECOGNITION`) | 取消 (`STOPPED`) |
| 3 | `rank` | OCR 入口领奖→回首页 (`SUCCESS`) | 已领取 (`SKIPPED`) | 提交后断线 (`UNKNOWN`) | 取消 (`STOPPED`) |
| 4 | `dig` | 普通领取且不触碰快速 (`SUCCESS`) | 预算为 0 拦截 50 钻 (`BUDGET`) | 确认后断线落 `UNKNOWN` | 取消 (`STOPPED`) |
| 5 | `activity` | 领奖后批量派遣 (`SUCCESS`) | 无可领无次数 (`SKIPPED`) | 派遣确认前断线 | 取消 (`STOPPED`) |
| 6 | `enhance` | 等级 75→76 确认 (`SUCCESS`) | 缺材料按钮禁用 (`SKIPPED`) | 提交后丢帧 (`UNKNOWN`) | 取消 (`STOPPED`) |
| 7 | `exercise` | 演习出击结算回页 (`SUCCESS`) | 剩余 0 次 (`SKIPPED`) | 剩余次数未减少 (`UNKNOWN`) | 取消 (`STOPPED`) |
| 8 | `group` | 空分支仅领奖 (`SUCCESS`) | 救援剩余 0 次 (`SKIPPED`/`SUCCESS`) | 分支页断线 | 取消 (`STOPPED`) |
| 9 | `quest` | 关卡核对并胜利 (`SUCCESS`) | 无体力 (`BUDGET`) | 错关阻断 (`BLOCKED`) | 取消 (`STOPPED`) |
| 10 | `sim` | 主分支出击胜利 (`SUCCESS`) | 空选不加主分支 (`SKIPPED`) | 次数减少但无胜利证据 (`wins=0`) | 取消 (`STOPPED`) |
| 11 | `daily` | 三页签依次处理 (`SUCCESS`) | 三页签无可领 (`SKIPPED`/`SUCCESS`) | 离线帧处理 | 取消 (`STOPPED`) |
| 12 | `date` | 指定角色单次约会结算 (`SUCCESS`) | 剩余 0 次 (`SKIPPED`/`BUDGET`) | 离线帧处理 | 取消 (`STOPPED`) |
| 13 | `maze` | 区域 50 单轮回大厅 (`SUCCESS`) | 禁用 `disk` 拦截 (`BLOCKED`) | 商店购买未知并阻断升级 (`UNKNOWN`) | 取消 (`STOPPED`) |

## 旧版资产对照摘要

- 旧版节点数：**221** → 统一收敛到 `src/standalone/games/ggx/{pages,shared,tasks}/` 独立状态机。
- 旧版自定义动作：**38** → 全部由 `TaskContext` / `WriteGate` / `LedgerStore` / 14 任务函数替代，零 `maafw` 依赖。
- 旧版选项数：**44**（286 个 case）→ 全部映射在 `src/standalone/games/ggx/catalog.py` 与 Studio 动态检查器中。
