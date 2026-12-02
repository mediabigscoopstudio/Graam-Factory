"""One-off: cut the art out of the two approved login mockups and erase the text that is drawn on top of it.

The page itself is live HTML and CSS. Only the illustration (woman, pink shape, note, sticker, village) is an image.
Replace the files in static/images/seller-login/ with the original artwork when it is available.
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
DESKTOP, MOBILE = Path(sys.argv[1]), Path(sys.argv[2])
OUT = ROOT / 'static' / 'images' / 'seller-login'


def erase(img, boxes, feather=14):
    """Make the boxes transparent, with a soft edge, so the page background shows through where text was."""
    from PIL import ImageFilter
    img = img.convert('RGBA')
    mask = Image.new('L', img.size, 255)
    draw = ImageDraw.Draw(mask)
    for box in boxes:
        draw.rectangle(box, fill=0)
    mask = mask.filter(ImageFilter.GaussianBlur(feather / 2))
    # Never fade the parts that are the artwork: a box only ever covers plain green.
    img.putalpha(mask)
    return img


d = Image.open(DESKTOP).convert('RGB')
# Desktop art: everything below the headline, left of the card.
art = erase(d.crop((0, 246, 968, 941)), [(0, 0, 640, 222), (80, 214, 485, 316), (640, 0, 782, 32)])
art.save(OUT / 'hero-desktop.png', optimize=True)

# The grass along the bottom, under the card and the four benefits.
strip = erase(d.crop((968, 760, 1672, 941)), [(0, 0, 704, 108)])
strip.save(OUT / 'ground-desktop.png', optimize=True)

m = Image.open(MOBILE).convert('RGB')
art_m = erase(m.crop((113, 370, 829, 905)), [(0, 0, 424, 142), (0, 130, 306, 278)])
art_m.save(OUT / 'hero-mobile.png', optimize=True)
print('ok', art.size, strip.size, art_m.size)
