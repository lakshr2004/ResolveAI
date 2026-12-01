import pytest
import uuid
import logging
from types import SimpleNamespace
from unittest.mock import patch

from app.database import SessionLocal
from app.services.document_service import ingest_document, remove_document
from app.models import KnowledgeDocument


def unique_content(text: str) -> bytes:
    """Generate unique document content for every test execution."""
    marker = uuid.uuid4().hex
    return f"# Support guide\n\n{text}\n\nTest reference: {marker}".encode("utf-8")


def persist_test_document(db, document_id=None):
    document = KnowledgeDocument(
        document_id=document_id or str(uuid.uuid4()),
        filename="disposable_deletion_test.md",
        content_hash=uuid.uuid4().hex,
        status="Indexed",
        chunk_count=2,
    )
    db.add(document)
    db.commit()
    db.refresh(document)
    return document


def cleanup_test_document(db, document_id):
    document = (
        db.query(KnowledgeDocument)
        .filter_by(document_id=document_id)
        .first()
    )
    if document:
        db.delete(document)
        db.commit()


def test_markdown_ingestion_and_vector_deletion():
    content = unique_content(
        "Customers should use the account settings page to download "
        "completed invoices. Contact support if the invoice is missing."
    )

    with SessionLocal() as db:
        doc_id = None

        try:
            with patch("app.services.document_service.upsert_chunks") as upsert:
                doc, created = ingest_document(
                    db, "invoice_guide.md", content
                )

                assert created is True
                assert doc.status == "Indexed"
                assert doc.chunk_count >= 1

                upsert.assert_called_once()
                doc_id = doc.document_id

            with patch(
                "app.services.document_service.delete_document_vectors"
            ) as delete:
                remove_document(db, doc)

                delete.assert_called_once_with(doc_id)

            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=doc_id)
                .first()
                is None
            )

        finally:
            if doc_id:
                remaining = (
                    db.query(KnowledgeDocument)
                    .filter_by(document_id=doc_id)
                    .first()
                )
                if remaining:
                    db.delete(remaining)
                    db.commit()


def test_duplicate_document_is_not_reingested():
    content = unique_content(
        "This is a sufficiently long support guide with instructions "
        "for a customer account and billing history."
    )

    with SessionLocal() as db:
        first = None

        try:
            with patch("app.services.document_service.upsert_chunks") as upsert:
                first, created = ingest_document(
                    db, "guide.md", content
                )

                second, created_again = ingest_document(
                    db, "copy.md", content
                )

                assert created is True
                assert created_again is False

                assert first.document_id == second.document_id

                assert first.filename == "guide.md"
                assert second.filename == "guide.md"
                assert first.status == "Indexed"

                upsert.assert_called_once()

        finally:
            if first:
                remaining = (
                    db.query(KnowledgeDocument)
                    .filter_by(document_id=first.document_id)
                    .first()
                )
                if remaining:
                    db.delete(remaining)
                    db.commit()



import pytest
from app.services.document_service import extract_text


def test_reject_malformed_pdf():
    with pytest.raises(ValueError):
        extract_text(
            "malformed.pdf",
            b"This is not a valid PDF document.",
        )


def test_reject_invalid_utf8_text():
    with pytest.raises(ValueError):
        extract_text(
            "invalid.txt",
            b"\xff\xfe\xfa\xff",
        )



def test_vector_upsert_failure_rolls_back_document():
    content = unique_content(
        "This support guide contains enough information "
        "to test vector insertion failure and rollback."
    )

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks",
            side_effect=RuntimeError("Qdrant insertion failed"),
        ), patch(
            "app.services.document_service.delete_document_vectors"
        ) as delete_vectors:

            with pytest.raises(RuntimeError):
                ingest_document(db, "failure_test.md", content)

            delete_vectors.assert_called_once()

            failed_document_id = delete_vectors.call_args.args[0]

            remaining = db.query(KnowledgeDocument).filter_by(
                document_id=failed_document_id
            ).first()

            assert remaining is None


def test_database_commit_failure_cleans_up_vectors():
    content = unique_content(
        "This support guide contains enough information "
        "to test database commit failure and vector cleanup."
    )

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks"
        ) as upsert, patch(
            "app.services.document_service.delete_document_vectors"
        ) as delete_vectors, patch.object(
            db,
            "commit",
            side_effect=RuntimeError("Database commit failed"),
        ):

            with pytest.raises(RuntimeError):
                ingest_document(db, "commit_failure.md", content)

            upsert.assert_called_once()
            delete_vectors.assert_called_once()

            failed_document_id = delete_vectors.call_args.args[0]

            remaining = db.query(KnowledgeDocument).filter_by(
                document_id=failed_document_id
            ).first()

            assert remaining is None


def test_successful_upload_uses_one_document_id_for_metadata_and_vectors():
    content = unique_content(
        "This support guide describes how customers can verify an "
        "invoice and identify the original transaction reference."
    )
    captured = {}

    def capture_upsert(document_id, filename, chunks):
        captured["document_id"] = document_id
        captured["filename"] = filename
        captured["chunk_ids"] = [chunk["chunk_id"] for chunk in chunks]
        assert all(
            chunk["chunk_id"].startswith("chunk_")
            for chunk in chunks
        )

    with SessionLocal() as db:
        try:
            with patch(
                "app.services.document_service.upsert_chunks",
                side_effect=capture_upsert,
            ):
                doc, created = ingest_document(
                    db,
                    "consistent_upload.md",
                    content,
                )

            assert created is True
            assert doc.status == "Indexed"
            assert captured["document_id"] == doc.document_id
            assert captured["filename"] == "consistent_upload.md"
            assert captured["chunk_ids"]

            saved = (
                db.query(KnowledgeDocument)
                .filter_by(document_id=doc.document_id)
                .first()
            )
            assert saved is not None
            assert saved.status == "Indexed"
        finally:
            remaining = (
                db.query(KnowledgeDocument)
                .filter_by(document_id=captured.get("document_id"))
                .first()
                if captured.get("document_id")
                else None
            )
            if remaining:
                db.delete(remaining)
                db.commit()


def test_qdrant_vector_payload_uses_document_id():
    from app.services import vector_store

    captured = {}

    class FakeClient:
        def upsert(self, collection_name, points, wait):
            captured["collection_name"] = collection_name
            captured["points"] = points
            captured["wait"] = wait

    chunks = [
        {
            "chunk_id": "chunk_0001",
            "text": "Mocked vector payload text.",
            "metadata": {"start_word": 0, "end_word": 5},
        }
    ]

    with patch(
        "app.services.embedding_service.embed_texts",
        return_value=[[0.1, 0.2, 0.3]],
    ), patch(
        "app.services.vector_store.ensure_collection"
    ), patch(
        "app.services.vector_store._models",
        return_value=SimpleNamespace(
            PointStruct=lambda **kwargs: kwargs,
        ),
    ), patch(
        "app.services.vector_store.client",
        return_value=FakeClient(),
    ):
        vector_store.upsert_chunks(
            "RAI-DOC-ID-MOCK",
            "payload_test.md",
            chunks,
        )

    point = captured["points"][0]
    assert point["payload"]["document_id"] == "RAI-DOC-ID-MOCK"
    assert point["payload"]["document_name"] == "payload_test.md"
    assert point["payload"]["chunk_id"] == "chunk_0001"
    assert captured["wait"] is True


def test_embedding_generation_failure_rolls_back_and_cleans_up():
    content = unique_content(
        "This support guide is used to simulate an embedding failure "
        "and verify that no document metadata remains."
    )

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks",
            side_effect=RuntimeError(
                "FAKE_EMBEDDING_MARKER: embedding generation failed"
            ),
        ) as upsert, patch(
            "app.services.document_service.delete_document_vectors"
        ) as cleanup:
            with pytest.raises(RuntimeError):
                ingest_document(
                    db,
                    "embedding_failure.md",
                    content,
                )

            upsert.assert_called_once()
            cleanup.assert_called_once()

            document_id = cleanup.call_args.args[0]
            remaining = (
                db.query(KnowledgeDocument)
                .filter_by(document_id=document_id)
                .first()
            )
            assert remaining is None


def test_qdrant_upsert_failure_rolls_back_and_cleans_up_exact_id():
    content = unique_content(
        "This support guide is used to simulate a Qdrant upsert failure "
        "and verify rollback plus compensating cleanup."
    )

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks",
            side_effect=RuntimeError(
                "FAKE_QDRANT_UPsert_MARKER"
            ),
        ), patch(
            "app.services.document_service.delete_document_vectors"
        ) as cleanup:
            with pytest.raises(RuntimeError):
                ingest_document(
                    db,
                    "qdrant_upsert_failure.md",
                    content,
                )

            cleanup.assert_called_once()
            failed_document_id = cleanup.call_args.args[0]
            assert failed_document_id
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=failed_document_id)
                .first()
                is None
            )


def test_commit_failure_attempts_cleanup_with_exact_document_id():
    content = unique_content(
        "This support guide is used to simulate a PostgreSQL commit failure "
        "after a successful mocked Qdrant upsert."
    )

    with SessionLocal() as db:
        captured = {}

        def mock_upsert(document_id, filename, chunks):
            captured["document_id"] = document_id

        with patch(
            "app.services.document_service.upsert_chunks",
            side_effect=mock_upsert,
        ), patch(
            "app.services.document_service.delete_document_vectors"
        ) as cleanup, patch.object(
            db,
            "commit",
            side_effect=RuntimeError(
                "FAKE_POSTGRES_COMMIT_MARKER"
            ),
        ):
            with pytest.raises(RuntimeError):
                ingest_document(
                    db,
                    "commit_failure_step6a.md",
                    content,
                )

            cleanup.assert_called_once_with(captured["document_id"])


def test_commit_cleanup_failure_keeps_consistency_risk_visible(
    caplog,
):
    content = unique_content(
        "This support guide is used to verify that cleanup failure logging "
        "does not expose sensitive marker or filename values."
    )
    marker = "FAKE_CLEANUP_SECRET_MARKER"
    sensitive_filename = "sensitive_cleanup_document.md"

    caplog.set_level(logging.ERROR, logger="resolveai")

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks",
            side_effect=RuntimeError("FAKE_PARTIAL_UPsert_MARKER"),
        ), patch(
            "app.services.document_service.delete_document_vectors",
            side_effect=RuntimeError(
                f"{marker}: orphaned vectors may remain"
            ),
        ):
            with pytest.raises(RuntimeError):
                ingest_document(
                    db,
                    sensitive_filename,
                    content,
                )

    log_text = "\n".join(
        record.getMessage()
        for record in caplog.records
    )
    assert "Qdrant cleanup failed" in log_text
    assert marker not in log_text
    assert sensitive_filename not in log_text
    assert "orphaned vectors may remain" not in log_text


def test_partial_batch_upsert_failure_triggers_document_cleanup():
    content = unique_content(
        "This support guide is used to simulate a partial Qdrant batch "
        "insertion failure and compensating document cleanup."
    )
    partial_marker = "FAKE_PARTIAL_BATCH_MARKER"

    def partial_upsert(document_id, filename, chunks):
        raise RuntimeError(partial_marker)

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks",
            side_effect=partial_upsert,
        ), patch(
            "app.services.document_service.delete_document_vectors"
        ) as cleanup:
            with pytest.raises(RuntimeError):
                ingest_document(
                    db,
                    "partial_batch_failure.md",
                    content,
                )

            cleanup.assert_called_once()
            failed_document_id = cleanup.call_args.args[0]
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=failed_document_id)
                .first()
                is None
            )


def test_document_deletion_orders_qdrant_before_database_commit():
    with SessionLocal() as db:
        document = persist_test_document(db)
        document_id = document.document_id
        unrelated_id = str(uuid.uuid4())
        remaining_vectors = {document_id, unrelated_id}
        operations = []
        original_delete = db.delete
        original_commit = db.commit

        def delete_vectors(target_id):
            assert target_id == document_id
            operations.append("qdrant_delete")
            remaining_vectors.discard(target_id)

        def delete_metadata(target):
            operations.append("database_delete")
            original_delete(target)

        def commit_metadata():
            operations.append("database_commit")
            original_commit()

        try:
            with patch(
                "app.services.document_service.delete_document_vectors",
                side_effect=delete_vectors,
            ), patch.object(
                db, "delete", side_effect=delete_metadata
            ), patch.object(
                db, "commit", side_effect=commit_metadata
            ):
                remove_document(db, document)

            assert operations == [
                "qdrant_delete",
                "database_delete",
                "database_commit",
            ]
            assert remaining_vectors == {unrelated_id}
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=document_id)
                .first()
                is None
            )
        finally:
            cleanup_test_document(db, document_id)


def test_qdrant_deletion_failure_preserves_metadata_and_skips_commit():
    failure = RuntimeError("FAKE_QDRANT_DELETE_FAILURE")

    with SessionLocal() as db:
        document = persist_test_document(db)
        document_id = document.document_id
        commit = db.commit

        try:
            with patch(
                "app.services.document_service.delete_document_vectors",
                side_effect=failure,
            ), patch.object(db, "commit", wraps=commit) as commit_spy:
                with pytest.raises(RuntimeError) as raised:
                    remove_document(db, document)

                assert raised.value is failure
                commit_spy.assert_not_called()
                assert (
                    db.query(KnowledgeDocument)
                    .filter_by(document_id=document_id)
                    .first()
                    is not None
                )
        finally:
            cleanup_test_document(db, document_id)


def test_database_commit_failure_leaves_metadata_after_qdrant_delete():
    with SessionLocal() as db:
        document = persist_test_document(db)
        document_id = document.document_id
        stored_vectors = {document_id}
        operations = []

        def delete_vectors(target_id):
            assert target_id == document_id
            operations.append("qdrant_delete")
            stored_vectors.discard(target_id)

        def fail_commit():
            operations.append("database_commit")
            raise RuntimeError("FAKE_DATABASE_COMMIT_FAILURE")

        try:
            with patch(
                "app.services.document_service.delete_document_vectors",
                side_effect=delete_vectors,
            ), patch.object(db, "commit", side_effect=fail_commit):
                with pytest.raises(
                    RuntimeError,
                    match="FAKE_DATABASE_COMMIT_FAILURE",
                ):
                    remove_document(db, document)

            db.rollback()
            assert operations == ["qdrant_delete", "database_commit"]
            assert stored_vectors == set()
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=document_id)
                .first()
                is not None
            )
        finally:
            cleanup_test_document(db, document_id)


@pytest.mark.parametrize(
    "failure_message",
    [
        "FAKE_QDRANT_TIMEOUT_SECRET_MARKER",
        "FAKE_QDRANT_AUTH_SECRET_MARKER",
    ],
)
def test_document_delete_api_masks_qdrant_failures(
    failure_message,
    caplog,
):
    from fastapi import HTTPException
    from app.main import delete_document as delete_document_endpoint

    with SessionLocal() as db:
        document = persist_test_document(db)
        document_id = document.document_id
        caplog.set_level(logging.ERROR, logger="resolveai")

        try:
            with patch(
                "app.services.document_service.delete_document_vectors",
                side_effect=RuntimeError(failure_message),
            ):
                with pytest.raises(HTTPException) as raised:
                    delete_document_endpoint(
                        document_id,
                        db,
                        SimpleNamespace(),
                    )

            assert raised.value.status_code == 500
            assert raised.value.detail == "Could not delete document vectors"
            assert failure_message not in str(raised.value.detail)
            assert failure_message not in caplog.text
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=document_id)
                .first()
                is not None
            )
        finally:
            cleanup_test_document(db, document_id)


def test_missing_document_does_not_delete_an_unrelated_document_or_vectors():
    from fastapi import HTTPException
    from app.main import delete_document as delete_document_endpoint

    missing_id = str(uuid.uuid4())

    with SessionLocal() as db:
        unrelated = persist_test_document(db)
        unrelated_id = unrelated.document_id
        try:
            with patch(
                "app.services.document_service.delete_document_vectors"
            ) as delete_vectors:
                with pytest.raises(HTTPException) as raised:
                    delete_document_endpoint(
                        missing_id,
                        db,
                        SimpleNamespace(),
                    )

            assert raised.value.status_code == 404
            assert raised.value.detail == "Document not found"
            delete_vectors.assert_not_called()
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=unrelated_id)
                .first()
                is not None
            )
        finally:
            cleanup_test_document(db, unrelated_id)


def test_vector_deletion_filters_exact_document_id_and_waits():
    from app.services import vector_store

    document_id = str(uuid.uuid4())
    unrelated_id = str(uuid.uuid4())
    captured = {}

    def model(**kwargs):
        return SimpleNamespace(**kwargs)

    class FakeClient:
        def collection_exists(self, collection_name):
            captured["collection_name"] = collection_name
            return True

        def delete(self, **kwargs):
            captured["delete_kwargs"] = kwargs

    fake_models = SimpleNamespace(
        FilterSelector=model,
        Filter=model,
        FieldCondition=model,
        MatchValue=model,
    )

    with patch(
        "app.services.vector_store._models",
        return_value=fake_models,
    ), patch(
        "app.services.vector_store.client",
        return_value=FakeClient(),
    ):
        vector_store.delete_document_vectors(document_id)

    delete_kwargs = captured["delete_kwargs"]
    selector = delete_kwargs["points_selector"]
    condition = selector.filter.must[0]
    assert delete_kwargs["wait"] is True
    assert condition.key == "document_id"
    assert condition.match.value == document_id
    assert condition.match.value != unrelated_id


def test_changed_content_same_filename_creates_additional_document():
    filename = f"same_name_{uuid.uuid4().hex}.md"
    original_content = unique_content(
        "The original guide explains how to review account invoices."
    )
    changed_content = unique_content(
        "The revised guide explains how to update account contact details."
    )
    indexed_document_ids = set()

    def record_upsert(document_id, _filename, _chunks):
        indexed_document_ids.add(document_id)

    with SessionLocal() as db:
        document_ids = []
        try:
            with patch(
                "app.services.document_service.upsert_chunks",
                side_effect=record_upsert,
            ), patch(
                "app.services.document_service.delete_document_vectors"
            ) as delete_vectors:
                original, original_created = ingest_document(
                    db,
                    filename,
                    original_content,
                )
                changed, changed_created = ingest_document(
                    db,
                    filename,
                    changed_content,
                )

            document_ids = [
                original.document_id,
                changed.document_id,
            ]
            assert original_created is True
            assert changed_created is True
            assert original.document_id != changed.document_id
            assert original.filename == changed.filename == filename
            assert indexed_document_ids == set(document_ids)
            delete_vectors.assert_not_called()
            assert {
                document.document_id
                for document in (
                    db.query(KnowledgeDocument)
                    .filter_by(filename=filename)
                    .all()
                )
            } == set(document_ids)
        finally:
            for document_id in document_ids:
                cleanup_test_document(db, document_id)


def test_same_filename_and_content_is_idempotent():
    filename = f"idempotent_{uuid.uuid4().hex}.md"
    content = unique_content(
        "This guide explains how a customer can update account settings."
    )

    with SessionLocal() as db:
        document_id = None
        try:
            with patch(
                "app.services.document_service.upsert_chunks"
            ) as upsert:
                first, first_created = ingest_document(
                    db,
                    filename,
                    content,
                )
                repeated, repeated_created = ingest_document(
                    db,
                    filename,
                    content,
                )

            document_id = first.document_id
            assert first_created is True
            assert repeated_created is False
            assert repeated.document_id == first.document_id
            assert repeated.filename == filename
            assert (
                db.query(KnowledgeDocument)
                .filter_by(filename=filename)
                .count()
                == 1
            )
            upsert.assert_called_once()
        finally:
            if document_id:
                cleanup_test_document(db, document_id)


def test_failed_changed_content_upload_preserves_existing_document():
    filename = f"failed_update_{uuid.uuid4().hex}.md"
    original_content = unique_content(
        "The existing guide explains how to verify a payment receipt."
    )
    changed_content = unique_content(
        "The changed guide explains how to request a payment refund."
    )
    attempted_document_ids = []
    indexed_document_ids = set()

    def upsert_with_second_attempt_failure(
        document_id,
        _filename,
        _chunks,
    ):
        attempted_document_ids.append(document_id)
        indexed_document_ids.add(document_id)
        if len(attempted_document_ids) == 2:
            raise RuntimeError("FAKE_CHANGED_CONTENT_UPSERT_FAILURE")

    def cleanup_vectors(document_id):
        indexed_document_ids.discard(document_id)

    with SessionLocal() as db:
        original_document_id = None
        try:
            with patch(
                "app.services.document_service.upsert_chunks",
                side_effect=upsert_with_second_attempt_failure,
            ), patch(
                "app.services.document_service.delete_document_vectors",
                side_effect=cleanup_vectors,
            ) as delete_vectors:
                original, created = ingest_document(
                    db,
                    filename,
                    original_content,
                )
                original_document_id = original.document_id

                with pytest.raises(
                    RuntimeError,
                    match="FAKE_CHANGED_CONTENT_UPSERT_FAILURE",
                ):
                    ingest_document(
                        db,
                        filename,
                        changed_content,
                    )

            failed_document_id = attempted_document_ids[1]
            assert created is True
            assert failed_document_id != original_document_id
            delete_vectors.assert_called_once_with(failed_document_id)
            assert indexed_document_ids == {original_document_id}
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=original_document_id)
                .first()
                is not None
            )
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=failed_document_id)
                .first()
                is None
            )
        finally:
            if original_document_id:
                cleanup_test_document(db, original_document_id)


def build_text_pdf(page_texts):
    import fitz

    pdf = fitz.open()
    for text in page_texts:
        page = pdf.new_page(width=900, height=1200)
        if text:
            remaining_space = page.insert_textbox(
                fitz.Rect(36, 36, 860, 1164),
                text,
                fontsize=8,
            )
            assert remaining_space >= 0

    content = pdf.tobytes()
    pdf.close()
    return content


def create_isolated_document_database(database_path):
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(
        URL.create("sqlite", database=str(database_path)),
        connect_args={"timeout": 15},
    )
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        connection.commit()

    KnowledgeDocument.__table__.create(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def run_coordinated_concurrent_uploads(
    database_path,
    uploads,
    upsert_side_effect,
    cleanup_side_effect,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.services import document_service

    engine, session_factory = create_isolated_document_database(
        database_path
    )
    second_lookup_complete = Event()
    first_upload_complete = Event()

    class CoordinatedQuery:
        def __init__(self, query, role, db, coordinate_lookup):
            self.query = query
            self.role = role
            self.db = db
            self.coordinate_lookup = coordinate_lookup
            self.content_hash_lookup = False

        def filter_by(self, **kwargs):
            if "content_hash" in kwargs:
                self.content_hash_lookup = self.coordinate_lookup()
            self.query = self.query.filter_by(**kwargs)
            return self

        def first(self):
            result = self.query.first()
            if self.content_hash_lookup:
                if result is not None:
                    raise AssertionError(
                        "Both concurrent uploads must observe the initial "
                        "duplicate check as empty"
                    )

                if self.role == "first":
                    if not second_lookup_complete.wait(timeout=15):
                        raise TimeoutError(
                            "Second upload did not reach duplicate check"
                        )
                else:
                    second_lookup_complete.set()
                    if not first_upload_complete.wait(timeout=15):
                        raise TimeoutError(
                            "First upload did not finish"
                        )
                    self.db.rollback()

            return result

    def upload(role, filename, content):
        db = session_factory()
        original_query = db.query
        hash_lookup_count = 0

        def coordinate_lookup():
            nonlocal hash_lookup_count
            hash_lookup_count += 1
            return hash_lookup_count == 1

        def coordinated_query(*entities):
            query = original_query(*entities)
            if entities == (KnowledgeDocument,):
                return CoordinatedQuery(
                    query,
                    role,
                    db,
                    coordinate_lookup,
                )
            return query

        db.query = coordinated_query
        try:
            document, created = document_service.ingest_document(
                db,
                filename,
                content,
            )
            return {
                "status": "created",
                "document_id": document.document_id,
                "created": created,
            }
        except Exception as error:
            return {"status": "error", "error": error}
        finally:
            if role == "first":
                first_upload_complete.set()
            db.close()

    with patch.object(
        document_service,
        "upsert_chunks",
        side_effect=upsert_side_effect,
    ), patch.object(
        document_service,
        "delete_document_vectors",
        side_effect=cleanup_side_effect,
    ):
        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(
                upload,
                "first",
                uploads[0][0],
                uploads[0][1],
            )
            second_future = executor.submit(
                upload,
                "second",
                uploads[1][0],
                uploads[1][1],
            )
            results = {
                "first": first_future.result(timeout=30),
                "second": second_future.result(timeout=30),
            }

    return engine, session_factory, results


def test_multipage_pdf_ingestion_chunks_extracted_text_with_document_id(
    tmp_path,
):
    from app.config import settings
    from app.services.document_service import extract_text

    total_words = settings.chunk_size + settings.chunk_overlap + 20
    first_page_count = total_words // 2
    first_page_words = [
        f"pageoneword{index}"
        for index in range(first_page_count)
    ]
    second_page_words = [
        f"pagetwoword{index}"
        for index in range(total_words - first_page_count)
    ]
    first_page_text = "\n".join(
        " \t ".join(first_page_words[index:index + 8])
        for index in range(0, len(first_page_words), 8)
    )
    second_page_text = "\n".join(
        " ".join(second_page_words[index:index + 8])
        for index in range(0, len(second_page_words), 8)
    )
    content = build_text_pdf([first_page_text, second_page_text])
    extracted_text = extract_text("pages.pdf", content)
    words = extracted_text.split()
    captured = {}

    with SessionLocal() as db:
        document_id = None
        try:
            def capture_upsert(target_id, filename, chunks):
                captured["document_id"] = target_id
                captured["filename"] = filename
                captured["chunks"] = chunks

            with patch(
                "app.services.document_service.upsert_chunks",
                side_effect=capture_upsert,
            ):
                document, created = ingest_document(
                    db,
                    "pages.pdf",
                    content,
                )

            document_id = document.document_id
            chunks = captured["chunks"]
            assert created is True
            assert document.chunk_count == len(chunks)
            assert captured["document_id"] == document.document_id
            assert captured["filename"] == "pages.pdf"
            assert len(chunks) >= 2
            assert any(
                word.startswith("pageoneword")
                for chunk in chunks
                for word in chunk["text"].split()
            )
            assert any(
                word.startswith("pagetwoword")
                for chunk in chunks
                for word in chunk["text"].split()
            )
            assert chunks[0]["metadata"]["start_word"] == 0
            assert chunks[-1]["metadata"]["end_word"] == len(words)
            for chunk in chunks:
                start = chunk["metadata"]["start_word"]
                end = chunk["metadata"]["end_word"]
                assert chunk["text"].split() == words[start:end]
                assert end > start
        finally:
            if document_id:
                cleanup_test_document(db, document_id)


def test_empty_pdf_upload_is_rejected_without_metadata():
    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks"
        ) as upsert:
            with pytest.raises(ValueError, match="Uploaded file is empty"):
                ingest_document(db, "empty.pdf", b"")

        upsert.assert_not_called()
        assert (
            db.query(KnowledgeDocument)
            .filter_by(filename="empty.pdf")
            .count()
            == 0
        )


def test_pdf_without_extractable_text_is_rejected_without_metadata():
    import fitz

    pdf = fitz.open()
    page = pdf.new_page()
    page.draw_rect(
        fitz.Rect(72, 72, 300, 300),
        color=None,
        fill=(0, 0, 0),
    )
    content = pdf.tobytes()
    pdf.close()

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks"
        ) as upsert:
            with pytest.raises(
                ValueError,
                match="insufficient extractable text",
            ):
                ingest_document(db, "image_only.pdf", content)

        upsert.assert_not_called()
        assert (
            db.query(KnowledgeDocument)
            .filter_by(filename="image_only.pdf")
            .count()
            == 0
        )


def test_pdf_with_misleading_signature_is_rejected():
    content = b"%PDF-1.7\nThis is not a valid PDF body."

    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks"
        ) as upsert:
            with pytest.raises(
                ValueError,
                match="Invalid or malformed PDF document",
            ):
                ingest_document(db, "misleading.pdf", content)

        upsert.assert_not_called()
        assert (
            db.query(KnowledgeDocument)
            .filter_by(filename="misleading.pdf")
            .count()
            == 0
        )


def test_txt_ingestion_preserves_unicode_and_chunks_metadata():
    content = (
        "ग्राहक support के लिए password reset करें.\r\n"
        "\tPayment कट गया, लेकिन ticket confirm नहीं हुआ।\n"
        "Special characters: ₹ & <tag> 'quoted' \"text\".\x00\n"
        "Please refresh the page and try again."
    ).encode("utf-8")
    captured = {}

    with SessionLocal() as db:
        document_id = None
        try:
            def capture_upsert(target_id, filename, chunks):
                captured["document_id"] = target_id
                captured["filename"] = filename
                captured["chunks"] = chunks

            with patch(
                "app.services.document_service.upsert_chunks",
                side_effect=capture_upsert,
            ):
                document, created = ingest_document(
                    db,
                    "unicode.txt",
                    content,
                )

            document_id = document.document_id
            chunks = captured["chunks"]
            joined_text = " ".join(chunk["text"] for chunk in chunks)
            assert created is True
            assert captured["document_id"] == document.document_id
            assert captured["filename"] == "unicode.txt"
            assert document.chunk_count == len(chunks)
            assert "ग्राहक" in joined_text
            assert "password" in joined_text
            assert "नहीं" in joined_text
            assert "₹" in joined_text
            assert "\x00" not in joined_text
            assert chunks[0]["metadata"]["start_word"] == 0
            assert chunks[-1]["metadata"]["end_word"] == len(
                joined_text.split()
            )
            for chunk in chunks:
                assert (
                    chunk["metadata"]["end_word"]
                    > chunk["metadata"]["start_word"]
                )
        finally:
            if document_id:
                cleanup_test_document(db, document_id)


@pytest.mark.parametrize(
    "filename,content,error_message",
    [
        ("empty.txt", b"", "Uploaded file is empty"),
        ("invalid_utf8.txt", b"\xff\xfe\xfa\xff", "valid UTF-8"),
    ],
)
def test_invalid_txt_upload_is_rejected_without_metadata(
    filename,
    content,
    error_message,
):
    with SessionLocal() as db:
        with patch(
            "app.services.document_service.upsert_chunks"
        ) as upsert:
            with pytest.raises(ValueError, match=error_message):
                ingest_document(db, filename, content)

        upsert.assert_not_called()
        assert (
            db.query(KnowledgeDocument)
            .filter_by(filename=filename)
            .count()
            == 0
        )


def test_large_txt_upload_within_configured_limit_is_ingested():
    import asyncio
    from io import BytesIO

    from fastapi import UploadFile
    from starlette.datastructures import Headers

    from app.config import settings
    from app.main import upload_document

    max_bytes = settings.max_upload_mb * 1024 * 1024
    target_bytes = min(1024 * 1024, max_bytes - 1)
    unit = b"large support instructions "
    content = unit * (target_bytes // len(unit))
    filename = f"large_{uuid.uuid4().hex}.txt"
    upload = UploadFile(
        filename=filename,
        file=BytesIO(content),
        headers=Headers({"content-type": "text/plain"}),
    )

    with SessionLocal() as db:
        document_id = None
        try:
            with patch(
                "app.services.document_service.upsert_chunks"
            ) as upsert:
                result = asyncio.run(
                    upload_document(
                        upload,
                        db,
                        SimpleNamespace(),
                    )
                )

            document_id = result["document_id"]
            assert len(content) <= max_bytes
            assert result["filename"] == filename
            assert result["status"] == "Indexed"
            assert result["duplicate"] is False
            assert result["chunk_count"] > 1
            upsert.assert_called_once()
        finally:
            if document_id:
                cleanup_test_document(db, document_id)


def test_concurrent_identical_uploads_recover_unique_content_hash_race(
    tmp_path,
):
    content = unique_content(
        "This concurrent upload guide contains enough content "
        "to pass validation and exercise duplicate hash handling."
    )
    upserted_document_ids = []
    cleanup_document_ids = []

    def upsert(document_id, _filename, _chunks):
        upserted_document_ids.append(document_id)

    def cleanup(document_id):
        cleanup_document_ids.append(document_id)

    engine, session_factory, results = run_coordinated_concurrent_uploads(
        tmp_path / "same-content.db",
        [
            ("same_content_a.txt", content),
            ("same_content_b.txt", content),
        ],
        upsert,
        cleanup,
    )

    try:
        assert results["first"]["status"] == "created"
        assert results["first"]["created"] is True
        assert results["second"]["status"] == "created"
        assert results["second"]["created"] is False
        assert (
            results["second"]["document_id"]
            == results["first"]["document_id"]
        )
        assert len(upserted_document_ids) == 1
        assert cleanup_document_ids == []

        with session_factory() as db:
            documents = db.query(KnowledgeDocument).all()
            assert len(documents) == 1
            assert documents[0].document_id == results["first"]["document_id"]
    finally:
        engine.dispose()


def test_postgres_content_hash_conflict_matches_only_its_unique_index():
    from sqlalchemy.exc import IntegrityError

    from app.services.document_service import _is_content_hash_conflict

    content_hash_indexes = {
        index.name
        for index in KnowledgeDocument.__table__.indexes
        if index.unique
        and tuple(column.name for column in index.columns)
        == ("content_hash",)
    }
    assert len(content_hash_indexes) == 1
    content_hash_index = next(iter(content_hash_indexes))

    class FakePostgresError(Exception):
        def __init__(self, sqlstate, constraint_name):
            super().__init__("simulated database error")
            self.sqlstate = sqlstate
            self.diag = SimpleNamespace(
                constraint_name=constraint_name
            )

    content_hash_violation = IntegrityError(
        "INSERT",
        {},
        FakePostgresError("23505", content_hash_index),
    )
    unrelated_unique_violation = IntegrityError(
        "INSERT",
        {},
        FakePostgresError("23505", "ix_knowledge_documents_document_id"),
    )
    non_unique_violation = IntegrityError(
        "INSERT",
        {},
        FakePostgresError("23503", content_hash_index),
    )

    assert _is_content_hash_conflict(content_hash_violation) is True
    assert _is_content_hash_conflict(unrelated_unique_violation) is False
    assert _is_content_hash_conflict(non_unique_violation) is False


def test_content_hash_conflict_without_visible_winner_reraises_original():
    import sqlite3
    from sqlalchemy.exc import IntegrityError

    content = unique_content(
        "This guide is long enough to reach document persistence "
        "and exercise a disappearing duplicate conflict."
    )
    original_error = IntegrityError(
        "INSERT",
        {},
        sqlite3.IntegrityError(
            "UNIQUE constraint failed: knowledge_documents.content_hash"
        ),
    )

    with SessionLocal() as db:
        original_query = db.query
        original_rollback = db.rollback
        events = []
        flush_failed = False

        def fail_flush():
            nonlocal flush_failed
            events.append("flush")
            flush_failed = True
            raise original_error

        def tracked_rollback():
            events.append("rollback")
            original_rollback()

        def tracked_query(*entities):
            if flush_failed:
                events.append("recovery_query")
            return original_query(*entities)

        with patch.object(db, "flush", side_effect=fail_flush), patch.object(
            db, "rollback", side_effect=tracked_rollback
        ), patch.object(
            db, "query", side_effect=tracked_query
        ), patch(
            "app.services.document_service.upsert_chunks"
        ) as upsert, patch(
            "app.services.document_service.delete_document_vectors"
        ) as cleanup:
            with pytest.raises(IntegrityError) as raised:
                ingest_document(db, "vanished_duplicate.md", content)

        assert raised.value is original_error
        assert events == ["flush", "rollback", "recovery_query"]
        upsert.assert_not_called()
        cleanup.assert_not_called()


def test_unrelated_document_id_integrity_error_is_rolled_back_and_reraised():
    import uuid as uuid_module
    from sqlalchemy.exc import IntegrityError

    fixed_document_id = "11111111-1111-4111-8111-111111111111"
    content = unique_content(
        "This content differs from the existing record and is used "
        "to trigger an unrelated document identity conflict."
    )

    with SessionLocal() as db:
        existing = KnowledgeDocument(
            document_id=fixed_document_id,
            filename="existing_document.md",
            content_hash="a" * 64,
            status="Indexed",
        )
        db.add(existing)
        db.commit()

        try:
            with patch(
                "app.models.uuid.uuid4",
                return_value=uuid_module.UUID(fixed_document_id),
            ), patch(
                "app.services.document_service.upsert_chunks"
            ) as upsert, patch(
                "app.services.document_service.delete_document_vectors"
            ) as cleanup:
                with pytest.raises(IntegrityError) as raised:
                    ingest_document(
                        db,
                        "different_content.md",
                        content,
                    )

            assert "knowledge_documents.document_id" in str(
                raised.value.orig
            )
            upsert.assert_not_called()
            cleanup.assert_not_called()
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=fixed_document_id)
                .count()
                == 1
            )
        finally:
            cleanup_test_document(db, fixed_document_id)


@pytest.mark.parametrize("same_filename", [False, True])
def test_concurrent_different_content_uploads_keep_document_ids_isolated(
    tmp_path,
    same_filename,
):
    content_one = unique_content(
        "The first concurrent guide explains invoice downloads "
        "and account billing history."
    )
    content_two = unique_content(
        "The second concurrent guide explains password recovery "
        "and account access troubleshooting."
    )
    filename_one = "shared.md" if same_filename else "first.md"
    filename_two = "shared.md" if same_filename else "second.md"
    vector_document_ids = set()
    cleanup_document_ids = []

    def upsert(document_id, _filename, _chunks):
        vector_document_ids.add(document_id)

    def cleanup(document_id):
        cleanup_document_ids.append(document_id)

    engine, session_factory, results = run_coordinated_concurrent_uploads(
        tmp_path / f"different-content-{same_filename}.db",
        [
            (filename_one, content_one),
            (filename_two, content_two),
        ],
        upsert,
        cleanup,
    )

    try:
        assert results["first"]["status"] == "created"
        assert results["second"]["status"] == "created"
        document_ids = {
            results["first"]["document_id"],
            results["second"]["document_id"],
        }
        assert len(document_ids) == 2
        assert vector_document_ids == document_ids
        assert cleanup_document_ids == []

        with session_factory() as db:
            documents = db.query(KnowledgeDocument).all()
            assert {document.document_id for document in documents} == (
                document_ids
            )
            assert len(documents) == 2
            if same_filename:
                assert {document.filename for document in documents} == {
                    "shared.md"
                }
    finally:
        engine.dispose()


def test_concurrent_upload_failure_cleans_only_its_partial_vectors(
    tmp_path,
):
    content_one = unique_content(
        "The successful concurrent document contains support "
        "instructions for billing invoices and receipts."
    )
    content_two = unique_content(
        "The failing concurrent document contains support "
        "instructions for refund requests and payment status."
    )
    vector_document_ids = set()
    cleanup_document_ids = []
    upserted_document_ids = []

    def upsert(document_id, _filename, _chunks):
        upserted_document_ids.append(document_id)
        vector_document_ids.add(document_id)
        if len(upserted_document_ids) == 2:
            raise RuntimeError("FAKE_CONCURRENT_PARTIAL_UPSERT_FAILURE")

    def cleanup(document_id):
        cleanup_document_ids.append(document_id)
        vector_document_ids.discard(document_id)

    engine, session_factory, results = run_coordinated_concurrent_uploads(
        tmp_path / "concurrent-failure.db",
        [
            ("successful.md", content_one),
            ("failing.md", content_two),
        ],
        upsert,
        cleanup,
    )

    try:
        successful_id = results["first"]["document_id"]
        failed_id = upserted_document_ids[1]
        assert results["first"]["status"] == "created"
        assert results["second"]["status"] == "error"
        assert isinstance(results["second"]["error"], RuntimeError)
        assert str(results["second"]["error"]) == (
            "FAKE_CONCURRENT_PARTIAL_UPSERT_FAILURE"
        )
        assert successful_id != failed_id
        assert cleanup_document_ids == [failed_id]
        assert vector_document_ids == {successful_id}

        with session_factory() as db:
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=successful_id)
                .first()
                is not None
            )
            assert (
                db.query(KnowledgeDocument)
                .filter_by(document_id=failed_id)
                .first()
                is None
            )
    finally:
        engine.dispose()
