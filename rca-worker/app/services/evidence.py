import hashlib
import json
import re
from uuid import uuid4

from app.schemas.models import EvidenceRecord, IncidentContext, utcnow

_SECRET_KEY = re.compile(
    r"authorization|password|passwd|secret|token|api.?key|cookie", re.I
)
_SECRET_TEXT = re.compile(
    r"(?i)(bearer\s+)[^\s,;\"']+|((?:token|password|secret|api[_-]?key)\s*[=:]\s*)[^\s,;\"']+"
)
_AUTH_TEXT = re.compile(r"(?im)\b((?:proxy-)?authorization\s*:\s*)[^\r\n]+")
_ASSIGNMENT = re.compile(
    r"""(?i)(["']?(?:password|passwd|secret|token|api[_-]?key|authorization|cookie)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;}]+)"""
)


def redact(value):
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if _SECRET_KEY.search(str(key)) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                return canonical(redact(json.loads(value)))
            except (ValueError, TypeError):
                pass
        value = _AUTH_TEXT.sub(lambda match: match.group(1) + "[REDACTED]", value)
        value = _ASSIGNMENT.sub(lambda match: match.group(1) + "[REDACTED]", value)
        return _SECRET_TEXT.sub(
            lambda match: (match.group(1) or match.group(2)) + "[REDACTED]", value
        )
    return value


def canonical(value) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


class EvidenceRegistry:
    def __init__(self, context: IncidentContext):
        self.context = context
        self.records: dict = {}

    def add(
        self, agent: str, endpoint: str, tool: str, arguments: dict, data: dict | list
    ) -> EvidenceRecord:
        safe = redact(data)
        observed = utcnow()
        windowed = all(
            moment.isoformat() in canonical(arguments)
            for moment in (self.context.window_start, self.context.window_end)
        )
        record = EvidenceRecord(
            id=uuid4(),
            rca_run_id=self.context.rca_run_id,
            observed_at=observed,
            source_agent=agent,
            source_endpoint=endpoint,
            tool_name=tool,
            scope=self.context.scope.model_copy(deep=True),
            time_window_start=self.context.window_start if windowed else observed,
            time_window_end=self.context.window_end if windowed else observed,
            structured_data=safe,
            metadata={
                "arguments": redact(arguments),
                "temporal_kind": "window" if windowed else "snapshot",
            },
            content_hash=hashlib.sha256(canonical(safe).encode()).hexdigest(),
        )
        self.records[record.id] = record
        return record

    def for_model(self) -> list[dict]:
        return [record.model_dump(mode="json") for record in self.records.values()]
