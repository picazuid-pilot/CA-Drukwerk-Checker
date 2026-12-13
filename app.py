"""
CA Drukwerk Checker v4 — meertalig
===================================
Controleert CA PI-drukwerk (flyers/posters) in meerdere talen op:
  - Verplicht: gebruik van een officieel CA-logo, onveranderd
  - Verplicht: de letterlijke verplichte traditie-zin (met spelfouttolerantie),
    voor talen waarvoor deze geverifieerd is geconfigureerd
  - Aanbevolen: "Georganiseerd door", adres/locatie/Zoomlink, datum & tijd
  - Waarschuwing: volledige namen (Traditie 12 - anonimiteit)
  - Print-gereedheid: CMYK + snijranden (alleen betrouwbaar te checken bij PDF)

Werkt volledig zonder externe API's (OCR + regex + fuzzy matching).
Optioneel kan een gratis/eigen OpenAI-compatibele API-sleutel worden
toegevoegd om de tekstcontrole te verfijnen (niet verplicht).

Taal- en interfaceteksten staan in i18n.py — zie dat bestand om een taal
aan te vullen of toe te voegen.
"""

import io
import os
import re
import json
import hashlib
import tempfile
from pathlib import Path
from difflib import SequenceMatcher

import numpy as np
import streamlit as st
from PIL import Image
import cv2

import importlib
import i18n
import foutmelder
# Streamlit houdt geïmporteerde modules in het geheugen. Na een update op
# Streamlit Cloud kon app.py daardoor nieuw zijn en i18n.py nog oud (je zag
# dan ruwe sleutels zoals 'logo_official_label'). Opnieuw laden is goedkoop.
i18n = importlib.reload(i18n)
foutmelder = importlib.reload(foutmelder)
from i18n import LANGUAGES, DEFAULT_LANGUAGE, TESSERACT_LANG, get_language_config, t  # noqa: E402

# ---- Optionele afhankelijkheden -------------------------------------------------
try:
    import pytesseract
    TESSERACT_AVAILABLE = True
except ImportError:
    TESSERACT_AVAILABLE = False

try:
    import fitz  # PyMuPDF
    PYMUPDF_AVAILABLE = True
except ImportError:
    PYMUPDF_AVAILABLE = False

try:
    import requests
    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

try:
    from streamlit_local_storage import LocalStorage
    LOCAL_STORAGE_AVAILABLE = True
except ImportError:
    LOCAL_STORAGE_AVAILABLE = False


# =============================================================================
# Configuratie / constanten
# =============================================================================

st.set_page_config(page_title="CA Drukwerk Checker", page_icon="✅", layout="wide")

BLEED_TOOL_URL = "https://bleed-cmyk-builderpy-ecaauj8zkjwrhhivxmilqq.streamlit.app/"
TRANSLATION_REQUEST_EMAIL = "picazuid@gmail.com"
APP_URL = "https://ca-drukwerk-checker-7r29ys99cuhl82pvp946kc.streamlit.app/"

# Naam waaronder een (optioneel onthouden) API-sleutel in de localStorage van
# de BROWSER van de gebruiker staat. Nooit op de server: andere bezoekers of
# andere computers zien deze waarde dus niet.
AI_KEY_STORAGE_NAME = "ca_checker_ai_api_key"

# OCR/typfout-gevoelige tekens die vaak verward worden met cijfers
_DIGIT_LOOKALIKES = {
    "o": "0", "O": "0",
    "i": "1", "I": "1", "l": "1", "L": "1",
    "s": "5", "S": "5",
    "b": "8", "B": "8",
}

# Formaten die we herkennen als "standaard papierformaat zonder bleed" (mm, staand+liggend)
STANDARD_SIZES_MM = [
    (105, 148), (148, 105),  # A6
    (148, 210), (210, 148),  # A5
    (210, 297), (297, 210),  # A4
    (297, 420), (420, 297),  # A3
]


# =============================================================================
# Hulpfuncties: bestand inladen (afbeelding of PDF)
# =============================================================================

def load_uploaded_file(uploaded_file):
    """
    Laadt het geüploade bestand.
    Retourneert (pil_image_voor_analyse, is_pdf, pdf_bytes_of_None)
    """
    suffix = Path(uploaded_file.name).suffix.lower()
    raw_bytes = uploaded_file.getvalue()

    if suffix == ".pdf":
        if not PYMUPDF_AVAILABLE:
            return None, True, raw_bytes
        doc = fitz.open(stream=raw_bytes, filetype="pdf")
        page = doc[0]
        # Render op 300 DPI voor scherpe OCR/logo-detectie
        zoom = 300 / 72
        mat = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=mat, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        doc.close()
        return img, True, raw_bytes
    else:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        return img, False, None



# =============================================================================
# Logo-verificatie (op basis van vervangbare officiële PDF-referenties)
# =============================================================================
# Dit vervangt de eerdere aanpak (vergelijken tegen 12 kleurvarianten als PNG).
# In plaats daarvan wordt het logo dat op de flyer staat rechtstreeks getoetst
# aan wat de merkrichtlijnen voorschrijven (zie de C.A. Brand Guide):
#   - het logo moet ONVERANDERD zijn: geen vervorming, geen andere verhoudingen
#   - de inkt (ring, letters, tekst) moet één egale kleur zijn — geen effecten
#   - alles BINNEN de buitenste cirkel dat geen inkt is (de 'gaten' tussen de
#     letters/ringen) moet ook één egale kleur zijn — er mag dus geen foto,
#     patroon of kleurverloop doorheen het logo schijnen
#   - alles BUITEN de buitenste cirkel is vrij (dat hoort niet bij het logo)
#
# De referentie komt uit twee (of vier) vervangbare PDF-bestanden per taal, in
# logo_reference/<taalcode>/: telkens een 'inner'- en 'outer'-TM/®-variant
# (het ™- of ®-teken staat resp. binnen of buiten de buitenste ring). Een
# andere taal/regio kan die PDF's simpelweg vervangen door hun eigen
# officiële logo-PDF's, met dezelfde bestandsnaamconventie:
#   <iets>_TM_inner.pdf / <iets>_TM_outer.pdf / <iets>_R_inner.pdf / <iets>_R_outer.pdf
# (matching is niet hoofdlettergevoelig en zoekt naar 'inner'/'outer' en
# 'tm'/'r' als losse woorden in de bestandsnaam)

LOGO_REFERENCE_ROOT = Path(__file__).parent / "logo_reference"
LOGO_REFERENCE_DPI = 100          # resolutie waarop de PDF-referentie gerasterd wordt
LOGO_REFERENCE_FIXED_SIZE = 220   # vaste werkgrootte voor alle vergelijkingen (snelheid + consistentie)
LOGO_REFERENCE_PAD = 1.05         # kleine marge rond de buitenste cirkel bij het uitsnijden
# Ophogen bij elke structurele wijziging aan load_logo_reference() (bv. een
# nieuwe/andere sleutel in de teruggegeven dict). Dit dwingt de cache hieronder
# af te breken, zelfs als de PDF-bestanden zelf ongewijzigd blijven — dit is
# precies de klasse bug die eerder een KeyError veroorzaakte toen de cache
# een dict van een oudere codeversie bleef vasthouden.
LOGO_REFERENCE_SCHEMA_VERSION = 1

# Drempels, empirisch bepaald op echt fotografeerd/gescand drukwerk (zie
# projectnotities): dunne inktlijnen scoren door hun grotere rand-t.o.v.-
# oppervlakte-verhouding altijd lager op 'egale kleur' dan een vlak gat-gebied,
# dus de inkt-drempel ligt bewust lager dan de gat-drempel.
GAP_COLOR_DIST_THRESHOLD = 40
GAP_UNIFORM_MIN_FRACTION = 0.65

# Minimale vormscore tegen het officiële logo van de gekozen taal om als
# "officieel, onveranderd" te tellen. Gemeten op echte flyers: officiële
# logo's scoren 0,87-0,99; nagetekende logo's en logo's met ® i.p.v. ™
# 0,62-0,86 (die laatste worden ook apart herkend, zie _detect_registered_mark).
LOGO_OFFICIAL_MIN_SCORE = 0.80
# Onder deze score is er geen CA-logo herkend.
LOGO_FOUND_MIN_SCORE = 0.35
# Een logo van een andere taal geldt als "andere taal" als het daar minstens
# zoveel beter op lijkt dan op het logo van de gekozen taal.
LOGO_WRONG_LANGUAGE_MARGIN = 0.05
LOGO_WRONG_LANGUAGE_MIN_SCORE = 0.55
INK_COLOR_DIST_THRESHOLD = 40
INK_UNIFORM_MIN_FRACTION = 0.35
ASPECT_RATIO_TOLERANCE = 0.08     # max. 8% afwijking tussen breedte/hoogte-as toegestaan


def _prep_edges(gray_array, blur_ksize=3):
    """Canny edge-map, licht geblurd zodat kleine drukwerkartefacten geen ruis geven."""
    blurred = cv2.GaussianBlur(gray_array, (blur_ksize, blur_ksize), 0)
    return cv2.Canny(blurred, 50, 150)


def _soft_edges(edges, k=13):
    """Vervaagt een binaire randenkaart tot een vloeiende 'randkans'-kaart,
    zodat vormvergelijking tolerant is voor kleine misalignment (JPEG-
    compressie, lichte schaalafwijking) zonder de algehele vorm te verliezen."""
    return cv2.GaussianBlur(edges.astype(np.float32), (k, k), 0)


def _classify_reference_filename(stem: str):
    """Leidt (mark_type, position) af uit een referentie-bestandsnaam, bv.
    '..._Transparent_Background_-_Outer_TM' -> ('tm', 'outer')."""
    lower = stem.lower()
    if re.search(r"(^|[_\-\s])tm([_\-\s]|$)", lower) or lower.endswith("tm"):
        mark = "tm"
    elif re.search(r"(^|[_\-\s])r([_\-\s]|$)", lower) or lower.endswith("_r"):
        mark = "r"
    else:
        mark = "tm"
    position = "outer" if "outer" in lower else ("inner" if "inner" in lower else "onbekend")
    return mark, position


def _find_outer_ring(ink_mask_uint8):
    """Vindt de buitenste ring van het logo-ontwerp: de contour met de
    grootste 'minEnclosingCircle'-straal. Dit isoleert bewust de hoofdring
    van een eventueel los ™/®-teken dat buiten de ring kan staan (dat teken
    is fysiek klein, dus zijn eigen omcirkelende straal is nooit de grootste)."""
    contours, _ = cv2.findContours(ink_mask_uint8, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    best = max(contours, key=lambda c: cv2.minEnclosingCircle(c)[1])
    (cx, cy), r = cv2.minEnclosingCircle(best)
    return cx, cy, r


def load_logo_reference(path: Path, fixed_size=LOGO_REFERENCE_FIXED_SIZE, pad=LOGO_REFERENCE_PAD):
    """
    Rasterizeert een referentie-PDF (met transparantie) en bouwt daaruit:
      - ink_mask:   waar de inkt (ring/letters/tekst) staat, binnen de buitenste cirkel
      - gap_mask:   waar geen inkt is maar wel binnen de buitenste cirkel (moet 1 kleur zijn)
      - soft_edges: vervaagde randenkaart voor vormvergelijking
    Alles op een vaste, vierkante werkgrootte zodat elke kandidaat op de
    pagina er 1-op-1 mee te vergelijken is (zie score_logo_candidate).
    """
    doc = fitz.open(str(path))
    page = doc[0]
    zoom = LOGO_REFERENCE_DPI / 72
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=True)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n).copy()
    doc.close()

    alpha = arr[:, :, 3]
    ink_full = (alpha > 128).astype(np.uint8)

    ring = _find_outer_ring(ink_full)
    if ring is None:
        return None
    cx, cy, r = ring

    half = int(r * pad)
    x0, y0 = max(0, int(cx - half)), max(0, int(cy - half))
    x1, y1 = int(cx + half), int(cy + half)
    crop_ink = ink_full[y0:y1, x0:x1]
    if crop_ink.size == 0:
        return None

    yy, xx = np.mgrid[0:crop_ink.shape[0], 0:crop_ink.shape[1]]
    local_cx, local_cy = cx - x0, cy - y0
    dist = np.sqrt((xx - local_cx) ** 2 + (yy - local_cy) ** 2)
    circle_mask = dist <= r

    ink_mask = (crop_ink > 0) & circle_mask
    gap_mask = circle_mask & ~ink_mask

    ink_small = cv2.resize(ink_mask.astype(np.uint8), (fixed_size, fixed_size),
                            interpolation=cv2.INTER_NEAREST).astype(bool)
    gap_small = cv2.resize(gap_mask.astype(np.uint8), (fixed_size, fixed_size),
                            interpolation=cv2.INTER_NEAREST).astype(bool)
    circle_small = cv2.resize(circle_mask.astype(np.uint8), (fixed_size, fixed_size),
                               interpolation=cv2.INTER_NEAREST).astype(bool)

    edges = _prep_edges(cv2.resize(crop_ink * 255, (fixed_size, fixed_size)))
    soft = _soft_edges(edges)

    mark, position = _classify_reference_filename(path.stem)

    return {
        "name": path.stem, "mark": mark, "position": position,
        "ink_mask": ink_small, "gap_mask": gap_small, "circle_mask": circle_small,
        "soft_edges": soft,
    }


def load_logo_references(folder: Path):
    """
    Laadt alle referentie-PDF's uit de map (elk los te vervangen door de
    officiële logo-PDF van een andere taal/regio, zelfde bestandsnaamconventie).

    Elke referentie wordt gecachet op basis van de INHOUD van het PDF-bestand
    (md5-hash) plus een schemaversie — niet op basis van het bestandspad alleen.
    Dat betekent: vervang je het PDF-bestand door een andere taalversie, dan
    wordt die automatisch opnieuw ingeladen (de hash verandert), en verandert
    de interne structuur van load_logo_reference() ooit, dan breekt het ophogen
    van LOGO_REFERENCE_SCHEMA_VERSION de cache eveneens af. Dat voorkomt de
    eerdere klasse bug waarbij een gecachete, verouderde datastructuur bleef
    hangen na een codewijziging.
    """
    references = []
    if not folder.exists():
        return references
    for path in sorted(folder.glob("*.pdf")):
        try:
            file_hash = hashlib.md5(path.read_bytes()).hexdigest()
            ref = _load_logo_reference_cached(str(path), file_hash, LOGO_REFERENCE_SCHEMA_VERSION)
            if ref is not None:
                references.append(ref)
        except Exception:
            continue
    return references


@st.cache_resource(show_spinner=False)
def _load_logo_reference_cached(path_str: str, file_hash: str, schema_version: int):
    return load_logo_reference(Path(path_str))


def _color_uniformity(pixels_rgb, close_thresh):
    """
    Robuuste 'is dit in essentie 1 egale kleur'-metriek: gebruikt de MEDIAAN
    (niet het gemiddelde) als referentiekleur, omdat een minderheid rand-/
    antialiasing-pixels het gemiddelde anders scheeftrekt terwijl de mediaan
    gewoon de dominante kleur blijft weerspiegelen. Retourneert de fractie
    pixels die dicht bij die mediaankleur ligt, plus de mediaankleur zelf.
    """
    if len(pixels_rgb) < 20:
        return None, None
    median_color = np.median(pixels_rgb, axis=0)
    dist = np.linalg.norm(pixels_rgb.astype(float) - median_color, axis=1)
    fraction_close = float((dist < close_thresh).mean())
    return fraction_close, median_color.astype(int).tolist()


def _ink_uniformity(ink_pixels, gap_color, close_thresh=INK_COLOR_DIST_THRESHOLD):
    """
    Is de inkt van het logo 1 egale kleur? Net als _color_uniformity, maar
    tolerant voor anti-aliasing: bij dunne lijnen (kleine logo's, JPEG,
    witte letters op een groen vlak) zijn veel inktpixels een MENGKLEUR van
    inkt en achtergrond. Die liggen kleurkundig op de rechte lijn tussen de
    twee kleuren en tellen hier als in orde. Effecten zoals een verloop,
    schaduw of foto geven kleuren buiten die lijn en tellen niet mee.
    """
    if gap_color is None or len(ink_pixels) < 20:
        return _color_uniformity(ink_pixels, close_thresh)
    px = ink_pixels.astype(float)
    g = np.array(gap_color, float)
    d = np.linalg.norm(px - g, axis=1)
    strong = px[d >= max(close_thresh, np.percentile(d, 70))]
    if len(strong) < 10:
        return _color_uniformity(ink_pixels, close_thresh)
    ink = np.median(strong, axis=0)
    axis = ink - g
    n2 = float(axis @ axis)
    if n2 < close_thresh ** 2:
        return _color_uniformity(ink_pixels, close_thresh)
    t = np.clip(((px - g) @ axis) / n2, 0.0, 1.2)
    residual = np.linalg.norm(px - (g + t[:, None] * axis), axis=1)
    considered = t >= 0.25            # pixels die vooral achtergrond zijn (uitlijning) niet meetellen
    if considered.sum() < 10:
        return _color_uniformity(ink_pixels, close_thresh)
    return float((residual[considered] < close_thresh).mean()), ink.astype(int).tolist()


def _aspect_ratio_check(region_gray, tolerance=ASPECT_RATIO_TOLERANCE):
    """
    Controleert of de gevonden logo-regio niet is uitgerekt/vervormd: fit een
    ellips op de grootste rand-contour in de regio en vergelijk de lange en
    korte as. Een onvervormd (cirkelvormig) logo geeft een as-verhouding
    dicht bij 1.0; een horizontaal of verticaal uitgerekt logo wijkt af.
    """
    edges = _prep_edges(region_gray)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    contours = [c for c in contours if len(c) >= 5]
    if not contours:
        return None, None
    largest = max(contours, key=cv2.contourArea)
    if cv2.contourArea(largest) < 500:
        # Val terug op de grootste beschikbare contour, ook al is die klein
        largest = max(contours, key=len)
    try:
        (_, _), (major, minor), _ = cv2.fitEllipse(largest)
    except cv2.error:
        return None, None
    if major == 0 or minor == 0:
        return None, None
    ratio = max(major, minor) / min(major, minor)
    deviation = ratio - 1.0
    ok = deviation <= tolerance
    return ok, round(ratio, 3)


def _refine_circle_candidate(page_gray, cx, cy, r, pad=1.3):
    """
    Verfijnt een ruwe Hough-cirkelschatting tot de precieze buitenste ring.

    Hough-cirkeldetectie geeft een goede eerste locatie, maar de straal kan
    een paar procent afwijken van de werkelijke ringrand — genoeg om de dunne
    inktlijnen (ring/tekst) net verkeerd uit te lijnen bij het samplen van
    kleuren, ook al blijft de algehele vormscore prima. Deze functie zoekt in
    een iets ruimer uitgesneden gebied naar de contour met de grootste
    omcirkelende straal die dicht bij de oorspronkelijke schatting ligt (dat
    is vrijwel altijd de werkelijke buitenste ring), en levert een preciezer
    (cx, cy, r) terug in dezelfde (pagina-)coördinaten.
    """
    h, w = page_gray.shape
    half = int(r * pad)
    x0, y0 = max(0, int(cx - half)), max(0, int(cy - half))
    x1, y1 = min(w, int(cx + half)), min(h, int(cy + half))
    if x1 - x0 < 20 or y1 - y0 < 20:
        return cx, cy, r

    region = page_gray[y0:y1, x0:x1]
    edges = _prep_edges(region)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return cx, cy, r

    candidates = []
    for c in contours:
        (ccx, ccy), rr = cv2.minEnclosingCircle(c)
        if 0.6 * r <= rr <= 1.4 * r:
            candidates.append((rr, ccx, ccy))
    if not candidates:
        return cx, cy, r

    rr, ccx, ccy = max(candidates, key=lambda t: t[0])
    return x0 + ccx, y0 + ccy, rr


_SHAPE_MASK_CACHE = {}


def _shape_mask(size=LOGO_REFERENCE_FIXED_SIZE, pad=LOGO_REFERENCE_PAD, margin=1.06):
    """Ronde maskerkaart: vormvergelijking alleen binnen (net iets ruimer dan)
    de buitenste cirkel van het logo. Zo telt drukte op de flyer direct naast
    het logo (zuurstokken, tekst, de rand van een vlak) niet mee."""
    key = (size, pad, margin)
    if key not in _SHAPE_MASK_CACHE:
        yy, xx = np.mgrid[0:size, 0:size]
        c = (size - 1) / 2.0
        r = size / 2.0 / pad * margin
        _SHAPE_MASK_CACHE[key] = ((xx - c) ** 2 + (yy - c) ** 2 <= r * r).astype(np.float32)
    return _SHAPE_MASK_CACHE[key]


def _masked_shape_score(region_soft, ref_soft):
    mask = _shape_mask(region_soft.shape[0])
    result = cv2.matchTemplate(region_soft * mask, ref_soft * mask, cv2.TM_CCOEFF_NORMED)
    return float(result[0, 0]) if result.size == 1 else float(result.max())


def score_logo_candidate(page_rgb, cx, cy, r, references, pad=LOGO_REFERENCE_PAD,
                          fixed_size=LOGO_REFERENCE_FIXED_SIZE):
    """
    Beoordeelt één kandidaat-locatie (cirkel) op de pagina tegen alle
    referenties, en retourneert de resultaten voor de best passende referentie.
    """
    h, w = page_rgb.shape[:2]
    half = int(r * pad)
    x0, x1 = max(0, int(cx - half)), min(w, int(cx + half))
    y0, y1 = max(0, int(cy - half)), min(h, int(cy + half))
    if x1 - x0 < 20 or y1 - y0 < 20:
        return None

    region_rgb = page_rgb[y0:y1, x0:x1]
    region_rgb_resized = cv2.resize(region_rgb, (fixed_size, fixed_size), interpolation=cv2.INTER_AREA)
    region_gray = cv2.cvtColor(region_rgb_resized, cv2.COLOR_RGB2GRAY)
    region_edges = _prep_edges(region_gray)
    if np.count_nonzero(region_edges) < 30:
        return None
    region_soft = _soft_edges(region_edges)

    best = None
    for ref in references:
        try:
            shape_score = _masked_shape_score(region_soft, ref["soft_edges"])
        except cv2.error:
            continue

        gap_pixels = region_rgb_resized[ref["gap_mask"]]
        ink_pixels = region_rgb_resized[ref["ink_mask"]]
        gap_fraction, gap_color = _color_uniformity(gap_pixels, GAP_COLOR_DIST_THRESHOLD)
        ink_fraction, ink_color = _ink_uniformity(ink_pixels, gap_color)

        candidate_result = {
            "reference_name": ref["name"], "shape_score": shape_score,
            "gap_fraction": gap_fraction, "gap_color": gap_color,
            "gap_uniform": (gap_fraction is not None and gap_fraction >= GAP_UNIFORM_MIN_FRACTION),
            "ink_fraction": ink_fraction, "ink_color": ink_color,
            "ink_uniform": (ink_fraction is not None and ink_fraction >= INK_UNIFORM_MIN_FRACTION),
        }

        # Kies de referentie met de beste vormscore als 'beste match' voor deze kandidaat
        if best is None or shape_score > best["shape_score"]:
            best = candidate_result

    if best is None:
        return None

    aspect_ok, aspect_ratio = _aspect_ratio_check(region_gray)
    best["aspect_ok"] = aspect_ok
    best["aspect_ratio"] = aspect_ratio
    best["bbox"] = (x0, y0, x1 - x0, y1 - y0)
    return best


def _refine_candidate(page_rgb, cx, cy, r, references, passes=2,
                       r_range=16, r_step=2, xy_range=6, xy_step=1):
    """
    Verfijnt een grove Hough-kandidaat met coördinaat-afdaling (om beurten
    straal, x-positie en y-positie lokaal optimaliseren op vormscore).

    Nodig gebleken in de praktijk: Hough's eerste schatting lokaliseert het
    logo goed genoeg om te VINDEN, maar niet precies genoeg om de dunne
    inktlijnen pixel-voor-pixel te kunnen samplen (een paar pixels afwijking
    verschuift een dunne letter al grotendeels van zijn kleurvlak af, wat de
    inkt-egaliteitsscore onterecht laat kelderen). Coördinaat-afdaling is
    hier gekozen boven een volledige grid-search: vergelijkbare nauwkeurigheid,
    op een fractie van de rekentijd.
    """
    best_score = -1.0
    best_result = None
    # Let op: elke sweep rekent vanaf een VASTE basiswaarde (r0/cx0/cy0).
    # Eerder werd r binnen de lus zelf aangepast, waardoor de volgende stap
    # vanaf de nieuwe waarde verder schoof en de straal wegliep van het logo.
    for _ in range(passes):
        r0 = r
        for dr in range(-r_range, r_range + 1, r_step):
            res = score_logo_candidate(page_rgb, cx, cy, r0 + dr, references)
            if res and res["shape_score"] > best_score:
                best_score, r, best_result = res["shape_score"], r0 + dr, res
        cx0 = cx
        for dcx in range(-xy_range, xy_range + 1, xy_step):
            res = score_logo_candidate(page_rgb, cx0 + dcx, cy, r, references)
            if res and res["shape_score"] > best_score:
                best_score, cx, best_result = res["shape_score"], cx0 + dcx, res
        cy0 = cy
        for dcy in range(-xy_range, xy_range + 1, xy_step):
            res = score_logo_candidate(page_rgb, cx, cy0 + dcy, r, references)
            if res and res["shape_score"] > best_score:
                best_score, cy, best_result = res["shape_score"], cy0 + dcy, res
        r_range = max(4, r_range // 2)
        xy_range = max(2, xy_range // 2)

    return best_result, cx, cy, r


# Werkgrootte van het sjabloon bij het zoeken naar het logo over de hele pagina
_LOCATE_TEMPLATE_SIZE = 96


def _locate_logo_candidates(page_rgb, references, n=5):
    """
    Zoekt waar op de pagina een CA-logo staat door de randenkaart van de
    referentielogo's op meerdere schalen over de pagina te schuiven
    (template matching). Vult de cirkeldetectie (Hough) aan: die mist logo's
    zonder duidelijke buitenring (bv. wit logo op witte pagina) of kiest een
    andere cirkel op de flyer. Retourneert [(cx, cy, r), ...] in pagina-
    coördinaten, beste eerst.
    """
    T = _LOCATE_TEMPLATE_SIZE
    templates = [cv2.resize(r["soft_edges"], (T, T), interpolation=cv2.INTER_AREA) for r in references]
    gray = cv2.cvtColor(page_rgb, cv2.COLOR_RGB2GRAY)
    H, W = gray.shape
    base = 1000.0 / max(H, W)
    min_dim = min(H, W) * base
    peaks = []
    for size in np.geomspace(max(32.0, 0.05 * min_dim), 0.75 * min_dim, 14):
        f = base * T / size
        g = cv2.resize(gray, (max(T + 1, int(W * f)), max(T + 1, int(H * f))), interpolation=cv2.INTER_AREA)
        soft = _soft_edges(_prep_edges(g), k=7)
        energy = cv2.boxFilter(soft, -1, (T, T), normalize=True)
        for tmpl in templates:
            res = cv2.matchTemplate(soft, tmpl, cv2.TM_CCOEFF_NORMED)
            en = energy[T // 2:T // 2 + res.shape[0], T // 2:T // 2 + res.shape[1]]
            res[en < 0.35 * float(tmpl.mean())] = -1      # lege vlakken geven anders schijn-treffers
            res[~np.isfinite(res)] = -1
            for _ in range(3):
                _, mv, _, (x, y) = cv2.minMaxLoc(res)
                if mv < 0.15:
                    break
                peaks.append((mv, (x + T / 2) / f, (y + T / 2) / f, (T / 2 / LOGO_REFERENCE_PAD) / f))
                cv2.rectangle(res, (x - T // 2, y - T // 2), (x + T // 2, y + T // 2), -1, -1)
    peaks.sort(key=lambda p: -p[0])
    chosen = []
    for p in peaks:
        if all(np.hypot(p[1] - q[1], p[2] - q[2]) > 0.5 * max(p[3], q[3]) for q in chosen):
            chosen.append(p)
        if len(chosen) >= n:
            break
    return [(cx, cy, r) for _, cx, cy, r in chosen]


def _region_shape_scores(page_rgb, cx, cy, r, references):
    """Vormscore van één vaste plek tegen elke referentie (zonder verfijning)."""
    h, w = page_rgb.shape[:2]
    half = int(r * LOGO_REFERENCE_PAD)
    x0, x1 = max(0, int(cx - half)), min(w, int(cx + half))
    y0, y1 = max(0, int(cy - half)), min(h, int(cy + half))
    if x1 - x0 < 20 or y1 - y0 < 20:
        return []
    size = LOGO_REFERENCE_FIXED_SIZE
    reg = cv2.resize(page_rgb[y0:y1, x0:x1], (size, size), interpolation=cv2.INTER_AREA)
    soft = _soft_edges(_prep_edges(cv2.cvtColor(reg, cv2.COLOR_RGB2GRAY)))
    out = []
    for ref in references:
        try:
            out.append((_masked_shape_score(soft, ref["soft_edges"]), ref))
        except cv2.error:
            continue
    return out


def _detect_registered_mark(page_rgb, cx, cy, r, paper_color):
    """
    Zoekt een ®-teken rechtsonder bij het logo (waar bij de officiële
    vertaalde logo's het ™-teken staat). Een ® is een rond teken met de R
    erin: een cirkelvormige vorm met een losse vorm binnen het gat, of (als
    de R de cirkel raakt) met meerdere gaten. Een O of D heeft maar één leeg
    gat en telt dus niet. Retourneert True (® gevonden), False of None.
    """
    import math
    H, W = page_rgb.shape[:2]
    x0, y0 = max(0, int(cx + 0.25 * r)), max(0, int(cy + 0.25 * r))
    x1, y1 = min(W, int(cx + 1.25 * r)), min(H, int(cy + 1.25 * r))
    if x1 - x0 < 8 or y1 - y0 < 8 or paper_color is None:
        return None
    crop = page_rgb[y0:y1, x0:x1].astype(np.float32)
    up = max(1, int(round(300 / max(crop.shape[:2]))))
    crop = cv2.resize(crop, None, fx=up, fy=up, interpolation=cv2.INTER_CUBIC)
    dist = np.linalg.norm(crop - np.array(paper_color, np.float32), axis=2)
    ink = (dist > 70).astype(np.uint8) * 255
    contours, hier = cv2.findContours(ink, cv2.RETR_TREE, cv2.CHAIN_APPROX_NONE)
    if hier is None:
        return False
    hier = hier[0]
    R = r * up
    for i, c in enumerate(contours):
        if hier[i][3] != -1:
            continue
        (mx, my), mr = cv2.minEnclosingCircle(c)
        if not (0.025 * R <= mr <= 0.12 * R):
            continue
        gx, gy = (mx / up + x0 - cx) / r, (my / up + y0 - cy) / r
        angle, radius = math.degrees(math.atan2(gy, gx)), math.hypot(gx, gy)
        if not (15 <= angle <= 70 and 0.55 <= radius <= 1.35):
            continue
        area, per = cv2.contourArea(c), cv2.arcLength(c, True)
        if not per or 4 * math.pi * area / (per * per) < 0.78:
            continue
        hole, holes = hier[i][2], 0
        while hole != -1:
            if cv2.contourArea(contours[hole]) > 0.01 * area:
                holes += 1
                child = hier[hole][2]
                if child != -1 and cv2.contourArea(contours[child]) > 0.04 * area:
                    return True
            hole = hier[hole][0]
        if holes >= 2:
            return True
    return False


def _detect_square_box(page_rgb, cx, cy, r, paper_color, ink_color=None):
    """
    Herkent een vierkant vlak achter het logo, zoals bij een logo dat als JPG
    met witte vierkante achtergrond op een gekleurde flyer is geplakt. Bij
    zo'n vierkant hebben de hoeken (diagonaal) de kleur van het vlak, terwijl
    recht boven/onder/links/rechts al de flyer zelf zichtbaar is.
    """
    import math
    H, W = page_rgb.shape[:2]
    if paper_color is None:
        return False
    paper = np.array(paper_color, float)

    def sample(angle_deg, radius):
        x = int(cx + radius * r * math.cos(math.radians(angle_deg)))
        y = int(cy + radius * r * math.sin(math.radians(angle_deg)))
        if not (0 <= x < W and 0 <= y < H):
            return None
        y0, y1, x0, x1 = max(0, y - 2), min(H, y + 3), max(0, x - 2), min(W, x + 3)
        return np.median(page_rgb[y0:y1, x0:x1].reshape(-1, 3), axis=0)

    for t in (1.12, 1.2, 1.3, 1.45, 1.6):
        axes = [sample(a, t) for a in (0, 90, 180, 270)]
        diags = [sample(a, t * 1.15) for a in (45, 135, 225, 315)]
        if any(v is None for v in axes + diags):
            continue
        # Alle vier hoeken hebben de kleur van het vlak, en minstens drie van
        # de vier zijkanten tonen al een (onderling gelijke) andere kleur.
        diag_like_paper = all(np.linalg.norm(d - paper) < 35 for d in diags)
        # De zijkanten moeten echt de flyer tonen: niet de achtergrond- of
        # inktkleur van het logo zelf (bv. een buitenste groene ring).
        ink = np.array(ink_color, float) if ink_color is not None else None
        differing = [a for a in axes if np.linalg.norm(a - paper) > 60
                     and (ink is None or np.linalg.norm(a - ink) > 60)]
        if diag_like_paper and len(differing) >= 3:
            ref_col = np.median(np.array(differing), axis=0)
            if sum(np.linalg.norm(a - ref_col) < 50 for a in differing) >= 3:
                return True
    return False


def verify_logo_in_page(page_rgb_array, references, foreign_references=None):
    """
    Zoekt en verifieert het CA-logo op de pagina.

    Strategie:
      1. Kandidaat-plekken uit twee bronnen: cirkeldetectie (Hough) en het
         over de pagina schuiven van de logo-randenkaart op meerdere schalen.
         Daarbij wordt ook met de logo's van andere talen gezocht (meestal
         het Engelse), zodat een logo in de verkeerde taal óók gevonden wordt.
      2. De beste kandidaten worden lokaal verfijnd voor pixel-nauwkeurige
         uitlijning (zie _refine_candidate).
      3. Op die plek: vormscore tegen het officiële logo van de gekozen taal
         en tegen alle andere talen, kleur-egaliteit binnen het logo (inkt en
         'gaten'), vervorming, ®-teken i.p.v. ™, en een vierkant vlak achter
         het logo.

    Retourneert een resultaat-dict ('found'/'compliant' zijn de kernvragen:
    staat er een CA-logo, en is het het officiële logo, onveranderd gebruikt).
    """
    empty = {
        "found": False, "compliant": False, "shape_score": 0.0,
        "reference_name": None, "gap_uniform": None, "gap_fraction": None,
        "ink_uniform": None, "ink_fraction": None, "aspect_ok": None,
        "aspect_ratio": None, "bbox": None, "official_shape": None,
        "wrong_language": None, "other_language": None, "other_language_score": None,
        "registered_mark": None, "square_box": None,
    }
    if not references:
        return empty
    foreign_references = foreign_references or []
    # Voor het zoeken: eigen taal + Engels (het meest voorkomende 'verkeerde'
    # logo). Alle andere talen worden pas op de gevonden plek vergeleken.
    search_refs = references + [r for r in foreign_references if r.get("lang") == "en"]

    page_gray = cv2.cvtColor(page_rgb_array, cv2.COLOR_RGB2GRAY)
    page_h, page_w = page_gray.shape

    max_dim = 1200
    scale_factor = min(1.0, max_dim / max(page_h, page_w))
    work_rgb = (
        cv2.resize(page_rgb_array, (int(page_w * scale_factor), int(page_h * scale_factor)),
                   interpolation=cv2.INTER_AREA)
        if scale_factor < 1.0 else page_rgb_array
    )
    work_gray = cv2.cvtColor(work_rgb, cv2.COLOR_RGB2GRAY)
    work_h, work_w = work_gray.shape

    circle_input = cv2.medianBlur(work_gray, 5)
    circles = cv2.HoughCircles(
        circle_input, cv2.HOUGH_GRADIENT, dp=1.2,
        minDist=int(work_w * 0.06), param1=80, param2=35,
        minRadius=int(work_w * 0.015), maxRadius=int(work_w * 0.45),
    )
    inv_scale = 1.0 / scale_factor
    candidates = _locate_logo_candidates(page_rgb_array, search_refs, n=5)
    if circles is not None:
        candidates += [(cx * inv_scale, cy * inv_scale, r * inv_scale) for cx, cy, r in circles[0][:7]]
    if not candidates:
        return empty

    # Tweetraps-verfijning: eerst grof op alle kandidaten, daarna fijn op
    # alleen de winnaar (met alleen de referenties van de winnende taal).
    coarse_best = None
    for full_cx, full_cy, full_r in candidates:
        coarse, rcx, rcy, rr = _refine_candidate(
            page_rgb_array, full_cx, full_cy, full_r, search_refs,
            passes=1, r_range=max(16, int(full_r * 0.25)), r_step=max(3, int(full_r * 0.04)),
            xy_range=max(6, int(full_r * 0.06)), xy_step=3,
        )
        if coarse is not None and (coarse_best is None or coarse["shape_score"] > coarse_best[0]["shape_score"]):
            coarse_best = (coarse, rcx, rcy, rr)
    if coarse_best is None:
        return empty

    coarse, cx0, cy0, r0 = coarse_best
    winner_lang = next((r.get("lang") for r in search_refs if r["name"] == coarse["reference_name"]), None)

    # Fijne uitlijning op het logo van de GEKOZEN taal, en daar beoordelen.
    # Zo wordt het eigen logo altijd op zijn best passende plek gemeten, ook
    # als een logo van een andere taal bij het grove zoeken net hoger scoorde.
    # Eerst grootte én positie tegelijk op een kleine roosterzoektocht (de
    # stapsgewijze verfijning hieronder kan anders vastlopen als zowel de
    # straal als de positie er een paar procent naast zitten), dan fijn.
    gbest, gcx, gcy, gr = -1.0, cx0, cy0, r0
    for f in (0.9, 0.95, 1.0, 1.05, 1.1):
        for dx in (-0.06, 0.0, 0.06):
            for dy in (-0.06, 0.0, 0.06):
                res = score_logo_candidate(page_rgb_array, cx0 + dx * r0, cy0 + dy * r0, r0 * f, references)
                if res and res["shape_score"] > gbest:
                    gbest, gcx, gcy, gr = res["shape_score"], cx0 + dx * r0, cy0 + dy * r0, r0 * f
    best, fcx, fcy, fr = _refine_candidate(
        page_rgb_array, gcx, gcy, gr, references, passes=3,
        r_range=max(6, int(gr * 0.06)), r_step=max(1, int(gr * 0.01)),
        xy_range=max(4, int(gr * 0.04)), xy_step=max(1, int(gr * 0.01)),
    )
    if best is None:
        return empty
    own_score = best["shape_score"]

    other_lang, other_score = None, None
    if foreign_references:
        if winner_lang is not None and winner_lang != references[0].get("lang"):
            # Grof won een andere taal: ook die eerlijk fijn uitlijnen.
            win_refs = [r for r in search_refs if r.get("lang") == winner_lang]
            _, ocx, ocy, orr = _refine_candidate(page_rgb_array, cx0, cy0, r0, win_refs, passes=2)
        else:
            ocx, ocy, orr = fcx, fcy, fr
        scored = _region_shape_scores(page_rgb_array, ocx, ocy, orr, foreign_references)
        if fr != orr or fcx != ocx or fcy != ocy:
            scored += _region_shape_scores(page_rgb_array, fcx, fcy, fr, foreign_references)
        if scored:
            other_score, other_ref = max(scored, key=lambda t: t[0])
            other_lang = other_ref.get("lang")
    any_score = max(own_score, other_score or 0.0)

    found = any_score >= LOGO_FOUND_MIN_SCORE
    wrong_language = bool(
        other_score is not None
        and other_score >= LOGO_WRONG_LANGUAGE_MIN_SCORE
        and other_score > own_score + LOGO_WRONG_LANGUAGE_MARGIN
    )
    official_shape = own_score >= LOGO_OFFICIAL_MIN_SCORE

    expected_mark = next((r["mark"] for r in references if r["name"] == best["reference_name"]), "tm")
    registered = None
    square_box = None
    if found:
        if expected_mark == "tm":
            registered = _detect_registered_mark(page_rgb_array, fcx, fcy, fr, best.get("gap_color"))
        square_box = _detect_square_box(page_rgb_array, fcx, fcy, fr, best.get("gap_color"),
                                        best.get("ink_color"))

    compliant = bool(
        found and official_shape and not wrong_language
        and best["gap_uniform"] and best["ink_uniform"] and best["aspect_ok"]
        and not registered and not square_box
    )

    return {
        "found": found, "compliant": compliant,
        "shape_score": round(own_score, 3),
        "reference_name": best["reference_name"],
        "gap_uniform": best["gap_uniform"], "gap_fraction": best["gap_fraction"],
        "gap_color": best["gap_color"],
        "ink_uniform": best["ink_uniform"], "ink_fraction": best["ink_fraction"],
        "ink_color": best["ink_color"],
        "aspect_ok": best["aspect_ok"], "aspect_ratio": best["aspect_ratio"],
        "bbox": best["bbox"],
        "official_shape": official_shape,
        "wrong_language": wrong_language,
        "other_language": other_lang if wrong_language else None,
        "other_language_score": round(other_score, 3) if other_score is not None else None,
        "registered_mark": registered,
        "square_box": square_box,
    }



# =============================================================================
# OCR
# =============================================================================

def extract_text(pil_image: Image.Image, tesseract_lang: str = "nld+eng") -> str:
    if not TESSERACT_AVAILABLE:
        return ""
    try:
        return pytesseract.image_to_string(pil_image, lang=tesseract_lang)
    except pytesseract.TesseractError:
        # Taalpakket ontbreekt mogelijk op de server (bv. een zeldzamere taal) — val terug op Engels.
        try:
            return pytesseract.image_to_string(pil_image, lang="eng")
        except Exception:
            return ""
    except Exception:
        return ""


def normalize_text(text: str) -> str:
    text = text.replace("\n", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


# =============================================================================
# Tekstcontroles
# =============================================================================

def _tokenize(text: str):
    return re.findall(r"\S+", text)


def _norm_word(w: str, word_variant_map: dict) -> str:
    """
    Normaliseert een woord voor vergelijking: lowercase, één trailing
    leesteken (punt/komma/puntkomma/dubbele punt) genegeerd — verschillen
    in eindpunctuatie zijn geen taalfout — en bekende schrijfvarianten
    (per taal geconfigureerd, zie i18n.LANGUAGE_CONFIG) omgezet naar hun
    canonieke vorm.
    """
    core = w.lower()
    if core and core[-1] in ".,;:":
        core = core[:-1]
    return word_variant_map.get(core, core)


def check_required_sentence(full_text: str, required, word_variant_map: dict = None):
    """
    Zoekt de verplichte zin woord-voor-woord in de OCR-tekst en rapporteert
    per verschillend woord wat er gevonden werd t.o.v. wat er had moeten staan.
    Dit voorkomt dat losse spelfouten wegvallen in een score over de hele
    string (bij lange zinnen drukt correcte tekst rondom een fout de score
    anders kunstmatig omhoog).

    Als 'required' None is (deze taal heeft nog geen geverifieerde officiële
    tekst — zie i18n.LANGUAGE_CONFIG), wordt de controle overgeslagen i.p.v.
    tegen een geraden tekst te toetsen.
    """
    if required is None:
        return {"status": "not_configured", "score": 0.0, "snippet": None, "differences": []}

    word_variant_map = word_variant_map or {}
    text_words = _tokenize(normalize_text(full_text))
    req_words = _tokenize(required)
    req_len = len(req_words)

    if not text_words:
        return {"status": "not_found", "score": 0.0, "snippet": None, "differences": []}

    best_match_count = -1
    best_window = None

    for size in [req_len - 2, req_len - 1, req_len, req_len + 1, req_len + 2, req_len + 3]:
        if size <= 0:
            continue
        for i in range(0, max(1, len(text_words) - size + 1)):
            window = text_words[i:i + size]
            sm = SequenceMatcher(
                None,
                [_norm_word(w, word_variant_map) for w in window],
                [_norm_word(w, word_variant_map) for w in req_words],
            )
            match_count = sum(block.size for block in sm.get_matching_blocks())
            if match_count > best_match_count:
                best_match_count = match_count
                best_window = window

    if best_window is None or best_match_count < req_len * 0.4:
        return {"status": "not_found", "score": 0.0, "snippet": None, "differences": []}

    sm = SequenceMatcher(
        None,
        [_norm_word(w, word_variant_map) for w in best_window],
        [_norm_word(w, word_variant_map) for w in req_words],
    )
    differences = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        differences.append({
            "type": tag,
            "gevonden": " ".join(best_window[i1:i2]) if i2 > i1 else "(ontbreekt)",
            "verwacht": " ".join(req_words[j1:j2]) if j2 > j1 else "(overbodig)",
        })

    score = round(best_match_count / req_len, 3)

    if not differences:
        status = "ok"
    elif score >= 0.5:
        status = "likely_typo"
    else:
        status = "not_found"

    return {
        "status": status,
        "score": score,
        "snippet": " ".join(best_window),
        "differences": differences,
    }


def check_organized_by(full_text: str) -> bool:
    return bool(re.search(r"georganiseerd\s+door|organisati[e]?\s*:", full_text, re.IGNORECASE))


def check_location(full_text: str) -> dict:
    has_postcode = bool(re.search(r"\b\d{4}\s?[A-Za-z]{2}\b", full_text))
    has_zoom = bool(re.search(r"zoom\.us|meet\.google|teams\.microsoft|jitsi", full_text, re.IGNORECASE))
    has_keyword = bool(re.search(r"\b(adres|locatie|zaal|straat|plein|laan)\b", full_text, re.IGNORECASE))
    # Straatnaam met huisnummer, bv. "Loevesteinlaan 4", "Talmaweg 121",
    # "Verdronkenoord 44", "Escamplaan 61F" (ook in hoofdletters).
    has_street = bool(re.search(
        r"\b[A-Za-zÀ-ÿ'.-]*(straat|laan|weg|plein|kade|singel|gracht|dijk|park|hof|plantsoen|steeg|"
        r"dreef|pad|markt|baan|ring|wal|haven|veld|erf|oord|plaats|boulevard|allee|dam|zijde|"
        r"street|road|avenue|lane|square)\s+\d{1,4}\s?[a-zA-Z]?\b",
        full_text, re.IGNORECASE))
    # Zoom-gegevens zonder link, bv. "Meeting ID: 899 7197 1623" of "Zoom: 899.719.716.23"
    has_meeting_id = bool(re.search(
        r"(meeting[\s-]*id|zoom(\s*id)?)\s*[:.]?\s*\d{3}[\s.]?\d{2,4}[\s.]?\d{2,4}",
        full_text, re.IGNORECASE))
    found = has_postcode or has_zoom or has_keyword or has_street or has_meeting_id
    return {"found": found, "postcode": has_postcode, "zoomlink": has_zoom, "keyword": has_keyword,
            "street": has_street, "meeting_id": has_meeting_id}


def check_date_time(full_text: str) -> dict:
    weekdays = r"maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag"
    months = (r"januari|februari|maart|april|mei|juni|juli|augustus|"
              r"september|oktober|november|december")
    has_weekday = bool(re.search(weekdays, full_text, re.IGNORECASE))
    has_month = bool(re.search(months, full_text, re.IGNORECASE))
    has_numeric_date = bool(re.search(r"\b\d{1,2}[\/\-.]\d{1,2}([\/\-.]\d{2,4})?\b", full_text))
    has_time = bool(re.search(r"\b\d{1,2}[:.]\d{2}\b|\b\d{1,2}\s*uur\b", full_text, re.IGNORECASE))
    found_date = has_weekday or has_month or has_numeric_date
    return {
        "found_date": found_date, "found_time": has_time,
        "weekday": has_weekday, "month": has_month, "numeric": has_numeric_date,
    }


def check_full_names(full_text: str, name_stopwords: set = None):
    """
    Heuristische detectie van volledige namen (Voornaam Achternaam).
    'Voornaam A.' (initiaal) wordt NIET gevlagd, conform de gangbare
    beknopte, anonimiteit-respecterende schrijfwijze.
    Retourneert lijst met gevonden kandidaten (kan false positives bevatten).
    """
    name_stopwords = name_stopwords or set()
    # Patroon: Hoofdletterwoord + spatie + Hoofdletterwoord (geen enkele letter+punt)
    pattern = r"\b([A-Z][a-zà-ÿ]{2,})\s+([A-Z][a-zà-ÿ]{2,})\b"
    candidates = []
    for match in re.finditer(pattern, full_text):
        first, last = match.group(1), match.group(2)
        if first.lower() in name_stopwords or last.lower() in name_stopwords:
            continue
        # Uitsluiten: begin van een zin waar het tweede woord ook een gewoon zelfstandig
        # naamwoord kan zijn is niet volledig te filteren met regex alleen -> als kandidaat tonen,
        # gebruiker beoordeelt zelf mee.
        candidates.append(f"{first} {last}")
    # Dedupliceren met behoud van volgorde
    seen = set()
    unique = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique


# =============================================================================
# Contactgegevens: hulplijn, e-mail, website
# =============================================================================
# Filosofie: deze gegevens zijn niet verplicht aanwezig, maar ALS ze aanwezig
# zijn moeten ze correct zijn. Opmaakvarianten (spaties/streepjes/hoofdletters/
# met of zonder www./https://) zijn toegestaan; een verkeerd cijfer, een typfout
# in het domein, of een andere aanbieder is dat niet.
#
# Voor elke check geldt: als de officiële waarde voor de gekozen taal/regio
# nog niet geconfigureerd is (None in i18n.LANGUAGE_CONFIG), wordt de
# controle overgeslagen ("not_configured") i.p.v. tegen een verzonnen waarde
# te toetsen.

def _normalize_phone_candidate(raw: str) -> str:
    """Vervangt cijfer-lookalike letters (O/o, l/I, S, B) door hun cijfer en
    strip alle overige tekens (spaties, streepjes, punten) tot een pure
    cijferreeks."""
    mapped = "".join(_DIGIT_LOOKALIKES.get(ch, ch) for ch in raw)
    return re.sub(r"[^\d]", "", mapped)


def check_helpline(full_text: str, correct_phone_digits: str = None) -> dict:
    if correct_phone_digits is None:
        return {"present": False, "correct": None, "found": None, "configured": False}

    # De check is gekoppeld aan het label 'hulplijn' zelf (tolerant voor kleine
    # schrijffouten zoals 'hulp lijn'); zonder dat label wordt dit veld als
    # niet-aanwezig beschouwd (conform "wanneer de hulplijn erop staat").
    label_match = re.search(r"hulp\s*lijn\s*[:\-]?\s*|help\s*line\s*[:\-]?\s*", full_text, re.IGNORECASE)
    if label_match is None:
        return {"present": False, "correct": None, "found": None, "configured": True}

    # Beperk het zoekgebied tot de rest van DEZELFDE regel als het label, zodat
    # een regeleinde + het begin van het volgende veld (bv. 'info@...') niet
    # per ongeluk wordt meegelezen als onderdeel van het nummer.
    rest_of_line = full_text[label_match.end():].split("\n", 1)[0]

    candidate_match = re.search(
        r"[0-9OoIlLiSsBb][0-9OoIlLiSsBb \-.]{7,16}[0-9OoIlLiSsBb]", rest_of_line
    )

    if candidate_match is None:
        # Label 'hulplijn' staat er wel, maar er volgt geen herkenbaar nummer
        return {"present": True, "correct": False, "found": None, "configured": True}

    raw_found = candidate_match.group(0).strip()
    normalized = _normalize_phone_candidate(raw_found)
    correct = normalized == correct_phone_digits

    return {"present": True, "correct": correct, "found": raw_found, "configured": True}


def check_email(full_text: str, correct_email: str = None) -> dict:
    if correct_email is None:
        return {"present": False, "correct": None, "found": None, "configured": False}

    match = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", full_text)
    if not match:
        return {"present": False, "correct": None, "found": None, "configured": True}

    raw_found = match.group(0)
    normalized = raw_found.strip().lower().rstrip(".,;:")
    correct = normalized == correct_email

    return {"present": True, "correct": correct, "found": raw_found, "configured": True}


def check_website(full_text: str, correct_domain: str = None) -> dict:
    if correct_domain is None:
        return {"present": False, "correct": None, "found": None, "configured": False}

    # Alleen tellen als het duidelijk een URL/website-vermelding is (begint met
    # www. of http(s)://), om te voorkomen dat het domein van het e-mailadres
    # dubbel als 'website' wordt geteld. Sluithaakjes/aanhalingstekens (bv. uit
    # een markdown-link) worden expliciet uitgesloten van de match, anders
    # wordt de hele link inclusief opmaak als 1 token ingeslikt.
    match = re.search(r"(https?://[^\s\)\]\}\"'<>]+|www\.[^\s\)\]\}\"'<>]+)", full_text, re.IGNORECASE)
    if not match:
        return {"present": False, "correct": None, "found": None, "configured": True}

    raw_found = match.group(0)
    domain = raw_found.lower()
    domain = re.sub(r"^https?://", "", domain)
    domain = re.sub(r"^www\.", "", domain)
    domain = domain.split("/")[0]
    domain = domain.rstrip(".,;:")
    correct = domain == correct_domain

    return {"present": True, "correct": correct, "found": raw_found, "configured": True}


# =============================================================================
# Print-gereedheid (CMYK + bleed) — alleen betrouwbaar voor PDF
# =============================================================================

def check_print_ready_pdf(pdf_bytes: bytes) -> dict:
    if not PYMUPDF_AVAILABLE:
        return {
            "checked": False,
            "message": "PyMuPDF is niet geïnstalleerd; print-gereedheid kan niet worden gecontroleerd.",
        }

    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        page = doc[0]

        # --- CMYK check: kijk naar kleurruimte van ingebedde afbeeldingen ---
        cmyk_found = False
        rgb_found = False
        images = page.get_images(full=True)
        for img_info in images:
            xref = img_info[0]
            base = doc.extract_image(xref)
            colorspace = base.get("colorspace", None)
            cs_name = ""
            try:
                cs_name = str(fitz.Colorspace(colorspace).name) if colorspace else ""
            except Exception:
                cs_name = base.get("cs-name", "") or ""
            if "CMYK" in cs_name.upper():
                cmyk_found = True
            elif "RGB" in cs_name.upper() or "GRAY" in cs_name.upper():
                rgb_found = True

        # --- Bleed check: vergelijk mediabox met bekende standaardformaten ---
        rect = page.rect  # in punten (1pt = 1/72 inch)
        width_mm = rect.width / 72 * 25.4
        height_mm = rect.height / 72 * 25.4

        is_standard_size = any(
            abs(width_mm - w) < 2 and abs(height_mm - h) < 2
            for w, h in STANDARD_SIZES_MM
        )
        has_bleed = not is_standard_size  # groter dan standaardformaat => waarschijnlijk bleed toegevoegd

        doc.close()

        return {
            "checked": True,
            "cmyk_found": cmyk_found,
            "rgb_found": rgb_found,
            "has_bleed": has_bleed,
            "width_mm": round(width_mm, 1),
            "height_mm": round(height_mm, 1),
            "no_embedded_images": len(images) == 0,
        }
    except Exception as e:
        return {"checked": False, "message": f"Kon PDF niet analyseren: {e}"}


# =============================================================================
# Optionele AI-verfijning (OpenAI-compatibel; werkt o.a. met gratis Groq-sleutels)
# =============================================================================

def call_ai_verification(api_key, base_url, model, ocr_text, required_sentence=None, language_name=None):
    """
    required_sentence: de verplichte zin van de gekozen taal (uit i18n.LANGUAGE_CONFIG).
    Is die voor deze taal nog niet geconfigureerd (None), dan wordt de zin-controle
    weggelaten uit de opdracht i.p.v. het model tegen een geraden tekst te laten toetsen.
    """
    if not REQUESTS_AVAILABLE:
        return {"error": "Het Python-package 'requests' is niet beschikbaar op de server."}
    if not api_key:
        return {"error": "Geen API-sleutel opgegeven."}

    language_name = language_name or "de taal van de flyer"
    if required_sentence:
        sentence_instruction = (
            "1) staat de volgende zin er correct op (kleine OCR-fouten negeren, "
            "echte spelfouten wel melden): \"" + required_sentence + "\" "
        )
    else:
        sentence_instruction = (
            "1) er is voor deze taal geen verplichte zin geconfigureerd: zet sentence_ok "
            "op null en laat sentence_note leeg. "
        )

    system_prompt = (
        f"Je bent een strikte taalcontroleur ({language_name}) voor CA (Cocaine Anonymous) "
        "drukwerk. Je krijgt ruwe OCR-tekst van een flyer. Beoordeel: "
        + sentence_instruction +
        "2) staat er een organisator vermeld? 3) staat er een adres/locatie/Zoomlink? "
        "4) staat er een datum en tijd? 5) staan er volledige persoonsnamen "
        "(voornaam+achternaam voluit, GEEN 'Voornaam A.'-vorm) die de anonimiteit "
        "kunnen schenden? Antwoord ALLEEN als JSON met keys: "
        "sentence_ok (bool of null), sentence_note (str), organized_by (bool), "
        "location (bool), date_time (bool), full_names (lijst van strings)."
    )

    try:
        resp = requests.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": ocr_text[:6000]},
                ],
                "temperature": 0,
            },
            timeout=30,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        content = re.sub(r"^```json|```$", "", content.strip(), flags=re.MULTILINE).strip()
        return json.loads(content)
    except Exception as e:
        return {"error": str(e)}


# =============================================================================
# Volledige analyse
# =============================================================================

def get_logo_references(lang: str):
    """
    Geen @st.cache_resource hier: het dure werk (PDF rasterizeren, maskers
    bouwen) is al gecachet per bestand op basis van bestandsinhoud, zie
    _load_logo_reference_cached(). Als deze buitenste functie ZELF ook op
    'lang' gecachet zou worden, blijft een eerder "geen PDF's gevonden"-
    resultaat voor altijd hangen zodra er later wél PDF's aan die taalmap
    worden toegevoegd — exact de klasse bug die de per-bestand-caching net
    moest voorkomen, nu op mapniveau. Path.glob() over een map is te
    goedkoop om code-matig de moeite van cachen waard te zijn.
    """
    folder_name = get_language_config(lang).get("logo_folder", lang)
    # Kopieën met de taal erbij: de gecachete dicts zelf blijven ongemoeid.
    return [dict(r, lang=lang) for r in load_logo_references(LOGO_REFERENCE_ROOT / folder_name)]


def get_foreign_logo_references(lang: str):
    """Referentielogo's van alle ANDERE talen, om een logo in de verkeerde
    taal te herkennen (bv. het Engelse HOPE FAITH COURAGE-logo op een
    Nederlandse flyer)."""
    own_folder = get_language_config(lang).get("logo_folder", lang)
    seen, refs = {own_folder}, []
    for code in LANGUAGES:
        folder = get_language_config(code).get("logo_folder", code)
        if folder in seen:
            continue
        seen.add(folder)
        refs += [dict(r, lang=code) for r in load_logo_references(LOGO_REFERENCE_ROOT / folder)]
    return refs


def compute_overall_percent(results) -> int:
    """
    Berekent een samengesteld percentage uit de drie verplichte controles,
    voor de statusbalk bovenaan (rood/geel/groen i.p.v. alleen ja/nee).
    Elke component levert een score 0-100:
      - logo: 100 bij volledige compliance; bij gevonden-maar-afwijkend
        gedeeltelijk krediet naar rato van hoeveel deelcontroles slagen
        (achtergrond/inkt/aspectratio); anders de (lage) vormscore zelf
      - zin: de al bestaande woord-overeenkomst-score
      - contactgegevens: 100 als geen enkele vermeld is of alle vermelde
        kloppen; anders naar rato van hoeveel vermelde gegevens kloppen
    Het eindpercentage is het MINIMUM van deze drie (niet het gemiddelde):
    een verplichte controle die duidelijk niet in orde is, mag niet worden
    weggemiddeld door de andere twee die wel in orde zijn — je bent zo sterk
    als je zwakste verplichte controle. Gebruikt om de banner in te delen:
    <=60% rood, 60-90% geel, >=90% groen.
    """
    logo_score = float(logo_percent(results["logo"]))

    # 'not_configured' betekent: er is voor deze taal nog geen geverifieerde
    # officiële zin (zie i18n.LANGUAGE_CONFIG) — dan wordt deze component
    # neutraal (100) meegeteld i.p.v. de score kunstmatig naar 0 te trekken,
    # want dat zou geen echte tekortkoming van het drukwerk zijn.
    if results["sentence"]["status"] == "not_configured":
        sentence_score = 100.0
    else:
        sentence_score = results["sentence"]["score"] * 100

    contact_keys = ("helpline", "email", "website")
    present = [results[k] for k in contact_keys if results[k]["present"]]
    contact_score = 100.0 if not present else (sum(1 for c in present if c["correct"]) / len(present) * 100)

    overall = min(logo_score, sentence_score, contact_score)
    return round(overall)


def analyze_file(uploaded_file, lang: str, ai_config=None, preloaded=None):
    """
    preloaded: optioneel (page_img, is_pdf, pdf_bytes)-tuple, zoals
    load_uploaded_file() teruggeeft. Als main() de pagina al heeft ingeladen
    voor de voorbeeldweergave, wordt die hier hergebruikt i.p.v. een PDF
    twee keer te rasterizen (kost anders onnodig dubbele tijd).
    """
    results = {"errors": []}
    lang_config = get_language_config(lang)

    if preloaded is not None:
        page_img, is_pdf, pdf_bytes = preloaded
    else:
        page_img, is_pdf, pdf_bytes = load_uploaded_file(uploaded_file)

    if page_img is None:
        results["errors"].append(
            "Kon PDF niet inlezen: PyMuPDF ontbreekt op de server. Voeg 'pymupdf' toe aan requirements.txt."
        )
        return results

    page_array = np.array(page_img)

    # --- 1. Logo-verificatie ---
    references = get_logo_references(lang)
    if not references:
        results["logo"] = {
            "found": False, "compliant": False, "shape_score": 0.0, "reference_name": None,
            "gap_uniform": None, "ink_uniform": None, "aspect_ok": None,
            "note": f"Geen referentie-PDF's gevonden in 'logo_reference/{lang_config['logo_folder']}/'.",
        }
    else:
        results["logo"] = verify_logo_in_page(page_array, references, get_foreign_logo_references(lang))

    # --- 2. OCR ---
    tesseract_lang = TESSERACT_LANG.get(lang, "eng")
    ocr_text = extract_text(page_img, tesseract_lang)
    results["ocr_text"] = ocr_text
    results["ocr_available"] = TESSERACT_AVAILABLE

    # --- 3. Tekstcontroles ---
    results["sentence"] = check_required_sentence(
        ocr_text, lang_config["required_sentence"], lang_config["word_variant_map"]
    )
    results["organized_by"] = check_organized_by(ocr_text)
    results["location"] = check_location(ocr_text)
    results["date_time"] = check_date_time(ocr_text)
    results["full_names"] = check_full_names(ocr_text, lang_config["name_stopwords"])
    results["helpline"] = check_helpline(ocr_text, lang_config["correct_phone_digits"])
    results["email"] = check_email(ocr_text, lang_config["correct_email"])
    results["website"] = check_website(ocr_text, lang_config["correct_website_domain"])

    # --- 4. Optionele AI-verfijning ---
    if ai_config and ai_config.get("api_key") and ocr_text.strip():
        ai_result = call_ai_verification(
            ai_config["api_key"], ai_config["base_url"], ai_config["model"], ocr_text,
            required_sentence=lang_config["required_sentence"],
            language_name=LANGUAGES.get(lang, lang),
        )
        results["ai_result"] = ai_result

    # --- 5. Print-gereedheid ---
    if is_pdf and pdf_bytes:
        results["print_ready"] = check_print_ready_pdf(pdf_bytes)
        results["is_pdf"] = True
    else:
        results["print_ready"] = {
            "checked": False,
            "message": (
                "Dit is geen PDF-bestand. CMYK-kleurruimte en snijranden kunnen alleen "
                "betrouwbaar worden gecontroleerd in een PDF (JPG/PNG zijn altijd RGB). "
                "Upload het definitieve PDF-drukbestand, of maak er eerst een aan met de "
                f"[bleed & CMYK-tool]({BLEED_TOOL_URL})."
            ),
        }
        results["is_pdf"] = False

    # --- Eindoordeel (verplichte eisen) ---
    contact_details_wrong = any(
        results[key]["present"] and not results[key]["correct"]
        for key in ("helpline", "email", "website")
    )
    sentence_ok_for_approval = results["sentence"]["status"] in ("ok", "not_configured")
    results["approved"] = (
        results["logo"]["compliant"]
        and sentence_ok_for_approval
        and not contact_details_wrong
    )
    results["overall_percent"] = compute_overall_percent(results)

    return results


# =============================================================================
# UI
# =============================================================================

def render_check_line(icon_ok, label, ok, detail=""):
    icon = "✅" if ok else "❌"
    st.markdown(f"{icon} **{label}**" + (f" — {detail}" if detail else ""))


def _score_color(percent: int) -> str:
    if percent < 40:
        return "#e03131"   # rood
    elif percent < 75:
        return "#f08c00"   # oranje
    else:
        return "#2f9e44"   # groen


def render_score_circle(label: str, percent: int, detail: str = ""):
    """Toont een stoplicht-achtige scorecirkel (rood/oranje/groen) met het
    percentage erin, gevolgd door een label en optionele detailtekst."""
    percent = max(0, min(100, int(round(percent))))
    color = _score_color(percent)
    detail_html = f'<div style="font-size:13px; opacity:0.75; margin-top:2px;">{detail}</div>' if detail else ""
    html = f"""
    <div style="display:flex; align-items:center; gap:14px; margin:10px 0;">
      <div style="
          width:54px; height:54px; min-width:54px; border-radius:50%;
          background:{color}; color:white; font-weight:700;
          display:flex; align-items:center; justify-content:center;
          font-size:14px;">
        {percent}%
      </div>
      <div>
        <div style="font-weight:600;">{label}</div>
        {detail_html}
      </div>
    </div>
    """
    st.markdown(html, unsafe_allow_html=True)


def _logo_score_to_percent(raw_score: float) -> int:
    """Ruwe vormscore (0-1) als percentage gelijkenis met het officiële logo."""
    return int(round(max(0.0, min(1.0, raw_score or 0.0)) * 100))


def logo_percent(logo: dict) -> int:
    """
    Eén percentage voor het logo, voor de scorecirkel én het eindpercentage,
    zodat de kleur altijd klopt met het oordeel:
      - goedgekeurd: 100 (groen)
      - gevonden maar afgekeurd: hooguit 35 (rood, zie _score_color), naar
        rato van het aantal deelcontroles dat wél in orde is
      - niet gevonden: 0-20
    """
    if logo.get("compliant"):
        return 100
    if logo.get("found"):
        checks = [
            logo.get("gap_uniform"), logo.get("ink_uniform"), logo.get("aspect_ok"),
            logo.get("official_shape"),
            None if logo.get("wrong_language") is None else not logo["wrong_language"],
            None if logo.get("registered_mark") is None else not logo["registered_mark"],
            None if logo.get("square_box") is None else not logo["square_box"],
        ]
        known = [c for c in checks if c is not None]
        passed = sum(1 for c in known if c)
        return int(round(35 * passed / len(known))) if known else 20
    return int(round(20 * min(1.0, (logo.get("shape_score") or 0.0) / LOGO_FOUND_MIN_SCORE)))


def _secrets_or_empty():
    try:
        return st.secrets
    except Exception:   # geen secrets.toml lokaal
        return {}


def render_error_report(results, lang, uploaded_file):
    """Foutmelder: de gebruiker meldt dat de checker zich vergist."""
    file_bytes = uploaded_file.getvalue()
    file_key = hashlib.sha256(file_bytes).hexdigest()[:16]
    sent_for = st.session_state.setdefault("_fm_sent", [])
    something_failed = (not results.get("approved")) or bool(results.get("full_names"))

    st.markdown("---")
    with st.expander(t("fm_expander", lang),
                     expanded=st.session_state.get("_fm_open") == file_key):
        if file_key in sent_for:
            st.success(t("fm_already_sent", lang))
            return
        if len(sent_for) >= foutmelder.MAX_REPORTS_PER_SESSION:
            st.info(t("fm_limit", lang))
            return
        if not something_failed:
            st.caption(t("fm_all_ok_hint", lang))

        st.caption(t("fm_intro", lang))
        with st.form(key=f"fm_form_{file_key}"):
            c_logo = st.checkbox(t("fm_claim_logo", lang), value=not results["logo"].get("compliant", False))
            c_sent = st.checkbox(
                t("fm_claim_sentence", lang),
                value=results["sentence"].get("status") not in ("ok", "not_configured"),
            )
            c_contact = st.checkbox(t("fm_claim_contact", lang))
            c_other = st.checkbox(t("fm_claim_other", lang))
            note = st.text_area(t("fm_note_label", lang), max_chars=foutmelder.MAX_NOTE_CHARS)
            if results.get("full_names"):
                st.warning(t("fm_names_warning", lang, names=", ".join(results["full_names"])))
            consent = st.checkbox(t("fm_consent", lang, email=foutmelder.DEFAULT_REPORT_EMAIL))
            submitted = st.form_submit_button(
                t("fm_submit", lang),
                on_click=lambda: st.session_state.__setitem__("_fm_open", file_key),
            )

        if not submitted:
            return
        claims = [k for k, v in (("logo", c_logo), ("sentence", c_sent),
                                 ("contact", c_contact), ("other", c_other)) if v]
        if not consent:
            st.error(t("fm_need_consent", lang))
            return
        if not claims and not note.strip():
            st.error(t("fm_need_claim", lang))
            return

        subject, text, json_text = foutmelder.build_report(
            results, lang, uploaded_file.name, claims, note, app_url=APP_URL)
        cfg = foutmelder.get_mail_config(_secrets_or_empty())
        if cfg is None:
            st.info(t("fm_manual", lang))
            st.link_button(t("fm_manual_button", lang),
                           foutmelder.build_mailto(foutmelder.DEFAULT_REPORT_EMAIL, subject, text))
            return
        if len(file_bytes) > foutmelder.MAX_ATTACHMENT_BYTES:
            st.caption(t("fm_too_big", lang))
        try:
            with st.spinner(t("fm_sending", lang)):
                foutmelder.send_report_email(cfg, subject, text, json_text,
                                             uploaded_file.name, file_bytes)
        except Exception:
            st.error(t("fm_send_failed", lang))
            st.link_button(t("fm_manual_button", lang),
                           foutmelder.build_mailto(cfg["to"], subject, text))
            return
        sent_for.append(file_key)
        st.success(t("fm_sent", lang))


def main():
    # Taalkeuze staat bovenaan de sidebar en bepaalt de rest van de pagina.
    # Bewaard in session_state zodat de keuze niet terugspringt bij elke rerun.
    if "lang" not in st.session_state:
        st.session_state["lang"] = DEFAULT_LANGUAGE

    with st.sidebar:
        lang_codes = list(LANGUAGES.keys())
        current_index = lang_codes.index(st.session_state["lang"]) if st.session_state["lang"] in lang_codes else 0
        selected = st.selectbox(
            t("language_label", st.session_state["lang"]),
            options=lang_codes,
            format_func=lambda code: LANGUAGES[code],
            index=current_index,
        )
        st.session_state["lang"] = selected

    lang = st.session_state["lang"]
    lang_config = get_language_config(lang)

    st.title(t("app_title", lang))
    st.caption(t("app_caption", lang))

    if not TESSERACT_AVAILABLE:
        st.warning(t("tesseract_warning", lang))
    if not PYMUPDF_AVAILABLE:
        st.info(t("pymupdf_info", lang))

    with st.sidebar:
        st.header(t("sidebar_settings_header", lang))
        st.markdown(t("sidebar_logo_ref_label", lang))
        references = get_logo_references(lang)
        if references:
            st.success(t("sidebar_logo_loaded", lang, count=len(references)))
            with st.expander(t("sidebar_logo_show_refs", lang)):
                for r in references:
                    st.write(f"• {r['name']}  ({r['mark'].upper()}, {r['position']})")
            st.caption(t("sidebar_logo_replace_hint", lang))
        else:
            st.error(t("sidebar_logo_none_found", lang))

        st.markdown("---")
        st.markdown(t("sidebar_ai_header", lang))
        st.caption(t("sidebar_ai_caption", lang))
        if not REQUESTS_AVAILABLE:
            st.warning(t("sidebar_ai_requests_warning", lang))
        # --- Optioneel onthouden van de API-sleutel (alleen in DEZE browser) ---
        # De sleutel gaat naar de localStorage van de browser van de gebruiker
        # en verlaat die browser nooit richting onze server-opslag. Een andere
        # computer/browser ziet niets.
        local_storage = LocalStorage() if LOCAL_STORAGE_AVAILABLE else None

        # Wissen moet vóór het uitlezen gebeuren, en gebeurt via een vlag die de
        # knop-callback zet (widget-waarden mogen alleen in een callback of vóór
        # het aanmaken van de widget worden aangepast).
        forget_now = st.session_state.pop("_ai_forget_requested", False)
        if forget_now and local_storage is not None:
            # eraseItem, niet deleteItem: deleteItem laat de waarde in de browser staan.
            local_storage.eraseItem(AI_KEY_STORAGE_NAME, key="ai_store_erase")
            local_storage.storedItems.pop(AI_KEY_STORAGE_NAME, None)

        saved_key = None
        if local_storage is not None and not forget_now:
            saved_key = local_storage.getItem(AI_KEY_STORAGE_NAME) or None

        # Eenmalig voorinvullen zodra de browser een opgeslagen sleutel meldt.
        # De component antwoordt pas na de eerste render, dus dit gebeurt op de
        # automatische herrun daarna.
        # Alleen invullen als het veld leeg is: anders overschrijft dit een sleutel die
        # de gebruiker zojuist zélf heeft getypt (direct na het opslaan kent Python
        # de oude waarde al, waardoor een wijziging anders werd teruggedraaid).
        if (
            saved_key
            and not st.session_state.get("_ai_key_prefilled")
            and not st.session_state.get("ai_api_key_input")
        ):
            st.session_state["ai_api_key_input"] = saved_key
            st.session_state["ai_use_checkbox"] = True
            st.session_state["ai_remember"] = True
            st.session_state["_ai_key_prefilled"] = True

        use_ai = st.checkbox(t("sidebar_ai_checkbox", lang), value=False, key="ai_use_checkbox")
        ai_config = None
        if use_ai:
            api_key = st.text_input(
                t("sidebar_ai_apikey_label", lang), type="password", key="ai_api_key_input"
            )
            base_url = st.text_input(t("sidebar_ai_baseurl_label", lang), value="https://api.groq.com/openai/v1")
            model = st.text_input(t("sidebar_ai_model_label", lang), value="openai/gpt-oss-20b")
            if api_key:
                ai_config = {"api_key": api_key, "base_url": base_url, "model": model}

            if local_storage is not None:
                remember = st.checkbox(
                    t("sidebar_ai_remember_checkbox", lang), value=False, key="ai_remember"
                )
                st.caption(t("sidebar_ai_remember_warning", lang))
                if remember and api_key and api_key != saved_key:
                    # Unieke component-sleutel per waarde: de opslag-component voert een
                    # tweede setItem onder dezelfde sleutel niet uit, waardoor een
                    # gewijzigde sleutel anders stil de OUDE waarde zou behouden. De
                    # sleutel is een hash, zodat de echte API-sleutel nooit in een
                    # element-id terechtkomt.
                    set_key = "ai_store_set_" + hashlib.sha256(api_key.encode()).hexdigest()[:10]
                    local_storage.setItem(AI_KEY_STORAGE_NAME, api_key, key=set_key)
                    st.session_state["_ai_key_prefilled"] = True   # niet meer voorinvullen
                if saved_key:
                    def _request_forget():
                        st.session_state["_ai_forget_requested"] = True
                        st.session_state["ai_api_key_input"] = ""
                        st.session_state["ai_remember"] = False
                        st.session_state["_ai_key_prefilled"] = False
                    st.button(
                        t("sidebar_ai_forget_button", lang), key="ai_forget_button",
                        on_click=_request_forget,
                    )

        st.markdown("---")
        st.markdown(t("sidebar_requirements_header", lang))
        st.markdown(t("sidebar_requirements_body", lang))
        st.markdown("---")
        st.markdown(t("sidebar_bleed_tool_hint", lang, url=BLEED_TOOL_URL))

        st.markdown("---")
        st.markdown(t("sidebar_translation_request_header", lang))
        st.caption(t("sidebar_translation_request_body", lang))
        st.markdown(f"📧 [{TRANSLATION_REQUEST_EMAIL}](mailto:{TRANSLATION_REQUEST_EMAIL})")

    uploaded_file = st.file_uploader(
        t("uploader_label", lang),
        type=["png", "jpg", "jpeg", "pdf"],
        help=t("uploader_help", lang),
    )

    if uploaded_file is None:
        return

    col1, col2 = st.columns([1, 1])

    is_pdf_upload = uploaded_file.name.lower().endswith(".pdf")
    preloaded = None

    with col1:
        st.subheader(t("uploaded_file_header", lang))
        if is_pdf_upload:
            # Rasterizeer de PDF één keer hier voor de voorbeeldweergave, en
            # geef dat resultaat straks door aan analyze_file() zodat de PDF
            # niet nogmaals gerasterized hoeft te worden voor de analyse.
            preloaded = load_uploaded_file(uploaded_file)
            preview_img, _, _ = preloaded
            uploaded_file.seek(0)
            if preview_img is not None:
                st.caption(t("uploaded_file_pdf_label", lang, name=uploaded_file.name))
                st.image(preview_img, use_container_width=True)
            else:
                st.info(t("uploaded_file_pdf_label", lang, name=uploaded_file.name))
        else:
            st.image(Image.open(uploaded_file), use_container_width=True)
        uploaded_file.seek(0)

    # Uitslag per bestand/taal/AI-instelling bewaren: een klik elders op de
    # pagina (bv. de foutmelder) hoeft dan niet de hele analyse opnieuw te doen.
    analysis_key = hashlib.sha256(
        uploaded_file.getvalue()
        + lang.encode()
        + json.dumps(ai_config or {}, sort_keys=True).encode()
    ).hexdigest()
    cached = st.session_state.get("_analysis_cache")
    if cached and cached[0] == analysis_key:
        results = cached[1]
    else:
        with st.spinner(t("analyzing_spinner", lang)):
            results = analyze_file(uploaded_file, lang, ai_config, preloaded=preloaded)
        st.session_state["_analysis_cache"] = (analysis_key, results)

    with col2:
        st.subheader(t("result_header", lang))

        if results.get("errors"):
            for e in results["errors"]:
                st.error(e)
            return

        overall_percent = results.get("overall_percent", 100 if results["approved"] else 0)
        if overall_percent <= 60:
            st.error(t("status_fail", lang, percent=overall_percent))
        elif overall_percent < 90:
            st.warning(t("status_partial", lang, percent=overall_percent))
        else:
            st.success(t("status_pass", lang, percent=overall_percent))

        st.markdown(t("mandatory_checks_header", lang))

        logo = results["logo"]
        ref_label = (
            t("logo_shape_compared_to", lang, name=LANGUAGES.get(lang, lang))
            if logo["reference_name"] else t("logo_shape_no_candidate", lang)
        )
        render_score_circle(t("logo_shape_label", lang), logo_percent(logo), ref_label)

        if not logo["found"]:
            st.caption(t("logo_not_found_caption", lang))
        else:
            gap_ok = logo["gap_uniform"]
            ink_ok = logo["ink_uniform"]
            aspect_ok = logo["aspect_ok"]

            color_suffix = f" ({logo['gap_color']})" if logo.get("gap_color") else ""
            gap_detail = t("logo_gap_detail", lang, pct=round((logo["gap_fraction"] or 0) * 100), color=color_suffix)
            render_check_line("", t("logo_gap_label", lang), gap_ok, gap_detail)

            ink_color_suffix = f" ({logo['ink_color']})" if logo.get("ink_color") else ""
            ink_detail = t("logo_ink_detail", lang, pct=round((logo["ink_fraction"] or 0) * 100), color=ink_color_suffix)
            render_check_line("", t("logo_ink_label", lang), ink_ok, ink_detail)

            aspect_detail = (
                t("logo_aspect_detail_known", lang, ratio=logo["aspect_ratio"])
                if logo.get("aspect_ratio") is not None else t("logo_aspect_detail_unknown", lang)
            )
            render_check_line("", t("logo_aspect_label", lang), bool(aspect_ok), aspect_detail)

            if logo.get("wrong_language"):
                other = logo.get("other_language")
                render_check_line("", t("logo_language_label", lang), False,
                                  t("logo_language_wrong", lang, other=LANGUAGES.get(other, other or "?")))
            elif logo.get("official_shape") is not None:
                render_check_line("", t("logo_official_label", lang), bool(logo["official_shape"]),
                                  t("logo_official_detail", lang, pct=_logo_score_to_percent(logo["shape_score"]),
                                    min=int(round(LOGO_OFFICIAL_MIN_SCORE * 100))))
            if logo.get("registered_mark") is not None:
                render_check_line("", t("logo_mark_label", lang), not logo["registered_mark"],
                                  t("logo_mark_wrong", lang) if logo["registered_mark"] else "")
            if logo.get("square_box") is not None:
                render_check_line("", t("logo_box_label", lang), not logo["square_box"],
                                  t("logo_box_wrong", lang) if logo["square_box"] else "")

            if not logo["compliant"]:
                st.warning(t("logo_noncompliant_warning", lang))

        sentence = results["sentence"]
        sentence_percent = int(round(sentence["score"] * 100))
        if sentence["status"] == "not_configured":
            st.info(t("sentence_not_configured", lang))
        elif sentence["status"] == "ok":
            render_score_circle(t("sentence_label", lang), sentence_percent, t("sentence_ok_detail", lang))
        elif sentence["status"] == "likely_typo":
            render_score_circle(t("sentence_label", lang), sentence_percent, t("sentence_typo_detail", lang))
            st.caption(t("sentence_typo_caption", lang))
            for d in sentence["differences"]:
                st.write(t("sentence_diff_line", lang, found=d["gevonden"], expected=d["verwacht"]))
        else:
            render_score_circle(t("sentence_label", lang), sentence_percent, t("sentence_notfound_detail", lang))

        st.markdown(t("recommended_checks_header", lang))
        render_check_line("", t("organized_by_label", lang), results["organized_by"])
        loc = results["location"]
        render_check_line("", t("location_label", lang), loc["found"])
        dt = results["date_time"]
        render_check_line("", t("date_label", lang), dt["found_date"])
        render_check_line("", t("time_label", lang), dt["found_time"])

        st.markdown(t("contact_header", lang))
        contact_rows = (
            ("helpline", t("contact_helpline_label", lang), lang_config["correct_phone_display"]),
            ("email", t("contact_email_label", lang), lang_config["correct_email"]),
            ("website", t("contact_website_label", lang), lang_config["correct_website_domain"]),
        )
        if not any(results[key]["configured"] for key, _, _ in contact_rows):
            st.info(t("contact_not_configured", lang))
        else:
            for key, label, expected in contact_rows:
                info = results[key]
                if not info["configured"]:
                    continue
                if not info["present"]:
                    st.write(t("contact_not_present", lang, label=label))
                elif info["correct"]:
                    st.write(t("contact_correct", lang, label=label, found=info["found"]))
                else:
                    found_display = info["found"] or t("contact_no_value_found", lang)
                    st.error(t("contact_incorrect", lang, label=label, found=found_display, expected=expected))

        st.markdown(t("anonymity_header", lang))
        names = results["full_names"]
        if names:
            st.warning(t("anonymity_found_warning", lang, names=", ".join(names)))
        else:
            st.success(t("anonymity_none_found", lang))

        st.markdown(t("printready_header", lang))
        pr = results["print_ready"]
        if not pr.get("checked"):
            st.info(pr.get("message", t("printready_not_checked_default", lang)))
        else:
            cmyk_ok = pr["cmyk_found"] and not pr["rgb_found"]
            cmyk_detail = (
                t("printready_cmyk_no_images", lang) if pr.get("no_embedded_images")
                else (t("printready_cmyk_ok", lang) if cmyk_ok else t("printready_cmyk_bad", lang))
            )
            render_check_line("", t("printready_cmyk_label", lang), cmyk_ok, cmyk_detail)
            render_check_line(
                "", t("printready_bleed_label", lang), pr["has_bleed"],
                t("printready_bleed_detail", lang, width=pr["width_mm"], height=pr["height_mm"]),
            )
            if not cmyk_ok or not pr["has_bleed"]:
                st.info(t("printready_bleed_hint", lang, url=BLEED_TOOL_URL))

        ai_result = results.get("ai_result")
        if ai_result:
            if ai_result.get("error"):
                st.caption(t("ai_failed_caption", lang, error=ai_result["error"]))
            else:
                st.markdown(t("ai_header", lang))
                st.json(ai_result)

        with st.expander(t("debug_ocr_expander", lang)):
            st.text(results.get("ocr_text") or t("debug_ocr_empty", lang))

    render_error_report(results, lang, uploaded_file)


if __name__ == "__main__":
    main()
