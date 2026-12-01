import ast
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException


MAIN_PATH = "app/main.py"
DOCUMENT_SERVICE_PATH = "app/services/document_service.py"


def captured_messages(caplog):
    return "\n".join(record.getMessage() for record in caplog.records)


def test_database_health_log_does_not_include_exception_marker(caplog):
    import app.main as main

    marker = "FAKE_DB_SECRET_MARKER"
    connection_url = "postgresql://fakeuser:fakepassword@fake-host/fakedb"

    class FailedDB:
        def execute(self, statement):
            raise RuntimeError(f"{marker} {connection_url}")

    class HealthyQdrant:
        def get_collections(self):
            return []

    caplog.set_level(logging.ERROR, logger="resolveai")

    with patch.object(main, "client", return_value=HealthyQdrant()):
        response = main.system_status(
            FailedDB(),
            SimpleNamespace(role="Admin"),
        )

    log_text = captured_messages(caplog)
    assert response["database"] == "unavailable"
    assert marker not in log_text
    assert connection_url not in log_text
    assert "fakeuser" not in log_text
    assert "fakepassword" not in log_text
    assert "Traceback (most recent call last)" not in log_text


def test_qdrant_health_log_does_not_include_api_key_marker(caplog):
    import app.main as main

    marker = "FAKE_QDRANT_API_KEY_MARKER"

    class HealthyDB:
        def execute(self, statement):
            return None

    class FailedQdrant:
        def get_collections(self):
            raise RuntimeError(f"{marker}: fake-qdrant-api-key")

    caplog.set_level(logging.ERROR, logger="resolveai")

    with patch.object(main, "client", return_value=FailedQdrant()):
        response = main.system_status(
            HealthyDB(),
            SimpleNamespace(role="Admin"),
        )

    log_text = captured_messages(caplog)
    assert response["qdrant"] == "unavailable"
    assert marker not in log_text
    assert "fake-qdrant-api-key" not in log_text
    assert "Traceback (most recent call last)" not in log_text


@pytest.mark.parametrize(
    "exception",
    [
        TimeoutError("FAKE_TIMEOUT_MARKER"),
        RuntimeError("FAKE_AUTH_MARKER"),
        RuntimeError("FAKE_QUOTA_MARKER"),
        RuntimeError("FAKE_HTTP_RESPONSE_BODY_MARKER"),
    ],
)
def test_groq_failures_do_not_log_provider_markers(exception, caplog):
    from app.services import llm_service

    class FailedCompletions:
        def create(self, **kwargs):
            raise exception

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=FailedCompletions())
    )

    caplog.set_level(logging.ERROR, logger="resolveai")

    with patch.object(llm_service, "_client", return_value=fake_client):
        with pytest.raises(llm_service.LLMUnavailable) as raised:
            llm_service._complete("system", "user")

    log_text = captured_messages(caplog)
    assert "FAKE_" not in str(raised.value)
    assert "FAKE_" not in log_text
    assert "Traceback (most recent call last)" not in log_text


def test_malformed_llm_json_has_no_raw_marker_in_error(caplog):
    from app.services import llm_service

    marker = "FAKE_MALFORMED_JSON_MARKER"

    class MalformedCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=f"{marker} not-json")
                    )
                ]
            )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=MalformedCompletions())
    )

    caplog.set_level(logging.ERROR, logger="resolveai")

    with patch.object(llm_service, "_client", return_value=fake_client):
        with pytest.raises(llm_service.LLMUnavailable) as raised:
            llm_service._complete("system", "user")

    log_text = captured_messages(caplog)
    assert marker not in str(raised.value)
    assert marker not in log_text
    assert "Traceback (most recent call last)" not in log_text


def test_qdrant_cleanup_failure_has_static_only_log(caplog):
    from app.services import document_service

    marker = "FAKE_QDRANT_CLEANUP_SECRET_MARKER"

    class QueryResult:
        def filter_by(self, **kwargs):
            return self

        def first(self):
            return None

    class FailedDB:
        def query(self, *args, **kwargs):
            return QueryResult()

        def add(self, obj):
            pass

        def flush(self):
            pass

        def rollback(self):
            pass

        def commit(self):
            pass

        def refresh(self, obj):
            pass

    caplog.set_level(logging.ERROR, logger="resolveai")

    content = (
        b"# Fake support guide\n\n"
        b"This disposable test document contains no real customer data "
        b"and is used only to exercise the mocked ingestion cleanup path."
    )

    with patch.object(
        document_service,
        "upsert_chunks",
        side_effect=RuntimeError("FAKE_UPsert_FAILURE_MARKER"),
    ), patch.object(
        document_service,
        "delete_document_vectors",
        side_effect=RuntimeError(
            f"{marker}: provider response body fake-qdrant-api-key"
        ),
    ):
        with pytest.raises(RuntimeError) as raised:
            document_service.ingest_document(
                FailedDB(),
                "fake-sensitive-name.md",
                content,
            )

    log_text = captured_messages(caplog)
    assert "Qdrant cleanup failed" in log_text
    assert marker not in log_text
    assert "provider response body" not in log_text
    assert "fake-qdrant-api-key" not in log_text
    assert "fake-sensitive-name.md" not in log_text
    assert "Traceback (most recent call last)" not in log_text


def test_ai_analysis_api_response_remains_generic(caplog):
    import app.main as main
    from app.models import Ticket

    marker = "FAKE_GROQ_PROVIDER_MARKER"

    class FailedDB:
        def rollback(self):
            pass

    ticket = Ticket(
        ticket_id="RAI-LOG-TEST",
        customer_name="Mock",
        customer_email="mock@example.test",
        subject="Mock",
        description="Mock description",
    )

    caplog.set_level(logging.ERROR, logger="resolveai")

    with patch.object(main, "get_ticket_or_404", return_value=ticket), patch.object(
        main,
        "analyze_and_resolve",
        side_effect=RuntimeError(marker),
    ):
        with pytest.raises(HTTPException) as raised:
            main.analyze(
                "RAI-LOG-TEST",
                db=FailedDB(),
                current_user=SimpleNamespace(role="Admin"),
            )

    log_text = captured_messages(caplog)
    assert raised.value.status_code == 503
    assert raised.value.detail == (
        "AI analysis failed. Check Groq, embedding and Qdrant configuration."
    )
    assert marker not in raised.value.detail
    assert marker not in log_text
    assert "Traceback (most recent call last)" not in log_text


class FailedMutationDB:
    def __init__(self, marker):
        self.marker = marker

    def add(self, obj):
        pass

    def flush(self):
        pass

    def commit(self):
        raise RuntimeError(self.marker)

    def rollback(self):
        pass

    def refresh(self, obj):
        pass


def assert_static_mutation_log(caplog, marker, raised, status_code, detail):
    log_text = captured_messages(caplog)
    assert raised.value.status_code == status_code
    assert raised.value.detail == detail
    assert marker not in log_text
    assert marker not in str(raised.value.detail)
    assert "Traceback (most recent call last)" not in log_text


def test_ticket_creation_failure_log_is_static(caplog):
    import app.main as main
    from app.schemas import TicketCreate

    marker = "FAKE_TICKET_CREATE_SQL_BIND_MARKER"
    caplog.set_level(logging.ERROR, logger="resolveai")

    payload = TicketCreate(
        customer_name="Fake Customer",
        customer_email="fake@example.test",
        subject="Fake subject",
        description="Fake disposable description",
    )

    db = FailedMutationDB(marker)
    with pytest.raises(HTTPException) as raised:
        main.create_ticket(
            payload,
            db=db,
            current_user=SimpleNamespace(role="Admin"),
        )

    assert_static_mutation_log(
        caplog,
        marker,
        raised,
        500,
        "Ticket could not be created",
    )


def test_ticket_status_update_failure_log_is_static(caplog):
    import app.main as main
    from app.schemas import StatusUpdate

    marker = "FAKE_STATUS_SQL_MARKER"
    caplog.set_level(logging.ERROR, logger="resolveai")

    ticket = SimpleNamespace(
        ticket_id="RAI-FAKE-STATUS",
        status="Open",
        ai_result=None,
    )
    payload = StatusUpdate(status="In Progress", note=None)
    db = FailedMutationDB(marker)

    with patch.object(main, "get_ticket_or_404", return_value=ticket):
        with pytest.raises(HTTPException) as raised:
            main.update_status(
                "RAI-FAKE-STATUS",
                payload,
                db=db,
                current_user=SimpleNamespace(role="Agent"),
            )

    assert_static_mutation_log(
        caplog,
        marker,
        raised,
        500,
        "Ticket status could not be updated",
    )


def test_approval_failure_log_is_static(caplog):
    import app.main as main

    marker = "FAKE_APPROVAL_SQL_MARKER"
    caplog.set_level(logging.ERROR, logger="resolveai")

    result = SimpleNamespace(
        available=True,
        customer_response="Fake response",
        escalation_required=False,
        approval_status="Pending",
    )
    ticket = SimpleNamespace(
        ticket_id="RAI-FAKE-APPROVAL",
        status="Open",
        ai_result=result,
    )
    db = FailedMutationDB(marker)

    with patch.object(main, "get_ticket_or_404", return_value=ticket):
        with pytest.raises(HTTPException) as raised:
            main.approve(
                "RAI-FAKE-APPROVAL",
                db=db,
                current_user=SimpleNamespace(
                    role="Agent",
                    full_name="Fake Agent",
                ),
            )

    assert_static_mutation_log(
        caplog,
        marker,
        raised,
        500,
        "Approval could not be saved",
    )


def test_response_editing_failure_log_is_static(caplog):
    import app.main as main
    from app.schemas import EditResponse

    marker = "FAKE_EDIT_SQL_MARKER"
    caplog.set_level(logging.ERROR, logger="resolveai")

    result = SimpleNamespace(
        escalation_required=False,
        approval_status="Pending",
        customer_response="Existing fake response",
    )
    ticket = SimpleNamespace(
        ticket_id="RAI-FAKE-EDIT",
        status="In Progress",
        ai_result=result,
    )
    db = FailedMutationDB(marker)
    payload = EditResponse(
        customer_response="A different fake response"
    )

    with patch.object(main, "get_ticket_or_404", return_value=ticket):
        with pytest.raises(HTTPException) as raised:
            main.edit_response(
                "RAI-FAKE-EDIT",
                payload,
                db=db,
                current_user=SimpleNamespace(
                    role="Agent",
                    full_name="Fake Agent",
                ),
            )

    assert_static_mutation_log(
        caplog,
        marker,
        raised,
        500,
        "Customer response could not be updated",
    )


def test_response_rejection_failure_log_is_static(caplog):
    import app.main as main
    from app.schemas import RejectResponse

    marker = "FAKE_REJECTION_SQL_MARKER"
    caplog.set_level(logging.ERROR, logger="resolveai")

    result = SimpleNamespace(
        available=True,
        escalation_required=False,
        approval_status="Pending",
        customer_response="Existing fake response",
    )
    ticket = SimpleNamespace(
        ticket_id="RAI-FAKE-REJECTION",
        status="In Progress",
        ai_result=result,
    )
    db = FailedMutationDB(marker)
    payload = RejectResponse(
        reason="This is a fake rejection reason."
    )

    with patch.object(main, "get_ticket_or_404", return_value=ticket):
        with pytest.raises(HTTPException) as raised:
            main.reject_response(
                "RAI-FAKE-REJECTION",
                payload,
                db=db,
                current_user=SimpleNamespace(
                    role="Agent",
                    full_name="Fake Agent",
                ),
            )

    assert_static_mutation_log(
        caplog,
        marker,
        raised,
        500,
        "AI response could not be rejected",
    )


def test_internal_note_failure_log_is_static(caplog):
    import app.main as main
    from app.schemas import NoteCreate

    marker = "FAKE_NOTE_SQL_MARKER"
    caplog.set_level(logging.ERROR, logger="resolveai")

    ticket = SimpleNamespace(ticket_id="RAI-FAKE-NOTE")
    db = FailedMutationDB(marker)
    payload = NoteCreate(note="Fake internal note")

    with patch.object(main, "get_ticket_or_404", return_value=ticket):
        with pytest.raises(HTTPException) as raised:
            main.add_note(
                "RAI-FAKE-NOTE",
                payload,
                db=db,
                current_user=SimpleNamespace(
                    role="Agent",
                    full_name="Fake Agent",
                ),
            )

    assert_static_mutation_log(
        caplog,
        marker,
        raised,
        500,
        "Internal note could not be saved",
    )


def test_reviewed_failure_paths_have_no_exception_logging():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    reviewed = [
        root / MAIN_PATH,
        root / DOCUMENT_SERVICE_PATH,
    ]
    forbidden_names = {
        "str",
        "repr",
        "exc",
        "e",
        "error",
        "err",
        "exception",
    }
    forbidden_keywords = {"exc_info", "stack_info"}

    for path in reviewed:
        tree = ast.parse(path.read_text(encoding="utf-8"))

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "logger"
                ):
                    assert func.attr != "exception", (
                        f"{path}:{node.lineno} still uses logger.exception"
                    )

                    if func.attr not in {"error", "warning", "info", "debug"}:
                        continue

                    for keyword in node.keywords:
                        assert keyword.arg not in forbidden_keywords, (
                            f"{path}:{node.lineno} uses {keyword.arg}"
                        )

                    all_args = list(node.args) + [
                        keyword.value for keyword in node.keywords
                    ]
                    for arg in all_args:
                        arg_text = ast.unparse(arg)

                        assert "exc_info" not in arg_text
                        assert "stack_info" not in arg_text
                        assert "Traceback" not in arg_text

                        if isinstance(arg, ast.Name):
                            assert arg.id not in forbidden_names, (
                                f"{path}:{node.lineno} logs exception value "
                                f"or exception name {arg.id}"
                            )

                        if isinstance(arg, ast.JoinedStr):
                            raise AssertionError(
                                f"{path}:{node.lineno} logs an interpolated "
                                "exception or dynamic message"
                            )

                        if isinstance(arg, ast.BinOp):
                            raise AssertionError(
                                f"{path}:{node.lineno} logs string interpolation "
                                "or exception text"
                            )

                        if isinstance(arg, ast.Call):
                            if isinstance(arg.func, ast.Name):
                                assert arg.func.id not in forbidden_names, (
                                    f"{path}:{node.lineno} uses forbidden "
                                    f"exception conversion {arg.func.id}"
                                )
