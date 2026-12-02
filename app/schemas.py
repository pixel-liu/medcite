from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints


class ChatRequest(BaseModel):
    message: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
    ] = Field(description="本次发送给 Agent 的问题")


class ChatResponse(BaseModel):
    answer: str
    tools_used: list[str] = Field(default_factory=list)
