"""Watermarks on what is printed or downloaded.

* Invoice PDF: a large diagonal "PAID" behind the content of every page ("VOID" once the payment
  is voided, so a voided invoice never reads as paid). payments.invoice_pdf, invoice_stamp().
* Everything else carries "ShuttleSpeed Confidential":
  - browser printouts: a large diagonal text on every page (app.css, @media print on body::before);
  - Excel files: the text in the printed header and footer of every sheet, plus the file properties
    (mark_workbook). Excel has no watermark of its own; this is what it prints on every page.
"""
from __future__ import annotations

TEXT = "ShuttleSpeed Confidential"
PAID, VOID = "PAID", "VOID"
# light tints, so the invoice stays easy to read through the stamp
PAID_COLOUR = (205, 232, 214)   # soft green
VOID_COLOUR = (245, 208, 205)   # soft red


def invoice_stamp(payment) -> tuple[str, tuple[int, int, int]]:
    """The stamp for an invoice PDF: PAID, or VOID when the payment was voided."""
    if getattr(payment, "is_void", False):
        return VOID, VOID_COLOUR
    return PAID, PAID_COLOUR

# &K = font colour, &B = bold; shown at the top centre of every printed page
_HEADER = '&"Arial,Bold"&16&K9AA3B5' + TEXT
_FOOTER_LEFT = '&"Arial,Regular"&9&K9AA3B5' + TEXT
_FOOTER_RIGHT = '&"Arial,Regular"&9&K9AA3B5Page &P of &N'


def mark_workbook(wb) -> None:
    """Put the confidential mark on every sheet's printed header and footer, and in the file properties."""
    for ws in wb.worksheets:
        for hf in (ws.oddHeader, ws.evenHeader, ws.firstHeader):
            hf.center.text = _HEADER
        for hf in (ws.oddFooter, ws.evenFooter, ws.firstFooter):
            hf.left.text = _FOOTER_LEFT
            hf.right.text = _FOOTER_RIGHT
    wb.properties.keywords = TEXT
    wb.properties.category = TEXT
    if not wb.properties.title:
        wb.properties.title = TEXT
