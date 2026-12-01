"""Local recognition routes and display names. Translation accepts other BCP-47 tags too."""

import os
from pathlib import Path
import sys

# BCP-47 base tag: display name, Tesseract pack, MinerU recognizer, font probe.
LANGUAGES = {
    "zh": ("中文", "chi_sim", "ch", "合同发票金额"),
    "en": ("English", "eng", "en", "Invoice"),
    "es": ("Español", "spa", "latin", "Ññáéíóú¿"),
    "th": ("ไทย", "tha", "th", "ใบกำกับภาษี"),
    "de": ("Deutsch", "deu", "latin", "ßÄÖÜ"),
    "fr": ("Français", "fra", "latin", "çœéà"),
    "ru": ("Русский", "rus", "east_slavic", "Счёт"),
    "tr": ("Türkçe", "tur", "latin", "ĞğİıŞş"),
    "pl": ("Polski", "pol", "latin", "ąęłńśźż"),
}


def base_tag(tag):
    return (tag or "auto").lower().replace("_", "-").split("-")[0]


def ocr_language(tag):
    override = os.environ.get("TABLE_OCR_LANG")
    if override:
        return override
    if (tag or "").lower() in ("zh-tw", "zh-hant"):
        return "chi_tra+eng"
    pack = LANGUAGES.get(base_tag(tag), ("", "eng"))[1]
    return pack if pack == "eng" else pack + "+eng"


def ocr_environment():
    env = os.environ.copy()
    bundled = Path(sys.prefix) / "share" / "tessdata"
    if (bundled / "eng.traineddata").is_file():
        env.setdefault("TESSDATA_PREFIX", str(bundled))
    return env
