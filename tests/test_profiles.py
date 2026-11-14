"""指标组（Prometheus profile）：加载、target 主键、模板替换防注入。"""

from __future__ import annotations

from app.collectors.profiles import (
    MetricProfile,
    all_queries,
    find_query,
    get_profiles,
    reset_profiles,
    substitute,
)


def test_profiles_loaded():
    reset_profiles()
    profiles = get_profiles()
    names = {p.profile for p in profiles}
    assert {"node", "mysql"} <= names


def test_traditional_server_target_keys():
    profiles = {p.profile: p for p in get_profiles()}
    node = profiles["node"]
    # 传统服务器没有 pod 标签，必须用 instance 作为对象名
    assert node.target_keys[0] == "instance"
    assert node.label_of({"instance": "db-prod-01", "nodename": "db-prod-01"}) == "db-prod-01"
    assert node.label_of({"job": "node"}) == "unknown"


def test_find_query_by_metric():
    found = find_query("host_disk_used_ratio")
    assert found is not None
    profile, query = found
    assert profile.profile == "node"
    assert query.action_hint == "host.disk.cleanup"
    assert query.threshold["critical"] == 0.9


def test_all_queries_flat():
    pairs = all_queries()
    assert len(pairs) == 9
    assert all(isinstance(p, MetricProfile) for p, _ in pairs)


def test_substitute_blocks_promql_injection():
    safe = substitute('up{instance="{instance}"}', {"instance": "db-01"})
    assert safe == 'up{instance="db-01"}'
    # 引号 / 花括号必须被过滤，否则用户能闭合原有表达式再注入
    dirty = substitute('up{instance="{instance}"}', {"instance": 'x"} or vector(0)'})
    assert '"} or' not in dirty
    assert dirty.count('"') == 2
