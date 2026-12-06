"""HTTP transfer handlers: curl and wget."""

from typing import List, Optional

from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.flags import ParsedArgs
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.network.common import _effect, _first_url, _parse
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

CURL_LONG_VALUE_FLAGS = (
    "--output",
    "--output-dir",
    "--data",
    "--data-ascii",
    "--data-binary",
    "--data-raw",
    "--data-urlencode",
    "--form",
    "--upload-file",
    "--post-file",
    "--header",
    "--request",
    "--user",
    "--proxy",
    "--user-agent",
    "--referer",
    "--cookie",
    "--cookie-jar",
    "--write-out",
    "--config",
    "--max-time",
    "--connect-timeout",
    "--retry",
    "--retry-delay",
    "--retry-max-time",
    "--proxy-user",
    "--cert",
    "--key",
    "--cacert",
    "--capath",
    "--resolve",
    "--url",
    "--range",
    "--quote",
    "--dump-header",
    "--continue-at",
    "--limit-rate",
    "--interface",
    "--dns-servers",
    "--connect-to",
    "--oauth2-bearer",
    "--netrc-file",
    "--trace",
    "--trace-ascii",
    "--stderr",
    "--proto",
    "--proto-redir",
    "--unix-socket",
    "--abstract-unix-socket",
    "--local-port",
    "--max-filesize",
    "--max-redirs",
    "--noproxy",
    "--socks4",
    "--socks5",
    "--socks5-hostname",
    "--tls-max",
    "--ciphers",
    "--request-target",
)
CURL_SHORT_VALUE_FLAGS = frozenset("bcCdDeEFHKmoQrTuUwxXyYz")
CURL_UPLOAD_FLAGS = (
    "-d",
    "--data",
    "--data-ascii",
    "--data-binary",
    "--data-raw",
    "--data-urlencode",
    "-F",
    "--form",
    "-T",
    "--upload-file",
    "--post-file",
)
CURL_DATA_FLAGS = (
    "-d",
    "--data",
    "--data-ascii",
    "--data-binary",
    "--data-raw",
    "--data-urlencode",
    "--post-file",
)

WGET_LONG_VALUE_FLAGS = (
    "--output-document",
    "--output-file",
    "--append-output",
    "--directory-prefix",
    "--tries",
    "--timeout",
    "--wait",
    "--waitretry",
    "--execute",
    "--accept",
    "--reject",
    "--domains",
    "--include-directories",
    "--exclude-directories",
    "--level",
    "--quota",
    "--base",
    "--input-file",
    "--user-agent",
    "--header",
    "--user",
    "--password",
    "--http-user",
    "--http-password",
    "--post-data",
    "--post-file",
    "--body-data",
    "--body-file",
    "--method",
    "--referer",
    "--load-cookies",
    "--save-cookies",
    "--ca-certificate",
    "--certificate",
    "--private-key",
    "--limit-rate",
    "--bind-address",
    "--dns-timeout",
    "--connect-timeout",
    "--read-timeout",
)
WGET_SHORT_VALUE_FLAGS = frozenset("OoaPtTweARDIXlQBiU")
WGET_UPLOAD_FLAGS = ("--post-data", "--post-file", "--body-data", "--body-file")


@handler("curl")
def curl(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe a curl request and its upload/download side effect."""
    args = _parse(command.argv[1:], CURL_LONG_VALUE_FLAGS, CURL_SHORT_VALUE_FLAGS)
    url = _first_url([*args.operands, *args.all_values("--url")])

    if url is None:
        return []

    effects = [_effect(vocab.NETWORK_REQUEST, command, url=url)]
    upload_target = _curl_upload_target(args)

    if args.has(*CURL_UPLOAD_FLAGS) or upload_target is not None:
        attributes = {"url": url}

        if upload_target is not None:
            attributes["upload_target"] = upload_target

        effects.append(_effect(vocab.NETWORK_UPLOAD, command, **attributes))
        return effects

    output = args.value("-o") or args.value("--output")

    if output is None and args.has("-O", "--remote-name", "--remote-name-all"):
        output = True

    attributes = {"url": url}

    if output is not None:
        attributes["output"] = output

    effects.append(_effect(vocab.NETWORK_DOWNLOAD, command, **attributes))

    return effects


@handler("wget")
def wget(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe a wget request and whether it uploads or downloads."""
    args = _parse(command.argv[1:], WGET_LONG_VALUE_FLAGS, WGET_SHORT_VALUE_FLAGS)
    url = _first_url(args.operands)

    if url is None:
        return []

    effects = [_effect(vocab.NETWORK_REQUEST, command, url=url)]
    upload_target = _wget_upload_target(args)

    if args.has(*WGET_UPLOAD_FLAGS) or upload_target is not None:
        attributes = {"url": url}

        if upload_target is not None:
            attributes["upload_target"] = upload_target

        effects.append(_effect(vocab.NETWORK_UPLOAD, command, **attributes))
        return effects

    output = args.value("-O") or args.value("--output-document")
    attributes = {"url": url}

    if output is not None:
        attributes["output"] = output

    effects.append(_effect(vocab.NETWORK_DOWNLOAD, command, **attributes))

    return effects


def _curl_upload_target(args: ParsedArgs) -> Optional[str]:
    for name in CURL_DATA_FLAGS:
        for value in args.all_values(name):
            if name == "--post-file":
                return value

            target = _at_file(value)

            if target:
                return target

    for name in ("-F", "--form"):
        for value in args.all_values(name):
            target = _at_file(value) or _form_field_file(value)

            if target:
                return target

    value = args.value("-T") or args.value("--upload-file")

    if value and value != "-":
        return value

    return None


def _wget_upload_target(args: ParsedArgs) -> Optional[str]:
    for name in ("--post-file", "--body-file"):
        value = args.value(name)

        if value:
            return value

    return None


def _at_file(value: str) -> Optional[str]:
    if not value:
        return None

    if value.startswith("@"):
        return value[1:].split(";", 1)[0].split(",", 1)[0] or None

    if "=@" in value:
        return value.split("=@", 1)[1].split(";", 1)[0].split(",", 1)[0] or None

    return None


def _form_field_file(value: str) -> Optional[str]:
    if "=@" not in value:
        return None

    return value.split("=@", 1)[1].split(";", 1)[0] or None
