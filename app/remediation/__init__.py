"""自动化处置子系统。

与 ``app/workflows``（只读取证）严格分离：
- workflows 永不写生产，配置写错最坏是取证失败；
- remediation 有写能力，因此必须走 catalog → guards → decider → executor 全链路。
"""

from app.remediation.catalog import ActionCatalog, get_catalog, reset_catalog
from app.remediation.decider import DecisionInput, decide
from app.remediation.executor import RemediationError, RemediationExecutor
from app.remediation.guards import GUARDS, GuardContext, run_guards, worst_effect
from app.remediation.service import (
    RemediationConflict,
    RemediationDenied,
    RemediationService,
    get_remediation_service,
    reset_remediation_service,
)

__all__ = [
    "ActionCatalog",
    "DecisionInput",
    "GUARDS",
    "GuardContext",
    "RemediationConflict",
    "RemediationDenied",
    "RemediationError",
    "RemediationExecutor",
    "RemediationService",
    "decide",
    "get_catalog",
    "get_remediation_service",
    "reset_catalog",
    "reset_remediation_service",
    "run_guards",
    "worst_effect",
]
