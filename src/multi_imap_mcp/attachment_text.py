"""첨부 문서(PDF·엑셀·csv·txt)에서 글자를 뽑는다.

첨부는 외부인이 보낸 파일이다. 그래서 글자층과 저장된 값만 읽는다. 매크로·PDF 스크립트를
실행하지 않고, 수식을 계산하지 않고, 파일 속 외부 링크에 접속하지 않고, 암호를 풀지 않는다.
쪽 수·셀 수·풀린 크기·글자 수·처리 시간에 상한을 둔다.

MCP도 IMAP도 모른다. 바이트와 형식 정보를 받아 글자를 돌려줄 뿐이다.
"""

from __future__ import annotations

import io
import logging
import time
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dtime
from typing import Literal

from .config import Limits
from .mail_parser import TextDecoder

# pypdf는 깨진 파일을 만나면 경고를 남기는데, 그 안에 파일 속 글자(이름·값)가 섞일 수 있다.
# 첨부 내용은 로그에 남기지 않는다는 규칙에 따라 pypdf 로그는 모두 끈다.
logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)

Format = Literal["pdf", "xlsx", "csv", "txt"]

_TYPES: dict[str, Format] = {
    "application/pdf": "pdf",
    "application/x-pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "text/csv": "csv",
    "application/csv": "csv",
    "text/comma-separated-values": "csv",
    "text/plain": "txt",
}
_EXTENSIONS: dict[str, Format] = {".pdf": "pdf", ".xlsx": "xlsx", ".csv": "csv", ".txt": "txt"}
# 암호를 건 Office 파일과 옛 형식(xls)은 zip이 아니라 이 머리를 가진 복합 문서 파일이다.
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# xlsx 안의 파일 수 상한. 작은 파일 수만 개로 처리 시간을 끄는 것을 막는다.
_ZIP_MAX_ENTRIES = 10_000


class ExtractError(Exception):
    """글자를 뽑지 못했다. 코드만 담는다(파일 내용·이름 금지)."""

    UNSUPPORTED_TYPE = "unsupported_type"  # 읽을 수 있는 형식이 아님
    TOO_LARGE = "too_large"  # 풀린 크기가 상한을 넘음(압축 폭탄 대비)
    ENCRYPTED = "encrypted"  # 암호가 걸려 있음
    NO_TEXT = "no_text"  # 글자층이 없는 PDF(스캔·사진)
    EXTRACT_FAILED = "extract_failed"  # 파일이 깨졌거나 해석할 수 없음

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ExtractedText:
    """뽑은 글자. complete가 False면 상한 때문에 문서 일부만 읽었다."""

    format: Format
    text: str
    complete: bool
    pages: int | None = None  # PDF 전체 쪽 수


class _Budget:
    """글자 수와 처리 시간 상한. 넘으면 그때까지 뽑은 것만 돌려준다."""

    def __init__(self, max_chars: int, seconds: float) -> None:
        self._max_chars = max_chars
        self._deadline = time.monotonic() + seconds
        self.chars = 0

    def take(self, text: str) -> str:
        """남은 글자 수만큼 잘라 돌려준다."""
        piece = text[: max(self._max_chars - self.chars, 0)]
        self.chars += len(piece)
        return piece

    @property
    def exhausted(self) -> bool:
        return self.chars >= self._max_chars or time.monotonic() >= self._deadline


class AttachmentTextExtractor:
    """형식을 가려 알맞은 방법으로 글자를 뽑는다."""

    def __init__(self, limits: Limits) -> None:
        self._limits = limits
        self._decoder = TextDecoder()

    @staticmethod
    def detect(content_type: str, filename: str | None) -> Format | None:
        """형식을 정한다. 메일 프로그램이 octet-stream으로 보내는 일이 많아 확장자도 본다."""
        found = _TYPES.get(content_type.lower())
        if found:
            return found
        if filename:
            name = filename.lower().strip()
            for ext, fmt in _EXTENSIONS.items():
                if name.endswith(ext):
                    return fmt
        return None

    def extract(
        self, data: bytes, content_type: str, filename: str | None, charset: str | None
    ) -> ExtractedText:
        fmt = self.detect(content_type, filename)
        if fmt is None:
            raise ExtractError(ExtractError.UNSUPPORTED_TYPE)
        budget = _Budget(self._limits.attachment_text_max_chars, self._limits.attachment_seconds)
        if fmt == "pdf":
            return self._pdf(data, budget)
        if fmt == "xlsx":
            return self._xlsx(data, budget)
        text = self._decoder.decode(data, charset).replace("\r\n", "\n").replace("\x00", "")
        piece = budget.take(text)
        return ExtractedText(format=fmt, text=piece, complete=len(piece) == len(text))

    # --- PDF ---

    def _pdf(self, data: bytes, budget: _Budget) -> ExtractedText:
        from pypdf import PdfReader  # 첫 호출에서만 불러온다(서버 시작을 가볍게)

        if b"%PDF-" not in data[:1024]:
            raise ExtractError(ExtractError.EXTRACT_FAILED)
        try:
            # 암호가 걸려 있으면 pypdf는 빈 암호로만 열어 본다. 보기 제한만 걸린 PDF는
            # 이렇게 열리고(모든 뷰어가 암호 없이 여는 파일), 여는 암호가 있으면 열리지 않는다.
            # 빈 암호로 열리지 않았으면 쪽을 읽는 순간 예외가 난다.
            reader = PdfReader(io.BytesIO(data))
            total = len(reader.pages)
        except Exception as exc:
            raise self._pdf_error(data) from exc

        chunks: list[str] = []
        has_text = False
        complete = True
        try:
            for index, page in enumerate(reader.pages):
                if index >= self._limits.attachment_max_pages or budget.exhausted:
                    complete = False
                    break
                # 글자층만 읽는다. 주석·양식·스크립트는 보지 않는다.
                text = (page.extract_text() or "").replace("\x00", "").strip()
                has_text = has_text or bool(text)
                chunk = f"[{index + 1}쪽]\n{text}\n\n"
                piece = budget.take(chunk)
                chunks.append(piece)
                if len(piece) < len(chunk):
                    complete = False
                    break
        except Exception as exc:
            raise self._pdf_error(data) from exc

        if not has_text:
            raise ExtractError(ExtractError.NO_TEXT)
        return ExtractedText(
            format="pdf", text="".join(chunks).rstrip(), complete=complete, pages=total
        )

    @staticmethod
    def _pdf_error(data: bytes) -> ExtractError:
        """PDF를 열거나 읽다 실패한 이유. 암호 사전(/Encrypt)이 있으면 암호 탓으로 본다."""
        if b"/Encrypt" in data:
            return ExtractError(ExtractError.ENCRYPTED)
        return ExtractError(ExtractError.EXTRACT_FAILED)

    # --- 엑셀 ---

    def _xlsx(self, data: bytes, budget: _Budget) -> ExtractedText:
        if data.startswith(_OLE_MAGIC):
            raise ExtractError(ExtractError.ENCRYPTED)
        self._check_zip(data)

        from openpyxl import load_workbook  # defusedxml이 있으면 openpyxl이 그것으로 XML을 읽는다

        try:
            # read_only: 셀을 차례로 읽어 메모리를 아낀다. data_only: 수식 대신 저장된 값.
            # keep_links=False: 외부 통합문서 링크를 읽지 않는다. 매크로는 기본으로 버린다.
            book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        except Exception as exc:
            raise ExtractError(ExtractError.EXTRACT_FAILED) from exc

        lines: list[str] = []
        complete = True
        cells = 0
        try:
            for sheet in book.worksheets:
                if budget.exhausted:
                    complete = False
                    break
                lines.append(budget.take(f"[시트: {sheet.title}]\n"))
                for row in sheet.iter_rows(values_only=True):
                    cells += len(row)
                    if cells > self._limits.attachment_max_cells or budget.exhausted:
                        complete = False
                        break
                    values = [self._cell(v) for v in row]
                    while values and not values[-1]:
                        values.pop()
                    if not values:
                        continue
                    line = "\t".join(values) + "\n"
                    piece = budget.take(line)
                    lines.append(piece)
                    if len(piece) < len(line):
                        complete = False
                        break
                if not complete:
                    break
                lines.append(budget.take("\n"))
        except ExtractError:
            raise
        except Exception as exc:
            raise ExtractError(ExtractError.EXTRACT_FAILED) from exc
        finally:
            book.close()
        return ExtractedText(format="xlsx", text="".join(lines).rstrip(), complete=complete)

    def _check_zip(self, data: bytes) -> None:
        """압축을 풀기 전에 파일 수와 풀린 크기를 본다(압축 폭탄 대비).

        zipfile은 각 파일을 선언된 크기까지만 풀어 주므로, 선언 크기 합만 보면 된다.
        """
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
        except zipfile.BadZipFile as exc:
            raise ExtractError(ExtractError.EXTRACT_FAILED) from exc
        if len(entries) > _ZIP_MAX_ENTRIES:
            raise ExtractError(ExtractError.TOO_LARGE)
        if sum(e.file_size for e in entries) > self._limits.attachment_unzipped_max_bytes:
            raise ExtractError(ExtractError.TOO_LARGE)
        if any(e.flag_bits & 0x1 for e in entries):  # zip 자체 암호
            raise ExtractError(ExtractError.ENCRYPTED)

    @staticmethod
    def _cell(value: object) -> str:
        """셀 값 하나를 글자로. 칸 구분(탭)과 줄 구분이 섞이지 않게 공백으로 바꾼다."""
        if value is None:
            return ""
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if isinstance(value, float) and value.is_integer():
            text = str(int(value))
        elif isinstance(value, datetime):
            text = value.isoformat(sep=" ")
        elif isinstance(value, date | dtime):
            text = value.isoformat()
        else:
            text = str(value)
        return " ".join(text.split()) if any(c in text for c in "\t\r\n") else text
