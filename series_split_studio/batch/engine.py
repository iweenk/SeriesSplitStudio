"""Последовательный планировщик сезона. Qt подписывается на снимки состояния."""
import json
import logging
import shutil
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from threading import Event

from ..advertisements import IMAGE_FORMATS
from ..errors import StudioError
from ..exclusions import clean_timeline
from ..export import export_part, export_srt, nvidia_encoder_available
from ..fingerprints import VERSION, analyse, audio_source
from ..gui.project import export_options, gameplay_offsets, local_subtitles, subtitle_style
from ..hardware import available_ram
from ..intro_library import load_library
from ..intro_search import candidates, confirm_confident
from ..media import frame_times, probe, select_audio
from ..speech import SpeechOptions, SpeechSession, _cache_key, speech_session, transcribe
from ..subtitles import Cue, Word, import_file, import_track
from ..tools import Cancelled, ToolControl, executable, tool_control
from .outputs import (UNSEALED, IncompletePublication, choose_target, create_pending, discard_pending, finish_pending,
                      recover_incomplete, reusable, seal)
from .planning import Review, destinations, schedule, split
from .queue import STATES, BatchQueue, Episode, episode_numbers, save_queue
from .storage import fingerprint, identity, queue_lock, write_json
from .templates import valid_id

LOGGER = logging.getLogger(__name__)
DEFAULTS = {
    "split": "count", "count": 3, "minutes": 3, "seconds": 0, "spread": False,
    "top_percent": 50, "top_x": 0, "top_zoom": 100, "bottom_x": 0, "bottom_zoom": 100,
    "loop": True, "offset_mode": "restart", "mute": True, "volume": 70,
    "remove_op": True, "remove_ed": True, "intro_area": "all", "intro_library": "",
    "subtitles": True, "language": "auto", "model": "small", "device": "auto", "vad": True,
    "offline": False, "model_dir": "", "precision": "auto",
    "font": "Arial", "size": 58, "color": "#FFFFFF", "bold": True, "outline_color": "#000000",
    "outline": 4, "shadow": 0, "background": "#000000", "background_opacity": 0, "margin": 64,
    "alignment": "center", "limit": 0, "height": 1920, "fps": 30, "quality": "standard",
    "encoder": "auto", "sidecars": False, "audio": None,
}


class Paused(Exception):
    pass


class Skipped(Exception):
    pass


@dataclass
class Control:
    stopped: Event = field(default_factory=Event)
    pause: Event = field(default_factory=Event)
    skip: Event = field(default_factory=Event)


def check_space(path: Path, minimum=64 * 1024 ** 2):
    path.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path).free
    if free < minimum:
        raise StudioError(f"Недостаточно места в {path}. Свободно {free // 1024 ** 2} МиБ.")


def _jsonable(value):
    return json.loads(json.dumps(value, default=str))


def _cues_from_json(items):
    return tuple(Cue(Fraction(item["start"]), Fraction(item["end"]), item["text"], tuple(
        Word(Fraction(word["start"]), Fraction(word["end"]), word["text"]) for word in item["words"]
    )) for item in items)


def inspect_episode(item: Episode):
    media = probe(Path(item.path))
    current = identity(media.path)
    if item.source and item.source.get("identity") != current:
        for record in item.parts.values():
            if record.get("state") == "ready":
                record["state"] = "stale"
    item.source = {"identity": current, "media": _jsonable(asdict(media))}
    return media


class BatchRunner:
    def __init__(self, queue: BatchQueue, state: Path, data: Path, *, control=None,
                 notify=lambda _: None, update=lambda _: None, metrics=lambda _: None):
        self.queue = queue
        self.state = state
        self.data = data
        self.control = control or Control()
        self.notify = notify
        self.update = update
        self.metrics = metrics
        self.log = state.with_suffix(".log.jsonl")
        self.report_path = state.with_suffix(".report.json")
        self.cache = Path(queue.cache).expanduser().resolve() if queue.cache else data
        self.reused = 0
        self.encoder = None
        self.libraries = {}
        self.model_session = SpeechSession()

    def clear_interrupted(self):
        """Удаляет только незапечатанные временные копии из этой очереди."""
        if not self.queue.output:
            return 0
        root = Path(self.queue.output).expanduser().resolve()
        count = 0
        with queue_lock(self.state):
            for item in self.queue.episodes:
                for number, record in list(item.parts.items()):
                    if record.get("state") in UNSEALED and record.get("files") and "expected" in record:
                        discard_pending(record, root, self.queue.id, item.id)
                        item.parts[number] = record.get("previous_record", {"state": "interrupted"})
                        count += 1
            save_queue(self.state, self.queue)
        return count

    def _boundary(self):
        if self.control.stopped.is_set():
            raise Cancelled()
        if self.control.skip.is_set():
            self.control.skip.clear()
            raise Skipped()
        if self.control.pause.is_set():
            raise Paused()

    def checkpoint(self, item, status, message=""):
        item.status, item.message = status, message
        save_queue(self.state, self.queue)
        entry = {"time": datetime.now(timezone.utc).isoformat(), "episode": item.id, "file": item.path,
                 "template": self._template(item).name, "revision": self._template(item).revision,
                 "status": status, "message": message}
        with self.log.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")
        LOGGER.info("Очередь · %s · %s · %s", Path(item.path).name, STATES[status], message)
        self.update(item)
        if status in {"analyse", "search", "speech", "plan"}:
            self.notify(f"Серия {item.number or '—'} · {STATES[status]}")

    def _send(self, text):
        if self.control.stopped.is_set():
            raise Cancelled()
        self.notify(text)
        if hasattr(self, "current"):
            with self.log.open("a", encoding="utf-8") as file:
                file.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(),
                                       "episode": self.current.id, "message": text}, ensure_ascii=False) + "\n")

    def _common(self, analyse_only):
        if self.queue.template is None or not self.queue.episodes:
            raise StudioError("Выберите шаблон и добавьте серии.")
        if not analyse_only and self.queue.duplicates():
            raise StudioError("В очереди есть дублирующиеся номера серий.")
        if not analyse_only and any(item.number is None for item in self.queue.episodes):
            raise StudioError("Проверьте нумерацию. В очереди есть серии без номера.")
        executable("ffprobe")
        executable("ffmpeg")
        self.state.parent.mkdir(parents=True, exist_ok=True)
        check_space(self.cache)
        if not analyse_only:
            if not self.queue.output.strip():
                raise StudioError("Выберите папку экспорта для очереди.")
            check_space(Path(self.queue.output).expanduser())
            shared = self.queue.template
            materials = [shared.lower, *(str(ad.file) for ad in shared.ads)]
            if any(not value or not Path(value).is_file() for value in materials):
                raise StudioError("Отсутствует общий геймплей или рекламный материал. Проверьте шаблон.")

    def _template(self, item):
        return item.template or self.queue.template

    def _values(self, item):
        return {**DEFAULTS, **self._template(item).controls, **item.settings.get("controls", {})}

    def _encoder(self, value):
        if value == "libx264":
            return value
        if value not in {"auto", "h264_nvenc"}:
            raise StudioError("Выберите авто, NVIDIA NVENC или libx264.")
        self.model_session.release_cuda()
        if self.encoder is None:
            self.encoder = nvidia_encoder_available()
        if self.encoder:
            return "h264_nvenc"
        if value == "h264_nvenc":
            raise StudioError("Пробное кодирование NVENC завершилось ошибкой. Выберите авто или libx264.")
        self._send("NVENC недоступен. Использую CPU libx264.")
        return "libx264"

    def _analysis(self, item, media, frames, values, library):
        source_id = item.source["identity"]
        selection = {key: values.get(key) for key in ("audio", "remove_op", "remove_ed", "intro_area",
                                                      "intro_search_start", "intro_search_end")}
        policy = self._template(item).policy
        key = fingerprint((VERSION, source_id, selection, policy, asdict(library) if library else None))
        if key == item.analysis_key:
            return
        self.checkpoint(item, "search")
        item.candidates = []
        if library and media.audio:
            samples = [sample for sample in library.samples if sample.enabled and values.get(f"remove_{sample.category}")]
            if samples:
                features = analyse(audio_source(media.path, values["audio"]), self.cache / "intro-cache",
                                   self._send, lambda done, total: self._send(f"Аудиоотпечаток {done}/{total}"))
                hits, repeated = candidates(features, frames, samples, values, self._send)
                if policy != "manual":
                    hits = confirm_confident(hits)
                item.candidates = hits
                if repeated:
                    self._send("Найдена повторяющаяся тема. Интервалы сохранены для проверки.")
        item.analysis_key = key
        detail = " · ".join(f"{hit.category.upper()} {float(hit.start):.3f}–{float(hit.end):.3f} с, "
                            f"оценка {hit.score:.2f}, подтверждено {hit.confirmed}"
                            for hit in item.candidates) or "Совпадений нет."
        self.checkpoint(item, "plan", detail)

    def _subtitle_source(self, item, media, values):
        mode = item.settings.get("subtitle_source", self._template(item).subtitle_source)
        settings = ()
        path = None
        if not values["subtitles"] or mode == "off":
            return "off", None, ()
        if mode == "external":
            if not item.settings.get("srt"):
                raise StudioError("Укажите SRT или ASS именно для этой серии.")
            path = Path(item.settings["srt"]).expanduser().resolve()
            season, number = episode_numbers(path)
            if ((season is not None and season != (item.season or self.queue.season))
                    or (number is not None and number != item.number)):
                raise StudioError("Номер в имени файла субтитров не совпадает с серией.")
            settings = identity(path)
        elif mode == "embedded":
            track = item.settings.get("subtitle_index")
            if track is None and media.subtitles:
                track = media.subtitles[0].index
            if track is None:
                raise StudioError("В серии нет встроенной дорожки субтитров.")
            path = settings = track
        elif mode == "speech":
            model = Path(values["model_dir"]).expanduser() if values["model_dir"] else None
            language = values["language"].strip().lower()
            path = SpeechOptions(model=values["model"], language=language if language not in {"auto", ""} else None,
                                 vad=values["vad"], device=values["device"], precision=values["precision"],
                                 offline=values["offline"], model_dir=model)
            audio = select_audio(media, values["audio"])
            if audio is None:
                raise StudioError("Для распознавания в серии нужна звуковая дорожка.")
            settings = _cache_key(media, audio, path)
        else:
            raise StudioError("Неизвестный источник субтитров.")
        return mode, path, settings

    def _subtitles(self, item, media, values):
        mode, source, settings = self._subtitle_source(item, media, values)
        key = fingerprint((item.source["identity"], mode, settings))
        if key == item.speech_key:
            return _cues_from_json(item.speech)
        self._boundary()
        self.checkpoint(item, "speech", f"Источник субтитров: {mode}")
        if mode == "external":
            cues = import_file(source)
            if any(cue.start >= media.duration or cue.end > media.duration + 1 for cue in cues):
                raise StudioError("Метки SRT/ASS выходят за пределы серии. Проверьте соответствие файла.")
        elif mode == "embedded":
            cues = import_track(media, source)
        elif mode == "speech":
            check_space(self.cache, int(media.duration * 32000) + 32 * 1024 ** 2)
            free = available_ram()
            if free is not None and free < 2 * 1024 ** 3:
                self._send(f"Свободно {free // 1024 ** 2} МиБ RAM. Большая модель может не поместиться.")
            # Только исходный контейнер, никогда не передаём склеенную временную шкалу.
            cues = transcribe(media, values["audio"], self.cache / "speech", source, self._send,
                              source_identity=fingerprint(item.source["identity"])).cues
        else:
            cues = ()
        if identity(media.path) != item.source["identity"]:
            raise StudioError("Серия изменилась во время подготовки субтитров. Повторите обработку.")
        item.speech = _jsonable([asdict(cue) for cue in cues])
        item.speech_key = key
        self.checkpoint(item, "plan", f"Субтитры оригинала: {len(cues)} реплик")
        return cues

    def _prepare(self, item):
        values = self._values(item)
        self.checkpoint(item, "analyse")
        media = inspect_episode(item)
        select_audio(media, values["audio"])
        frames = frame_times(media)
        library = None
        library_id = values["intro_library"]
        if library_id:
            if not valid_id(library_id):
                raise StudioError("Некорректный идентификатор библиотеки заставок.")
            if library_id not in self.libraries:
                self.libraries[library_id] = load_library(self.data / "intro-libraries" / f"{library_id}.json")
            library = self.libraries[library_id]
        self._boundary()
        self._analysis(item, media, frames, values, library)
        clean = clean_timeline(frames, [*item.exclusions, *item.candidates],
                               remove_op=values["remove_op"], remove_ed=values["remove_ed"])
        parts = split(clean, values)
        item.plan = _jsonable({"duration": clean.frames.end - clean.frames.starts[0], "removed": clean.removed,
                               "parts": [asdict(part) for part in parts]})
        limit = self._template(item).policy
        needs_review = limit in {"manual", "confident"} and any(not hit.confirmed and hit.enabled for hit in item.candidates)
        self.checkpoint(item, "confirm" if needs_review else "plan")
        return None if needs_review else (media, values, clean, parts)

    def _write_part(self, item, base, plan, options, style, cues, main, lower, common):
        number = str(plan.part.number)
        existing = item.parts.get(number, {})
        root = Path(self.queue.output).expanduser().resolve()
        expected = {"frames": plan.frames, "fps": plan.fps, "width": options.width, "height": options.height,
                    "audio": (select_audio(main, options.audio_index) is not None
                              or bool(lower.audio and options.gameplay_volume)
                              or any(common["ad_audio"].get(str(pos.ad.file)) and pos.ad.volume
                                     for pos in plan.placements))}
        key = fingerprint((2, common, asdict(plan), asdict(options), asdict(style), [asdict(cue) for cue in cues]))
        sidecar = self._values(item)["sidecars"] and common["subtitles"]
        if (existing.get("state") == "verified" or (existing.get("state") in UNSEALED
                                                     and existing.get("files") and "expected" in existing)):
            if existing.get("state") == "verified":
                try:
                    finish_pending(existing, root, self.queue.id, item.id)
                except IncompletePublication as error:
                    existing = recover_incomplete(existing, root, self.queue.id, item.id)
                    item.parts[number] = existing
                    self.checkpoint(item, "export", str(error))
                else:
                    existing.pop("previous_record", None)
                    self.checkpoint(item, "export", f"Восстановлена готовая часть {number}")
            else:
                discard_pending(existing, root, self.queue.id, item.id)
                existing = existing.get("previous_record", {})
                item.parts[number] = existing
        if reusable(existing, key, base, expected, sidecar):
            self.reused += 1
            self.checkpoint(item, "export", f"Используется готовая часть {number}")
            return
        self.checkpoint(item, "export", f"Часть {number}/{len(item.plan['parts'])} · {options.encoder}")
        self._boundary()
        try:
            target, overwrite = choose_target(base, existing, self.queue.collision, sidecar)
        except StudioError as error:
            if self.queue.collision == "ask":
                raise Review(str(error)) from error
            raise
        check_space(target.parent)
        pending = create_pending(self.queue.id, item.id, base, target, key, expected, overwrite, sidecar)
        pending["previous_record"] = existing
        item.parts[number] = pending
        save_queue(self.state, self.queue)
        self.metrics({"part": number, "seconds": float(Fraction(plan.frames, plan.fps)), "speed": ""})
        work = Path(pending["files"][0]["temp"])
        try:
            export_part(main, lower, plan.part, work, options, cues=cues, style=style, ad_plan=plan)
            if sidecar:
                export_srt(cues, Path(pending["files"][1]["temp"]))
            if (identity(main.path) != common["source"] or identity(lower.path) != common["lower"]
                    or any(identity(Path(path)) != info for path, info in common["ads"].items())):
                raise StudioError("Исходный материал изменился во время экспорта. Повторите обработку.")
            seal(pending)
        except Cancelled:
            pending["state"] = "interrupted"
            raise
        except (StudioError, OSError):
            pending["state"] = "error"
            raise
        self.checkpoint(item, "export", f"Проверена часть {number}")
        finish_pending(pending, root, self.queue.id, item.id)
        pending.pop("previous_record", None)
        self.checkpoint(item, "export", f"Сохранено {target}")

    def _export(self, item, data):
        media, values, clean, parts = data
        self._boundary()
        cues, dropped = clean.subtitles(self._subtitles(item, media, values), trace=True)
        options = export_options({**values, "encoder": self._encoder(values["encoder"])})
        template = self._template(item)
        lower = probe(Path(item.settings.get("lower") or template.lower))
        ads = () if item.settings.get("no_ads") else template.ads
        plans, warnings = schedule(parts, options.fps, ads, Fraction(values["limit"]) if values["limit"] else None,
                                   template.short_ads)
        lower_frames = frame_times(lower)
        offsets = gameplay_offsets(plans, lower_frames.end - lower_frames.starts[0], values["offset_mode"],
                                   int(item.id, 16), loop=options.gameplay_loop,
                                   last_frame=lower_frames.starts[-1] - lower_frames.starts[0])
        paths = destinations(self.queue, item, template, plans)
        reserved = {str(Path(entry.path).resolve()).casefold() for entry in self.queue.episodes}
        reserved.update(str(path.resolve()).casefold() for path in (lower.path, *(ad.file for ad in ads)))
        reserved.update(str(Path(entry.settings["srt"]).resolve()).casefold()
                        for entry in self.queue.episodes if entry.settings.get("srt"))
        if any(str(path.resolve()).casefold() in reserved or str(path.with_suffix(".srt").resolve()).casefold() in reserved
               for path in paths.values()):
            raise StudioError("Имя результата совпадает с исходным материалом.")
        style = subtitle_style(values)
        common = {"source": item.source["identity"], "lower": identity(lower.path),
                  "template": (template.id, template.revision), "ads": {str(ad.file): identity(ad.file) for ad in ads},
                  "ad_audio": {str(ad.file): bool(probe(ad.file).audio) for ad in ads
                               if ad.file.suffix.lower() not in IMAGE_FORMATS and ad.volume},
                  "subtitles": values["subtitles"], "sidecars": values["sidecars"],
                  "exclusions": [asdict(hit) for hit in (*item.exclusions, *item.candidates)
                                 if hit.confirmed and hit.enabled]}
        if dropped:
            warnings.append(f"Пограничных реплик без пословных меток пропущено: {dropped}.")
        item.plan["outputs"] = {str(number): str(path) for number, path in paths.items()}
        for number, plan in plans.items():
            self._boundary()
            local = local_subtitles(cues, plan, options.width, style, trace=True)
            part_options = replace(options, gameplay_offset=offsets[number])
            try:
                self._write_part(item, paths[number], plan, part_options, style, local, media, lower, common)
            except StudioError as error:
                if values["encoder"] != "auto" or options.encoder != "h264_nvenc" or "nvenc" not in str(error).lower():
                    raise
                self._send(f"Ошибка NVENC. Повторяю часть через CPU libx264. {error}")
                self.encoder = False
                options = replace(options, encoder="libx264")
                self._write_part(item, paths[number], plan, replace(part_options, encoder="libx264"),
                                 style, local, media, lower, common)
        self._boundary()
        self.checkpoint(item, "warning" if warnings else "done", " ".join(warnings))

    def _process(self, item, *, analyse_only=False, preload=False):
        self.current = item
        attempts = 1 + (self.queue.retries if self.queue.errors == "retry" else 0)
        for attempt in range(attempts):
            try:
                self._boundary()
                data = self._prepare(item)
                if data and preload:
                    main, values, _, _ = data
                    self._subtitles(item, main, values)
                    self.checkpoint(item, "queued", "Субтитры подготовлены")
                elif data and not analyse_only:
                    self._export(item, data)
                elif data:
                    self.checkpoint(item, "analysed", "Предварительный анализ готов.")
                return
            except Skipped:
                self.checkpoint(item, "skipped")
                return
            except Review as error:
                self.checkpoint(item, "confirm", str(error))
                return
            except (Paused, Cancelled):
                self.checkpoint(item, "paused" if self.control.pause.is_set() else "interrupted")
                raise
            except (OSError, StudioError, ValueError, KeyError) as error:
                self.checkpoint(item, "error", str(error))
                if self.queue.errors == "stop":
                    raise
                if attempt + 1 < attempts:
                    self._send(f"Повторная попытка {attempt + 2}/{attempts}.")
                elif self.queue.errors == "defer":
                    self.checkpoint(item, "error", f"Отложено для повторной обработки. {error}")

    def run(self, *, analyse_only=False):
        with queue_lock(self.state):
            return self._run(analyse_only)

    def _run(self, analyse_only):
        start = time.monotonic()
        self.reused = 0
        self.encoder = None
        self.libraries.clear()
        current_tool = tool_control.get()
        token = None if current_tool else tool_control.set(ToolControl(self.control.stopped, self.metrics))
        try:
            with speech_session(self.model_session):
                self._common(analyse_only)
                if self.queue.strategy == "preload" and not analyse_only:
                    for item in self.queue.episodes:
                        if item.status != "skipped":
                            self._process(item, preload=True)
                    self.model_session.clear()
                for item in self.queue.episodes:
                    if item.status != "skipped" and not (self.queue.strategy == "preload" and not analyse_only
                                                        and item.status in {"error", "confirm"}):
                        self._process(item, analyse_only=analyse_only)
        except (Paused, Cancelled):
            pass
        finally:
            if token is not None:
                tool_control.reset(token)
            self.queue.elapsed += time.monotonic() - start
            save_queue(self.state, self.queue)
            write_json(self.report_path, self.report())
        return self.report()

    def report(self):
        episodes = self.queue.episodes
        ready = sum(item.parts.get(str(part["number"]), {}).get("state") == "ready"
                    for item in episodes for part in item.plan.get("parts", ()))
        return {"episodes": len(episodes), "completed": sum(item.status in {"done", "warning"} for item in episodes),
                "skipped": sum(item.status == "skipped" for item in episodes),
                "errors": sum(item.status == "error" for item in episodes),
                "op": sum(hit.category == "op" for item in episodes for hit in item.candidates),
                "ed": sum(hit.category == "ed" for item in episodes for hit in item.candidates),
                "removed": str(sum(Fraction(item.plan.get("removed", 0)) for item in episodes)),
                "ready": ready, "reused": self.reused, "seconds": round(self.queue.elapsed, 2),
                "output": self.queue.output,
                "details": [{"episode": item.number, "file": item.path,
                             "status": STATES[item.status], "message": item.message} for item in episodes]}
