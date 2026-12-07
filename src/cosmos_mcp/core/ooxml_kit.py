from __future__ import annotations

"""Pure-stdlib safe OOXML (`.docx` / `.xlsx` / `.pptx`) archive container and XML primitives."""

import io
from pathlib import Path
import posixpath
import re
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union
import xml.etree.ElementTree as ET
import zipfile

MAX_OFFICE_ZIP_ENTRY_BYTES: int = 64 * 1024 * 1024
MAX_OFFICE_ZIP_TOTAL_UNCOMPRESSED_BYTES: int = 128 * 1024 * 1024
MAX_OFFICE_ZIP_SUSPICIOUS_RATIO_MIN_BYTES: int = 2 * 1024 * 1024
MAX_OFFICE_ZIP_INFLATE_RATIO: int = 250

_MEDIA_MEMBER_RE = re.compile(r"^(?:word|xl|ppt)/media/[^/]+$", re.IGNORECASE)
_DOCX_HEADER_RE = re.compile(r"word/header\d*\.xml")
_DOCX_FOOTER_RE = re.compile(r"word/footer\d*\.xml")
_XLSX_SHEET_FALLBACK_RE = re.compile(r"xl/worksheets/sheet\d+\.xml")
_PPTX_SLIDE_FALLBACK_RE = re.compile(r"ppt/slides/slide(\d+)\.xml")
_LEADING_COL_RE = re.compile(r"^([A-Za-z]+)")


class OfficeZipBombError(ValueError):
    """Raised when an OpenXML archive entry, inflate ratio, or cumulative size exceeds safety limits."""


def local_xml_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def col_letters_to_index(cell_ref: str) -> int:
    m = _LEADING_COL_RE.match(cell_ref or "")
    if not m:
        return -1
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def col_letters_to_1based(col_str: str) -> int:
    idx0 = col_letters_to_index(col_str)
    return idx0 + 1 if idx0 >= 0 else 0


def index_to_col_letters(col_idx0: int) -> str:
    n = int(col_idx0) + 1
    if n <= 0:
        return "A"
    chars: List[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def col_1based_to_letters(col_1based: int) -> str:
    return index_to_col_letters(max(1, int(col_1based)) - 1)


def _check_entry_inflate_ratio(entry_name: str, uncompressed_bytes: int, compress_size: int, disp: str) -> None:
    if (
        uncompressed_bytes >= MAX_OFFICE_ZIP_SUSPICIOUS_RATIO_MIN_BYTES
        and uncompressed_bytes > max(1, int(compress_size or 0)) * MAX_OFFICE_ZIP_INFLATE_RATIO
    ):
        raise OfficeZipBombError(
            f"[ZIP BOMB GUARD]: Entry `{entry_name}` in `{disp}` exceeds {MAX_OFFICE_ZIP_INFLATE_RATIO}:1 "
            f"inflate ratio ({uncompressed_bytes} bytes from {compress_size} compressed bytes)."
        )


def validate_office_zip_archive(zf: zipfile.ZipFile, label: str = "") -> None:
    disp = label or "Office archive"
    total_declared = 0
    for info in zf.infolist():
        entry_sz = int(getattr(info, "file_size", 0) or 0)
        comp_sz = int(getattr(info, "compress_size", 0) or 0)
        if entry_sz > MAX_OFFICE_ZIP_ENTRY_BYTES:
            raise OfficeZipBombError(
                f"[ZIP BOMB GUARD]: Entry `{info.filename}` in `{disp}` declares {entry_sz} uncompressed bytes "
                f"(exceeds {MAX_OFFICE_ZIP_ENTRY_BYTES} bytes per-entry limit)."
            )
        _check_entry_inflate_ratio(info.filename, entry_sz, comp_sz, disp)
        total_declared += max(0, entry_sz)
        if total_declared > MAX_OFFICE_ZIP_TOTAL_UNCOMPRESSED_BYTES:
            raise OfficeZipBombError(
                f"[ZIP BOMB GUARD]: Cumulative uncompressed size in `{disp}` ({total_declared} bytes) "
                f"exceeds {MAX_OFFICE_ZIP_TOTAL_UNCOMPRESSED_BYTES} bytes single-call limit."
            )


def read_office_zip_member(
    zf: zipfile.ZipFile,
    name: str,
    budget_state: Optional[List[int]] = None,
    label: str = "",
    *,
    max_read_bytes: Optional[int] = None,
) -> bytes:
    disp = label or "Office archive"
    budget = budget_state if budget_state is not None else [0]
    info = zf.getinfo(name)
    decl_sz = int(getattr(info, "file_size", 0) or 0)
    comp_sz = int(getattr(info, "compress_size", 0) or 0)
    if decl_sz > MAX_OFFICE_ZIP_ENTRY_BYTES:
        raise OfficeZipBombError(
            f"[ZIP BOMB GUARD]: Entry `{name}` in `{disp}` exceeds {MAX_OFFICE_ZIP_ENTRY_BYTES} bytes per-entry limit."
        )
    _check_entry_inflate_ratio(name, decl_sz, comp_sz, disp)

    chunks: List[bytes] = []
    entry_read = 0
    cap = int(max_read_bytes) if max_read_bytes is not None and int(max_read_bytes) >= 0 else None
    with zf.open(info, "r") as fh:
        while True:
            want = 65536 if cap is None else min(65536, max(0, cap - entry_read))
            if want <= 0:
                break
            blk = fh.read(want)
            if not blk:
                break
            entry_read += len(blk)
            budget[0] += len(blk)
            if entry_read > MAX_OFFICE_ZIP_ENTRY_BYTES:
                raise OfficeZipBombError(
                    f"[ZIP BOMB GUARD]: Entry `{name}` in `{disp}` decompressed past {MAX_OFFICE_ZIP_ENTRY_BYTES} bytes limit."
                )
            _check_entry_inflate_ratio(name, entry_read, comp_sz, disp)
            if budget[0] > MAX_OFFICE_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                raise OfficeZipBombError(
                    f"[ZIP BOMB GUARD]: Cumulative decompressed bytes in `{disp}` exceeded {MAX_OFFICE_ZIP_TOTAL_UNCOMPRESSED_BYTES} bytes limit."
                )
            chunks.append(blk)
    return b"".join(chunks)


def _normalize_ooxml_rel_target(base_prefix: str, raw_target: str) -> str:
    tgt = (raw_target or "").strip().replace("\\", "/").lstrip("/")
    if not tgt:
        return ""
    return posixpath.normpath(tgt if tgt.startswith(f"{base_prefix}/") else f"{base_prefix}/{tgt}")


class SafeOoxmlArchive:
    """Context-managed OOXML archive enforcing Zip-Bomb validation on open and bounded member reads."""

    def __init__(
        self,
        source: Union[Path, str, bytes, bytearray, memoryview, zipfile.ZipFile],
        *,
        label: str = "",
        budget_state: Optional[List[int]] = None,
    ) -> None:
        self._owns_zf = False
        if isinstance(source, zipfile.ZipFile):
            self.zf = source
            eff_label = label or "Office archive"
        elif isinstance(source, (Path, str)):
            p = Path(source)
            self.zf = zipfile.ZipFile(p, "r")
            self._owns_zf = True
            eff_label = label or p.name
        elif isinstance(source, (bytes, bytearray, memoryview)):
            self.zf = zipfile.ZipFile(io.BytesIO(source), "r")
            self._owns_zf = True
            eff_label = label or "Office archive"
        else:
            raise TypeError(f"Unsupported OOXML source type: {type(source).__name__}")

        self.label = eff_label
        self.budget: List[int] = budget_state if budget_state is not None else [0]
        self._names_cache: Optional[Set[str]] = None
        try:
            validate_office_zip_archive(self.zf, self.label)
        except Exception:
            if self._owns_zf:
                self.zf.close()
            raise

    def __enter__(self) -> SafeOoxmlArchive:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_zf:
            self.zf.close()

    @property
    def names(self) -> Set[str]:
        if self._names_cache is None:
            self._names_cache = set(self.zf.namelist())
        return self._names_cache

    def infolist(self) -> List[zipfile.ZipInfo]:
        return self.zf.infolist()

    def read_member(self, name: str) -> bytes:
        return read_office_zip_member(self.zf, name, self.budget, self.label)

    def read_head(self, name: str, max_bytes: int = 64) -> bytes:
        return read_office_zip_member(self.zf, name, self.budget, self.label, max_read_bytes=max_bytes)

    def read_xml(self, name: str) -> ET.Element:
        return ET.fromstring(self.read_member(name))

    def _read_rels_map(self, rels_path: str, base_prefix: str, *, strict_xml: bool = False) -> Dict[str, str]:
        rels_map: Dict[str, str] = {}
        if rels_path not in self.names:
            return rels_map
        try:
            rel_root = self.read_xml(rels_path)
            for rel in rel_root.iter():
                if local_xml_tag(rel.tag) == "Relationship":
                    rid = rel.attrib.get("Id", "")
                    norm_tgt = _normalize_ooxml_rel_target(base_prefix, rel.attrib.get("Target", ""))
                    if rid and norm_tgt:
                        rels_map[rid] = norm_tgt
        except OfficeZipBombError:
            raise
        except Exception:
            if strict_xml:
                raise
        return rels_map

    def resolve_docx_xml_parts(self) -> List[str]:
        names = self.names
        parts = [n for n in sorted(names) if _DOCX_HEADER_RE.fullmatch(n)]
        if "word/document.xml" in names:
            parts.append("word/document.xml")
        parts.extend(n for n in sorted(names) if _DOCX_FOOTER_RE.fullmatch(n))
        return parts

    def resolve_xlsx_sheets(self, *, strict_xml: bool = False) -> Tuple[List[Tuple[str, str]], bool]:
        names = self.names
        rels_map = self._read_rels_map("xl/_rels/workbook.xml.rels", "xl", strict_xml=strict_xml)
        date1904 = False
        sheet_specs: List[Tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            try:
                wb_root = self.read_xml("xl/workbook.xml")
                for el in wb_root.iter():
                    ltag = local_xml_tag(el.tag)
                    if ltag == "workbookPr" and str(el.attrib.get("date1904", "")).strip().lower() in ("1", "true"):
                        date1904 = True
                    elif ltag == "sheet":
                        sname = el.attrib.get("name", "Sheet")
                        rid = next((av for ak, av in el.attrib.items() if local_xml_tag(ak) == "id"), "")
                        target_xml = rels_map.get(rid, "")
                        if target_xml in names:
                            sheet_specs.append((sname, target_xml))
            except OfficeZipBombError:
                raise
            except Exception:
                if strict_xml:
                    raise
        if not sheet_specs:
            sheet_specs = [(Path(nm).stem, nm) for nm in sorted(names) if _XLSX_SHEET_FALLBACK_RE.fullmatch(nm)]
        return sheet_specs, date1904

    def iter_xlsx_sheet_xmls(self, *, strict_xml: bool = False) -> Iterator[Tuple[str, str, ET.Element]]:
        sheet_specs, _ = self.resolve_xlsx_sheets(strict_xml=strict_xml)
        for sname, sxml in sheet_specs:
            try:
                sh_root = self.read_xml(sxml)
            except OfficeZipBombError:
                raise
            except Exception:
                if strict_xml:
                    raise
                continue
            yield sname, sxml, sh_root

    def resolve_pptx_slides(self) -> List[str]:
        names = self.names
        rels_map = self._read_rels_map("ppt/_rels/presentation.xml.rels", "ppt", strict_xml=True)
        ordered: List[str] = []
        if "ppt/presentation.xml" in names and rels_map:
            pres_root = self.read_xml("ppt/presentation.xml")
            for el in pres_root.iter():
                if local_xml_tag(el.tag) == "sldId":
                    rid = next((av for ak, av in el.attrib.items() if local_xml_tag(ak) == "id"), "")
                    s_xml = rels_map.get(rid, "")
                    if s_xml in names and s_xml not in ordered:
                        ordered.append(s_xml)
        if not ordered:
            numbered = [(int(m.group(1)), nm) for nm in names if (m := _PPTX_SLIDE_FALLBACK_RE.fullmatch(nm))]
            ordered = [nm for _, nm in sorted(numbered, key=lambda item: item[0])]
        return ordered

    def list_embedded_media(
        self,
        mime_detector: Optional[Callable[[bytes, str], Optional[str]]] = None,
    ) -> List[Dict[str, Any]]:
        media_items: List[Dict[str, Any]] = []
        for inf in sorted(self.infolist(), key=lambda item: item.filename):
            fn = inf.filename
            if fn.endswith("/") or not _MEDIA_MEMBER_RE.match(fn):
                continue
            head_m = b""
            try:
                head_m = self.read_head(fn, 64)
            except OfficeZipBombError:
                raise
            except Exception:
                head_m = b""
            mime_m = (mime_detector(head_m, Path(fn).suffix.lower()) if callable(mime_detector) else None) or "application/octet-stream"
            media_items.append(
                {
                    "index": len(media_items),
                    "zip_path": fn,
                    "name": Path(fn).name,
                    "mime_type": mime_m,
                    "byte_size": int(inf.file_size),
                }
            )
        return media_items


__all__ = [
    "MAX_OFFICE_ZIP_ENTRY_BYTES",
    "MAX_OFFICE_ZIP_INFLATE_RATIO",
    "MAX_OFFICE_ZIP_SUSPICIOUS_RATIO_MIN_BYTES",
    "MAX_OFFICE_ZIP_TOTAL_UNCOMPRESSED_BYTES",
    "OfficeZipBombError",
    "SafeOoxmlArchive",
    "col_1based_to_letters",
    "col_letters_to_1based",
    "col_letters_to_index",
    "index_to_col_letters",
    "local_xml_tag",
    "read_office_zip_member",
    "validate_office_zip_archive",
]
