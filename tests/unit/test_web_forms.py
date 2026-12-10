"""Unit tests for web_forms.py urlencoded and multipart parser."""

import pytest

from rss_distill.web_forms import MAX_FORM_BYTES, parse_form_body


def test_parse_urlencoded_form() -> None:
    parsed = parse_form_body(
        "application/x-www-form-urlencoded",
        b"name=My+Feed&icon=%F0%9F%9A%80&empty=",
    )
    assert parsed.fields["name"] == "My Feed"
    assert parsed.fields["icon"] == "🚀"
    assert parsed.fields["empty"] == ""
    assert parsed.files == {}


def test_parse_multipart_form_with_text_and_binary_file() -> None:
    boundary = "----TestBoundary123"
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="category"\r\n\r\n'
            "Tech\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="icon_file"; filename="logo.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        + png_bytes
        + f"\r\n--{boundary}--\r\n".encode()
    )

    parsed = parse_form_body(f"multipart/form-data; boundary={boundary}", body)
    assert parsed.fields == {"category": "Tech"}
    assert "icon_file" in parsed.files
    uploaded = parsed.files["icon_file"]
    assert uploaded.filename == "logo.png"
    assert uploaded.content_type == "image/png"
    assert uploaded.data == png_bytes


def test_parse_form_rejects_oversized_body() -> None:
    with pytest.raises(ValueError, match="exceeds"):
        parse_form_body("application/x-www-form-urlencoded", b"a" * (MAX_FORM_BYTES + 1))
