"""
Documentos que se descargan: PDF de cobro, comprobante del ticket (PDF) e imagen del ticket.

Los PDF siguen el diseño "moderno" de Solvo: banda de color con el logo en la
primera página, encabezado reducido en las siguientes y "Página X de Y" al pie.
Las letras (Inter, licencia OFL) vienen en tickets/fonts para que el PDF se vea
igual en cualquier servidor.

Los datos del emisor y de pago salen de Configuración (AppSettings).
"""
import io
import logging
from pathlib import Path
from xml.sax.saxutils import escape

from django.utils import timezone
from PIL import Image, ImageDraw
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (
    BaseDocTemplate, Frame, KeepTogether, NextPageTemplate, PageTemplate, Paragraph, Spacer, Table,
    TableStyle,
)

logger = logging.getLogger(__name__)

FONT_DIR = Path(__file__).resolve().parent / "fonts"

# ─────────────────────────────────────────────────────────────
#  Medidas y colores
# ─────────────────────────────────────────────────────────────

W, H = A4
MARGIN_X = 16 * mm
CONTENT_W = W - 2 * MARGIN_X
BAND_H = 46 * mm       # banda de color de la primera página
FIRST_TOP = 57 * mm    # el contenido de la primera página parte bajo la banda
LATER_TOP = 27 * mm    # páginas siguientes: encabezado reducido
BOTTOM = 20 * mm

INK = colors.HexColor("#0F172A")
TEXT = colors.HexColor("#334155")
MUTED = colors.HexColor("#64748B")
LINE = colors.HexColor("#E2E8F0")
SOFT = colors.HexColor("#F8FAFC")
SOFT2 = colors.HexColor("#F1F5F9")
BRAND = colors.HexColor("#4F46E5")
BRAND_DARK = colors.HexColor("#312E81")
BRAND_SOFT = colors.HexColor("#EEF2FF")
BRAND_TINT = colors.HexColor("#C7D2FE")
EMERALD = colors.HexColor("#047857")
EMERALD_SOFT = colors.HexColor("#ECFDF5")
AMBER = colors.HexColor("#92400E")
AMBER_SOFT = colors.HexColor("#FFFBEB")
RED = colors.HexColor("#B91C1C")
RED_SOFT = colors.HexColor("#FEF2F2")
WHITE = colors.white

# Fondo y texto del chip de estado (contraste ≥ 4.5:1)
CHIP_TONES = {
    "pending": (AMBER_SOFT, AMBER),
    "paid": (EMERALD_SOFT, EMERALD),
    "done": (EMERALD_SOFT, EMERALD),
    "void": (RED_SOFT, RED),
    "draft": (SOFT2, TEXT),
    "open": (BRAND_SOFT, BRAND_DARK),
}

CATEGORY = {
    "software": ("Software", "#6366F1"),
    "hardware": ("Hardware", "#D97706"),
    "email": ("Correo", "#059669"),
}
# Lo usa la imagen PNG del ticket
CATEGORY_LABELS = {"software": "Software", "hardware": "Hardware", "email": "Email / Correo"}

# Nombres de fuente; si faltan los TTF se usa Helvetica para no romper la descarga
FONT = {"regular": "Inter", "medium": "Inter-Medium", "semibold": "Inter-SemiBold", "bold": "Inter-Bold"}
_fonts_ready = False


def _register_fonts():
    global _fonts_ready
    if _fonts_ready:
        return
    try:
        for name, file in (("Inter", "Inter-Regular"), ("Inter-Medium", "Inter-Medium"),
                           ("Inter-SemiBold", "Inter-SemiBold"), ("Inter-Bold", "Inter-Bold")):
            pdfmetrics.registerFont(TTFont(name, str(FONT_DIR / f"{file}.ttf")))
        pdfmetrics.registerFontFamily("Inter", normal="Inter", bold="Inter-Bold",
                                      italic="Inter", boldItalic="Inter-Bold")
    except Exception:
        logger.exception("[PDF] No se pudieron cargar las fuentes Inter; se usa Helvetica")
        FONT.update(regular="Helvetica", medium="Helvetica", semibold="Helvetica-Bold", bold="Helvetica-Bold")
    _fonts_ready = True


# ─────────────────────────────────────────────────────────────
#  Utilidades
# ─────────────────────────────────────────────────────────────

def _style(size=9.5, font="regular", color=TEXT, leading=None, right=False):
    st = ParagraphStyle(f"s-{size}-{font}", fontName=FONT[font], fontSize=size,
                        leading=leading or round(size * 1.38, 1), textColor=color)
    if right:
        st.alignment = TA_RIGHT
    return st


def _t(value):
    """Texto del usuario listo para un Paragraph (escapado, con saltos de línea)."""
    return escape(str(value or "")).replace("\n", "<br/>")


def _clp(value):
    return "—" if value is None else "$ " + f"{int(round(value)):,}".replace(",", ".")


def _local(dt):
    return timezone.localtime(dt) if dt and timezone.is_aware(dt) else dt


def _d(value):
    """datetime o date → 21/12/2026."""
    if not value:
        return "—"
    return _local(value).strftime("%d/%m/%Y") if hasattr(value, "hour") else value.strftime("%d/%m/%Y")


def _dt(value):
    return _local(value).strftime("%d/%m/%Y %H:%M") if value else "—"


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def _fit(text, font, size, max_w):
    """Recorta con … para que quepa en max_w puntos."""
    if pdfmetrics.stringWidth(text, font, size) <= max_w:
        return text
    while text and pdfmetrics.stringWidth(text + "…", font, size) > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


def _chunks(text, limit=420, max_lines=10):
    """Parte un texto largo en bloques. Una fila de tabla no se puede partir entre
    páginas, así que un mensaje muy largo va en varias filas."""
    lines = []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            lines.append(line[:cut])
            line = line[cut:].lstrip()
        lines.append(line)
    blocks, current = [], []
    for line in lines:
        size = sum(len(x) + 1 for x in current)
        if current and (size + len(line) > limit or len(current) >= max_lines):
            blocks.append("\n".join(current))
            current = []
        current.append(line)
    blocks.append("\n".join(current))
    return [b for b in blocks if b.strip()] or [""]


# ─────────────────────────────────────────────────────────────
#  Página: banda, encabezado reducido, pie y marca de agua
# ─────────────────────────────────────────────────────────────

def _solvo_mark(c, x, y, size, bg, fg):
    """Logo de Solvo (S de puntos)."""
    dots = [(43, 18, 4, .6), (30, 13.5, 4.6, .72), (20, 24, 5.2, .84), (33, 33, 5.6, 1), (44, 44, 6, 1), (29, 51, 6.4, 1)]
    s = size / 64
    c.saveState()
    c.setFillColor(bg)
    c.roundRect(x, y, size, size, 15 * s, stroke=0, fill=1)
    for cx, cy, r, alpha in dots:
        c.setFillColor(fg, alpha=alpha)
        c.circle(x + cx * s, y + size - cy * s, r * s, stroke=0, fill=1)
    c.restoreState()


class _Page:
    """Lo que se dibuja fuera del contenido en cada página."""

    def __init__(self, config, title, subtitle, chip=None, tone="open", watermark=None):
        self.issuer = config.issuer_name or "Soporte TI"
        self.title = title
        self.subtitle = subtitle
        self.chip = chip
        self.tone = tone
        self.watermark = watermark
        self.footer_line = " · ".join(
            p for p in (config.issuer_name, f"RUT {config.issuer_rut}" if config.issuer_rut else "",
                        config.issuer_email) if p
        )

    def _chip(self, c, right_x, y):
        if not self.chip:
            return 0
        bg, fg = CHIP_TONES.get(self.tone, CHIP_TONES["open"])
        c.setFont(FONT["semibold"], 8)
        width = pdfmetrics.stringWidth(self.chip, FONT["semibold"], 8) + 12
        c.setFillColor(bg)
        c.roundRect(right_x - width, y, width, 14, 7, stroke=0, fill=1)
        c.setFillColor(fg)
        c.drawString(right_x - width + 6, y + 4.2, self.chip)
        return width

    def first(self, c, doc):
        c.saveState()
        c.setFillColor(BRAND_DARK)
        c.rect(0, H - BAND_H, W, BAND_H, stroke=0, fill=1)
        c.setFillColor(BRAND, alpha=0.55)
        c.circle(W - 14 * mm, H + 6 * mm, 44 * mm, stroke=0, fill=1)
        _solvo_mark(c, MARGIN_X, H - 21 * mm, 9 * mm, bg=WHITE, fg=BRAND)
        c.setFillColor(WHITE)
        c.setFont(FONT["semibold"], 10)
        c.drawString(28 * mm, H - 15.2 * mm, _fit(self.issuer, FONT["semibold"], 10, W - 90 * mm))
        c.setFillColor(BRAND_TINT)
        c.setFont(FONT["regular"], 7.5)
        c.drawString(28 * mm, H - 19.6 * mm, "Soporte TI")
        c.setFillColor(WHITE)
        c.setFont(FONT["bold"], 22)
        c.drawString(MARGIN_X, H - 35 * mm, self.title)
        chip_w = self._chip(c, W - MARGIN_X, H - 38.5 * mm)
        c.setFillColor(BRAND_TINT)
        c.setFont(FONT["medium"], 10)
        c.drawString(MARGIN_X, H - 41 * mm,
                     _fit(self.subtitle, FONT["medium"], 10, CONTENT_W - chip_w - 8 * mm))
        c.restoreState()

    def later(self, c, doc):
        c.saveState()
        _solvo_mark(c, MARGIN_X, H - 17 * mm, 6 * mm, bg=BRAND, fg=WHITE)
        c.setFillColor(INK)
        c.setFont(FONT["semibold"], 9)
        c.drawString(MARGIN_X + 8 * mm, H - 15.2 * mm, _fit(self.issuer, FONT["semibold"], 9, 70 * mm))
        c.setFillColor(MUTED)
        c.setFont(FONT["medium"], 8.5)
        right = f"{self.title} · {self.subtitle}" if self.subtitle else self.title
        c.drawRightString(W - MARGIN_X, H - 15.2 * mm, _fit(right, FONT["medium"], 8.5, CONTENT_W - 90 * mm))
        c.setStrokeColor(LINE)
        c.setLineWidth(0.8)
        c.line(MARGIN_X, H - 21 * mm, W - MARGIN_X, H - 21 * mm)
        c.restoreState()

    def end(self, c, doc):
        """Marca de agua (después del contenido, transparente para que se siga leyendo)."""
        if not self.watermark:
            return
        text, color = self.watermark
        c.saveState()
        c.setFillColor(color, alpha=0.09)
        c.setFont(FONT["bold"], 92)
        c.translate(W / 2, H / 2 - 15 * mm)
        c.rotate(32)
        c.drawCentredString(0, 0, text)
        c.restoreState()

    def footer(self, c, page, total):
        c.saveState()
        c.setFillColor(MUTED)
        c.setFont(FONT["regular"], 7.5)
        c.drawString(MARGIN_X, 10 * mm, _fit(self.footer_line, FONT["regular"], 7.5, CONTENT_W - 30 * mm))
        c.drawRightString(W - MARGIN_X, 10 * mm, f"Página {page} de {total}")
        c.restoreState()


def _numbered_canvas(footer):
    """Canvas que conoce el total de páginas antes de escribir el pie."""
    class NumberedCanvas(rl_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                footer(self, self._pageNumber, total)
                super().showPage()
            super().save()
    return NumberedCanvas


def _build(page, story, title, author):
    buf = io.BytesIO()
    doc = BaseDocTemplate(
        buf, pagesize=A4, title=title, author=author, creator="Solvo",
        leftMargin=MARGIN_X, rightMargin=MARGIN_X, topMargin=LATER_TOP, bottomMargin=BOTTOM,
    )
    pad = dict(leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    first = Frame(MARGIN_X, BOTTOM, CONTENT_W, H - FIRST_TOP - BOTTOM, id="first", **pad)
    later = Frame(MARGIN_X, BOTTOM, CONTENT_W, H - LATER_TOP - BOTTOM, id="later", **pad)
    doc.addPageTemplates([
        PageTemplate(id="first", frames=[first], onPage=page.first, onPageEnd=page.end),
        PageTemplate(id="later", frames=[later], onPage=page.later, onPageEnd=page.end),
    ])
    doc.build([NextPageTemplate("later")] + story, canvasmaker=_numbered_canvas(page.footer))
    buf.seek(0)
    return buf


# ─────────────────────────────────────────────────────────────
#  Piezas
# ─────────────────────────────────────────────────────────────

def _kpi_row(cells, gap=8, pad=10):
    """Tarjetas en una sola tabla para que todas tengan la misma altura.
    cells: (contenido, fondo, borde)."""
    n = len(cells)
    width = (CONTENT_W - gap * (n - 1)) / n
    row, widths = [], []
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), pad), ("RIGHTPADDING", (0, 0), (-1, -1), pad),
        ("TOPPADDING", (0, 0), (-1, -1), pad), ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
    ]
    for i, (content, bg, border) in enumerate(cells):
        col = len(row)
        row.append(content)
        widths.append(width)
        if bg:
            style.append(("BACKGROUND", (col, 0), (col, 0), bg))
        if border:
            style.append(("BOX", (col, 0), (col, 0), 0.8, border))
        if i < n - 1:
            row.append("")
            widths.append(gap)
            style += [("LEFTPADDING", (col + 1, 0), (col + 1, 0), 0),
                      ("RIGHTPADDING", (col + 1, 0), (col + 1, 0), 0)]
    table = Table([row], colWidths=widths)
    table.setStyle(TableStyle(style))
    return table


def _kpi(label, value, sub=None, value_style=None):
    parts = [Paragraph(label, _style(7.5, "medium", MUTED, 10)), Spacer(1, 3),
             Paragraph(value, value_style or _style(10, "semibold", INK, 13))]
    if sub:
        parts.append(Paragraph(sub, _style(8, color=MUTED, leading=11)))
    return parts


def _card(content, width, bg=WHITE, border=LINE, pad=10):
    table = Table([[content]], colWidths=[width])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), bg), ("BOX", (0, 0), (-1, -1), 0.8, border),
        ("LEFTPADDING", (0, 0), (-1, -1), pad), ("RIGHTPADDING", (0, 0), (-1, -1), pad),
        ("TOPPADDING", (0, 0), (-1, -1), pad), ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
        ("ROUNDEDCORNERS", [6, 6, 6, 6]),
    ]))
    return table


def _party(lines):
    """Primera línea en negrita; las vacías no se muestran."""
    lines = [line for line in lines if line]
    if not lines:
        return Paragraph("—", _style(9, color=INK, leading=13))
    html = f"<b>{_t(lines[0])}</b>" + "".join(f"<br/>{_t(line)}" for line in lines[1:])
    return Paragraph(html, _style(9, color=INK, leading=13))


def _issuer_lines(config):
    return [config.issuer_name, f"RUT {config.issuer_rut}" if config.issuer_rut else "",
            config.issuer_address, config.issuer_email, config.issuer_phone]


def _client_lines(company):
    address = " ".join((company.address or "").split())
    return [company.name, f"RUT {company.rut}" if company.rut else "", address, company.contact_email]


# ─────────────────────────────────────────────────────────────
#  PDF DE COBRO
# ─────────────────────────────────────────────────────────────

def _billing_pdf(*, config, title, subtitle, state, chip, client_label, client_lines, rows, period, fourth_header,
                 subtotal, iva_rate, iva_amount, total, kpi_total_label, kpi3, count_label,
                 bottom_left=None, warning=None, doc_title):
    """Arma cualquier PDF de cobro: emitido, borrador o detalle de la bandeja."""
    lab = _style(7.5, "medium", MUTED, 10)
    small = _style(8, color=MUTED, leading=11)
    th = _style(7.5, "semibold", WHITE)
    th_r = _style(7.5, "semibold", WHITE, right=True)
    td = _style(9, color=INK, leading=12)
    td_r = _style(9, "semibold", INK, 12, right=True)

    void = state == "void"
    total_html = f"<strike>{_clp(total)}</strike>" if void else _clp(total)
    total_style = _style(18, "bold", MUTED if void else BRAND, 22)
    iva_sub = f"Neto {_clp(subtotal)} + IVA {_clp(iva_amount)}" if iva_rate else None
    kpis = _kpi_row([
        (_kpi(kpi_total_label, total_html, iva_sub, total_style), BRAND_SOFT, None),
        (_kpi("Período", _t(period) or "—", count_label), None, LINE),
        (_kpi(*kpi3), None, LINE),
    ])

    parties = Table(
        [[Paragraph(client_label, lab), Paragraph("Emitido por", lab)],
         [_party(client_lines), _party(_issuer_lines(config))]],
        colWidths=[CONTENT_W / 2, CONTENT_W / 2],
    )
    parties.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 1), ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    data = [[Paragraph("TICKET", th), Paragraph("CATEGORÍA", th), Paragraph(_t(fourth_header).upper(), th),
             Paragraph("VALOR", th_r)]]
    for r in rows:
        label, dot = CATEGORY.get(r["category"], (r["category"] or "—", "#64748B"))
        meta = " · ".join(p for p in (r["token"], r.get("requester")) if p)
        data.append([
            Paragraph(f"<b>{_t(r['subject'])}</b><br/><font size=7.5 color='#64748B'>{_t(meta)}</font>", td),
            Paragraph(f"<font color='{dot}'>●</font> {_t(label)}", td),
            Paragraph(_t(r["fourth"] or "—"), td),
            Paragraph(_clp(r["value"]), td_r),
        ])
    n_items = len(data)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), INK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("ROUNDEDCORNERS", [6, 6, 6, 6]),
    ]
    if n_items > 1:
        style.append(("ROWBACKGROUNDS", (0, 1), (-1, n_items - 1), [WHITE, SOFT]))
    if iva_rate:
        for label, value in (("Subtotal neto", subtotal), (f"IVA {iva_rate}%", iva_amount)):
            data.append([Paragraph(label, _style(9, "medium", TEXT, 12, right=True)), "", "",
                         Paragraph(_clp(value), td_r)])
            row = len(data) - 1
            style += [("SPAN", (0, row), (2, row)), ("BACKGROUND", (0, row), (-1, row), WHITE),
                      ("TOPPADDING", (0, row), (-1, row), 5), ("BOTTOMPADDING", (0, row), (-1, row), 5)]
        style.append(("LINEABOVE", (0, n_items), (-1, n_items), 0.8, LINE))
    data.append([Paragraph("Total a pagar" if iva_rate and not void else "Total",
                           _style(10, "bold", WHITE, right=True)), "", "",
                 Paragraph(total_html, _style(11, "bold", WHITE, right=True))])
    last = len(data) - 1
    style += [("SPAN", (0, last), (2, last)), ("BACKGROUND", (0, last), (-1, last), MUTED if void else BRAND)]
    table = Table(data, colWidths=[CONTENT_W - 80 * mm, 30 * mm, 24 * mm, 26 * mm], repeatRows=1)
    table.setStyle(TableStyle(style))

    note_parts = []
    if warning:
        note_parts.append(Paragraph(warning, _style(8.5, "semibold", RED, 12)))
        note_parts.append(Spacer(1, 4))
    if config.cobro_note.strip():
        note_parts.append(Paragraph(_t(config.cobro_note.strip()), small))
    if bottom_left is not None:
        bottom = Table([[bottom_left, note_parts or ""]], colWidths=[100 * mm, CONTENT_W - 100 * mm])
        bottom.setStyle(TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (1, 0), (1, 0), 10),
        ]))
    else:
        bottom = note_parts

    story = [kpis, Spacer(1, 7 * mm), parties, Spacer(1, 7 * mm), table, Spacer(1, 8 * mm)]
    if bottom:
        story.append(KeepTogether(bottom))
    page = _Page(
        config, title, subtitle, chip=chip, tone=state or "open",
        watermark={"void": ("ANULADO", RED), "draft": ("BORRADOR", MUTED)}.get(state),
    )
    return _build(page, story, doc_title, config.issuer_name)


def _payment_card(config, reference=None):
    rows = list(config.payment_rows)
    if not rows:
        return None
    if reference:
        rows.append(("Referencia", reference))
    small = _style(8, color=MUTED, leading=11)
    value = _style(8.5, color=INK, leading=11)
    table = Table(
        [[Paragraph("Datos para transferencia", _style(9, "semibold", INK)), ""]]
        + [[Paragraph(_t(k), small), Paragraph(_t(v), value)] for k, v in rows],
        colWidths=[30 * mm, 60 * mm],
    )
    table.setStyle(TableStyle([
        ("SPAN", (0, 0), (1, 0)), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ("BOTTOMPADDING", (0, 0), (1, 0), 5), ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    return _card(table, 92 * mm)


def _paid_card(paid_on):
    return _card([Paragraph("Pago recibido", _style(9, "semibold", EMERALD)), Spacer(1, 2),
                  Paragraph(f"Registrado el {_d(paid_on)}. Gracias.", _style(8.5, color=TEXT, leading=12))],
                 92 * mm, bg=EMERALD_SOFT, border=EMERALD_SOFT)


def _cobro_rows(items):
    return [{"subject": i.subject, "token": i.token, "requester": i.requester, "category": i.category,
             "fourth": _d(i.closed_at), "value": i.value} for i in items]


def render_cobro_pdf(cobro, config=None):
    """PDF de un cobro emitido (panel y portal). Muestra su estado: pendiente, pagado o anulado."""
    from .models import AppSettings, Cobro
    _register_fonts()
    config = config or AppSettings.load()
    items = list(cobro.items.all())
    rows = _cobro_rows(items)
    issued = _d(cobro.issued_at)
    bottom_left, warning = None, None

    if cobro.status == Cobro.STATUS_VOID:
        kpi3 = ("Anulado el", _d(cobro.voided_at), f"Emitido el {issued}")
        total_label = "Total (anulado)"
        warning = f"Este cobro fue anulado el {_d(cobro.voided_at)} y no debe pagarse."
    elif cobro.status == Cobro.STATUS_PAID:
        kpi3 = ("Pagado el", _d(cobro.paid_at), f"Emitido el {issued}")
        total_label = "Total pagado"
        bottom_left = _paid_card(cobro.paid_at)
    else:
        kpi3 = (("Pagar antes del", _d(cobro.due_date), f"Emitido el {issued}") if cobro.due_date
                else ("Emitido el", issued, None))
        total_label = "Total a pagar"
        bottom_left = _payment_card(config, reference=cobro.number)

    return _billing_pdf(
        config=config, title="Cobro de soporte", subtitle=cobro.number, state=cobro.status,
        chip=cobro.get_status_display(), client_label="Cobrar a", client_lines=_client_lines(cobro.company),
        rows=rows, period=cobro.period_label, fourth_header="Cerrado", subtotal=cobro.subtotal, iva_rate=cobro.iva_rate,
        iva_amount=cobro.iva_amount, total=cobro.total, kpi_total_label=total_label, kpi3=kpi3,
        count_label=_plural(len(items), "ticket resuelto", "tickets resueltos"),
        bottom_left=bottom_left, warning=warning, doc_title=f"Cobro {cobro.number}",
    )


def render_cobro_draft_pdf(company, tickets, add_iva, period_label, config=None):
    """Vista previa del cobro antes de emitirlo: mismo diseño, con marca de agua."""
    from .models import AppSettings, Cobro
    from .services import cobro_amounts, due_date_for
    _register_fonts()
    config = config or AppSettings.load()
    today = timezone.localdate()
    rows = [{"subject": t.subject, "token": t.token, "requester": t.requester_name, "category": t.category,
             "fourth": _d(t.closed_at), "value": t.assigned_value} for t in tickets]
    subtotal = sum(t.assigned_value for t in tickets)
    iva_rate, iva_amount, total = cobro_amounts(subtotal, add_iva)
    due = due_date_for(today, config)
    kpi3 = (("Pagar antes del", _d(due), f"Emitido el {_d(today)}") if due
            else ("Emitido el", _d(today), None))
    number = Cobro.next_number(today.year)
    return _billing_pdf(
        config=config, title="Cobro de soporte", subtitle=number, state="draft", chip="Borrador",
        client_label="Cobrar a", client_lines=_client_lines(company) if company else ["—"],
        rows=rows, period=period_label, fourth_header="Cerrado", subtotal=subtotal, iva_rate=iva_rate, iva_amount=iva_amount,
        total=total, kpi_total_label="Total a pagar", kpi3=kpi3,
        count_label=_plural(len(rows), "ticket resuelto", "tickets resueltos"),
        bottom_left=_payment_card(config, reference=number), doc_title=f"Borrador {number}",
    )


def build_billing_pdf(company_name, rows, issued_at, period=None, config=None):
    """Detalle de los tickets de la bandeja filtrada (sin número de cobro).

    rows: dicts con token, subject, category, status y value (puede ser None)."""
    from .models import AppSettings
    _register_fonts()
    config = config or AppSettings.load()
    pdf_rows = [{"subject": r["subject"], "token": r["token"], "category": r["category"],
                 "fourth": r.get("status") or "—", "value": r["value"]} for r in rows]
    total = sum(r["value"] for r in rows if r["value"] is not None)
    missing = sum(1 for r in rows if r["value"] is None)
    count = _plural(len(rows), "ticket", "tickets") + (f" · {missing} sin valor" if missing else "")
    return _billing_pdf(
        config=config, title="Detalle de cobro", subtitle="Sin número de cobro", state=None, chip=None,
        client_label="Empresa", client_lines=[company_name], rows=pdf_rows,
        period=period or "Sin filtro de fechas", fourth_header="Estado",
        subtotal=total, iva_rate=0, iva_amount=0, total=total, kpi_total_label="Total",
        kpi3=("Generado el", _d(issued_at), None), count_label=count, doc_title="Detalle de cobro",
    )


# ─────────────────────────────────────────────────────────────
#  COMPROBANTE DEL TICKET
# ─────────────────────────────────────────────────────────────

def generate_ticket_pdf(ticket, config=None):
    """Comprobante de un ticket: datos, tiempos, descripción y conversación visible al cliente."""
    from .models import AppSettings, format_duration
    _register_fonts()
    config = config or AppSettings.load()

    lab = _style(7.5, "medium", MUTED, 10)
    val = _style(9.5, "semibold", INK, 12.5)
    body = _style(9.5, color=TEXT, leading=14.5)
    section = _style(10.5, "semibold", INK, 14)

    closed = bool(ticket.status_id and ticket.status.is_closed_state)
    story = [
        Paragraph(f"<b>{_t(ticket.subject)}</b>", _style(15, "bold", INK, 19)),
        Spacer(1, 2),
        Paragraph(_t(" · ".join(p for p in (f"Solicitado por {ticket.requester_name}", ticket.requester_email) if p)),
                  _style(9, color=MUTED, leading=12)),
        Spacer(1, 6 * mm),
    ]

    # Primera respuesta y SLA
    sla_hours = ticket.priority.sla_hours if ticket.priority_id else None
    if ticket.first_response_at:
        took = format_duration(ticket.first_response_at - ticket.created_at)
        on_time = not ticket.sla_due_at or ticket.first_response_at <= ticket.sla_due_at
        sub = None
        if sla_hours:
            sub = (f"<font color='#047857'>Dentro del SLA de {sla_hours} h</font>" if on_time
                   else f"<font color='#92400E'>Fuera del SLA de {sla_hours} h</font>")
        response = (_kpi("Primera respuesta", took, sub, val), EMERALD_SOFT if on_time else AMBER_SOFT, None)
    else:
        response = (_kpi("Primera respuesta", "Sin respuesta", _t(ticket.sla_info()["label"]), val), None, LINE)

    priority = ticket.priority.name if ticket.priority_id else "Sin prioridad"
    equipment = ticket.equipment
    if equipment:
        eq_value, eq_sub = _t(f"{equipment.brand} {equipment.model}"), _t(equipment.serial_number)
    else:
        eq_value, eq_sub = "No indicado", None
    if ticket.assigned_value is not None:
        if ticket.cobro_id:
            billed = f"Cobro {_t(ticket.cobro.number)}"
        else:
            billed = "Facturado" if ticket.is_billed else "Pendiente de cobro"
        value = (_kpi("Valor", _clp(ticket.assigned_value), billed, val), BRAND_SOFT, None)
    else:
        value = (_kpi("Valor", "Sin valor", None, val), None, LINE)
    story += [
        _kpi_row([
            response,
            (_kpi("Prioridad", _t(priority), f"Responder en {sla_hours} h" if sla_hours else None, val), None, LINE),
            (_kpi("Equipo", eq_value, eq_sub, val), None, LINE),
            value,
        ], gap=6, pad=8),
        Spacer(1, 5 * mm),
    ]

    category = CATEGORY.get(ticket.category, (ticket.get_category_display(), "#64748B"))[0]
    if ticket.csat_rating:
        color = "#047857" if ticket.csat_rating == "yes" else "#B91C1C"
        csat = f"<font color='{color}'>{_t(ticket.get_csat_rating_display())}</font>"
    else:
        csat = "Sin respuesta" if closed else "—"
    times = Table(
        [[Paragraph("Creado", lab), Paragraph("Cierre", lab), Paragraph("Categoría", lab),
          Paragraph("¿Quedó solucionado?", lab)],
         [Paragraph(_dt(ticket.created_at), val), Paragraph(_dt(ticket.closed_at), val),
          Paragraph(_t(category), val), Paragraph(csat, val)]],
        colWidths=[CONTENT_W / 4] * 4,
    )
    times.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 1)]))
    story += [times, Spacer(1, 7 * mm), Paragraph("Descripción", section), Spacer(1, 3)]
    story += [Paragraph(_t(block), body) for block in _chunks(ticket.description)]

    attachments = [a.original_name for a in ticket.attachments.all()]
    if attachments:
        story += [Spacer(1, 3 * mm),
                  Paragraph(f"<font color='#64748B'>Adjuntos:</font> {_t(', '.join(attachments))}",
                            _style(8.5, color=TEXT, leading=12))]

    comments = list(ticket.comments.filter(is_internal=False).order_by("created_at"))
    if comments:
        story += [Spacer(1, 6 * mm), Paragraph("Conversación", section), Spacer(1, 4)]
        msg = _style(9, color=TEXT, leading=13.5)
        for comment in comments:
            who = f"<b>{_t(comment.author_name)}</b>" + (" · Soporte" if comment.is_staff else "")
            rows = [[Paragraph(who, _style(8.5, color=INK, leading=11)),
                     Paragraph(_dt(comment.created_at), _style(7.5, color=MUTED, leading=11, right=True))]]
            rows += [[Paragraph(_t(block), msg), ""] for block in _chunks(comment.message)]
            bubble = Table(rows, colWidths=[CONTENT_W * 0.6, CONTENT_W * 0.2])
            bubble.setStyle(TableStyle(
                [("SPAN", (0, r), (1, r)) for r in range(1, len(rows))] + [
                    ("BACKGROUND", (0, 0), (-1, -1), BRAND_SOFT if comment.is_staff else SOFT2),
                    ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                    # los trozos de un mensaje largo se leen como un solo bloque
                    ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, 0), 5), ("BOTTOMPADDING", (0, 0), (-1, 0), 3),
                    ("BOTTOMPADDING", (0, len(rows) - 1), (-1, len(rows) - 1), 7),
                    ("ROUNDEDCORNERS", [6, 6, 6, 6]),
                ]))
            bubble.hAlign = "RIGHT" if comment.is_staff else "LEFT"
            story += [KeepTogether(bubble) if len(rows) <= 2 else bubble, Spacer(1, 4)]

    status = ticket.status.name if ticket.status_id else "Sin estado"
    page = _Page(config, "Comprobante de servicio", f"Ticket {ticket.token} · {ticket.company.name}",
                 chip=status, tone="done" if closed else "open")
    return _build(page, story, f"Ticket {ticket.token}", config.issuer_name)


# ─────────────────────────────────────────────────────────────
#  IMAGEN DEL TICKET (PNG)
# ─────────────────────────────────────────────────────────────

def generate_ticket_image(ticket):
    W, H = 800, 560
    SCALE = 2  
    w, h = W * SCALE, H * SCALE

    img = Image.new("RGB", (w, h), "#FFFFFF")
    d   = ImageDraw.Draw(img)

    def px(n):  return int(n * SCALE)
    def hex2rgb(hx):
        hx = hx.lstrip("#")
        return tuple(int(hx[i:i+2], 16) for i in (0, 2, 4))

    def rect(x, y, x2, y2, fill, radius=0):
        if radius:
            d.rounded_rectangle([px(x), px(y), px(x2), px(y2)],
                                 radius=px(radius), fill=hex2rgb(fill))
        else:
            d.rectangle([px(x), px(y), px(x2), px(y2)], fill=hex2rgb(fill))

    def rect_outline(x, y, x2, y2, fill, outline, radius=0):
        if radius:
            d.rounded_rectangle([px(x), px(y), px(x2), px(y2)],
                                 radius=px(radius), fill=hex2rgb(fill),
                                 outline=hex2rgb(outline), width=px(1))
        else:
            d.rectangle([px(x), px(y), px(x2), px(y2)],
                        fill=hex2rgb(fill), outline=hex2rgb(outline), width=px(1))

    def text(x, y, txt, size, color, bold=False):
        from PIL import ImageFont
        try:
            font_name = "arialbd.ttf" if bold else "arial.ttf"
            font = ImageFont.truetype(font_name, px(size))
        except Exception:
            font = ImageFont.load_default(size=px(size))
        d.text((px(x), px(y)), txt, fill=hex2rgb(color), font=font)

    def badge(x, y, txt, bg, w_badge=130, h_badge=22):
        rect(x, y, x + w_badge, y + h_badge, bg, radius=5)
        from PIL import ImageFont
        try:
            font = ImageFont.truetype("arialbd.ttf", px(9))
        except Exception:
            font = ImageFont.load_default(size=px(9))
        bbox = d.textbbox((0, 0), txt, font=font)
        tw = bbox[2] - bbox[0]
        tx = x + (w_badge - tw) / 2
        ty = y + (h_badge - px(9)) / 2 - 1
        d.text((px(tx), px(ty)), txt, fill=(255, 255, 255), font=font)

    rect(0, 0, W, 52, "#4F46E5")
    text(24, 16, "TICKET DE SOPORTE", 10, "#FFFFFF", bold=True)
    comp = ticket.company.name[:40]
    text(W - len(comp) * 7 - 24, 17, comp, 10, "#C7D2FE")

    text(24, 66, f"#{ticket.token}", 20, "#4F46E5", bold=True)
    subj = (ticket.subject[:65] + "…") if len(ticket.subject) > 65 else ticket.subject
    text(24, 96, subj, 11, "#334155")

    rect(24, 118, W - 24, 119, "#E2E8F0")

    cols = [
        ("EMPRESA",     ticket.company.name[:28]),
        ("SOLICITANTE", ticket.requester_name[:28]),
        ("EMAIL",       (ticket.requester_email[:30] + "…") if len(ticket.requester_email) > 30 else ticket.requester_email),
    ]
    for i, (lbl, val) in enumerate(cols):
        x = 24 + i * 254
        text(x, 128, lbl, 8, "#94A3B8", bold=True)
        text(x, 142, val, 10, "#0F172A", bold=True)

    cat_label = CATEGORY_LABELS.get(ticket.category, ticket.category)
    cat_hex   = {"software": "#6366F1", "hardware": "#D97706", "email": "#059669"}.get(ticket.category, "#6B7280")
    stat_name = ticket.status.name if ticket.status else "Sin estado"
    stat_hex  = ticket.status.color if ticket.status else "#6B7280"
    prio_name = ticket.priority.name if ticket.priority else "Sin prioridad"
    prio_hex  = ticket.priority.color if ticket.priority else "#6B7280"

    badge(24,  170, cat_label, cat_hex)
    badge(168, 170, stat_name, stat_hex)
    badge(312, 170, prio_name, prio_hex)

    rect(24, 202, W - 24, 203, "#E2E8F0")

    y_cur = 212
    if ticket.assigned_value is not None:
        value_str  = f"${int(ticket.assigned_value):,} CLP".replace(",", ".")
        billed_str = "Facturado" if ticket.is_billed else "Pendiente"
        bill_hex   = "#059669" if ticket.is_billed else "#D97706"
        rect_outline(24, y_cur, W - 24, y_cur + 58, "#ECFDF5", "#6EE7B7", radius=8)
        text(36, y_cur + 8,  "VALOR DEL SERVICIO", 8, "#059669", bold=True)
        text(36, y_cur + 22, value_str, 16, "#059669", bold=True)
        badge(W - 168, y_cur + 18, billed_str, bill_hex, w_badge=130)
        y_cur += 70

    created_str = ticket.created_at.strftime("%d/%m/%Y  %H:%M")
    closed_str  = ticket.closed_at.strftime("%d/%m/%Y  %H:%M") if ticket.closed_at else "—"
    text(24,  y_cur,      "CREADO",  8,  "#94A3B8", bold=True)
    text(24,  y_cur + 14, created_str, 10, "#334155")
    text(220, y_cur,      "CERRADO", 8,  "#94A3B8", bold=True)
    text(220, y_cur + 14, closed_str, 10, "#334155")
    y_cur += 42

    rect_outline(24, y_cur, W - 24, y_cur + 70, "#F8FAFC", "#E2E8F0", radius=6)
    text(36, y_cur + 8, "DESCRIPCION", 8, "#94A3B8", bold=True)
    desc = ticket.description.replace("\n", " ")
    lines = [desc[i:i+90] for i in range(0, min(len(desc), 180), 90)]
    for li, line in enumerate(lines[:2]):
        text(36, y_cur + 22 + li * 17, line, 9, "#475569")
    y_cur += 82

    rect(0, H - 34, W, H, "#F1F5F9")
    footer = f"Solvo  ·  Ticket {ticket.token}  ·  {ticket.company.name}"
    text(W // 2 - len(footer) * 3, H - 22, footer, 8, "#94A3B8")

    img = img.resize((W, H), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf
