from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ScenarioExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario_id: int = Field(gt=0)
    target_scope: Literal["service", "application"] = "service"
    service_name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    duration_seconds: int = Field(default=30, ge=5, le=300)
    parameters: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_target_scope(self):
        if self.target_scope == "application" and self.service_name is not None:
            raise ValueError("service_name must be omitted for application scope.")
        return self
