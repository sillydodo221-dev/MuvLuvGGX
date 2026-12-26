# Muv-Luv Studio (Standalone v0.2.0a1)

完全脱离 MaaFramework 与旧版 MFAAvalonia 的 **Muv-Luv GG X** 独立执行框架与 Liquid Glass 桌面工作台。

## 核心特性

- **零外部框架依赖**：`src/standalone/` 与 `tests/standalone/` 纯独立实现，零 Maa / 旧代码引用，零外部 CDN。
- **原生 Windows 启动器**：根目录 `MuvStudio.exe`（64 位 `csc.exe` 编译、PerMonitorV2 高分屏感知、无控制台闪框），自动优先使用同目录 `python\pythonw.exe`。
- **常驻实时画面监看（只读）**：工作台右上 16:9 画面卡片支持设备只读监看、独立暂停/恢复预览、独立弹出置顶小窗（受限 API）、3 秒停更遮盖 / 10 秒清空旧帧、仅允许已确认游戏前台显示（敏感/未知/非游戏前台自动遮盖并清空缓存）、手动只读 OCR 识别。
- **统一脚本取帧调速**：支持 `1000 / 500 / 250 / 150 ms`（默认 `250 ms`）动态调节，实时唤醒实机等待，与预览上限（最高 `30 FPS`）和日志轮询间隔（默认 `150 ms`）完全解耦。
- **完整 14 项业务注册表**：`launch` / `recover` / `rank` / `dig` / `activity` / `enhance` / `exercise` / `group` / `quest` / `sim` / `daily` / `date` / `maze` / `event` 均绑定真实处理器；8 项高风险子能力与每日补做（`daily.allow_children`）默认关闭且校验拦截；公开版声明 `game_images=false`，运行前会标明受限任务；缺失回放场景直接返回 `BLOCKED`，禁止假成功。
- **三页签结构化详情日志**：粘性当前页面状态栏 + `运行日志` / `页面内容` / `识别依据` 页签，支持游标分页（不丢中间事件、结束时自动排空、缺页与停滞告警）、待核实账本提示、过滤、暂停滚动与未读计数；业务日志自动白名单脱敏并按分片轮转（保留 7 天 / 50 MiB）。
- **安全与账本核销**：跨进程写锁先于账本检查；所有写入（点击/滑动/启动）统一经 `WriteGate`（支持三态 `NOT_SENT / SENT_OK / SENT_UNKNOWN` 与撤销互斥）；SQLite 账本带版本 CAS 更新防止迟到回执覆盖终态；人工处置禁止空白与占位词；默认零钻石与零矿石消费保护。
- **五语本地化**：简体中文、繁體中文、English、日本語、한국어 完整对称键集，实时切换（游戏 OCR 固定使用简体中文）。

## 快速启动

### 桌面工作台
双击根目录 **`MuvStudio.exe`** 即可启动（需要系统 Microsoft Edge WebView2 Runtime）。

### 命令行（CLI）
便携包使用 `MuvCLI.bat`，开发态使用 `python\python.exe` 并设置 `PYTHONPATH=src`：

```powershell
$env:PYTHONPATH = ".\src"
.\python\python.exe -m standalone --version
.\python\python.exe -m standalone catalog --json
.\python\python.exe -m standalone validate --plan tests\standalone\cases\dig_then_daily.json --json
.\python\python.exe -m standalone replay --case HOME-02 --json
.\python\python.exe -m standalone doctor --offline --resource-dir .\resource --json
```

### 重新构建启动器 / 自检 / 发行包

```powershell
.\python\python.exe tools\build_launcher_exe.py
.\python\python.exe tools\check_standalone.py
.\python\python.exe tools\build_standalone.py --py312-dir .\python --resource-dir .\resource
```

## 目录结构

- `MuvStudio.exe`：根目录原生 Win64 启动器（内嵌定制图标）
- `src/standalone/`：独立核心引擎、视觉与采集适配器、14 项 GGX 任务、Studio 桥与离线前端
- `tests/standalone/`：单元、安全反例（A01–A06 / X01–X12）、监看与日志（M01–M04）、14×4 矩阵与稳定性测试
- `tools/`：`build_launcher_exe.py`、`build_standalone.py`、`check_standalone.py`、`check_monitor_settings.py`、`measure_monitor.py`、`run_soak_test.py`、`verify_a06_runtime.py`
- `resource/`：本地 OCR 模型、模板、头像与界面图标资源
- `docs/`：设计规范、依赖锁定与覆盖矩阵

## 许可与声明

详见 [LICENSE](LICENSE)、[LICENSE-PaddleOCR.txt](LICENSE-PaddleOCR.txt) 与 [THIRD_PARTY.md](THIRD_PARTY.md)。
