from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import Ticket, TicketAIResult
from app.schemas import Resolution
from app.services.ai_service import (
    analyze_and_resolve,
    _deduplicate_evidence,
)
from app.services.vector_store import search_chunks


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


def make_ticket(subject="Mock retrieval query"):
    ticket = Ticket(
        ticket_id="RAI-RANKING-MOCK",
        customer_name="Disposable Mock Customer",
        customer_email="mock@example.test",
        subject=subject,
        description="Mock multi-document retrieval description.",
        status="Open",
    )
    ticket.ai_result = TicketAIResult(
        ticket_id=ticket.ticket_id,
        approval_status="Pending",
    )
    return ticket


def mock_classification():
    return SimpleNamespace(
        category="Technical Issue",
        priority="Medium",
        sentiment="Neutral",
        intent="mock retrieval",
        main_issue="Mock issue",
        summary="Mock summary",
        recommended_next_action="Review the issue",
    )


def mock_resolution(source):
    return Resolution(
        summary="Mock grounded resolution",
        category="Technical Issue",
        priority="Medium",
        sentiment="Neutral",
        root_cause="Unknown",
        resolution_steps=["Review the retrieved evidence."],
        customer_response="Our support team will review the issue.",
        sources=[
            {
                "document_name": source["document_name"],
                "chunk_id": source["chunk_id"],
            }
        ],
        confidence=0.70,
        escalation_required=False,
        escalation_reason=None,
    )


def calculate_ranked_confidence(results):
    scores = [
        max(0.0, min(1.0, float(item["score"])))
        for item in results
    ]
    return round(
        min(
            1.0,
            (
                sum(scores[:3])
                / max(1, min(3, len(scores)))
            )
            * min(1, len(scores) / 2),
        ),
        3,
    )


def test_search_chunks_preserves_qdrant_order_and_payload():
    points = [
        SimpleNamespace(
            score=0.91,
            payload={
                "document_name": "password_and_login.md",
                "chunk_id": "chunk_0001",
                "text": "Password reset steps.",
            },
        ),
        SimpleNamespace(
            score=0.82,
            payload={
                "document_name": "technical_troubleshooting.md",
                "chunk_id": "chunk_0001",
                "text": "Technical troubleshooting steps.",
            },
        ),
    ]
    fake_client = SimpleNamespace(
        query_points=lambda **kwargs: SimpleNamespace(points=points)
    )

    with patch(
        "app.services.vector_store.ensure_collection"
    ), patch(
        "app.services.embedding_service.embed_query",
        return_value=[0.1, 0.2],
    ), patch(
        "app.services.vector_store.client",
        return_value=fake_client,
    ):
        results = search_chunks("password reset")

    assert [item["score"] for item in results] == [0.91, 0.82]
    assert [item["document_name"] for item in results] == [
        "password_and_login.md",
        "technical_troubleshooting.md",
    ]
    assert [item["chunk_id"] for item in results] == [
        "chunk_0001",
        "chunk_0001",
    ]


@pytest.mark.parametrize(
    "subject,results,expected_top",
    [
        (
            "Password reset email not received",
            [
                {"document_name": "password_and_login.md", "chunk_id": "chunk_0001", "text": "Reset email steps.", "score": 0.89},
                {"document_name": "technical_troubleshooting.md", "chunk_id": "chunk_0001", "text": "Generic technical steps.", "score": 0.61},
                {"document_name": "billing_and_payments.md", "chunk_id": "chunk_0001", "text": "Payment steps.", "score": 0.48},
            ],
            "password_and_login.md",
        ),
        (
            "Payment failed and money was debited",
            [
                {"document_name": "billing_and_payments.md", "chunk_id": "chunk_0001", "text": "Payment troubleshooting.", "score": 0.93},
                {"document_name": "refund_policy.md", "chunk_id": "chunk_0001", "text": "Refund review policy.", "score": 0.72},
                {"document_name": "invoices_and_verification.md", "chunk_id": "chunk_0001", "text": "Invoice verification.", "score": 0.55},
            ],
            "billing_and_payments.md",
        ),
        (
            "How to request a refund",
            [
                {"document_name": "refund_policy.md", "chunk_id": "chunk_0001", "text": "Refund eligibility.", "score": 0.95},
                {"document_name": "billing_and_payments.md", "chunk_id": "chunk_0001", "text": "Payment provider status.", "score": 0.68},
                {"document_name": "subscriptions_and_cancellation.md", "chunk_id": "chunk_0001", "text": "Subscription terms.", "score": 0.44},
            ],
            "refund_policy.md",
        ),
        (
            "Website page does not load",
            [
                {"document_name": "technical_troubleshooting.md", "chunk_id": "chunk_0001", "text": "Refresh and verify connectivity.", "score": 0.94},
                {"document_name": "password_and_login.md", "chunk_id": "chunk_0001", "text": "Sign-in troubleshooting.", "score": 0.52},
                {"document_name": "refund_policy.md", "chunk_id": "chunk_0001", "text": "Refund review.", "score": 0.41},
            ],
            "technical_troubleshooting.md",
        ),
    ],
)
def test_multi_document_results_keep_descending_rank(
    subject,
    results,
    expected_top,
):
    assert all(
        results[index]["score"] >= results[index + 1]["score"]
        for index in range(len(results) - 1)
    )

    ticket = make_ticket(subject)
    db = InMemoryDB()
    resolution = mock_resolution(results[0])

    with patch(
        "app.services.ai_service.classify_ticket",
        return_value=mock_classification(),
    ), patch(
        "app.services.ai_service.search_chunks",
        return_value=results,
    ), patch(
        "app.services.ai_service.generate_resolution",
        return_value=resolution,
    ):
        result = analyze_and_resolve(db, ticket)

    assert result.sources != "[]"
    assert result.escalation_required is False
    assert result.confidence == calculate_ranked_confidence(results)
    assert results[0]["document_name"] == expected_top


def test_duplicate_chunks_are_deduplicated():
    base = {
        "document_name": "password_and_login.md",
        "chunk_id": "chunk_0001",
        "text": "Reset password from the Sign In page.",
        "score": 0.90,
    }
    duplicate = dict(base)

    unique_result = [base]
    duplicate_results = [base, duplicate]

    unique_confidence = calculate_ranked_confidence(unique_result)
    duplicate_confidence = calculate_ranked_confidence(
        _deduplicate_evidence(duplicate_results)
    )

    assert unique_confidence == 0.450
    assert duplicate_confidence == 0.450
    assert duplicate_confidence == unique_confidence


def test_overlapping_chunks_are_deduplicated_at_configured_ratio():
    overlapping_a = {
        "document_name": "technical_troubleshooting.md",
        "chunk_id": "chunk_0001",
        "text": "Refresh the page and verify network connectivity.",
        "score": 0.80,
        "metadata": {"start_word": 0, "end_word": 700},
    }
    overlapping_b = {
        "document_name": "technical_troubleshooting.md",
        "chunk_id": "chunk_0002",
        "text": "Verify network connectivity and try a supported browser.",
        "score": 0.80,
        "metadata": {"start_word": 600, "end_word": 1300},
    }

    results = [overlapping_a, overlapping_b]
    retained = _deduplicate_evidence(results)
    confidence = calculate_ranked_confidence(retained)

    assert len(retained) == 1
    assert retained[0]["chunk_id"] == "chunk_0001"
    assert retained[0]["text"] == overlapping_a["text"]
    assert confidence == 0.400


def test_same_document_same_chunk_id_is_deduplicated():
    evidence = [
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0001",
            "text": "Reset password from Sign In.",
            "score": 0.70,
            "metadata": {"start_word": 0, "end_word": 700},
        },
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0001",
            "text": "Reset password from Sign In.",
            "score": 0.90,
            "metadata": {"start_word": 0, "end_word": 700},
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 1
    assert retained[0]["score"] == 0.90
    assert retained[0]["text"] == "Reset password from Sign In."
    assert retained[0]["chunk_id"] == "chunk_0001"


def test_same_document_same_normalized_text_is_deduplicated():
    evidence = [
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0001",
            "text": "  Reset   Password from SIGN IN. ",
            "score": 0.70,
        },
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0002",
            "text": "reset password from sign in.",
            "score": 0.80,
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 1
    assert retained[0]["score"] == 0.80
    assert retained[0]["chunk_id"] == "chunk_0002"


def test_identical_text_in_different_documents_remains_independent():
    evidence = [
        {
            "document_name": "document_a.md",
            "chunk_id": "chunk_0001",
            "text": "Same support statement.",
            "score": 0.93,
        },
        {
            "document_name": "document_b.md",
            "chunk_id": "chunk_0001",
            "text": "Same support statement.",
            "score": 0.72,
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 2
    assert [item["document_name"] for item in retained] == [
        "document_a.md",
        "document_b.md",
    ]
    assert calculate_ranked_confidence(retained) == 0.825


@pytest.mark.parametrize(
    "invalid",
    [
        {
            "document_name": "",
            "chunk_id": "chunk_0001",
            "text": "Missing document.",
            "score": 0.90,
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "",
            "text": "Missing chunk.",
            "score": 0.90,
        },
    ],
)
def test_invalid_citation_payload_is_excluded(invalid):
    assert _deduplicate_evidence([invalid]) == []


def test_exact_overlap_threshold_is_deduplicated():
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "First independent section.",
            "score": 0.80,
            "metadata": {"start_word": 0, "end_word": 700},
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
            "text": "Second independent section.",
            "score": 0.75,
            "metadata": {"start_word": 600, "end_word": 1300},
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 1
    assert retained[0]["chunk_id"] == "chunk_0001"


def test_below_overlap_threshold_remains_independent():
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "One section.",
            "score": 0.80,
            "metadata": {"start_word": 0, "end_word": 100},
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
            "text": "A distinct section.",
            "score": 0.75,
            "metadata": {"start_word": 90, "end_word": 190},
        },
    ]

    assert len(_deduplicate_evidence(evidence)) == 2


def test_zero_overlap_remains_independent(monkeypatch):
    monkeypatch.setattr(settings, "chunk_overlap", 0)
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "One section.",
            "score": 0.80,
            "metadata": {"start_word": 0, "end_word": 700},
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
            "text": "A following section.",
            "score": 0.75,
            "metadata": {"start_word": 700, "end_word": 1400},
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert [item["chunk_id"] for item in retained] == [
        "chunk_0001",
        "chunk_0002",
    ]


def test_higher_scoring_later_duplicate_wins_and_stays_at_earliest_rank():
    evidence = [
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0001",
            "text": "Reset password.",
            "score": 0.70,
        },
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0001",
            "text": "Reset password.",
            "score": 0.90,
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Technical guidance.",
            "score": 0.80,
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 2
    assert retained[0]["score"] == 0.90
    assert retained[0]["document_name"] == "password_and_login.md"
    assert retained[1]["document_name"] == "technical_troubleshooting.md"


def test_equal_score_duplicate_keeps_earliest_rank():
    evidence = [
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0001",
            "text": "Reset password.",
            "score": 0.90,
        },
        {
            "document_name": "password_and_login.md",
            "chunk_id": "chunk_0001",
            "text": "Reset password.",
            "score": 0.90,
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 1
    assert retained[0]["score"] == 0.90


def test_transitive_overlap_chain_does_not_group_endpoints():
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Section one.",
            "score": 0.70,
            "metadata": {"start_word": 0, "end_word": 700},
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
            "text": "Section two.",
            "score": 0.90,
            "metadata": {"start_word": 600, "end_word": 1300},
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0003",
            "text": "Section three.",
            "score": 0.80,
            "metadata": {"start_word": 1200, "end_word": 1900},
        },
    ]

    first = _deduplicate_evidence(evidence)
    second = _deduplicate_evidence(evidence)

    assert first == second
    assert len(first) == 2
    assert [item["chunk_id"] for item in first] == [
        "chunk_0002",
        "chunk_0003",
    ]
    assert first[0]["chunk_id"] == "chunk_0002"
    assert first[1]["chunk_id"] == "chunk_0003"


def test_direct_overlap_complete_link_group_has_highest_score_representative():
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Direct overlap section one.",
            "score": 0.70,
            "metadata": {"start_word": 0, "end_word": 700},
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
            "text": "Direct overlap section two.",
            "score": 0.90,
            "metadata": {"start_word": 600, "end_word": 1300},
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 1
    assert retained[0]["chunk_id"] == "chunk_0002"
    assert retained[0]["text"] == "Direct overlap section two."


def test_complete_link_equal_scores_keep_earliest_rank():
    evidence = [
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0001",
            "text": "Earliest direct overlap section.",
            "score": 0.80,
            "metadata": {"start_word": 0, "end_word": 700},
        },
        {
            "document_name": "technical_troubleshooting.md",
            "chunk_id": "chunk_0002",
            "text": "Later direct overlap section.",
            "score": 0.80,
            "metadata": {"start_word": 600, "end_word": 1300},
        },
    ]

    retained = _deduplicate_evidence(evidence)

    assert len(retained) == 1
    assert retained[0]["chunk_id"] == "chunk_0001"
