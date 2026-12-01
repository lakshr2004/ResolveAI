
import json

from sqlalchemy.orm import Session

from app.models import Ticket, TicketAIResult, TicketHistory
from app.services.llm_service import (
    classify_ticket,
    generate_resolution,
)
from app.services.vector_store import search_chunks
from app.services.evidence_validator import validate_resolution
from app.config import settings


CONFIDENCE_THRESHOLD = 0.50


def _normalize_evidence_text(text):
    import re

    normalized = str(text or "").replace("\x00", " ").lower()
    return re.sub(r"\s+", " ", normalized).strip()


def _valid_citation(evidence):
    document_name = evidence.get("document_name")
    chunk_id = evidence.get("chunk_id")
    text = evidence.get("text")

    return (
        isinstance(document_name, str)
        and bool(document_name.strip())
        and isinstance(chunk_id, str)
        and bool(chunk_id.strip())
        and isinstance(text, str)
        and bool(text.strip())
    )


def _overlap_ratio(left, right):
    left_metadata = left.get("metadata") or {}
    right_metadata = right.get("metadata") or {}

    left_start = left_metadata.get("start_word")
    left_end = left_metadata.get("end_word")
    right_start = right_metadata.get("start_word")
    right_end = right_metadata.get("end_word")

    if not all(
        isinstance(value, int)
        and not isinstance(value, bool)
        for value in (
            left_start,
            left_end,
            right_start,
            right_end,
        )
    ) or left_start < 0 or right_start < 0:
        return 0.0

    left_length = left_end - left_start
    right_length = right_end - right_start
    if left_length <= 0 or right_length <= 0:
        return 0.0

    intersection = max(
        0,
        min(left_end, right_end) - max(left_start, right_start),
    )
    if intersection <= 0:
        return 0.0

    return intersection / min(left_length, right_length)


def _deduplicate_evidence(evidence):
    """Remove redundant evidence while preserving original citations and rank."""

    ranked_valid = []
    for rank, item in enumerate(evidence):
        if not isinstance(item, dict) or not _valid_citation(item):
            continue

        try:
            score = max(0.0, min(1.0, float(item["score"])))
        except (KeyError, TypeError, ValueError):
            continue

        retained = dict(item)
        retained["score"] = score
        ranked_valid.append((rank, retained))

    chunk_representatives = {}
    for rank, item in ranked_valid:
        key = (
            item["document_name"].strip(),
            item["chunk_id"].strip(),
        )
        existing = chunk_representatives.get(key)
        if existing is None:
            chunk_representatives[key] = (rank, item)
            continue

        existing_rank, existing_item = existing
        if (
            item["score"] > existing_item["score"]
        ):
            chunk_representatives[key] = (min(existing_rank, rank), item)
        elif item["score"] == existing_item["score"]:
            chunk_representatives[key] = (min(existing_rank, rank), existing_item)

    chunk_representatives_by_rank = sorted(
        chunk_representatives.values(),
        key=lambda ranked_item: ranked_item[0],
    )

    text_representatives = {}
    exact_retained = []
    for rank, item in chunk_representatives_by_rank:
        key = (
            item["document_name"].strip(),
            _normalize_evidence_text(item["text"]),
        )
        existing = text_representatives.get(key)
        if existing is None:
            text_representatives[key] = (rank, item)
            exact_retained.append((rank, item))
            continue

        existing_rank, existing_item = existing
        if item["score"] > existing_item["score"]:
            for index, (retained_rank, retained_item) in enumerate(exact_retained):
                if retained_item is existing_item:
                    exact_retained[index] = (
                        min(existing_rank, rank),
                        item,
                    )
                    text_representatives[key] = (
                        min(existing_rank, rank),
                        item,
                    )
                    break
        elif (
            item["score"] == existing_item["score"]
            and rank < existing_rank
        ):
            for index, (retained_rank, retained_item) in enumerate(exact_retained):
                if retained_item is existing_item:
                    exact_retained[index] = (rank, item)
                    text_representatives[key] = (rank, item)
                    break

    overlap_ratio = (
        settings.chunk_overlap / settings.chunk_size
        if settings.chunk_size > 0
        else 0.0
    )
    if overlap_ratio <= 0:
        return [item for _, item in exact_retained]

    overlap_groups = []
    for ranked_item in exact_retained:
        _, candidate = ranked_item
        candidate_document = candidate["document_name"].strip()

        joined_group = None
        for group in overlap_groups:
            representative_document = group[0][1]["document_name"].strip()
            if representative_document != candidate_document:
                continue

            if all(
                _overlap_ratio(candidate, existing) >= overlap_ratio
                for _, existing in group
            ):
                joined_group = group
                break

        if joined_group is None:
            overlap_groups.append([ranked_item])
        else:
            joined_group.append(ranked_item)

    retained = []
    for members in overlap_groups:
        winner_rank = min(rank for rank, _ in members)
        winner = min(
            members,
            key=lambda ranked_item: (
                -ranked_item[1]["score"],
                ranked_item[0],
            ),
        )
        retained.append((winner_rank, winner[1]))

    retained.sort(key=lambda ranked_item: ranked_item[0])
    return [item for _, item in retained]


def _safe_fallback(result, reason):
    """
    Clear unsafe persisted AI output and prepare human review.
    This helper is only for SQLAlchemy TicketAIResult objects.
    """

    result.available = True
    result.root_cause = (
        "Unable to establish a fully verified root cause."
    )
    result.resolution_steps = "[]"
    result.customer_response = (
        "Thank you for contacting support. "
        "Some details of your issue require further verification. "
        "Our support team will review your case and assist you."
    )
    result.sources = "[]"
    result.recommended_next_action = (
        "Human support review required. "
        "Follow only the documented support procedure."
    )
    result.escalation_required = True
    result.escalation_reason = reason


def _apply_resolution_fallback(resolution, reason):
    """
    Clear unsafe generated content.
    This helper is only for Pydantic Resolution objects.
    """

    resolution.escalation_required = True
    resolution.escalation_reason = reason
    resolution.root_cause = (
        "Unable to establish a fully verified root cause."
    )
    resolution.summary = (
        "The issue requires human review because the available "
        "evidence does not support a complete resolution."
    )
    resolution.resolution_steps = []
    resolution.customer_response = (
        "Thank you for contacting support. "
        "Some details of your issue require further verification. "
        "Our support team will review your case and assist you."
    )
    resolution.sources = []


def _record_escalation(db, ticket, reason):
    """Record an escalation only when the ticket changes status."""

    if ticket.status not in ("Escalated", "Resolved"):
        db.add(
            TicketHistory(
                ticket_id=ticket.ticket_id,
                old_status=ticket.status,
                new_status="Escalated",
                note=reason or "Human review required.",
            )
        )

        ticket.status = "Escalated"


def analyze_and_resolve(db: Session, ticket: Ticket):

    # Step 1: Classify ticket.
    try:
        classification = classify_ticket(ticket)

    except Exception:
        db.rollback()
        db.refresh(ticket)

        result = ticket.ai_result or TicketAIResult(
            ticket_id=ticket.ticket_id
        )

        _safe_fallback(
            result,
            "AI classification unavailable; human review required.",
        )

        # Classification failure means AI is unavailable.
        result.available = False

        _record_escalation(
            db,
            ticket,
            result.escalation_reason,
        )

        db.add(result)
        db.commit()
        db.refresh(result)

        return result

    ticket.category = classification.category
    ticket.priority = classification.priority

    # Step 2: Retrieve relevant knowledge-base evidence.
    try:
        thresholded_evidence = [
            item
            for item in search_chunks(
                ticket.subject + " " + ticket.description
            )
            if item["score"] >= settings.similarity_threshold
        ]
        evidence = _deduplicate_evidence(thresholded_evidence)

    except Exception:
        evidence = []

    # Step 3: Handle missing evidence without calling the LLM.
    if not evidence:
        result = ticket.ai_result or TicketAIResult(
            ticket_id=ticket.ticket_id
        )

        result.sentiment = classification.sentiment
        result.intent = classification.intent
        recommended_next_action = (
            "Human support review required. "
            "Verify the available documentation before responding."
        )
        result.main_issue = classification.main_issue
        result.summary = classification.summary
        result.confidence = 0.0

        _safe_fallback(
            result,
            "Insufficient relevant knowledge-base evidence.",
        )

        _record_escalation(
            db,
            ticket,
            result.escalation_reason,
        )

        db.add(result)
        db.commit()
        db.refresh(result)

        return result

    # Step 4: Generate and validate resolution.
    try:
        resolution = generate_resolution(
            ticket,
            classification,
            evidence,
        )

        if evidence and not resolution.sources:
            raise ValueError(
                "LLM returned no citation sources for retrieved evidence"
            )

        # Validate both resolution output and classification action.
        validation = validate_resolution(
            {
                "root_cause": resolution.root_cause,
                "summary": resolution.summary,
                "recommended_next_action": (
                    classification.recommended_next_action
                ),
                "resolution_steps": resolution.resolution_steps,
                "customer_response": resolution.customer_response,
            },
            evidence,
        )

        # Step 5: Calculate retrieval confidence.
        scores = [
            max(0.0, min(1.0, float(item["score"])))
            for item in evidence
        ]

        confidence = min(
            1.0,
            (
                sum(scores[:3])
                / max(1, min(3, len(scores)))
            )
            * min(1, len(scores) / 2),
        )

        confidence = round(confidence, 3)

        # Step 6: Apply evidence-validation fallback.
        recommended_next_action = (
            classification.recommended_next_action
        )

        if not validation.is_valid:
            validation_reason = (
                "Evidence validation failed; human review required. "
                + "; ".join(validation.errors)
            )

            _apply_resolution_fallback(
                resolution,
                validation_reason,
            )

            # Do not persist an unsupported classification action.
            recommended_next_action = (
                "Human support review required. "
                "Verify the available documentation before responding."
            )

        # Step 7: Apply confidence escalation.
        if confidence < CONFIDENCE_THRESHOLD:
            resolution.escalation_required = True

            if validation.is_valid:
                resolution.escalation_reason = (
                    f"Low retrieval confidence ({confidence:.3f}); "
                    "human review required."
                )

        # Critical tickets always require human review.
        if ticket.priority == "Critical":
            resolution.escalation_required = True

            if validation.is_valid:
                resolution.escalation_reason = (
                    "Critical-priority ticket requires human review."
                )

        # Step 8: Persist AI result.
        result = ticket.ai_result or TicketAIResult(
            ticket_id=ticket.ticket_id
        )

        result.available = True
        result.sentiment = classification.sentiment
        result.intent = classification.intent
        result.recommended_next_action = (
            recommended_next_action
        )
        result.main_issue = classification.main_issue

        result.summary = resolution.summary
        result.root_cause = resolution.root_cause

        result.resolution_steps = json.dumps(
            resolution.resolution_steps,
            ensure_ascii=False,
        )

        result.customer_response = resolution.customer_response

        unique_sources = []
        seen_sources = set()
        for source in resolution.sources:
            pair = (
                source.document_name,
                source.chunk_id,
            )
            if pair not in seen_sources:
                seen_sources.add(pair)
                unique_sources.append(source)

        result.sources = json.dumps(
            [
                source.model_dump()
                for source in unique_sources
            ],
            ensure_ascii=False,
        )

        result.confidence = confidence
        result.escalation_required = resolution.escalation_required
        result.escalation_reason = resolution.escalation_reason

        # Step 9: Record status transition.
        if result.escalation_required:
            _record_escalation(
                db,
                ticket,
                result.escalation_reason,
            )

        db.add(result)
        db.commit()
        db.refresh(result)

        return result

    except Exception:
        db.rollback()
        db.refresh(ticket)

        result = ticket.ai_result or TicketAIResult(
            ticket_id=ticket.ticket_id
        )

        _safe_fallback(
            result,
            "Resolution generation or validation failed; "
            "human review required.",
        )

        # Generation failure means AI resolution is unavailable.
        result.available = False

        _record_escalation(
            db,
            ticket,
            result.escalation_reason,
        )

        db.add(result)
        db.commit()
        db.refresh(result)

        return result
