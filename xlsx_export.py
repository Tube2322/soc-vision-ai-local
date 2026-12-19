"""Pure-stdlib native .xlsx & UTF-8 BOM .csv exporter for SOC Vision AI Local Edition.
Zero third-party dependencies (uses Python zipfile + xml.sax.saxutils).
"""
import csv
import io
import zipfile
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape as xml_escape

_BKK_TZ = timezone(timedelta(hours=7))

COLUMNS = [
    ("วันที่", 13),
    ("เวลา", 11),
    ("ทะเบียนรถ", 16),
    ("จังหวัด", 14),
    ("ความแม่นยำ (%)", 14),
    ("กล้องเก็บป้าย", 14),
    ("กล้องจุดจอด", 14),
    ("โซน", 16),
    ("เจ้าหน้าที่", 22),
    ("แผนก", 16),
    ("สถานะ", 14),
    ("หมายเหตุ", 32),
]


def _format_thai_date(iso_str):
    parts = str(iso_str or "").split("-")
    if len(parts) != 3:
        return str(iso_str or "—")
    try:
        return f"{int(parts[2])}/{int(parts[1])}/{int(parts[0]) + 543}"
    except ValueError:
        return str(iso_str or "—")


def _format_time(ts_ms):
    try:
        dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=_BKK_TZ)
        return dt.strftime("%H:%M:%S")
    except Exception:
        return "00:00:00"


def _status_thai(status):
    if status == "verified":
        return "ยืนยันแล้ว"
    if status == "alert":
        return "แจ้งตรวจสอบ"
    return "รอตรวจ"


def event_to_row(ev):
    e = ev if isinstance(ev, dict) else {}
    staff_txt = e.get("staffName") or ("เจ้าหน้าที่" if e.get("isStaff") else "รถภายนอก/รอตรวจ")
    return [
        _format_thai_date(e.get("date")),
        _format_time(e.get("capturedAt")),
        str(e.get("plate") or "—"),
        str(e.get("province") or ""),
        int(e.get("plateConf") or 0),
        str(e.get("entryCam") or ""),
        str(e.get("parkCam") or ""),
        str(e.get("zone") or ""),
        str(staff_txt),
        str(e.get("staffDept") or ""),
        _status_thai(e.get("status")),
        str(e.get("note") or ""),
    ]


def build_csv_bytes(events):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c[0] for c in COLUMNS])
    for ev in (events or []):
        w.writerow(event_to_row(ev))
    return buf.getvalue().encode("utf-8-sig")


def _col_letter(idx):
    out = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def build_xlsx_bytes(events):
    """Build a valid OOXML .xlsx workbook with bold header row and column widths."""
    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
        for i, (_, w) in enumerate(COLUMNS, start=1)
    )
    rows_xml = []
    # Header row (style s="1" = bold)
    hdr_cells = []
    for ci, (title, _) in enumerate(COLUMNS):
        ref = f"{_col_letter(ci)}1"
        hdr_cells.append(f'<c r="{ref}" t="inlineStr" s="1"><is><t>{xml_escape(title)}</t></is></c>')
    rows_xml.append(f'<row r="1">{"".join(hdr_cells)}</row>')

    for ri, ev in enumerate(events or [], start=2):
        vals = event_to_row(ev)
        cells = []
        for ci, val in enumerate(vals):
            ref = f"{_col_letter(ci)}{ri}"
            if isinstance(val, (int, float)):
                cells.append(f'<c r="{ref}" t="n"><v>{val}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{xml_escape(str(val))}</t></is></c>')
        rows_xml.append(f'<row r="{ri}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<cols>{cols_xml}</cols>"
        f"<sheetData>{''.join(rows_xml)}</sheetData>"
        "</worksheet>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font>'
        '</fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
        '</cellXfs>'
        '</styleSheet>'
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="CCTV_AI_Report" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )

    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )

    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return bio.getvalue()
