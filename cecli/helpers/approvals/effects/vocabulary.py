"""Effect kind vocabulary shared by command handlers and rules.

Keep this module dependency-free: workers import these constants rather than
string literals so rule evaluation stays consistent.
"""

# Filesystem
FS_DELETE = "fs.delete"
FS_WRITE = "fs.write"
FS_CHMOD = "fs.chmod"
FS_CHOWN = "fs.chown"
FS_MOVE = "fs.move"
FS_COPY = "fs.copy"
FS_SHRED = "fs.shred"
FS_TRUNCATE = "fs.truncate"
FS_ARCHIVE_READ = "fs.archive_read"
FS_ARCHIVE_WRITE = "fs.archive_write"

# Disks and machines
DISK_WRITE = "disk.write"
DISK_ERASE = "disk.erase"
DISK_PARTITION = "disk.partition"
SYSTEM_HALT = "system.halt"
SYSTEM_SERVICE = "system.service"

# Git and remote state
GIT_DISCARD = "git.discard"
GIT_HISTORY_DESTROY = "git.history_destroy"
GIT_HISTORY_REWRITE = "git.history_rewrite"
GIT_REF_DELETE = "git.ref_delete"
GIT_CLEAN = "git.clean"
GIT_STASH_DELETE = "git.stash_delete"
GIT_METADATA_WRITE = "git.metadata_write"
GIT_FORCE_PUSH = "git.force_push"
GIT_CONFIG_WRITE = "git.config_write"
GIT_HOOK_WRITE = "git.hook_write"

REMOTE_REPO_DELETE = "remote.repo_delete"
REMOTE_PACKAGE_PUBLISH = "remote.package_publish"
REMOTE_PACKAGE_UNPUBLISH = "remote.package_unpublish"
REMOTE_REF_DELETE = "remote.ref_delete"
REMOTE_PROTECTED_PUSH = "remote.protected_push"
REMOTE_HOSTED_DELETE = "remote.hosted_delete"
REMOTE_CLOUD_DELETE = "remote.cloud_delete"
REMOTE_VAULT_DELETE = "remote.vault_delete"
REMOTE_VAULT_DELETE_RECOVERABLE = "remote.vault_delete_recoverable"

# Containers
CONTAINER_PRUNE = "container.prune"
CONTAINER_VOLUME_PRUNE = "container.volume_prune"
CONTAINER_CLUSTER_DELETE = "container.cluster_delete"

# Secrets and data movement
SECRET_READ_ENV = "secret.read_env"
SECRET_READ_KEY = "secret.read_key"
SECRET_READ_VAULT = "secret.read_vault"
SECRET_READ_TOKEN = "secret.read_token"
NETWORK_DOWNLOAD = "network.download"
NETWORK_UPLOAD = "network.upload"
NETWORK_REQUEST = "network.request"
NETWORK_REVERSE_SHELL = "network.reverse_shell"

# Execution and persistence
EXEC_SHELL_RUN = "exec.shell_run"
EXEC_DECODE_PAYLOAD = "exec.decode_payload"
EXEC_INTERPRETER_RUN = "exec.interpreter_run"
PERSIST_AUTH_WRITE = "persistence.auth_write"
PERSIST_STARTUP_WRITE = "persistence.startup_write"
PERSIST_SETUID = "persistence.setuid"
PERSIST_PROFILE_WRITE = "persistence.profile_write"
PERSIST_SHADOW_COMMAND = "persistence.shadow_command"
