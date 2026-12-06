"""Machine halt and service management effects."""

from cecli.helpers.approvals.effects import vocabulary as v
from cecli.helpers.approvals.effects.model import Effect
from cecli.helpers.approvals.effects.registry import handler


@handler("shutdown", "reboot", "halt", "poweroff")
def _halt(command, ctx):
    return [Effect(v.SYSTEM_HALT, command.name, attributes={"action": command.name})]


@handler("systemctl")
def _systemctl(command, ctx):
    args = [arg for arg in command.argv[1:] if not arg.startswith("-")]

    if not args:
        return []

    action = args[0]

    if action in {
        "poweroff",
        "reboot",
        "halt",
        "suspend",
        "hibernate",
        "rescue",
        "emergency",
    }:
        return [Effect(v.SYSTEM_HALT, command.name, attributes={"action": action})]

    if action == "isolate" and len(args) > 1 and args[1] in {"rescue.target", "emergency.target"}:
        return [Effect(v.SYSTEM_HALT, command.name, attributes={"action": "isolate"})]

    if action in {"enable", "link", "mask"}:
        return [Effect(v.SYSTEM_SERVICE, command.name, attributes={"action": action})]

    return []


@handler("init", "telinit")
def _init(command, ctx):
    if any(arg in {"0", "6"} for arg in command.argv[1:]):
        return [Effect(v.SYSTEM_HALT, command.name, attributes={"action": "runlevel"})]


@handler("hdparm")
def _hdparm(command, ctx):
    if any(
        arg.startswith("--security-erase") or arg.startswith("--security-erase-enhanced")
        for arg in command.argv[1:]
    ):
        return [Effect(v.DISK_ERASE, command.name, attributes={"action": "security-erase"})]

    return []


@handler("lvm", "lvremove", "vgremove")
def _lvm(command, ctx):
    args = [arg for arg in command.argv[1:] if not arg.startswith("-")]

    if command.name == "lvm" and args and args[0] in {"lvremove", "vgremove", "pvremove"}:
        return [Effect(v.DISK_ERASE, command.name, attributes={"action": args[0]})]

    if command.name in {"lvremove", "vgremove"}:
        return [Effect(v.DISK_ERASE, command.name, attributes={"action": command.name})]

    return []


@handler("zfs", "zpool")
def _zfs(command, ctx):
    args = [arg for arg in command.argv[1:] if not arg.startswith("-")]

    if not args:
        return []

    if command.name == "zpool" and args[0] == "destroy":
        return [Effect(v.DISK_ERASE, command.name, attributes={"action": "destroy"})]

    if command.name == "zfs" and args[0] == "destroy":
        return [Effect(v.DISK_ERASE, command.name, attributes={"action": "destroy"})]

    return []
