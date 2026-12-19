"""Ready-to-run cross-application workflow templates (lead to follow-up, overdue invoice recovery, support escalation, month-end payment
correction) on the kernel's governed writes, approvals, business keys and the person's own context. See ``spec.py`` for the definition
format, ``runner.py`` for how a run proceeds, ``docs/WORKFLOW_TEMPLATES.md`` for what each template does."""
from __future__ import annotations

from .runner import WorkflowError, WorkflowRunner
from .spec import Need, Plan, Stage, StepSpec, TemplateSpec
from .templates import TEMPLATES

__all__ = ["TEMPLATES", "Need", "Plan", "Stage", "StepSpec", "TemplateSpec", "WorkflowError", "WorkflowRunner"]
