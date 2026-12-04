"""Developer-only layout probes using the production dynimg templates and renderer."""

from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw, ImageOps

from totem.utils import img_gen
from totem.utils.evergreen_safe_areas import safe_area_for

MASKS = {
    "title": "rgb(255, 0, 255)",
    "subtitle": "rgb(0, 255, 255)",
    "keeper": "rgb(0, 255, 0)",
    "schedule": "rgb(255, 128, 0)",
    "frequency": "rgb(255, 255, 0)",
    "cta": "rgb(0, 128, 255)",
    "photo": "rgb(128, 0, 128)",
}


def _debug_css(params: img_gen.SpaceImageParams | img_gen.EvergreenSpaceImageParams) -> str:
    selectors = {
        "title": ".session-card .title" if isinstance(params, img_gen.SpaceImageParams) else ".title",
        "subtitle": ".session-card .category" if isinstance(params, img_gen.SpaceImageParams) else ".subtitle",
        "keeper": ".session-card .author-line" if isinstance(params, img_gen.SpaceImageParams) else ".byline",
        "schedule": ".session-card .schedule-day, .session-card .schedule-times",
        "frequency": ".frequency",
        "cta": ".cta",
    }
    css = "".join(
        f"{selectors[name]} {{ color: {color} !important; }}"
        for name, color in MASKS.items()
        if name != "photo" and selectors[name]
    )
    return css


def _measure(image: Image.Image, color: str, tolerance: int = 25) -> tuple[int, int, int, int] | None:
    rgb = tuple(int(component.strip()) for component in color[4:-1].split(","))
    channels = image.convert("RGB").split()
    mask = Image.new("L", image.size, 255)
    for channel, value in zip(channels, rgb, strict=True):
        difference = ImageChops.difference(channel, Image.new("L", image.size, value))
        mask = ImageChops.multiply(mask, difference.point(lambda pixel: 255 if pixel <= tolerance else 0))
    return mask.getbbox()


def _params() -> list[tuple[str, img_gen.SpaceImageParams | img_gen.EvergreenSpaceImageParams]]:
    assets = Path(__file__).parent / "img_gen"
    session_values = {
        "background_path": str(assets / "background.jpg"),
        "author_img_path": str(assets / "me.jpg"),
        "author_name": "Zoë Keeper 李",
        "title": "Helping the Helpers: Finding Support",
        "subtitle": "A welcoming community for people who care for others",
        "day": "Monday, June 15",
        "time_pst": "7:00 pm PT",
        "time_est": "10:00 pm ET",
    }
    evergreen_values = {
        "background_path": str(assets / "background.jpg"),
        "author_img_path": str(assets / "me.jpg"),
        "author_name": "Zoë Keeper 李",
        "title": "Helping the Helpers",
        "subtitle": "The weight of the world feels lighter when we hold it together.",
        "recurring": "Once a month",
    }
    project_assets = Path(img_gen._assets_dir())
    evergreen_variants = {
        "brief-copy": {
            **evergreen_values,
            "author_name": "Kai",
            "title": "Care",
            "subtitle": "A place to connect.",
            "recurring": "Weekly",
        },
        "long-copy": {
            **evergreen_values,
            "background_path": str(project_assets / "static/images/spaces/test-background.jpg"),
            "author_name": "A Keeper Supporting Many Communities",
            "title": "Finding Connection and Mutual Support Through Difficult Life Transitions",
            "subtitle": "A welcoming space for people who support family, friends, and neighbors through difficult seasons. "
            * 3,
            "recurring": "Every other Thursday evening and alternating holiday weeks",
        },
        "gentle-reset": {
            **evergreen_values,
            "background_path": str(project_assets / "static/images/spaces/default-bg.jpg"),
            "author_name": "Maya Chen",
            "title": "A Gentle Reset",
            "subtitle": "A quiet place to pause, connect, and begin again.",
            "recurring": "Weekly",
        },
        "caregivers": {
            **evergreen_values,
            "background_path": str(project_assets / "static/images/spaces/test-background.jpg"),
            "author_name": "Priya Menon, LCSW",
            "title": "Caregivers Supporting Caregivers",
            "subtitle": "A welcoming space for people who support family, friends, and neighbors through difficult seasons.",
            "recurring": "Every other Thursday evening",
        },
        "steady-ground": {
            **evergreen_values,
            "background_path": str(project_assets / "static/images/spaces/default-bg.jpg"),
            "author_img_path": "missing-profile.jpg",
            "author_name": "A Keeper With a Long Community Name",
            "title": "Finding Steady Ground After a Major Life Change",
            "subtitle": "Support and understanding while everything is changing.",
            "recurring": "Twice a month",
        },
    }
    short_session_values = {
        **session_values,
        "title": "",
        "subtitle": "A place to connect",
        "day": "Tuesday, July 7",
        "time_pst": "6:00 pm PT",
        "time_est": "9:00 pm ET",
    }
    long_session_values = {
        **session_values,
        "background_path": "missing-artwork.jpg",
        "author_img_path": "missing-profile.jpg",
        "author_name": "A Keeper With a Deliberately Long Display Name " * 3,
        "title": "A session title with many words and a deliberately long unbroken word " + "Extraordinary" * 8,
        "subtitle": "A long Space subtitle for people who want to care for others together " * 5,
        "day": "Monday, December 31, 2026",
        "time_pst": "11:30 pm PST",
        "time_est": "2:30 am EST the next day",
    }
    params: list[tuple[str, img_gen.SpaceImageParams | img_gen.EvergreenSpaceImageParams]] = []
    for name, (width, height) in (
        ("square", (1080, 1080)),
        ("portrait", (1080, 1350)),
        ("landscape", (1280, 640)),
        ("story", (1080, 1920)),
    ):
        params.append((f"session-{name}", img_gen.SpaceImageParams(**session_values, width=width, height=height)))
        params.append(
            (f"session-short-{name}", img_gen.SpaceImageParams(**short_session_values, width=width, height=height))
        )
        params.append(
            (f"session-long-{name}", img_gen.SpaceImageParams(**long_session_values, width=width, height=height))
        )
    story_variants = {
        **evergreen_variants,
        "long-missing": {
            **evergreen_values,
            "background_path": "missing-artwork.jpg",
            "author_img_path": "missing-profile.jpg",
            "author_name": "A Keeper Name for a Very Long Story Card " * 2,
            "title": "A very long Space name for a supportive community through difficult life transitions",
            "subtitle": "A welcoming place for people supporting one another through complicated seasons. " * 8,
            "recurring": "Every other Thursday evening and alternating holiday weeks",
        },
        "optional-content": {**evergreen_values, "subtitle": "", "recurring": ""},
    }
    for design in ("2a", "2b"):
        for color in img_gen.EVERGREEN_BACKGROUND_COLORS:
            params.append(
                (
                    f"evergreen-{design}-story-{color}",
                    img_gen.EvergreenSpaceImageParams(
                        **evergreen_values, width=1080, height=1920, design=design, background_color=color
                    ),
                )
            )
        for variant, values in story_variants.items():
            params.append(
                (
                    f"evergreen-{design}-story-{variant}",
                    img_gen.EvergreenSpaceImageParams(**values, width=1080, height=1920, design=design),
                )
            )
        for name, (width, height) in (("portrait", (1080, 1350)), ("landscape", (1280, 640))):
            params.append(
                (
                    f"evergreen-{design}-{name}",
                    img_gen.EvergreenSpaceImageParams(**evergreen_values, width=width, height=height, design=design),
                )
            )
            for variant, values in evergreen_variants.items():
                params.append(
                    (
                        f"evergreen-{design}-{name}-{variant}",
                        img_gen.EvergreenSpaceImageParams(**values, width=width, height=height, design=design),
                    )
                )
    return params


def _render(
    params: img_gen.SpaceImageParams | img_gen.EvergreenSpaceImageParams,
    debug: bool,
    photo_color: tuple[int, int, int] = (128, 0, 128),
) -> Image.Image:
    render = (
        img_gen.generate_space_image
        if isinstance(params, img_gen.SpaceImageParams)
        else img_gen.generate_evergreen_space_image
    )
    if debug:
        production_render = img_gen._render

        def instrumented(html: str, width: int, height: int):
            marker = Image.new("RGB", (8, 8), photo_color)
            marker_data = io.BytesIO()
            marker.save(marker_data, format="PNG")
            marker_src = f"data:image/png;base64,{base64.b64encode(marker_data.getvalue()).decode('ascii')}"
            html = html.replace("</style>", f"{_debug_css(params)}</style>")
            html = re.sub(
                r'(<img\b[^>]*class="(?:avatar-overlay|avatar)"[^>]*src=")[^"]*(")',
                rf"\g<1>{marker_src}\g<2>",
                html,
            )
            return production_render(html, width, height)

        with patch.object(img_gen, "_render", side_effect=instrumented):
            generated = render(params)
    else:
        generated = render(params)
    return Image.open(io.BytesIO(generated.to_jpeg())).convert("RGB")


def inspect_layout(
    params: img_gen.SpaceImageParams | img_gen.EvergreenSpaceImageParams,
    original: Image.Image | None = None,
) -> tuple[Image.Image, dict[str, tuple[int, int, int, int] | None], dict[str, list[str]]]:
    if original is None:
        original = _render(params, debug=False)
    photo_color = (128, 0, 128)
    image = _render(params, debug=True, photo_color=photo_color)
    bounds = {
        name: _measure(image, f"rgb{photo_color}" if name == "photo" else color, tolerance=25)
        for name, color in MASKS.items()
    }
    display_width = 360
    display_height = round(display_width * params.height / params.width)
    scale_x, scale_y = display_width / params.width, display_height / params.height
    safe_area = safe_area_for(params.width, params.height)
    collisions: dict[str, list[str]] = {}
    presentations = ("story",) if (params.width, params.height) == (1080, 1920) else ("carousel", "feed", "profile")
    for name, bound in bounds.items():
        if bound is None:
            continue
        left, top, right, bottom = bound
        displayed = type(safe_area.content)(
            round(left * scale_x), round(top * scale_y), round(right * scale_x), round(bottom * scale_y)
        )
        if presentations == ("story",):
            content = safe_area.content
            display_content = type(content)(
                round(content.left * scale_x),
                round(content.top * scale_y),
                round(content.right * scale_x),
                round(content.bottom * scale_y),
            )
            if (
                displayed.left < display_content.left
                or displayed.top < display_content.top
                or displayed.right > display_content.right
                or displayed.bottom > display_content.bottom
            ):
                collisions[f"story-safe:{name}"] = ["content outside essential-content region"]
        for presentation in presentations:
            overlays = safe_area.overlay_regions(display_width, display_height, presentation)
            hits = [overlay for overlay, region in overlays.items() if displayed.intersects(region)]
            if hits:
                collisions[f"{presentation}:{name}"] = hits
        for ratio in safe_area.crop_ratios:
            crop = safe_area.crop_rect(ratio)
            if left < crop.left or top < crop.top or right > crop.right or bottom > crop.bottom:
                collisions[f"crop-{ratio}:{name}"] = ["content outside crop"]
    return image, bounds, collisions


def _preview(image: Image.Image, name: str, presentation: str) -> Image.Image:
    display_size = (360, round(360 * image.height / image.width))
    preview = ImageOps.fit(image, display_size, method=Image.Resampling.LANCZOS)
    safe = safe_area_for(*image.size)
    draw = ImageDraw.Draw(preview, "RGBA")
    content = safe.display_rect(*display_size)
    draw.rectangle(content, outline=(20, 160, 100, 230), width=2)
    for rect in safe.overlay_regions(display_size[0], display_size[1], presentation).values():
        draw.rectangle(
            (rect.left, rect.top, rect.right, rect.bottom), fill=(230, 30, 40, 70), outline=(220, 20, 30, 180)
        )
    return preview


def generate(output_dir: str | Path) -> Path:
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    tiles: list[tuple[str, Image.Image]] = []
    bounds_report: dict[str, dict[str, tuple[int, int, int, int] | None]] = {}
    for name, params in _params():
        original = _render(params, debug=False)
        original.save(output / f"{name}.jpg", quality=92)
        instrumented, bounds, collisions = inspect_layout(params, original)
        instrumented.save(output / f"{name}-instrumented.jpg", quality=95)
        text_bounds = {key: value for key, value in bounds.items() if value and key != "photo"}
        overlap_pairs = []
        for index, (first, first_box) in enumerate(text_bounds.items()):
            for second, second_box in list(text_bounds.items())[index + 1 :]:
                if (
                    first_box[0] < second_box[2]
                    and second_box[0] < first_box[2]
                    and first_box[1] < second_box[3]
                    and second_box[1] < first_box[3]
                ):
                    overlap_pairs.append([first, second])
        bounds_report[name] = {
            "bounds": bounds,
            "overlay_collisions": collisions,
            "content_overlaps": overlap_pairs,
        }
        presentations = ("story",) if (params.width, params.height) == (1080, 1920) else ("carousel", "feed", "profile")
        for presentation in presentations:
            _preview(original, name, presentation).save(output / f"{name}-{presentation}-overlay.jpg", quality=92)
        tiles.append((name, _preview(original, name, presentations[0])))
        if params.height >= params.width and (params.width, params.height) != (1080, 1920):
            for ratio, label, size in ((0.75, "3x4", (300, 400)), (1.0, "square", (300, 300))):
                crop = safe_area_for(params.width, params.height).crop_rect(ratio)
                original.crop((crop.left, crop.top, crop.right, crop.bottom)).resize(size).save(
                    output / f"{name}-{label}-crop.jpg", quality=90
                )
        elif params.width / params.height > 1.91:
            crop = safe_area_for(params.width, params.height).crop_rect(1.91)
            original.crop((crop.left, crop.top, crop.right, crop.bottom)).resize((400, 209)).save(
                output / f"{name}-1.91-crop.jpg", quality=90
            )
    (output / "element-bounds.json").write_text(json.dumps(bounds_report, indent=2))
    columns, tile_w, tile_h = 3, 400, 500
    sheet = Image.new("RGB", (columns * tile_w, ((len(tiles) + columns - 1) // columns) * tile_h), "#f3f1e9")
    draw = ImageDraw.Draw(sheet)
    for index, (name, preview) in enumerate(tiles):
        preview.thumbnail((tile_w - 16, tile_h - 36))
        x, y = index % columns * tile_w, index // columns * tile_h
        draw.text((x + 8, y + 6), name, fill="#262f37")
        sheet.paste(preview, (x + (tile_w - preview.width) // 2, y + 28))
    path = output / "contact-sheet.jpg"
    sheet.save(path, quality=92)
    return path
