from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import Field, SecretStr

from app.agent import build_agent
from app.config import Settings
from app.main import app
from app.models import ModelNotConfiguredError, create_model


class ScriptedToolModel(FakeMessagesListChatModel):
    """仅用于测试，脚本化返回工具调用，不发送外部请求。"""

    tool_results: list[str] = Field(default_factory=list)

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.tool_results.extend(
            message.content for message in messages if isinstance(message, ToolMessage)
        )
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def test_agent_executes_real_tool_through_http():
    model = ScriptedToolModel(responses=[
        AIMessage(content="", tool_calls=[{
            "name": "add_numbers", "args": {"a": 17, "b": 25}, "id": "call_1",
        }]),
        AIMessage(content="17 + 25 = 42"),
    ])
    agent = build_agent(model)
    with patch("app.api.get_agent", return_value=agent):
        response = TestClient(app, headers={"Authorization": "Bearer offline-tests-only"}).post("/api/chat", json={"message": "17 加 25"})

    assert response.status_code == 200
    assert response.json() == {"answer": "17 + 25 = 42", "tools_used": ["add_numbers"]}
    # 验证模型确实收到真实工具算出的结果，而非仅检查预设的最终回答。
    assert model.tool_results == ["42"]


@pytest.mark.parametrize("arguments, offset_hours", [({}, 8), ({"timezone_name": "UTC"}, 0)])
def test_agent_receives_current_time_from_real_tool(arguments, offset_hours):
    model = ScriptedToolModel(responses=[
        AIMessage(content="", tool_calls=[{
            "name": "get_current_time", "args": arguments, "id": "time_1",
        }]),
        AIMessage(content="已通过工具查询当前时间。"),
    ])
    agent = build_agent(model)
    before = datetime.now(timezone.utc).replace(microsecond=0)
    with patch("app.api.get_agent", return_value=agent):
        response = TestClient(app, headers={"Authorization": "Bearer offline-tests-only"}).post("/api/chat", json={"message": "现在几点？"})
    after = datetime.now(timezone.utc).replace(microsecond=0)

    assert response.status_code == 200
    assert response.json()["tools_used"] == ["get_current_time"]
    assert len(model.tool_results) == 1
    actual_time = datetime.fromisoformat(model.tool_results[0])
    assert actual_time.utcoffset() == timedelta(hours=offset_hours)
    assert before <= actual_time.astimezone(timezone.utc) <= after


def test_health_and_blank_input():
    client = TestClient(app, headers={"Authorization": "Bearer offline-tests-only"})
    assert client.get("/health").json() == {"status": "ok"}
    assert client.post("/api/chat", json={"message": "   "}).status_code == 422


def test_missing_key_is_actionable():
    settings = Settings(_env_file=None, deepseek_api_key=SecretStr(""))
    try:
        create_model(settings)
    except ModelNotConfiguredError:
        pass
    else:
        raise AssertionError("空密钥应在调用模型前被拒绝")

    with patch("app.api.get_agent", side_effect=ModelNotConfiguredError("请配置密钥")):
        response = TestClient(app, headers={"Authorization": "Bearer offline-tests-only"}).post("/api/chat", json={"message": "你好"})
    assert response.status_code == 503
