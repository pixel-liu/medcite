from dataclasses import dataclass
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.conversations import ConversationStore
from app.main import app
from app.rag_api import get_conversation_store, get_document_store
from app.retrieval import DocumentStore


@dataclass
class _Answer:
    answer: str = "资料中的结论。[1]"
    citation_ids: list[int] = None  # type: ignore[assignment]
    refused: bool = False
    reason: str | None = None
    citation_check: dict | None = None
    claims: list[dict] | None = None

    def __post_init__(self):
        if self.citation_ids is None:
            self.citation_ids = [1]
        if self.citation_check is None:
            self.citation_check = {"valid": True}
        if self.claims is None:
            self.claims = [{"text": "资料中的结论。", "citation_ids": [1]}]


async def _grounded_answer(_question, _sources):
    return _Answer()


def test_conversation_persists_messages_and_source_snapshot(tmp_path):
    store = DocumentStore(tmp_path / "documents.db")
    store.upsert({"id": "guide", "title": "流感资料", "text": "流感预防应勤洗手。"})
    conversations = ConversationStore(store.path)
    app.dependency_overrides[get_document_store] = lambda: store
    app.dependency_overrides[get_conversation_store] = lambda: conversations
    try:
        with patch("app.rag_api.generate_grounded_answer", _grounded_answer):
            client = TestClient(app, headers={"Authorization": "Bearer offline-tests-only"})
            created = client.post("/api/conversations", json={"title": "测试会话"})
            assert created.status_code == 200
            conversation_id = created.json()["id"]
            assert client.get("/api/conversations").json()["conversations"][0]["id"] == conversation_id

            sent = client.post(
                f"/api/conversations/{conversation_id}/messages",
                json={"message": "如何预防流感？"},
            )
            assert sent.status_code == 200
            assert sent.json()["message"]["role"] == "assistant"
            assert sent.json()["sources"][0]["document_id"] == "guide"
            reviewed = client.post(
                f"/api/conversations/{conversation_id}/messages/{sent.json()['message']['id']}/claim-reviews",
                json={"claim_index": 0, "support": "supported", "reviewer": "审核人甲"},
            )
            assert reviewed.status_code == 200
            assert reviewed.json()["metadata"]["citation_check"]["semantic_support"] == "human_reviewed_supported"

            transcript = client.get(f"/api/conversations/{conversation_id}")
            assert transcript.status_code == 200
            assert [item["role"] for item in transcript.json()["messages"]] == ["user", "assistant"]
            assert transcript.json()["messages"][1]["sources"][0]["document_id"] == "guide"
    finally:
        app.dependency_overrides.pop(get_document_store, None)
        app.dependency_overrides.pop(get_conversation_store, None)


def test_conversation_stream_emits_lifecycle_events(tmp_path):
    store = DocumentStore(tmp_path / "documents.db")
    store.upsert({"id": "guide", "title": "流感资料", "text": "流感预防应勤洗手。"})
    conversations = ConversationStore(store.path)
    app.dependency_overrides[get_document_store] = lambda: store
    app.dependency_overrides[get_conversation_store] = lambda: conversations
    try:
        with patch("app.rag_api.generate_grounded_answer", _grounded_answer):
            client = TestClient(app, headers={"Authorization": "Bearer offline-tests-only"})
            conversation_id = client.post("/api/conversations", json={}).json()["id"]
            response = client.post(
                f"/api/conversations/{conversation_id}/messages/stream",
                json={"message": "如何预防流感？"},
            )
            assert response.status_code == 200
            assert "event: retrieval_started" in response.text
            assert "event: sources_ready" in response.text
            assert "event: final" in response.text
            assert "event: completed" in response.text
    finally:
        app.dependency_overrides.pop(get_document_store, None)
        app.dependency_overrides.pop(get_conversation_store, None)


def test_conversation_turn_rolls_back_when_assistant_write_fails(tmp_path):
    store = ConversationStore(tmp_path / "documents.db")
    conversation_id = store.create()["id"]
    with store._connection() as connection:
        connection.execute("""
            CREATE TRIGGER reject_assistant_message
            BEFORE INSERT ON conversation_messages
            WHEN NEW.role = 'assistant'
            BEGIN SELECT RAISE(ABORT, 'assistant write rejected'); END;
        """)
        connection.commit()

    try:
        store.add_turn(
            conversation_id,
            user_content="问题",
            assistant_content="回答",
        )
    except Exception as error:
        assert "assistant write rejected" in str(error)
    else:
        raise AssertionError("Expected assistant write to fail")

    assert store.get(conversation_id)["messages"] == []


def test_claim_reviews_preserve_decisions_and_require_every_claim(tmp_path):
    store = ConversationStore(tmp_path / "documents.db")
    conversation_id = store.create()["id"]
    message = store.add_turn(
        conversation_id,
        user_content="问题",
        assistant_content="第一条。第二条。",
        assistant_metadata={
            "claims": [{"text": "第一条"}, {"text": "第二条"}],
            "citation_check": {"semantic_support": "requires_human_review"},
        },
    )

    partly_reviewed = store.review_claim(
        conversation_id, message["id"], 0, "supported", "审核人甲", "摘录支持结论"
    )
    assert partly_reviewed["metadata"]["citation_check"]["semantic_support"] == "requires_human_review"

    reviewed = store.review_claim(
        conversation_id, message["id"], 1, "supported", "审核人甲", "摘录支持结论"
    )
    assert reviewed["metadata"]["citation_check"]["semantic_support"] == "human_reviewed_supported"
    rejected = store.review_claim(
        conversation_id, message["id"], 1, "unsupported", "审核人乙", "缺少关键限定条件"
    )
    assert rejected["metadata"]["citation_check"]["semantic_support"] == "human_review_found_unsupported"
    assert len(rejected["metadata"]["claim_reviews"]) == 3
