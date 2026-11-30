"""
Typography resolution, font family normalization, and optional TTF embedding helpers.
"""

import os
import re
from functools import lru_cache
from typing import Dict, List, Optional, Tuple
import pymupdf as fitz


_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_FONT_SEARCH_DIRS = [
    os.path.join(_BASE_DIR, "app", "fonts"),
    r"C:\Windows\Fonts",
    "/usr/share/fonts",
    "/usr/local/share/fonts",
]

# Maps normalized font family keys -> (regular, bold, italic, bold_italic) candidate filenames
_TTF_CANDIDATES: Dict[str, Tuple[List[str], List[str], List[str], List[str]]] = {
    "inter": (
        ["Inter-Regular.ttf", "Inter-VariableFont_slnt,wght.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf"],
        ["Inter-Bold.ttf", "LiberationSans-Bold.ttf", "DejaVuSans-Bold.ttf"],
        ["Inter-Italic.ttf", "LiberationSans-Italic.ttf", "DejaVuSans-Oblique.ttf"],
        ["Inter-BoldItalic.ttf", "LiberationSans-BoldItalic.ttf", "DejaVuSans-BoldOblique.ttf"],
    ),
    "roboto": (
        ["Roboto-Regular.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf"],
        ["Roboto-Bold.ttf", "LiberationSans-Bold.ttf", "DejaVuSans-Bold.ttf"],
        ["Roboto-Italic.ttf", "LiberationSans-Italic.ttf", "DejaVuSans-Oblique.ttf"],
        ["Roboto-BoldItalic.ttf", "LiberationSans-BoldItalic.ttf", "DejaVuSans-BoldOblique.ttf"],
    ),
    "open_sans": (
        ["OpenSans-Regular.ttf", "LiberationSans-Regular.ttf", "DejaVuSans.ttf"],
        ["OpenSans-Bold.ttf", "LiberationSans-Bold.ttf", "DejaVuSans-Bold.ttf"],
        ["OpenSans-Italic.ttf", "LiberationSans-Italic.ttf", "DejaVuSans-Oblique.ttf"],
        ["OpenSans-BoldItalic.ttf", "LiberationSans-BoldItalic.ttf", "DejaVuSans-BoldOblique.ttf"],
    ),
    "georgia": (
        ["georgia.ttf", "Georgia.ttf", "LiberationSerif-Regular.ttf", "DejaVuSerif.ttf"],
        ["georgiab.ttf", "Georgia-Bold.ttf", "LiberationSerif-Bold.ttf", "DejaVuSerif-Bold.ttf"],
        ["georgiai.ttf", "Georgia-Italic.ttf", "LiberationSerif-Italic.ttf", "DejaVuSerif-Italic.ttf"],
        ["georgiaz.ttf", "Georgia-BoldItalic.ttf", "LiberationSerif-BoldItalic.ttf", "DejaVuSerif-BoldItalic.ttf"],
    ),
    "calibri": (
        ["calibri.ttf", "Carlito-Regular.ttf", "LiberationSans-Regular.ttf"],
        ["calibrib.ttf", "Carlito-Bold.ttf", "LiberationSans-Bold.ttf"],
        ["calibrii.ttf", "Carlito-Italic.ttf", "LiberationSans-Italic.ttf"],
        ["calibriz.ttf", "Carlito-BoldItalic.ttf", "LiberationSans-BoldItalic.ttf"],
    ),
    "segoe": (
        ["segoeui.ttf", "LiberationSans-Regular.ttf"],
        ["segoeuib.ttf", "LiberationSans-Bold.ttf"],
        ["segoeuii.ttf", "LiberationSans-Italic.ttf"],
        ["segoeuiz.ttf", "LiberationSans-BoldItalic.ttf"],
    ),
    "jetbrains": (
        ["JetBrainsMono-Regular.ttf", "consola.ttf", "LiberationMono-Regular.ttf", "DejaVuSansMono.ttf"],
        ["JetBrainsMono-Bold.ttf", "consolab.ttf", "LiberationMono-Bold.ttf", "DejaVuSansMono-Bold.ttf"],
        ["JetBrainsMono-Italic.ttf", "consolai.ttf", "LiberationMono-Italic.ttf", "DejaVuSansMono-Oblique.ttf"],
        ["JetBrainsMono-BoldItalic.ttf", "consolaz.ttf", "LiberationMono-BoldItalic.ttf", "DejaVuSansMono-BoldOblique.ttf"],
    ),
    "roboto_mono": (
        ["RobotoMono-Regular.ttf", "consola.ttf", "LiberationMono-Regular.ttf", "DejaVuSansMono.ttf"],
        ["RobotoMono-Bold.ttf", "consolab.ttf", "LiberationMono-Bold.ttf", "DejaVuSansMono-Bold.ttf"],
        ["RobotoMono-Italic.ttf", "consolai.ttf", "LiberationMono-Italic.ttf", "DejaVuSansMono-Oblique.ttf"],
        ["RobotoMono-BoldItalic.ttf", "consolaz.ttf", "LiberationMono-BoldItalic.ttf", "DejaVuSansMono-BoldOblique.ttf"],
    ),
    "merriweather": (
        ["Merriweather-Regular.ttf", "georgia.ttf", "LiberationSerif-Regular.ttf"],
        ["Merriweather-Bold.ttf", "georgiab.ttf", "LiberationSerif-Bold.ttf"],
        ["Merriweather-Italic.ttf", "georgiai.ttf", "LiberationSerif-Italic.ttf"],
        ["Merriweather-BoldItalic.ttf", "georgiaz.ttf", "LiberationSerif-BoldItalic.ttf"],
    ),
    "lora": (
        ["Lora-Regular.ttf", "georgia.ttf", "LiberationSerif-Regular.ttf"],
        ["Lora-Bold.ttf", "georgiab.ttf", "LiberationSerif-Bold.ttf"],
        ["Lora-Italic.ttf", "georgiai.ttf", "LiberationSerif-Italic.ttf"],
        ["Lora-BoldItalic.ttf", "georgiaz.ttf", "LiberationSerif-BoldItalic.ttf"],
    ),
    "playfair": (
        ["PlayfairDisplay-Regular.ttf", "georgia.ttf", "LiberationSerif-Regular.ttf"],
        ["PlayfairDisplay-Bold.ttf", "georgiab.ttf", "LiberationSerif-Bold.ttf"],
        ["PlayfairDisplay-Italic.ttf", "georgiai.ttf", "LiberationSerif-Italic.ttf"],
        ["PlayfairDisplay-BoldItalic.ttf", "georgiaz.ttf", "LiberationSerif-BoldItalic.ttf"],
    ),
    "montserrat": (
        ["Montserrat-Regular.ttf", "LiberationSans-Regular.ttf"],
        ["Montserrat-Bold.ttf", "LiberationSans-Bold.ttf"],
        ["Montserrat-Italic.ttf", "LiberationSans-Italic.ttf"],
        ["Montserrat-BoldItalic.ttf", "LiberationSans-BoldItalic.ttf"],
    ),
    "poppins": (
        ["Poppins-Regular.ttf", "LiberationSans-Regular.ttf"],
        ["Poppins-Bold.ttf", "LiberationSans-Bold.ttf"],
        ["Poppins-Italic.ttf", "LiberationSans-Italic.ttf"],
        ["Poppins-BoldItalic.ttf", "LiberationSans-BoldItalic.ttf"],
    ),
    "lato": (
        ["Lato-Regular.ttf", "LiberationSans-Regular.ttf"],
        ["Lato-Bold.ttf", "LiberationSans-Bold.ttf"],
        ["Lato-Italic.ttf", "LiberationSans-Italic.ttf"],
        ["Lato-BoldItalic.ttf", "LiberationSans-BoldItalic.ttf"],
    ),
}


@lru_cache(maxsize=64)
def _build_font_index() -> Dict[str, str]:
    """Index available TTF/OTF files across search directories by lowercase basename."""
    index: Dict[str, str] = {}
    for root_dir in _FONT_SEARCH_DIRS:
        if not os.path.isdir(root_dir):
            continue
        for dirpath, _, filenames in os.walk(root_dir):
            for fname in filenames:
                low = fname.lower()
                if low.endswith((".ttf", ".otf")) and low not in index:
                    index[low] = os.path.join(dirpath, fname)
    return index


@lru_cache(maxsize=64)
def _font_preserves_ascii_space(path: str) -> bool:
    """
    Some legacy Microsoft TTF fonts alias U+0020 and U+00A0 to the same glyph,
    causing PyMuPDF's ToUnicode CMap to extract spaces as '\\xa0' and break text search.
    Verify once per font file that ASCII spaces extract back as regular ASCII spaces.
    """
    doc = None
    try:
        doc = fitz.open()
        page = doc.new_page()
        page.insert_font(fontname="Chk", fontfile=path)
        page.insert_text(fitz.Point(72, 72), "a b", fontsize=12, fontname="Chk")
        return "a b" in page.get_text()
    except Exception:
        return False
    finally:
        if doc is not None:
            doc.close()


def find_ttf_for_font(font_key: str, is_bold: bool = False, is_italic: bool = False) -> Optional[str]:
    """Return a matching TTF/OTF path for a non-Base14 UI font key if installed on the host."""
    key = (font_key or "").lower().strip().replace(" ", "_")
    if key in ("", "helv", "helvetica", "arial", "times", "tiro", "times_new_roman", "couri", "cour", "courier_new", "symbol", "zapf"):
        return None
    candidates_tuple = _TTF_CANDIDATES.get(key)
    if not candidates_tuple:
        return None
    idx = 3 if (is_bold and is_italic) else (1 if is_bold else (2 if is_italic else 0))
    candidates = candidates_tuple[idx]
    font_index = _build_font_index()
    for fname in candidates:
        path = font_index.get(fname.lower())
        if path and os.path.exists(path) and _font_preserves_ascii_space(path):
            return path
    return None


def resolve_page_font(
    page: fitz.Page,
    font_name: str,
    is_bold: bool = False,
    is_italic: bool = False,
) -> Tuple[str, Optional[str]]:
    """
    Resolve a font name + bold/italic flags to a usable PyMuPDF fontname on `page`.
    Embeds a matching TTF if a non-Base14 family is requested and available; otherwise
    falls back cleanly to Base14 (`helv`/`tiro`/`cour` variants).
    Returns `(effective_fontname, embedded_fontfile_or_None)`.
    """
    base14 = normalize_font_name(font_name, is_bold=is_bold, is_italic=is_italic)
    ttf_path = find_ttf_for_font(font_name, is_bold=is_bold, is_italic=is_italic)
    if not ttf_path:
        return base14, None

    slug = re.sub(r"[^a-z0-9]", "", (font_name or "custom").lower())[:12]
    suffix = ("bi" if (is_bold and is_italic) else ("b" if is_bold else ("i" if is_italic else "r")))
    reg_name = f"uf_{slug}_{suffix}"
    try:
        existing_names = {f[4] for f in (page.get_fonts() or []) if len(f) > 4}
        if reg_name not in existing_names:
            page.insert_font(fontname=reg_name, fontfile=ttf_path)
        return reg_name, ttf_path
    except Exception:
        return base14, None


def measure_text_width(text: str, fontname: str, fontsize: float, fontfile: Optional[str] = None) -> float:
    """Measure string width accurately for either Base14 or embedded TTF fonts."""
    try:
        if fontfile:
            return fitz.Font(fontfile=fontfile).text_length(text, fontsize=fontsize)
        return fitz.get_text_length(text, fontname=fontname, fontsize=fontsize)
    except Exception:
        return len(text) * fontsize * 0.55


def extract_font_family_and_weight(raw_font: str, flags: int = 0) -> Tuple[str, int, str]:
    """Extract clean font family, numeric weight (100-900), and style (normal/italic) from font name and flags."""
    if not raw_font:
        return ("Helvetica", 400, "normal")

    clean = raw_font.strip()
    if "+" in clean and len(clean.split("+")[0]) == 6:
        clean = clean.split("+", 1)[1]

    fn_lower = clean.lower()
    is_italic = bool(flags & 2) or ("italic" in fn_lower) or ("oblique" in fn_lower) or ("-it" in fn_lower)
    style = "italic" if is_italic else "normal"

    is_bold_flag = bool(flags & 16)
    if "black" in fn_lower or "heavy" in fn_lower:
        weight = 900
    elif "extrabold" in fn_lower or "ultrabold" in fn_lower:
        weight = 800
    elif "semibold" in fn_lower or "demibold" in fn_lower:
        weight = 600
    elif "bold" in fn_lower or is_bold_flag or "-bo" in fn_lower:
        weight = 700
    elif "medium" in fn_lower:
        weight = 500
    elif "light" in fn_lower or "thin" in fn_lower or "hairline" in fn_lower:
        weight = 300
    else:
        weight = 400

    base_name = re.split(r"[-_,]", clean)[0]
    base_name = re.sub(r"(PSMT|PS|MT|OTF|TTF|Pro|Std)$", "", base_name, flags=re.IGNORECASE).strip()
    spaced_name = re.sub(r"([a-z])([A-Z])", r"\1 \2", base_name)

    lower_spaced = spaced_name.lower().replace(" ", "")
    family_map = [
        (("times", "roman"), "Times New Roman"),
        (("arial",), "Arial"),
        (("helv",), "Helvetica"),
        (("calibri", "aptos"), "Calibri"),
        (("courier",), "Courier New"),
        (("segoe",), "Segoe UI"),
        (("opensans",), "Open Sans"),
        (("inter",), "Inter"),
        (("montserrat",), "Montserrat"),
        (("poppins",), "Poppins"),
        (("lato",), "Lato"),
        (("georgia",), "Georgia"),
        (("garamond",), "Garamond"),
        (("merriweather",), "Merriweather"),
        (("playfair",), "Playfair Display"),
        (("lora",), "Lora"),
        (("verdana",), "Verdana"),
        (("tahoma",), "Tahoma"),
        (("trebuchet",), "Trebuchet MS"),
        (("centurygothic",), "Century Gothic"),
        (("jetbrains",), "JetBrains Mono"),
        (("consolas",), "Consolas"),
    ]

    if "roboto" in lower_spaced and "mono" in lower_spaced:
        family = "Roboto Mono"
    elif "roboto" in lower_spaced:
        family = "Roboto"
    elif "fira" in lower_spaced:
        family = "Fira Code" if "code" in lower_spaced else "Fira Sans"
    else:
        family = None
        for needles, label in family_map:
            if any(n in lower_spaced for n in needles):
                family = label
                break
        if family is None:
            family = spaced_name or "Helvetica"

    return (family, weight, style)


def normalize_font_name(font_name: str, is_bold: bool = False, is_italic: bool = False) -> str:
    """Map generic / css font names and style flags to PyMuPDF standard 14 font identifiers."""
    if not font_name:
        base = "helv"
    else:
        fn = font_name.lower().strip()
        if "bold" in fn or "-bo" in fn or "black" in fn or "heavy" in fn or fn == "b" or fn in ["hebo", "tibo", "cobo"]:
            is_bold = True
        if "italic" in fn or "oblique" in fn or "-it" in fn or fn == "i" or fn in ["heit", "tiit", "coit"]:
            is_italic = True

        if any(k in fn for k in ("time", "roman", "serif", "tiro", "georgia", "merriweather", "playfair", "lora", "garamond")):
            base = "times"
        elif any(k in fn for k in ("courier", "mono", "typewriter", "cour", "jetbrains", "consolas", "robotomono")):
            base = "couri"
        elif "symbol" in fn:
            return "symbol"
        elif "zapf" in fn:
            return "zapf"
        else:
            base = "helv"

    if base == "helv":
        if is_bold and is_italic:
            return "hebi"
        if is_bold:
            return "hebo"
        if is_italic:
            return "heit"
        return "helv"
    if base in ("times", "tiro"):
        if is_bold and is_italic:
            return "tibi"
        if is_bold:
            return "tibo"
        if is_italic:
            return "tiit"
        return "tiro"
    if base in ("couri", "cour"):
        if is_bold and is_italic:
            return "cobi"
        if is_bold:
            return "cobo"
        if is_italic:
            return "coit"
        return "cour"
    return "helv"
