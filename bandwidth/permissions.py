"""Business grants available to User accounts; account management stays Admin-only."""

from typing import Literal

Permission = Literal[
    "read",
    "policies.create",
    "policies.update",
    "policies.delete",
    "default_plan.create",
    "default_plan.update",
    "default_plan.delete",
    "subscribers.create",
    "subscribers.delete",
    "assignments.update",
    "usage.reset",
    "enforcement.reconcile",
    "accounting.submit",
]

PERMISSION_OPTIONS = [
    {
        "code": "read",
        "label": "Read dashboard",
        "description": "View policies, subscribers, usage, status, and change history.",
    },
    {
        "code": "policies.create",
        "label": "Create policies",
        "description": "Add quota policies to the library.",
    },
    {
        "code": "policies.update",
        "label": "Edit policies",
        "description": "Update shared quota policies for assigned subscribers.",
    },
    {
        "code": "policies.delete",
        "label": "Remove policies",
        "description": "Remove quota policies from the library. Removing an assigned policy also requires assignment access.",
    },
    {
        "code": "default_plan.create",
        "label": "Create default plan",
        "description": "Choose or create the onboarding default when none is configured.",
    },
    {
        "code": "default_plan.update",
        "label": "Edit default plan",
        "description": "Edit the default policy for assigned subscribers or select a different default for new subscribers.",
    },
    {
        "code": "default_plan.delete",
        "label": "Remove default plan",
        "description": "Stop automatic onboarding while retaining historical records.",
    },
    {
        "code": "subscribers.create",
        "label": "Add subscribers",
        "description": "Register accounting identities; an enabled default is assigned automatically.",
    },
    {
        "code": "subscribers.delete",
        "label": "Delete manually added subscribers",
        "description": "Remove manual subscribers and clear their managed quota restrictions while retaining usage history.",
    },
    {
        "code": "assignments.update",
        "label": "Assign subscriber policies",
        "description": "Change individual policy assignments and their enabled status.",
    },
    {
        "code": "usage.reset",
        "label": "Reset subscriber usage",
        "description": "Grant a fresh allowance with an audited reason.",
    },
    {
        "code": "enforcement.reconcile",
        "label": "Reconcile enforcement",
        "description": "Queue another enforcement attempt.",
    },
    {
        "code": "accounting.submit",
        "label": "Submit mock accounting",
        "description": "Submit simulation records when mock accounting is enabled.",
    },
]
ALL_PERMISSIONS = [option["code"] for option in PERMISSION_OPTIONS]
