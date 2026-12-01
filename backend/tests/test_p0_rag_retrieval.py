import json
from types import SimpleNamespace
from unittest.mock import patch

from app.models import Ticket, TicketAIResult
from app.schemas import Resolution
from app.services.ai_service import analyze_and_resolve


class InMemoryDB:
    def __init__(self):
        self.added = []

    def rollback(self):
        pass

    def refresh(self, obj):
        pass

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        pass


def classification():
    return SimpleNamespace(
        category="Technical Issue",
        priority="Medium",
        sentiment="Neutral",
        intent="request assistance",
        main_issue="Mock issue",
        summary="Mock summary",
        recommended_next_action="Review the issue",
    )


def make_ticket():
    ticket = Ticket(
        ticket_id="RAI-P0-RAG-001",
        customer_name="Disposable Mock Customer",
        customer_email="mock@example.test",
        subject="Website page fails to load",
        description="The page fails to load after a refresh.",
        status="Open",
    )
    ticket.ai_result = TicketAIResult(
        ticket_id=ticket.ticket_id,
        approval_status="Pending",
    )
    return ticket


def assert_safe_fallback(result):
    assert result.available is True
    assert result.confidence == 0.0
    assert result.escalation_required is True
    assert result.sources == "[]"
    assert result.resolution_steps == "[]"
    assert result.root_cause == (
        "Unable to establish a fully verified root cause."
    )


def test_retrieval_exception_skips_llm_and_persists_safe_fallback():
    ticket = make_ticket()
    db = InMemoryDB()

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        side_effect=RuntimeError("mock Qdrant failure"),
    ), patch(
        "app.services.ai_service.generate_resolution",
    ) as generate:
        result = analyze_and_resolve(db, ticket)

    generate.assert_not_called()
    assert_safe_fallback(result)
    assert (
        result.escalation_reason
        == "Insufficient relevant knowledge-base evidence."
    )
    assert ticket.status == "Escalated"
    assert ticket.customer_name == "Disposable Mock Customer"
    assert ticket.customer_email == "mock@example.test"
    assert ticket.subject == "Website page fails to load"
    assert ticket.description == (
        "The page fails to load after a refresh."
    )
    assert json.loads(result.sources) == []


def test_below_threshold_results_are_rejected():
    ticket = make_ticket()
    db = InMemoryDB()
    below_threshold = [
        {
            "document_name": "unrelated.md",
            "chunk_id": "chunk_0001",
            "text": "Unrelated information.",
            "score": 0.34,
        }
    ]

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=below_threshold,
    ), patch(
        "app.services.ai_service.generate_resolution",
    ) as generate:
        result = analyze_and_resolve(db, ticket)

    generate.assert_not_called()
    assert_safe_fallback(result)
    assert (
        result.escalation_reason
        == "Insufficient relevant knowledge-base evidence."
    )
    assert json.loads(result.sources) == []


def test_empty_retrieval_preserves_ticket_data_and_persists_fallback():
    ticket = make_ticket()
    db = InMemoryDB()
    original_customer_name = ticket.customer_name
    original_customer_email = ticket.customer_email
    original_subject = ticket.subject
    original_description = ticket.description
    original_status = ticket.status

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=[],
    ), patch(
        "app.services.ai_service.generate_resolution",
    ) as generate:
        result = analyze_and_resolve(db, ticket)

    generate.assert_not_called()
    assert_safe_fallback(result)
    assert ticket.status == "Escalated"
    assert ticket.status != original_status
    assert ticket.customer_name == original_customer_name
    assert ticket.customer_email == original_customer_email
    assert ticket.subject == original_subject
    assert ticket.description == original_description
    assert len(db.added) >= 2
    assert any(
        getattr(item, "new_status", None) == "Escalated"
        for item in db.added
    )


def test_above_threshold_retrieval_remains_usable():
    ticket = make_ticket()
    db = InMemoryDB()
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": (
                "Verify network connectivity and try a current supported "
                "browser."
            ),
            "score": 0.70,
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
            "text": "Collect browser and operating-system details.",
            "score": 0.70,
        },
    ]

    resolution = Resolution(
        summary="The customer should verify the browser and network.",
        category="Technical Issue",
        priority="Medium",
        sentiment="Neutral",
        root_cause="Unknown",
        resolution_steps=[
            "Verify network connectivity.",
            "Try a current supported browser.",
        ],
        customer_response=(
            "Please verify your network connection and try a current "
            "supported browser."
        ),
        sources=[
            {
                "document_name": "technical_troubleshooting.md",
                "chunk_id": "chunk_0001",
            },
            {
                "document_name": "technical_troubleshooting.md",
                "chunk_id": "chunk_0002",
            },
        ],
        confidence=0.70,
        escalation_required=False,
        escalation_reason=None,
    )

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=evidence,
    ), patch(
        "app.services.ai_service.generate_resolution",
        return_value=resolution,
    ) as generate:
        result = analyze_and_resolve(db, ticket)

    generate.assert_called_once()
    assert result.available is True
    assert result.confidence == 0.70
    assert result.escalation_required is False
    assert result.escalation_reason is None
    assert json.loads(result.sources) == [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
        },
    ]


def test_invalid_citations_are_excluded_before_llm_and_persistence():
    ticket = make_ticket()
    db = InMemoryDB()
    evidence = [
        {
            "document_name": "",
            "chunk_id": "chunk_0001",
            "text": "Invalid document name.",
            "score": 0.95,
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "",
            "text": "Invalid chunk ID.",
            "score": 0.90,
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Valid retained evidence.",
            "score": 0.70,
        },
    ]
    resolution = Resolution(
        summary="Valid evidence summary",
        category="Technical Issue",
        priority="Medium",
        sentiment="Neutral",
        root_cause="Unknown",
        resolution_steps=["Use the valid evidence."],
        customer_response="Please use the valid support guidance.",
        sources=[
            {
                "document_name": "technical_troubleshooting.md",
                "chunk_id": "chunk_0001",
            }
        ],
        confidence=0.70,
        escalation_required=False,
        escalation_reason=None,
    )

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=evidence,
    ), patch(
        "app.services.ai_service.generate_resolution",
        return_value=resolution,
    ) as generate:
        result = analyze_and_resolve(db, ticket)

    generate.assert_called_once()
    generated_evidence = generate.call_args.args[2]
    assert generated_evidence == [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Valid retained evidence.",
            "score": 0.70,
        }
    ]
    assert json.loads(result.sources) == [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
        }
    ]


def test_empty_sources_with_retained_evidence_triggers_safe_fallback():
    ticket = make_ticket()
    db = InMemoryDB()
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Verify network connectivity.",
            "score": 0.70,
        }
    ]
    resolution = Resolution(
        summary="A response based on the evidence",
        category="Technical Issue",
        priority="Medium",
        sentiment="Neutral",
        root_cause="Unknown",
        resolution_steps=["Verify network connectivity."],
        customer_response="Please verify your network connection.",
        sources=[],
        confidence=0.70,
        escalation_required=False,
        escalation_reason=None,
    )

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=evidence,
    ), patch(
        "app.services.ai_service.generate_resolution",
        return_value=resolution,
    ):
        result = analyze_and_resolve(db, ticket)

    assert result.available is False
    assert result.escalation_required is True
    assert result.sources == "[]"
    assert result.resolution_steps == "[]"
    assert "fully verified root cause" in result.root_cause.lower()


def test_duplicate_valid_sources_persist_first_occurrence_only():
    ticket = make_ticket()
    db = InMemoryDB()
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Verify network connectivity.",
            "score": 0.70,
        }
    ]
    duplicate_source = {
        "document_name": "technical_troubleshooting.md",
        "chunk_id": "chunk_0001",
    }
    resolution = Resolution(
        summary="A response based on the evidence",
        category="Technical Issue",
        priority="Medium",
        sentiment="Neutral",
        root_cause="Unknown",
        resolution_steps=["Verify network connectivity."],
        customer_response="Please verify your network connection.",
        sources=[duplicate_source, duplicate_source],
        confidence=0.70,
        escalation_required=False,
        escalation_reason=None,
    )

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=evidence,
    ), patch(
        "app.services.ai_service.generate_resolution",
        return_value=resolution,
    ):
        result = analyze_and_resolve(db, ticket)

    assert json.loads(result.sources) == [duplicate_source]
    assert result.escalation_required is True


def test_allowlist_failure_persists_safe_fallback_and_escalation():
    ticket = make_ticket()
    db = InMemoryDB()
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Verify network connectivity.",
            "score": 0.70,
        }
    ]

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=evidence,
    ), patch(
        "app.services.ai_service.generate_resolution",
        side_effect=ValueError("LLM returned an invalid citation"),
    ):
        result = analyze_and_resolve(db, ticket)

    assert result.available is False
    assert result.escalation_required is True
    assert result.sources == "[]"
    assert result.resolution_steps == "[]"
    assert "resolution generation or validation failed" in (
        result.escalation_reason.lower()
    )
