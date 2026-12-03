from dataclasses import dataclass


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int


@dataclass(frozen=True)
class CardSafeArea:
    width: int
    height: int
    left: int
    top: int
    right: int
    bottom: int
    corner_width: int = 60
    corner_height: int = 120
    carousel_width: int = 60
    carousel_height: int = 120

    @property
    def content(self) -> Rect:
        return Rect(
            max(self.left, self.corner_width),
            max(self.top, self.corner_height),
            self.width - max(self.right, self.corner_width),
            self.height - max(self.bottom, self.corner_height),
        )

    @property
    def layout_content(self) -> Rect:
        """Use canvas margins when a component is already outside corner exclusions."""
        return Rect(self.left, self.top, self.width - self.right, self.height - self.bottom)

    def display_rect(self, display_width: int, display_height: int) -> tuple[int, int, int, int]:
        content = self.content
        scale_x = display_width / self.width
        scale_y = display_height / self.height
        return (
            round(content.left * scale_x),
            round(content.top * scale_y),
            round(content.right * scale_x),
            round(content.bottom * scale_y),
        )

    def overlay_regions(self, display_width: int, display_height: int) -> dict[str, Rect]:
        scale_x = display_width / self.width
        scale_y = display_height / self.height

        def scaled(rect: Rect) -> Rect:
            return Rect(
                round(rect.left * scale_x),
                round(rect.top * scale_y),
                round(rect.right * scale_x),
                round(rect.bottom * scale_y),
            )

        return {
            "top_left": scaled(Rect(0, 0, self.corner_width, self.corner_height)),
            "top_right": scaled(Rect(self.width - self.corner_width, 0, self.width, self.corner_height)),
            "bottom_left": scaled(Rect(0, self.height - self.corner_height, self.corner_width, self.height)),
            "bottom_right": scaled(
                Rect(self.width - self.corner_width, self.height - self.corner_height, self.width, self.height)
            ),
            "carousel_left": scaled(
                Rect(
                    0,
                    (self.height - self.carousel_height) // 2,
                    self.carousel_width,
                    (self.height + self.carousel_height) // 2,
                )
            ),
            "carousel_right": scaled(
                Rect(
                    self.width - self.carousel_width,
                    (self.height - self.carousel_height) // 2,
                    self.width,
                    (self.height + self.carousel_height) // 2,
                )
            ),
        }

    def template_context(self) -> dict[str, int]:
        content = self.content
        return {
            "safe_left": content.left,
            "safe_top": content.top,
            "safe_right": self.width - content.right,
            "safe_bottom": self.height - content.bottom,
            "edge_bottom": self.bottom,
            "corner_width": self.corner_width,
            "corner_height": self.corner_height,
        }


CARD_SAFE_AREAS = {
    (1080, 1080): CardSafeArea(1080, 1080, left=60, top=120, right=60, bottom=120),
    (1080, 1350): CardSafeArea(1080, 1350, left=60, top=120, right=60, bottom=120),
    (1280, 640): CardSafeArea(1280, 640, left=60, top=120, right=60, bottom=120),
}


def safe_area_for(width: int, height: int) -> CardSafeArea:
    try:
        return CARD_SAFE_AREAS[(width, height)]
    except KeyError as error:
        raise ValueError(f"Unsupported social card dimensions: {width}x{height}") from error
