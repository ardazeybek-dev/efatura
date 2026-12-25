from __future__ import annotations

import base64
import csv
import io
import json
import os
import subprocess
import zipfile

from conftest import GIB, make_invoice

from efatura_tr import iter_invoices
from efatura_tr.cli import main


def run(capsys, *args) -> tuple[int, str, str]:
    code = main([str(a) for a in args])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_summary(capsys):
    code, out, _ = run(capsys, GIB / "TEVKIFAT.xml")
    assert code == 0
    assert out.startswith("SRM2012000086985 · 2012-08-04 · TICARIFATURA/TEVKIFAT · TRY")
    assert "Tevkifat 606 %90  -3,240.00" in out
    assert "Payable           20,360.00 TRY" in out


def test_summary_of_clean_invoice(capsys, tmp_path):
    path = tmp_path / "f.xml"
    path.write_text(make_invoice(), encoding="utf-8")
    code, out, _ = run(capsys, path)
    assert code == 0
    assert "Dizüstü bilgisayar" in out
    assert "2 Adet" in out
    assert out.rstrip().endswith("No problems found.")


def test_json(capsys):
    code, out, _ = run(capsys, GIB / "TEVKIFAT.xml", GIB / "OTV.xml", "--json")
    data = json.loads(out)
    assert code == 0
    assert [d["number"] for d in data] == ["SRM2012000086985", "SRM2012000045142"]
    assert data[0]["totals"]["payable"] == "20360"
    assert data[0]["issues"][0]["code"] == "supplier.vkn"


def test_csv_has_vat_columns_per_rate(capsys):
    code, out, _ = run(capsys, GIB / "TicariFaturaOrnegi.xml", GIB / "HASTANE.xml", "--csv")
    rows = list(csv.DictReader(io.StringIO(out)))
    assert code == 0
    assert rows[0]["number"] == "GIB2009000000011"
    assert rows[0]["vat_base_18"] == "25216.50"
    assert rows[0]["vat_18"] == "4538.97"
    assert rows[0]["vat_8"] == ""
    assert rows[1]["vat_8"] == "11.28"
    assert rows[1]["billing_reference"] == "55099162"


def test_excel_csv(capsys, tmp_path):
    target = tmp_path / "out.csv"
    code, _, _ = run(capsys, GIB / "TEVKIFAT.xml", "--excel", "-o", target)
    raw = target.read_bytes()
    assert code == 0
    assert raw.startswith(b"\xef\xbb\xbf")
    header, row = raw.decode("utf-8-sig").splitlines()
    assert header.startswith("source;number;")
    assert ";20360;" in row and ";3240;" in row


def test_excel_uses_decimal_comma(capsys):
    _, out, _ = run(capsys, GIB / "TicariFaturaOrnegi.xml", "--lines", "--excel")
    rows = list(csv.DictReader(io.StringIO(out.lstrip("﻿")), delimiter=";"))
    assert rows[0]["unit_price"] == "825,5"
    assert rows[0]["discount"] == "495,3"


def test_lines_csv(capsys):
    code, out, _ = run(capsys, GIB / "TEVKIFAT.xml", "--lines")
    (row,) = list(csv.DictReader(io.StringIO(out)))
    assert code == 0
    assert row["item"] == "İş gücü hizmeti"
    assert row["amount"] == "20000"


def test_check_exit_codes(capsys, tmp_path):
    good = tmp_path / "good.xml"
    good.write_text(make_invoice(), encoding="utf-8")
    code, out, _ = run(capsys, good, "--check")
    assert (code, out) == (0, "ABC2024000000001: ok\n")
    bad = tmp_path / "bad.xml"
    bad.write_text(make_invoice(number="BAD"), encoding="utf-8")
    code, out, _ = run(capsys, good, bad, "--check")
    assert code == 1
    assert "BAD: error: invoice number 'BAD'" in out


def test_unreadable_file_is_reported_and_others_still_run(capsys, tmp_path):
    (tmp_path / "broken.xml").write_text("<Invoice", encoding="utf-8")
    (tmp_path / "ok.xml").write_text(make_invoice(), encoding="utf-8")
    code, out, err = run(capsys, tmp_path, "--check")
    assert code == 2
    assert "broken.xml: " in err and "not valid XML" in err
    assert "ABC2024000000001: ok" in out


def test_attachments(capsys, tmp_path):
    code, _, err = run(capsys, GIB / "1_TEMEL_FATURA.xml", "--attachments", tmp_path, "--check")
    saved = tmp_path / "TST2013000000766.xslt"
    assert code == 0
    assert saved.read_bytes().startswith(b"<?xml")
    assert "saved" in err


def test_one_broken_file_in_a_zip_does_not_hide_the_rest(capsys, tmp_path):
    with zipfile.ZipFile(tmp_path / "ay.zip", "w") as z:
        z.writestr("1.xml", "<broken")
        z.writestr("2.xml", make_invoice())
    code, out, err = run(capsys, tmp_path, "--check")
    assert code == 2
    assert "1.xml" in err
    assert "ABC2024000000001: ok" in out


def test_a_file_without_an_invoice_is_mentioned(capsys, tmp_path):
    (tmp_path / "yanit.xml").write_text("<ApplicationResponse/>", encoding="utf-8")
    code, out, err = run(capsys, tmp_path, "--check")
    assert (code, out) == (0, "")
    assert "yanit.xml: no invoice in this file" in err


def test_attachments_of_two_sellers_with_the_same_number(capsys, tmp_path):
    def invoice(content: str) -> str:
        data = base64.b64encode(content.encode()).decode()
        extra = (
            "<cac:AdditionalDocumentReference><cbc:ID>1</cbc:ID><cac:Attachment>"
            '<cbc:EmbeddedDocumentBinaryObject filename="a.xslt">'
            f"{data}</cbc:EmbeddedDocumentBinaryObject></cac:Attachment>"
            "</cac:AdditionalDocumentReference>"
        )
        return make_invoice(number="GIB2024000000001", extra=extra)

    (tmp_path / "a.xml").write_text(invoice("first"), encoding="utf-8")
    (tmp_path / "b.xml").write_text(invoice("second"), encoding="utf-8")
    folder = tmp_path / "out"
    for _ in range(2):  # a second run finds its own files and adds nothing
        run(capsys, tmp_path / "a.xml", tmp_path / "b.xml", "--attachments", folder)
        assert sorted(p.read_text() for p in folder.iterdir()) == ["first", "second"]


def test_excel_keeps_codes_as_text(capsys, tmp_path):
    names = [("=1+1", "0012"), ("Vida 3-5", "12-05"), ("Kalem", "A-7")]
    lines = [{"qty": "1", "price": "10", "name": n, "unit": "C62"} for n, _ in names]
    xml = make_invoice(lines=lines, customer_id="0123456789")
    for n, (_, code) in enumerate(names, 1):
        xml = xml.replace(f">SKU-{n}<", f">{code}<")
    source = tmp_path / "a.xml"
    source.write_text(xml, encoding="utf-8")
    _, out, _ = run(capsys, source, "--lines", "--excel")
    rows = list(csv.DictReader(io.StringIO(out.lstrip("\ufeff")), delimiter=";"))
    assert rows[0]["customer_tax_id"] == '="0123456789"'
    assert [r["item"] for r in rows] == ['="=1+1"', "Vida 3-5", "Kalem"]
    assert [r["seller_item_id"] for r in rows] == ['="0012"', '="12-05"', "A-7"]
    _, plain, _ = run(capsys, source, "--lines")
    assert next(csv.DictReader(io.StringIO(plain)))["customer_tax_id"] == "0123456789"


def test_a_folder_without_invoices_says_so(tmp_path, capsys):
    (tmp_path / "notes.txt").write_text("x")
    code, out, err = run(capsys, tmp_path, "--check")
    assert (code, out) == (0, "")
    assert "no .xml or .zip file" in err


def test_a_link_to_a_folder_does_not_repeat_invoices(capsys, tmp_path):
    (tmp_path / "f.xml").write_bytes((GIB / "TEVKIFAT.xml").read_bytes())
    loop = tmp_path / "loop"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(loop), str(tmp_path)], check=True)
    else:
        loop.symlink_to(tmp_path, target_is_directory=True)
    capsys.readouterr()
    try:
        _, out, _ = run(capsys, tmp_path)
        assert out.count("SRM2012000086985") == 1
        assert len(list(iter_invoices(tmp_path))) == 1
    finally:
        loop.rmdir() if os.name == "nt" else loop.unlink()
