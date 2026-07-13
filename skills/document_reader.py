from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from skills import resolve_data_path

try:
    import pymupdf
except ModuleNotFoundError:  # pragma: no cover - dependency is supplied in the runtime env
    try:
        import fitz as pymupdf  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover - handled at call time
        pymupdf = None


SUPPORTED_SUFFIXES = {".pdf", ".docx", ".pptx"}
MAX_FILE_BYTES = 60 * 1024 * 1024
MAX_RETURN_CHARS = 50_000


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _normalize_text(text: str) -> str:
    # 清理不可打印字符并压缩空白，输出更适合后续展示和交给模型。
    text = "".join(char if char in {"\n", "\t"} or char.isprintable() else " " for char in text)
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        normalized = " ".join(line.split())
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)


def _text_from_paragraph(paragraph: ElementTree.Element) -> str:
    parts: list[str] = []
    for node in paragraph.iter():
        name = _local_name(node.tag)
        # Office XML 常把正文拆在多个文本节点里，这里把文字、制表和换行重新拼起来。
        if name == "t" and node.text:
            parts.append(node.text)
        elif name == "tab":
            parts.append("\t")
        elif name in {"br", "cr"}:
            parts.append("\n")
    return "".join(parts).strip()


def _read_xml_from_zip(source: Path, member_name: str) -> ElementTree.Element:
    try:
        # DOCX/PPTX 本质上是 zip 容器，正文和幻灯片内容都存放在内部 XML 文件里。
        with zipfile.ZipFile(source) as archive:
            with archive.open(member_name) as handle:
                return ElementTree.fromstring(handle.read())
    except KeyError as exc:
        raise ValueError(f"document is missing required XML member: {member_name}") from exc
    except zipfile.BadZipFile as exc:
        raise ValueError(f"invalid Office document archive: {source.name}") from exc
    except ElementTree.ParseError as exc:
        raise ValueError(f"invalid Office document XML: {member_name}") from exc


def _read_docx(source: Path) -> tuple[str, dict, list[str]]:
    root = _read_xml_from_zip(source, "word/document.xml")
    # 逐段提取正文段落，保留自然的段落换行。
    paragraphs = [_text_from_paragraph(node) for node in root.iter() if _local_name(node.tag) == "p"]
    paragraphs = [text for text in paragraphs if text]
    return "\n".join(paragraphs), {"paragraph_count": len(paragraphs)}, []


def _slide_number(member_name: str) -> int:
    match = re.search(r"slide(\d+)\.xml$", member_name)
    return int(match.group(1)) if match else 0


def _read_pptx(source: Path) -> tuple[str, dict, list[str]]:
    try:
        with zipfile.ZipFile(source) as archive:
            slide_names = sorted(
                [
                    name
                    for name in archive.namelist()
                    if name.startswith("ppt/slides/slide") and name.endswith(".xml")
                ],
                key=_slide_number,
            )
            sections = []
            for index, slide_name in enumerate(slide_names, start=1):
                try:
                    root = ElementTree.fromstring(archive.read(slide_name))
                except ElementTree.ParseError as exc:
                    raise ValueError(f"invalid slide XML: {slide_name}") from exc
                # 每页幻灯片按段落提取文本，并在输出里保留 Slide 编号方便定位。
                paragraphs = [_text_from_paragraph(node) for node in root.iter() if _local_name(node.tag) == "p"]
                paragraphs = [text for text in paragraphs if text]
                if paragraphs:
                    sections.append(f"Slide {index}\n" + "\n".join(paragraphs))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"invalid Office document archive: {source.name}") from exc
    return "\n\n".join(sections), {"slide_count": len(slide_names)}, []


def _extract_pdf_page_text(page: object, page_number: int, warnings: list[str]) -> str:
    try:
        text = page.get_text("text", sort=True)
    except Exception as exc:  # PyMuPDF can raise a variety of document-specific errors.
        warnings.append(f"failed to extract text from page {page_number}: {exc}")
        text = ""
    if text.strip():
        return text.strip()
    try:
        blocks = page.get_text("blocks", sort=True)
    except Exception as exc:
        warnings.append(f"failed to extract text blocks from page {page_number}: {exc}")
        return ""
    parts = []
    for block in blocks:
        if len(block) > 4 and isinstance(block[4], str):
            block_text = block[4].strip()
            if block_text:
                parts.append(block_text)
    return "\n".join(parts).strip()


def _read_pdf(source: Path) -> tuple[str, dict, list[str]]:
    if pymupdf is None:
        raise ModuleNotFoundError("PyMuPDF is required to read PDF documents")
    warnings: list[str] = []
    chunks: list[str] = []
    with pymupdf.open(str(source)) as doc:
        page_count = len(doc)
        for page_number in range(page_count):
            page = doc.load_page(page_number)
            page_text = _extract_pdf_page_text(page, page_number + 1, warnings)
            if page_text:
                chunks.append(page_text)
    text = "\n\n".join(chunks)
    if not text.strip():
        warnings.append("no extractable PDF text was found; scanned PDFs or raster-only pages may need OCR")
    return text, {"page_count": page_count, "text_page_count": len(chunks)}, warnings


def document_reader(path: str, max_chars: int = 4000, *, data_root: str | None = None) -> dict:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-empty string")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars <= 0:
        raise ValueError("max_chars must be a positive integer")
    if max_chars > MAX_RETURN_CHARS:
        raise ValueError(f"max_chars must not exceed {MAX_RETURN_CHARS}")

    # 先把路径限制在 data_root 下，和其他本地读取类 Skill 保持一致的安全边界。
    source, root = resolve_data_path(path, data_root)
    suffix = source.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError("document_reader only supports .pdf, .docx, and .pptx files")
    if not source.is_file():
        raise FileNotFoundError(f"document file not found: {path}")
    file_size = source.stat().st_size
    if file_size > MAX_FILE_BYTES:
        raise ValueError(f"document file is too large: {file_size} bytes")

    # 按文件类型选择不同的文本抽取策略。
    if suffix == ".pdf":
        extracted, metadata, warnings = _read_pdf(source)
    elif suffix == ".docx":
        extracted, metadata, warnings = _read_docx(source)
    else:
        extracted, metadata, warnings = _read_pptx(source)

    normalized = _normalize_text(extracted)
    content = normalized[:max_chars]
    return {
        "content": content,
        "num_chars": len(content),
        "source": source.relative_to(root).as_posix(),
        "file_type": suffix.lstrip("."),
        "truncated": len(normalized) > len(content),
        "metadata": {"file_size_bytes": file_size, **metadata},
        "warnings": warnings,
    }
