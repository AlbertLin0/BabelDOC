"""Resolve all page writes before compositing any patch."""

import numpy as np
from PIL import Image, ImageDraw


class PageWrites:
    def __init__(self, original, protected):
        self.original = original
        self.owners = np.zeros((original.height, original.width), dtype=np.int32)
        self.keys = [None]
        for key, box in protected:
            x, y, r, b = map(int, box)
            self.keys.append(key)
            self.owners[max(0, y) : max(0, b), max(0, x) : max(0, r)] = (
                len(self.keys) - 1
            )
        self.jobs = []

    def add(self, field, patch, box, clip=None):
        x, y, r, b = map(int, box)
        if (
            patch.size != (r - x, b - y)
            or x < 0
            or y < 0
            or r > self.original.width
            or b > self.original.height
        ):
            field["status"] = "outside_page"
            return False
        mask = np.ones((b - y, r - x), bool) if clip is None else np.asarray(clip) > 0
        area = self.owners[y:b, x:r]
        occupied = np.unique(area[mask])
        conflicts = [self.keys[i] for i in occupied if i]
        if conflicts:
            field.update(status="write_conflict", conflicts=conflicts)
            return False
        self.keys.append(field["id"])
        area[mask] = len(self.keys) - 1
        self.jobs.append((patch, tuple(box), clip))
        field["status"] = "rendered"
        return True

    def render(self):
        out = self.original.copy()
        for patch, box, mask in self.jobs:
            out.paste(patch, box, mask)
        return out


def status_image(image, fields):
    out = image.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    for field in fields:
        box = field.get("box") or field.get("rejected_box")
        if not box:
            continue
        status = field["status"]
        color = (
            "#008653"
            if status == "rendered"
            else "#266dab"
            if status in ("protected", "model_identity")
            else "#c23626"
            if status == "write_conflict"
            else "#d07809"
        )
        draw.rectangle(tuple(box), outline=color, width=2)
    return out
