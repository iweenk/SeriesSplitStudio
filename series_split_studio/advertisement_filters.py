"""Потоковые фильтры FFmpeg для рассчитанного расписания."""
from fractions import Fraction

from .advertisements import IMAGE_FORMATS, Advertisement, AdvertisementPlan, ScheduledAd, frame_index
from .layout import fill_crop
from .media import probe

_SAMPLE_RATE = 48000


def _shift(pauses: list[tuple[int, int]], unit: int = 1) -> str:
    return "".join(f"+{length * unit}*gte(N,{start * unit})" for start, length in pauses)


def _video_clock(fps: int, pauses: list[tuple[int, int]]) -> str:
    if not pauses:
        return ""
    # Отложенный кадр создаёт разрыв в PTS. FPS заполняет его предыдущим кадром.
    # Дополнительный кадр позволяет отложить и конец части.
    return (",tpad=stop_mode=clone:stop=1,"
            f"setpts='PTS{_shift(pauses)}',fps={fps}:start_time=0:eof_action=pass")


def _rectangle(ad: ScheduledAd, width: int, height: int) -> tuple[int, int, int, int]:
    if ad.ad.mode == "fullscreen":
        return 0, 0, width, height
    x, y, w, h = ad.ad.rect or (180, 240, 720, 480)
    left = min(width - 2, 2 * round(Fraction(x * width, 2160)))
    top = min(height - 2, 2 * round(Fraction(y * height, 3840)))
    right = 2 * round(Fraction((x + w) * width, 2160))
    bottom = 2 * round(Fraction((y + h) * height, 3840))
    return left, top, max(2, right - left), max(2, bottom - top)


def _video_fades(ad: ScheduledAd, fade_in: int, fade_out: int) -> str:
    filters = ""
    if fade_in:
        filters += f",fade=t=in:s=0:n={fade_in}:alpha=1"
    if fade_out:
        filters += f",fade=t=out:s={max(0, ad.frames - 1 - fade_out)}:n={fade_out}:alpha=1"
    return filters


def _chroma_layer(source: str, ad: Advertisement, width: int, height: int,
                  index: int) -> tuple[list[str], str]:
    key = ad.chroma_key
    if not key.enabled:
        return [], f"{source},colorchannelmixer=aa={float(ad.opacity):.8f},{fill_crop(width, height, 'yuva420p')}"

    # colorkey создаёт новую маску. Умножаем её на исходный альфа-канал.
    despill = ",despill=type=green" if key.despill else ""
    filters = [
        f"{source},split[keysrc{index}][original{index}]",
        f"[original{index}]alphaextract[originalalpha{index}]",
        f"[keysrc{index}]colorkey=0x{key.color[1:]}:{key.tolerance / 100:.2f}:{key.softness / 100:.2f}"
        f"{despill},split[keyrgb{index}][keymask{index}]",
        f"[keymask{index}]alphaextract[keyalpha{index}]",
        f"[originalalpha{index}][keyalpha{index}]blend=all_mode=multiply[alpha{index}]",
    ]
    # Прозрачные поля сохраняют весь объект и пропорции в заданной области.
    scale_width = f"max(2,floor(min({width},{height}*dar)/2)*2)"
    scale_height = f"max(2,floor(min({height},{width}/dar)/2)*2)"
    layer = (
        f"[keyrgb{index}][alpha{index}]alphamerge,format=rgba,colorchannelmixer=aa={float(ad.opacity):.8f},"
        f"scale=w='{scale_width}':h='{scale_height}':flags=lanczos,setsar=1,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black@0,format=yuva420p"
    )
    return filters, layer


def _sound(source: str) -> str:
    return (f"{source}aresample={_SAMPLE_RATE}:async=1:first_pts=0,"
            f"aformat=sample_rates={_SAMPLE_RATE}:channel_layouts=stereo")


def _retime_audio(graph: str, frames: int, samples: int, pauses: list[tuple[int, int]]) -> str:
    graph += f",apad,atrim=end_sample={frames * samples}"
    if pauses:
        graph += (f",apad=pad_len={samples},asetnsamples=n={samples}:p=0,asettb=1/{_SAMPLE_RATE},"
                  f"asetpts='PTS{_shift(pauses, samples)}',"
                  f"aresample={_SAMPLE_RATE}:async=1:first_pts=0:min_hard_comp=0.00001:min_comp=0.00001")
    return graph


def _ad_audio(stream: str, ad: ScheduledAd, samples: int, label: str,
              fade_in: int, fade_out: int) -> str:
    length = ad.frames * samples
    graph = (f"{_sound(stream)},apad,atrim=end_sample={length},"
             f"volume={float(ad.ad.volume):.8f}")
    if fade_in:
        graph += f",afade=t=in:ns={fade_in * samples}"
    if fade_out:
        graph += f",afade=t=out:ss={length - fade_out * samples}:ns={fade_out * samples}"
    return f"{graph},adelay={ad.start * samples}S:all=1[{label}]"


def advertisement_graph(
    plan: AdvertisementPlan, width: int, height: int, top: str, bottom: str,
    captions: str, audio: str | None, story_time: str, top_crop: str, bottom_crop: str,
    gameplay_audio: int | None, gameplay_volume: int, *, first_ad_input: int = 2,
) -> tuple[list[str], list[str], bool]:
    """Два базовых входа уже зарезервированы под сюжет и геймплей."""
    fps = plan.fps
    story_pauses = [(item.story_frame, item.frames) for item in plan.pauses]
    gameplay_pauses = []
    gameplay_delay = 0
    for item in plan.pauses:
        if item.ad.pause_gameplay:
            gameplay_pauses.append((item.start - gameplay_delay, item.frames))
            gameplay_delay += item.frames
    samples = _SAMPLE_RATE // fps
    composition = "base" if plan.placements else "video"
    filters = [
        f"{top},trim=end_frame={plan.story_frames}{_video_clock(fps, story_pauses)},"
        f"trim=end_frame={plan.frames},{top_crop}{captions}[top]",
        f"{bottom},trim=end_frame={plan.frames - gameplay_delay}{_video_clock(fps, gameplay_pauses)},"
        f"trim=end_frame={plan.frames},{bottom_crop}[bottom]",
        f"[top][bottom]vstack=shortest=1[{composition}]",
    ]
    inputs = []
    sound = []
    if audio is not None:
        story = f"{_sound(audio)},atrim=end={story_time}"
        filters.append(_retime_audio(story, plan.story_frames, samples, story_pauses) + "[storyaudio]")
        sound.append("[storyaudio]")
    if gameplay_audio is not None:
        gameplay = f"{_sound(f'[1:{gameplay_audio}]')},volume={gameplay_volume / 100:.2f}"
        filters.append(_retime_audio(gameplay, plan.frames - gameplay_delay, samples, gameplay_pauses)
                       + "[gameaudio]")
        sound.append("[gameaudio]")
    background = "base"
    for index, item in enumerate(plan.placements, first_ad_input):
        file = item.ad.file.expanduser().resolve()
        image = file.suffix.lower() in IMAGE_FORMATS
        media = None if image else probe(file)
        inputs.extend(["-protocol_whitelist", "file", "-threads", "2"])
        if not image and item.ad.short_media == "loop":
            inputs.extend(["-stream_loop", "-1"])
        inputs.extend(["-i", str(file)])

        stream = f"{index}:{media.video_index}" if media else f"{index}:v:0"
        x, y, w, h = _rectangle(item, width, height)
        fade_in = frame_index(item.ad.fade_in, fps)
        fade_out = min(item.frames - fade_in, frame_index(item.ad.fade_out, fps))
        ad_name = f"ad{index}"
        output = "video" if index == first_ad_input + len(plan.placements) - 1 else f"layer{index}"
        source = (f"[{stream}]setpts=PTS-STARTPTS,fps={fps}:eof_action=pass,"
                  f"tpad=stop_mode=clone:stop={item.frames},trim=end_frame={item.frames},format=rgba")
        key_filters, layer = _chroma_layer(source, item.ad, w, h, index)
        filters.extend(key_filters)
        filters.append(f"{layer}{_video_fades(item, fade_in, fade_out)},setpts=PTS+{item.start}[{ad_name}]")
        # Границы полукадра компенсируют двоичное округление t в FFmpeg.
        begin = (item.start - 0.5) / fps
        end = (item.end - 0.5) / fps
        filters.append(
            f"[{background}][{ad_name}]overlay=x={x}:y={y}:eof_action=pass:repeatlast=0:"
            f"enable='gte(t,{begin:.9f})*lt(t,{end:.9f})'[{output}]"
        )
        background = output
        if media and media.audio and item.ad.volume > 0:
            label = f"adaudio{index}"
            filters.append(_ad_audio(f"[{index}:{media.audio[0].index}]", item, _SAMPLE_RATE // fps,
                                     label, fade_in, fade_out))
            sound.append(f"[{label}]")
    if sound:
        if len(sound) == 1:
            filters.append(f"{sound[0]}apad,atrim=end_sample={plan.frames * (_SAMPLE_RATE // fps)}[audio]")
        else:
            filters.append(
                f"{''.join(sound)}amix=inputs={len(sound)}:normalize=0,"
                f"alimiter=limit=0.98:level=0:latency=1,apad,"
                f"atrim=end_sample={plan.frames * (_SAMPLE_RATE // fps)}[audio]"
            )
    return inputs, filters, bool(sound)
