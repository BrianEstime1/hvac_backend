"""
Maintenance contracts: agreements, their visit schedule, signed copies, and PDFs.

Registered on the main app with ``register_contracts(app, limiter)``.

Tables
  contracts            one row per maintenance agreement
  contract_visits      the planned visits for each agreement (every N months)
  contract_documents   signed copies the client sends back (PDF or photo)

A contract becomes "active" when the client signs it online, a signed copy is
uploaded, or its status is set to active by hand. Activation fills in the
visit schedule so upcoming visits show up without anyone having to guess.
"""

import base64
import calendar
import logging
import os
import re
import secrets
from datetime import date, datetime, timedelta
from io import BytesIO
from xml.sax.saxutils import escape

from flask import Blueprint, jsonify, request, send_file

from auth import require_auth
from database import (
    USE_POSTGRES, _add_column_if_missing, _convert_schema_sql, _execute_insert,
    get_db_connection, get_setting,
)

logger = logging.getLogger(__name__)

bp = Blueprint("contracts", __name__)

CONTRACT_STATUSES = ["draft", "sent", "active", "expired", "cancelled"]
VISIT_STATUSES = ["upcoming", "scheduled", "completed", "skipped"]
ALLOWED_VISITS_PER_YEAR = [1, 2, 3, 4, 6, 12]
ALLOWED_DOC_TYPES = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/heic": ".heic",
}

BRAND = {
    "name": "FERDAIR LLC",
    "services": "AIR CONDITIONING, HEATING & COOLING",
    "tagline": "RESIDENTIAL & COMMERCIAL SERVICES",
    "license": "LICENSED & INSURED — CAC1822074",
    "address": "451 Oleander Rd, Lantana, FL 33462",
    "contact": "Phone: 561-577-5327  |  Email: ferde.estime@yahoo.com",
}

PLACEHOLDERS = [
    "customer_name", "service_address", "systems_covered", "visits_per_year",
    "visit_interval_months", "price_per_visit", "annual_total", "term_months",
    "payment_terms", "renewal_clause",
]

DEFAULT_PAYMENT_TERMS = "within fifteen (15) days of the invoice date"

DEFAULT_TERMS = """1. Term
This Agreement begins on the Effective Date and runs for {term_months} months. {renewal_clause}

2. Scheduled Maintenance Visits
Ferdair will perform {visits_per_year} preventive maintenance visits per year, approximately every {visit_interval_months} months, scheduled in advance during the Client's business hours. Each visit includes:
- Inspect indoor and outdoor units for proper operation
- Check refrigerant operating pressures and temperatures
- Inspect and tighten electrical connections; test capacitors and contactor
- Inspect blower assembly, belts (if any) and motors
- Clean outdoor condenser coil as needed
- Flush and treat the condensate drain line; inspect drain pan and float/safety switch
- Check thermostat operation
- Replace the air filter at each visit if the Client provides filters, or Ferdair will supply standard filters at cost
- Written or verbal report of findings and any recommended repairs

3. Price and Payment
The maintenance price is **${price_per_visit} per visit**, for a total of **${annual_total} per year**. Ferdair will invoice the Client after each completed visit, and payment is due {payment_terms}.

4. Water Leaks Included
Service calls for water leaks caused by a clogged or backed-up condensate drain line, drain pan or float/safety switch are **included at no additional charge** (no trip fee and no labor charge) for the term of this Agreement. If a water leak is caused by a failed or damaged part (for example a condensate pump, cracked drain pan or frozen coil from a refrigerant problem), the replacement part and repair are billed separately under Section 5. Ferdair will tell the Client the cause before any billable work is done.

5. Repairs and Replacements Not Included
Except as stated in Section 4, this Agreement does not cover the cost of any repairs, parts, refrigerant, component or equipment replacement, or service calls outside the scheduled visits. Ferdair will give the Client a quote for any such work, and no billable repair will be performed without the Client's approval.

6. Access
The Client will provide safe access to the equipment, including indoor units, outdoor units and thermostats, at the scheduled times. If Ferdair cannot access the equipment at a confirmed visit, the visit will be rescheduled once at no charge.

7. Cancellation
Either party may cancel this Agreement at any time with thirty (30) days' written notice. The Client pays only for visits completed before cancellation.

8. Limitations
Preventive maintenance reduces but does not eliminate the chance of breakdowns. Ferdair is not responsible for failures caused by the age or pre-existing condition of the equipment, power surges, misuse, or work by others, and is not liable for indirect or consequential damages. Ferdair is licensed and insured and will provide a certificate of insurance on request.

9. Entire Agreement
This document is the entire agreement between the parties for the maintenance described above. Any change must be in writing and signed or accepted by email by both parties."""


# ==================== DATES ====================

def _today() -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:  # pragma: no cover - zoneinfo missing
        return date.today()


def _parse_date(value):
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def add_months(d: date, months: int) -> date:
    """Add calendar months, clamping the day (Jan 31 + 1 month = Feb 28/29)."""
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def visit_interval_months(visits_per_year: int) -> int:
    return 12 // visits_per_year if visits_per_year in ALLOWED_VISITS_PER_YEAR else 3


def build_visit_dates(start: date, visits_per_year: int, term_months: int):
    interval = visit_interval_months(visits_per_year)
    count = max(1, term_months // interval)
    return [add_months(start, i * interval) for i in range(count)]


def _iso(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _money(value) -> str:
    return f"{float(value or 0):,.2f}"


# ==================== SCHEMA ====================

def init_contract_tables():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(_convert_schema_sql('''
        CREATE TABLE IF NOT EXISTS contracts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            service_address TEXT,
            client_contact TEXT,
            systems_covered TEXT,
            visits_per_year INTEGER DEFAULT 4,
            price_per_visit REAL DEFAULT 0,
            payment_terms TEXT,
            start_date TEXT,
            term_months INTEGER DEFAULT 12,
            term_start TEXT,
            end_date TEXT,
            auto_renew INTEGER DEFAULT 1,
            terms TEXT,
            notes TEXT,
            status TEXT DEFAULT 'draft',
            owner_signer_name TEXT,
            owner_signer_title TEXT,
            owner_signed_date TEXT,
            include_owner_signature INTEGER DEFAULT 1,
            customer_signature TEXT,
            customer_signer_name TEXT,
            customer_signer_title TEXT,
            signature_date TEXT,
            customer_sign_ip TEXT,
            signing_token TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (customer_id) REFERENCES customers(id)
        )
    '''))
    cursor.execute(_convert_schema_sql('''
        CREATE TABLE IF NOT EXISTS contract_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            contract_id INTEGER NOT NULL,
            visit_number INTEGER,
            due_date TEXT NOT NULL,
            status TEXT DEFAULT 'upcoming',
            appointment_id INTEGER,
            completed_date TEXT,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (contract_id) REFERENCES contracts(id)
        )
    '''))
    cursor.execute(_convert_schema_sql('''
        CREATE TABLE IF NOT EXISTS contract_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            contract_id INTEGER NOT NULL,
            file_name TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            file_data TEXT NOT NULL,
            uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (contract_id) REFERENCES contracts(id)
        )
    '''))
    # Columns added after the first release go here so existing tables gain them.
    _add_column_if_missing(cursor, 'contracts', 'customer_sign_ip', 'TEXT')
    conn.commit()
    conn.close()


# ==================== DATA ACCESS ====================

_LIST_COLUMNS = '''
    c.id, c.customer_id, c.title, c.service_address, c.client_contact,
    c.systems_covered, c.visits_per_year, c.price_per_visit, c.payment_terms,
    c.start_date, c.term_months, c.term_start, c.end_date, c.auto_renew,
    c.notes, c.status, c.owner_signer_name, c.owner_signer_title,
    c.owner_signed_date, c.include_owner_signature, c.customer_signer_name,
    c.customer_signer_title, c.signature_date, c.created_at, c.updated_at,
    cu.name AS customer_name, cu.phone AS customer_phone,
    cu.address AS customer_address
'''


def _fetchall(cursor):
    return [dict(r) for r in cursor.fetchall()]


def _fetchone(cursor):
    row = cursor.fetchone()
    return dict(row) if row else None


def get_contract(contract_id, with_blobs=False):
    conn = get_db_connection()
    cursor = conn.cursor()
    extra = ", c.terms, c.customer_signature, c.signing_token, c.customer_sign_ip" if with_blobs else ", c.terms"
    cursor.execute(f'''
        SELECT {_LIST_COLUMNS}{extra},
               CASE WHEN c.customer_signature IS NULL OR c.customer_signature = '' THEN 0 ELSE 1 END AS signed_online
        FROM contracts c JOIN customers cu ON c.customer_id = cu.id
        WHERE c.id = ?
    ''', (contract_id,))
    row = _fetchone(cursor)
    conn.close()
    return row


def get_contract_by_token(token):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(f'''
        SELECT {_LIST_COLUMNS}, c.terms, c.customer_signature, c.signing_token
        FROM contracts c JOIN customers cu ON c.customer_id = cu.id
        WHERE c.signing_token = ?
    ''', (token,))
    row = _fetchone(cursor)
    conn.close()
    return row


def list_contracts():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(f'''
        SELECT {_LIST_COLUMNS},
               CASE WHEN c.customer_signature IS NULL OR c.customer_signature = '' THEN 0 ELSE 1 END AS signed_online,
               (SELECT COUNT(*) FROM contract_documents d WHERE d.contract_id = c.id) AS document_count
        FROM contracts c JOIN customers cu ON c.customer_id = cu.id
        ORDER BY c.created_at DESC, c.id DESC
    ''')
    rows = _fetchall(cursor)
    conn.close()
    return rows


def _update_fields(contract_id, fields: dict):
    if not fields:
        return
    conn = get_db_connection()
    cursor = conn.cursor()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    cursor.execute(
        f"UPDATE contracts SET {assignments}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (*fields.values(), contract_id),
    )
    conn.commit()
    conn.close()


def get_visits(contract_id=None, conn=None):
    own = conn is None
    conn = conn or get_db_connection()
    cursor = conn.cursor()
    where = "WHERE v.contract_id = ?" if contract_id is not None else ""
    params = (contract_id,) if contract_id is not None else ()
    cursor.execute(f'''
        SELECT v.id, v.contract_id, v.visit_number, v.due_date, v.status,
               v.appointment_id, v.completed_date, v.notes,
               a.id AS appt_id, a.status AS appointment_status,
               a.appointment_date, a.appointment_time, a.technician
        FROM contract_visits v
        LEFT JOIN appointments a ON v.appointment_id = a.id
        {where}
        ORDER BY v.due_date ASC, v.id ASC
    ''', params)
    rows = _fetchall(cursor)
    if own:
        conn.close()
    today = _today()
    for r in rows:
        r["effective_status"] = _effective_visit_status(r)
        due = _parse_date(r["due_date"])
        r["overdue"] = bool(due and due < today and r["effective_status"] == "upcoming")
    return rows


def _effective_visit_status(v):
    """Combine the visit's own status with its linked appointment, if any."""
    status = v.get("status") or "upcoming"
    if status in ("completed", "skipped"):
        return status
    if v.get("appointment_id"):
        if not v.get("appt_id"):
            return "upcoming"  # linked appointment was deleted
        appt_status = (v.get("appointment_status") or "").lower()
        if appt_status == "completed":
            return "completed"
        if appt_status == "cancelled":
            return "upcoming"
        return "scheduled"
    return status


def _visit_to_json(v, total=None):
    return {
        "id": v["id"],
        "contract_id": v["contract_id"],
        "visit_number": v["visit_number"],
        "visit_total": total,
        "due_date": _iso(v["due_date"]),
        "status": v["effective_status"],
        "overdue": v["overdue"],
        "appointment_id": v["appointment_id"] if v.get("appt_id") else None,
        "appointment_date": _iso(v.get("appointment_date")),
        "appointment_time": v.get("appointment_time"),
        "technician": v.get("technician"),
        "completed_date": _iso(v.get("completed_date")),
        "notes": v.get("notes"),
    }


def _renumber_visits(cursor, contract_id):
    cursor.execute(
        "SELECT id FROM contract_visits WHERE contract_id = ? ORDER BY due_date ASC, id ASC",
        (contract_id,),
    )
    for n, row in enumerate(cursor.fetchall(), start=1):
        visit_id = row["id"] if isinstance(row, dict) else row[0]
        cursor.execute("UPDATE contract_visits SET visit_number = ? WHERE id = ?", (n, visit_id))


def generate_visits(contract, only_future=False, term_start=None):
    """Create visits for the contract's current term.

    Skips any date within half an interval of a visit that already exists, so it
    is safe to call again (for example after editing the start date).
    """
    start = _parse_date(term_start or contract.get("term_start") or contract.get("start_date")) or _today()
    visits_per_year = int(contract.get("visits_per_year") or 4)
    term_months = int(contract.get("term_months") or 12)
    interval = visit_interval_months(visits_per_year)
    tolerance = timedelta(days=max(7, interval * 15))
    today = _today()

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT due_date FROM contract_visits WHERE contract_id = ?", (contract["id"],))
    existing = [_parse_date(r["due_date"] if isinstance(r, dict) else r[0]) for r in cursor.fetchall()]
    existing = [d for d in existing if d]

    created = 0
    for due in build_visit_dates(start, visits_per_year, term_months):
        if only_future and due < today:
            continue
        if any(abs(due - e) <= tolerance for e in existing):
            continue
        _execute_insert(cursor, '''
            INSERT INTO contract_visits (contract_id, due_date, status)
            VALUES (?, ?, 'upcoming')
        ''', (contract["id"], due.isoformat()))
        existing.append(due)
        created += 1
    _renumber_visits(cursor, contract["id"])
    conn.commit()
    conn.close()
    return created


def activate_contract(contract_id):
    """Mark a contract active, fill in its dates, and build its visit schedule."""
    contract = get_contract(contract_id)
    if not contract:
        return None
    start = _parse_date(contract.get("start_date")) or _today()
    term_start = _parse_date(contract.get("term_start")) or start
    term_months = int(contract.get("term_months") or 12)
    fields = {"status": "active", "start_date": start.isoformat(), "term_start": term_start.isoformat()}
    if not contract.get("end_date"):
        fields["end_date"] = add_months(term_start, term_months).isoformat()
    _update_fields(contract_id, fields)
    contract.update(fields)
    if not get_visits(contract_id):
        generate_visits(contract)
    return get_contract(contract_id)


# ==================== RENDERING ====================

def render_terms(contract) -> str:
    visits_per_year = int(contract.get("visits_per_year") or 4)
    price = float(contract.get("price_per_visit") or 0)
    term_months = int(contract.get("term_months") or 12)
    auto_renew = bool(int(contract.get("auto_renew") or 0))
    renewal = (
        "It renews automatically for additional terms of the same length at the then-current rate "
        "unless either party gives written notice (email is acceptable) at least thirty (30) days "
        "before the end of the current term."
        if auto_renew else
        "It does not renew automatically; the parties may agree in writing to a new term."
    )
    values = {
        "customer_name": contract.get("customer_name") or "",
        "service_address": contract.get("service_address") or contract.get("customer_address") or "",
        "systems_covered": contract.get("systems_covered") or "the air conditioning system(s) serving the premises",
        "visits_per_year": str(visits_per_year),
        "visit_interval_months": str(visit_interval_months(visits_per_year)),
        "price_per_visit": _money(price),
        "annual_total": _money(price * visits_per_year),
        "term_months": str(term_months),
        "payment_terms": contract.get("payment_terms") or DEFAULT_PAYMENT_TERMS,
        "renewal_clause": renewal,
    }
    text = contract.get("terms") or DEFAULT_TERMS
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def _intro(contract) -> str:
    systems = contract.get("systems_covered") or "the air conditioning system(s)"
    address = contract.get("service_address") or contract.get("customer_address") or "the Client's premises"
    return (
        f"This {contract.get('title') or 'Maintenance Agreement'} (“Agreement”) is made between "
        f"Ferdair LLC (“Ferdair”) and {contract.get('customer_name')} (“Client”) for "
        f"{systems} serving {address} (the “Equipment”)."
    )


def _fmt_date(value) -> str:
    d = _parse_date(value)
    return f"{d.month}/{d.day}/{d.year}" if d else ""


def _signature_image(data_url, max_width, max_height):
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import Image as RLImage
    if not data_url:
        return None
    raw = data_url.split(",", 1)[1] if data_url.startswith("data:") else data_url
    try:
        buf = BytesIO(base64.b64decode(raw))
        width, height = ImageReader(buf).getSize()
        buf.seek(0)
        scale = min(max_width / width, max_height / height)
        return RLImage(buf, width=width * scale, height=height * scale, hAlign="LEFT")
    except Exception as exc:  # bad image data should not break the PDF
        logger.warning("Could not render signature image: %s", exc)
        return None


def build_contract_pdf(contract) -> BytesIO:
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (KeepTogether, Paragraph, SimpleDocTemplate,
                                    Spacer, Table, TableStyle)

    navy, gray, rule, pale = HexColor("#1f2937"), HexColor("#4b5563"), HexColor("#9ca3af"), HexColor("#f3f4f6")
    ink = HexColor("#111827")
    H1 = ParagraphStyle("h1", fontName="Helvetica-Bold", fontSize=16, alignment=1, textColor=navy, leading=20)
    H2 = ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=10.5, alignment=1, textColor=navy, leading=14)
    SM = ParagraphStyle("sm", fontName="Helvetica", fontSize=9.5, alignment=1, textColor=gray, leading=13)
    TITLE = ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=14, alignment=1, textColor=navy, leading=18)
    SEC = ParagraphStyle("sec", fontName="Helvetica-Bold", fontSize=11, textColor=navy, leading=14, spaceBefore=10, spaceAfter=3)
    BODY = ParagraphStyle("b", fontName="Helvetica", fontSize=10, textColor=ink, leading=13.5, spaceAfter=3)
    BULLET = ParagraphStyle("bl", parent=BODY, leftIndent=14, bulletIndent=4, spaceAfter=1.5)
    LBL = ParagraphStyle("lbl", fontName="Helvetica-Bold", fontSize=9.5, textColor=navy, leading=12)
    VAL = ParagraphStyle("val", fontName="Helvetica", fontSize=9.5, textColor=ink, leading=12)
    CAP = ParagraphStyle("cap", fontName="Helvetica", fontSize=8.5, textColor=gray, leading=11)
    FILL = ParagraphStyle("fill", fontName="Helvetica", fontSize=10.5, textColor=ink, leading=14)

    def inline(text):
        safe = escape(text)
        return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", safe)

    number = f"C-{contract['id']}"
    customer = contract.get("customer_name") or ""

    def footer(c, doc):
        c.saveState()
        c.setFont("Helvetica", 8)
        c.setFillColor(gray)
        c.drawString(0.85 * inch, 0.55 * inch, f"Ferdair LLC  |  Agreement {number}  |  {customer}")
        c.drawRightString(letter[0] - 0.85 * inch, 0.55 * inch, f"Page {doc.page}   Initials: _____ / _____")
        c.restoreState()

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=letter, leftMargin=0.85 * inch, rightMargin=0.85 * inch,
        topMargin=0.6 * inch, bottomMargin=0.85 * inch,
        title=f"Ferdair LLC - {contract.get('title') or 'Maintenance Agreement'} - {customer}",
    )
    story = [
        Paragraph(BRAND["name"], H1), Paragraph(escape(BRAND["services"]), H2),
        Paragraph(escape(BRAND["tagline"]), H2), Spacer(1, 3),
        Paragraph(escape(BRAND["license"]), SM), Paragraph(escape(BRAND["address"]), SM),
        Paragraph(escape(BRAND["contact"]), SM),
    ]
    line = Table([[""]], colWidths=[doc.width], rowHeights=[6])
    line.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.8, rule)]))
    story += [line, Spacer(1, 8), Paragraph(escape((contract.get("title") or "Maintenance Agreement").upper()), TITLE),
              Paragraph(f"Agreement {number}", SM), Spacer(1, 8)]

    def cell(label, lines):
        return [Paragraph(label, LBL)] + [Paragraph(escape(x), VAL) for x in lines if x]

    client_lines = [customer, contract.get("service_address") or contract.get("customer_address") or "",
                    contract.get("customer_phone") or "", contract.get("client_contact") or ""]
    provider_lines = ["Ferdair LLC", "451 Oleander Rd, Lantana, FL 33462", "License CAC1822074"]
    parties = Table([[cell("SERVICE PROVIDER", provider_lines), cell("CLIENT", client_lines)]],
                    colWidths=[doc.width / 2 - 4, doc.width / 2 - 4], hAlign="LEFT")
    parties.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), pale), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LINEAFTER", (0, 0), (0, 0), 6, HexColor("#ffffff")),
    ]))
    story += [parties, Spacer(1, 6), Paragraph(inline(_intro(contract)), BODY)]

    for raw_line in render_terms(contract).splitlines():
        text = raw_line.strip()
        if not text:
            continue
        if re.match(r"^\d+\.\s", text):
            story.append(Paragraph(inline(text), SEC))
        elif text.startswith(("- ", "* ", "• ")):
            story.append(Paragraph(inline(text[2:].strip()), BULLET, bulletText="•"))
        else:
            story.append(Paragraph(inline(text), BODY))

    row_heights = [18, 40, 13, 20, 13, 20, 13, 20, 13]

    def sig_block(title, sig_flowable, name, title_text, signed_on):
        def f(value):
            return Paragraph(escape(value), FILL) if value else Spacer(1, 16)
        rows = [[Paragraph(title, LBL)], [sig_flowable or Spacer(1, 22)], [Paragraph("Signature", CAP)],
                [f(name)], [Paragraph("Printed name", CAP)], [f(title_text)], [Paragraph("Title", CAP)],
                [f(signed_on)], [Paragraph("Date", CAP)]]
        t = Table(rows, colWidths=[doc.width / 2 - 14], rowHeights=row_heights)
        t.setStyle(TableStyle([
            ("LINEABOVE", (0, 2), (0, 2), 0.8, navy), ("LINEABOVE", (0, 4), (0, 4), 0.8, navy),
            ("LINEABOVE", (0, 6), (0, 6), 0.8, navy), ("LINEABOVE", (0, 8), (0, 8), 0.8, navy),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 1),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1), ("VALIGN", (0, 1), (0, 1), "BOTTOM"),
        ]))
        return t

    owner_sig = None
    if int(contract.get("include_owner_signature") or 0):
        owner_sig = _signature_image(get_setting("owner_signature"), 1.6 * inch, 0.5 * inch)
    customer_sig = _signature_image(contract.get("customer_signature"), 1.6 * inch, 0.5 * inch)

    owner_block = sig_block(
        "FERDAIR LLC", owner_sig,
        contract.get("owner_signer_name") or "", contract.get("owner_signer_title") or "",
        _fmt_date(contract.get("owner_signed_date")) if owner_sig or contract.get("owner_signed_date") else "",
    )
    client_block = sig_block(
        escape(customer.upper()), customer_sig,
        contract.get("customer_signer_name") or "", contract.get("customer_signer_title") or "",
        _fmt_date(contract.get("signature_date")) if customer_sig else "",
    )
    sigs = Table([[owner_block, client_block]], colWidths=[doc.width / 2, doc.width / 2])
    sigs.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    effective = _fmt_date(contract.get("start_date"))
    effective_line = Paragraph(f"<b>Effective Date:</b> {effective or '______________________________'}", BODY)
    acceptance = [Spacer(1, 8), Paragraph("Acceptance", SEC),
                  Paragraph("By signing below, both parties agree to the terms of this Agreement.", BODY),
                  Spacer(1, 4), effective_line, Spacer(1, 10), sigs]
    if customer_sig:
        acceptance.append(Spacer(1, 6))
        acceptance.append(Paragraph(
            escape(f"Client signed electronically on {_fmt_date(contract.get('signature_date'))} via Ferdair's secure signing link."),
            CAP))
    story.append(KeepTogether(acceptance))

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    buffer.seek(0)
    return buffer


# ==================== SERIALIZATION ====================

def _contract_to_json(c, visits=None, documents=None):
    visits_per_year = int(c.get("visits_per_year") or 4)
    price = float(c.get("price_per_visit") or 0)
    data = {
        "id": c["id"],
        "contract_number": f"C-{c['id']}",
        "customer_id": c["customer_id"],
        "customer_name": c.get("customer_name"),
        "customer_phone": c.get("customer_phone"),
        "customer_address": c.get("customer_address"),
        "title": c.get("title"),
        "service_address": c.get("service_address"),
        "client_contact": c.get("client_contact"),
        "systems_covered": c.get("systems_covered"),
        "visits_per_year": visits_per_year,
        "visit_interval_months": visit_interval_months(visits_per_year),
        "price_per_visit": price,
        "annual_total": round(price * visits_per_year, 2),
        "payment_terms": c.get("payment_terms"),
        "start_date": _iso(c.get("start_date")),
        "term_months": int(c.get("term_months") or 12),
        "term_start": _iso(c.get("term_start")),
        "end_date": _iso(c.get("end_date")),
        "auto_renew": bool(int(c.get("auto_renew") or 0)),
        "notes": c.get("notes"),
        "status": c.get("status") or "draft",
        "owner_signer_name": c.get("owner_signer_name"),
        "owner_signer_title": c.get("owner_signer_title"),
        "owner_signed_date": _iso(c.get("owner_signed_date")),
        "include_owner_signature": bool(int(c.get("include_owner_signature") or 0)),
        "customer_signer_name": c.get("customer_signer_name"),
        "customer_signer_title": c.get("customer_signer_title"),
        "signature_date": _iso(c.get("signature_date")),
        "signed_online": bool(int(c.get("signed_online") or 0)),
        "document_count": int(c.get("document_count") or 0),
        "created_at": _iso(c.get("created_at")),
        "updated_at": _iso(c.get("updated_at")),
    }
    if "terms" in c:
        data["terms"] = c.get("terms") or DEFAULT_TERMS
    if visits is not None:
        total = len(visits)
        data["visits"] = [_visit_to_json(v, total) for v in visits]
        done = [v for v in visits if v["effective_status"] == "completed"]
        open_visits = [v for v in visits if v["effective_status"] in ("upcoming", "scheduled")]
        data["visits_completed"] = len(done)
        data["visits_total"] = total
        data["next_visit_date"] = _iso(open_visits[0]["due_date"]) if open_visits else None
        data["next_visit_status"] = open_visits[0]["effective_status"] if open_visits else None
        data["has_overdue_visit"] = any(v["overdue"] for v in visits)
    if documents is not None:
        data["documents"] = documents
        data["document_count"] = len(documents)
    return data


def _list_documents(contract_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT id, contract_id, file_name, mime_type, uploaded_at
        FROM contract_documents WHERE contract_id = ? ORDER BY uploaded_at DESC, id DESC
    ''', (contract_id,))
    docs = [{**d, "uploaded_at": _iso(d["uploaded_at"])} for d in _fetchall(cursor)]
    conn.close()
    return docs


# ==================== VALIDATION ====================

def _clean_payload(data, existing=None):
    """Validate a create/update body. Returns (fields, error)."""
    existing = existing or {}
    fields = {}

    def text(key, max_len=2000):
        if key in data:
            value = data.get(key)
            value = "" if value is None else str(value).strip()
            fields[key] = value[:max_len] or None

    for key in ("title", "service_address", "client_contact", "systems_covered", "payment_terms",
                "notes", "owner_signer_name", "owner_signer_title"):
        text(key)
    if "terms" in data:
        terms = (data.get("terms") or "").strip()
        fields["terms"] = terms[:50000] or None

    if "title" in fields and not fields["title"]:
        return None, "Title cannot be empty"

    if "customer_id" in data:
        try:
            fields["customer_id"] = int(data["customer_id"])
        except (TypeError, ValueError):
            return None, "customer_id must be a number"

    if "visits_per_year" in data:
        try:
            vpy = int(data["visits_per_year"])
        except (TypeError, ValueError):
            return None, "visits_per_year must be a number"
        if vpy not in ALLOWED_VISITS_PER_YEAR:
            return None, f"visits_per_year must be one of {ALLOWED_VISITS_PER_YEAR}"
        fields["visits_per_year"] = vpy

    if "price_per_visit" in data:
        try:
            price = float(data["price_per_visit"])
        except (TypeError, ValueError):
            return None, "price_per_visit must be a number"
        if price < 0:
            return None, "price_per_visit cannot be negative"
        fields["price_per_visit"] = round(price, 2)

    if "term_months" in data:
        try:
            term = int(data["term_months"])
        except (TypeError, ValueError):
            return None, "term_months must be a number"
        if not 1 <= term <= 60:
            return None, "term_months must be between 1 and 60"
        fields["term_months"] = term

    for key in ("start_date", "owner_signed_date"):
        if key in data:
            raw = data.get(key)
            if raw in (None, ""):
                fields[key] = None
            else:
                parsed = _parse_date(raw)
                if not parsed:
                    return None, f"{key} must be YYYY-MM-DD"
                fields[key] = parsed.isoformat()

    for key in ("auto_renew", "include_owner_signature"):
        if key in data:
            fields[key] = 1 if data.get(key) in (True, 1, "1", "true", "True") else 0

    if "status" in data:
        status = (data.get("status") or "").lower()
        if status not in CONTRACT_STATUSES:
            return None, f"status must be one of {CONTRACT_STATUSES}"
        fields["status"] = status

    return fields, None


def _customer_exists(customer_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM customers WHERE id = ?", (customer_id,))
    found = cursor.fetchone() is not None
    conn.close()
    return found


# ==================== ROUTES: CONTRACTS ====================

@bp.route("/api/contracts/template", methods=["GET"])
@require_auth
def api_contract_template():
    return jsonify({
        "terms": DEFAULT_TERMS,
        "payment_terms": DEFAULT_PAYMENT_TERMS,
        "placeholders": PLACEHOLDERS,
    })


@bp.route("/api/contracts", methods=["GET"])
@require_auth
def api_list_contracts():
    try:
        contracts = list_contracts()
        visits = get_visits()
        by_contract = {}
        for v in visits:
            by_contract.setdefault(v["contract_id"], []).append(v)
        result = []
        for c in contracts:
            item = _contract_to_json(c, visits=by_contract.get(c["id"], []))
            item.pop("visits", None)
            result.append(item)
        return jsonify(result)
    except Exception as e:
        logger.exception("Failed to list contracts")
        return jsonify({"error": f"Failed to retrieve contracts: {e}"}), 500


@bp.route("/api/contracts/<int:contract_id>", methods=["GET"])
@require_auth
def api_get_contract(contract_id):
    contract = get_contract(contract_id)
    if not contract:
        return jsonify({"error": "Contract not found"}), 404
    return jsonify(_contract_to_json(contract, visits=get_visits(contract_id),
                                     documents=_list_documents(contract_id)))


@bp.route("/api/contracts", methods=["POST"])
@require_auth
def api_create_contract():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Invalid JSON"}), 400
    fields, error = _clean_payload(data)
    if error:
        return jsonify({"error": error}), 400
    if not fields.get("customer_id"):
        return jsonify({"error": "customer_id is required"}), 400
    if not _customer_exists(fields["customer_id"]):
        return jsonify({"error": "Customer not found"}), 404
    fields.setdefault("title", "HVAC Preventive Maintenance Agreement")
    fields.setdefault("terms", DEFAULT_TERMS)
    fields.setdefault("payment_terms", DEFAULT_PAYMENT_TERMS)
    status = fields.pop("status", "draft")
    if fields.get("start_date"):
        start = _parse_date(fields["start_date"])
        fields["term_start"] = start.isoformat()
        fields["end_date"] = add_months(start, int(fields.get("term_months") or 12)).isoformat()

    conn = get_db_connection()
    cursor = conn.cursor()
    columns = list(fields.keys()) + ["status"]
    contract_id = _execute_insert(
        cursor,
        f"INSERT INTO contracts ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        (*fields.values(), "draft"),
    )
    conn.commit()
    conn.close()

    if status == "active":
        activate_contract(contract_id)
    elif status != "draft":
        _update_fields(contract_id, {"status": status})
    contract = get_contract(contract_id)
    return jsonify({"message": "Contract created", "id": contract_id,
                    "contract": _contract_to_json(contract, visits=get_visits(contract_id))}), 201


@bp.route("/api/contracts/<int:contract_id>", methods=["PUT"])
@require_auth
def api_update_contract(contract_id):
    contract = get_contract(contract_id)
    if not contract:
        return jsonify({"error": "Contract not found"}), 404
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Invalid JSON"}), 400
    fields, error = _clean_payload(data, contract)
    if error:
        return jsonify({"error": error}), 400
    if "customer_id" in fields and not _customer_exists(fields["customer_id"]):
        return jsonify({"error": "Customer not found"}), 404

    new_status = fields.pop("status", None)
    start_changed = "start_date" in fields and fields["start_date"] != _iso(contract.get("start_date"))
    term_changed = "term_months" in fields and fields["term_months"] != int(contract.get("term_months") or 12)
    if start_changed or term_changed:
        start = _parse_date(fields.get("start_date", contract.get("start_date")))
        if start:
            fields["term_start"] = start.isoformat()
            fields["end_date"] = add_months(start, int(fields.get("term_months") or contract.get("term_months") or 12)).isoformat()
        else:
            fields["term_start"] = None
            fields["end_date"] = None
    _update_fields(contract_id, fields)

    if new_status and new_status != contract.get("status"):
        if new_status == "active":
            activate_contract(contract_id)
        else:
            _update_fields(contract_id, {"status": new_status})

    updated = get_contract(contract_id)
    return jsonify({"message": "Contract updated", "id": contract_id,
                    "contract": _contract_to_json(updated, visits=get_visits(contract_id))})


@bp.route("/api/contracts/<int:contract_id>", methods=["DELETE"])
@require_auth
def api_delete_contract(contract_id):
    if not get_contract(contract_id):
        return jsonify({"error": "Contract not found"}), 404
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM contract_documents WHERE contract_id = ?", (contract_id,))
    cursor.execute("DELETE FROM contract_visits WHERE contract_id = ?", (contract_id,))
    cursor.execute("DELETE FROM contracts WHERE id = ?", (contract_id,))
    conn.commit()
    conn.close()
    return jsonify({"message": "Contract deleted", "id": contract_id})


@bp.route("/api/contracts/<int:contract_id>/pdf", methods=["GET"])
@require_auth
def api_contract_pdf(contract_id):
    contract = get_contract(contract_id, with_blobs=True)
    if not contract:
        return jsonify({"error": "Contract not found"}), 404
    try:
        pdf = build_contract_pdf(contract)
    except Exception as e:
        logger.exception("Failed to build contract PDF")
        return jsonify({"error": f"Failed to build PDF: {e}"}), 500
    name = re.sub(r"[^A-Za-z0-9]+", "_", contract.get("customer_name") or "client").strip("_")
    return send_file(pdf, mimetype="application/pdf", as_attachment=True,
                     download_name=f"Ferdair_Agreement_C-{contract_id}_{name}.pdf")


@bp.route("/api/contracts/<int:contract_id>/customer-signature", methods=["POST"])
@require_auth
def api_contract_in_person_signature(contract_id):
    """Save a signature captured in person on the tech's device."""
    contract = get_contract(contract_id)
    if not contract:
        return jsonify({"error": "Contract not found"}), 404
    data = request.get_json(silent=True) or {}
    return _save_customer_signature(contract, data)


@bp.route("/api/contracts/<int:contract_id>/signing-token", methods=["POST"])
@require_auth
def api_contract_signing_token(contract_id):
    contract = get_contract(contract_id, with_blobs=True)
    if not contract:
        return jsonify({"error": "Contract not found"}), 404
    token = contract.get("signing_token")
    if not token:
        token = secrets.token_urlsafe(32)
        _update_fields(contract_id, {"signing_token": token})
    if contract.get("status") == "draft":
        _update_fields(contract_id, {"status": "sent"})
    frontend_url = os.environ.get("FRONTEND_URL", "https://hvac-frontend-eight.vercel.app")
    return jsonify({"token": token, "url": f"{frontend_url}/sign-contract/{token}"})


@bp.route("/api/contracts/<int:contract_id>/visits/generate", methods=["POST"])
@require_auth
def api_generate_visits(contract_id):
    """Rebuild the open part of the schedule (keeps completed and booked visits)."""
    contract = get_contract(contract_id)
    if not contract:
        return jsonify({"error": "Contract not found"}), 404
    if not (contract.get("start_date") or contract.get("term_start")):
        return jsonify({"error": "Set a start date first"}), 400
    today = _today().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        DELETE FROM contract_visits
        WHERE contract_id = ? AND status = 'upcoming' AND appointment_id IS NULL AND due_date >= ?
    ''', (contract_id, today))
    conn.commit()
    conn.close()
    created = generate_visits(contract, only_future=True)
    return jsonify({"message": f"Schedule updated ({created} visit(s) added)",
                    "visits": [_visit_to_json(v) for v in get_visits(contract_id)]})


# ==================== ROUTES: VISITS ====================

def _get_visit(contract_id, visit_id):
    for v in get_visits(contract_id):
        if v["id"] == visit_id:
            return v
    return None


@bp.route("/api/contracts/<int:contract_id>/visits/<int:visit_id>", methods=["PUT"])
@require_auth
def api_update_visit(contract_id, visit_id):
    visit = _get_visit(contract_id, visit_id)
    if not visit:
        return jsonify({"error": "Visit not found"}), 404
    data = request.get_json(silent=True) or {}
    fields = {}
    if "status" in data:
        status = (data.get("status") or "").lower()
        if status not in VISIT_STATUSES:
            return jsonify({"error": f"status must be one of {VISIT_STATUSES}"}), 400
        fields["status"] = status
        if status == "completed":
            fields["completed_date"] = _parse_date(data.get("completed_date")) or _today()
            fields["completed_date"] = fields["completed_date"].isoformat()
        elif status == "upcoming":
            fields["completed_date"] = None
            fields["appointment_id"] = None
    if "due_date" in data:
        due = _parse_date(data.get("due_date"))
        if not due:
            return jsonify({"error": "due_date must be YYYY-MM-DD"}), 400
        fields["due_date"] = due.isoformat()
    if "notes" in data:
        fields["notes"] = (data.get("notes") or "").strip()[:2000] or None
    if not fields:
        return jsonify({"error": "Nothing to update"}), 400

    conn = get_db_connection()
    cursor = conn.cursor()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    cursor.execute(f"UPDATE contract_visits SET {assignments} WHERE id = ?", (*fields.values(), visit_id))
    # Keep the linked appointment in step when a visit is marked done.
    if fields.get("status") == "completed" and visit.get("appt_id"):
        cursor.execute("UPDATE appointments SET status = 'completed' WHERE id = ?", (visit["appt_id"],))
    if "due_date" in fields:
        _renumber_visits(cursor, contract_id)
    conn.commit()
    conn.close()
    return jsonify({"message": "Visit updated", "visit": _visit_to_json(_get_visit(contract_id, visit_id))})


@bp.route("/api/contracts/<int:contract_id>/visits/<int:visit_id>/schedule", methods=["POST"])
@require_auth
def api_schedule_visit(contract_id, visit_id):
    """Book a visit as a regular appointment so it shows on the calendar."""
    contract = get_contract(contract_id)
    visit = _get_visit(contract_id, visit_id)
    if not contract or not visit:
        return jsonify({"error": "Visit not found"}), 404
    data = request.get_json(silent=True) or {}
    appt_date = _parse_date(data.get("appointment_date") or visit["due_date"])
    appt_time = (data.get("appointment_time") or "").strip()
    if not appt_date:
        return jsonify({"error": "appointment_date must be YYYY-MM-DD"}), 400
    if ":" not in appt_time:
        return jsonify({"error": "appointment_time is required (e.g. 9:00 AM)"}), 400
    technician = (data.get("technician") or "").strip()
    total = len(get_visits(contract_id))
    service_type = f"Maintenance visit {visit['visit_number']} of {total} (C-{contract_id})"
    notes = (data.get("notes") or "").strip() or f"{contract.get('title')} - {contract.get('service_address') or ''}".strip(" -")

    conn = get_db_connection()
    cursor = conn.cursor()
    if visit.get("appt_id"):
        cursor.execute('''
            UPDATE appointments SET appointment_date = ?, appointment_time = ?, technician = ?,
                   status = 'scheduled'
            WHERE id = ?
        ''', (appt_date.isoformat(), appt_time, technician, visit["appt_id"]))
        appointment_id = visit["appt_id"]
    else:
        appointment_id = _execute_insert(cursor, '''
            INSERT INTO appointments (customer_id, appointment_date, appointment_time,
                                      technician, service_type, notes, status)
            VALUES (?, ?, ?, ?, ?, ?, 'scheduled')
        ''', (contract["customer_id"], appt_date.isoformat(), appt_time, technician, service_type, notes))
    cursor.execute("UPDATE contract_visits SET appointment_id = ?, status = 'scheduled' WHERE id = ?",
                   (appointment_id, visit_id))
    conn.commit()
    conn.close()
    return jsonify({"message": "Visit scheduled", "appointment_id": appointment_id,
                    "visit": _visit_to_json(_get_visit(contract_id, visit_id))})


@bp.route("/api/contract-visits/upcoming", methods=["GET"])
@require_auth
def api_upcoming_visits():
    """Open visits for active contracts due within the next N days, plus anything overdue."""
    try:
        days = max(1, min(int(request.args.get("days", 30)), 365))
    except ValueError:
        days = 30
    horizon = _today() + timedelta(days=days)
    contracts = {c["id"]: c for c in list_contracts() if c.get("status") == "active"}
    visits = get_visits()
    totals = {}
    for v in visits:
        totals[v["contract_id"]] = totals.get(v["contract_id"], 0) + 1
    result = []
    for v in visits:
        contract = contracts.get(v["contract_id"])
        if not contract or v["effective_status"] not in ("upcoming", "scheduled"):
            continue
        due = _parse_date(v["due_date"])
        if not due or due > horizon:
            continue
        item = _visit_to_json(v, totals[v["contract_id"]])
        item.update({
            "contract_number": f"C-{contract['id']}",
            "customer_id": contract["customer_id"],
            "customer_name": contract.get("customer_name"),
            "service_address": contract.get("service_address") or contract.get("customer_address"),
        })
        result.append(item)
    return jsonify(result)


# ==================== ROUTES: SIGNED COPIES ====================

@bp.route("/api/contracts/<int:contract_id>/documents", methods=["POST"])
@require_auth
def api_upload_document(contract_id):
    contract = get_contract(contract_id)
    if not contract:
        return jsonify({"error": "Contract not found"}), 404
    data = request.get_json(silent=True) or {}
    file_data = (data.get("file_data") or "").strip()
    match = re.match(r"^data:([\w/+.-]+);base64,(.+)$", file_data, re.S)
    if not match:
        return jsonify({"error": "file_data must be a base64 data URL"}), 400
    mime_type = match.group(1).lower()
    if mime_type not in ALLOWED_DOC_TYPES:
        return jsonify({"error": "Upload a PDF or a photo (PNG, JPG, WEBP, HEIC)"}), 400
    try:
        base64.b64decode(match.group(2), validate=False)
    except Exception:
        return jsonify({"error": "File data is not valid base64"}), 400
    file_name = re.sub(r"[^\w.\- ]+", "_", (data.get("file_name") or "").strip())[:120]
    if not file_name:
        file_name = f"Signed_C-{contract_id}{ALLOWED_DOC_TYPES[mime_type]}"

    conn = get_db_connection()
    cursor = conn.cursor()
    doc_id = _execute_insert(cursor, '''
        INSERT INTO contract_documents (contract_id, file_name, mime_type, file_data)
        VALUES (?, ?, ?, ?)
    ''', (contract_id, file_name, mime_type, file_data))
    conn.commit()
    conn.close()

    activated = False
    if data.get("mark_active", True) and contract.get("status") in ("draft", "sent"):
        activate_contract(contract_id)
        activated = True
    return jsonify({"message": "Signed copy saved", "id": doc_id, "activated": activated}), 201


@bp.route("/api/contracts/<int:contract_id>/documents/<int:doc_id>", methods=["GET"])
@require_auth
def api_get_document(contract_id, doc_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT id, file_name, mime_type, file_data, uploaded_at
        FROM contract_documents WHERE id = ? AND contract_id = ?
    ''', (doc_id, contract_id))
    doc = _fetchone(cursor)
    conn.close()
    if not doc:
        return jsonify({"error": "Document not found"}), 404
    doc["uploaded_at"] = _iso(doc["uploaded_at"])
    return jsonify(doc)


@bp.route("/api/contracts/<int:contract_id>/documents/<int:doc_id>", methods=["DELETE"])
@require_auth
def api_delete_document(contract_id, doc_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM contract_documents WHERE id = ? AND contract_id = ?", (doc_id, contract_id))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    if not deleted:
        return jsonify({"error": "Document not found"}), 404
    return jsonify({"message": "Document deleted", "id": doc_id})


# ==================== ROUTES: PUBLIC SIGNING ====================

def _save_customer_signature(contract, data, ip=None):
    signature = (data.get("signature") or "").strip()
    signer_name = (data.get("signer_name") or "").strip()[:120]
    signer_title = (data.get("signer_title") or "").strip()[:120]
    if not signature.startswith("data:image/"):
        return jsonify({"error": "signature is required"}), 400
    if not signer_name:
        return jsonify({"error": "Please type your full name"}), 400
    signed_at = datetime.utcnow().isoformat()
    _update_fields(contract["id"], {
        "customer_signature": signature,
        "customer_signer_name": signer_name,
        "customer_signer_title": signer_title or None,
        "signature_date": _today().isoformat(),
        "customer_sign_ip": (ip or "")[:100] or None,
    })
    activate_contract(contract["id"])
    return jsonify({"message": "Signature saved", "signed_at": signed_at})


def register_public_routes(limiter):
    @bp.route("/api/sign-contract/<token>", methods=["GET"])
    def api_get_contract_for_signing(token):
        contract = get_contract_by_token(token)
        if not contract or contract.get("status") == "cancelled":
            return jsonify({"error": "Invalid or expired signing link"}), 404
        visits_per_year = int(contract.get("visits_per_year") or 4)
        price = float(contract.get("price_per_visit") or 0)
        return jsonify({
            "contract_number": f"C-{contract['id']}",
            "title": contract.get("title"),
            "customer_name": contract.get("customer_name"),
            "service_address": contract.get("service_address") or contract.get("customer_address"),
            "visits_per_year": visits_per_year,
            "price_per_visit": price,
            "annual_total": round(price * visits_per_year, 2),
            "term_months": int(contract.get("term_months") or 12),
            "start_date": _iso(contract.get("start_date")),
            "intro": _intro(contract),
            "terms": render_terms(contract),
            "already_signed": bool(contract.get("customer_signature")),
            "signature_date": _iso(contract.get("signature_date")),
            "signer_name": contract.get("customer_signer_name"),
        })

    @bp.route("/api/sign-contract/<token>/pdf", methods=["GET"])
    @limiter.limit("30 per minute")
    def api_public_contract_pdf(token):
        found = get_contract_by_token(token)
        if not found or found.get("status") == "cancelled":
            return jsonify({"error": "Invalid or expired signing link"}), 404
        contract = get_contract(found["id"], with_blobs=True)
        pdf = build_contract_pdf(contract)
        return send_file(pdf, mimetype="application/pdf", as_attachment=False,
                         download_name=f"Ferdair_Agreement_C-{contract['id']}.pdf")

    @bp.route("/api/sign-contract/<token>/signature", methods=["POST"])
    @limiter.limit("10 per minute")
    def api_public_contract_signature(token):
        contract = get_contract_by_token(token)
        if not contract or contract.get("status") == "cancelled":
            return jsonify({"error": "Invalid or expired signing link"}), 404
        if contract.get("customer_signature"):
            return jsonify({"error": "This agreement has already been signed"}), 409
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        return _save_customer_signature(contract, request.get_json(silent=True) or {}, ip=ip)


# ==================== BACKGROUND JOB ====================

def contracts_daily_job(send_push=None):
    """Roll contracts into their next term, expire finished ones, and remind about due visits."""
    try:
        today = _today()
        for c in list_contracts():
            if c.get("status") != "active":
                continue
            end = _parse_date(c.get("end_date"))
            if not end or today < end:
                continue
            if int(c.get("auto_renew") or 0):
                term_months = int(c.get("term_months") or 12)
                while end <= today:
                    term_start, end = end, add_months(end, term_months)
                    c["term_start"] = term_start.isoformat()
                    generate_visits(c, term_start=term_start.isoformat())
                _update_fields(c["id"], {"term_start": c["term_start"], "end_date": end.isoformat()})
                logger.info("Contract C-%s renewed through %s", c["id"], end)
            else:
                _update_fields(c["id"], {"status": "expired"})
                logger.info("Contract C-%s expired", c["id"])

        if not send_push:
            return
        active = {c["id"]: c for c in list_contracts() if c.get("status") == "active"}
        horizon = today + timedelta(days=7)
        unbooked = [
            v for v in get_visits()
            if v["contract_id"] in active and v["effective_status"] == "upcoming"
            and (_parse_date(v["due_date"]) or horizon) <= horizon
        ]
        if unbooked:
            overdue = sum(1 for v in unbooked if v["overdue"])
            names = ", ".join(sorted({active[v["contract_id"]].get("customer_name") or "" for v in unbooked}))[:120]
            title = f"\U0001f527 {len(unbooked)} maintenance visit{'s' if len(unbooked) != 1 else ''} to book"
            if overdue:
                title += f" ({overdue} overdue)"
            send_push(title=title, body=names, url="/contracts")
    except Exception as e:
        logger.warning("Contracts daily job failed: %s", e)


# ==================== REGISTRATION ====================

def register_contracts(app, limiter):
    init_contract_tables()
    register_public_routes(limiter)
    app.register_blueprint(bp)
