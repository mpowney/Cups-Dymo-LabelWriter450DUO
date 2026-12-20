"""Upload storage, icons, SVG loading and mono conversion (R5, R6, R7)."""

import io
from pathlib import Path

import pytest
from PIL import Image

from cups_dymo_label_printer import images

ICONS = Path(images.__file__).parent / "static" / "icons"


@pytest.fixture(autouse=True)
def image_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("LABEL_IMAGE_DIR", str(tmp_path / "imgs"))
    monkeypatch.delenv("LABEL_MAX_UPLOAD_MB", raising=False)
    images.clear_cache()
    return tmp_path / "imgs"


def encoded(fmt, size=(40, 20), color="black"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


def gradient():
    img = Image.new("L", (256, 16))
    img.putdata([x for _ in range(16) for x in range(256)])
    return img


def test_store_png_and_jpeg(image_dir):
    for fmt, ext in (("PNG", "png"), ("JPEG", "jpg")):
        ref = images.store_upload(encoded(fmt), f"x.{ext}")
        assert ref.startswith("upload:") and ref.endswith(f".{ext}")
        assert (image_dir / ref.split(":", 1)[1]).exists()


def test_store_svg_sniffed_from_bytes_not_extension():
    svg = (ICONS / "star.svg").read_bytes()
    assert images.store_upload(svg, "whatever.bin").endswith(".svg")


def test_type_comes_from_bytes_not_filename():
    with pytest.raises(images.UnsupportedImage):
        images.store_upload(b"just text", "pretty.png")


def test_gif_is_rejected():
    gif = io.BytesIO()
    Image.new("P", (4, 4)).save(gif, "GIF")
    with pytest.raises(images.UnsupportedImage):
        images.store_upload(gif.getvalue(), "a.gif")


def test_size_limit(monkeypatch):
    monkeypatch.setenv("LABEL_MAX_UPLOAD_MB", "1")
    big = encoded("PNG")[:8] + b"\0" * (1024 * 1024 + 1)
    with pytest.raises(images.ImageTooLarge):
        images.store_upload(big, "big.png")


def test_content_addressed_dedup(image_dir):
    data = encoded("PNG")
    a = images.store_upload(data, "a.png")
    b = images.store_upload(data, "b.png")
    assert a == b
    assert len(list(image_dir.iterdir())) == 1


def test_default_image_dir_beside_memory_file(monkeypatch, tmp_path):
    monkeypatch.delenv("LABEL_IMAGE_DIR")
    monkeypatch.setenv("LABEL_MEMORY_FILE", str(tmp_path / "data" / "saved_labels.json"))
    assert images.image_dir() == str(tmp_path / "data" / "images")


def test_list_icons():
    icons = images.list_icons()
    assert len(icons) >= 20
    star = next(i for i in icons if i["name"] == "star")
    assert star["url"] == "/static/icons/star.svg"
    assert all(set(i) == {"name", "url"} for i in icons)


def test_load_icon_at_width_via_cairosvg():
    img = images.load_image("icon:star", width_px=200)
    assert img.width == 200
    assert img.height == 200          # lucide icons are square
    assert img.getbbox() is not None


def test_load_qr_code_preserves_modules_and_quiet_zone():
    img = images.load_image(
        "qr:https://kept.example/l/K7D2QX", width_px=290)
    mono = images.to_mono(img, "threshold", 128)
    assert img.size == (290, 290)
    assert mono.mode == "1"
    assert set(img.getdata()) <= {
        (0, 0, 0), (255, 255, 255),
    }
    assert img.crop((0, 0, 290, 20)).getextrema() == (
        (255, 255), (255, 255), (255, 255))


def test_qr_content_is_bounded():
    with pytest.raises(images.ImageTooLarge):
        images.load_image("qr:" + ("x" * (images.MAX_QR_CHARS + 1)), width_px=100)


def test_load_upload_scales_and_keeps_aspect():
    ref = images.store_upload(encoded("PNG", size=(100, 50)), "a.png")
    img = images.load_image(ref, width_px=40)
    assert img.size == (40, 20)


def test_missing_refs_raise():
    with pytest.raises(images.ImageMissing):
        images.load_image("upload:" + "0" * 64 + ".png", width_px=10)
    with pytest.raises(images.ImageMissing):
        images.load_image("icon:no-such-icon", width_px=10)
    with pytest.raises(images.ImageMissing):
        images.load_image("upload:../../etc/passwd", width_px=10)


def test_threshold_and_dither_are_mode_1_and_differ():
    g = gradient()
    t = images.to_mono(g, "threshold", 128)
    d = images.to_mono(g, "dither", 128)
    assert t.mode == "1" and d.mode == "1"
    assert t.tobytes() != d.tobytes()


def test_threshold_level_matters():
    g = gradient()
    low = images.to_mono(g, "threshold", 50)
    high = images.to_mono(g, "threshold", 200)
    assert sum(high.convert("L").histogram()[:128]) > sum(low.convert("L").histogram()[:128])


def test_render_cache_is_lru_bounded():
    ref = images.store_upload(encoded("PNG", size=(30, 30)), "a.png")
    first = images.load_mono(ref, 20, "threshold", 128)
    assert images.load_mono(ref, 20, "threshold", 128) is first
    for w in range(1, 80):
        images.load_mono(ref, w, "threshold", 128)
    assert images.cache_size() <= 64


def test_decompression_bomb_upload_refused():
    buf = io.BytesIO()
    Image.new("1", (20000, 20000), 1).save(buf, "PNG")   # tiny file, 400 Mpx
    assert len(buf.getvalue()) < 5 * 1024 * 1024
    with pytest.raises(images.UnsupportedImage):
        images.store_upload(buf.getvalue(), "bomb.png")


def test_load_refuses_over_pixel_budget_raster():
    ref = images.store_upload(encoded("PNG", size=(10, 1000)), "tall.png")
    with pytest.raises(images.ImageTooLarge):
        images.load_image(ref, width_px=2000)    # 2000 x 200000 px


def test_load_refuses_over_pixel_budget_svg():
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1000"><rect width="1" height="1000"/></svg>'
    with pytest.raises(images.UnsupportedImage):    # refused already at upload
        images.store_upload(svg, "tall.svg")


NS = 'xmlns="http://www.w3.org/2000/svg"'


@pytest.mark.parametrize("name,svg", [
    ("single-quoted viewBox", f"<svg {NS} viewBox='0 0 1 1000'><rect width='1' height='1000'/></svg>"),
    ("width/height only", f'<svg {NS} width="1" height="100000"><rect width="1" height="1"/></svg>'),
    ("nested viewBox", f'<svg {NS} viewBox="0 0 10 10"><svg viewBox="0 0 1 9000" height="9000"/></svg>'),
    ("units", f'<svg {NS} width="1mm" height="5000mm"><rect width="1" height="1"/></svg>'),
    ("extreme aspect", f'<svg {NS} viewBox="0 0 1 60"><rect width="1" height="60"/></svg>'),
])
def test_svg_shapes_are_refused_or_within_budget(name, svg):
    try:
        ref = images.store_upload(svg.encode(), "x.svg")
        img = images.load_image(ref, width_px=3000)
    except (images.UnsupportedImage, images.ImageTooLarge):
        return
    assert img.width * img.height <= images.MAX_RENDER_PIXELS


def test_svg_output_size_is_fixed_by_us():
    svg = f'<svg {NS} width="500" height="500" viewBox="0 0 20 10"><rect width="20" height="10"/></svg>'
    ref = images.store_upload(svg.encode(), "x.svg")
    img = images.load_image(ref, width_px=100)
    assert img.size == (100, 100)   # cairosvg sizes the canvas from width/height, not viewBox


def test_junk_svg_upload_refused():
    with pytest.raises(images.UnsupportedImage):
        images.store_upload(b"<svg this is not xml at all <<<", "x.svg")


def test_raster_is_downscaled_before_rgba_convert(monkeypatch):
    ref = images.store_upload(encoded("PNG", size=(2000, 1000)), "big.png")
    seen = []
    real = Image.Image.convert

    def spy(self, mode=None, *a, **k):
        if mode == "RGBA":
            seen.append(self.width)
        return real(self, mode, *a, **k)

    monkeypatch.setattr(Image.Image, "convert", spy)
    img = images.load_image(ref, width_px=100)
    assert img.size == (100, 50)
    assert seen and max(seen) <= 200


def test_jpeg_uses_draft_mode(monkeypatch):
    from PIL import JpegImagePlugin
    ref = images.store_upload(encoded("JPEG", size=(2000, 1000)), "big.jpg")
    calls = []
    real = JpegImagePlugin.JpegImageFile.draft
    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft",
                        lambda self, *a, **k: calls.append(a) or real(self, *a, **k))
    images.load_image(ref, width_px=100)
    assert calls


def test_pillow_global_bomb_limit_is_not_changed():
    assert Image.MAX_IMAGE_PIXELS != images.MAX_UPLOAD_PIXELS
