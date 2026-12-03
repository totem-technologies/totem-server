# dynimg uses the Blitz renderer (Dioxus) with Stylo CSS engine.
# CSS quirks:
#   - object-fit not supported; use max-width/max-height instead
#   - percentage max-height doesn't resolve in flex containers; use vh or px
#   - vh/vmin units require <meta name="viewport" ...> in the HTML
#   - @media (min-width: ...) works; aspect-ratio/height/orientation do not
#   - blitz-net needs a writable HOME dir or network fetching silently fails
#
# Templates live in totem/utils/templates/img_gen/

import base64
import hashlib
import io
import os
from dataclasses import asdict, dataclass
from typing import Any

import dynimg
import requests
from django.conf import settings
from django.template.loader import render_to_string
from PIL import Image, ImageFont, ImageOps
from typing_extensions import override


def _generate_hash(data: dict[str, Any], version: int = 1) -> int:  # pyright: ignore[reportExplicitAny]
    sha256_hash = hashlib.sha256()
    input_string = f"{version}:{data}"
    sha256_hash.update(input_string.encode("utf-8"))
    return int.from_bytes(sha256_hash.digest())


@dataclass
class SpaceImageParams:
    background_path: str
    author_img_path: str
    author_name: str
    title: str
    subtitle: str
    day: str
    time_pst: str
    time_est: str
    width: int
    height: int

    @override
    def __hash__(self):
        return _generate_hash(asdict(self))


@dataclass
class BlogImageParams:
    background_path: str
    author_img_path: str
    author_name: str
    title: str
    width: int
    height: int
    show_new: bool

    @override
    def __hash__(self):
        return _generate_hash(asdict(self))


@dataclass
class EvergreenSpaceImageParams:
    background_path: str
    author_img_path: str
    author_name: str
    title: str
    subtitle: str
    recurring: str
    width: int
    height: int
    design: str

    @override
    def __hash__(self):
        return _generate_hash(asdict(self))


def _assets_dir() -> str:
    return os.path.join(str(settings.BASE_DIR), "totem")


def _src(path: str) -> str:
    """Convert a local file path to a path relative to assets_dir.
    HTTP URLs are returned as-is."""
    if path.startswith("http"):
        return path
    return os.path.relpath(os.path.realpath(path), _assets_dir())


def _render(html_content: str, width: int, height: int) -> dynimg.Image:
    options = dynimg.RenderOptions(
        width=width,
        height=height,
        scale=1.0,
        assets_dir=_assets_dir(),
        allow_net=True,
        background="#000000",
    )
    return dynimg.render(html_content, options)


def _title_font_size(title: str, width: int) -> float:
    """Step down title font size so long titles fit in ~3 lines max."""
    n = len(title)
    if width >= 1200:
        if n > 70:
            return 6.4
        if n > 50:
            return 7.2
        if n > 35:
            return 8.0
        if n > 20:
            return 9.0
        return 10.0
    else:
        if n > 80:
            return 3.5
        if n > 50:
            return 4.2
        if n > 30:
            return 4.5
        return 5.0


def _base_context(params: SpaceImageParams | BlogImageParams | EvergreenSpaceImageParams) -> dict[str, Any]:
    """Shared template context for all image types."""
    return {
        "width": params.width,
        "height": params.height,
        "background_src": _src(params.background_path),
        "avatar_src": _src(params.author_img_path),
        "author_name": params.author_name,
    }


def _space_html(params: SpaceImageParams) -> str:
    ctx = _base_context(params)
    ctx.update(
        title=params.title,
        title_font_size=_title_font_size(params.title, params.width),
        subtitle=params.subtitle.upper(),
        day=params.day,
        time_pst=params.time_pst,
        time_est=params.time_est,
    )
    return render_to_string("img_gen/session.html", ctx)


def _blog_html(params: BlogImageParams) -> str:
    ctx = _base_context(params)
    ctx.update(
        label="New on the Totem Blog" if params.show_new else "Totem Blog",
        title=params.title,
        title_font_size=_title_font_size(params.title, params.width),
    )
    return render_to_string("img_gen/blog.html", ctx)


def generate_space_image(params: SpaceImageParams) -> dynimg.Image:
    html = _space_html(params)
    return _render(html, params.width, params.height)


def generate_blog_image(params: BlogImageParams) -> dynimg.Image:
    html = _blog_html(params)
    return _render(html, params.width, params.height)


def _prepared_image(path: str, size: tuple[int, int], focal_point: tuple[float, float]) -> str:
    """Return a center/focal-point crop as a data URL without changing its aspect ratio."""
    try:
        if path.startswith(("http://", "https://")):
            response = requests.get(path, timeout=10)
            response.raise_for_status()
            source = io.BytesIO(response.content)
        else:
            source = path
        with Image.open(source) as image:
            image = ImageOps.fit(image.convert("RGB"), size, method=Image.Resampling.LANCZOS, centering=focal_point)
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=90)
    except (OSError, requests.RequestException):
        return ""
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _fit_title(title: str, width: int, max_height: int, max_size: int) -> tuple[int, int]:
    font_path = os.path.join(_assets_dir(), "static/fonts/Montserrat-VariableFont_wght.ttf")
    last_line_count = 0
    for size in range(max_size, 17, -1):
        font = ImageFont.truetype(font_path, size)
        font.set_variation_by_axes([700])
        lines: list[str] = []
        for paragraph in title.splitlines() or [title]:
            line = ""
            for word in paragraph.split():
                pieces = [word]
                if font.getlength(word) > width:
                    pieces = []
                    piece = ""
                    for character in word:
                        if piece and font.getlength(piece + character) > width:
                            pieces.append(piece)
                            piece = ""
                        piece += character
                    if piece:
                        pieces.append(piece)
                for piece in pieces:
                    candidate = f"{line} {piece}".strip()
                    if line and font.getlength(candidate) > width:
                        lines.append(line)
                        line = piece
                    else:
                        line = candidate
            if line:
                lines.append(line)
        last_line_count = len(lines)
        line_height = font.getbbox("Ag")[3] - font.getbbox("Ag")[1]
        if len(lines) * line_height * 1.12 <= max_height:
            return size, len(lines)
    return 18, last_line_count


def generate_evergreen_space_image(params: EvergreenSpaceImageParams) -> dynimg.Image:
    portrait = params.height > params.width
    design = params.design if params.design in ("2a", "2b") else "2a"
    title_width = (920 if design == "2a" else 900) if portrait else (520 if design == "2a" else 500)
    title_height = (320 if design == "2b" else 380) if portrait else 200
    title_size, title_lines = _fit_title(params.title, title_width, title_height, 112 if portrait else 76)
    art_size = {
        (True, "2a"): (1080, 500),
        (True, "2b"): (984, 500),
        (False, "2a"): (582, 520),
        (False, "2b"): (590, 532),
    }[(portrait, design)]
    ctx = _base_context(params)
    ctx.update(
        title=params.title,
        subtitle=params.subtitle,
        recurring=params.recurring,
        design=design,
        canvas="portrait" if portrait else "landscape",
        title_font_size=title_size,
        title_lines=title_lines,
        art_src=_prepared_image(params.background_path, art_size, (0.5, 0.62)),
        avatar_crop_src=_prepared_image(params.author_img_path, (180, 180), (0.5, 0.5)),
        author_font_size=34 if portrait else 28,
    )
    html = render_to_string("img_gen/evergreen_space.html", ctx)
    return _render(html, params.width, params.height)


def _test():
    params = SpaceImageParams(
        background_path="tests/img_gen/background.jpg",
        author_img_path="tests/img_gen/me.jpg",
        author_name="Bo",
        title="The Addicted Brain",
        subtitle="Rediscovering Moderation",
        day="Jan 10 @ 3:00am PST",
        time_est="Jan 10 @ 3:00am PST",
        time_pst="Jan 10 @ 3:00am PST",
        width=1080,
        height=1080,
    )
    image = generate_space_image(params)
    image.save_jpeg("tests/img_gen/output.jpg")


if __name__ == "__main__":
    _test()
