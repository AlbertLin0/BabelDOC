"""Visual audit of reconstructed rows: outlines remain on the native page coordinate system."""

from collections import defaultdict
from PIL import ImageDraw


def row_overlay(image, records, page_fields, fonts):
    overlay = image.convert("RGB").copy()
    draw = ImageDraw.Draw(overlay)
    colors = ("#005c91", "#975419", "#00735a")
    rows = defaultdict(list)
    for r in records:
        if r.get("method") == "borderless":
            rows[(r["id"].rsplit("_R", 1)[0], r["row"])].append(r)
    for (_, index), fields in rows.items():
        color = colors[(index - 1) % len(colors)]
        ordered = sorted(fields, key=lambda r: r["box"][0])
        text = [r for r in ordered if r["role"] == "text"]
        amounts = [r for r in ordered if r["role"] == "amount"]
        anchor = (text or ordered)[0]["box"]
        cursor = (anchor[2], (anchor[1] + anchor[3]) // 2)
        for amount in amounts:
            a, b, c, d = amount["box"]
            target = (a, (b + d) // 2)
            if target[0] > cursor[0] and text:
                draw.line((cursor, target), fill=color, width=1)
            cursor = (c, (b + d) // 2)
        for r in ordered:
            draw.rectangle(
                tuple(r["box"]), outline=color, width=2 if r["role"] == "amount" else 1
            )
        font = fonts.get_font(min(13, max(8, anchor[3] - anchor[1])), is_cjk=False)
        label = f"R{index}"
        x = max(0, anchor[0] - int(font.getlength(label)) - 3)
        draw.text(
            (x, anchor[1]),
            label,
            font=font,
            anchor="lt",
            fill=color,
            stroke_width=1,
            stroke_fill="white",
        )
    for field in page_fields:
        for box in field["line_slots"]:
            draw.rectangle(tuple(box), outline="#783082", width=2)
    return overlay
