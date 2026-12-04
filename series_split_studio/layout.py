from dataclasses import dataclass

from .errors import StudioError


@dataclass(frozen=True)
class Crop:
    horizontal: int = 0  # −100: левый край, 100: правый край.
    zoom: int = 100

    def __post_init__(self):
        if not -100 <= self.horizontal <= 100 or not 100 <= self.zoom <= 300:
            raise StudioError("Недопустимый сдвиг или масштаб кадрирования.")


def fill_crop(width: int, height: int, pixel_format: str = "yuv420p", crop: Crop = Crop()) -> str:
    """Заполнить область, сохранив пропорции отображения исходника."""
    scale_width = f"ceil(max({width},{height}*dar)*{crop.zoom}/200)*2"
    scale_height = f"ceil(max({height},{width}/dar)*{crop.zoom}/200)*2"
    x = f"(iw-ow)*{crop.horizontal + 100}/200"
    return (
        f"scale=w='{scale_width}':h='{scale_height}':flags=lanczos,"
        f"setsar=1,format={pixel_format},crop={width}:{height}:x='{x}'"
    )
