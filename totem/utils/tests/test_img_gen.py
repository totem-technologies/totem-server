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
            (1080, 1920, "story", (65, 270, 65, 672)),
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
            assert " ".join(rendered["title"].split()) == " ".join(params.title.split())
            assert rendered["canvas"] == canvas
            assert rendered["title_font_size"] >= 18
            assert rendered["title_lines"] > 1
            assert (
                rendered["safe_left"],
                rendered["safe_top"],
                rendered["safe_right"],
                rendered["safe_bottom"],
            ) == expected_safe
            assert rendered["title_width"] == {"portrait": 960, "landscape": 420, "story": 950}[canvas]
            if canvas == "story":
                assert rendered["story_footer_top"] >= rendered["story_heading_top"]
                assert rendered["story_art_top"] >= rendered["story_footer_top"] + rendered["story_footer_height"]
                assert rendered["story_art_top"] < height // 2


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

    assert ".portrait.name-first .frequency { left: 12px; top: auto; bottom: 22px; }" in captured["html"]
    assert ".portrait.name-first .art-panel .avatar { right: 24px; bottom: 24px; }" in captured["html"]
    assert (
        ".landscape.name-first .art-panel { top: 54px; right: 56px; bottom: 54px; width: 590px; }" in captured["html"]
    )
    assert ".landscape.name-first .art-panel .avatar { right: 24px; top: 90px; bottom: auto; }" in captured["html"]
    assert ".story.name-first .art-panel {" in captured["html"]
    assert "bottom: 65px; }" in captured["html"]
    assert ".story.name-first .art-panel .avatar { right: 24px; top: 24px; bottom: auto; }" in captured["html"]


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

    from PIL import Image

    folder_path = os.path.dirname(os.path.realpath(__file__))
    for design in ("2a", "2b"):
        for width, height in ((1080, 1350), (1280, 640), (1080, 1920)):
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


def test_evergreen_generates_jpegs_for_missing_images_and_long_content():
    import io

    from PIL import Image

    for design in ("2a", "2b"):
        for width, height in ((1080, 1350), (1280, 640), (1080, 1920)):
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

    story_params = img_gen.EvergreenSpaceImageParams(
        background_path=evergreen_params.background_path,
        author_img_path=evergreen_params.author_img_path,
        author_name=evergreen_params.author_name,
        title=evergreen_params.title,
        subtitle=evergreen_params.subtitle,
        recurring=evergreen_params.recurring,
        width=1080,
        height=1920,
        design="2b",
        background_color="pink",
    )

    for params, generate in (
        (session_params, img_gen.generate_space_image),
        (blog_params, img_gen.generate_blog_image),
        (evergreen_params, img_gen.generate_evergreen_space_image),
        (story_params, img_gen.generate_evergreen_space_image),
    ):
        with translation.override("en-us"):
            english = generate(params).to_jpeg()
        with translation.override("pt-br"):
            portuguese = generate(params).to_jpeg()
        assert portuguese == english


def test_feed_safe_areas_separate_margins_crops_and_viewport_controls():
    from totem.utils.evergreen_safe_areas import CARD_SAFE_AREAS, STORY_SAFE_AREA

    square = CARD_SAFE_AREAS[(1080, 1080)]
    portrait = CARD_SAFE_AREAS[(1080, 1350)]
    landscape = CARD_SAFE_AREAS[(1280, 640)]
    assert (square.left, square.top, square.right, square.bottom) == (60, 120, 60, 120)
    assert (portrait.left, portrait.top, portrait.right, portrait.bottom) == (60, 120, 60, 120)
    assert (landscape.left, landscape.top, landscape.right, landscape.bottom) == (60, 120, 60, 120)
    assert square.crop_rect(0.75) == type(square.content)(135, 0, 945, 1080)
    assert landscape.crop_rect(1.91) == type(landscape.content)(29, 0, 1251, 640)
    assert STORY_SAFE_AREA.height == 1920
    assert (STORY_SAFE_AREA.left, STORY_SAFE_AREA.top, STORY_SAFE_AREA.right, STORY_SAFE_AREA.bottom) == (
        65,
        270,
        65,
        672,
    )

    mobile = square.overlay_regions(360, 360)
    desktop = square.overlay_regions(720, 720)
    feed = square.overlay_regions(360, 360, "feed")
    profile = square.overlay_regions(360, 360, "profile")
    assert mobile["carousel_left"].right - mobile["carousel_left"].left == 36
    assert desktop["carousel_left"].right - desktop["carousel_left"].left == 36
    assert feed["people_tag"].bottom - feed["people_tag"].top == 32
    assert profile["pinned_indicator"].right - profile["pinned_indicator"].left == 20
    assert mobile["carousel_counter"].right == 350
    assert mobile["media_badge"].left == 10
    story = STORY_SAFE_AREA.overlay_regions(360, 640, "story")
    assert story["profile_and_menu"].top == 20
    assert story["reply_and_reactions"].bottom == 632
    assert story["link_or_cta"].top == 486


def test_instrumented_production_layout_fits_canvas_and_avoids_feed_overlays():
    from totem.utils.tests.social_card_layout_validation import _params, inspect_layout

    for name, params in _params():
        rendered, bounds, collisions = inspect_layout(params)
        assert not collisions, (name, collisions)
        text_bounds = {key: value for key, value in bounds.items() if value is not None and key != "photo"}
        assert text_bounds["title"] is not None
        assert text_bounds["keeper"] is not None
        if name in ("evergreen-2a-landscape", "evergreen-2a-landscape-long-copy", "evergreen-2b-landscape"):
            assert bounds["cta"][3] - bounds["cta"][1] < 40, (name, bounds["cta"])
        if isinstance(params, img_gen.EvergreenSpaceImageParams):
            if params.subtitle:
                assert text_bounds["subtitle"] is not None
            if params.recurring:
                assert text_bounds["frequency"] is not None
            assert text_bounds["cta"] is not None
        else:
            assert text_bounds["subtitle"] is not None
        if name.startswith("session-"):
            assert text_bounds["schedule"] is not None
        for key, (left, top, right, bottom) in text_bounds.items():
            assert 0 <= left < right <= rendered.width, (name, key, text_bounds[key])
            assert 0 <= top < bottom <= rendered.height, (name, key, text_bounds[key])
        items = list(text_bounds.items())
        for index, (first, first_box) in enumerate(items):
            for second, second_box in items[index + 1 :]:
                assert not (
                    first_box[0] < second_box[2]
                    and second_box[0] < first_box[2]
                    and first_box[1] < second_box[3]
                    and second_box[1] < first_box[3]
                ), (name, first, second)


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
    for width, height in ((1080, 1080), (1080, 1350), (1280, 640), (1080, 1920)):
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


def test_session_story_uses_dedicated_story_canvas_and_safe_area(monkeypatch):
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
        height=1920,
    )

    img_gen.generate_space_image(params)

    assert rendered["canvas"] == "story"
    assert (rendered["safe_left"], rendered["safe_top"], rendered["safe_right"], rendered["safe_bottom"]) == (
        65,
        270,
        65,
        672,
    )
    assert rendered["art_max_height"] > 180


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

    # A centered 3:4 crop retains x=135..945; text uses a small inset while
    # artwork keeps a wider bleed into the crop.
    assert rendered["square_text_inset"] == 90
    assert rendered["title_width"] == 780
    assert rendered["art_width"] == 810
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
