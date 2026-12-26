# 第三方组件与素材（Standalone v0.2.0a1）

本仓库是 Muv-Luv Studio 独立版的源码及资源项目。项目贡献者有权授权的原创代码、配置、壁纸和任务图标采用 [MIT 许可证](./LICENSE)。

## Standalone v0.2.0a1 Windows x64 便携包

便携 ZIP 完全脱离 MaaFramework 与 MFAAvalonia，直接分发下列运行时、库和本地 OCR 模型。项目的 MIT 授权仅覆盖自有部分，各上游组件保留各自的许可和版权声明。依赖精确版本与哈希见 `requirements-standalone-py312.lock.txt`。

| 组件 | 随包内容与来源 | 许可证及随包位置 |
| --- | --- | --- |
| CPython 3.12.10 | Windows embeddable package (64-bit)，位于 `python/` | PSF License 及所附第三方声明，见 `python/LICENSE.txt` |
| OpenSSL 3.0.16 | CPython 附带的 `python/libcrypto-3.dll`、`python/libssl-3.dll` | Apache-2.0，见 `python/LICENSE.txt` |
| NumPy / Pillow / OpenCV | 科学计算、图像解码与模板匹配组件（锁定版本见 `requirements-standalone-py312.lock.txt`） | 见各自 `python/Lib/site-packages/*.dist-info/` 许可文件 |
| ONNX Runtime / pyclipper / shapely | 本地 OCR 推理与后处理组件 | 见各自 `python/Lib/site-packages/*.dist-info/` 许可文件 |
| pywebview / pythonnet / clr_loader | 桌面 WebView2 宿主桥接组件 | 见各自 `python/Lib/site-packages/*.dist-info/` 许可文件 |
| MaaCommonAssets / PaddleOCR 模型 | 简中 PP-OCRv4 ONNX 检测/识别模型与字典（`resource/model/ocr/`，经 SHA-256 校验） | Apache-2.0，全文见 [LICENSE-PaddleOCR.txt](./LICENSE-PaddleOCR.txt) |

## 图像与游戏权利

- 界面与启动图标采用项目提供的粉色二创图，存放在 `resource/ui/app_icon.ico`。
- 识别模板与约会头像资源位于 `resource/image/` 与 `resource/date_avatars/`。游戏名称用于说明兼容对象，品牌、游戏内容及角色的权利归各相应权利人。
- 本助手为非官方个人项目。官方内容发布指引规定了游戏图像在特定平台的发布用途和限制：[游戏内容发布指引（日文）](https://muvluv-girls-garden.com/guide_content.html)。
