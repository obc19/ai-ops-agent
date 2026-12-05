"""主机纳管清单测试：配置写了就必须生效。

重点不是解析 YAML，而是**决策真的被清单改变**：
未登记不给自动、suggest_only 只给建议、actions_allow 之外直接拦、ssh 机器只出操作单。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.enums import Severity
from app.remediation import hosts as hosts_module
from app.remediation.catalog import get_catalog
from app.remediation.decider import DecisionInput, decide
from app.remediation.hosts import HostRegistry, HostSpec, load_hosts
from app.storage import get_store
from tests.factories import make_anomaly, make_report, persist

client = TestClient(app)
POD_PARAMS = {"namespace": "prod", "pod": "order-service-abc12"}


@pytest.fixture(autouse=True)
def _reset_hosts_cache():
    hosts_module.clear_cache()
    yield
    hosts_module.clear_cache()


def _write(path, text: str):
    path.write_text(text, encoding="utf-8")
    return path


def _alert(target: str, severity: Severity = Severity.P1):
    anomaly = make_anomaly(target, severity=severity)
    report = make_report(anomaly, confidence=0.95)
    return persist(get_store(), anomaly, report)


# ---------------------------------------------------------------- 解析
def test_missing_file_means_not_enforced(tmp_path):
    registry = load_hosts(tmp_path / "hosts.yaml")
    assert registry.managed is False
    assert registry.get("anything") is None
    # 未启用纳管时不应因"未登记"阻断任何东西
    assert registry.policy_for("anything", "k8s.pod.restart")["enforced"] is False


def test_parse_hosts(tmp_path):
    path = _write(
        tmp_path / "hosts.yaml",
        "hosts:\n"
        "  - instance: db-01\n"
        "    channel: agent\n"
        "    agent_url: https://10.0.0.5:9700\n"
        "    actions_allow: [host.disk.cleanup]\n"
        "  - instance: erp-02\n"
        "    channel: ssh\n"
        "    action_mode: suggest_only\n",
    )
    registry = load_hosts(path)
    assert registry.managed is True
    db = registry.get("db-01")
    assert db is not None and db.agent_url.endswith(":9700")
    assert db.allows("host.disk.cleanup") and not db.allows("host.unit.restart")
    assert registry.get("erp-02").suggest_only is True


def test_duplicate_instance_rejected(tmp_path):
    path = _write(
        tmp_path / "hosts.yaml",
        "hosts:\n  - instance: a\n  - instance: a\n",
    )
    with pytest.raises(ValueError, match="重复"):
        load_hosts(path)


def test_invalid_action_mode_rejected(tmp_path):
    path = _write(tmp_path / "hosts.yaml", "hosts:\n  - instance: a\n    action_mode: whatever\n")
    with pytest.raises(ValueError, match="action_mode"):
        load_hosts(path)


# ---------------------------------------------------------------- 决策接入
def _decide(host_policy: dict, action_id: str = "host.disk.cleanup", severity=Severity.P1):
    from app.config.settings import get_settings

    return decide(
        DecisionInput(
            settings=get_settings(),
            catalog=get_catalog(),
            action=get_catalog().get(action_id),
            severity=severity,
            host_policy=host_policy,
            provider_available=True,
            diff=[{"path": "x", "before": 1, "after": 2}],
        )
    )


def test_unregistered_host_only_gets_suggestion():
    policy = HostRegistry({}, managed=True).policy_for("unknown-01", "host.disk.cleanup")
    decision = _decide(policy)
    assert decision.kind.value == "suggest"
    assert "未在纳管清单" in decision.reasons[0]


def test_suggest_only_host_never_auto_executes():
    registry = HostRegistry(
        {"db-01": HostSpec(instance="db-01", action_mode="suggest_only")}, managed=True
    )
    decision = _decide(registry.policy_for("db-01", "host.disk.cleanup"))
    assert decision.kind.value == "suggest"
    assert "suggest_only" in decision.reasons[0]


def test_action_outside_allow_list_is_blocked():
    registry = HostRegistry(
        {"db-01": HostSpec(instance="db-01", actions_allow=["host.disk.cleanup"])},
        managed=True,
    )
    decision = _decide(registry.policy_for("db-01", "host.unit.restart"), "host.unit.restart")
    assert decision.kind.value == "blocked"
    assert "actions_allow" in decision.reasons[0]


def test_registered_host_and_allowed_action_passes_policy_gate():
    registry = HostRegistry({"db-01": HostSpec(instance="db-01")}, managed=True)
    decision = _decide(registry.policy_for("db-01", "host.disk.cleanup"))
    # 策略闸门应放行（后续是否自动由风险/置信度决定，这里不关心）
    policy_gate = next(g for g in decision.gates if g.gate == "环境与策略")
    assert policy_gate.effect in {"", "approval"}


# ---------------------------------------------------------------- 端到端：配置真的改变接口行为
def test_api_respects_hosts_yaml(tmp_path, monkeypatch):
    path = _write(
        tmp_path / "hosts.yaml",
        "hosts:\n"
        "  - instance: legacy-db\n"
        "    channel: agent\n"
        "    action_mode: suggest_only\n",
    )
    from app.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "remediation_hosts", str(path))
    hosts_module.clear_cache()

    alert = _alert("legacy-db")
    body = client.post(
        "/api/v1/remediation",
        json={"alert_id": alert.id, "action_id": "host.disk.cleanup",
              "params": {"instance": "legacy-db", "path": "/var/log"}},
    ).json()
    assert body["decision"] == "suggest"
    assert any("suggest_only" in r for r in body["reasons"])


def test_api_blocks_unmanaged_host_when_hosts_yaml_exists(tmp_path, monkeypatch):
    path = _write(tmp_path / "hosts.yaml", "hosts:\n  - instance: managed-01\n")
    from app.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "remediation_hosts", str(path))
    hosts_module.clear_cache()

    alert = _alert("orphan-02")
    body = client.post(
        "/api/v1/remediation",
        json={"alert_id": alert.id, "action_id": "host.disk.cleanup",
              "params": {"instance": "orphan-02", "path": "/var/log"}},
    ).json()
    assert body["decision"] == "suggest"
    assert any("未在纳管清单" in r for r in body["reasons"])


def test_ssh_only_host_degrades_to_operation_sheet(tmp_path, monkeypatch):
    path = _write(
        tmp_path / "hosts.yaml",
        "hosts:\n  - instance: erp-02\n    channel: ssh\n",
    )
    from app.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "remediation_hosts", str(path))
    hosts_module.clear_cache()

    alert = _alert("erp-02")
    body = client.post(
        "/api/v1/remediation",
        json={"alert_id": alert.id, "action_id": "host.disk.cleanup",
              "params": {"instance": "erp-02", "path": "/var/log"}},
    ).json()
    # 通道不可用 → 不可能是 auto；并且必须给出具体原因（不是笼统失败）
    assert body["decision"] in {"suggest", "approval", "blocked"}
    joined = " ".join(body["reasons"])
    assert "SSH" in joined or "操作单" in joined
