"""Read invoices from files, folders, ZIP archives, bytes or XML text.

The XML is parsed with the standard library. Because invoices arrive from
outside, anything that declares a DOCTYPE is refused before parsing: UBL never
needs one, and entity declarations are how XML bombs and XXE attacks work.
"""

from __future__ import annotations

import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import IO, Union
from xml.parsers import expat

from .errors import InvoiceError, UnsafeXMLError
from .model import Invoice
from .parse import INVOICE_TAG, parse_invoice

Source = Union[str, "os.PathLike[str]", bytes, IO[bytes]]

MAX_XML_BYTES = 200 * 1024 * 1024
"""Largest XML document read, archive members included (embedded PDFs make invoices big)."""
MAX_ZIP_MEMBERS = 10_000

OnError = Callable[[InvoiceError], None]


def _reject_doctype(data: bytes) -> None:
    """Runs the parser as far as the root element. Asking the parser itself, and not a pattern,
    means the answer is right in every encoding it can read."""
    parser = expat.ParserCreate()
    root_seen = False

    def on_doctype(*_: object) -> None:
        raise UnsafeXMLError("the XML declares a DOCTYPE, which invoices never need")

    def on_root(*_: object) -> None:
        nonlocal root_seen
        root_seen = True

    parser.StartDoctypeDeclHandler = on_doctype
    parser.StartElementHandler = on_root
    try:
        for start in range(0, len(data), 65536):
            parser.Parse(data[start : start + 65536], False)
            if root_seen:
                return
    except UnsafeXMLError:
        raise
    except (expat.ExpatError, LookupError, ValueError):
        return  # not XML at all, which the real parse reports


def _fail(error: InvoiceError, on_error: OnError | None) -> None:
    if on_error is None:
        raise error from None
    on_error(error)


def parse_xml(
    data: bytes, source: str | None = None, on_error: OnError | None = None
) -> list[Invoice]:
    """Every invoice in one XML document: a bare ``<Invoice>`` or a GIB envelope holding several."""
    try:
        if len(data) > MAX_XML_BYTES:
            raise InvoiceError(f"{source or 'XML'} is larger than {MAX_XML_BYTES} bytes")
        try:
            _reject_doctype(data)
        except UnsafeXMLError as exc:
            raise UnsafeXMLError(f"{source}: {exc}" if source else str(exc)) from None
        try:
            root = ET.fromstring(data)
        except (ET.ParseError, LookupError, ValueError) as exc:
            # The last two are about encodings: an unknown name, or one the parser cannot read.
            raise InvoiceError(f"{source or 'input'} is not valid XML: {exc}") from None
    except InvoiceError as exc:
        _fail(exc, on_error)
        return []
    invoices = []
    for el in [root] if root.tag == INVOICE_TAG else root.iter(INVOICE_TAG):
        try:
            invoices.append(parse_invoice(el, source))
        except InvoiceError as exc:
            _fail(exc, on_error)
    return invoices


def _read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, label: str) -> bytes:
    if info.flag_bits & 1:
        raise InvoiceError(f"{label} is protected with a password")
    if info.file_size > MAX_XML_BYTES:
        raise InvoiceError(f"{label} is larger than {MAX_XML_BYTES} bytes")
    try:
        with archive.open(info) as fh:
            return fh.read(MAX_XML_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        raise InvoiceError(f"{label} cannot be unpacked: {exc}") from None


def _read_zip(file: str | IO[bytes], name: str, on_error: OnError | None) -> Iterator[Invoice]:
    try:
        archive = zipfile.ZipFile(file)
    except zipfile.BadZipFile:
        _fail(InvoiceError(f"{name} is not a valid ZIP file"), on_error)
        return
    with archive:
        members = [i for i in archive.infolist() if not i.is_dir()]
        if len(members) > MAX_ZIP_MEMBERS:
            _fail(InvoiceError(f"{name} has more than {MAX_ZIP_MEMBERS} files"), on_error)
            return
        for info in sorted(members, key=lambda i: i.filename):
            lower = info.filename.lower()
            if not lower.endswith((".xml", ".zip")):
                continue
            label = f"{name}!{info.filename}"
            try:
                data = _read_member(archive, info, label)
            except InvoiceError as exc:
                _fail(exc, on_error)
                continue
            if lower.endswith(".zip"):
                yield from _read_zip(io.BytesIO(data), label, on_error)
            else:
                yield from parse_xml(data, label, on_error)


def _is_junction(path: str) -> bool:
    """Whether a folder is a Windows junction. ``os.walk`` follows those, unlike symlinks."""
    try:
        tag = getattr(os.lstat(path), "st_reparse_tag", 0)
    except OSError:
        return False
    return tag == 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT


def invoice_files(folder: Path) -> list[Path]:
    """The .xml and .zip files under ``folder``, in a stable order.

    Links to other folders are not entered, or the same invoice could be read
    (and added up) more than once.
    """
    found: list[Path] = []
    for here, subfolders, names in os.walk(folder):
        subfolders[:] = [s for s in subfolders if not _is_junction(os.path.join(here, s))]
        found += [Path(here, n) for n in names if n.lower().endswith((".xml", ".zip"))]
    return sorted(path for path in found if path.is_file())


def _iter_path(path: Path, on_error: OnError | None) -> Iterator[Invoice]:
    if path.is_dir():
        for child in invoice_files(path):
            yield from _iter_path(child, on_error)
        return
    name = str(path)
    with open(path, "rb") as fh:
        head = fh.read(4)
        fh.seek(0)
        if head.startswith(b"PK\x03\x04"):
            yield from _read_zip(fh, name, on_error)
            return
        data = fh.read(MAX_XML_BYTES + 1)
    yield from parse_xml(data, name, on_error)


def iter_invoices(
    source: Source | Iterable[Source], on_error: OnError | None = None
) -> Iterator[Invoice]:
    """Yield every invoice found in ``source``, lazily.

    ``source`` is a path to an ``.xml`` file, a ``.zip`` archive or a folder
    (searched recursively), raw ``bytes``, XML text, a binary file object, or a
    list of any of these.

    The first unreadable document raises :class:`InvoiceError`. With ``on_error``
    the error goes to that function instead and reading goes on, so one broken
    file does not cost you the rest of the archive.
    """
    if isinstance(source, (list, tuple)):
        for item in source:
            yield from iter_invoices(item, on_error)
        return
    if isinstance(source, bytes):
        if source.startswith(b"PK\x03\x04"):
            yield from _read_zip(io.BytesIO(source), "<bytes>", on_error)
        else:
            yield from parse_xml(source, None, on_error)
        return
    if isinstance(source, str) and source.lstrip("﻿ \t\r\n").startswith("<"):
        yield from parse_xml(_restate(source), None, on_error)
        return
    if hasattr(source, "read"):
        data = source.read()
        if isinstance(data, str):
            data = _restate(data)
        yield from iter_invoices(data, on_error)
        return
    yield from _iter_path(Path(source), on_error)


def _restate(text: str) -> bytes:
    """XML text as UTF-8 bytes, with any encoding declaration restated as UTF-8."""
    text = re.sub(r"^﻿?\s*<\?xml[^>]*\?>", '<?xml version="1.0" encoding="UTF-8"?>', text, count=1)
    return text.encode("utf-8")


def read_all(source: Source | Iterable[Source]) -> list[Invoice]:
    """Every invoice in ``source``, see :func:`iter_invoices`."""
    return list(iter_invoices(source))


def read(source: Source) -> Invoice:
    """Read exactly one invoice. Raises :class:`InvoiceError` if there are none or several."""
    invoices = read_all(source)
    if not invoices:
        raise InvoiceError("no UBL Invoice found")
    if len(invoices) > 1:
        raise InvoiceError(f"found {len(invoices)} invoices, use read_all()")
    return invoices[0]
