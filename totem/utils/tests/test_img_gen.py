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


def test_evergreen_html_uses_concrete_canvas_layout_and_fitted_title(monkeypatch):
    params = img_gen.EvergreenSpaceImageParams(
        background_path="background.jpg",
        author_img_path="avatar.jpg",
        author_name="Keeper Name",
        title="A long space name " * 12,
        subtitle="A subtitle",
        recurring="Once a month",
        width=1280,
        height=640,
        design="2b",
    )
    rendered = {}

    def capture(template, context):
        rendered.update(context)
        return ""

    monkeypatch.setattr(img_gen, "render_to_string", capture)
    monkeypatch.setattr(img_gen, "_render", lambda *args: None)
    img_gen.generate_evergreen_space_image(params)
    assert rendered["title"] == params.title
    assert rendered["canvas"] == "landscape"
    assert rendered["title_font_size"] >= 18
    assert rendered["title_lines"] > 1


def test_evergreen_art_preparation_crops_to_canvas_without_stretching():
    import base64
    import io
    import os

    from PIL import Image

    folder_path = os.path.dirname(os.path.realpath(__file__))
    prepared = img_gen._prepared_image(f"{folder_path}/img_gen/background.jpg", (500, 300), (0.5, 0.6))
    encoded = base64.b64decode(prepared.split(",", 1)[1])
    with Image.open(io.BytesIO(encoded)) as image:
        assert image.size == (500, 300)
    assert img_gen._prepared_image("missing-artwork.jpg", (500, 300), (0.5, 0.5)) == ""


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
