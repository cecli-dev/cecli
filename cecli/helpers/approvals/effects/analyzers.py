"""Import every effect module so their handlers register."""

from cecli.helpers.approvals.effects import (  # noqa: F401
    cloud,
    containers,
    filesystem,
    git,
    interpreters,
    network,
    powershell,
    secrets,
    system,
)
