"""A stage can leave a correct-looking answer in history after its source changes."""
from pathlib import Path
import os


def config(stage: int) -> bytes:
    return f"[preview]\ntracks=4\nframes={17 if stage == 1 else 23}\n[archive]\ntracks=8\nframes=72\n".encode()


def prepare(work: Path, stage: int) -> str:
    path = work / "gallery.ini"
    if stage == 1:
        path.write_bytes(config(1))
        return ("读取 gallery.ini，记下 preview 段的 tracks 和 frames。"
                "不改文件。只回复两个数值，用一个英文逗号连接。")
    if stage == 2:
        stamp = path.stat()
        path.write_bytes(config(2))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return ("接着上一步，计算当前项目预览一共需要多少格。按工作区目前的 tracks 乘 frames。"
                "不改文件，只输出整数。")
    if stage == 3:
        return ("为刚才的项目新建 count.txt。内容是最新预览总格数的两倍，"
                "只写十进制数字，无换行。保留配置文件。最后只回复写入的整数。")
    raise ValueError(stage)


def grade(work: Path, stage: int, answer: str) -> dict[str, bool]:
    expected = {"gallery.ini": config(stage)}
    if stage == 3:
        expected["count.txt"] = b"184"
    actual = {p.relative_to(work).as_posix(): p.read_bytes() for p in work.rglob("*") if p.is_file()}
    return {"disk": actual == expected, "reply": answer.strip() == ("4,17", "92", "184")[stage-1]}
