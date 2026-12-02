from io import BytesIO
from django.test import SimpleTestCase
from pypdf import PdfWriter
from pypdf.actions import JavaScript
from .documents import procesar_documento
from .images import ImagenRechazada


class DocumentInspectionTests(SimpleTestCase):
    def pdf(self, script=False):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        if script:
            writer.add_open_action(JavaScript('app.alert("QA")'))
        stream = BytesIO()
        writer.write(stream)
        return stream.getvalue()

    def test_passive_pdf_is_rewritten_without_claiming_antimalware(self):
        result = procesar_documento(self.pdf())
        self.assertEqual(result.content_type, 'application/pdf')
        self.assertTrue(result.data.startswith(b'%PDF-'))

    def test_pdf_javascript_and_unreadable_content_are_rejected(self):
        for payload in (self.pdf(script=True), b'%PDF-1.7\ninvalid'):
            with self.assertRaises(ImagenRechazada):
                procesar_documento(payload)
