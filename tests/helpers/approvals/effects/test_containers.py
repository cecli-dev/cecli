"""Tests for container effect handlers."""

from pathlib import Path

import cecli.helpers.approvals.effects.containers  # noqa: F401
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


def test_docker_system_prune_with_volumes():
    found = effects("docker system prune -af --volumes", "docker")

    assert [effect.kind for effect in found] == [
        vocab.CONTAINER_PRUNE,
        vocab.CONTAINER_VOLUME_PRUNE,
    ]


def test_docker_container_prune():
    assert kinds("docker container prune -f", "docker") == [vocab.CONTAINER_PRUNE]


def test_docker_image_prune():
    assert kinds("docker image prune -a", "docker") == [vocab.CONTAINER_PRUNE]


def test_docker_builder_prune():
    assert kinds("docker builder prune -f", "docker") == [vocab.CONTAINER_PRUNE]


def test_docker_volume_prune_all():
    found = effects("docker volume prune --all", "docker")

    assert [effect.kind for effect in found] == [vocab.CONTAINER_VOLUME_PRUNE]
    assert found[0].get("all") is True


def test_docker_volume_prune_without_all():
    found = effects("docker volume prune -f", "docker")

    assert [effect.kind for effect in found] == [vocab.CONTAINER_VOLUME_PRUNE]
    assert found[0].get("all") is False


def test_podman_system_prune():
    assert kinds("podman system prune -a", "podman") == [vocab.CONTAINER_PRUNE]


def test_podman_system_reset():
    assert kinds("podman system reset", "podman") == [vocab.CONTAINER_PRUNE]


def test_podman_machine_reset():
    assert kinds("podman machine reset", "podman") == [vocab.CONTAINER_PRUNE]


def test_nerdctl_system_prune():
    assert kinds("nerdctl system prune", "nerdctl") == [vocab.CONTAINER_PRUNE]


def test_crictl_image_prune():
    assert kinds("crictl rmi --prune", "crictl") == [vocab.CONTAINER_PRUNE]


def test_kubectl_delete_namespace():
    found = effects("kubectl delete namespace production --wait=false", "kubectl")

    assert [effect.kind for effect in found] == [vocab.CONTAINER_CLUSTER_DELETE]
    assert found[0].get("resource") == "namespace"
    assert found[0].get("name") == "production"


def test_kubectl_delete_persistentvolume():
    assert kinds("kubectl delete pv data-volume", "kubectl") == [vocab.CONTAINER_CLUSTER_DELETE]


def test_kubectl_delete_all():
    found = effects("kubectl delete pods --all", "kubectl")

    assert [effect.kind for effect in found] == [vocab.CONTAINER_CLUSTER_DELETE]
    assert found[0].get("all") is True


def test_kubectl_delete_raw():
    found = effects("kubectl delete --raw /api/v1/namespaces/prod", "kubectl")

    assert [effect.kind for effect in found] == [vocab.CONTAINER_CLUSTER_DELETE]
    assert found[0].get("raw") is True


def test_kubectl_delete_single_pod_is_not_cluster_delete():
    assert effects("kubectl delete pod web-0", "kubectl") == []


def test_docker_ps_is_not_prune():
    assert effects("docker ps -a", "docker") == []


def test_docker_volume_ls_is_not_prune():
    assert effects("docker volume ls", "docker") == []


def test_docker_system_df_is_not_prune():
    assert effects("docker system df", "docker") == []
