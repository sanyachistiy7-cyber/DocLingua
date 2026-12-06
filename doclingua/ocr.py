"""OCR for scanned / image-only PDF pages (PaddleOCR) -> text lines in PDF points."""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import fitz

# PaddleX checks model hosters on first use; keep offline-friendly.
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
os.environ.setdefault("DISABLE_MODEL_SOURCE_CHECK", "True")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Line:
    text: str
    bbox: Tuple[float, float, float, float]
    font_size: float
    font: str = ""
    flags: int = 0
    page_num: int = 0


_WS_RE = re.compile(r"[ \t]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


# Characters illegal in XML 1.0 (python-docx / lxml explode on them)
_XML_BAD_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ufeff\ufffe\uffff]"
)


def clean_text(text: str) -> str:
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)
    # PDFs sometimes inject NULL / control chars into the text layer
    text = text.replace("\x00", "")
    text = _XML_BAD_RE.sub("", text)
    text = text.replace("\u00ad", "")  # soft hyphen
    text = text.replace("\u200b", "")  # zero-width space
    text = text.replace("\r", "\n")
    text = _WS_RE.sub(" ", text)
    text = _MULTI_NL_RE.sub("\n\n", text)
    return text.strip()


def join_lines(texts: List[str]) -> str:
    """Join visual lines into a paragraph, fixing end-of-line hyphenation."""
    if not texts:
        return ""
    out = texts[0].rstrip()
    for nxt in texts[1:]:
        nxt = nxt.strip()
        if not nxt:
            continue
        # "struc-\n ture" -> "structure"
        if (
            out.endswith("-")
            and len(out) > 1
            and out[-2].isalpha()
            and nxt[:1].islower()
        ):
            out = out[:-1] + nxt
        else:
            out = out + " " + nxt
    return clean_text(out)

# ---------------------------------------------------------------------------
# OCR for scanned / image-only PDFs (no text layer)
# ---------------------------------------------------------------------------

_OCR_ENGINES: Dict[str, object] = {}
# PaddleOCR is not thread-safe and loads slowly - one engine per language,
# one inference at a time.
_OCR_LOCK = threading.Lock()
# document language -> PaddleOCR recognition model
_PADDLE_LANG = {
    "en": "en",
    "ru": "ru",
    "uk": "uk",
    "de": "german",
    "fr": "french",
    "es": "latin",
    "it": "latin",
    "pt": "latin",
    "pl": "latin",
    "nl": "latin",
    "cs": "latin",
    "tr": "latin",
    "zh": "ch",
    "ja": "japan",
    "ko": "korean",
    "ar": "arabic",
}
_OCR_ZOOM = 3.0  # base raster scale; low-res scans get more (see extract_lines_ocr)
# Native text shorter than this -> try OCR
_OCR_MIN_NATIVE_CHARS = 40
_OCR_MIN_NATIVE_LINES = 2
_OCR_SCORE_MIN = 0.40
# Target long edge (px) for OCR raster - upscale tiny scan embeds.
# Stay under PaddleOCR max_side_limit (4000) to avoid a second downscale.
_OCR_TARGET_LONG_EDGE = 3600


def _page_native_text_len(page: fitz.Page) -> int:
    try:
        return len((page.get_text("text") or "").strip())
    except Exception:
        return 0


def page_needs_ocr(page: fitz.Page, lines: List[Line]) -> bool:
    """True when the PDF text layer is missing or useless (scan / photo)."""
    if len(lines) < _OCR_MIN_NATIVE_LINES:
        return True
    chars = sum(len(ln.text) for ln in lines)
    if chars < _OCR_MIN_NATIVE_CHARS:
        return True
    # nearly empty extractable text on a page that has bitmaps
    native = _page_native_text_len(page)
    if native < _OCR_MIN_NATIVE_CHARS:
        try:
            imgs = page.get_image_info(xrefs=True) or []
        except Exception:
            imgs = []
        if imgs:
            return True
    return False


def _get_ocr_engine(lang: str = "en"):
    """Lazy PaddleOCR per recognition language (call under _OCR_LOCK)."""
    plang = _PADDLE_LANG.get((lang or "en").lower(), "en")
    engine = _OCR_ENGINES.get(plang)
    if engine is not None:
        return engine
    try:
        from paddleocr import PaddleOCR
    except ImportError as e:
        raise RuntimeError(
            "PaddleOCR is required for scanned PDFs. "
            "Install: pip install paddleocr paddlepaddle"
        ) from e

    engine = PaddleOCR(
        lang=plang,
        use_doc_orientation_classify=False,
        use_doc_unwarping=False,
        use_textline_orientation=False,
    )
    _OCR_ENGINES[plang] = engine
    return engine


def _poly_to_bbox(poly) -> Tuple[float, float, float, float]:
    """OCR poly (N×2) or box [x0,y0,x1,y1] -> axis-aligned bbox in image px."""
    import numpy as np

    arr = np.asarray(poly, dtype=float)
    if arr.ndim == 1 and arr.size >= 4:
        x0, y0, x1, y1 = float(arr[0]), float(arr[1]), float(arr[2]), float(arr[3])
        return x0, y0, x1, y1
    xs = arr[:, 0]
    ys = arr[:, 1]
    return float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())


def _ocr_zoom_for_page(page: fitz.Page, base: float = _OCR_ZOOM) -> float:
    """
    Pick raster zoom so the page long-edge is ~_OCR_TARGET_LONG_EDGE px.
    Caps so PaddleOCR never receives >4000 on a side (avoids double resize).
    """
    pr = page.rect
    page_long = max(float(pr.width), float(pr.height), 1.0)
    # hard cap: page_long * zoom <= _OCR_TARGET_LONG_EDGE
    zoom_cap = _OCR_TARGET_LONG_EDGE / page_long
    zoom = max(1.5, min(float(base), zoom_cap))

    try:
        infos = page.get_image_info(xrefs=True) or []
    except Exception:
        infos = []
    if not infos:
        return zoom

    # Prefer the largest placed image (typical scan)
    best = max(
        infos,
        key=lambda info: float(info.get("width") or 0) * float(info.get("height") or 0),
    )
    iw = float(best.get("width") or 0)
    ih = float(best.get("height") or 0)
    long_src = max(iw, ih, 1.0)
    # upsample low-res embeds, but never past page zoom_cap
    if long_src < 1400:
        need = min(zoom_cap, max(zoom, (_OCR_TARGET_LONG_EDGE * 0.85) / page_long))
        return max(zoom, need)
    # dense enough source - moderate zoom is enough
    return min(zoom_cap, max(zoom, 2.5))


def _preprocess_ocr_image(img):
    """
    Light enhancement for scanned / photo PDFs before PaddleOCR.
    CLAHE contrast + mild denoise; upscale if still short of target edge.
    """
    import numpy as np

    try:
        import cv2
    except ImportError:
        return img

    arr = np.asarray(img)
    if arr.ndim == 2:
        gray = arr
    elif arr.shape[2] == 4:
        gray = cv2.cvtColor(arr, cv2.COLOR_RGBA2GRAY)
    else:
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)

    h, w = gray.shape[:2]
    long_edge = max(h, w)
    # Upscale tiny scan embeds aggressively (cubic); cap at 3600
    if long_edge < 3600:
        scale = min(3600 / float(long_edge), 8.0)
        if scale > 1.05:
            gray = cv2.resize(
                gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
            )
    elif long_edge > 4000:
        scale = 4000 / float(long_edge)
        gray = cv2.resize(
            gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA
        )

    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8))
    gray = clahe.apply(gray)
    gray = cv2.bilateralFilter(gray, d=5, sigmaColor=40, sigmaSpace=40)
    # unsharp mask - helps ALL-CAPS body on soft JPEGs
    blur = cv2.GaussianBlur(gray, (0, 0), 1.0)
    gray = cv2.addWeighted(gray, 1.35, blur, -0.35, 0)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)


# Words glued together on low-DPI ALL-CAPS scans.
_OCR_REPAIR_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"\bINTHE\b"), "IN THE"),
    (re.compile(r"\bTOTHE\b"), "TO THE"),
    (re.compile(r"\bOFTHE\b"), "OF THE"),
    (re.compile(r"\bANDTHE\b"), "AND THE"),
    (re.compile(r"\bFORTHE\b"), "FOR THE"),
    (re.compile(r"\bBYTHE\b"), "BY THE"),
    (re.compile(r"\bTTHE\b"), "THE"),
    (re.compile(r"\bTHIE\b"), "THE"),
]


def repair_ocr_text(text: str) -> str:
    """Fix frequent OCR splits / typos without changing real content."""
    if not text:
        return ""
    t = text
    for pat, repl in _OCR_REPAIR_PATTERNS:
        t = pat.sub(repl, t)
    # collapse spaces left by fragment joins
    t = _WS_RE.sub(" ", t)
    return t.strip()


def _merge_ocr_word_boxes(
    items: List[Tuple[Tuple[float, float, float, float], str, float]],
) -> List[Tuple[Tuple[float, float, float, float], str, float]]:
    """
    PaddleOCR often returns word/fragment boxes. Merge into visual lines
    by vertical proximity, left->right.
    """
    if not items:
        return []

    enriched = []
    for bbox, text, score in items:
        x0, y0, x1, y1 = bbox
        h = max(y1 - y0, 1.0)
        yc = (y0 + y1) / 2.0
        enriched.append((yc, x0, h, bbox, text, score))

    enriched.sort(key=lambda t: (round(t[0] / 4.0), t[1]))  # rough y buckets then x

    # median line height for tolerance (cap ratio - large upscales inflate boxes)
    heights = sorted(t[2] for t in enriched)
    med_h = heights[len(heights) // 2] if heights else 12.0
    y_tol = max(min(med_h * 0.45, med_h * 0.6 + 2.0), 4.0)

    lines_out: List[List[Tuple]] = []
    for yc, x0, h, bbox, text, score in enriched:
        placed = False
        for group in lines_out:
            # compare to group mean y
            gyc = sum(g[0] for g in group) / len(group)
            if abs(yc - gyc) <= y_tol:
                group.append((yc, x0, h, bbox, text, score))
                placed = True
                break
        if not placed:
            lines_out.append([(yc, x0, h, bbox, text, score)])

    merged: List[Tuple[Tuple[float, float, float, float], str, float]] = []
    for group in lines_out:
        group.sort(key=lambda t: t[1])  # x0
        texts: List[str] = []
        for _yc, _x0, _h, _bb, t, _s in group:
            t = (t or "").strip()
            if not t:
                continue
            if not texts:
                texts.append(t)
            elif texts[-1].endswith("-") and t[:1].islower():
                texts[-1] = texts[-1][:-1] + t
            else:
                texts.append(t)
        if not texts:
            continue
        x0 = min(g[3][0] for g in group)
        y0 = min(g[3][1] for g in group)
        x1 = max(g[3][2] for g in group)
        y1 = max(g[3][3] for g in group)
        score = sum(g[5] for g in group) / len(group)
        merged.append(((x0, y0, x1, y1), " ".join(texts), score))

    # reading order: top->bottom, left->right
    merged.sort(key=lambda it: (it[0][1], it[0][0]))
    return merged


def _raster_for_ocr(
    page: fitz.Page,
    zoom: float,
) -> Tuple[Optional[object], float, float, float, float, float, float]:
    """
    Build an RGB ndarray for OCR + mapping back to PDF points.

    Returns:
      img_rgb, pre_sx, pre_sy, origin_x, origin_y, scale_x, scale_y
    where PDF coords = origin + (px / pre_s) / scale
    and scale is pixels-per-point of the raster before preprocess.

    Prefer decoding the largest embedded scan image and upscaling it -
    better than rasterizing a whole A4 page at low effective DPI.
    """
    import numpy as np

    pr = page.rect
    # --- try dominant embedded image ---
    try:
        infos = page.get_image_info(xrefs=True) or []
    except Exception:
        infos = []

    if infos:
        best = max(
            infos,
            key=lambda info: float(info.get("width") or 0)
            * float(info.get("height") or 0),
        )
        bbox = best.get("bbox")
        xref = best.get("xref")
        iw = float(best.get("width") or 0)
        ih = float(best.get("height") or 0)
        if (
            bbox
            and len(bbox) >= 4
            and xref
            and iw >= 80
            and ih >= 80
        ):
            # cover ≥ 25% of page area -> treat as page scan
            cover = (
                (float(bbox[2]) - float(bbox[0]))
                * (float(bbox[3]) - float(bbox[1]))
                / max(float(pr.width) * float(pr.height), 1.0)
            )
            if cover >= 0.20:
                try:
                    meta = page.parent.extract_image(int(xref))
                    raw = meta.get("image")
                    if raw:
                        arr = np.frombuffer(raw, dtype=np.uint8)
                        import cv2

                        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                        if img is not None:
                            # BGR -> RGB
                            img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                            h0, w0 = img.shape[:2]
                            # map image pixels -> PDF placement
                            bx0, by0, bx1, by1 = (
                                float(bbox[0]),
                                float(bbox[1]),
                                float(bbox[2]),
                                float(bbox[3]),
                            )
                            place_w = max(bx1 - bx0, 1.0)
                            place_h = max(by1 - by0, 1.0)
                            # scale before preprocess: px per PDF point
                            sx = w0 / place_w
                            sy = h0 / place_h
                            img2 = _preprocess_ocr_image(img)
                            h1, w1 = img2.shape[:2]
                            return (
                                img2,
                                w1 / max(w0, 1),
                                h1 / max(h0, 1),
                                bx0,
                                by0,
                                sx,
                                sy,
                            )
                except Exception:
                    pass

    # --- fallback: full-page pixmap ---
    zoom = _ocr_zoom_for_page(page, base=zoom)
    try:
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    except Exception:
        return None, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0

    if pix.width < 8 or pix.height < 8:
        return None, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0

    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
        pix.height, pix.width, pix.n
    )
    if pix.n == 4:
        img = img[:, :, :3].copy()
    elif pix.n == 1:
        img = np.repeat(img, 3, axis=2)
    else:
        img = img.copy()

    h0, w0 = img.shape[0], img.shape[1]
    img2 = _preprocess_ocr_image(img)
    h1, w1 = img2.shape[:2]
    return img2, w1 / max(w0, 1), h1 / max(h0, 1), 0.0, 0.0, zoom, zoom


def _parse_ocr_results(results) -> List[Tuple[Tuple[float, float, float, float], str, float]]:
    """Normalize PaddleOCR 2.x / 3.x output -> list of (bbox_px, text, score)."""
    if not results:
        return []
    raw_items: List[Tuple[Tuple[float, float, float, float], str, float]] = []
    r0 = results[0]
    if hasattr(r0, "get") or isinstance(r0, dict):
        texts = list(r0.get("rec_texts") or [])
        scores = list(r0.get("rec_scores") or [])
        boxes = r0.get("rec_boxes")
        polys = r0.get("rec_polys") or r0.get("dt_polys")
        n = len(texts)
        for i in range(n):
            text = clean_text(str(texts[i] if texts[i] is not None else ""))
            if not text:
                continue
            score = float(scores[i]) if i < len(scores) else 1.0
            if score < _OCR_SCORE_MIN:
                continue
            if boxes is not None and len(boxes) > i:
                bbox = _poly_to_bbox(boxes[i])
            elif polys is not None and len(polys) > i:
                bbox = _poly_to_bbox(polys[i])
            else:
                continue
            raw_items.append((bbox, text, score))
    elif isinstance(r0, list):
        for entry in r0:
            if not entry or len(entry) < 2:
                continue
            box, payload = entry[0], entry[1]
            if isinstance(payload, (list, tuple)) and len(payload) >= 2:
                text, score = str(payload[0]), float(payload[1])
            else:
                text, score = str(payload), 1.0
            text = clean_text(text)
            if not text or score < _OCR_SCORE_MIN:
                continue
            raw_items.append((_poly_to_bbox(box), text, score))
    return raw_items


def extract_lines_ocr(
    page: fitz.Page,
    page_num: int,
    zoom: float = _OCR_ZOOM,
    lang: str = "en",
) -> List[Line]:
    """
    Rasterize page (or dominant scan image) and OCR -> List[Line] in PDF points.
    Used when the PDF has no usable text layer (scans, photos, image PDFs).
    font_size is the OCR line box height (not a typographic size).
    """
    img, pre_sx, pre_sy, origin_x, origin_y, scale_x, scale_y = _raster_for_ocr(
        page, zoom
    )
    if img is None:
        return []

    with _OCR_LOCK:
        engine = _get_ocr_engine(lang)
        try:
            results = engine.predict(img)
        except AttributeError:  # PaddleOCR 2.x
            results = engine.ocr(img)

    raw_items = _parse_ocr_results(results)
    if not raw_items:
        return []

    merged = _merge_ocr_word_boxes(raw_items)
    lines: List[Line] = []
    pr = page.rect
    for bbox_px, text, score in merged:
        # undo preprocess, then image/page scale -> PDF points
        x0 = origin_x + (bbox_px[0] / pre_sx) / scale_x
        y0 = origin_y + (bbox_px[1] / pre_sy) / scale_y
        x1 = origin_x + (bbox_px[2] / pre_sx) / scale_x
        y1 = origin_y + (bbox_px[3] / pre_sy) / scale_y
        x0 = max(0.0, min(x0, pr.width))
        x1 = max(0.0, min(x1, pr.width))
        y0 = max(0.0, min(y0, pr.height))
        y1 = max(0.0, min(y1, pr.height))
        if x1 - x0 < 1 or y1 - y0 < 1:
            continue
        text = repair_ocr_text(text)
        if not text:
            continue
        font_size = max(y1 - y0, 6.0)
        lines.append(
            Line(
                text=text,
                bbox=(x0, y0, x1, y1),
                font_size=font_size,
                font="ocr",
                flags=0,
                page_num=page_num,
            )
        )

    if lines:
        # body lines jitter by a few px - snap them to the median height
        heights = sorted(ln.font_size for ln in lines)
        med = heights[len(heights) // 2]
        for ln in lines:
            if med * 0.8 <= ln.font_size <= med * 1.25:
                ln.font_size = med
    return lines
