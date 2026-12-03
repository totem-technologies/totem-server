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


def test_evergreen_long_title_keeps_readable_size_and_full_name(monkeypatch):
    params = img_gen.EvergreenSpaceImageParams(
        background_path="background.jpg",
        author_img_path="avatar.jpg",
        author_name="Keeper",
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
    assert rendered["title_font_size"] >= 3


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
