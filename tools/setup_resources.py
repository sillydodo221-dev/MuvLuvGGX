"""准备本机 OCR 模型和截图模板。"""

from __future__ import annotations

import argparse
import hashlib
from io import BytesIO
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from urllib.request import Request, urlopen

if TYPE_CHECKING:
    from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from muv.local_assets import OCR_FILES, SCREEN_SIZE, TEMPLATES, setup_message

RESOURCE = ROOT / "resource"
OCR_ROOT = (
    "https://raw.githubusercontent.com/MaaXYZ/MaaCommonAssets"
)
OCR_REF = "dabcd4681ac990dc4361de26416d986abd80e4aa"


def save_local(path: Path, data: bytes) -> None:
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    output = NamedTemporaryFile(dir=path.parent, delete=False)
    temp_path = Path(output.name)
    try:
        with output:
            output.write(data)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def fetch_ocr(source: Path | None, destination: Path | None = None) -> None:
    target_dir = destination if destination is not None else (RESOURCE / "model" / "ocr")
    for name, digest in OCR_FILES.items():
        target = target_dir / name
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            print(f"已校验 {target.name}")
            continue
        if source is None:
            request = Request(f"{OCR_ROOT}/{OCR_REF}/OCR/ppocr_v4/zh_cn/{name}", headers={
                "User-Agent": "MuvLuvGGX-resource-setup",
            })
            with urlopen(request, timeout=30) as response:
                data = response.read()
        else:
            data = (source / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"{name} 的 SHA-256 与固定上游版本不一致")
        save_local(target, data)
        print(f"已安装 {target.name}")


def import_templates(source: Path) -> None:
    from PIL import Image

    files = {}
    for name, (_, (left, top, right, bottom)) in TEMPLATES.items():
        data = (source / name).read_bytes()
        with Image.open(BytesIO(data)) as image:
            if image.format != "PNG" or not (8 <= image.width <= right - left and 8 <= image.height <= bottom - top):
                raise ValueError(f"{name} 须为 PNG，且宽高至少 8 像素、最大 {right-left}×{bottom-top}")
            image.load()
        files[name] = data
    for name, data in files.items():
        save_local(RESOURCE / "image" / name, data)
        print(f"已导入 {name}")


def select_box(image: Image.Image, description: str) -> tuple[int, int, int, int] | None:
    try:
        import tkinter as tk
    except ImportError as exc:
        raise ValueError(
            "当前 Python 缺少 tkinter，无法鼠标框选。请在命令末尾加 --box X Y W H，"
            "或使用装有 Tcl/Tk 的完整版 Python。"
        ) from exc
    from PIL import ImageTk

    root = tk.Tk()
    root.title(f"框选模板 — {description}")
    scale = 3 if image.width < 180 else 2
    preview = ImageTk.PhotoImage(image.resize((image.width * scale, image.height * scale), Image.Resampling.NEAREST))
    tk.Label(root, text=f"拖动鼠标框选{description}，确认后保存。").pack(padx=12, pady=8)
    canvas = tk.Canvas(root, width=preview.width(), height=preview.height(), highlightthickness=0)
    canvas.pack(padx=12)
    canvas.create_image(0, 0, anchor="nw", image=preview)
    rectangle = canvas.create_rectangle(0, 0, 0, 0, outline="#00ffff", width=2)
    start = box = result = None

    def begin(event):
        nonlocal start, box
        start = (event.x, event.y)
        box = None
        canvas.coords(rectangle, *start, *start)

    def drag(event):
        nonlocal box
        if start is None:
            return
        end = (max(0, min(event.x, preview.width())), max(0, min(event.y, preview.height())))
        left, right = sorted((start[0], end[0]))
        top, bottom = sorted((start[1], end[1]))
        canvas.coords(rectangle, left, top, right, bottom)
        box = (left // scale, top // scale, right // scale, bottom // scale)

    def confirm():
        nonlocal result
        if box is not None and box[2] - box[0] >= 8 and box[3] - box[1] >= 8:
            result = box
            root.destroy()

    canvas.bind("<ButtonPress-1>", begin)
    canvas.bind("<B1-Motion>", drag)
    canvas.bind("<ButtonRelease-1>", drag)
    root.bind("<Return>", lambda _: confirm())
    root.bind("<Escape>", lambda _: root.destroy())
    tk.Button(root, text="保存选区", command=confirm).pack(pady=8)
    root.mainloop()
    return result


def crop_template(name: str, screenshot: Path, box: list[int] | None) -> bool:
    from PIL import Image

    label, area = TEMPLATES[name]
    with Image.open(screenshot) as image:
        if image.size != SCREEN_SIZE:
            raise ValueError("请选择未缩放的 1280×720 横屏截图")
        if box is None:
            region = image.crop(area).convert("RGB")
            selection = select_box(region, label)
            if selection is None:
                return False
            crop = region.crop(selection)
        else:
            left, top, width, height = box
            right, bottom = left + width, top + height
            if not (area[0] <= left < right <= area[2] and area[1] <= top < bottom <= area[3]
                    and width >= 8 and height >= 8):
                raise ValueError(f"裁剪范围须位于 {area} 内且至少 8×8 像素")
            crop = image.crop((left, top, right, bottom)).convert("RGB")
    output = BytesIO()
    crop.save(output, format="PNG")
    save_local(RESOURCE / "image" / name, output.getvalue())
    print(f"已保存 {name}（{crop.width}×{crop.height}）")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="检查运行所需的本机文件")
    ocr = commands.add_parser("fetch-ocr", help="从固定上游安装并校验 OCR 文件")
    ocr.add_argument("--from-dir", type=Path, help="从已有 OCR 目录校验并导入")
    local = commands.add_parser("import-templates", help="从本机目录导入模板")
    local.add_argument("directory", type=Path, help="包含识别模板的本机目录")
    crop = commands.add_parser("crop", help="从本机截图框选一个模板")
    crop.add_argument("name", choices=TEMPLATES)
    crop.add_argument("screenshot", type=Path)
    crop.add_argument("--box", nargs=4, type=int, metavar=("X", "Y", "W", "H"),
                      help="原图左上角坐标、宽、高（像素）。便携包不含 tkinter，必须指定。")
    args = parser.parse_args()
    try:
        if args.command == "fetch-ocr":
            fetch_ocr(args.from_dir)
        elif args.command == "import-templates":
            import_templates(args.directory)
        elif args.command == "crop":
            return 0 if crop_template(args.name, args.screenshot, args.box) else 1
        else:
            message = setup_message(RESOURCE)
            print(message or "必需的 OCR 文件齐全。")
            missing_templates = [name for name in TEMPLATES if not (RESOURCE / "image" / name).is_file()]
            if missing_templates:
                print("可选的本机模板：" + "、".join(missing_templates))
            return 1 if message else 0
    except (OSError, ValueError) as exc:
        parser.exit(1, f"准备资源失败：{exc}\n")
    return 0


if __name__ == "__main__":
    from muv.env import configure_stdio_utf8

    configure_stdio_utf8()
    sys.exit(main())
