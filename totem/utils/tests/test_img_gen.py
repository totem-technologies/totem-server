from django.utils import translation

from totem.utils import img_gen


def test_cache_key():
    params = img_gen.SpaceImageParams(
        background_path="tests/img_gen/background.jpg",
        author_img_path="tests/img_gen/me.jpg",
        author_name="Bo",
        title="The Addicted Brain",
        subtitle="Rediscovering Moderation",
        day="Jan 10 @ 3:00am PST",
        time_est="10:00 pm EST",
        time_pst="10:00 pm PST",
        width=1080,
        height=1080,
        # width=1024,
        # height=512,
    )
    gold = "902706648490049909"
    assert params.__hash__() == params.__hash__()
    assert gold in str(params.__hash__())
    params.width = 200
    assert gold not in str(params.__hash__())


def test_evergreen_html_uses_safe_layout_and_fitted_title_for_each_canvas(monkeypatch):
    rendered = {}

    def capture(template, context):
        rendered.clear()
        rendered.update(context)
        return ""

    monkeypatch.setattr(img_gen, "render_to_string", capture)
    monkeypatch.setattr(img_gen, "_render", lambda *args: None)
    for design in ("2a", "2b"):
        for width, height, canvas, expected_safe in (
            (1080, 1350, "portrait", (60, 120, 60, 120)),
            (1280, 640, "landscape", (60, 120, 60, 120)),
        ):
            params = img_gen.EvergreenSpaceImageParams(
                background_path="background.jpg",
                author_img_path="avatar.jpg",
                author_name="Keeper Name",
                title="A long space name " * 12,
                subtitle="A subtitle",
                recurring="Once a month",
                width=width,
                height=height,
                design=design,
            )
            img_gen.generate_evergreen_space_image(params)
            assert rendered["title"] == params.title
            assert rendered["canvas"] == canvas
            assert rendered["title_font_size"] >= 18
            assert rendered["title_lines"] > 1
            assert (
                rendered["safe_left"],
                rendered["safe_top"],
                rendered["safe_right"],
                rendered["safe_bottom"],
            ) == expected_safe
            assert rendered["title_width"] == (720 if canvas == "portrait" else 410)


def test_name_first_portrait_frequency_chip_aligns_with_safe_content_edge(monkeypatch):
    captured = {}

    def capture(html, width, height):
        captured["html"] = html
        return None

    monkeypatch.setattr(img_gen, "_render", capture)
    params = img_gen.EvergreenSpaceImageParams(
        background_path="missing-artwork.jpg",
        author_img_path="missing-profile.jpg",
        author_name="Keeper",
        title="Helping the Helpers",
        subtitle="A supportive space",
        recurring="Once a month",
        width=1080,
        height=1350,
        design="2b",
    )

    img_gen.generate_evergreen_space_image(params)

    assert ".portrait.name-first .frequency { left: 60px; }" in captured["html"]


def test_evergreen_art_preparation_crops_to_canvas_without_stretching(tmp_path):
    import base64
    import io
    import os

    from PIL import Image

    folder_path = os.path.dirname(os.path.realpath(__file__))
    prepared = img_gen._prepared_image(f"{folder_path}/img_gen/background.jpg", (500, 300), (0.5, 0.6))
    encoded = base64.b64decode(prepared.split(",", 1)[1])
    with Image.open(io.BytesIO(encoded)) as image:
        assert image.size == (500, 300)
    prepared_contain = img_gen._prepared_image(
        f"{folder_path}/img_gen/background.jpg", (500, 300), (0.5, 0.5), crop=False
    )
    contained = base64.b64decode(prepared_contain.split(",", 1)[1])
    with Image.open(io.BytesIO(contained)) as image, Image.open(f"{folder_path}/img_gen/background.jpg") as source:
        assert image.size[0] <= 500
        assert image.size[1] <= 300
        assert abs(image.width / image.height - source.width / source.height) < 0.01
    assert img_gen._prepared_image("missing-artwork.jpg", (500, 300), (0.5, 0.5)) == ""
    extreme = tmp_path / "extreme-art.jpg"
    Image.new("RGB", (160, 1000), "#987aa5").save(extreme)
    extreme_data = img_gen._prepared_image(str(extreme), (440, 320), (0.5, 0.5), crop=False)
    with Image.open(io.BytesIO(base64.b64decode(extreme_data.split(",", 1)[1]))) as image:
        assert abs(image.width / image.height - 0.16) < 0.005

    corrupt = tmp_path / "corrupt-art.jpg"
    corrupt.write_bytes(b"not an image")
    assert img_gen._prepared_image(str(corrupt), (500, 300), (0.5, 0.5)) == ""


def test_evergreen_generated_jpegs_use_requested_canvas_sizes():
    import io
    import os
    from pathlib import Path

    from PIL import Image

    folder_path = os.path.dirname(os.path.realpath(__file__))
    for design in ("2a", "2b"):
        for width, height in ((1080, 1350), (1280, 640)):
            params = img_gen.EvergreenSpaceImageParams(
                background_path=f"{folder_path}/img_gen/background.jpg",
                author_img_path=f"{folder_path}/img_gen/me.jpg",
                author_name="Heather",
                title="Helping the Helpers",
                subtitle="The weight of the world feels lighter when we hold it together.",
                recurring="Meets bi-weekly",
                width=width,
                height=height,
                design=design,
            )
            jpeg = img_gen.generate_evergreen_space_image(params).to_jpeg()
            with Image.open(io.BytesIO(jpeg)) as image:
                assert image.format == "JPEG"
                assert image.size == (width, height)
            orientation = "portrait" if height > width else "landscape"
            snapshot = Path(folder_path, "img_gen", "validation", f"helping-{design}-{orientation}.jpg")
            assert jpeg == snapshot.read_bytes()


def test_evergreen_generates_jpegs_for_missing_images_and_long_content():
    import io

    from PIL import Image

    for design in ("2a", "2b"):
        for width, height in ((1080, 1350), (1280, 640)):
            params = img_gen.EvergreenSpaceImageParams(
                background_path="missing-artwork.jpg",
                author_img_path="missing-profile.jpg",
                author_name="A Keeper Name Long Enough to Wrap Clearly " * 4,
                title="An unusually long evergreen Space title " * 6,
                subtitle="A detailed subtitle for people looking for ongoing peer support. " * 20,
                recurring="",
                width=width,
                height=height,
                design=design,
            )
            jpeg = img_gen.generate_evergreen_space_image(params).to_jpeg()
            with Image.open(io.BytesIO(jpeg)) as image:
                assert image.format == "JPEG"
                assert image.size == (width, height)


def test_generated_images_are_locale_independent():
    import os

    folder_path = os.path.dirname(os.path.realpath(__file__))
    session_params = img_gen.SpaceImageParams(
        background_path=f"{folder_path}/img_gen/background.jpg",
        author_img_path=f"{folder_path}/img_gen/me.jpg",
        author_name="Bo",
        title="The Addicted Brain",
        subtitle="Rediscovering Moderation",
        day="Jan 10 @ 3:00am PST",
        time_est="10:00 pm EST",
        time_pst="10:00 pm PST",
        width=1080,
        height=1080,
    )
    blog_params = img_gen.BlogImageParams(
        background_path=session_params.background_path,
        author_img_path=session_params.author_img_path,
        author_name="Bo",
        title="The Addicted Brain",
        width=1080,
        height=1080,
        show_new=True,
    )
    evergreen_params = img_gen.EvergreenSpaceImageParams(
        background_path=session_params.background_path,
        author_img_path=session_params.author_img_path,
        author_name="Keeper",
        title="The Addicted Brain",
        subtitle="Rediscovering Moderation",
        recurring="Once a month",
        width=1280,
        height=640,
        design="2a",
    )

    for params, generate in (
        (session_params, img_gen.generate_space_image),
        (blog_params, img_gen.generate_blog_image),
        (evergreen_params, img_gen.generate_evergreen_space_image),
    ):
        with translation.override("en-us"):
            english = generate(params).to_jpeg()
        with translation.override("pt-br"):
            portuguese = generate(params).to_jpeg()
        assert portuguese == english


def test_evergreen_safe_area_specs_and_mobile_scaling():
    from totem.utils.evergreen_safe_areas import CARD_SAFE_AREAS

    square = CARD_SAFE_AREAS[(1080, 1080)]
    assert (square.left, square.top, square.right, square.bottom) == (60, 120, 60, 120)
    portrait = CARD_SAFE_AREAS[(1080, 1350)]
    landscape = CARD_SAFE_AREAS[(1280, 640)]
    assert (portrait.left, portrait.top, portrait.right, portrait.bottom) == (60, 120, 60, 120)
    assert (landscape.left, landscape.top, landscape.right, landscape.bottom) == (60, 120, 60, 120)
    assert square.display_rect(360, 360) == (20, 40, 340, 320)
    assert portrait.display_rect(360, 450) == (20, 40, 340, 410)
    assert landscape.display_rect(360, 180) == (17, 34, 343, 146)


def test_evergreen_safe_content_bounds_avoid_overlay_regions_on_mobile_and_desktop():
    from totem.utils.evergreen_safe_areas import CARD_SAFE_AREAS

    for (width, height), mobile_size, desktop_size in (
        ((1080, 1080), (360, 360), (720, 720)),
        ((1080, 1350), (360, 450), (720, 900)),
        ((1280, 640), (360, 180), (960, 480)),
    ):
        safe_area = CARD_SAFE_AREAS[(width, height)]
        for display_size in (mobile_size, desktop_size):
            left, top, right, bottom = safe_area.display_rect(*display_size)
            regions = safe_area.overlay_regions(*display_size).values()
            content = (left, top, right, bottom)
            for region in regions:
                assert (
                    content[2] <= region.left
                    or content[0] >= region.right
                    or content[3] <= region.top
                    or content[1] >= region.bottom
                )


def test_evergreen_title_fitter_wraps_long_unicode_words_with_font_metrics():
    from PIL import ImageFont

    font_path = f"{img_gen._assets_dir()}/static/fonts/Montserrat-VariableFont_wght.ttf"
    for text, width, height in (
        ("X" * 255, 410, 170),
        ("Café 日本語 🌿 e\u0301 " * 20, 720, 270),
    ):
        font_size, line_count = img_gen._fit_title(text, width, height, 68)
        font = ImageFont.truetype(font_path, font_size)
        font.set_variation_by_axes([700])
        bounds = font.getbbox("Ag")
        line_height = bounds[3] - bounds[1]
        assert font_size >= 18
        assert line_count * line_height * 1.08 <= height


def test_session_cards_render_all_formats_with_fallbacks_and_fit_long_content():
    import io

    from PIL import Image

    folder_path = __import__("os").path.dirname(__file__)
    params = dict(
        background_path=f"{folder_path}/img_gen/background.jpg",
        author_img_path="missing-profile.jpg",
        author_name="Zoë Keeper 李 with a very long display name " * 3,
        title="A very long session title about finding support for helpers across many different situations " * 3,
        subtitle="A long Space subtitle for people who want to care for others together " * 5,
        day="Monday, June 15, 2026",
        time_pst="7:00 pm PST",
        time_est="10:00 pm EST",
    )
    for width, height in ((1080, 1080), (1080, 1350), (1280, 640)):
        with translation.override("en-us"):
            english = img_gen.generate_space_image(
                img_gen.SpaceImageParams(**params, width=width, height=height)
            ).to_jpeg()
        with translation.override("pt-br"):
            portuguese = img_gen.generate_space_image(
                img_gen.SpaceImageParams(**params, width=width, height=height)
            ).to_jpeg()
        assert english == portuguese
        with Image.open(io.BytesIO(english)) as image:
            assert image.format == "JPEG"
            assert image.size == (width, height)


def test_square_session_text_stays_inside_centered_three_by_four_crop(monkeypatch):
    rendered = {}

    def capture(template, context):
        rendered.update(context)
        return ""

    monkeypatch.setattr(img_gen, "render_to_string", capture)
    monkeypatch.setattr(img_gen, "_render", lambda *args: None)
    params = img_gen.SpaceImageParams(
        background_path="missing-artwork.jpg",
        author_img_path="missing-profile.jpg",
        author_name="Keeper",
        title="Session title",
        subtitle="Space subtitle",
        day="Monday",
        time_pst="7 pm PST",
        time_est="10 pm EST",
        width=1080,
        height=1080,
    )

    img_gen.generate_space_image(params)

    # A centered 3:4 crop of a square card retains x=135..945. Keep text there,
    # while allowing artwork to retain the existing wider 60 px safe margin.
    assert rendered["square_text_inset"] == 75
    assert rendered["title_width"] == 810
    assert rendered["art_width"] == 960
    assert rendered["safe_left"] == rendered["safe_right"] == 60


def test_session_secondary_label_truncates_visibly_and_schedule_is_preserved(monkeypatch):
    rendered = {}

    def capture(template, context):
        rendered.update(context)
        return ""

    monkeypatch.setattr(img_gen, "render_to_string", capture)
    monkeypatch.setattr(img_gen, "_render", lambda *args: None)
    params = img_gen.SpaceImageParams(
        background_path="missing-artwork.jpg",
        author_img_path="missing-profile.jpg",
        author_name="A long Keeper name",
        title="A full session title",
        subtitle="A lengthy Space subtitle that cannot fit within two lines at its normal label size. " * 4,
        day="Monday, June 15, 2026",
        time_pst="9:30 pm PST",
        time_est="12:30 am EST+1",
        width=1280,
        height=640,
    )

    img_gen.generate_space_image(params)

    assert rendered["subtitle"].endswith("…")
    assert rendered["day"] == params.day
    assert rendered["time_pst"] == params.time_pst
    assert rendered["time_est"] == params.time_est
    assert rendered["safe_bottom"] == 120


def test_gen():
    import os

    folder_path = os.path.dirname(os.path.realpath(__file__))
    params = img_gen.SpaceImageParams(
        background_path=f"{folder_path}/img_gen/background.jpg",
        author_img_path=f"{folder_path}/img_gen/me.jpg",
        author_name="Bo",
        title="The Addicted Brain",
        subtitle="Rediscovering Moderation",
        day="Jan 10 @ 3:00am PST",
        time_est="10:00 pm EST",
        time_pst="10:00 pm PST",
        width=1080,
        height=1080,
        # width=1024,
        # height=512,
    )
    image = img_gen.generate_space_image(params)
    assert image
