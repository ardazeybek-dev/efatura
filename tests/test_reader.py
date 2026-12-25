from __future__ import annotations

import io
import zipfile
from decimal import Decimal

import pytest
from conftest import GIB, make_invoice

import efatura_tr
from efatura_tr import InvoiceError, UnsafeXMLError


def test_read_text_bytes_and_file_object():
    xml = make_invoice()
    from_text = efatura_tr.read(xml)
    from_bytes = efatura_tr.read(xml.encode("utf-8"))
    from_file = efatura_tr.read(io.BytesIO(xml.encode("utf-8")))
    assert from_text == from_bytes == from_file
    assert from_text.number == "ABC2024000000001"


def test_read_path_string_and_pathlib():
    path = GIB / "TEVKIFAT.xml"
    assert efatura_tr.read(str(path)).number == efatura_tr.read(path).number


def test_zip_archive(tmp_path):
    archive = tmp_path / "faturalar.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a/ABC2024000000001.xml", make_invoice())
        z.writestr("ABC2024000000002.xml", make_invoice(number="ABC2024000000002"))
        z.writestr("readme.txt", "not an invoice")
    invoices = efatura_tr.read_all(archive)
    assert sorted(i.number for i in invoices) == ["ABC2024000000001", "ABC2024000000002"]
    assert any(i.source.endswith("faturalar.zip!a/ABC2024000000001.xml") for i in invoices)


def test_zip_inside_zip_and_zip_bytes(tmp_path):
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("f.xml", make_invoice())
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as z:
        z.writestr("inner.zip", inner.getvalue())
    (inv,) = efatura_tr.read_all(outer.getvalue())
    assert inv.source == "<bytes>!inner.zip!f.xml"


def test_folder_is_searched_recursively(tmp_path):
    (tmp_path / "2024" / "03").mkdir(parents=True)
    (tmp_path / "2024" / "03" / "a.xml").write_text(make_invoice(), encoding="utf-8")
    (tmp_path / "b.XML").write_text(make_invoice(number="ABC2024000000002"), encoding="utf-8")
    (tmp_path / "notes.txt").write_text("ignore me", encoding="utf-8")
    assert len(efatura_tr.read_all(tmp_path)) == 2


def test_list_of_sources():
    invoices = efatura_tr.read_all([GIB / "TEVKIFAT.xml", make_invoice()])
    assert [i.type for i in invoices] == ["TEVKIFAT", "SATIS"]


def test_iter_invoices_is_lazy():
    it = efatura_tr.iter_invoices([make_invoice(), "<not xml"])
    assert next(it).number == "ABC2024000000001"
    with pytest.raises(InvoiceError):
        next(it)


BILLION_LAUGHS = """<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
 <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
]>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2">&lol3;</Invoice>"""

XXE = """<?xml version="1.0"?>
<!-- a comment first -->
<!DOCTYPE Invoice [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2">&xxe;</Invoice>"""


@pytest.mark.parametrize("payload", [BILLION_LAUGHS, XXE])
def test_doctype_is_refused(payload):
    with pytest.raises(UnsafeXMLError):
        efatura_tr.read(payload)
    with pytest.raises(UnsafeXMLError):
        efatura_tr.read(payload.encode("utf-16"))
    with pytest.raises(UnsafeXMLError):  # no byte order mark, the parser still recognises it
        efatura_tr.read_all(payload.replace("?>", " encoding='UTF-16'?>", 1).encode("utf-16-le"))


def test_utf16_and_bom_and_turkish_codepage():
    xml = make_invoice()
    utf16 = xml.replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16")
    assert efatura_tr.read(utf16).supplier.name == "Deneme Satıcı A.Ş."
    assert efatura_tr.read(b"\xef\xbb\xbf" + xml.encode("utf-8")).number
    latin5 = xml.replace('encoding="UTF-8"', 'encoding="ISO-8859-9"').encode("iso-8859-9")
    assert efatura_tr.read(latin5).customer.address.subdivision == "Çankaya"


def test_not_xml_and_no_invoice():
    with pytest.raises(InvoiceError, match="not valid XML"):
        efatura_tr.read(b"<Invoice>")
    with pytest.raises(InvoiceError, match="no UBL Invoice"):
        efatura_tr.read("<root/>")


def test_read_refuses_several_invoices():
    with pytest.raises(InvoiceError, match="found 2 invoices"):
        efatura_tr.read([make_invoice(), make_invoice()])


def test_bad_zip(tmp_path):
    bad = tmp_path / "x.zip"
    bad.write_bytes(b"PK\x03\x04 broken")
    with pytest.raises(InvoiceError, match="not a valid ZIP"):
        efatura_tr.read_all(bad)


def test_missing_totals_and_bad_numbers():
    xml = make_invoice()
    start = xml.index("<cac:LegalMonetaryTotal>")
    end = xml.index("</cac:LegalMonetaryTotal>") + len("</cac:LegalMonetaryTotal>")
    with pytest.raises(InvoiceError, match="LegalMonetaryTotal is missing"):
        efatura_tr.read(xml[:start] + xml[end:])
    broken = xml.replace(">2</cbc:InvoicedQuantity>", ">iki</cbc:InvoicedQuantity>")
    with pytest.raises(InvoiceError, match="ABC2024000000001: .*'iki' is not a number"):
        efatura_tr.read(broken)


@pytest.mark.parametrize(
    ("written", "value"),
    [
        ("1,234.56", "1234.56"),
        ("1,234", "1234"),
        ("12,50", "12.50"),
        (" 7 ", "7"),
        ("0,500", "0.500"),
        ("1.234,56", "1234.56"),
        ("1.234.567,89", "1234567.89"),
        ("-1,234", "-1234"),
        ("0.500", "0.500"),
    ],
)
def test_number_formats(written, value):
    xml = make_invoice().replace(">1000</cbc:PriceAmount>", f">{written}</cbc:PriceAmount>")
    assert efatura_tr.read(xml).lines[0].unit_price == Decimal(value)


@pytest.mark.parametrize("written", ["1E+30", "9" * 30, "1,23.45", "NaN"])
def test_amounts_nobody_writes_are_refused(written):
    xml = make_invoice().replace(">1000</cbc:PriceAmount>", f">{written}</cbc:PriceAmount>")
    with pytest.raises(InvoiceError, match="is not a number"):
        efatura_tr.read(xml)


@pytest.mark.parametrize(
    "data",
    [
        "<a/>".encode("utf-16") + b"\0",
        b'<?xml version="1.0" encoding="xyz"?><a/>',
        b'<?xml version="1.0" encoding="gb2312"?><a/>',
    ],
)
def test_unreadable_encodings_raise_invoice_error(data):
    with pytest.raises(InvoiceError, match="not valid XML"):
        efatura_tr.read(data)


def test_text_file_object_ignores_the_declared_encoding():
    xml = make_invoice().replace('encoding="UTF-8"', 'encoding="ISO-8859-9"')
    assert efatura_tr.read(io.StringIO(xml)).supplier.name == "Deneme Satıcı A.Ş."


def _encrypted(path):
    """Sets the "encrypted" flag, which is all a reader without the password can see."""
    raw = bytearray(path.read_bytes())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = raw.find(signature)
        while at >= 0:
            raw[at + offset] |= 1
            at = raw.find(signature, at + 4)
    path.write_bytes(raw)


def test_password_protected_zip(tmp_path):
    archive = tmp_path / "sifreli.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("fatura.xml", make_invoice())
    _encrypted(archive)
    with pytest.raises(InvoiceError, match="password"):
        efatura_tr.read_all(archive)


def test_damaged_zip_member(tmp_path):
    archive = tmp_path / "x.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("fatura.xml", make_invoice())
    archive.write_bytes(archive.read_bytes().replace(b"ABC2024", b"ABD2024"))
    with pytest.raises(InvoiceError, match="fatura.xml"):
        efatura_tr.read_all(archive)


def test_on_error_keeps_the_rest(tmp_path):
    archive = tmp_path / "ay.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("1.xml", make_invoice(number="ABC2024000000001"))
        z.writestr("2.xml", "<broken")
        z.writestr("3.xml", make_invoice(number="ABC2024000000003"))
    errors = []
    found = list(efatura_tr.iter_invoices(archive, on_error=errors.append))
    assert [i.number for i in found] == ["ABC2024000000001", "ABC2024000000003"]
    assert len(errors) == 1 and "2.xml" in str(errors[0])
