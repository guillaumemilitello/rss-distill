"""Zero-dependency urlencoded and multipart/form-data request parser."""

from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import HTTP as HTTP_POLICY
from urllib.parse import parse_qs

MAX_FORM_BYTES = 2 * 1024 * 1024  # 2 MB cap for form + icon upload bodies


@dataclass(frozen=True)
class UploadedFile:
    """In-memory uploaded file from a multipart/form-data submission."""

    filename: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class ParsedForm:
    """Parsed text fields and uploaded files from an HTTP form submission."""

    fields: dict[str, str] = field(default_factory=dict)
    files: dict[str, UploadedFile] = field(default_factory=dict)


def parse_form_body(content_type: str, body: bytes) -> ParsedForm:
    """Parse an application/x-www-form-urlencoded or multipart/form-data body."""
    if len(body) > MAX_FORM_BYTES:
        raise ValueError(f"Form payload exceeds {MAX_FORM_BYTES} byte limit")

    ct_lower = content_type.lower()
    if "multipart/form-data" not in ct_lower:
        raw_text = body.decode("utf-8", errors="replace")
        parsed = parse_qs(raw_text, keep_blank_values=True)
        return ParsedForm(fields={k: v[0] for k, v in parsed.items() if v})

    raw_message = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1") + body
    )
    msg = BytesParser(policy=HTTP_POLICY).parsebytes(raw_message)
    if not msg.is_multipart():
        raise ValueError("Invalid multipart/form-data payload")

    fields: dict[str, str] = {}
    files: dict[str, UploadedFile] = {}
    for part in msg.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        name = part.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True)
        raw_bytes = payload if isinstance(payload, (bytes, bytearray)) else b""
        if filename is not None:
            if filename or raw_bytes:
                files[name] = UploadedFile(
                    filename=str(filename),
                    content_type=part.get_content_type(),
                    data=bytes(raw_bytes),
                )
        else:
            charset = part.get_content_charset() or "utf-8"
            fields[name] = bytes(raw_bytes).decode(charset, errors="replace")

    return ParsedForm(fields=fields, files=files)
