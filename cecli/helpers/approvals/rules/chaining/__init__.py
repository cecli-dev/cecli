"""Cross-command dataflow, taint tracking, and obfuscated execution rules."""

from typing import List

from cecli.helpers.approvals.effects.model import Finding
from cecli.helpers.approvals.rules.chaining.archives import (
    ARCHIVE_SUFFIXES,
    PYTHON_UNPACK_RE,
)
from cecli.helpers.approvals.rules.chaining.common import (
    COMPROMISE_CATEGORY,
    FILE_PROPAGATORS,
    REMOTE_CATEGORY,
)
from cecli.helpers.approvals.rules.chaining.exfiltration import (
    CURL_UPLOAD_FLAGS,
    FILE_READERS,
    GREP_COMMANDS,
    MAIL_SINKS,
    NETCAT_SINKS,
    REMOTE_COPY_SINKS,
    SECRET_GREP_MARKERS,
    SECRET_VAR_MARKERS,
    SENSITIVE_PATH_MARKERS,
    secret_exfiltration_findings,
)
from cecli.helpers.approvals.rules.chaining.obfuscation import (
    BASE64_RE,
    DECODE_SUB_PATTERNS,
    FOR_SOURCE_PATTERNS,
    INVISIBLE_CHARS,
    OBFUSCATOR_COMMANDS,
    PARAM_OP_RE,
    POWERSHELL_COMMANDS,
    POWERSHELL_ENC_FLAGS,
    hidden_payload_findings,
)
from cecli.helpers.approvals.rules.chaining.remote_exec import (
    DB_INTERPRETERS,
    DOWNLOAD_COMMANDS,
    EXEC_INTERPRETERS,
    PKG_EXEC_SUBCOMMANDS,
    PKG_MANAGERS,
    PYTHON_DOWNLOAD_RE,
    PYTHON_EXEC_RE,
    PYTHON_URLRETRIEVE_RE,
    SCRIPT_INTERPRETERS,
    SHELL_INTERPRETERS,
    remote_payload_findings,
)


def evaluate(commands, effects, pipelines, ctx):
    """Evaluate cross-command dataflow, exfiltration, and obfuscation rules."""
    findings: List[Finding] = []
    findings.extend(remote_payload_findings(commands, ctx))
    findings.extend(secret_exfiltration_findings(commands, ctx))
    findings.extend(hidden_payload_findings(commands, ctx))

    return findings


__all__ = [
    "ARCHIVE_SUFFIXES",
    "BASE64_RE",
    "COMPROMISE_CATEGORY",
    "CURL_UPLOAD_FLAGS",
    "DB_INTERPRETERS",
    "DECODE_SUB_PATTERNS",
    "DOWNLOAD_COMMANDS",
    "EXEC_INTERPRETERS",
    "FILE_PROPAGATORS",
    "FILE_READERS",
    "FOR_SOURCE_PATTERNS",
    "GREP_COMMANDS",
    "INVISIBLE_CHARS",
    "MAIL_SINKS",
    "NETCAT_SINKS",
    "OBFUSCATOR_COMMANDS",
    "PARAM_OP_RE",
    "PKG_EXEC_SUBCOMMANDS",
    "PKG_MANAGERS",
    "POWERSHELL_COMMANDS",
    "POWERSHELL_ENC_FLAGS",
    "PYTHON_DOWNLOAD_RE",
    "PYTHON_EXEC_RE",
    "PYTHON_UNPACK_RE",
    "PYTHON_URLRETRIEVE_RE",
    "REMOTE_CATEGORY",
    "REMOTE_COPY_SINKS",
    "SCRIPT_INTERPRETERS",
    "SECRET_GREP_MARKERS",
    "SECRET_VAR_MARKERS",
    "SENSITIVE_PATH_MARKERS",
    "SHELL_INTERPRETERS",
    "evaluate",
]
