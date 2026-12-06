"""Проверка MP4 и контрольная точка перед атомарной публикацией."""
import os
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from ..errors import StudioError
from ..export import _publish
from ..media import probe
from .storage import file_digest, identity

UNSEALED = frozenset({"encoding", "interrupted", "error"})


class IncompletePublication(StudioError):
    pass


def verify_video(path, expected):
    video = probe(path)
    tolerance = Fraction(1, expected["fps"]) + Fraction(1024, 48000)
    if (video.codec != "h264" or video.fps != expected["fps"]
            or (video.width, video.height) != (expected["width"], expected["height"])
            or abs(video.duration - Fraction(expected["frames"], expected["fps"])) > tolerance
            or (expected["audio"] and not any(track.codec == "aac" for track in video.audio))):
        raise StudioError(f"Готовый MP4 не совпадает с планом: {path.name}")


def _matches(path, item):
    try:
        return (path.is_file() and not path.is_symlink() and path.stat().st_size == item["size"]
                and file_digest(path) == item["digest"])
    except OSError:
        return False


def reusable(record, key, path, expected, sidecar):
    if (not record or record.get("state") != "ready" or record.get("key") != key
            or record.get("base") != str(path)):
        return False
    files = record["files"]
    target = Path(files[0]["target"])
    if (target.parent != path.parent or target.suffix.lower() != ".mp4"
            or (target != path and not target.stem.startswith(path.stem + "_v"))
            or len(files) != (2 if sidecar else 1)
            or (sidecar and Path(files[1]["target"]) != target.with_suffix(".srt"))
            or not all(_matches(Path(item["target"]), item) for item in files)):
        return False
    try:
        verify_video(target, expected)
    except StudioError:
        return False
    return True


def _occupied(path, sidecar):
    return os.path.lexists(path) or (sidecar and os.path.lexists(path.with_suffix(".srt")))


def choose_target(base, record, policy, sidecar):
    if not _occupied(base, sidecar):
        return base, set()
    if policy == "version":
        for number in range(2, 10000):
            candidate = base.with_name(f"{base.stem}_v{number:02d}.mp4")
            if not _occupied(candidate, sidecar):
                return candidate, set()
        raise StudioError(f"Слишком много версий: {base.name}")
    owned = {entry["target"] for entry in record.get("files", ())} if record else set()
    occupied = {str(path) for path in (base, base.with_suffix(".srt")) if os.path.lexists(path)}
    if policy == "replace" and occupied <= owned:
        return base, occupied
    raise StudioError(f"Файл уже существует или устарел: {base.name}. Выберите версию или разрешите замену результатов очереди.")


def create_pending(queue_id, episode_id, base, target, key, expected, overwrite, sidecar):
    folder = target.parent / (_prefix(queue_id, episode_id) + uuid4().hex[:16])
    folder.mkdir(parents=True, exist_ok=False)
    files = []
    for destination in (target, target.with_suffix(".srt")) if sidecar else (target,):
        suffix = ".partial" + destination.suffix
        files.append({"temp": str(folder / ("part" + suffix)), "target": str(destination),
                      "previous": identity(destination) if str(destination) in overwrite else None})
    return {"state": "encoding", "staged": True, "base": str(base), "key": key, "expected": expected, "files": files}


def seal(record):
    verify_video(Path(record["files"][0]["temp"]), record["expected"])
    for item in record["files"]:
        path = Path(item["temp"])
        with path.open("rb+") as file:
            os.fsync(file.fileno())
        item["size"] = path.stat().st_size
        item["digest"] = file_digest(path)
    record["state"] = "verified"


def _prefix(queue_id, episode_id):
    return f".sss-batch-{queue_id[:8]}-{episode_id[:8]}-"


def _validated_paths(record, root, queue_id, episode_id):
    prefix = _prefix(queue_id, episode_id)
    base = Path(record["base"])
    files = record["files"]
    if not 1 <= len(files) <= 2:
        raise StudioError("Повреждён список файлов части.")
    video = Path(files[0]["target"])
    if (video.parent != base.parent or video.suffix != ".mp4"
            or (video != base and not video.stem.startswith(base.stem + "_v"))):
        raise StudioError("Недопустимый путь результата в контрольной точке.")
    for index, item in enumerate(files):
        target, temp = Path(item["target"]), Path(item["temp"])
        expected = video if index == 0 else video.with_suffix(".srt")
        token = temp.parent.name.removeprefix(prefix)
        if (target != expected or not target.parent.resolve().is_relative_to(root)
                or target.is_symlink() or temp.is_symlink() or temp.parent.is_symlink()
                or temp.parent.parent != target.parent or not temp.parent.name.startswith(prefix)
                or len(token) != 16 or any(char not in "0123456789abcdef" for char in token)
                or temp.name != "part.partial" + expected.suffix):
            raise StudioError("Пути результата выходят за пределы папки очереди.")
        yield item, target, temp


def finish_pending(record, root, queue_id, episode_id):
    paths = list(_validated_paths(record, root, queue_id, episode_id))
    for item, target, temp in paths:
        if _matches(target, item):
            continue
        if not _matches(temp, item):
            raise IncompletePublication(f"Временный файл прерванной части отсутствует или повреждён: {target.name}")
        previous = item["previous"]
        if os.path.lexists(target) and (previous is None or identity(target) != previous):
            raise StudioError(f"Файл появился или изменился во время экспорта: {target.name}")
    for item, target, temp in paths:
        if not _matches(target, item):
            if item["previous"] is not None and os.path.lexists(target):
                if identity(target) != item["previous"]:
                    raise StudioError(f"Файл изменился во время экспорта: {target.name}")
                temp.replace(target)
            else:
                _publish(temp, target)
        temp.unlink(missing_ok=True)
    record["state"] = "ready"
    record.pop("staged", None)
    discard_pending(record, root, queue_id, episode_id)


def recover_incomplete(record, root, queue_id, episode_id):
    previous = record.get("previous_record", {}).copy()
    files = {item["target"]: item for item in previous.get("files", ())}
    for item, target, _ in _validated_paths(record, root, queue_id, episode_id):
        if _matches(target, item):
            files[str(target)] = item
    discard_pending(record, root, queue_id, episode_id)
    return {**previous, "state": "interrupted", "staged": False, "files": list(files.values())}


def discard_pending(record, root, queue_id, episode_id):
    for _, _, temp in _validated_paths(record, root, queue_id, episode_id):
        temp.unlink(missing_ok=True)
        try:
            temp.parent.rmdir()  # Посторонние файлы и вложенные папки остаются на месте.
        except OSError:
            pass
