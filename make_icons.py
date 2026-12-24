"""Draws assets/*.ico (needs Pillow). Only needed to change the icons."""
from PIL import Image, ImageDraw

for name, dot in (("app", "#3fb950"), ("recording", "#f85149")):
    image = Image.new("RGBA", (512, 512))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((16, 16, 496, 496), 110, fill="#22272e")
    draw.ellipse((126, 126, 386, 386), fill=dot)
    image.save("assets/%s.ico" % name, sizes=[(s, s) for s in (16, 24, 32, 48, 256)])
