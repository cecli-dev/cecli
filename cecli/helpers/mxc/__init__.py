"""Microsoft Execution Container (MXC) integration for the Shell tool.

MXC is optional: when ``security-config.mxc`` is absent or disabled, every
helper here is a no-op and no executor lookup happens. When enabled, cecli
wraps non-interactive shell commands in the OS-appropriate MXC executor and
applies the request's filesystem policy to ``ReadFile``/``WriteFile``.
"""

from . import (  # noqa: F401
    bootstrap,
    command,
    config,
    executor,
    filesystem,
    request,
    util,
)
from .command import (
    cleanup_request_file,
    take_request_file,
    validate_mxc_config,
    wrap_command,
    wrap_command_with_request,
)
from .config import MxcConfig, load_security_config, parse_mxc_config
from .errors import MxcError
from .executor import executor_error
from .executor import find_executor as _find_executor  # noqa: F401
from .executor import shell_command_line as _shell_command_line  # noqa: F401
from .filesystem import check_read, check_write
from .request import Runtime as _Runtime  # noqa: F401
from .request import inject_command as _inject_command  # noqa: F401
from .request import substitute_root as _substitute_root  # noqa: F401

__all__ = [
    "MxcConfig",
    "MxcError",
    "bootstrap",
    "check_read",
    "check_write",
    "cleanup_request_file",
    "executor_error",
    "load_security_config",
    "parse_mxc_config",
    "take_request_file",
    "validate_mxc_config",
    "wrap_command",
    "wrap_command_with_request",
]
