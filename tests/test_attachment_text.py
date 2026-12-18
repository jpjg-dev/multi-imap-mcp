"""첨부 문서 글자 뽑기 테스트. 파일은 테스트 안에서 직접 만든다."""

import io
import zipfile

import pytest

from fakes import encrypted_pdf, pdf_bytes, xlsx_bytes
from multi_imap_mcp.attachment_text import AttachmentTextExtractor, ExtractError
from multi_imap_mcp.config import Limits

extractor = AttachmentTextExtractor(Limits())
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def error_code(data: bytes, content_type: str, filename: str | None = None, limits=None) -> str:
    with pytest.raises(ExtractError) as info:
        AttachmentTextExtractor(limits or Limits()).extract(data, content_type, filename, None)
    return info.value.code


@pytest.mark.parametrize(
    ("content_type", "filename", "expected"),
    [
        ("application/pdf", None, "pdf"),
        ("application/octet-stream", "견적서.PDF", "pdf"),
        ("application/octet-stream", "a.xlsx", "xlsx"),
        ("text/csv", None, "csv"),
        ("text/plain", "memo", "txt"),
        ("application/octet-stream", "a.xls", None),
        ("application/msword", "a.docx", None),
    ],
)
def test_detect(content_type, filename, expected):
    assert extractor.detect(content_type, filename) == expected


# --- PDF ---


def test_pdf_pages_are_marked():
    result = extractor.extract(pdf_bytes("Hello", "World"), "application/pdf", None, None)
    assert result.format == "pdf" and result.pages == 2 and result.complete
    assert result.text == "[1쪽]\nHello\n\n[2쪽]\nWorld"


def test_pdf_without_text_layer():
    assert error_code(pdf_bytes("", ""), "application/pdf") == "no_text"


def test_pdf_page_limit_reads_first_pages_only():
    limits = Limits(attachment_max_pages=1)
    result = AttachmentTextExtractor(limits).extract(
        pdf_bytes("One", "Two"), "application/pdf", None, None
    )
    assert result.text == "[1쪽]\nOne" and result.complete is False and result.pages == 2


def test_pdf_char_limit():
    limits = Limits(attachment_text_max_chars=8)
    result = AttachmentTextExtractor(limits).extract(
        pdf_bytes("Hello world"), "application/pdf", None, None
    )
    assert len(result.text) <= 8 and result.complete is False


def test_pdf_with_open_password_is_not_opened():
    assert error_code(encrypted_pdf("pw"), "application/pdf") == "encrypted"


def test_pdf_with_permissions_only_is_read():
    # 여는 암호 없이 보기 제한만 걸린 PDF는 어떤 뷰어든 암호 없이 연다.
    result = extractor.extract(encrypted_pdf(""), "application/pdf", None, None)
    assert "Secret quote" in result.text


def test_broken_pdf():
    assert error_code(b"%PDF-1.4 garbage", "application/pdf") == "extract_failed"
    assert error_code(b"not a pdf", "application/pdf") == "extract_failed"


# --- 엑셀 ---


def test_xlsx_sheets_rows_and_cached_values_only():
    data = xlsx_bytes(
        {
            "견적": [["품목", "금액", None], ["노트북", 1200000.0], [], ["합계", "=SUM(B2)"]],
            "메모": [["여러\n줄\t글", True]],
        }
    )
    result = extractor.extract(data, XLSX, None, None)
    assert result.format == "xlsx" and result.complete
    # 수식은 계산하지 않는다. 저장된 값이 없으면 빈칸이다. 빈 행과 행 끝 빈칸은 뺀다.
    assert result.text == (
        "[시트: 견적]\n품목\t금액\n노트북\t1200000\n합계\n\n[시트: 메모]\n여러 줄 글\tTRUE"
    )


def test_xlsx_cell_limit():
    data = xlsx_bytes({"s": [[1, 2], [3, 4], [5, 6]]})
    result = AttachmentTextExtractor(Limits(attachment_max_cells=4)).extract(data, XLSX, None, None)
    assert result.text == "[시트: s]\n1\t2\n3\t4" and result.complete is False


def test_xlsx_unzipped_size_limit():
    data = xlsx_bytes({"s": [["x" * 1000]]})
    limits = Limits(attachment_unzipped_max_bytes=1000)
    assert error_code(data, XLSX, limits=limits) == "too_large"


def test_xlsx_zip_bomb_is_rejected_before_unzipping():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/bomb.xml", b"\x00" * (60 * 1024 * 1024))
    assert len(buffer.getvalue()) < 1024 * 1024
    assert error_code(buffer.getvalue(), XLSX) == "too_large"


def test_xlsx_encrypted_or_broken():
    # 암호를 건 Office 파일은 zip이 아니라 OLE 복합 문서다.
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 100
    assert error_code(ole, XLSX) == "encrypted"
    assert error_code(b"PK not really", XLSX) == "extract_failed"


def test_openpyxl_uses_defusedxml():
    from openpyxl.xml import DEFUSEDXML

    assert DEFUSEDXML is True


def test_xlsx_external_entity_is_not_resolved(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    data = xlsx_bytes({"s": [["a"]]})
    # 공유 문자열 XML에 외부 엔티티(XXE)를 심는다. 거부되거나, 적어도 파일 내용이 나오면 안 된다.
    evil = (
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "'
        + secret.as_uri()
        + '">]><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' count="1" uniqueCount="1"><si><t>&e;</t></si></sst>'
    )
    source = zipfile.ZipFile(io.BytesIO(data))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as target:
        for item in source.infolist():
            body = source.read(item)
            if item.filename == "xl/sharedStrings.xml":
                body = evil.encode()
            target.writestr(item, body)
    try:
        result = extractor.extract(buffer.getvalue(), XLSX, None, None)
    except ExtractError as exc:
        assert exc.code == "extract_failed"
    else:
        assert "TOPSECRET" not in result.text


# --- csv · txt ---


def test_csv_uses_declared_charset_and_normalizes_newlines():
    data = "이름,수량\r\n사과,3\r\n".encode("euc-kr")
    result = extractor.extract(data, "text/csv", None, "euc-kr")
    assert result.format == "csv" and result.text == "이름,수량\n사과,3\n"


def test_txt_char_limit():
    result = AttachmentTextExtractor(Limits(attachment_text_max_chars=3)).extract(
        "가나다라".encode(), "text/plain", None, "utf-8"
    )
    assert result.text == "가나다" and result.complete is False


def test_unsupported_type():
    assert error_code(b"PK", "application/zip", "a.zip") == "unsupported_type"
