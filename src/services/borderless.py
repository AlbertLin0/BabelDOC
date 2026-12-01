"""Reconstruct printed rows in a table crop from OCR word baselines and recurring amount columns."""

import csv
import io
import os
import re
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from statistics import median

from PIL import Image, ImageOps
from spellchecker import SpellChecker
from wordfreq import zipf_frequency, available_languages
from difflib import SequenceMatcher

from src.config.languages import base_tag, ocr_language, ocr_environment, LANGUAGES
from src.schemas.bbox import BBox
from src.schemas.document import TableCell, TextLine
from src.services.table_location import normalized

MONEY = re.compile(r"\d[\d.,'’\s]*[.,]\d{2}(?:\D{0,2})$")


@dataclass
class Word:
    text: str
    box: BBox
    confidence: float


def words_in_region(image, region, source_lang):
    left, top, right, bottom = region.as_int_tuple()
    crop = image.crop((left, top, right, bottom)).convert("L")
    scale = min(3, 3200 / max(crop.size))
    crop = ImageOps.autocontrast(
        crop.resize(
            (round(crop.width * scale), round(crop.height * scale)),
            Image.Resampling.LANCZOS,
        )
    )
    data = io.BytesIO()
    crop.save(data, format="PNG")
    lang = ocr_language(source_lang)
    response = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", lang, "--psm", "6", "tsv"],
        input=data.getvalue(),
        capture_output=True,
        check=True,
        timeout=120,
        env=ocr_environment(),
    )
    lines = defaultdict(list)
    for w in csv.DictReader(
        io.StringIO(response.stdout.decode()), delimiter="\t", quoting=csv.QUOTE_NONE
    ):
        if w["level"] != "5" or not w["text"].strip():
            continue
        x, y, ww, hh = [int(w[k]) / scale for k in ("left", "top", "width", "height")]
        box = BBox.from_xywh(left + x, top + y, ww, hh)
        lines[w["block_num"], w["par_num"], w["line_num"]].append(
            Word(w["text"], box, float(w["conf"]))
        )
    return list(lines.values())


def extent(words):
    box = words[0].box
    for w in words[1:]:
        box = box.union(w.box)
    return box


def clusters(values, tolerance):
    groups = []
    for v in sorted(values):
        if not groups or v - median(groups[-1]) > tolerance:
            groups.append([])
        groups[-1].append(v)
    return groups


@lru_cache(maxsize=8)
def dictionary(language):
    return SpellChecker(language=language, distance=1)


@lru_cache(maxsize=1)
def language_model():
    from langid.langid import LanguageIdentifier, model

    detector = LanguageIdentifier.from_modelstring(model, norm_probs=True)
    detector.set_languages(list(LANGUAGES))
    return detector


def detect_source(text):
    letters = " ".join(re.findall(r"[^\W\d_]{2,}", text.lower()))
    if len(letters) < 40:
        return "auto"
    lang, score = language_model().classify(letters)
    return lang if score > 0.85 else "auto"


def repair_prefix(text, language, html):
    # Restore a missing leading letter only when two recognizers agree on the
    # fragment and the source-language dictionary has one single-edit candidate.
    words = text.split()
    if not words or language not in SpellChecker.languages():
        return text
    word = words[0].lower()
    if len(word) < 5 or not word.isalpha():
        return text
    # A second OCR engine may have retained more of the clipped first word.
    pattern = (
        r"(?<![^\W\d_])([^\W\d_]{0,2}"
        + re.escape(word)
        + r")\s*"
        + (re.escape(words[1].lower().strip(".,:;")) if len(words) > 1 else "")
    )
    corroborated = set(re.findall(pattern, html.lower()))
    if len(corroborated) != 1:
        return text
    word = corroborated.pop()
    lex = dictionary(language)
    if word in lex:
        if word == words[0].lower():
            return text
        words[0] = word.upper() if words[0].isupper() else (word.title() if words[0].istitle() else word)
        return " ".join(words)
    options = lex.candidates(word) or set()
    matches = [v for v in options if len(v) == len(word) + 1 and v.endswith(word)]
    if len(matches) != 1 or len(options) != 1:
        if language not in available_languages() or not word.isascii():
            return text
        matches = [
            letter + word
            for letter in "abcdefghijklmnopqrstuvwxyz"
            if zipf_frequency(letter + word, language) >= 2.5
        ]
        if len(matches) != 1 or zipf_frequency(word, language) >= 2.5:
            return text
    words[0] = matches[0].upper() if words[0].isupper() else matches[0]
    return " ".join(words)


def clipped_head(token, language, reference):
    """Require an independent reading and a unique attested left-edge completion."""
    if language not in available_languages() or language not in SpellChecker.languages():
        return None
    raw = token.casefold()
    if re.fullmatch(r"\d[^\W\d_]{4,}", raw):
        # A leading OCR digit may be damaged ink. The parser must independently
        # see a letter in that position, immediately before the same suffix.
        readings = set(re.findall(r"(?<![^\W\d_])([^\W\d_]" + re.escape(raw[1:]) + ")", reference))
        if len(readings) != 1:
            return None
        raw = readings.pop()
    elif not raw.isalpha() or len(raw) < 4 or not re.search(
        r"(?<![^\W\d_])" + re.escape(raw), reference
    ):
        return None
    lex = dictionary(language)
    if raw in lex or zipf_frequency(raw, language) >= 2.5:
        fixed = raw
    else:
        if not raw.isascii():
            return None
        candidates = [c + raw for c in "abcdefghijklmnopqrstuvwxyz"
                      if c + raw in lex or zipf_frequency(c + raw, language) >= 2.5]
        if len(candidates) != 1:
            return None
        fixed = candidates[0]
    if fixed == token.casefold():
        return None
    return fixed.upper() if token.isupper() else fixed


def corroborate_tail(text, language, html):
    """Resolve a rare OCR token against a second reading of the same preceding phrase."""
    words = text.split()
    if len(words) < 3 or language not in available_languages():
        return text
    last = words[-1].lower()
    if not last.isalpha() or zipf_frequency(last, language) >= 2.8:
        return text
    context = normalized(" ".join(words[:-1]))[-18:]
    if len(context) < 8:
        return text
    pattern = r"\s*".join(re.escape(c) for c in context) + r"\s*([^\W\d_]+)"
    readings = set(re.findall(pattern, html.lower()))
    if len(readings) != 1:
        return text
    candidate = readings.pop()
    options = {candidate, candidate.replace("m", "rn"), candidate.replace("rn", "m")}
    valid = [
        w
        for w in options
        if zipf_frequency(w, language) >= 3
        and SequenceMatcher(None, last, candidate).ratio() >= 0.60
    ]
    if len(valid) != 1:
        return text
    words[-1] = valid[0].upper() if words[-1].isupper() else valid[0]
    return " ".join(words)


def separate_row_corners(record, neighbors, image):
    """Remove a shallow overlap from a sloping line while retaining all source glyphs."""
    x, y, right, bottom = record["box"]
    top, end = y, bottom
    excludes = []
    for neighbor in neighbors:
        a, b, c, d = neighbor["box"]
        overlap = (max(x, a), max(y, b), min(right, c), min(bottom, d))
        l, t, r, h = overlap
        if h - t > (bottom - y) / 3 or (t != y and h != bottom):
            return
        for wx, wy, wr, wb in record["word_boxes"]:
            common = (max(l, wx), max(t, wy), min(r, wr), min(h, wb))
            if common[0] < common[2] and common[1] < common[3]:
                if image.crop(common).convert("L").getextrema()[0] < 190:
                    return
        excludes.append(overlap)
        if t == y:
            top = max(top, h)
        else:
            end = min(end, t)
    if end - top < 6:
        return
    # Split at obstacle edges into disjoint writable rectangles.
    ys = sorted({y, bottom, *(v for e in excludes for v in (e[1], e[3]))})
    regions = []
    for t, h in zip(ys, ys[1:]):
        cursor = x
        for l, _, r, _ in sorted(e for e in excludes if e[1] <= t < e[3]):
            if cursor < l:
                regions.append([cursor, t, l, h])
            cursor = max(cursor, r)
        if cursor < right:
            regions.append([cursor, t, right, h])
    record.update(draw_band=[top-y, end-y], safe_regions=regions)


def reconstruct(block, image, region, sx, sy, source_lang):
    if base_tag(source_lang) == "auto" and not os.environ.get("TABLE_OCR_LANG"):
        source_lang = detect_source(" ".join(c.text for c in block.table_cells))
    lines = words_in_region(image, region, source_lang)
    if not lines:
        return []
    height = median(w.box.height for line in lines for w in line)
    samples = [
        w.box
        for line in lines
        for w in line
        if MONEY.search(w.text) and w.box.center_x > region.x0 + region.width * 0.4
    ]
    slopes = []
    for i, a in enumerate(samples):
        for b in samples[i + 1 :]:
            dy = b.center_y - a.center_y
            if height < dy < 8 * height and abs(b.x1 - a.x1) < dy * 0.12:
                slopes.append((b.x1 - a.x1) / dy)
    skew = median(slopes) if slopes else 0

    def edge_x(box):
        return box.x1 - skew * (box.center_y - region.y0)

    numeric_edges = [edge_x(box) for box in samples]
    tol = max(4, height * 0.9)
    edge_groups = clusters(numeric_edges, tol)
    if not any(len(g) >= 3 for g in edge_groups):
        return []
    amount_edges = [median(g) for g in edge_groups if len(g) >= 2]
    html = " ".join(c.text for c in block.table_cells)
    ref = normalized(html)
    language = source_lang.lower().split("-")[0]
    if language == "auto":
        hints = os.environ.get("TABLE_OCR_LANG", "").split("+")
        language = next((l for l, t in LANGUAGES.items() if t[1] in hints), source_lang)
    rows = []
    for words in lines:
        fragments = []
        for w in sorted(words, key=lambda t: t.box.x0):
            if not fragments or w.box.x0 - fragments[-1][-1].box.x1 > max(
                height * 1.65, region.width * 0.015
            ):
                fragments.append([])
            fragments[-1].append(w)
        fields = []
        for words in fragments:
            text = " ".join(w.text for w in words)
            box = extent(words)
            if not normalized(text):
                continue
            position = edge_x(box)
            edge = min(amount_edges, key=lambda x: abs(position - x))
            amount = bool(
                MONEY.search(text)
                and (
                    abs(edge - position) <= tol * 1.8
                    or not any(w.text.isalpha() and len(w.text) > 3 for w in words)
                )
                and not re.search(r"(?:\d\s*[x×%]|^[x×]\s*[^\d]{0,4}\d)", text, re.I)
            )
            field = dict(
                words=words,
                box=box,
                observed=text,
                role="amount" if amount else "text",
                edge=position,
            )
            fields.append(field)
        if fields:
            rows.append(fields)
    # Quantity and unit price can follow the description even when the total
    # was printed on the description line. Never merge two lines carrying totals.
    records = []
    previous = []
    previous_y = None
    row = 0
    for fields in rows:
        y = median(f["box"].center_y for f in fields)
        desc = [f for f in fields if f["role"] != "amount"]
        quantity = bool(
            desc and re.search(r"\d\s*[x×]|^[.,]?\d+\s*[x×]", desc[0]["observed"], re.I)
        )
        continuation = (
            quantity
            and previous_y is not None
            and 0 < y - previous_y < 3 * height
            and previous
            and not (
                any(f["role"] == "amount" for f in previous)
                and any(f["role"] == "amount" for f in fields)
            )
        )
        if not continuation:
            row += 1
        previous_y = y
        previous = fields
        for field_index, f in enumerate(fields):
            words = f["words"]
            box = f["box"]
            # Keep all digit-bearing tokens and the following metadata untouched.
            # A leading service code or trailing pack size can coexist with a translatable description.
            total = f["role"] == "amount"
            immutable = (
                total
                or quantity
                or bool(re.search(r"\d{1,2}[:：]\d{2}", f["observed"]))
            )
            if f["observed"].rstrip().endswith((":", "：")) and field_index + 1 < len(
                fields
            ):
                immutable |= bool(
                    re.fullmatch(
                        r"\d{1,2}:\d{2}(:\d{2})?",
                        fields[field_index + 1]["observed"].strip(),
                    )
                )
            runs = []
            edge_item = (not immutable and field_index == 0 and
                         box.x0 < region.x0 + region.width * 0.15 and
                         any(g["role"] == "amount" for g in fields))
            fixed_head = clipped_head(words[0].text, language, html.casefold()) if edge_item else None
            head = words[0].text.casefold()
            # Isolate a brand or clipped prefix from recognizable descriptors.
            # Preserve its actual pixels instead of letting translation expand it.
            isolate_head = False
            damaged_short_head = False
            if (not immutable and field_index == 0 and len(words) >= 2 and head.isalpha()
                    and language in SpellChecker.languages() and language in available_languages()
                    and (head not in dictionary(language) or (edge_item and zipf_frequency(head, language) < 3))
                    and not fixed_head):
                reading = repair_prefix(f["observed"], language, html).split()[0].casefold()
                if reading == head:
                    tail = [w.text.casefold() for w in words[1:]]
                    known_tail = any(len(t.strip(".,;")) >= 4 and t.strip(".,;").isalpha() and (t.strip(".,;") in dictionary(language)
                                     or zipf_frequency(t, language) >= 3) for t in tail)
                    damaged_short_head = edge_item and (len(head) <= 4 or zipf_frequency(head, language) < 3)
                    isolate_head = known_tail and (damaged_short_head or
                        (len(head) >= 5 and zipf_frequency(head, language) < 2))
            for pos, w in enumerate(words):
                suffix_code = (
                    pos == len(words) - 1
                    and len(w.text) <= 5
                    and bool(re.search(r"[)）]$", w.text))
                )
                before_code = (
                    pos == len(words) - 2
                    and len(w.text) <= 3
                    and bool(re.search(r"[)）]$", words[-1].text))
                )
                locked = (
                    immutable
                    or (pos == 0 and isolate_head)
                    or (isolate_head and pos > 0 and not w.text.rstrip(".,;").isalpha())
                    or (isolate_head and pos > 0 and len(w.text.rstrip(".,;")) <= 2
                        and w.text.casefold() not in dictionary(language))
                    or suffix_code
                    or before_code
                    or (any(ch.isdigit() for ch in w.text) and not (pos == 0 and fixed_head))
                )
                if not runs or runs[-1][0] != locked:
                    runs.append((locked, []))
                runs[-1][1].append(w)
            for locked, part in runs:
                raw = " ".join(w.text for w in part)
                if not normalized(raw):
                    continue
                bb = extent(part)
                is_value = (
                    locked
                    or len(normalized(raw))
                    < (1 if language in {"zh", "ja", "ko", "th"} else 3)
                    or bool(re.search(r"[$€£¥₽₺฿]|\((?:[A-Z]{3}|Bs\.?)\)", raw))
                )
                # A value-only field between adjacent headers often contains a proper name/address.
                if (
                    not is_value
                    and len(desc) > 1
                    and f is not desc[0]
                    and not raw.endswith((":", ";"))
                ):
                    if re.search(r"\b(?:C\.?A\.?|LTD|LLC|INC)\b", raw, re.I):
                        is_value = True
                confidence = median(w.confidence for w in part)
                evidence = normalized(raw) in ref
                uncertain = (confidence < 48 and not evidence) or (
                    damaged_short_head and part[0] is words[0] and not isolate_head)
                # Isolated OCR letters among tax bases, rates and totals can be a
                # misread number. Require independent text evidence in numeric columns.
                numeric_summary = (
                    sum(any(c.isdigit() for c in field["observed"]) for field in fields)
                    >= 2
                )
                if (
                    field_index > 0
                    and numeric_summary
                    and not evidence
                    and len(normalized(raw)) < 9
                ):
                    uncertain = True
                source = raw
                if not is_value and bb.x0 < region.x0 + region.width * 0.15:
                    source = repair_prefix(raw, language, html)
                    if fixed_head and part[0] is words[0] and source == raw:
                        source = " ".join([fixed_head] + [w.text for w in part[1:]])
                if not is_value:
                    source = corroborate_tail(source, language, html)
                if edge_item and part[0] is words[0] and not source[0].isalnum() and source == raw:
                    uncertain = True
                if source != raw and not is_value:
                    uncertain = False
                # A clipped product name with no verified leading word is better
                # left for review than silently translated into a different item.
                if (
                    not is_value
                    and not uncertain
                    and language in SpellChecker.languages()
                    and f is fields[0]
                    and any(g["role"] == "amount" for g in fields)
                    and bb.x0 - region.x0 < region.width * 0.15
                ):
                    head = source.split()[0].strip(".,:;()").lower()
                    if (
                        len(head) >= 2
                        and head not in dictionary(language)
                        and (
                            language not in available_languages()
                            or zipf_frequency(head, language) < 2.5
                        )
                        and not raw.endswith(":")
                    ):
                        uncertain = True
                records.append(
                    dict(
                        reason=("amount" if total else "protected_value" if is_value else
                                "uncertain_ocr" if uncertain else "eligible"),
                        word_boxes=[w.box.as_int_tuple() for w in part],
                        source=source,
                        observed=raw,
                        box=list(bb.as_int_tuple()),
                        row=row,
                        role="amount" if total else ("value" if is_value else "text"),
                        preserve=is_value or uncertain,
                        ocr_confidence=round(confidence, 1),
                        review_ocr=uncertain,
                        method="borderless",
                        amount_edge=f["edge"] if total else None,
                    )
                )
    if not records:
        return []
    # Exclude conflicting OCR rectangles before exposing any of them for writes.
    for a in records:
        box = BBox.from_sequence(a["box"])
        neighbors = [b for b in records if a is not b and box.intersects(BBox.from_sequence(b["box"]))]
        if neighbors and not a["preserve"]:
            if image is not None:
                separate_row_corners(a, neighbors, image)
            if "safe_regions" not in a:
                a.update(preserve=True, reason="intersecting_fields")
        a.pop("word_boxes")
    # Offer extra width only across verified blank paper, stopping at every
    # neighbouring OCR box. Disjoint source rows may use the same x coordinates.
    if image is not None:
        import numpy as np

        gray = np.asarray(image.convert("L"))
        for r in records:
            if r["preserve"] or "safe_regions" in r:
                continue
            x, y, right, bottom = r["box"]
            limit = min(int(region.x1), right + round(4 * height), gray.shape[1])
            for other in records:
                ox, oy, _, ob = other["box"]
                if right <= ox and min(ob, bottom) > max(oy, y):
                    limit = min(limit, ox)
            if limit <= right:
                continue
            strip = gray[y:bottom, right:limit]
            if not strip.size:
                continue
            dark = np.flatnonzero(strip.min(axis=0) < max(165, np.median(strip) - 25))
            free = int(dark[0]) if len(dark) else strip.shape[1]
            if free > 3:
                r["fit_box"] = [x, y, right + free - 2, bottom]
    source_lefts = [r["box"][0] for r in records if r["role"] != "amount"]
    starts = [
        median(g) for g in clusters(source_lefts, max(2 * height, region.width * 0.035))
    ]
    amount_columns = [
        median(g)
        for g in clusters(
            [r["amount_edge"] for r in records if r["role"] == "amount"], tol * 1.5
        )
    ]
    columns = sorted(
        [(x, "left") for x in starts] + [(x, "amount") for x in amount_columns]
    )
    cells = []
    occurrences = defaultdict(int)
    amounts = defaultdict(list)
    for r in records:
        mode = "amount" if r["role"] == "amount" else "left"
        anchor = r.pop("amount_edge") if mode == "amount" else r["box"][0]
        r.pop("amount_edge", None)
        col = (
            min(
                (i for i, c in enumerate(columns) if c[1] == mode),
                key=lambda i: abs(columns[i][0] - anchor),
            )
            + 1
        )
        label = f"R{r['row']}C{col}"
        occurrences[label] += 1
        if occurrences[label] > 1:
            label += f".{occurrences[label]}"
        key = f"{block.id}_{label}"
        r.update(id=key, label=label, column=col, status="located")
        if mode == "amount":
            amounts[r["row"]].append(key)
        bbox = BBox.from_sequence(r["box"]).scale(1 / sx, 1 / sy)
        cell = TableCell(
            row_idx=r["row"] - 1, col_idx=col - 1, bbox=bbox, text=r["source"]
        )
        if not r["preserve"]:
            cell.lines = [TextLine(id=key, text=cell.text, bbox=bbox)]
        cells.append(cell)
    for r in records:
        r["row_amount_ids"] = amounts[r["row"]]
    block.table_cells = cells
    return records
