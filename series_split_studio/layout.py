def fill_crop(width: int, height: int, pixel_format: str = "yuv420p") -> str:
    """Заполняет область с учётом пропорций отображения, включая неквадратные пиксели."""
    aspect = f"{width}/{height}"
    scale_width = f"if(gte(dar,{aspect}),ceil({height}*dar/2)*2,{width})"
    scale_height = f"if(gte(dar,{aspect}),{height},ceil({width}/dar/2)*2)"
    return (
        f"scale=w='{scale_width}':h='{scale_height}':flags=lanczos,"
        f"setsar=1,format={pixel_format},crop={width}:{height}"
    )
