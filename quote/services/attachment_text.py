"""
Office attachments as plain text, so the email scan and triage can read quotes that suppliers send as
a spreadsheet (.xlsx), a Word file (.docx) or a CSV.

  office_text(data, name) -> (kind, text) | (None, reason)

``kind`` is one of 'xlsx', 'docx', 'csv'. The type is decided from the bytes (a zip holding
``xl/workbook.xml`` / ``word/document.xml``); only CSV / TXT go by the file name, and only when the
bytes decode as text. Supplier files are untrusted: zip members are size-checked before opening, and
the output is capped. Formulas are never evaluated (cached values only), macros never run.
"""
import csv
import io
import re
import zipfile
from datetime import date, datetime, time

MAX_TEXT_CHARS = 20_000
MAX_ROWS = 400
MAX_COLS = 40
MAX_UNZIPPED_BYTES = 60 * 1024 * 1024
OLD_XLS_HEADER = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'
CELL_SEP = ' | '

OLD_OFFICE_REASON = 'old Excel / Word format (.xls / .doc): save as .xlsx / .docx'
UNREADABLE_REASON = 'could not be read'
UNSUPPORTED_REASON = 'not a PDF, image, spreadsheet, Word file or CSV'


def _zip_kind(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if sum(i.file_size for i in infos) > MAX_UNZIPPED_BYTES:
                return 'too_big'
            names = {i.filename for i in infos}
    except (zipfile.BadZipFile, OSError, ValueError):
        return None
    if 'xl/workbook.xml' in names:
        return 'xlsx'
    if 'word/document.xml' in names:
        return 'docx'
    return None


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, datetime):
        value = value.date() if value.time() == time(0) else value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r'\s+', ' ', str(value)).strip()


def _rows_to_text(rows):
    """Non-empty rows, cells joined by ' | ', trailing blanks dropped."""
    lines = []
    for row in rows:
        cells = [_cell(v) for v in list(row)[:MAX_COLS]]
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            lines.append(CELL_SEP.join(cells))
        if len(lines) >= MAX_ROWS:
            lines.append('[more rows not shown]')
            break
    return lines


def _xlsx_text(data):
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        parts = []
        for ws in wb.worksheets:
            if ws.sheet_state != 'visible':
                continue
            lines = _rows_to_text(ws.iter_rows(values_only=True))
            if lines:
                parts.append(f'[sheet: {_cell(ws.title)}]\n' + '\n'.join(lines))
        return '\n\n'.join(parts)
    finally:
        wb.close()


def _docx_text(data):
    import docx

    document = docx.Document(io.BytesIO(data))
    lines = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        lines.extend(_rows_to_text([c.text for c in row.cells] for row in table.rows))
    return '\n'.join(lines)


def _csv_text(data):
    for encoding in ('utf-8-sig', 'cp1252'):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        return None
    if '\x00' in text:
        return None
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=',\t;|')
    except csv.Error:
        dialect = csv.excel
    return '\n'.join(_rows_to_text(csv.reader(io.StringIO(text), dialect)))


def office_text(data, name=''):
    """(kind, text) for a readable xlsx / docx / csv, else (None, reason for the skipped list)."""
    data = bytes(data)
    if data.startswith(OLD_XLS_HEADER):
        return None, OLD_OFFICE_REASON
    kind = _zip_kind(data) if data.startswith(b'PK') else None
    ext = (name or '').rsplit('.', 1)[-1].lower() if '.' in (name or '') else ''
    if kind is None and not data.startswith(b'PK') and ext in ('csv', 'txt', 'tsv'):
        kind = 'csv'
    if kind is None:
        return None, UNSUPPORTED_REASON
    if kind == 'too_big':
        return None, UNREADABLE_REASON
    try:
        text = {'xlsx': _xlsx_text, 'docx': _docx_text, 'csv': _csv_text}[kind](data)
    except Exception:  # corrupt / hostile supplier file
        return None, UNREADABLE_REASON
    text = (text or '').strip()
    if not text:
        return None, 'no text in it'
    return kind, text[:MAX_TEXT_CHARS]
