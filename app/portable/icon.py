"""The workbench's two-arch mark, also used by the Windows executable."""

from PIL import Image, ImageDraw


def icon(size=256):
    factor = 20
    image = Image.new("RGBA", (40 * factor,) * 2)
    draw = ImageDraw.Draw(image)

    def box(x0, y0, x1, y1):
        return tuple(round(coord * factor) for coord in (x0, y0, x1, y1))

    def dot(x, y, r):
        draw.ellipse(box(x - r, y - r, x + r, y + r), fill="#73e5bd")

    draw.rounded_rectangle(
        box(0, 0, 40, 40),
        radius=9 * factor,
        fill="#10272a",
        outline="#245153",
        width=factor,
    )
    for radius, end in [(12, 22), (4.5, 25)]:
        outer = radius + 2
        draw.arc(
            box(20 - outer, 19 - outer, 20 + outer, 19 + outer),
            180,
            360,
            fill="#73e5bd",
            width=4 * factor,
        )
        for x in (20 - radius, 20 + radius):
            draw.rectangle(box(x - 2, 19, x + 2, end), fill="#73e5bd")
            dot(x, end, 2)
    for x in (8, 32):
        dot(x, 30, 2.6)
    return image.resize((size, size), Image.Resampling.LANCZOS)
