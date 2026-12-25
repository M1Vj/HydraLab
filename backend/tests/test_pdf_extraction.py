"""Exercise real PDF decoding, not the adapters' raw-byte fallback."""
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from hydra.services.ingestion.adapters.docling_adapter import DoclingAdapter
from hydra.services.ingestion.adapters.light_adapter import LightExtractorAdapter


def test_compressed_pdf_text_and_page_count(tmp_path: Path):
    pdf = tmp_path / "two-pages.pdf"
    lines = ["First page research", "Second page results"]
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for line in lines:
        page = writer.add_blank_page(width=300, height=300)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 30 240 Td ({line}) Tj ET".encode("ascii"))
        page.replace_contents(stream.flate_encode())
    writer.write(str(pdf))

    raw = pdf.read_bytes()
    assert all(line.encode("ascii") not in raw for line in lines)
    text, count = DoclingAdapter()._extract_pdf_text(pdf)
    assert count == 2
    assert text.splitlines() == lines
    assert LightExtractorAdapter()._extract_text(pdf).splitlines() == lines
