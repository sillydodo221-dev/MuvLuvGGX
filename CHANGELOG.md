# Muv-Luv Studio 变更记录

## Standalone v0.2.0a1（当前候选）

### P0/P1 安全、每日核对、可追溯构建与回归（T01–T14）
- **帧新鲜度与三态投递（T01–T03 / T06）**：强制点击/滑动消耗有效新帧并校验帧号/代次/TTL；保留 `SENT_UNKNOWN` 待核实操作与撤销时在途操作列表；收紧各任务回执确认；非游戏/敏感前台立即遮盖并清空监看与识别缓存。
- **身份隔离与账本历史（T04–T05）**：新增可选账号/区服隔离字段与 `operation_history` 只追加审计表，支持版本 CAS、跨进程写锁核销与旧记录未归属阻断。
- **能力评估、授权与日志完整性（T07–T10）**：新增 `capabilities.py` 评估并纳入离线自检；实跑方案保存自动剥离授权、启动前重新确认；日志结束自动排空、提示缺页与游标停滞。
- **每日分栏与只读双 ROI 预检（T11–T12）**：每日任务四项补做与三页签领奖分开统计，强制双帧递增一致与跨行标题截断；新增只读双 ROI 预检方法并保留整图默认路径；扩展 `measure_monitor.py` 支持 `--offline-synthetic` 与恶化比例统计。
- **可追溯构建、验收脚本与离线 CI（T13–T14）**：`build_standalone.py` / `build_public.py` 记录源码提交/差异摘要/锁文件摘要与 `build_id`，先写入不可变 `builds/<build_id>` 再原子替换；新增 `verify_package_acceptance.py`（先验 SHA-256、净化审计、中文空格路径解压验证）与 `.github/workflows/standalone-offline-ci.yml`；`updater.py` 默认核对实跑账本并加跨进程锁（当前为独立模块验收）；`run_soak_test.py` 新增真实处理器混合故障压测。

### 安全与执行链加固（A01–A06）
- **统一账本与入口校验（A01）**：CLI 每次生成独立 `run_id`，实跑未显式传入 `--db` 时自动使用受控默认实跑账本；拒绝将 `--scenario` 用于非回放计划；初始化先获取跨进程写锁再核对未决账本，任意初始化失败均释放全部句柄与锁。
- **WriteGate 统一门控与三态投递（A02/A03）**：启动应用、滑动与标题页备用点击全部接入 `WriteGate`，移除裸子进程写操作路径；全链路传递 `NOT_SENT / SENT_OK / SENT_UNKNOWN` 三态，ADB 超时与 IPC 未知不再压成 `False` 或触发补点。
- **CAS 账本防覆写与严格人工处置（A04）**：`operations` 表新增 `version` 列，`confirm/reject/mark_unknown` 仅允许更新 `PENDING/UNKNOWN`；CLI/UI/桥接/账本共用 `validate_manual_disposition`，禁止占位词与运行中改账。
- **队列续行与业务后置核销（A05）**：`QueueRunner` 与 `evaluate_run_ok` 统一要求 `cleanup_ok`、无未决操作、未取消且无 `halt_queue`；修复课外活动、强化（严格 `lv+1`）、每日三页签、约会姓名归一化、迷宫暂离验证、活动挑战先验余次再核销。
- **取消并发边界（A06）**：`WriteGate.revoke()` 与 `submit()` 共用互斥锁；Worker 捕获初始化异常并校验 `run_id`；`stop_ack` 不再提前将 `stopping` 设为 `stopped`。

### 监看、调速、日志与发布（M01–M04 / R01–R07）
- **M01 隐私遮盖与受限弹窗 API**：监看仅允许已确认游戏前台画面发布，未知/非游戏/敏感前台清空通道与识别缓存；弹窗使用受限 API 并补齐 3 秒遮盖/10 秒清空。
- **M02 单采集所有者与显式后端报错**：实跑/观察期间统一暂停监看；显式 `mumu_ipc` 缺失 DLL 直接报错。
- **M03 实机调速即时唤醒**：`capture_and_read` 改用 `CadenceScheduler.wait_until_next` 动态重算间隔。
- **M04 游标分页与分片轮转**：`poll_state` 返回最早未读页并带 `next_seq` / `has_more` / `gap_detected`；`BusinessLogStore` 按 5 MiB 分片轮转，严守单日 50 MiB 容量上限；补齐 `event` 结构化字段与 `diamond_balance` 字段事件。
- **R01/R02/R06/R07**：打包改为暂存审计通过后再覆盖目标目录，补齐 `LICENSE-PaddleOCR.txt` 与测量脚本；`RuntimeExecutor` 按需懒导入 `live_executor`；更新 `README.md`、`CHANGELOG.md`、`THIRD_PARTY.md`。

## 历史版本 v0.1.7（旧架构归档）
- 旧版基于 MFAAvalonia / MaaFramework 的发行记录仅作历史归档，当前独立版完全脱离上述组件。
