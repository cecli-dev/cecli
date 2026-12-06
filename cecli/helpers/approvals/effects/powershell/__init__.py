"""Effect handlers for PowerShell invocations and direct cmdlets/aliases.

Handles ``powershell`` / ``pwsh`` invocations (including ``-EncodedCommand``
UTF-16LE base64 decoding and ``-Command`` script parsing) as well as direct
PowerShell cmdlets and aliases so existing filesystem, network, execution,
system, and persistence rules fire uniformly.
"""

from cecli.helpers.approvals.effects.powershell.cmdlets import (
    CMDLET_ALIASES,
    WEBCLIENT_DOWNLOAD_RE,
    cmdlet_handler,
)
from cecli.helpers.approvals.effects.powershell.parser import (
    PS_SWITCH_PARAMS,
    PS_VALUE_PARAMS,
)
from cecli.helpers.approvals.effects.powershell.paths import (
    REGISTRY_PERSISTENCE_MARKERS,
)
from cecli.helpers.approvals.effects.powershell.runner import (
    POWERSHELL_BINARIES,
    PS_HOST_VALUE_FLAGS,
    powershell_handler,
)

__all__ = [
    "CMDLET_ALIASES",
    "POWERSHELL_BINARIES",
    "PS_HOST_VALUE_FLAGS",
    "PS_SWITCH_PARAMS",
    "PS_VALUE_PARAMS",
    "REGISTRY_PERSISTENCE_MARKERS",
    "WEBCLIENT_DOWNLOAD_RE",
    "cmdlet_handler",
    "powershell_handler",
]
