"""
Foutmelder — laat een gebruiker melden dat de checker zich (volgens hem)
vergist, bijvoorbeeld als het logo of de 6de-Traditie-zin wél correct is maar
toch wordt afgekeurd.

De melding gaat per e-mail naar het PI-comité, met de flyer als bijlage en de
uitslag van alle controles erbij, zodat precies te zien is waar het misging.
Die meldingen zijn meteen bruikbaar als testmateriaal om de checker te
verbeteren.

Instellen (Streamlit Cloud → app → Settings → Secrets), NOOIT in de code:

    [foutmelder]
    smtp_user = "picazuid@gmail.com"
    smtp_password = "xxxx xxxx xxxx xxxx"   # Gmail-app-wachtwoord
    # optioneel:
    # to = "picazuid@gmail.com"
    # smtp_host = "smtp.gmail.com"
    # smtp_port = 465                      # 465 = SSL, 587 = STARTTLS
    # security = "ssl"                     # "ssl", "starttls" of "none" (alleen voor testen)

Zonder deze instellingen valt de melder terug op een gewone e-mail
(mailto-link) die de gebruiker zelf verstuurt en waar hij de flyer zelf aan
toevoegt.
"""

import json
import re
import smtplib
import ssl
from datetime import datetime, timezone
from email.message import EmailMessage
from urllib.parse import quote

DEFAULT_REPORT_EMAIL = "picazuid@gmail.com"
MAX_REPORTS_PER_SESSION = 3
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024   # Gmail-limiet is 25 MB in totaal
MAX_NOTE_CHARS = 1000
MAX_OCR_CHARS = 4000
MAILTO_BODY_LIMIT = 1500                   # langere mailto-links werken niet in elk mailprogramma

# Wat de gebruiker kan aangeven als "volgens mij klopt dit wél"
CLAIM_KEYS = ("logo", "sentence", "contact", "other")


def get_mail_config(secrets) -> dict | None:
    """Leest [foutmelder] uit st.secrets. None als het niet (volledig) is ingesteld."""
    try:
        cfg = dict(secrets.get("foutmelder", {}))
    except Exception:
        return None
    if not cfg.get("smtp_user") or not cfg.get("smtp_password"):
        return None
    port = int(cfg.get("smtp_port", 465))
    security = str(cfg.get("security") or ("ssl" if port == 465 else "starttls")).lower()
    return {
        "smtp_user": str(cfg["smtp_user"]),
        "smtp_password": str(cfg["smtp_password"]),
        "smtp_host": str(cfg.get("smtp_host", "smtp.gmail.com")),
        "smtp_port": port,
        "security": security,
        "to": str(cfg.get("to") or DEFAULT_REPORT_EMAIL),
    }


def safe_filename(name: str) -> str:
    """Bestandsnaam zonder pad en zonder vreemde tekens (ook geen regeleinden
    die in een mailheader terecht zouden kunnen komen)."""
    name = (name or "flyer").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip(" .") or "flyer"
    return name[:120]


def _yes_no(value) -> str:
    if value is None:
        return "n.v.t."
    return "ja" if value else "NEE"


def summarize_results(results: dict) -> dict:
    """Compacte, JSON-veilige samenvatting van de uitslag (zonder de OCR-tekst,
    die gaat apart mee)."""
    logo = results.get("logo") or {}
    sentence = results.get("sentence") or {}
    pr = results.get("print_ready") or {}
    return {
        "goedgekeurd": bool(results.get("approved")),
        "score_procent": results.get("overall_percent"),
        "logo": {
            "gevonden": logo.get("found"),
            "goedgekeurd": logo.get("compliant"),
            "vormscore": logo.get("shape_score"),
            "referentie": logo.get("reference_name"),
            "achtergrond_egaal": logo.get("gap_uniform"),
            "achtergrond_kleur": logo.get("gap_color"),
            "inkt_egaal": logo.get("ink_uniform"),
            "inkt_kleur": logo.get("ink_color"),
            "verhouding_ok": logo.get("aspect_ok"),
            "verhouding": logo.get("aspect_ratio"),
            "notitie": logo.get("note"),
        },
        "traditiezin": {
            "status": sentence.get("status"),
            "score": sentence.get("score"),
            "verschillen": sentence.get("differences"),
        },
        "contact": {
            k: (results.get(k) or {}) for k in ("helpline", "email", "website")
        },
        "volledige_namen_gevonden": results.get("full_names") or [],
        "print_gereed": {k: pr.get(k) for k in ("checked", "cmyk_found", "rgb_found", "has_bleed", "width_mm", "height_mm")},
    }


def build_report(results: dict, lang: str, file_name: str, claims: list, note: str,
                 app_url: str = "") -> tuple[str, str, str]:
    """Maakt (onderwerp, leesbare tekst, JSON) voor de melding."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    claims = [c for c in claims if c in CLAIM_KEYS]
    claim_labels = {
        "logo": "het logo",
        "sentence": "de 6de-Traditie-zin",
        "contact": "de contactgegevens",
        "other": "iets anders (zie toelichting)",
    }
    summary = summarize_results(results)
    logo = summary["logo"]
    zin = summary["traditiezin"]
    note = (note or "").strip()[:MAX_NOTE_CHARS]

    claims_text = ", ".join(claim_labels[c] for c in claims) or "(niets aangevinkt)"
    subject = f"[Drukwerk Checker] Foutmelding: {claims_text} ({lang})"
    subject = re.sub(r"[\r\n]+", " ", subject)[:200]

    lines = [
        "Een gebruiker meldt dat de CA Drukwerk Checker zich vergist.",
        "",
        f"Tijd:            {now}",
        f"Taal:            {lang}",
        f"Bestand:         {safe_filename(file_name)}",
        f"Volgens gebruiker correct: {claims_text}",
        "",
        "Toelichting van de gebruiker:",
        note or "(geen)",
        "",
        "--- Uitslag van de checker ---",
        f"Eindoordeel:     {'goedgekeurd' if summary['goedgekeurd'] else 'AFGEKEURD'} ({summary['score_procent']}%)",
        f"Logo gevonden:   {_yes_no(logo['gevonden'])}   goedgekeurd: {_yes_no(logo['goedgekeurd'])}",
        f"  vormscore:     {logo['vormscore']}  (referentie: {logo['referentie']})",
        f"  achtergrond egaal: {_yes_no(logo['achtergrond_egaal'])} {logo['achtergrond_kleur'] or ''}",
        f"  inkt egaal:    {_yes_no(logo['inkt_egaal'])} {logo['inkt_kleur'] or ''}",
        f"  verhouding ok: {_yes_no(logo['verhouding_ok'])} ({logo['verhouding']})",
        f"6de Traditie:    {zin['status']} (score {zin['score']})",
    ]
    for d in zin.get("verschillen") or []:
        lines.append(f"  gevonden '{d.get('gevonden')}' i.p.v. '{d.get('verwacht')}'")
    if summary["volledige_namen_gevonden"]:
        lines.append(f"Mogelijke volledige namen: {', '.join(summary['volledige_namen_gevonden'])}")
    if app_url:
        lines += ["", f"App: {app_url}"]

    text = "\n".join(lines)
    data = {
        "tijd": now, "taal": lang, "bestand": safe_filename(file_name),
        "volgens_gebruiker_correct": claims, "toelichting": note,
        "uitslag": summary,
        "ocr_tekst": (results.get("ocr_text") or "")[:MAX_OCR_CHARS],
    }
    json_text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    return subject, text, json_text


def send_report_email(cfg: dict, subject: str, text: str, json_text: str,
                      file_name: str, file_bytes: bytes | None, timeout: int = 20) -> None:
    """Verstuurt de melding. Gooit een exception als het mislukt."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["smtp_user"]
    msg["To"] = cfg["to"]
    msg.set_content(text)
    msg.add_attachment(json_text.encode("utf-8"), maintype="application",
                       subtype="json", filename="uitslag.json")
    if file_bytes and len(file_bytes) <= MAX_ATTACHMENT_BYTES:
        name = safe_filename(file_name)
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        maintype, subtype = {
            "pdf": ("application", "pdf"),
            "png": ("image", "png"),
            "jpg": ("image", "jpeg"),
            "jpeg": ("image", "jpeg"),
        }.get(ext, ("application", "octet-stream"))
        msg.add_attachment(file_bytes, maintype=maintype, subtype=subtype, filename=name)

    host, port, sec = cfg["smtp_host"], cfg["smtp_port"], cfg["security"]
    if sec == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=timeout,
                              context=ssl.create_default_context()) as s:
            s.login(cfg["smtp_user"], cfg["smtp_password"])
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as s:
            if sec == "starttls":
                s.starttls(context=ssl.create_default_context())
                s.login(cfg["smtp_user"], cfg["smtp_password"])
            s.send_message(msg)


def build_mailto(to: str, subject: str, text: str) -> str:
    """mailto-link als terugval; de tekst wordt ingekort zodat elke
    mailclient hem nog opent."""
    body = text
    if len(body) > MAILTO_BODY_LIMIT:
        body = body[:MAILTO_BODY_LIMIT] + "\n…"
    body += "\n\n(Voeg hier de flyer als bijlage toe.)"
    return f"mailto:{to}?subject={quote(subject)}&body={quote(body)}"
