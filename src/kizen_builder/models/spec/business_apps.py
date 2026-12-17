"""One asset to link to, or unlink from, a business app."""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, model_validator

from kizen_builder.utils import is_uuid

AppAssetType = Literal[
    "object",
    "activity",
    "automation",
    "dashboard",
    "homepage",
    "chart-group",
    "form",
    "survey",
    "smart-connector",
    "secret",
    "role",
    "permission-group",
    "filter-group",
    "toolbar-template",
    "email-template",
    "business-variable",
    "team-member-field",
]
APP_ASSET_TYPES: tuple[str, ...] = get_args(AppAssetType)


class AppAssetRef(BaseModel):
    """``asset`` is an api_name, a UUID, or (for a role, permission group,
    filter group, toolbar template or email template) a name. A filter group
    given by name needs ``object``, the api_name of the object it belongs to."""

    model_config = ConfigDict(extra="forbid")

    type: AppAssetType
    asset: str
    object: str | None = None

    @model_validator(mode="after")
    def _object_only_for_filter_groups(self) -> AppAssetRef:
        if self.type != "filter-group":
            if self.object is not None:
                raise ValueError("`object` applies only to a filter-group")
        elif self.object is None and not is_uuid(self.asset):
            raise ValueError(
                "a filter-group given by name needs `object` (the api_name of "
                "its object), or give its UUID"
            )
        return self
