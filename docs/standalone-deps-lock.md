# 独立版通用依赖实测与锁定记录（A06）

**结论**：锁定 **Windows x64 + CPython 3.12.10** 作为独立版完整运行环境（视觉 + OCR + WebView2 桌面窗口），精确依赖见 [requirements-standalone-py312.lock.txt](../requirements-standalone-py312.lock.txt)。本机 Python 3.15.2 仅支持零依赖基础 CLI，尚不能直接通过二进制 wheel 安装完整 OCR 链路。

## 环境对照

| 项目 | 本机 Python 3.15.2（隔离 venv） | CPython 3.12.10（裸运行时提取，无旧 site-packages） |
| --- | --- | --- |
| 基础 CLI（`python -I -m standalone --version / --help`） | 通过（`muv-standalone 0.2.0a1`） | 通过（`muv-standalone 0.2.0a1`） |
| `onnxruntime` 二进制 wheel | 失败：`No matching distribution found for onnxruntime` | 通过：`onnxruntime==1.32.0` |
| `rapidocr` 及其依赖 | 失败：所有版本（2.0.6～3.10.1）依赖 `pyclipper>=1.2.0`，PyPI 无 cp315 二进制 wheel | 通过：`rapidocr==3.10.1` + `pyclipper==1.4.0` + `shapely==2.2.0` |
| `opencv-python-headless` | 有 wheel (`5.1.0.95`)，未完整成套验收 | 通过：`opencv-python-headless==5.1.0.95` |
| `pywebview` / WebView2 | 本机系统已装 WebView2 `159.0.4402.72` | 通过：`pywebview==6.2.1` + `pythonnet==3.2.1` + `bottle==0.13.5` + `proxy_tools==0.1.0` |
| 含 `maafw` / `MaaAgentBinary` | 否 | 否 |
| 最终决策 | 仅用于开发/零依赖 CLI 边界验证 | **主锁运行组合** |

> 注意：`pywebview==6.2.1` 的间接依赖 `proxy_tools==0.1.0` 在 PyPI 上仅有纯 Python 源码包（无 wheel）。离线安装或打包时需提前将其构建为 `.whl` 并随仓/暂存区携带。

## 空目录断网冷启动实测结果（CPython 3.12.10）

运行命令：`<PY312_DIR>\python.exe -I tools\verify_a06_runtime.py --resource-dir resource --plan-path tests\standalone\cases\dig_then_daily.json --backend onnxruntime`

- 工作目录：新建空临时目录 `<TEMP_DIR>\a06_empty_cwd_*`
- 网络防护：设置无效代理并 hook `socket.connect` / `socket.getaddrinfo`，实测 `network_blocked_attempts: []`（零外网访问）
- WebView2 Runtime：本机 `159.0.4402.72`（`machine_wow64`）

| 检查项 | 结果 | 关键指标 |
| --- | --- | --- |
| PNG 解码（Pillow + NumPy） | 通过 | `(720, 1280, 3)` `uint8` BGR，耗时 `7.71 ms` |
| OpenCV 模板定位 | 通过 | 预期 `(1048, 22)`，实际 `(1048, 22)`，误差 `(0, 0)`，得分 `1.0`，耗时 `48.81 ms` |
| 中文及数字 OCR（RapidOCR + ONNXRuntime） | 通过 | 初始化 `9.98 ms`，首帧推理 `2587.67 ms`；命中 `["总战力 123456", "主线关卡 4-19", "剩余次数3/3"]`（置信度 `0.9581 / 0.9896 / 0.9993`），缺词 `[]` |
| WebView2 本地窗口渲染 | 通过 | `document.title == "A06-Offline-Probe-OK"`，自动关闭耗时 `1478.77 ms` |
| 缺 WebView2 诊断 | 通过 | 模拟缺失返回 `available=false` 与明确指引，且提示 CLI 可继续使用 |
| 隔离 CLI（6 条子命令） | 全部返回 0 | `--version`、`--help`、`catalog --json`、`validate`、`replay`、`env-check --json` |

## 本机 OCR 模型来源与 SHA-256 摘要

来源：`MaaCommonAssets`（MIT）转换的 `PaddleOCR`（Apache-2.0）简中 PP-OCRv4 ONNX 模型及字典。

| 文件 | SHA-256 |
| --- | --- |
| `resource/model/ocr/det.onnx` | `767e663dded50813dca0abc9a49859e345e0f74a48b387661188f096a9211d74` |
| `resource/model/ocr/rec.onnx` | `da4815ea386ee8083be319da8d20e70f4fdb0b6404ba0d2da7f675831e1b37fa` |
| `resource/model/ocr/keys.txt` | `28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7` |

## 实测证据位置

- Python 3.12 完整 JSON 报告：`<BASELINE_DIR>\a06-py312-check\report-py312.json`
- Python 3.15 探测环境：`<BASELINE_DIR>\a06-venv-py315\`
- 验证脚本：[tools/verify_a06_runtime.py](../tools/verify_a06_runtime.py)
- 环境探针：[src/standalone/env_probe.py](../src/standalone/env_probe.py)
