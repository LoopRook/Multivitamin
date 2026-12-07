import image_utils as iu


def test_choose_font_routes_unrenderable_glyphs_to_cjk():
    fonts = iu.load_fonts(32)
    names = iu.font_names
    # Regression: DejaVu draws a .notdef box for Korean jamo (ㆍ, U+318D) but the
    # old bbox-only check accepted it, so the name rendered as tofu. It must now
    # fall through to the CJK font that actually has the glyph.
    def picked(text):
        return names[fonts.index(iu.choose_font(text, fonts, names))]

    assert picked("Aphelion ㆍ") == "NotoSansCJK"
    assert picked("日本語") == "NotoSansCJK"
    assert picked("Virillium") == "DejaVuSans"     # plain Latin stays fast-path


def test_icon_from_card_recovers_the_icon_square():
    import asyncio, io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (255, 0, 0)).save(buf, "PNG")
    card = asyncio.run(iu.generate_card("A quote", "Q", "I", buf.getvalue())).getvalue()

    icon = Image.open(io.BytesIO(iu.icon_from_card(card))).convert("RGB")
    w, h = icon.size
    assert w == h
    assert icon.getpixel((w // 2, h // 2)) == (255, 0, 0)
    assert icon.getpixel((w // 2, 2)) == (255, 0, 0)          # edges are icon, not panel
    # A card re-encoded at another size (e.g. a CDN resize) still crops the right spot.
    small = io.BytesIO()
    Image.open(io.BytesIO(card)).resize((400, 225)).save(small, "PNG")
    icon2 = Image.open(io.BytesIO(iu.icon_from_card(small.getvalue()))).convert("RGB")
    assert icon2.getpixel((icon2.width // 2, icon2.height // 2))[0] > 240


def test_icon_from_card_rejects_garbage():
    assert iu.icon_from_card(b"not an image") is None
