"""The browser supplies references, never authoritative facility or route data."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AgentScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    regionId: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")
    mode: Literal["real", "synthetic"]


class AgentContext(AgentScope):
    analysisId: str = Field(min_length=1, max_length=100)
    resultRevision: int = Field(ge=0, strict=True)


class AgentChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=2000)
    conversationId: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    scope: AgentScope | None = None
    context: AgentContext | None = None

    @model_validator(mode="after")
    def bind_scope(self):
        if self.scope is None and self.context is not None:
            self.scope = AgentScope(regionId=self.context.regionId, mode=self.context.mode)
        if self.scope is None:
            raise ValueError("请提供当前地图区域和计算模式。")
        if self.context and (self.scope.regionId != self.context.regionId or self.scope.mode != self.context.mode):
            raise ValueError("分析上下文必须属于当前地图区域和计算模式。")
        return self


class AgentJourneySelection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    conversationId: str = Field(pattern=r"^[a-f0-9]{32}$")
    planId: str = Field(pattern=r"^[a-f0-9]{32}$")
    scope: AgentScope
    originId: str = Field(min_length=1, max_length=255)
    destinationId: str = Field(min_length=1, max_length=255)


class AgentJourneyRoute(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversationId: str = Field(pattern=r"^[a-f0-9]{32}$")
    planId: str = Field(pattern=r"^[a-f0-9]{32}$")
    context: AgentContext
