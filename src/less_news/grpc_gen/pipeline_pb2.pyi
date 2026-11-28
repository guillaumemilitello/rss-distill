from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class RunStageRequest(_message.Message):
    __slots__ = ("request_id", "account_slug", "trigger", "target_date", "from_ts", "to_ts")
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_SLUG_FIELD_NUMBER: _ClassVar[int]
    TRIGGER_FIELD_NUMBER: _ClassVar[int]
    TARGET_DATE_FIELD_NUMBER: _ClassVar[int]
    FROM_TS_FIELD_NUMBER: _ClassVar[int]
    TO_TS_FIELD_NUMBER: _ClassVar[int]
    request_id: str
    account_slug: str
    trigger: str
    target_date: str
    from_ts: str
    to_ts: str
    def __init__(self, request_id: _Optional[str] = ..., account_slug: _Optional[str] = ..., trigger: _Optional[str] = ..., target_date: _Optional[str] = ..., from_ts: _Optional[str] = ..., to_ts: _Optional[str] = ...) -> None: ...

class RunStageResponse(_message.Message):
    __slots__ = ("ok", "stage", "status", "message", "exit_code", "request_id", "account_id", "git_sha", "metrics_json")
    OK_FIELD_NUMBER: _ClassVar[int]
    STAGE_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    EXIT_CODE_FIELD_NUMBER: _ClassVar[int]
    REQUEST_ID_FIELD_NUMBER: _ClassVar[int]
    ACCOUNT_ID_FIELD_NUMBER: _ClassVar[int]
    GIT_SHA_FIELD_NUMBER: _ClassVar[int]
    METRICS_JSON_FIELD_NUMBER: _ClassVar[int]
    ok: bool
    stage: str
    status: str
    message: str
    exit_code: int
    request_id: str
    account_id: int
    git_sha: str
    metrics_json: str
    def __init__(self, ok: _Optional[bool] = ..., stage: _Optional[str] = ..., status: _Optional[str] = ..., message: _Optional[str] = ..., exit_code: _Optional[int] = ..., request_id: _Optional[str] = ..., account_id: _Optional[int] = ..., git_sha: _Optional[str] = ..., metrics_json: _Optional[str] = ...) -> None: ...

class VersionRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class VersionResponse(_message.Message):
    __slots__ = ("service", "git_sha", "package_version")
    SERVICE_FIELD_NUMBER: _ClassVar[int]
    GIT_SHA_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_VERSION_FIELD_NUMBER: _ClassVar[int]
    service: str
    git_sha: str
    package_version: str
    def __init__(self, service: _Optional[str] = ..., git_sha: _Optional[str] = ..., package_version: _Optional[str] = ...) -> None: ...
