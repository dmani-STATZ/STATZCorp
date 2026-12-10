"""Office attachments (xlsx / docx / csv) as text for the email scan and triage."""
import io
import zipfile
from datetime import datetime

from django.test import SimpleTestCase

from quote.services import attachment_text


def make_xlsx(rows, hidden_rows=None):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    if hidden_rows:
        hidden = wb.create_sheet('Secret')
        hidden.sheet_state = 'hidden'
        for row in hidden_rows:
            hidden.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_docx(paragraph, table_rows):
    import docx

    document = docx.Document()
    document.add_paragraph(paragraph)
    table = document.add_table(rows=0, cols=len(table_rows[0]))
    for values in table_rows:
        cells = table.add_row().cells
        for cell, value in zip(cells, values):
            cell.text = value
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


ADEPT_ROWS = [
    [None, None, None, None, 'CAGE 1V0G6'],
    ['SOLICITATION', 'NSN', 'P/N', 'QTY', 'PRICE', 'DELIVERY', 'Due'],
    ['SPE4A627T157F', '5306-01-414-4934', 'MS14157-06026 ', '2500', '16.84', '400 days ', '\t11-30-2026'],
    ['SPE7M227T0927', '5310-00-519-6630', 'MS17829-12C', 9229, 4.4, '30 Days', datetime(2026, 11, 27)],
]


class OfficeTextTests(SimpleTestCase):
    def test_xlsx_rows_become_pipe_lines(self):
        kind, text = attachment_text.office_text(make_xlsx(ADEPT_ROWS, [['hidden 99.99']]), 'q.xlsx')
        self.assertEqual(kind, 'xlsx')
        lines = text.splitlines()
        self.assertEqual(lines[0], '[sheet: Sheet]')
        self.assertEqual(lines[1], ' |  |  |  | CAGE 1V0G6')
        self.assertIn('SOLICITATION | NSN | P/N | QTY | PRICE | DELIVERY | Due', lines)
        self.assertIn('SPE4A627T157F | 5306-01-414-4934 | MS14157-06026 | 2500 | 16.84 | 400 days | 11-30-2026', lines)
        self.assertIn('SPE7M227T0927 | 5310-00-519-6630 | MS17829-12C | 9229 | 4.4 | 30 Days | 2026-11-27', lines)
        self.assertNotIn('99.99', text)

    def test_type_comes_from_bytes_not_name(self):
        self.assertEqual(attachment_text.office_text(make_xlsx(ADEPT_ROWS), 'quote.pdf')[0], 'xlsx')
        self.assertEqual(attachment_text.office_text(make_docx('x', [['a']]), 'q.xlsx')[0], 'docx')

    def test_docx_paragraphs_and_tables(self):
        kind, text = attachment_text.office_text(
            make_docx('Quote valid 30 days', [['NSN', 'Price'], ['5306-01-414-4934', '$16.84']]), 'q.docx')
        self.assertEqual(kind, 'docx')
        self.assertEqual(text.splitlines(), ['Quote valid 30 days', 'NSN | Price', '5306-01-414-4934 | $16.84'])

    def test_csv_by_name_only_when_text(self):
        kind, text = attachment_text.office_text(b'NSN,Price\r\n5306-01-414-4934,16.84\r\n', 'q.csv')
        self.assertEqual((kind, text), ('csv', 'NSN | Price\n5306-01-414-4934 | 16.84'))
        self.assertIsNone(attachment_text.office_text(b'NSN,Price', 'q.bin')[0])
        self.assertIsNone(attachment_text.office_text(b'\x00\x01\x02binary', 'q.csv')[0])

    def test_skip_reasons(self):
        self.assertEqual(attachment_text.office_text(attachment_text.OLD_XLS_HEADER + b'0' * 64, 'q.xls'),
                         (None, attachment_text.OLD_OFFICE_REASON))
        self.assertEqual(attachment_text.office_text(b'PK\x03\x04' + b'0' * 64, 'q.docx'),
                         (None, attachment_text.UNSUPPORTED_REASON))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('xl/workbook.xml', 'not xml at all')
        self.assertEqual(attachment_text.office_text(buf.getvalue(), 'q.xlsx'),
                         (None, attachment_text.UNREADABLE_REASON))

    def test_zip_bomb_guard_and_caps(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('xl/workbook.xml', b'0' * (attachment_text.MAX_UNZIPPED_BYTES + 1))
        self.assertEqual(attachment_text.office_text(buf.getvalue(), 'q.xlsx'),
                         (None, attachment_text.UNREADABLE_REASON))
        rows = [[f'row{i}', 'x' * 10] for i in range(attachment_text.MAX_ROWS + 50)]
        _, text = attachment_text.office_text(make_xlsx(rows), 'q.xlsx')
        self.assertIn('[more rows not shown]', text)
        self.assertNotIn(f'row{attachment_text.MAX_ROWS + 1} ', text)
        self.assertLessEqual(len(text), attachment_text.MAX_TEXT_CHARS)
