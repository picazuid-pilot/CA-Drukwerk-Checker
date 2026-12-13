"""
Test de logocontrole op een map met voorbeeldflyers.

Zet in de bestandsnaam of een flyer goed of fout is:
    goed_kerstflyer.pdf
    fout_engels-logo.jpg
    fout_R-in-plaats-van-TM.png

Gebruik (vanuit de map van de app):
    python tools/logo_testset.py /pad/naar/flyers [taal]

De flyers zelf horen NIET in de repo: er kunnen namen, telefoonnummers of
Zoom-gegevens op staan.
"""
import io
import os
import sys
import time
import warnings
import logging

warnings.filterwarnings("ignore")
logging.disable(logging.CRITICAL)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
import app  # noqa: E402


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    folder = sys.argv[1]
    lang = sys.argv[2] if len(sys.argv) > 2 else "nl"
    own = app.get_logo_references(lang)
    foreign = app.get_foreign_logo_references(lang)
    files = sorted(f for f in os.listdir(folder)
                   if f.lower().endswith((".pdf", ".png", ".jpg", ".jpeg")))
    good = bad = 0
    wrong = []
    for name in files:
        path = os.path.join(folder, name)
        if name.lower().endswith(".pdf"):
            bio = io.BytesIO(open(path, "rb").read())
            bio.name = name
            img = app.load_uploaded_file(bio)[0]
        else:
            img = Image.open(path).convert("RGB")
        t0 = time.time()
        r = app.verify_logo_in_page(np.array(img), own, foreign)
        reasons = [k for k, bad_value in (
            ("niet gevonden", not r["found"]),
            ("andere taal: %s" % r.get("other_language"), r.get("wrong_language")),
            ("niet officieel", r.get("official_shape") is False and not r.get("wrong_language")),
            ("®", r.get("registered_mark")),
            ("vierkant vlak", r.get("square_box")),
            ("achtergrond", r.get("gap_uniform") is False),
            ("inkt", r.get("ink_uniform") is False),
            ("vervormd", r.get("aspect_ok") is False),
        ) if bad_value]
        verdict = "OK  " if r["compliant"] else "FOUT"
        expected = "goed" if name.lower().startswith("goed") else ("fout" if name.lower().startswith("fout") else "?")
        correct = (expected == "goed") == r["compliant"] if expected != "?" else None
        if correct is True:
            good += 1
        elif correct is False:
            bad += 1
            wrong.append(name)
        mark = {True: "  ", False: "!!", None: "  "}[correct]
        print(f"{mark} {verdict} {r['shape_score']:.2f} {time.time() - t0:4.1f}s  {name}  {', '.join(reasons)}")
    print(f"\n{good} goed beoordeeld, {bad} verkeerd beoordeeld")
    for name in wrong:
        print("  verkeerd:", name)


if __name__ == "__main__":
    main()
