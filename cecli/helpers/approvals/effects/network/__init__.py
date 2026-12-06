"""Effect handlers for network transfer and remote-shell commands.

The engine treats a command piped into a shell as a flow-level concern; these
handlers only describe the network side effects of a single command.
"""

from cecli.helpers.approvals.effects.network.http import (
    CURL_DATA_FLAGS,
    CURL_LONG_VALUE_FLAGS,
    CURL_SHORT_VALUE_FLAGS,
    CURL_UPLOAD_FLAGS,
    WGET_LONG_VALUE_FLAGS,
    WGET_SHORT_VALUE_FLAGS,
    WGET_UPLOAD_FLAGS,
    curl,
    wget,
)
from cecli.helpers.approvals.effects.network.remote import (
    RSYNC_LONG_VALUE_FLAGS,
    RSYNC_SHORT_VALUE_FLAGS,
    SCP_SHORT_VALUE_FLAGS,
    SFTP_SHORT_VALUE_FLAGS,
    SSH_LONG_VALUE_FLAGS,
    SSH_SHORT_VALUE_FLAGS,
    TRANSFER_LONG_VALUE_FLAGS,
    rsync,
    scp,
    sftp,
    ssh,
)
from cecli.helpers.approvals.effects.network.sockets import (
    NC_LONG_VALUE_FLAGS,
    NC_REVERSE_FLAGS,
    NC_SHORT_VALUE_FLAGS,
    SOCAT_LONG_VALUE_FLAGS,
    SOCAT_SHORT_VALUE_FLAGS,
    nc,
    ncat,
    netcat,
    socat,
)

__all__ = [
    "CURL_DATA_FLAGS",
    "CURL_LONG_VALUE_FLAGS",
    "CURL_SHORT_VALUE_FLAGS",
    "CURL_UPLOAD_FLAGS",
    "NC_LONG_VALUE_FLAGS",
    "NC_REVERSE_FLAGS",
    "NC_SHORT_VALUE_FLAGS",
    "RSYNC_LONG_VALUE_FLAGS",
    "RSYNC_SHORT_VALUE_FLAGS",
    "SCP_SHORT_VALUE_FLAGS",
    "SFTP_SHORT_VALUE_FLAGS",
    "SOCAT_LONG_VALUE_FLAGS",
    "SOCAT_SHORT_VALUE_FLAGS",
    "SSH_LONG_VALUE_FLAGS",
    "SSH_SHORT_VALUE_FLAGS",
    "TRANSFER_LONG_VALUE_FLAGS",
    "WGET_LONG_VALUE_FLAGS",
    "WGET_SHORT_VALUE_FLAGS",
    "WGET_UPLOAD_FLAGS",
    "curl",
    "nc",
    "ncat",
    "netcat",
    "rsync",
    "scp",
    "sftp",
    "socat",
    "ssh",
    "wget",
]
