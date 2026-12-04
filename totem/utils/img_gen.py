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

EVERGREEN_BACKGROUND_COLORS = {
    "cream": "#f3f1e9",
    "yellow": "#f4dc92",
    "pink": "#d999aa",
}
EVERGREEN_DEFAULT_COLORS = {"2a": "yellow", "2b": "cream"}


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
    background_color: str = ""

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
    square = params.width == params.height
    story = (params.width, params.height) == (1080, 1920)
    portrait = params.height >= params.width
    content_width = layout_content.right - layout_content.left
    square_text_inset = 90 if square else 0
    square_art_inset = 75 if square else 0
    text_width = content_width - 2 * square_text_inset
    title = params.title or params.subtitle
    if square:
        title_height, category_height = 130, 64
        art_width = content_width - 2 * square_art_inset
        title_max_size, category_size_default = 76, 30
    elif portrait:
        title_height, category_height = 220, 64
        art_width = content_width
        title_max_size, category_size_default = 84, 30
    else:
        title_height, category_height = 170, 70
        art_width = 460
        title_max_size, category_size_default = 54, 22
    landscape_text_gutter = 100 if not portrait else 0
    title_width = text_width if portrait else content_width - art_width - 36 - landscape_text_gutter
    category_width = title_width
    if square:
        category_width -= 60
    elif not portrait:
        category_width = min(title_width, 500)
    category = _truncate_to_lines(params.subtitle.upper(), category_width, 2, category_size_default, weight=600)
    category_size, category_lines = _fit_text(
        category, category_width, category_height, category_size_default, weight=600, line_height=1.2
    )
    title_size, title_lines = _fit_text(
        title,
        title_width,
        title_height,
        title_max_size,
        line_height=1.08,
        letter_spacing_em=-0.025,
    )
    title = _wrapped_text(title, title_size, title_width, letter_spacing_em=-0.025)
    category = _wrapped_text(category, category_size, category_width, weight=600)
    author_label = f"with {params.author_name} @ totem.org"
    author_size, author_lines = _fit_text(
        author_label,
        title_width,
        72 if params.width == params.height else 82,
        32,
        weight=500,
        line_height=1.2,
    )
    author_label = _wrapped_text(author_label, author_size, title_width, weight=500)
    schedule = f"{params.day}\n{params.time_pst} · {params.time_est}".strip()
    schedule_size, schedule_lines = _fit_text(
        schedule,
        title_width,
        80 if params.width == params.height else 120,
        32 if portrait else 30,
        line_height=1.2,
    )

    if portrait:
        top_bar_height = round(params.height * 0.008)
        available_height = params.height - top_bar_height - safe_area.top - safe_area.bottom

        text_height = (
            category_size * 1.2 * category_lines
            + title_size * 1.08 * title_lines
            + author_size * 1.2 * author_lines
            + schedule_size * 1.2 * schedule_lines
            + 18
            + 20
            + 10
            + 22
        )
        art_max_height = round(max(180, available_height - text_height - 80))
    else:
        art_max_height = params.height - safe_area.top - safe_area.bottom - 40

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
        background_src=_prepared_image(params.background_path, (art_width, art_max_height), (0.5, 0.5)),
        avatar_src=_prepared_image(params.author_img_path, (128, 128), (0.5, 0.5)),
        canvas="story"
        if story
        else "portrait"
        if params.height > params.width
        else "square"
        if params.height == params.width
        else "landscape",
        title=title,
        title_font_size=title_size,
        title_lines=title_lines,
        title_width=title_width,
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
        art_width=art_width,
        square_text_inset=square_text_inset,
        square_art_inset=square_art_inset,
        landscape_text_gutter=landscape_text_gutter,
        day=_wrapped_text(params.day, schedule_size, title_width),
        schedule_times=_wrapped_text(f"{params.time_pst} · {params.time_est}", schedule_size, title_width),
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


def _wrap_text(text: str, font: ImageFont.FreeTypeFont, width: int, *, letter_spacing_em: float = 0) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines() or [text]:
        line = ""
        for word in paragraph.split():
            word_units = _text_units(word)
            pieces: list[str] = []
            piece = ""
            for unit in word_units:
                if piece and _text_width(piece + unit, font, letter_spacing_em) > width:
                    pieces.append(piece)
                    piece = ""
                piece += unit
            if piece:
                pieces.append(piece)
            for part in pieces:
                candidate = f"{line} {part}".strip()
                if line and _text_width(candidate, font, letter_spacing_em) > width:
                    lines.append(line)
                    line = part
                else:
                    line = candidate
        if line:
            lines.append(line)
    return lines or [""]


def _text_width(text: str, font: ImageFont.FreeTypeFont, letter_spacing_em: float = 0) -> float:
    tracking = font.size * letter_spacing_em * max(0, len(_text_units(text)) - 1)
    return font.getlength(text) + tracking


def _wrapped_text(text: str, size: int, width: int, *, weight: int = 700, letter_spacing_em: float = 0) -> str:
    font_path = os.path.join(_assets_dir(), "static/fonts/Montserrat-VariableFont_wght.ttf")
    font = ImageFont.truetype(font_path, size)
    font.set_variation_by_axes([weight])
    return "\n".join(_wrap_text(text, font, width, letter_spacing_em=letter_spacing_em))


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
    line_height: float = 1.08,
    letter_spacing_em: float = 0,
    min_size: int = 16,
) -> tuple[int, int]:
    font_path = os.path.join(_assets_dir(), "static/fonts/Montserrat-VariableFont_wght.ttf")
    for size in range(max_size, min_size - 1, -1):
        font = ImageFont.truetype(font_path, size)
        font.set_variation_by_axes([weight])
        lines = _wrap_text(text, font, width, letter_spacing_em=letter_spacing_em)
        if len(lines) * size * line_height <= max_height and all(
            _text_width(line, font, letter_spacing_em) <= width for line in lines
        ):
            return size, len(lines)
    font = ImageFont.truetype(font_path, min_size)
    font.set_variation_by_axes([weight])
    return min_size, len(_wrap_text(text, font, width, letter_spacing_em=letter_spacing_em))


def _fit_title(
    title: str,
    width: int,
    max_height: int,
    max_size: int,
    *,
    line_height: float = 1.04,
    letter_spacing_em: float = -0.035,
    min_size: int = 18,
) -> tuple[int, int]:
    font_path = os.path.join(_assets_dir(), "static/fonts/Montserrat-VariableFont_wght.ttf")
    for size in range(max_size, min_size - 1, -1):
        font = ImageFont.truetype(font_path, size)
        font.set_variation_by_axes([700])
        lines = _wrap_text(title, font, width, letter_spacing_em=letter_spacing_em)
        if len(lines) * size * line_height <= max_height and all(
            _text_width(line, font, letter_spacing_em) <= width for line in lines
        ):
            return size, len(lines)
    font = ImageFont.truetype(font_path, min_size)
    font.set_variation_by_axes([700])
    return min_size, len(_wrap_text(title, font, width, letter_spacing_em=letter_spacing_em))


def generate_evergreen_space_image(params: EvergreenSpaceImageParams) -> dynimg.Image:
    story = (params.width, params.height) == (1080, 1920)
    portrait = params.height > params.width and not story
    design = params.design if params.design in ("2a", "2b") else "2a"
    safe_area = safe_area_for(params.width, params.height)
    if story:
        canvas = "story"
        title_width = 950
    elif portrait:
        canvas = "portrait"
        title_width = 960
    else:
        canvas = "landscape"
        title_width = 420
    if story:
        title_height, max_title_size, min_title_size = 300, 102, 44
    elif portrait:
        title_height = 270 if design == "2a" else 220
        max_title_size, min_title_size = 112, 18
    else:
        title_height, max_title_size, min_title_size = 150, 68, 18
    title_size, title_lines = _fit_title(
        params.title, title_width, title_height, max_title_size, min_size=min_title_size
    )

    if story:
        subtitle_width = 950
        author_width = 380 if design == "2a" else 950
        frequency_width = 390 if design == "2a" else 460
        author_font_size = 30
        frequency_font_size = 28 if design == "2a" else 20
        cta_font_size = 26
        subtitle_max_lines = 3
        subtitle_font_size = 32
    elif design == "2a":
        subtitle_width = 960 if portrait else 420
        author_width = 360 if portrait else 420
        frequency_width = 420
        author_font_size = 26 if portrait else 28
        frequency_font_size = 28 if portrait else 26
        cta_font_size = 26 if portrait else 28
        subtitle_max_lines = 3
        subtitle_font_size = 29 if portrait else 24
    else:
        subtitle_width = 960 if portrait else 420
        author_width = 700 if portrait else 370
        frequency_width = 372
        author_font_size = 34 if portrait else 26
        frequency_font_size = 20
        cta_font_size = 28
        subtitle_max_lines = 2 if portrait else 3
        subtitle_font_size = 29 if portrait else 24
    subtitle = _truncate_to_lines(params.subtitle, subtitle_width, subtitle_max_lines, subtitle_font_size, weight=500)
    subtitle = _wrapped_text(subtitle, subtitle_font_size, subtitle_width, weight=500)
    author_label = f"with {params.author_name}"
    if story:
        author_label = _truncate_to_lines(author_label, author_width, 2, author_font_size, weight=600)
    author_size, author_lines = _fit_text(
        author_label, author_width, author_font_size * 2 * 1.15, author_font_size, weight=600, line_height=1.15
    )
    author_label = _truncate_to_lines(author_label, author_width, 2, author_size, weight=600)
    author_label = _wrapped_text(author_label, author_size, author_width, weight=600)
    recurring = (
        _truncate_to_lines(params.recurring, frequency_width, 2, frequency_font_size, weight=700)
        if params.recurring
        else ""
    )

    portrait_heading_top = safe_area.top + 12
    landscape_heading_top = safe_area.top + 18
    # Longer headings extend into the vertical band occupied by carousel arrows.
    landscape_text_left = 168 if title_lines > 2 else 160
    portrait_footer_bottom = safe_area.bottom + 24
    subtitle_lines = len(subtitle.splitlines()) if subtitle else 0
    story_heading_top = safe_area.top
    story_heading_height = title_size * 1.04 * title_lines
    if subtitle:
        story_heading_height += 20 + subtitle_font_size * 1.28 * subtitle_lines
    if design == "2b":
        story_heading_height += 18 + author_size * 1.15 * author_lines
    story_footer_height = 104 if design == "2a" else 84
    story_footer_top = round(story_heading_top + story_heading_height + 24)
    story_art_top = round(story_footer_top + story_footer_height + 24)
    if story:
        art_size = (1080 if design == "2a" else 950, params.height - story_art_top)
    elif portrait:
        art_size = (1080, 500) if design == "2a" else (984, 500)
    else:
        art_size = (630, 640) if design == "2a" else (590, 532)
    landscape_footer_top = round(
        landscape_heading_top
        + title_size * 1.04 * title_lines
        + (20 + subtitle_font_size * 1.28 * subtitle_lines if subtitle else 0)
        + 8
    )
    if story and design == "2b":
        name_first_art_top = story_art_top
    elif portrait and design == "2b":
        heading_height = title_size * 1.04 * title_lines
        if subtitle:
            heading_height += 20 + subtitle_font_size * 1.28 * subtitle_lines
        heading_height += 18 + author_size * 1.15 * author_lines
        name_first_art_top = round(portrait_heading_top + heading_height + 28)
    else:
        name_first_art_top = 0

    ctx = _base_context(params)
    ctx.update(
        **safe_area.template_context(),
        portrait_heading_top=portrait_heading_top,
        landscape_heading_top=landscape_heading_top,
        landscape_footer_top=landscape_footer_top,
        landscape_text_left=landscape_text_left,
        story_heading_top=story_heading_top,
        story_art_top=story_art_top,
        story_art_height=art_size[1],
        story_footer_top=story_footer_top,
        story_footer_height=story_footer_height,
        portrait_footer_bottom=portrait_footer_bottom,
        name_first_art_top=name_first_art_top,
        landscape_art_left=650,
        title=_wrapped_text(params.title, title_size, title_width, letter_spacing_em=-0.035),
        subtitle=subtitle,
        subtitle_font_size=subtitle_font_size,
        recurring=recurring,
        author_name=author_label,
        design=design,
        canvas=canvas,
        portrait=portrait,
        story=story,
        background_color=EVERGREEN_BACKGROUND_COLORS.get(
            params.background_color, EVERGREEN_BACKGROUND_COLORS[EVERGREEN_DEFAULT_COLORS[design]]
        ),
        title_font_size=title_size,
        title_lines=title_lines,
        title_width=title_width,
        title_height=title_height,
        art_src=_prepared_image(params.background_path, art_size, (0.5, 0.62)),
        avatar_crop_src=_prepared_image(params.author_img_path, (180, 180), (0.5, 0.5)),
        author_font_size=author_size,
        frequency_font_size=frequency_font_size,
        cta_font_size=cta_font_size,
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
