"""Database CLI handlers: psql, mysql, cockroach, sqlite3, redis-cli, mongosh."""

from typing import List

from cecli.helpers.approvals.effects.cloud.common import _sql_effects
from cecli.helpers.approvals.effects.model import Effect, EvalContext
from cecli.helpers.approvals.effects.registry import handler
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

PSQL_VALUE_FLAGS = (
    "--command",
    "--file",
    "--dbname",
    "--host",
    "--username",
    "--port",
    "--variable",
    "--set",
    "--output",
    "--log-file",
    "--field-separator",
    "--record-separator",
    "--table-attr",
    "--pset",
)
PSQL_SHORT_VALUE_FLAGS = frozenset("cfdhUpvoLFRTP")

MYSQL_VALUE_FLAGS = (
    "--execute",
    "--user",
    "--password",
    "--host",
    "--port",
    "--database",
    "--socket",
    "--default-character-set",
    "--protocol",
    "--ssl-ca",
    "--ssl-cert",
    "--ssl-key",
)
MYSQL_SHORT_VALUE_FLAGS = frozenset("euhpPDS")

COCKROACH_VALUE_FLAGS = (
    "--execute",
    "--url",
    "--host",
    "--port",
    "--database",
    "--user",
    "--format",
    "--file",
)
COCKROACH_SHORT_VALUE_FLAGS = frozenset("eduf")

SQLITE_VALUE_FLAGS = (
    "-cmd",
    "--cmd",
    "-init",
    "--init",
    "-separator",
    "-nullvalue",
    "-newline",
)

REDIS_VALUE_FLAGS = (
    "--host",
    "--port",
    "--pass",
    "--user",
    "--uri",
    "--db",
    "--socket",
    "--repeat",
    "--interval",
    "--timeout",
    "--tls-ca-cert",
    "--tls-cert",
    "--tls-key",
)
REDIS_SHORT_VALUE_FLAGS = frozenset("hpausnrit")

MONGOSH_VALUE_FLAGS = (
    "--host",
    "--port",
    "--username",
    "--password",
    "--authenticationDatabase",
    "--eval",
    "--file",
    "--db",
    "--tlsCAFile",
)
MONGOSH_SHORT_VALUE_FLAGS = frozenset("upef")


@handler("psql")
def psql(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe destructive SQL sent through psql."""
    return _sql_effects(command, PSQL_VALUE_FLAGS, PSQL_SHORT_VALUE_FLAGS)


@handler("mysql")
def mysql(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe destructive SQL sent through mysql."""
    return _sql_effects(command, MYSQL_VALUE_FLAGS, MYSQL_SHORT_VALUE_FLAGS)


@handler("cockroach")
def cockroach(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe destructive SQL sent through cockroach."""
    return _sql_effects(command, COCKROACH_VALUE_FLAGS, COCKROACH_SHORT_VALUE_FLAGS)


@handler("sqlite3")
def sqlite3(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe destructive SQL sent through sqlite3."""
    return _sql_effects(command, SQLITE_VALUE_FLAGS)


@handler("redis-cli")
def redis_cli(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe Redis FLUSHALL/FLUSHDB database wipes."""
    return _sql_effects(command, REDIS_VALUE_FLAGS, REDIS_SHORT_VALUE_FLAGS)


@handler("mongosh")
def mongosh(command: ResolvedCommand, ctx: EvalContext) -> List[Effect]:
    """Describe MongoDB database drops and collection-wide deletes."""
    return _sql_effects(command, MONGOSH_VALUE_FLAGS, MONGOSH_SHORT_VALUE_FLAGS)
