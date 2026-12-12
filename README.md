# Muv-Luv GG X 助手

适用于《Muv-Luv Girls Garden X》EROLABS 安卓简体中文版的非官方本地助手。基于 MaaFramework，通过 ADB 连接模拟器或安卓设备。支持命令行和 MFAAvalonia 图形界面。

## 下载和首次使用

1. 打开本仓库的 **Releases**，在 `v0.1.7` 的 **Assets** 中下载 `MuvLuvGGX-v0.1.7-windows-x64.zip`。将 ZIP 完整解压到本地可写目录。GitHub 生成的 **Source code (zip)** 用于查看和开发源码，游戏玩家请选 Windows 便携包附件。
2. 确认已安装 **.NET Desktop Runtime 10.0 x64**（Windows 便携包已内置便携版 `python/` 运行环境、全部 Python 依赖与 OCR 模型，**无需手动安装 Python**；仅从源码开发或命令行使用时需要 64 位 Python 3.12 或更新版本）。 [.NET 官方下载](https://dotnet.microsoft.com/download/dotnet/10.0) · [Python 官方下载](https://www.python.org/downloads/windows/)
3. 启动模拟器，开启 ADB 调试，把游戏画面设为 **1280×720 横屏、240 DPI**。确认游戏语言为简体中文，已登录并完成新手引导。
4. 直接双击解压目录中的 **`Muv-Luv.exe`** 即可启动图形界面并自动连接内置 Agent（无需运行任何批处理启动脚本）。
5. 界面打开后，资源选「通用资源」，控制器选「通用 ADB（兼容截图）」。支持专用截图的 MuMu 可选「MuMu 高速截图」。初次使用可只勾选「游戏启动」，确认进入首页后再选择其他任务。钻石采掘默认关闭。

使用自动化前请查阅游戏与平台的用户协议。 [游戏用户协议与账号风险](#游戏用户协议与账号风险)

### 便携版设置

- 在「设置 → 界面设置」选择跟随系统、简体中文、繁體中文、English、日本語或 한국어。重新打开公告即可看到所选语言的完整免责声明。游戏仍需简体中文，角色名以游戏内名称为准。
- 「设置 → 界面设置」语言按钮下方的「实时截图帧率上限」（运行设置中也可调整）按实例保存，控制实时视图和脚本主动取图。1～120 FPS 分 12 档。实时视图显示新帧实测速率。设备速度、截图方式及识别耗时都会限制实际速度。此设置不调整原生 Pipeline 的识别间隔、点击等待或超时保护。
- 升级时将完整包解压到新目录。退出旧版后，按需复制 config/instances 和 config/settings.json。保留旧目录作为备份。旧版的启动器和运行库无需复制。
- 定制前端使用 MFAAvalonia v2.16.6。源码附件的 vendor 目录提供上游源码压缩包。安装 .NET 10 SDK、Git、Python 后，运行 python tools/build_frontend.py vendor/MFAAvalonia-2.16.6.zip，再准备 OCR 资源并运行 python tools/build_portable.py。补丁位于 tools/mfa-2.16.6.patch，Windows 便携包只使用一个图形启动器。

### GitHub 更新

便携版默认打开「设置 → 更新设置」中的启动检查、接收内测版及自动下载安装。关闭内测版后仅接收正式版。关闭自动下载后仍可手动检查、下载安装。只检查 sillydodo221-dev/MuvLuvGGX 的公开 Releases，提交代码不会触发更新。

有新版本时会弹出提示。下载完整 Windows 包并验证 GitHub 提供的 SHA-256 后，完全退出助手（含托盘）才会安装，等待安装结束再启动。任务队列、截图和设置留在原处。更新目录为 .muv-update，备份保留到下一次更新。离线时仍可使用原版本。v0.1.6 及更早的用户请首次手动下载新版完整包。

发布时使用 v主版本.次版本.修订号 或带 -beta.1 的版本标签。标签去掉 v 后须与 interface.json 版本一致。上传对应 MuvLuvGGX-v版本-windows-x64.zip 完整包、源码包和 SHA256SUMS.txt 后再发布。内测版本请勾选 GitHub 的 Pre-release。每次发布都要提升版本号。

### 首次启动遇到问题

| 情况 | 处理方法 |
| --- | --- |
| 便携包无法启动 | 确认 .NET Desktop Runtime 10.0 x64 已安装。将原 ZIP 完整解压到新的空目录，保留旧目录中的配置。运行下方的便携包自检。 |
| 源码版或联网安装版找不到 Python | 确认安装了 Windows x64 版 Python 3.12 或更新版本，重新打开终端并运行 `python --version`。首次安装依赖需要连通 pip 软件源。 |
| 源码版或联网安装版的图形界面下载失败或安装损坏 | 下载官方 `MFAAvalonia-v2.16.6-win-x64.zip`，把原 ZIP 放到 `启动助手.bat` 所在目录，再运行 `.\启动助手.bat --repair`（或双击启动）。脚本会校验 SHA-256 并在临时目录完整解包核对后安全修复。 [MFAAvalonia 官方发布页](https://github.com/MaaXYZ/MFAAvalonia/releases/tag/v2.16.6) |
| 扫描不到设备 | 先启动模拟器并开启 ADB 调试。便携包运行 `.\python\python.exe main.py --list` 查看设备列表，必要时手动指定 ADB 路径和设备地址。 |
| 实时视图出现彩色横条、错位或花屏 | 先停任务，选择「通用 ADB（兼容截图）」并重新连接原设备。若旧实例仍使用原模式，在连接设置中选择 ADB 截图方式 `Encode` 后重连。标准 PNG 截图的帧率可能较低，确认画面正常后再开始任务。 |
| 游戏界面识别失败 | 确认是 EROLABS 安卓简体中文版，检查横屏分辨率是否为 1280×720。部分画面可用自己截取的本机模板补强识别。 |

发布验证覆盖 Windows x64 干净目录中的命令行启动、官方 MFAAvalonia 联网与本地 ZIP 安装、MuMu 连接、资源加载、截图和实际 OCR。

> **开源致谢与版权声明**
> - **核心自动化框架**：[MaaFramework](https://github.com/MaaXYZ/MaaFramework) © MaaXYZ 及全体贡献者（**LGPL-3.0**）
> - **通用图形界面**：[MFAAvalonia](https://github.com/MaaXYZ/MFAAvalonia) © MaaXYZ / 原作者 SweetSmellFox（**GPL-3.0**）
> - **OCR 模型资源**：[MaaCommonAssets](https://github.com/MaaXYZ/MaaCommonAssets) © MAA（**MIT**） / [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR)（**Apache-2.0**）
> - **开发范式参考**：[MaaAssistantArknights (MAA)](https://github.com/MaaAssistantArknights/MaaAssistantArknights) © MaaAssistantArknights 开发组（仅借鉴工程范式，不含其代码）
>
> 项目有权授权的代码、配置、壁纸和任务图标采用 [MIT](./LICENSE)。第三方组件与界面素材的说明见 [THIRD_PARTY.md](./THIRD_PARTY.md)。

---

## ✨ 功能一览

| 功能 | 任务入口 | 说明 |
| --- | --- | --- |
| **游戏启动** | `Game_Launch` | 冷启动 → 自动关闭启动注意事项 / 公告 / 礼包弹窗 → 进入主界面；图形界面支持切换服务器和世界 |
| **采掘领取** | `Dig_Claim` | 领取免费收益；可选开启「钻石采掘」1～3 次（每日上限 3 次，首次通常免费） |
| **课外活动** | `Activity_Do` | 先领已完成奖励，再发起新的批量活动 |
| **角色强化** | `Enhance_Char` | 学员 → 等级链接 → 一键强化，材料不足自动返回 |
| **模拟战** | `Sim_Run` | 五分支多选（主分支推 1～20 关，四属性分支自动读取每日剩余次数打满）；每分支可独立配置战前一键编队；战败/无次数自动切下一分支，弹窗自动关闭 |
| **主线推关** | `Quest_Main` | 支持「1 / 2 / 3 / 无限循环」与战前一键编队；剧情关自动加速/跳过，战斗关出击并 SKIP；结算后优先留在主线页连续推关，无限模式不设次数上限 |
| **排行榜领取** | `Rank_Claim` | 关卡页进入排行榜，批量领取排名奖励 |
| **压制战** | `Group_Task` | 可分别勾选前半战正式制压（EASY / NORMAL / HARD）、后半战自主挑战与救援，各分支独立一键编队；结束后领取活动奖励并回首页 |
| **学园约会** | `Date_Task` | 按校区逐个约会，剧情快进与随机选项，自动刷完每日次数（每日 5 次） |
| **迷宫探索** | `Maze_Task` | Agent 状态机：选区域 → 开局一键配队 → 遗物 → 路线决策 → 战斗跳过 → 结算 → 商店升级或每日兑换（支持 4 个兑换页签）→ 下一轮 |
| **战术演习** | `Exercise_Task` | 自动读取「今日还剩 N 次」打满为止（首战不跳过、后续自动跳过） |
| **每日一键领取** | `Daily_ClaimAll` | 先补做未完成的每日任务（招募 / 兑换所等安全跳过），再依次领取每日 / 每周 / 成就奖励 |

**推荐执行顺序**（每日一键领取放在最后）：

```text
游戏启动 → 采掘领取 → 课外活动 → 角色强化 → 模拟战 → 排行榜领取 → 压制战 → 学园约会 →（可选）迷宫探索 → 战术演习 → 每日一键领取
```

---

## 命令行和本机识别资源

### 命令行

在 Windows 助手目录打开 PowerShell。便携包可直接列出设备，并在游戏首页运行自检。便携包没有启动批处理，以下命令使用内置 Python。

```powershell
.\python\python.exe main.py --list
.\python\python.exe tools/selftest.py
```

命令行与自检按 UTF-8 输出。若 PowerShell 保存的中文日志出现乱码，可在助手目录运行 `cmd /c ".\python\python.exe main.py --list > listfinal.log 2>&1"`，再用 UTF-8 打开该文件。

源码版和联网安装版使用以下命令。首行安装依赖并列出任务与当前设备，批处理的 `--repair` 也仅适用于这两种版本。

```powershell
.\启动助手.bat --cli
.\.venv\Scripts\python.exe main.py dig
.\.venv\Scripts\python.exe main.py sim --sim-branches main cute
.\.venv\Scripts\python.exe main.py maze --loop 3 --area 50 --hp 30
.\.venv\Scripts\python.exe main.py --recover
```

`main.py dig` 默认只领免费采掘收益。运行 `main.py --help` 可查看全部参数。

命令行会在连接设备前校验整批任务。任务名拼错或迷宫参数无效时，整批取消并返回退出码 2，即使指定了区服也不会启动游戏。

- `--loop` 只接受正整数或 `-1`（无限循环），`--hp` 接受 0 到 100 的整数。
- `--exchange 技能报告I=勇猛` 表示优先兑换该材料。图形界面仅开放技能报告I和II，磁盘与单元固定跳过。命令行兼容技能报告I、技能报告II、磁盘、单元，材料可选勇猛、聪慧、害羞、可爱、逗趣、机敏。可为不同页签重复指定此参数。
- **未指定兑换时仍会自动升级基建**。指定兑换后，剩余龙宫矿也可用于升级。兑换参数有误时，兑换和升级都会停止。

**预演模式范围说明**：
- `MAA_MUV_DRY_RUN=1`（或 `config/settings.json` 中 `"dry_run": true`）是**局部预演开关**，仅阻止迷宫商店的购买与基建升级点击，不阻止其他任务操作；
- 如需**全局零操作预演**（通过隔离模拟控制器 `DryRunController` 演练，真实设备收到的点击、滑动、输入、启动及重启指令均为 0），便携版运行 `.\python\python.exe main.py --dry-run launch`，源码版和联网安装版运行 `.\.venv\Scripts\python.exe main.py --dry-run launch`（命令行下设置 `MAA_MUV_GLOBAL_DRY_RUN=1` 等效；若在图形界面进程中仅设置该环境变量，Agent 写入与后台守护会被拦截，但 Pipeline 原生点击仍需通过 CLI `--dry-run` 隔离）。

### 可选的本机截图模板

**Windows 便携版**已包含 OCR 模型。先运行 `status`，缺少可选模板时可自行裁剪。后两条导入命令仅在已有本机资源时使用，路径请换成自己的目录。模板目录需包含下表中的四个 PNG，保留 `sim` 子目录。

```powershell
.\python\python.exe tools/setup_resources.py status
.\python\python.exe tools/setup_resources.py import-templates "D:\本机识别资源\image"
.\python\python.exe tools/setup_resources.py fetch-ocr --from-dir "D:\本机识别资源\ocr"
```

便携版的内置 Python 不含 tkinter，裁剪时必须指定 `--box X Y W H`。使用 **1280×720 横屏原图**，以左上角为原点，依次填写左边距、上边距、宽度、高度，单位为像素。下表给出各模板允许的范围。请按实际图标调整示例坐标，宽高至少为 8 像素，保存会覆盖对应本机模板。

| 模板 | 截图对象 | 允许范围（左、上、右、下） |
| --- | --- | --- |
| `home_dig_cart.png` | 首页采掘车 | 850, 450, 1070, 600 |
| `level_rank.png` | 关卡页排行榜入口 | 1100, 470, 1280, 630 |
| `nav_home.png` | 右上方首页按钮 | 1030, 0, 1155, 85 |
| `sim/victory.png` | 结算页胜利标识 | 980, 0, 1270, 150 |

```powershell
.\python\python.exe tools/setup_resources.py crop home_dig_cart.png "D:\截图\首页.png" --box 940 490 80 80
.\python\python.exe tools/setup_resources.py crop level_rank.png "D:\截图\关卡页.png" --box 1150 540 90 80
.\python\python.exe tools/setup_resources.py crop nav_home.png "D:\截图\返回首页按钮.png" --box 1060 10 65 65
.\python\python.exe tools/setup_resources.py crop sim/victory.png "D:\截图\胜利结算.png" --box 1020 20 200 80
```

**源码版和联网安装版**先运行 `.\启动助手.bat --cli` 准备依赖与 OCR。以上命令使用 `.\.venv\Scripts\python.exe`。若安装了带 Tcl/Tk 的完整 Python，也可以省略 `--box`，在弹窗中用鼠标框选目标。

```powershell
.\.venv\Scripts\python.exe tools/setup_resources.py crop home_dig_cart.png "D:\截图\首页.png"
```

---

## 🔧 常用选项与进阶配置

### 任务选项速查

| 选项 | 可选值 | 说明 |
| --- | --- | --- |
| **区服选择** | 默认 / 服务器 Asia / 服务器 US / 世界 01-01 ~ 02-03 | 仅在「游戏启动」中切换，切换后自动重启并重新进入 |
| **领取钻石采掘** | 是 / 否（1～3 次） | 开启后点击「快速领取」并确认，消耗钻石立刻结算 120 分钟收益；关闭仅领免费收益 |
| **模拟战分支** | 全属性主分支 / 勇猛 / 聪慧 / 害羞 / 可爱 | 多选；主分支可选 1～20 关，四属性分支自动打满每日次数；每分支独立设置战前一键编队（火力/防御/平衡） |
| **推关次数 / 主线编队** | 1 / 2 / 3 / 无限循环 + 一键编队 | 主线推关最多推进关数及战前配队策略 |
| **压制战分支** | 前半战正式制压 / 后半战发起挑战 / 后半战救援 | 各分支独立编队，前半战可选 EASY / NORMAL / HARD |
| **迷宫难度 / 探索次数 / 血量阈值** | 区域 10～200 / 1～90 或无限 / 20%・30%・50% | 有队员血量低于阈值时优先走休息格 |
| **每日兑换** | 不兑换 / 各属性与素材项 | 选择后在迷宫商店优先兑换所选项目；全部不选则自动升级基建 |

### 手动指定 ADB / 模拟器（可选）

助手默认按「`config/settings.json` → 环境变量 → 注册表 → 常见模拟器目录」自动探测 ADB 并扫描常见端口（MuMu `16384/16416/7555`、雷电/蓝叠 `5555`、夜神 `62001/62025`、MEmu `21503`）。
如需固定设备，可将 `config/settings.example.json` 复制为 `config/settings.json`，再编辑 `adb_path`、`serial`、`emulator` 字段。

---

## 🛡 故障自愈与日志排查

- **三层故障自愈**：
  1. **运行中守护**：任务运行期间每 8 秒通过轻量 ADB 检查进程与连接，游戏闪退或掉线自动拉起；
  2. **节点级恢复**：画面识别超时自动触发 `Resume_*` 流程，重启游戏并回到当前任务入口继续；
  3. **任务级重试**：单个任务整体异常时自动执行 `Game_Recover` 后重试。
- **日志位置**
  - `logs/log-YYYYMMDD.log` 记录 GUI 启动、更新检查和设备连接。
  - `logs/muvluvagent.log` 记录 GUI 启动的 Agent 和自定义动作。
  - `logs/muvluv.log` 记录命令行任务和自检。
  - `logs/maafw.log`：MaaFramework 框架识别日志
  - `logs/on_error/`：异常现场截图

---

## 📦 自行打包与开发校验

仅开发者需要：

```powershell
# 静态校验。已准备模板时可加 --local-assets
python tools/audit.py -v

# 运行单元测试。依赖实机截图的测试可在本机放入对应样本后运行
python -m unittest discover -s tests -v

# 真机自检
python tools/selftest.py

# 构建公开源码 ZIP 与带 OCR 的 Windows ZIP（输出至 release/ 目录）
python tools/package_release.py source
python tools/package_release.py portable
python tools/package_release.py windows  # 联网安装版，文件名以 -windows-setup-x64.zip 结尾
```

---

## 🩺 已知限制

| 项目 | 说明 |
| --- | --- |
| 分辨率 | 固定要求 **1280×720 横屏** |
| 每日「任意模块强化」 | 暂未定位到模块入口，每日任务补做时自动跳过 |
| 每日「兑换所兑换道具」 | 货币不足时自动跳过 |
| 压制战战斗段 | 社团战轮次未开放时仅领取可领奖励 |

---

## 📜 开源协议与原作者声明

本项目是非官方助手。项目许可范围、依赖来源与界面素材见 [THIRD_PARTY.md](./THIRD_PARTY.md)。

## 游戏用户协议与账号风险

使用前请查阅游戏与平台用户协议。EROLABS 英文用户协议将使用 bots 列入其使用限制，并可对违反协议的账号采取暂停或移除等措施。[EROLABS 英文用户协议第 3、9 节](https://www.ero-labs.com/en/tos.html)
