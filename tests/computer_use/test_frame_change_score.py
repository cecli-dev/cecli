import io

from PIL import Image, ImageDraw

from cecli.helpers.computer_use.utils.frame_bundle import frame_rgb_change_score


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_frame_rgb_change_score_ignores_localized_video_region():
    base = Image.new("RGB", (200, 200), (20, 20, 20))
    changed = base.copy()
    # Flip a 30% region dramatically (simulating an autoplay GIF/video)
    ImageDraw.Draw(changed).rectangle((0, 0, 120, 100), fill=(240, 240, 240))

    assert frame_rgb_change_score(_png_bytes(base), _png_bytes(changed)) == 0.0


def test_frame_rgb_change_score_detects_full_screen_change():
    base = Image.new("RGB", (200, 200), (20, 20, 20))
    changed = Image.new("RGB", (200, 200), (200, 200, 200))

    assert frame_rgb_change_score(_png_bytes(base), _png_bytes(changed)) == 180.0
