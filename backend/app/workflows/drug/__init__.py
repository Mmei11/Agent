"""drug 药盒识别工作流插件。"""

from backend.app.workflows.drug.workflow import DRUG_WORKFLOW, run_drug

__all__ = ["DRUG_WORKFLOW", "run_drug"]
