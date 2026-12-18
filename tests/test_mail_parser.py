"""메일 원문 해석 테스트. 한국 메일에서 흔한 인코딩 문제를 원문 바이트로 재현한다."""

import base64

from fakes import b64, html_only_mail, image_only_mail, plain_mail
from multi_imap_mcp.mail_parser import MessageParser

parser = MessageParser()


def test_euc_kr_subject_and_body():
    raw = plain_mail(subject="견적 요청드립니다", body="첨부 확인 부탁드립니다.", charset="euc-kr")
    header = parser.parse_header(raw)
    assert header.subject == "견적 요청드립니다"
    assert header.from_.name == "홍길동" and header.from_.address == "hong@example.com"
    assert header.message_id == "<m1@example.com>"
    body = parser.parse_body(raw)
    assert body.text == "첨부 확인 부탁드립니다." and body.source == "plain"


def test_cp949_extension_characters_declared_as_euc_kr():
    # '똠'은 EUC-KR(KS X 1001)에 없고 CP949에만 있다. 선언만 EUC-KR인 메일이 흔하다.
    raw = (
        b"Subject: =?euc-kr?B?"
        + base64.b64encode("똠방각하".encode("cp949"))
        + b"?=\r\nContent-Type: text/plain; charset=euc-kr\r\n\r\n"
        + "똠".encode("cp949")
    )
    assert parser.parse_header(raw).subject == "똠방각하"
    assert parser.parse_body(raw).text == "똠"


def test_wrong_charset_declaration_does_not_crash():
    # UTF-8 본문을 EUC-KR로 선언, 제목은 선언 없는 8비트 UTF-8
    raw = (
        "Subject: 잘못된 선언\r\nFrom: 김철수 <kim@example.com>\r\n"
        "Content-Type: text/plain; charset=euc-kr\r\n\r\n한글 본문"
    ).encode()
    assert parser.parse_header(raw).subject == "잘못된 선언"
    assert parser.parse_header(raw).from_.name == "김철수"
    assert parser.parse_body(raw).text == "한글 본문"


def test_unknown_charset_and_garbage_bytes_do_not_crash():
    raw = (
        b"Subject: =?x-unknown?B?7ZWc6riA?=\r\n"
        b"Content-Type: text/plain; charset=x-unknown\r\n\r\n\xff\xfe\xfa garbage"
    )
    assert parser.parse_header(raw).subject  # 무엇이든 글자로 나온다
    assert "garbage" in parser.parse_body(raw).text


def test_html_only_body_is_cleaned():
    body = parser.parse_body(html_only_mail())
    assert body.source == "html"
    assert "alert" not in body.text and "color" not in body.text and "T" not in body.text
    assert "첫 문단" in body.text and "둘째 문단" in body.text
    assert "자세히 (https://example.com/x)" in body.text
    assert "[로고]" in body.text and "tracker.example.com" not in body.text
    assert "\n\n\n" not in body.text


def test_image_only_mail():
    body = parser.parse_body(image_only_mail())
    assert body.image_only is True
    parts = {a.part: a for a in body.attachments}
    assert parts["2"].content_type == "image/png" and parts["2"].inline is True
    assert parts["3"].filename == "명세서.pdf" and parts["3"].inline is False
    found = parser.find_part(image_only_mail(), "2")
    assert found.content_type == "image/png" and found.data.startswith(b"\x89PNG")
    pdf = parser.find_part(image_only_mail(), "3")
    assert pdf.filename == "명세서.pdf" and pdf.content_type == "application/pdf"
    assert parser.find_part(image_only_mail(), "9") is None


def test_text_mail_is_not_image_only():
    assert parser.parse_body(plain_mail()).image_only is False


def test_quotes_and_signature_are_kept():
    raw = plain_mail(body="답장입니다.\n\n> 원래 메일\n> 둘째 줄\n\n--\n홍길동 드림")
    text = parser.parse_body(raw).text
    assert "> 원래 메일" in text and "홍길동 드림" in text


def _html_mail(html: str) -> bytes:
    return (
        "From: a@example.com\r\nTo: b@example.org\r\nSubject: s\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/html; charset=utf-8\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n" + b64(html.encode())
    ).encode("ascii")


def test_adjacent_links_are_separated():
    # 글자가 주소와 같은 링크가 붙어 있으면 예전에는 "주소주소"로 이어졌다(이슈 #1).
    html = (
        '<p><a href="https://example.com/a?x=1">https://example.com/a?x=1</a>'
        '<a href="https://example.com/b">https://example.com/b</a>'
        '<span><a href="https://example.com/c">보기</a></span><a href="https://example.com/d">신청</a></p>'
    )
    text = parser.parse_body(_html_mail(html)).text
    assert "https://example.com/a?x=1 https://example.com/b" in text
    assert "보기 (https://example.com/c) 신청 (https://example.com/d)" in text
    assert "  " not in text


def test_link_inside_sentence_keeps_single_spaces():
    html = '<p>자세한 내용은 <a href="https://example.com/x">여기</a>를 보세요.</p>'
    text = parser.parse_body(_html_mail(html)).text
    assert text == "자세한 내용은 여기 (https://example.com/x)를 보세요."
