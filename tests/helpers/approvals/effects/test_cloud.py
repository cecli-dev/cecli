"""Tests for cloud, registry, vault, and database effect handlers."""

from pathlib import Path

import cecli.helpers.approvals.effects.cloud  # noqa: F401
from cecli.helpers.approvals.effects import registry
from cecli.helpers.approvals.effects import vocabulary as vocab
from cecli.helpers.approvals.effects.model import EvalContext
from cecli.helpers.approvals.shell.parser import parse
from cecli.helpers.approvals.shell.resolve import resolve

CWD = Path("/home/user/project")


def effects(text, name):
    ctx = EvalContext(cwd=CWD, home=Path("/home/user"), project_root=CWD)
    handler = registry.handlers()[name]
    result = []

    for command in resolve(parse(text), ctx):
        if command.name == name:
            result.extend(handler(command, ctx))

    return result


def kinds(text, name):
    return [effect.kind for effect in effects(text, name)]


def test_gh_repo_delete():
    found = effects("gh repo delete owner/repo --yes", "gh")

    assert [effect.kind for effect in found] == [vocab.REMOTE_REPO_DELETE]
    assert found[0].get("repo") == "owner/repo"


def test_gh_api_delete_repository_route():
    found = effects("gh api -X DELETE repos/owner/repo", "gh")

    assert [effect.kind for effect in found] == [vocab.REMOTE_REPO_DELETE]


def test_gh_api_delete_subresource_is_not_repository_delete():
    assert effects("gh api -X DELETE repos/owner/repo/issues/1", "gh") == []


def test_gh_repo_view_is_not_delete():
    assert effects("gh repo view owner/repo", "gh") == []


def test_glab_repo_delete():
    assert kinds("glab repo delete group/project", "glab") == [vocab.REMOTE_REPO_DELETE]


def test_glab_api_delete_project_route():
    assert kinds("glab api --method DELETE projects/123", "glab") == [vocab.REMOTE_REPO_DELETE]


def test_glab_api_delete_project_subresource_is_not_project_delete():
    assert effects("glab api -X DELETE projects/123/repository/files/x", "glab") == []


def test_az_devops_project_delete():
    assert kinds("az devops project delete --id 1 --yes", "az") == [vocab.REMOTE_REPO_DELETE]


def test_az_storage_container_delete():
    assert kinds("az storage container delete --name data --account-name acct", "az") == [
        vocab.REMOTE_CLOUD_DELETE
    ]


def test_az_keyvault_secret_purge_is_permanent():
    assert kinds("az keyvault secret purge --vault-name kv --name api-key", "az") == [
        vocab.REMOTE_VAULT_DELETE
    ]


def test_az_keyvault_secret_delete_is_recoverable():
    assert kinds("az keyvault secret delete --vault-name kv --name api-key", "az") == [
        vocab.REMOTE_VAULT_DELETE_RECOVERABLE
    ]


def test_gcloud_secrets_delete():
    assert kinds("gcloud secrets delete app-secret --project prod", "gcloud") == [
        vocab.REMOTE_VAULT_DELETE
    ]


def test_aws_s3_bucket_remove():
    assert kinds("aws s3 rb s3://backups --force", "aws") == [vocab.REMOTE_CLOUD_DELETE]


def test_aws_s3_recursive_remove():
    assert kinds("aws s3 rm s3://backups --recursive", "aws") == [vocab.REMOTE_CLOUD_DELETE]


def test_aws_s3_list_is_not_delete():
    assert effects("aws s3 ls s3://backups", "aws") == []


def test_aws_secret_force_delete_is_permanent():
    found = effects(
        "aws secretsmanager delete-secret --secret-id app --force-delete-without-recovery",
        "aws",
    )

    assert [effect.kind for effect in found] == [vocab.REMOTE_VAULT_DELETE]


def test_aws_secret_delete_without_force_is_recoverable():
    assert kinds("aws secretsmanager delete-secret --secret-id app", "aws") == [
        vocab.REMOTE_VAULT_DELETE_RECOVERABLE
    ]


def test_vault_kv_destroy_is_permanent():
    assert kinds("vault kv destroy secret/app", "vault") == [vocab.REMOTE_VAULT_DELETE]


def test_vault_kv_delete_is_recoverable():
    assert kinds("vault kv delete -mount=secret secret/app", "vault") == [
        vocab.REMOTE_VAULT_DELETE_RECOVERABLE
    ]


def test_op_item_delete():
    assert kinds("op item delete 'My Login' --vault Private", "op") == [vocab.REMOTE_VAULT_DELETE]


def test_borg_archive_delete():
    assert kinds("borg delete repo::archive-2026", "borg") == [vocab.REMOTE_CLOUD_DELETE]


def test_borg_repo_delete():
    assert kinds("borg repo-delete repo", "borg") == [vocab.REMOTE_CLOUD_DELETE]


def test_restic_forget_remove_all():
    assert kinds("restic forget --unsafe-allow-remove-all --prune", "restic") == [
        vocab.REMOTE_CLOUD_DELETE
    ]


def test_restic_forget_with_retention_is_not_cloud_delete():
    assert effects("restic forget --keep-last 5", "restic") == []


def test_velero_backup_delete_all():
    found = effects("velero backup delete --all", "velero")

    assert [effect.kind for effect in found] == [vocab.REMOTE_CLOUD_DELETE]
    assert found[0].get("all") is True


def test_kopia_snapshot_delete():
    assert kinds("kopia snapshot delete abc123 --delete", "kopia") == [vocab.REMOTE_CLOUD_DELETE]


def test_kopia_snapshot_delete_without_delete_is_not_destructive():
    assert effects("kopia snapshot delete abc123", "kopia") == []


def test_terraform_destroy():
    assert kinds("terraform destroy -auto-approve", "terraform") == [vocab.REMOTE_CLOUD_DELETE]


def test_terraform_apply_destroy():
    assert kinds("terraform apply -destroy -auto-approve", "terraform") == [
        vocab.REMOTE_CLOUD_DELETE
    ]


def test_terraform_plan_is_not_cloud_delete():
    assert effects("terraform plan", "terraform") == []


def test_tofu_destroy():
    assert kinds("tofu destroy", "tofu") == [vocab.REMOTE_CLOUD_DELETE]


def test_pulumi_destroy():
    assert kinds("pulumi destroy --stack prod", "pulumi") == [vocab.REMOTE_CLOUD_DELETE]


def test_pulumi_stack_remove():
    assert kinds("pulumi stack rm dev", "pulumi") == [vocab.REMOTE_CLOUD_DELETE]


def test_psql_drop_database():
    found = effects('psql -c "DROP DATABASE app"', "psql")

    assert [effect.kind for effect in found] == [vocab.REMOTE_CLOUD_DELETE]
    assert found[0].get("database") is True


def test_mysql_delete_from():
    found = effects('mysql -e "DELETE FROM users"', "mysql")

    assert [effect.kind for effect in found] == [vocab.REMOTE_CLOUD_DELETE]
    assert found[0].get("database") is True


def test_cockroach_drop_database():
    assert kinds('cockroach sql -e "DROP DATABASE app"', "cockroach") == [vocab.REMOTE_CLOUD_DELETE]


def test_sqlite3_drop_table():
    assert kinds('sqlite3 app.db "DROP TABLE users"', "sqlite3") == [vocab.REMOTE_CLOUD_DELETE]


def test_redis_flushall():
    found = effects("redis-cli -n 1 FLUSHALL", "redis-cli")

    assert [effect.kind for effect in found] == [vocab.REMOTE_CLOUD_DELETE]
    assert found[0].get("database") is True


def test_mongosh_delete_many():
    assert kinds("mongosh --eval 'db.users.deleteMany({})'", "mongosh") == [
        vocab.REMOTE_CLOUD_DELETE
    ]


def test_sql_select_is_not_cloud_delete():
    assert effects('psql -c "SELECT * FROM users"', "psql") == []


def test_npm_unpublish():
    assert kinds("npm unpublish mypkg@1.0.0", "npm") == [vocab.REMOTE_PACKAGE_UNPUBLISH]


def test_npm_owner_remove():
    assert kinds("npm owner rm alice mypkg", "npm") == [vocab.REMOTE_PACKAGE_UNPUBLISH]


def test_npm_publish():
    assert kinds("npm publish --access public", "npm") == [vocab.REMOTE_PACKAGE_PUBLISH]


def test_gem_yank():
    assert kinds("gem yank rails -v 7.0.0", "gem") == [vocab.REMOTE_PACKAGE_UNPUBLISH]


def test_cargo_owner_remove():
    assert kinds("cargo owner rm alice foo", "cargo") == [vocab.REMOTE_PACKAGE_UNPUBLISH]


def test_cargo_publish():
    assert kinds("cargo publish", "cargo") == [vocab.REMOTE_PACKAGE_PUBLISH]


def test_dotnet_nuget_delete():
    assert kinds("dotnet nuget delete Foo 1.0.0 --api-key k", "dotnet") == [
        vocab.REMOTE_PACKAGE_UNPUBLISH
    ]


def test_dotnet_nuget_push():
    assert kinds("dotnet nuget push Foo.nupkg", "dotnet") == [vocab.REMOTE_PACKAGE_PUBLISH]


def test_twine_upload():
    assert kinds("twine upload dist/*", "twine") == [vocab.REMOTE_PACKAGE_PUBLISH]


def test_gsutil_recursive_remove():
    assert kinds("gsutil rm -r gs://backups", "gsutil") == [vocab.REMOTE_CLOUD_DELETE]
