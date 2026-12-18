"""The banner at the top of vendor emails (user, 17 Dec 2026: "similar banner on each email
customised with each vendor details", "i need same logo").

Two kinds, drawn with Pillow from each payment or fine, with the ShuttleSpeed logo
(static/img/logo-round.png, and the wordmark logo-name.png on the bus):

* billing email: "Payment sent!" with the vendor, vehicle, invoice, gross billing, amount paid,
  date, period, payment mode, UTR / reference and the TDS (and fines) taken off;
* fine notice: "Fine imposed" with the vendor, vehicle, date, reason, amount, route, details and
  the fines now waiting.

Mail programs do not show SVG (Gmail blocks it, Outlook ignores it), and inline attachments do not
survive the Brevo API, so the email shows a PNG from /email/banner/<token>.png. The token is signed
with the app's secret key, so nobody can guess another vendor's banner; it carries what the
banner shows that could change later (the fines waiting, the notice date), so it stays as sent.
The same details are in the email's text, for mail programs that hide images.

Its bottom line shows the YouTube, Facebook and Instagram icons with "Follow us" and the website,
from Payment rules ("youtube_url", "facebook_url", "instagram_url", "website"). A picture cannot be
clicked, so the email links each page in the line under it (emails/_frame.html).
"""
from __future__ import annotations

import io
from datetime import date
from functools import lru_cache
from pathlib import Path

from flask import abort, current_app, has_request_context, send_file, url_for
from itsdangerous import BadSignature, URLSafeSerializer
from PIL import Image, ImageDraw, ImageFont

W, H = 1200, 800   # shown 600 x 400 in the email; drawn at twice that again and scaled down
S = 2
ENDPOINT = "email_banner"

NAVY = (19, 40, 90)
RED = (215, 38, 28)
RED_LIGHT = (255, 150, 140)
GREEN = (47, 179, 68)
GREEN_RING = (95, 209, 111)
GREEN_LIGHT = (110, 227, 138)
INK = (18, 26, 46)
INK_2 = (53, 61, 82)
RULE = (211, 220, 236)
SKY = (211, 223, 241)
WHITE = (255, 255, 255)
PALE = (230, 234, 244)
ROAD = (30, 61, 134)
STRIPE = (42, 86, 184)
GLASS = (28, 43, 74)
TYRE = (27, 34, 51)

HERE = Path(__file__).resolve().parent
FONTS = HERE / "fonts"
IMAGES = HERE / "static" / "img"


@lru_cache(maxsize=256)
def _font(size: float, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), round(size * S))


@lru_cache(maxsize=8)
def _picture(name: str, width: int) -> Image.Image:
    """A logo from static/img, `width` pixels wide at the drawing scale (do not change it)."""
    im = Image.open(IMAGES / name).convert("RGBA")
    return im.resize((width, round(im.height * width / im.width)), Image.Resampling.LANCZOS)


def _bezier(p0, p1, p2, p3, n: int = 48) -> list[tuple[float, float]]:
    out = []
    for i in range(n + 1):
        t = i / n
        u = 1 - t
        out.append((u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
                    u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1]))
    return out


def _quad(p0, p1, p2, n: int = 32) -> list[tuple[float, float]]:
    out = []
    for i in range(n + 1):
        t = i / n
        u = 1 - t
        out.append((u * u * p0[0] + 2 * u * t * p1[0] + t * t * p2[0], u * u * p0[1] + 2 * u * t * p1[1] + t * t * p2[1]))
    return out


def _rupees(value: float) -> str:
    from . import format_inr
    value = float(value or 0)
    return "\u20b9" + format_inr(value, 0 if round(value, 2).is_integer() else 2)


def _period(start: date, end: date, short: bool = False) -> str:
    if start == end:
        return f"{start:%d %b %Y}"
    if short and (start.year, start.month) == (end.year, end.month):
        return f"{start:%d} \u2013 {end:%d %b %Y}"
    if start.year == end.year:
        return f"{start:%d %b} \u2013 {end:%d %b %Y}"
    return f"{start:%d %b %Y} \u2013 {end:%d %b %Y}"


class _Canvas:
    """Coordinates are in banner pixels (1200 x 800); everything is drawn at S times that."""

    def __init__(self):
        top = Image.new("RGB", (W * S, H * S), WHITE)
        bottom = Image.new("RGB", (W * S, H * S), (233, 239, 248))
        self.img = Image.composite(bottom, top, Image.linear_gradient("L").resize((W * S, H * S)))
        self.d = ImageDraw.Draw(self.img)

    # shapes ---------------------------------------------------------------------------
    @staticmethod
    def _xy(points):
        return [(x * S, y * S) for x, y in points]

    @staticmethod
    def _box(box):
        return [v * S for v in box]

    def poly(self, points, fill):
        self.d.polygon(self._xy(points), fill=fill)

    def rrect(self, box, radius, fill=None, outline=None, width=0):
        self.d.rounded_rectangle(self._box(box), radius=radius * S, fill=fill, outline=outline, width=round(width * S))

    def rect(self, box, fill):
        self.d.rectangle(self._box(box), fill=fill)

    def circle(self, cx, cy, r, fill=None, outline=None, width=0):
        self.d.ellipse(self._box((cx - r, cy - r, cx + r, cy + r)), fill=fill, outline=outline, width=round(width * S))

    def ellipse(self, box, fill=None, outline=None, width=0):
        self.d.ellipse(self._box(box), fill=fill, outline=outline, width=round(width * S))

    def chord(self, box, start, end, fill):
        self.d.chord(self._box(box), start, end, fill=fill)

    def line(self, points, fill, width, round_caps=True):
        self.d.line(self._xy(points), fill=fill, width=round(width * S), joint="curve")
        if round_caps:
            for x, y in (points[0], points[-1]):
                self.circle(x, y, width / 2, fill=fill)

    def gradient_rrect(self, box, radius, colours):
        """A rounded square shaded from the first colour (bottom left) to the last (top right)."""
        x0, y0, x1, y1 = (round(v * S) for v in box)
        w, h = x1 - x0, y1 - y0
        shade = Image.new("RGB", (w, h))
        px = shade.load()
        steps = len(colours) - 1
        for yy in range(h):
            for xx in range(w):
                t = min(0.9999, (xx / w + 1 - yy / h) / 2)
                i = int(t * steps)
                f = t * steps - i
                a, b = colours[i], colours[i + 1]
                px[xx, yy] = tuple(round(a[k] + (b[k] - a[k]) * f) for k in range(3))
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=round(radius * S), fill=255)
        self.img.paste(shade, (x0, y0), mask)

    def shadow(self, box, rgba):
        layer = Image.new("RGBA", self.img.size, (0, 0, 0, 0))
        ImageDraw.Draw(layer).ellipse(self._box(box), fill=rgba)
        self.img.paste(layer, (0, 0), layer)

    def picture(self, name, x, y, width):
        """A logo with its top-left corner at (x, y), `width` banner pixels wide."""
        im = _picture(name, round(width * S))
        self.img.paste(im, (round(x * S), round(y * S)), im)
        return im.height / S

    # text -----------------------------------------------------------------------------
    @staticmethod
    def width(parts, size, bold=True) -> float:
        f = _font(size, bold)
        return sum(f.getlength(t) for t, _ in parts) / S

    def text(self, x, y, parts, size, bold=True, italic=False, align="left", anchor_v="s"):
        """`parts`: [(text, colour)], drawn one after another from (x, y): y is the baseline
        (anchor_v "s") or the middle of the line ("m"); align "left" or "center"."""
        if isinstance(parts, str):
            parts = [(parts, INK)]
        f = _font(size, bold)
        total = sum(f.getlength(t) for t, _ in parts)
        x2 = x * S - (total / 2 if align == "center" else 0)
        y2 = y * S
        if not italic:
            for t, colour in parts:
                self.d.text((x2, y2), t, font=f, fill=colour, anchor="l" + anchor_v)
                x2 += f.getlength(t)
            return
        # italic: the bundled font has no italic, so the line is drawn upright and slanted
        ascent, descent = f.getmetrics()
        slant = 0.2
        pad = int(slant * ascent) + 6
        base = ascent + 4
        layer = Image.new("RGBA", (int(total) + 2 * pad, ascent + descent + 8), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        cx = pad
        for t, colour in parts:
            ld.text((cx, base), t, font=f, fill=colour, anchor="ls")
            cx += f.getlength(t)
        layer = layer.transform(layer.size, Image.Transform.AFFINE, (1, slant, -slant * base, 0, 1, 0),
                                resample=Image.Resampling.BICUBIC)
        if anchor_v == "m":
            y2 += (ascent - descent) / 2 * 0.62
        self.img.paste(layer, (round(x2 - pad), round(y2 - base)), layer)

    @classmethod
    def fit(cls, text: str, size: float, max_width: float, bold=True, smallest: float | None = None):
        """(text, size) that fits max_width: a smaller size first, then cut with an ellipsis."""
        smallest = smallest or size * 0.8
        while size > smallest and cls.width([(text, None)], size, bold) > max_width:
            size -= 0.5
        if cls.width([(text, None)], size, bold) > max_width:
            while text and cls.width([(text + "\u2026", None)], size, bold) > max_width:
                text = text[:-1]
            text = text.rstrip() + "\u2026"
        return text, size

    @classmethod
    def fit_parts(cls, parts, size, max_width, bold=True, smallest=None):
        smallest = smallest or size * 0.6
        while size > smallest and cls.width(parts, size, bold) > max_width:
            size -= 0.5
        return size

    def png(self) -> bytes:
        out = io.BytesIO()
        self.img.resize((W, H), Image.Resampling.LANCZOS).save(out, "PNG", compress_level=7)
        return out.getvalue()


# --------------------------------------------------------------------------- icons (navy, 28 px)

def _icon(c: _Canvas, name: str, cx: float, cy: float, colour=NAVY) -> None:
    if name == "person":
        c.circle(cx, cy - 7, 7, fill=colour)
        c.chord((cx - 14, cy - 1, cx + 14, cy + 23), 180, 360, fill=colour)
    elif name == "bus":
        c.rrect((cx - 13, cy - 12, cx + 13, cy + 8), 5, fill=colour)
        c.rrect((cx - 9, cy - 8, cx + 9, cy), 2, fill=WHITE)
        c.rrect((cx - 11, cy + 8, cx - 5, cy + 13), 1, fill=colour)
        c.rrect((cx + 5, cy + 8, cx + 11, cy + 13), 1, fill=colour)
    elif name == "invoice":
        c.poly([(cx - 11, cy - 14), (cx + 5, cy - 14), (cx + 12, cy - 7), (cx + 12, cy + 14), (cx - 11, cy + 14)], colour)
        for y, x_end in ((cy - 3, cx + 8), (cy + 3, cx + 8), (cy + 9, cx + 2)):
            c.line([(cx - 7, y), (x_end, y)], WHITE, 2.4)
    elif name == "calendar":
        c.rrect((cx - 13, cy - 11, cx + 13, cy + 13), 4, fill=colour)
        c.rrect((cx - 8, cy - 16, cx - 5, cy - 8), 1.5, fill=colour)
        c.rrect((cx + 5, cy - 16, cx + 8, cy - 8), 1.5, fill=colour)
        c.rect((cx - 10, cy - 4, cx + 10, cy + 10), WHITE)
        for dx, dy in ((-7, -1), (-1.5, -1), (4, -1), (-7, 4), (-1.5, 4)):
            c.rect((cx + dx, cy + dy, cx + dx + 3, cy + dy + 3), colour)
    elif name == "clock":
        c.circle(cx, cy, 12.5, outline=colour, width=3.5)
        c.line([(cx, cy - 7), (cx, cy + 1), (cx + 6, cy + 5)], colour, 3)
    elif name == "mode":   # money moving: two arrows
        c.circle(cx, cy, 14, fill=colour)
        c.line([(cx - 7, cy - 4), (cx + 5, cy - 4)], WHITE, 2.6)
        c.poly([(cx + 9, cy - 4), (cx + 3, cy - 8.5), (cx + 3, cy + 0.5)], WHITE)
        c.line([(cx + 7, cy + 4), (cx - 5, cy + 4)], WHITE, 2.6)
        c.poly([(cx - 9, cy + 4), (cx - 3, cy - 0.5), (cx - 3, cy + 8.5)], WHITE)
    elif name == "pin":
        c.circle(cx, cy - 4, 10, fill=colour)
        c.poly([(cx - 8.5, cy + 1), (cx + 8.5, cy + 1), (cx, cy + 14)], colour)
        c.circle(cx, cy - 4, 3.5, fill=WHITE)
    else:   # a symbol in a circle (or a square for "#")
        symbol = {"rupee": "\u20b9", "hash": "#", "percent": "%", "info": "i", "minus": "\u2212"}.get(name, "?")
        if name == "hash":
            c.rrect((cx - 13, cy - 13, cx + 13, cy + 13), 5, fill=colour)
        else:
            c.circle(cx, cy, 14, fill=colour)
        c.text(cx, cy, [(symbol, WHITE)], 17 if name in ("rupee", "hash", "info") else 15, bold=True,
               align="center", anchor_v="m")


# --------------------------------------------------------------------------- the banner

SOCIALS = (("youtube", "youtube_url", "YouTube"), ("facebook", "facebook_url", "Facebook"),
           ("instagram", "instagram_url", "Instagram"))


def socials(settings: dict) -> list[tuple[str, str, str]]:
    """(kind, name, address) of the social pages set on Payment rules (user, 17 Dec 2026: these
    instead of the phone numbers). A picture cannot be clicked, so the email links them under it."""
    return [(kind, label, (settings.get(key) or "").strip()) for kind, key, label in SOCIALS
            if (settings.get(key) or "").strip()]


def website_url(settings: dict) -> str | None:
    site = (settings.get("website") or "").strip()
    if not site:
        return None
    return site if site.lower().startswith(("https://", "http://")) else f"https://{site}"


def _social_icon(c: "_Canvas", kind: str, cx: float, cy: float) -> None:
    if kind == "youtube":
        c.rrect((cx - 16, cy - 11.5, cx + 16, cy + 11.5), 6, fill=(255, 0, 0))
        c.poly([(cx - 5, cy - 6.5), (cx - 5, cy + 6.5), (cx + 7.5, cy)], WHITE)
    elif kind == "facebook":
        c.circle(cx, cy, 15, fill=(24, 119, 242))
        c.text(cx + 1.5, cy + 6, [("f", WHITE)], 25, bold=True, align="center", anchor_v="s")
    else:   # instagram: the camera on its yellow-to-purple square
        c.gradient_rrect((cx - 15, cy - 15, cx + 15, cy + 15), 8,
                         [(254, 218, 117), (245, 133, 41), (221, 42, 123), (129, 52, 175)])
        c.rrect((cx - 10, cy - 10, cx + 10, cy + 10), 6, outline=WHITE, width=2.4)
        c.circle(cx, cy, 4.8, outline=WHITE, width=2.4)
        c.circle(cx + 6, cy - 6, 1.6, fill=WHITE)


def _draw(*, title, subtitle, badge, rows, thanks, note, settings) -> bytes:
    """badge: "check" (green), "alert" (red). rows: [(icon, label, value, style)] for the left
    column, then the right column (five each); style None, "money" or "fine"."""
    c = _Canvas()
    alert = badge == "alert"
    accent, accent_ring, accent_light = (RED, (238, 120, 110), RED_LIGHT) if alert else (GREEN, GREEN_RING, GREEN_LIGHT)

    # the navy and red swoosh, top right
    c.poly(_bezier((590, 178), (800, 150), (1010, 80), (1200, -10)) + [(1200, 150)]
           + _bezier((1200, 150), (1010, 175), (800, 185), (590, 178)), NAVY)
    c.poly(_bezier((650, 125), (860, 92), (1040, 25), (1140, -25)) + [(1210, -25)]
           + _bezier((1210, -25), (1060, 50), (870, 107), (650, 125)), RED)

    # the logo, and the line beside it
    c.picture("logo-round.png", 44, 28, 168)
    c.line([(246, 52), (246, 172)], NAVY, 3, round_caps=False)
    c.text(274, 104, [("Your trusted", NAVY)], 30, italic=True)
    c.text(274, 146, [("commute partner", NAVY)], 30, italic=True)

    # headline band with the tick (or the "!")
    c.rrect((250, 207, 1140, 357), 75, fill=NAVY)
    for a, b in (((92, 240), (66, 230)), ((108, 212), (90, 192)), ((88, 270), (62, 272))):
        c.line([a, b], accent, 7)
    c.circle(200, 282, 84, fill=WHITE)
    c.circle(200, 282, 76, fill=accent)
    c.circle(200, 282, 63, outline=accent_ring, width=3)
    if alert:
        c.line([(200, 242), (200, 292)], WHITE, 17)
        c.circle(200, 318, 10, fill=WHITE)
    else:
        c.line([(165, 285), (191, 311), (239, 257)], WHITE, 16)
    title_parts = [(title[0], WHITE), (title[1], accent_light)]
    size = c.fit_parts(title_parts, 72, 760)
    c.text(712, 287, title_parts, size, italic=True, align="center")
    sub, sub_size = c.fit(subtitle, 25, 790, bold=False, smallest=19)
    c.text(712, 336, [(sub, PALE)], sub_size, bold=False, italic=True, align="center")
    c.line(_quad((572, 349), (712, 343), (852, 349)), accent_light, 3)

    # city behind the bus
    for x, top, w in ((820, 640, 30), (854, 618, 26), (884, 630, 36), (924, 612, 24), (952, 624, 34), (990, 614, 28),
                      (1022, 632, 38), (1064, 612, 26), (1094, 620, 34), (1132, 616, 30), (1166, 626, 34)):
        c.rect((x, top, x + w, 760), SKY)

    # the details: five rows a side
    c.rrect((30, 384, 1170, 606), 18, fill=WHITE, outline=RULE, width=2)
    c.line([(606, 400), (606, 590)], RULE, 2, round_caps=False)
    # (shown at half size in the email, so the text is as large as the columns allow)
    columns = ((72, 102, 298, 314, 592), (648, 678, 874, 890, 1160))
    for i, (icon, label, value, style) in enumerate(rows[:10]):
        icon_x, label_x, colon_x, value_x, right = columns[i // 5]
        cy = 412 + 42 * (i % 5)
        _icon(c, icon, icon_x, cy)
        lab, lab_size = c.fit(label, 21, colon_x - label_x - 8, bold=False, smallest=17)
        c.text(label_x, cy, [(lab, INK_2)], lab_size, bold=False, anchor_v="m")
        c.text(colon_x, cy, [(":", INK_2)], 21, bold=False, anchor_v="m")
        colour = {"money": NAVY, "fine": RED}.get(style, INK)
        val, val_size = c.fit(value or "\u2014", 25 if style else 23, right - value_x, smallest=17)
        c.text(value_x, cy, [(val, colour)], val_size, anchor_v="m")

    # thank you
    thanks, thanks_size = c.fit(thanks, 24, 780, smallest=18)
    c.text(34, 652, [(thanks, NAVY)], thanks_size, italic=True)
    note, note_size = c.fit(note, 19, 780, bold=False, smallest=15)
    c.text(34, 684, [(note, INK_2)], note_size, bold=False)
    c.line(_bezier((34, 700), (150, 695), (300, 695), (430, 701)), RED, 3)

    # road and bus
    c.poly([(560, 800)] + _bezier((560, 800), (760, 750), (980, 746), (1200, 744)) + [(1200, 800)], ROAD)
    for a, b in (((760, 784), (800, 780)), ((870, 778), (910, 776)), ((990, 775), (1030, 774)), ((1110, 773), (1150, 772))):
        c.line([a, b], (220, 228, 245), 3)
    c.shadow((857, 747, 1187, 761), (11, 27, 66, 80))
    c.rrect((872, 636, 1172, 732), 14, fill=WHITE, outline=(185, 196, 216), width=2)
    c.poly([(876, 690), (876, 668), (879, 652), (894, 642), (912, 642), (912, 690)], GLASS)
    c.rrect((920, 646, 1164, 680), 5, fill=GLASS)
    for x in (968, 1016, 1064, 1112):
        c.line([(x, 646), (x, 680)], WHITE, 3, round_caps=False)
    c.picture("logo-name.png", 978, 683, 136)
    c.line(_bezier((880, 712), (970, 703), (1060, 718), (1168, 705)), RED, 3)
    c.poly(_bezier((876, 716), (960, 708), (1060, 724), (1168, 710)) + [(1168, 724)]
           + _bezier((1168, 724), (1060, 736), (960, 722), (876, 729)), STRIPE)
    c.rrect((875, 698, 887, 704), 2, fill=(255, 211, 107))
    for x in (928, 1116):
        c.circle(x, 734, 22, fill=TYRE)
        c.circle(x, 734, 9, fill=(195, 202, 217))

    # social pages ("Follow us") and the website
    social = socials(settings)
    site = (settings.get("website") or "").strip()
    if social or site:
        c.rrect((30, 718, 750, 778), 30, fill=NAVY)
        x, cy = 54, 748
        if social:
            for kind, _, _ in social:
                _social_icon(c, kind, x + 16, cy)
                x += 44
            c.text(x + 2, cy, [("Follow us", WHITE)], 21, anchor_v="m")
            x += 2 + c.width([("Follow us", None)], 21)
            if site:
                c.line([(x + 20, cy - 15), (x + 20, cy + 15)], (120, 137, 176), 2, round_caps=False)
                x += 40
        if site:
            c.circle(x + 15, cy, 13, outline=WHITE, width=2.5)
            c.ellipse((x + 9, cy - 13, x + 21, cy + 13), outline=WHITE, width=2.5)
            c.line([(x + 2, cy), (x + 28, cy)], WHITE, 2.5, round_caps=False)
            text, size = c.fit(site, 22, 742 - (x + 40), smallest=15)
            c.text(x + 40, cy, [(text, WHITE)], size, anchor_v="m")
    return c.png()


def payment_banner(payment, settings: dict | None = None) -> bytes:
    from .models import get_settings
    s = settings or get_settings()
    company = s.get("company_name") or "ShuttleSpeed"
    if payment.is_void:
        title, badge = ("Payment ", "voided"), "alert"
        subtitle = "This payment was cancelled. Its days will be paid again."
    else:
        title, badge = ("Payment ", "sent!"), "check"
        subtitle = f"{_rupees(payment.amount)} has been paid for {_period(payment.period_start, payment.period_end, True)}."
    tds = _rupees(payment.tds_amount) + (f" ({payment.tds_rate:g}%)" if payment.tds_rate else "")
    if payment.fine_amount:
        deductions = ("percent", "TDS + fines", f"{_rupees(payment.tds_amount)} + {_rupees(payment.fine_amount)}", None)
    else:
        deductions = ("percent", "TDS deducted", tds, None)
    rows = [
        ("person", "Vendor / partner", payment.vendor_name, None),
        ("bus", "Vehicle", payment.vehicle_number, None),
        ("invoice", "Invoice number", payment.invoice_no, None),
        ("rupee", "Gross billing", _rupees(payment.gross), None),
        ("rupee", "Amount paid", _rupees(payment.amount), "money"),
        ("calendar", "Payment date", f"{payment.paid_on:%d %b %Y}", None),
        ("clock", "Payment period", _period(payment.period_start, payment.period_end), None),
        ("mode", "Payment mode", payment.payment_mode_label or None, None),
        ("hash", "UTR / reference", payment.reference, None),
        deductions,
    ]
    return _draw(title=title, subtitle=subtitle, badge=badge, rows=rows, settings=s,
                 thanks=f"Thank you for being a valued partner with {company}.",
                 note="For any queries, please contact our accounts department.")


def fine_banner(fine, vehicle, waiting: int, waiting_total: float, sent_on: date,
                settings: dict | None = None) -> bytes:
    from .models import get_settings
    s = settings or get_settings()
    company = s.get("company_name") or "ShuttleSpeed"
    rows = [
        ("person", "Vendor / partner", vehicle.fleet_partner if vehicle else None, None),
        ("bus", "Vehicle", fine.vehicle_number, None),
        ("calendar", "Fine date", f"{fine.fine_date:%d %b %Y}", None),
        ("info", "Reason", fine.reason, None),
        ("rupee", "Fine amount", _rupees(fine.amount), "fine"),
        ("clock", "Notice date", f"{sent_on:%d %b %Y}", None),
        ("pin", "Route", vehicle.route_name if vehicle else None, None),
        ("invoice", "Details", fine.note, None),
        ("hash", "Fines waiting", f"{waiting} \u00b7 {_rupees(waiting_total)}" if waiting else None, None),
        ("mode", "Deducted from", "The next payment", None),
    ]
    return _draw(title=("Fine ", "imposed"), badge="alert", rows=rows, settings=s,
                 subtitle=f"{_rupees(fine.amount)} will be deducted from {fine.vehicle_number}'s next payment.",
                 thanks=f"Thank you for being a valued partner with {company}.",
                 note="If you think this fine is wrong, reply to this email before the next payment.")


# --------------------------------------------------------------------------- links in emails

def _signer() -> URLSafeSerializer:
    return URLSafeSerializer(current_app.config["SECRET_KEY"], salt="email-banner")


def payment_url(payment) -> str | None:
    """Address of a payment's banner for its billing email, or None outside a request."""
    return _url(["p", payment.id])


def sample_payment():
    """Made-up details for the test email's banner before any payment is made."""
    from datetime import timedelta
    from types import SimpleNamespace

    from .models import local_today
    today = local_today()
    start = today - timedelta(days=today.weekday() + 7)   # Monday of last week
    return SimpleNamespace(is_void=False, vendor_name="Example Travels", vehicle_number="WB00AB1234",
                           invoice_no=f"INV-{today:%Y%m}-0000", gross=25000.0, amount=24750.0, tds_amount=250.0,
                           tds_rate=1.0, fine_amount=0.0, paid_on=today, period_start=start,
                           period_end=start + timedelta(days=6), payment_mode_label="NEFT", reference="UTR0000000000")


def sample_url() -> str | None:
    return _url(["t"])


def fine_url(fine, waiting: int, waiting_total: float, sent_on: date) -> str | None:
    return _url(["f", fine.id, int(waiting), round(float(waiting_total), 2), sent_on.isoformat()])


def _url(data) -> str | None:
    if not has_request_context():
        return None
    try:
        return url_for(ENDPOINT, token=_signer().dumps(data), _external=True)
    except Exception:  # noqa: BLE001 - an email without its banner is still a good email
        current_app.logger.exception("Could not build the email banner address")
        return None


def init_app(app) -> None:
    @app.route("/email/banner/<token>.png", endpoint=ENDPOINT)
    def email_banner(token: str):
        from .extensions import db
        from .models import Fine, Payment, Vehicle
        try:
            data = _signer().loads(token)
        except BadSignature:
            abort(404)
        if data[0] == "p":
            payment = db.session.get(Payment, data[1]) or abort(404)
            png = payment_banner(payment)
        elif data[0] == "t":   # the test email, before any payment exists
            png = payment_banner(sample_payment())
        elif data[0] == "f" and len(data) == 5:
            fine = db.session.get(Fine, data[1]) or abort(404)
            vehicle = Vehicle.query.filter_by(number=fine.vehicle_number).first()
            png = fine_banner(fine, vehicle, data[2], data[3], date.fromisoformat(data[4]))
        else:
            abort(404)
        response = send_file(io.BytesIO(png), mimetype="image/png", max_age=86400)
        response.headers["X-Robots-Tag"] = "noindex"
        return response
