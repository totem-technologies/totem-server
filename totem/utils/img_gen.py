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
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any

import dynimg
import requests
from django.conf import settings
from django.template.loader import render_to_string
from PIL import Image, ImageFont, ImageOps
from typing_extensions import override

from .evergreen_safe_areas import safe_area_for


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
    safe_area = safe_area_for(params.width, params.height)
    layout_content = safe_area.layout_content
    portrait = params.height >= params.width
    content_width = layout_content.right - layout_content.left
    square_text_inset = 75 if params.width == params.height else 0
    text_width = content_width - 2 * square_text_inset
    title = params.title or params.subtitle
    if portrait:
        title_height = 130 if params.width == params.height else 220
        title_size, title_lines = _fit_text(
            title, text_width, title_height, 76 if params.width == params.height else 84
        )
        art_max_height = 420 if params.width == params.height else 500
        category_height = 64
    else:
        title_height = 170
        title_size, title_lines = _fit_text(title, 420, title_height, 54)
        art_max_height = 320
        category_height = 70
    category_width = text_width if portrait else 420
    category = _truncate_to_lines(params.subtitle.upper(), category_width, 2, 30 if portrait else 22, weight=600)
    category_size, category_lines = _fit_text(
        category, category_width, category_height, 30 if portrait else 22, weight=600
    )
    author_label = f"with {params.author_name} @ totem.org"
    author_size, author_lines = _fit_text(
        author_label, text_width if portrait else 420, 72 if params.width == params.height else 82, 32, weight=500
    )
    if params.width == params.height and (title_lines > 2 or author_lines > 2):
        art_max_height = 340
    elif params.height > params.width and (title_lines > 3 or author_lines > 3):
        art_max_height = 440

    schedule = f"{params.day} {params.time_pst} · {params.time_est}".strip()
    schedule_size, schedule_lines = _fit_text(
        schedule,
        text_width if portrait else 420,
        80 if params.width == params.height else 100,
        30 if portrait else 26,
    )

    safe_context = safe_area.template_context()
    safe_context.update(
        safe_left=layout_content.left,
        safe_top=layout_content.top,
        safe_right=params.width - layout_content.right,
        safe_bottom=params.height - layout_content.bottom,
    )
    ctx = _base_context(params)
    ctx.update(
        **safe_context,
        background_src=_prepared_image(
            params.background_path, (content_width if portrait else 440, art_max_height), (0.5, 0.5), crop=False
        ),
        avatar_src=_prepared_image(params.author_img_path, (128, 128), (0.5, 0.5)),
        canvas="portrait"
        if params.height > params.width
        else "square"
        if params.height == params.width
        else "landscape",
        title=title,
        title_font_size=title_size,
        title_lines=title_lines,
        title_width=text_width if portrait else 420,
        title_height=title_height,
        subtitle=category,
        category_font_size=category_size,
        category_lines=category_lines,
        author_font_size=author_size,
        author_lines=author_lines,
        author_label=author_label,
        schedule_font_size=schedule_size,
        schedule_lines=schedule_lines,
        art_max_height=art_max_height,
        art_width=content_width if portrait else 440,
        square_text_inset=square_text_inset,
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


def _prepared_image(
    path: str,
    size: tuple[int, int],
    focal_point: tuple[float, float],
    *,
    crop: bool = True,
) -> str:
    """Return a center/focal-point crop as a data URL without changing its aspect ratio."""
    try:
        if path.startswith(("http://", "https://")):
            response = requests.get(path, timeout=10)
            response.raise_for_status()
            source = io.BytesIO(response.content)
        else:
            source = path
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            if crop:
                image = ImageOps.fit(image, size, method=Image.Resampling.LANCZOS, centering=focal_point)
            else:
                image.thumbnail(size, Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=90)
    except (OSError, ValueError, Image.DecompressionBombError, requests.RequestException):
        return ""
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _text_units(text: str) -> list[str]:
    units: list[str] = []
    join_next = False
    for character in text:
        if character == "\u200d" and units:
            units[-1] += character
            join_next = True
        elif units and (unicodedata.combining(character) or character in ("\ufe0e", "\ufe0f") or join_next):
            units[-1] += character
            join_next = False
        else:
            units.append(character)
            join_next = False
    return units


def _wrap_text(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or [text]:
        line = ""
        for word in paragraph.split():
            word_units = _text_units(word)
            pieces: list[str] = []
            piece = ""
            for unit in word_units:
                if piece and font.getlength(piece + unit) > width:
                    pieces.append(piece)
                    piece = ""
                piece += unit
            if piece:
                pieces.append(piece)
            for part in pieces:
                candidate = f"{line} {part}".strip()
                if line and font.getlength(candidate) > width:
                    lines.append(line)
                    line = part
                else:
                    line = candidate
        if line:
            lines.append(line)
    return lines or [""]


def _truncate_to_lines(text: str, width: int, max_lines: int, size: int, *, weight: int = 700) -> str:
    font_path = os.path.join(_assets_dir(), "static/fonts/Montserrat-VariableFont_wght.ttf")
    font = ImageFont.truetype(font_path, size)
    font.set_variation_by_axes([weight])
    original = text.strip()
    units = _text_units(original)
    if len(_wrap_text(original, font, width)) <= max_lines:
        return original
    while units and len(_wrap_text("".join(units).rstrip() + "…", font, width)) > max_lines:
        units.pop()
    return "".join(units).rstrip(" .…") + "…"


def _fit_text(
    text: str,
    width: int,
    max_height: int,
    max_size: int,
    *,
    weight: int = 700,
) -> tuple[int, int]:
    font_path = os.path.join(_assets_dir(), "static/fonts/Montserrat-VariableFont_wght.ttf")
    for size in range(max_size, 15, -1):
        font = ImageFont.truetype(font_path, size)
        font.set_variation_by_axes([weight])
        lines = _wrap_text(text, font, width)
        bounds = font.getbbox("Ag")
        line_height = bounds[3] - bounds[1]
        if len(lines) * line_height * 1.08 <= max_height:
            return size, len(lines)
    font = ImageFont.truetype(font_path, 16)
    font.set_variation_by_axes([weight])
    return 16, len(_wrap_text(text, font, width))


def _fit_title(title: str, width: int, max_height: int, max_size: int) -> tuple[int, int]:
    font_path = os.path.join(_assets_dir(), "static/fonts/Montserrat-VariableFont_wght.ttf")
    for size in range(max_size, 17, -1):
        font = ImageFont.truetype(font_path, size)
        font.set_variation_by_axes([700])
        lines = _wrap_text(title, font, width)
        bounds = font.getbbox("Ag")
        line_height = bounds[3] - bounds[1]
        if len(lines) * line_height * 1.08 <= max_height:
            return size, len(lines)
    font = ImageFont.truetype(font_path, 18)
    font.set_variation_by_axes([700])
    return 18, len(_wrap_text(title, font, width))


def generate_evergreen_space_image(params: EvergreenSpaceImageParams) -> dynimg.Image:
    portrait = params.height > params.width
    design = params.design if params.design in ("2a", "2b") else "2a"
    safe_area = safe_area_for(params.width, params.height)
    title_width = 720 if portrait else 410
    title_height = (270 if design == "2a" else 220) if portrait else 170
    title_size, title_lines = _fit_title(params.title, title_width, title_height, 112 if portrait else 68)
    art_size = {
        (True, "2a"): (1080, 500),
        (True, "2b"): (984, 500),
        (False, "2a"): (630, 640),
        (False, "2b"): (590, 532),
    }[(portrait, design)]
    ctx = _base_context(params)
    ctx.update(
        **safe_area.template_context(),
        title=params.title,
        subtitle=params.subtitle,
        recurring=params.recurring,
        design=design,
        canvas="portrait" if portrait else "landscape",
        portrait=portrait,
        title_font_size=title_size,
        title_lines=title_lines,
        title_width=title_width,
        title_height=title_height,
        subtitle_limit=120 if portrait else 40,
        author_limit=55 if portrait else 30,
        recurrence_limit=35 if portrait else 24,
        art_src=_prepared_image(params.background_path, art_size, (0.5, 0.62)),
        avatar_crop_src=_prepared_image(params.author_img_path, (180, 180), (0.5, 0.5)),
        author_font_size=34 if portrait else 23,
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
