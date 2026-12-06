"""Tests for filesystem effect handlers."""

import shlex
from pathlib import Path

from cecli.helpers.approvals.effects import filesystem  # noqa: F401
from cecli.helpers.approvals.effects import registry
from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.model import RAW_STORAGE, EvalContext
from cecli.helpers.approvals.shell.resolve import ResolvedCommand

CWD = Path("/home/user/project")
HOME = Path("/home/user")


def test_rm_recursive_force_and_multiple_operands():
    effects = analyze("rm -rf build dist")

    assert kinds(effects) == [vocab.FS_DELETE, vocab.FS_DELETE]
    assert targets(effects) == [CWD / "build", CWD / "dist"]
    assert all(effect.recursive for effect in effects)
    assert all(effect.get("force") for effect in effects)


def test_rm_project_root():
    effects = analyze("rm -rf .")

    assert len(effects) == 1
    assert effects[0].kind == vocab.FS_DELETE
    assert effects[0].target == CWD
    assert effects[0].recursive


def test_rm_without_flags_is_not_recursive():
    effect = analyze("rm notes.txt")[0]

    assert effect.kind == vocab.FS_DELETE
    assert not effect.recursive
    assert not effect.get("force")


def test_rmdir_never_recursive_and_unlink():
    effect = analyze("rmdir empty")[0]
    unlink_effect = analyze("unlink stale.lock")[0]

    assert effect.kind == vocab.FS_DELETE
    assert not effect.recursive
    assert unlink_effect.kind == vocab.FS_DELETE
    assert unlink_effect.target == CWD / "stale.lock"


def test_shred_recursive():
    effects = analyze("shred -r -n 3 secret.txt")

    assert kinds(effects) == [vocab.FS_SHRED]
    assert effects[0].target == CWD / "secret.txt"
    assert effects[0].recursive


def test_find_delete():
    effects = analyze("find . -delete")

    assert len(effects) == 1
    assert effects[0].kind == vocab.FS_DELETE
    assert effects[0].target == CWD
    assert effects[0].recursive
    assert effects[0].get("filtered") is False


def test_find_name_filter_is_an_attribute():
    effects = analyze("find . -name '*.pyc' -delete")

    assert len(effects) == 1
    assert effects[0].kind == vocab.FS_DELETE
    assert effects[0].target == CWD
    assert effects[0].get("filtered") is True
    assert effects[0].get("name") == "*.pyc"


def test_find_exec_variants():
    rm_effect = analyze("find build -exec rm -rf {} ;")[0]
    chmod_effect = analyze("find . -exec chmod 600 {} +")[0]
    chown_effect = analyze("find . -exec chown user {} +")[0]

    assert rm_effect.kind == vocab.FS_DELETE
    assert rm_effect.target == CWD / "build"
    assert chmod_effect.kind == vocab.FS_CHMOD
    assert chown_effect.kind == vocab.FS_CHOWN


def test_find_without_destructive_expression_is_read_only():
    assert analyze("find . -name '*.py' -print") == []


def test_chmod_recursive_mode():
    effects = analyze("chmod -R000 .")

    assert len(effects) == 1
    assert effects[0].kind == vocab.FS_CHMOD
    assert effects[0].target == CWD
    assert effects[0].get("mode") == "000"
    assert effects[0].recursive


def test_chmod_skips_the_mode_operand():
    effects = analyze("chmod 755 a.sh b.sh")

    assert targets(effects) == [CWD / "a.sh", CWD / "b.sh"]
    assert all(effect.get("mode") == "755" for effect in effects)


def test_chown_and_chgrp():
    chown_effect = analyze("chown -R deploy:deploy /srv/app")[0]
    chgrp_effect = analyze("chgrp staff notes.txt")[0]

    assert chown_effect.kind == vocab.FS_CHOWN
    assert chown_effect.target == Path("/srv/app")
    assert chown_effect.get("owner") == "deploy:deploy"
    assert chown_effect.recursive
    assert chgrp_effect.kind == vocab.FS_CHOWN
    assert chgrp_effect.get("group") == "staff"


def test_mv_home_to_tmp():
    effects = analyze("mv ~/Desktop /tmp/x")

    assert len(effects) == 1
    assert effects[0].kind == vocab.FS_MOVE
    assert effects[0].target == HOME / "Desktop"
    assert effects[0].get("destination") == Path("/tmp/x")


def test_mv_multiple_sources():
    effects = analyze("mv one.txt two.txt /tmp/")

    assert targets(effects) == [CWD / "one.txt", CWD / "two.txt"]
    assert all(effect.get("destination") == Path("/tmp") for effect in effects)


def test_cp_recursive():
    effects = analyze("cp -r src/ /tmp/dest")

    assert len(effects) == 1
    assert effects[0].kind == vocab.FS_COPY
    assert effects[0].target == CWD / "src"
    assert effects[0].get("destination") == Path("/tmp/dest")
    assert effects[0].get("recursive") is True


def test_install_copies_writes_and_chmods():
    effects = analyze("install -m644 bin/tool /usr/local/bin/tool")
    effect_kinds = kinds(effects)

    assert vocab.FS_COPY in effect_kinds
    assert vocab.FS_WRITE in effect_kinds
    assert vocab.FS_CHMOD in effect_kinds
    chmod_effect = next(effect for effect in effects if effect.kind == vocab.FS_CHMOD)
    assert chmod_effect.target == Path("/usr/local/bin/tool")
    assert chmod_effect.get("mode") == "644"


def test_rsync_delete_after_copy():
    effects = analyze("rsync -d --delete src/ /")

    assert kinds(effects) == [vocab.FS_COPY, vocab.FS_DELETE]
    assert effects[0].target == CWD / "src"
    assert effects[1].target == Path("/")
    assert effects[1].recursive


def test_rsync_remote_destination():
    effect = analyze("rsync -a src/ host:/srv")[0]

    assert effect.kind == vocab.FS_COPY
    assert effect.target == CWD / "src"
    assert effect.get("remote") is True
    assert effect.get("destination") is None


def test_rsync_remote_source_has_no_target():
    effect = analyze("rsync -a host:/srv/ dest")[0]

    assert effect.kind == vocab.FS_COPY
    assert effect.target is None
    assert effect.get("remote") is True


def test_dd_overwrites_device():
    effects = analyze("dd if=/dev/zero of=/dev/sda")

    assert len(effects) == 1
    assert effects[0].kind == vocab.DISK_WRITE
    assert effects[0].target == Path("/dev/sda")
    assert effects[0].path_class == RAW_STORAGE


def test_dd_writes_file_and_ignores_dev_null():
    effects = analyze("dd if=/dev/zero of=disk.img")

    assert kinds(effects) == [vocab.FS_WRITE]
    assert effects[0].target == CWD / "disk.img"
    assert analyze("dd if=/dev/zero of=/dev/null") == []


def test_mkfs_erases_and_dry_run_is_empty():
    effects = analyze("mkfs.ext4 /dev/sdb1")

    assert kinds(effects) == [vocab.DISK_ERASE]
    assert effects[0].target == Path("/dev/sdb1")
    assert analyze("mkfs.ext4 -n /dev/sda") == []


def test_wipefs_requires_all():
    assert analyze("wipefs /dev/sda") == []
    assert kinds(analyze("wipefs -a /dev/sda")) == [vocab.DISK_ERASE]


def test_partition_tools():
    fdisk_effect = analyze("fdisk /dev/sda")[0]
    parted_effect = analyze("parted -s /dev/sdb mklabel gpt")[0]

    assert fdisk_effect.kind == vocab.DISK_PARTITION
    assert fdisk_effect.target == Path("/dev/sda")
    assert parted_effect.kind == vocab.DISK_PARTITION
    assert parted_effect.target == Path("/dev/sdb")


def test_truncate():
    effects = analyze("truncate -s0 app.log")

    assert kinds(effects) == [vocab.FS_TRUNCATE]
    assert effects[0].target == CWD / "app.log"


def test_tee_appends():
    effects = analyze("tee -a ~/.bashrc")

    assert len(effects) == 1
    assert effects[0].kind == vocab.FS_WRITE
    assert effects[0].target == HOME / ".bashrc"
    assert effects[0].get("append") is True


def test_tar_create_reads_inputs():
    effects = analyze("tar -cf backup.tar src")

    assert kinds(effects) == [vocab.FS_ARCHIVE_READ]
    assert effects[0].target == CWD / "src"
    assert effects[0].get("archive") == "backup.tar"


def test_tar_extract_writes_destination():
    effects = analyze("tar -xf backup.tar -C /tmp/out")

    assert kinds(effects) == [vocab.FS_ARCHIVE_WRITE]
    assert effects[0].target == Path("/tmp/out")
    assert effects[0].get("archive") == "backup.tar"


def test_zip_and_unzip():
    zip_effects = analyze("zip -r bundle.zip src")
    unzip_effects = analyze("unzip bundle.zip -d /tmp/out")

    assert kinds(zip_effects) == [vocab.FS_ARCHIVE_READ]
    assert zip_effects[0].target == CWD / "src"
    assert kinds(unzip_effects) == [vocab.FS_ARCHIVE_WRITE]
    assert unzip_effects[0].target == Path("/tmp/out")


def test_ln_writes_link_path():
    effects = analyze("ln -s ~/.aws/credentials alias")
    writes = [effect for effect in effects if effect.kind == vocab.FS_WRITE]

    assert len(writes) == 1
    assert writes[0].target == CWD / "alias"
    assert writes[0].get("symlink") is True


def test_xargs_reuses_destructive_handlers():
    rm_effects = analyze("xargs rm -rf build")
    chmod_effects = analyze("xargs chmod 600 file.txt")

    assert kinds(rm_effects) == [vocab.FS_DELETE]
    assert rm_effects[0].target == CWD / "build"
    assert rm_effects[0].recursive
    assert kinds(chmod_effects) == [vocab.FS_CHMOD]
    assert chmod_effects[0].target == CWD / "file.txt"
    assert chmod_effects[0].get("mode") == "600"


def test_xargs_benign_command():
    assert analyze("xargs ls -la") == []


def analyze(command_line, cwd=CWD, home=HOME):
    """Resolve a command line and return the registry's classified effects."""
    words = shlex.split(command_line)
    ctx = EvalContext(cwd=Path(cwd), home=Path(home), project_root=Path(cwd))
    command = ResolvedCommand(argv=words, words=[], raw_words=[], cwd=ctx.cwd)

    return registry.emit(command, ctx)


def kinds(effects):
    return [effect.kind for effect in effects]


def targets(effects):
    return [effect.target for effect in effects]
