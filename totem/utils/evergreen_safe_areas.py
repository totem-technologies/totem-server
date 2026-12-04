from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    def intersects(self, other: Rect) -> bool:
        return (
            self.left < other.right and other.left < self.right and self.top < other.bottom and other.top < self.bottom
        )


@dataclass(frozen=True)
class CardSafeArea:
    """Canvas composition margins and aspect-ratio crops for a card format."""

    width: int
    height: int
    left: int
    top: int
    right: int
    bottom: int
    crop_ratios: tuple[float, ...]

    @property
    def content(self) -> Rect:
        return Rect(self.left, self.top, self.width - self.right, self.height - self.bottom)

    @property
    def layout_content(self) -> Rect:
        return self.content

    def display_rect(self, display_width: int, display_height: int) -> tuple[int, int, int, int]:
        """Return the composition margins scaled to a displayed-card size."""
        content = self.content
        scale_x = display_width / self.width
        scale_y = display_height / self.height
        return (
            round(content.left * scale_x),
            round(content.top * scale_y),
            round(content.right * scale_x),
            round(content.bottom * scale_y),
        )

    def crop_rect(self, aspect_ratio: float) -> Rect:
        """Centered crop bounds, where aspect_ratio is width / height."""
        canvas_ratio = self.width / self.height
        if aspect_ratio <= 0:
            raise ValueError("Crop aspect ratio must be positive")
        if aspect_ratio < canvas_ratio:
            crop_width = round(self.height * aspect_ratio)
            left = (self.width - crop_width) // 2
            return Rect(left, 0, left + crop_width, self.height)
        crop_height = round(self.width / aspect_ratio)
        top = (self.height - crop_height) // 2
        return Rect(0, top, self.width, top + crop_height)

    def overlay_regions(
        self, display_width: int, display_height: int, presentation: str = "carousel"
    ) -> dict[str, Rect]:
        """Model one feed presentation using fixed display-pixel control sizes."""
        edge = 10
        if presentation == "carousel":
            arrow = 36
            center_y = display_height // 2
            return {
                "media_badge": Rect(edge, edge, edge + 56, edge + 28),
                "carousel_counter": Rect(display_width - edge - 52, edge, display_width - edge, edge + 28),
                "carousel_left": Rect(edge, center_y - arrow // 2, edge + arrow, center_y + arrow // 2),
                "carousel_right": Rect(
                    display_width - edge - arrow,
                    center_y - arrow // 2,
                    display_width - edge,
                    center_y + arrow // 2,
                ),
                "progress_indicator": Rect(
                    display_width // 2 - 36, display_height - 5, display_width // 2 + 36, display_height - 1
                ),
            }
        if presentation == "feed":
            icon = 32
            bottom = display_height - edge - icon
            return {
                "media_badge": Rect(edge, edge, edge + 56, edge + 28),
                "people_tag": Rect(edge, bottom, edge + icon, bottom + icon),
                "audio_control": Rect(display_width - edge - icon, bottom, display_width - edge, bottom + icon),
            }
        if presentation == "profile":
            icon = 20
            return {"pinned_indicator": Rect(display_width - edge - icon, edge, display_width - edge, edge + icon)}
        raise ValueError(f"Unsupported feed presentation: {presentation}")

    def template_context(self) -> dict[str, int]:
        return {
            "safe_left": self.left,
            "safe_top": self.top,
            "safe_right": self.right,
            "safe_bottom": self.bottom,
            "edge_bottom": self.bottom,
            "corner_width": self.left,
            "corner_height": self.top,
        }


CARD_SAFE_AREAS = {
    (1080, 1080): CardSafeArea(1080, 1080, left=60, top=120, right=60, bottom=120, crop_ratios=(0.75, 1.0)),
    (1080, 1350): CardSafeArea(1080, 1350, left=60, top=120, right=60, bottom=120, crop_ratios=(0.75, 1.0)),
    (1280, 640): CardSafeArea(1280, 640, left=60, top=120, right=60, bottom=120, crop_ratios=(1.91,)),
}

# Story is described separately from feed formats; image generation does not
# currently expose Story exports.
STORY_SAFE_AREA = CardSafeArea(1080, 1920, left=60, top=180, right=60, bottom=260, crop_ratios=(9 / 16,))


def safe_area_for(width: int, height: int) -> CardSafeArea:
    try:
        return CARD_SAFE_AREAS[(width, height)]
    except KeyError as error:
        raise ValueError(f"Unsupported social card dimensions: {width}x{height}") from error
