"""可选的步骤截图，保存失败不影响当前任务。"""

from . import env


def save_frame(image, filename: str, log) -> None:
    try:
        from PIL import Image

        path = env.SCREEN_DIR / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(image[:, :, ::-1]).save(path)
        log.dbg(f"步骤截图 → {filename}")
    except Exception as exc:
        log.dbg(f"步骤截图失败：{exc!r}")
