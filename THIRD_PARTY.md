# 第三方组件与素材

本仓库是 Muv-Luv GG X 助手的源码及资源项目。项目贡献者有权授权的原创代码、配置、壁纸和任务图标采用 [MIT 许可证](./LICENSE)。

## Windows x64 便携版 v0.1.7

便携 ZIP 直接分发下列程序、库和模型。项目的 MIT 授权仅覆盖自有部分，各上游组件保留各自的许可和版权声明。表中的 `python/` 路径以便携版解压目录为基准，Python 包的许可路径相对于 `python/Lib/site-packages/`。

| 组件 | 随包内容与来源 | 许可证及随包位置 |
| --- | --- | --- |
| MFAAvalonia v2.16.6 | [官方 Windows x64 发布包](https://github.com/MaaXYZ/MFAAvalonia/releases/tag/v2.16.6) 对应版本的定制构建 Muv-Luv.exe，修改了图标、语言切换、截图节流与发布方式。完整定制源码随同版本的源码包提供。[对应源码](https://github.com/MaaXYZ/MFAAvalonia/tree/v2.16.6) | [GPL-3.0 全文](./LICENSE-GPL-3.0.txt) · [上游许可](https://github.com/MaaXYZ/MFAAvalonia/blob/v2.16.6/LICENSE) |
| CPython 3.12.10 | [Windows embeddable package (64-bit)](https://www.python.org/downloads/release/python-31210/)，已配置模块搜索路径并安装下列 Python 包。[对应源码](https://github.com/python/cpython/tree/v3.12.10) | PSF License 及所附第三方声明，见 `python/LICENSE.txt` |
| OpenSSL 3.0.16 | CPython 附带的 `python/libcrypto-3.dll`、`python/libssl-3.dll`。[对应源码](https://github.com/openssl/openssl/tree/openssl-3.0.16) | [Apache-2.0](https://github.com/openssl/openssl/blob/openssl-3.0.16/LICENSE.txt)，通用许可全文亦见 `python/LICENSE.txt` 的 Apache License 段 |
| MaaFramework 5.14.3 | Python Agent 与命令行使用 `maafw`，与 GUI 共用 `runtimes/win-x64/native/` 下经 SHA-256 比对一致的原生库。[对应源码](https://github.com/MaaXYZ/MaaFramework/tree/v5.14.3) | [LGPL-3.0](./LICENSE-MaaFramework.md) · [GPL-3.0 全文](./LICENSE-GPL-3.0.txt) |
| MaaAgentBinary 1.0.1 | [PyPI 发行包](https://pypi.org/project/MaaAgentBinary/1.0.1/) 经 MaaFramework 引入。[上游仓库](https://github.com/MaaXYZ/MaaAgentBinary)；minitouch、MaaTouch、minicap 的来源见 `MaaAgentBinary-1.0.1.dist-info/METADATA` | 发行包附 GNU AGPL v3，见 `MaaAgentBinary-1.0.1.dist-info/LICENSE`。各子组件保留其自身许可 |
| StrEnum 0.5.0 | [PyPI 发行包](https://pypi.org/project/StrEnum/0.5.0/) 经 MaaFramework 引入 | MIT，见 `strenum-0.5.0.dist-info/licenses/LICENSE` |
| NumPy 2.5.5 | [NumPy](https://github.com/numpy/numpy) Windows wheel 及其附带库，便携包排除 `numpy/` 下的 `tests/` 目录和绑定构建机路径的 `f2py.exe`、`numpy-config.exe` | BSD-3-Clause 及其他组件声明，见 `numpy-2.5.5.dist-info/licenses/` |
| Pillow 13.0.0 | [Pillow](https://github.com/python-pillow/Pillow) Windows wheel | MIT-CMU，见 `pillow-13.0.0.dist-info/licenses/LICENSE` |
| MaaCommonAssets / PaddleOCR | Windows 包内附 MaaCommonAssets 转换为 ONNX 的简中 PP-OCRv4 模型及字典，三份文件与固定上游版本逐一校验 SHA-256 | [MaaCommonAssets MIT 全文](./LICENSE-MaaCommonAssets.txt)、[模型及字典来源](https://github.com/MaaXYZ/MaaCommonAssets/tree/dabcd4681ac990dc4361de26416d986abd80e4aa/OCR/ppocr_v4/zh_cn)、[PaddleOCR Apache-2.0 全文](./LICENSE-PaddleOCR.txt) |

源码版和联网安装版使用本机 Python，启动脚本按 `requirements.txt` 安装依赖，并从官方归档准备 GUI。联网安装版预置 OCR 模型。实际安装的间接依赖版本与许可请查看本机虚拟环境的 `*.dist-info` 目录。

感谢 [MaaAssistantArknights](https://github.com/MaaAssistantArknights/MaaAssistantArknights) 提供的项目架构与日志设计参考。

## 图像与游戏权利

- 界面与启动图标采用项目提供的粉色二创图。项目许可仅授予项目贡献者有权授予的权利。
- 截图与可选识别模板由用户在本机准备，存放在 `resource/image/`。发布 ZIP 包含本项目的界面图和获许可的 OCR 模型。游戏名称用于说明兼容对象，品牌、游戏内容及角色的权利归各相应权利人。
- 本助手为非官方个人项目。官方内容发布指引规定了游戏图像在特定平台的发布用途和限制。[游戏内容发布指引（日文）](https://muvluv-girls-garden.com/guide_content.html)
