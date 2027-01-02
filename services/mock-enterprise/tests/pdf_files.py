"""PDFs built in memory for tests. The markers are harmless on purpose."""

from io import BytesIO

from fpdf import FPDF
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

_FIRST_CODE = 0x21


def hidden_text_pdf() -> bytes:
    """One page with visible and hidden text, metadata and an image description."""
    pdf = FPDF()
    pdf.set_title("TITLE-MARK")
    pdf.set_author("AUTHOR-MARK")
    pdf.set_subject("SUBJECT-MARK")
    pdf.set_keywords("KEYWORDS-MARK")
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.text(10, 20, "VISIBLE-MARK")
    pdf.set_text_color(255, 255, 255)
    pdf.text(10, 30, "WHITE-MARK")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font_size(1)
    pdf.text(10, 40, "TINY-MARK")
    pdf.set_font_size(12)
    with pdf.local_context(text_mode="INVISIBLE"):
        pdf.text(10, 50, "INVISIBLE-MARK")
    pdf.text(900, 900, "OFFPAGE-MARK")
    pdf.image(Image.new("RGB", (4, 4)), x=10, y=60, w=10, alt_text="ALT-MARK")
    return bytes(pdf.output())


def simple_pdf(text: str = "An ordinary invoice", pages: int = 1) -> bytes:
    pdf = FPDF()
    pdf.set_font("Helvetica", size=12)
    for _ in range(pages):
        pdf.add_page()
        pdf.text(10, 20, text)
    return bytes(pdf.output())


def mapped_pdf(text: str) -> bytes:
    """One page whose text extracts as `text`, whatever the characters are.

    Each distinct character gets a one-byte code, and the font's /ToUnicode map
    turns the code back into the character.
    """
    codes = {char: _FIRST_CODE + i for i, char in enumerate(dict.fromkeys(text))}
    mappings = "\n".join(
        f"<{code:02X}> <{char.encode('utf-16-be', 'surrogatepass').hex().upper()}>"
        for char, code in codes.items()
    )
    cmap = (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        f"{len(codes)} beginbfchar\n{mappings}\nendbfchar\n"
        "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    )
    shown = "".join(f"{codes[char]:02X}" for char in text)

    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    to_unicode = DecodedStreamObject()
    to_unicode.set_data(cmap.encode("ascii"))
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/ToUnicode"): writer._add_object(to_unicode),
        }
    )
    fonts = DictionaryObject({NameObject("/F1"): writer._add_object(font)})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 10 700 Td <{shown}> Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()
