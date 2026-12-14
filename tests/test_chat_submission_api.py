import asyncio
import csv
import io
import json
import re
import tempfile
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from app.core.security import hash_password
from app.core.settings import Settings
from app.main import create_app
from app.schemas.chat import (
    ChatSubmissionCreate,
    ChatSubmissionRecord,
    ChatSubmissionReview,
    ParsedTranscript,
    TranscriptParseRun,
)
from app.schemas.jobs import Job, JobCreate
from app.services.auth import (
    ParticipantAccount,
    ParticipantAccountRepository,
    ResearcherAccount,
    ResearcherAccountRepository,
)
from app.services.chat_downloads import (
    chat_download_filename,
    new_artifact,
    transcript_download_filename,
)
from app.services.chat_imports import ChatImportRepository, ChatImportSession
from app.services.chats import (
    ChatSubmissionRepository,
    ChatSubmissionService,
    ChatUploadFile,
    ChatUploadRepository,
    ChatUploadService,
    MongoChatSubmissionRepository,
    build_chat_archive,
    available_chat_submissions,
    store_chat_submission,
)
from app.services.jobs import JobRepository, QueueWorker
from app.services.transcript_runs import (
    TranscriptParseRunRepository,
    build_transcript_archive,
)
from fastapi.testclient import TestClient


class InMemoryParticipants(ParticipantAccountRepository):
    def __init__(self, chat_consent: bool) -> None:
        self.chat_lock: str | None = None
        self.account = ParticipantAccount(
            "participant-1",
            "01012345678",
            hash_password("password-2026"),
            False,
            chat_consent,
            "초등",
        )

    async def find_by_phone(self, phone: str) -> ParticipantAccount | None:
        return self.account if phone == self.account.phone else None

    async def find_by_id(self, participant_id: str) -> ParticipantAccount | None:
        return self.account if participant_id == self.account.participant_id else None

    async def update_password(self, participant_id: str, password_hash: str) -> bool:
        return False

    async def acquire_chat_submission_lock(self, participant_id: str, token: str) -> bool:
        if self.chat_lock is not None:
            return False
        self.chat_lock = token
        return True

    async def release_chat_submission_lock(self, participant_id: str, token: str) -> None:
        if self.chat_lock == token:
            self.chat_lock = None

    async def create(
        self,
        phone: str,
        password_hash: str,
        chat_consent: bool = False,
        school_level: str | None = None,
    ) -> bool:
        return False

    async def create_imported(
        self, phone: str, password_hash: str, name: str, school_level: str, grade: int
    ) -> bool:
        return False

    async def list_participants(self) -> list[ParticipantAccount]:
        return [self.account]


class InMemoryJobs(JobRepository):
    def __init__(self) -> None:
        self.jobs: list[Job] = []

    async def has_participant_chat_job(self, participant_id: str) -> bool:
        return any(
            job.job_type == "chat_submission"
            and job.payload.get("participantId") == participant_id
            and job.status in {"queued", "processing", "completed"}
            for job in self.jobs
        )

    async def enqueue(self, job: JobCreate) -> Job:
        existing = next(
            (
                item
                for item in self.jobs
                if item.job_type == job.job_type
                and item.idempotency_key == job.idempotency_key
            ),
            None,
        )
        if existing is not None:
            return existing
        queued = Job(
            id=str(len(self.jobs) + 1),
            job_type=job.job_type,
            idempotency_key=job.idempotency_key,
            payload=job.payload,
            status="queued",
            attempts=0,
            created_at=datetime.now(UTC),
        )
        self.jobs.append(queued)
        return queued

    async def get(self, job_id: str) -> Job | None:
        return next((job for job in self.jobs if job.id == job_id), None)

    async def recover_interrupted(self, max_attempts: int = 3) -> int:
        return 0

    async def claim_next(self) -> Job | None:
        for index, job in enumerate(self.jobs):
            if job.status == "queued":
                claimed = job.model_copy(
                    update={"status": "processing", "attempts": job.attempts + 1}
                )
                self.jobs[index] = claimed
                return claimed
        return None

    async def complete(self, job_id: str) -> None:
        self._update(job_id, status="completed")

    async def retry(self, job_id: str, error: str) -> None:
        self._update(job_id, status="queued", error=error)

    async def fail(self, job_id: str, error: str) -> None:
        self._update(job_id, status="failed", error=error)

    def _update(self, job_id: str, **changes: object) -> None:
        for index, job in enumerate(self.jobs):
            if job.id == job_id:
                self.jobs[index] = job.model_copy(update=changes)
                return
        raise AssertionError(f"Unknown job: {job_id}")


class InMemoryTranscriptParseRuns(TranscriptParseRunRepository):
    def __init__(self) -> None:
        self.runs: list[TranscriptParseRun] = []

    async def create(
        self, submission_id: str, parser_name: str, parser_version: str
    ) -> TranscriptParseRun:
        run = TranscriptParseRun(
            runId=str(len(self.runs) + 1),
            submissionId=submission_id,
            status="queued",
            parserName=parser_name,
            parserVersion=parser_version,
            schemaVersion="transcript-v1",
            createdAt=datetime.now(UTC),
        )
        self.runs.append(run)
        return run

    async def get(self, run_id: str) -> TranscriptParseRun | None:
        return next((run for run in self.runs if run.run_id == run_id), None)

    async def latest(self, submission_id: str) -> TranscriptParseRun | None:
        return next(
            (
                run
                for run in reversed(self.runs)
                if run.submission_id == submission_id and run.status == "completed"
            ),
            None,
        )

    async def active(self, submission_id: str) -> TranscriptParseRun | None:
        return next(
            (
                run
                for run in reversed(self.runs)
                if run.submission_id == submission_id
                and run.status in {"queued", "processing"}
            ),
            None,
        )

    async def complete(
        self,
        run_id: str,
        parser_name: str,
        parser_version: str,
        normalized_json: dict[str, Any],
        warnings: list[str],
        status: str = "completed",
    ) -> None:
        self._update(
            run_id,
            status=status,
            parser_name=parser_name,
            parser_version=parser_version,
            normalized_json=normalized_json,
            warnings=warnings,
            completed_at=datetime.now(UTC),
        )

    async def fail(self, run_id: str, error: str, warnings: list[str], source_error_code: str | None = None) -> None:
        self._update(
            run_id,
            status="failed",
            error=error,
            source_error_code=source_error_code,
            warnings=warnings,
            completed_at=datetime.now(UTC),
        )

    def _update(self, run_id: str, **changes: object) -> None:
        for index, run in enumerate(self.runs):
            if run.run_id == run_id:
                self.runs[index] = run.model_copy(update=changes)
                return
        raise AssertionError(f"Unknown parse run: {run_id}")


class InMemoryChatSubmissions(ChatSubmissionRepository):
    def __init__(self) -> None:
        self.submissions: list[ChatSubmissionRecord] = []

    async def create_submission(self, submission: ChatSubmissionRecord) -> None:
        self.submissions.append(submission)

    async def has_participant_submission(self, participant_id: str) -> bool:
        return any(item.participant_id == participant_id for item in self.submissions)

    async def get_by_id(self, submission_id: str) -> ChatSubmissionRecord | None:
        return next(
            (submission for submission in self.submissions
             if submission.submission_id == submission_id
             and submission.status in {"active", "deletion_requested"}),
            None,
        )

    async def list_submissions(
        self, submission_point: str | None = None, status: str = "active"
    ) -> list[ChatSubmissionRecord]:
        return [
            submission
            for submission in self.submissions
            if (
                submission_point is None
                or submission.submission_point == submission_point
            )
            and submission.status == status
        ]

    async def list_for_participant(
        self, participant_id: str
    ) -> list[ChatSubmissionRecord]:
        return [
            submission
            for submission in self.submissions
            if submission.participant_id == participant_id
        ]

    async def request_deletion(self, submission_id: str, participant_id: str) -> bool:
        for index, submission in enumerate(self.submissions):
            if (
                submission.submission_id == submission_id
                and submission.participant_id == participant_id
                and submission.status == "active"
            ):
                self.submissions[index] = submission.model_copy(
                    update={
                        "status": "deletion_requested",
                        "deletion_requested_at": datetime.now(UTC),
                    }
                )
                return True
        return False

    async def restore_deletion(self, submission_id: str, participant_id: str) -> bool:
        for index, submission in enumerate(self.submissions):
            if (
                submission.submission_id == submission_id
                and submission.participant_id == participant_id
                and submission.status == "deletion_requested"
            ):
                self.submissions[index] = submission.model_copy(
                    update={"status": "active", "deletion_requested_at": None}
                )
                return True
        return False

    async def get_for_deletion(self, submission_id: str) -> ChatSubmissionRecord | None:
        return next(
            (
                submission
                for submission in self.submissions
                if submission.submission_id == submission_id
                and submission.status == "deletion_requested"
            ),
            None,
        )

    async def remove(self, submission_id: str) -> bool:
        for index, submission in enumerate(self.submissions):
            if (
                submission.submission_id == submission_id
                and submission.status == "deletion_requested"
            ):
                self.submissions.pop(index)
                return True
        return False

    async def update_transcript(
        self, submission_id: str, transcript: ParsedTranscript
    ) -> bool:
        for index, submission in enumerate(self.submissions):
            if submission.submission_id == submission_id:
                self.submissions[index] = submission.model_copy(
                    update={"transcript": transcript}
                )
                return True
        return False

    async def update_review(
        self, submission_id: str, review: ChatSubmissionReview
    ) -> bool:
        for index, submission in enumerate(self.submissions):
            if (
                submission.submission_id == submission_id
                and submission.status == "active"
            ):
                self.submissions[index] = submission.model_copy(
                    update={"review": review}
                )
                return True
        return False

    async def clear_review(self, submission_id: str) -> bool:
        for index, submission in enumerate(self.submissions):
            if (
                submission.submission_id == submission_id
                and submission.status == "active"
            ):
                self.submissions[index] = submission.model_copy(update={"review": None})
                return True
        return False


class InMemoryChatUploads(ChatUploadRepository):
    def __init__(self) -> None:
        self.files: dict[str, tuple[str, bytes, dict[str, object]]] = {}

    async def upload(
        self, filename: str, data: bytes, metadata: dict[str, object]
    ) -> str:
        file_id = str(len(self.files) + 1)
        self.files[file_id] = (filename, data, metadata)
        return file_id

    async def delete(self, file_id: str) -> None:
        self.files.pop(file_id, None)

    async def download_to_path(self, file_id: str, target: Path) -> None:
        target.write_bytes(self.files[file_id][1])

    async def read_bytes(self, file_id: str) -> tuple[str, bytes, dict[str, object]]:
        return self.files[file_id]


class InMemoryChatImports(ChatImportRepository):
    def __init__(self, chunk_size: int = 8) -> None:
        self.chunk_size = chunk_size
        self.sessions: dict[str, ChatImportSession] = {}
        self.chunks: dict[str, dict[int, bytes]] = {}
        self.sha256_values: set[tuple[str, str]] = set()

    async def create(
        self,
        participant_id: str,
        submission_point: str,
        filename: str,
        tool: str,
        source_type: str,
        content_type: str,
        size: int,
    ) -> ChatImportSession:
        upload_id = f"upload-{len(self.sessions) + 1}"
        session = ChatImportSession(
            upload_id,
            participant_id,
            submission_point,
            filename,
            tool,
            source_type,
            content_type,
            size,
            self.chunk_size,
            (size + self.chunk_size - 1) // self.chunk_size,
        )
        self.sessions[upload_id] = session
        self.chunks[upload_id] = {}
        return session

    async def get(self, upload_id: str) -> ChatImportSession | None:
        session = self.sessions.get(upload_id)
        if session is None:
            return None
        return replace(session, uploaded_chunks=tuple(sorted(self.chunks[upload_id])))

    async def put_chunk(self, upload_id: str, number: int, data: bytes) -> None:
        session = await self.get(upload_id)
        if session is None:
            raise ValueError("업로드 세션을 찾을 수 없습니다.")
        existing = self.chunks[upload_id].get(number)
        if existing is not None and existing != data:
            raise ValueError("이미 저장된 chunk와 내용이 다릅니다.")
        self.chunks[upload_id][number] = data

    async def write_to_path(self, upload_id: str, target: Path) -> None:
        session = await self.get(upload_id)
        if session is None or session.uploaded_chunks != tuple(
            range(session.total_chunks)
        ):
            raise ValueError("아직 업로드되지 않은 chunk가 있습니다.")
        target.write_bytes(
            b"".join(
                self.chunks[upload_id][number] for number in range(session.total_chunks)
            )
        )

    async def has_sha256(
        self, participant_id: str, archive_sha256: str, upload_ids: list[str]
    ) -> bool:
        return (participant_id, archive_sha256) in self.sha256_values

    async def has_submission(self, submission_id: str) -> bool:
        return False

    async def finalize_file(
        self, upload_id: str, archive_sha256: str, metadata: dict[str, Any]
    ) -> str:
        session = self.sessions[upload_id]
        self.sha256_values.add((session.participant_id, archive_sha256))
        return upload_id

    async def mark_completed(self, upload_id: str, submission_id: str) -> None:
        self.sessions[upload_id] = replace(
            self.sessions[upload_id],
            status="completed",
            submission_id=submission_id,
        )

    async def discard(self, upload_id: str) -> None:
        self.sessions.pop(upload_id, None)
        self.chunks.pop(upload_id, None)


class InMemoryResearchers(ResearcherAccountRepository):
    def __init__(self) -> None:
        self.account = ResearcherAccount(
            "researcher-1",
            "researcher",
            hash_password("researcher-password"),
            "researcher",
        )

    async def find_by_username(self, username: str) -> ResearcherAccount | None:
        return self.account if username == self.account.username else None

    async def ensure_bootstrap(self, username: str, password_hash: str) -> None:
        return None

    async def create(self, username: str, password_hash: str, role: str) -> str | None:
        return None


def _app(
    chat_consent: bool,
    transcript_runs: TranscriptParseRunRepository | None = None,
    chat_imports: ChatImportRepository | None = None,
) -> tuple[object, InMemoryJobs, InMemoryChatSubmissions, InMemoryChatUploads]:
    from types import SimpleNamespace
    from app.services.application_settings import default_survey_rounds

    class AdmissionSettings:
        paused = False
        chat_paused = False

        async def participation_settings(self):
            return {"participation_paused": self.paused, "chat_submissions_paused": self.chat_paused}

        async def survey_rounds(self, t1_open):
            return default_survey_rounds(t1_open)

    class CompletedSurveys:
        async def list_definitions(self):
            return []

        async def get(self, survey_round, survey_version):
            return SimpleNamespace(spec={"part": 2})

        async def list_versions_for_participant(self, participant_id, survey_round):
            return ["completed-part2"] if survey_round == 1 else []

    jobs = InMemoryJobs()
    submissions = InMemoryChatSubmissions()
    uploads = InMemoryChatUploads()
    app = create_app(
        Settings(
            "test", None, "ai_us_test", (), "test-secret-at-least-thirty-two-bytes", 60
        ),
        participant_account_repository=InMemoryParticipants(chat_consent),
        application_settings_repository=AdmissionSettings(),
        researcher_account_repository=InMemoryResearchers(),
        job_repository=jobs,
        chat_submission_repository=submissions,
        chat_upload_repository=uploads,
        chat_import_repository=chat_imports,
        transcript_parse_run_repository=transcript_runs,
        survey_definition_repository=CompletedSurveys(),
        survey_response_repository=CompletedSurveys(),
    )
    return app, jobs, submissions, uploads


def test_researcher_resumable_takeout_import_accepts_retried_chunks() -> None:
    imports = InMemoryChatImports()
    app, _, submissions, _ = _app(True, chat_imports=imports)
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("Takeout/내 활동/Gemini 앱/내활동.html", "Gemini activity")
    content = archive_buffer.getvalue()

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        initialized = client.post(
            "/api/v1/researcher/chat-submission-imports",
            headers=headers,
            json={
                "phone": "010-1234-5678",
                "submissionPoint": "afterRound1",
                "tool": "gemini",
                "filename": "takeout.zip",
                "contentType": "application/zip",
                "size": len(content),
            },
        )
        upload_id = initialized.json()["uploadId"]
        chunks = [
            content[offset : offset + imports.chunk_size]
            for offset in range(0, len(content), imports.chunk_size)
        ]
        for number, chunk in enumerate(chunks):
            response = client.put(
                f"/api/v1/researcher/chat-submission-imports/{upload_id}/chunks/{number}",
                headers={**headers, "Content-Type": "application/octet-stream"},
                content=chunk,
            )
            assert response.status_code == 204
        retried = client.put(
            f"/api/v1/researcher/chat-submission-imports/{upload_id}/chunks/0",
            headers={**headers, "Content-Type": "application/octet-stream"},
            content=chunks[0],
        )
        completed = client.post(
            f"/api/v1/researcher/chat-submission-imports/{upload_id}/complete",
            headers=headers,
            json={"uploadIds": [upload_id]},
        )

    assert initialized.status_code == 201
    assert retried.status_code == 204
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"
    assert len(submissions.submissions) == 1
    assert submissions.submissions[0].attachments[0].file_id == upload_id


def test_researcher_claude_import_accepts_valid_export() -> None:
    imports = InMemoryChatImports()
    app, _, submissions, _ = _app(True, chat_imports=imports)
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr(
            "conversations.json",
            json.dumps(
                [
                    {
                        "uuid": "claude-conversation-1",
                        "name": "테스트",
                        "chat_messages": [
                            {
                                "uuid": "message-1",
                                "sender": "human",
                                "text": "질문",
                                "created_at": "2026-09-28T01:00:00.000Z",
                            }
                        ],
                    }
                ]
            ).encode(),
        )
    content = archive_buffer.getvalue()

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        initialized = client.post(
            "/api/v1/researcher/chat-submission-imports",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={
                "phone": "01012345678",
                "submissionPoint": "afterRound1",
                "tool": "claude",
                "filename": "conversations-000.zip",
                "contentType": "application/zip",
                "size": len(content),
            },
        )
        upload_id = initialized.json()["uploadId"]
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        for number, offset in enumerate(range(0, len(content), imports.chunk_size)):
            uploaded = client.put(
                f"/api/v1/researcher/chat-submission-imports/{upload_id}/chunks/{number}",
                headers={**headers, "Content-Type": "application/octet-stream"},
                content=content[offset : offset + imports.chunk_size],
            )
            assert uploaded.status_code == 204
        completed = client.post(
            f"/api/v1/researcher/chat-submission-imports/{upload_id}/complete",
            headers=headers,
            json={"uploadIds": [upload_id]},
        )

    assert initialized.status_code == 201
    assert completed.status_code == 200
    assert submissions.submissions[0].tool == "claude"


def test_researcher_grok_import_rejects_unrelated_json_zip() -> None:
    imports = InMemoryChatImports()
    app, _, submissions, _ = _app(True, chat_imports=imports)
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("grok.json", json.dumps({"items": []}).encode())
    content = archive_buffer.getvalue()

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        initialized = client.post(
            "/api/v1/researcher/chat-submission-imports",
            headers=headers,
            json={
                "phone": "01012345678",
                "submissionPoint": "afterRound1",
                "tool": "grok",
                "filename": "grok.zip",
                "contentType": "application/zip",
                "size": len(content),
            },
        )
        upload_id = initialized.json()["uploadId"]
        for number, offset in enumerate(range(0, len(content), imports.chunk_size)):
            uploaded = client.put(
                f"/api/v1/researcher/chat-submission-imports/{upload_id}/chunks/{number}",
                headers={**headers, "Content-Type": "application/octet-stream"},
                content=content[offset : offset + imports.chunk_size],
            )
            assert uploaded.status_code == 204
        completed = client.post(
            f"/api/v1/researcher/chat-submission-imports/{upload_id}/complete",
            headers=headers,
            json={"uploadIds": [upload_id]},
        )

    assert completed.status_code == 422
    assert "올바른 Grok 대화 내보내기" in completed.json()["detail"]
    assert submissions.submissions == []


def test_researcher_image_import_preserves_selected_order() -> None:
    imports = InMemoryChatImports()
    app, _, submissions, _ = _app(True, chat_imports=imports)
    images = [
        ("second.png", b"\x89PNG\r\n\x1a\nsecond"),
        ("first.png", b"\x89PNG\r\n\x1a\nfirst"),
    ]

    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        upload_ids = []
        for filename, content in images:
            initialized = client.post(
                "/api/v1/researcher/chat-submission-imports",
                headers=headers,
                json={
                    "phone": "01012345678",
                    "submissionPoint": "afterRound4",
                    "tool": "zeta",
                    "filename": filename,
                    "contentType": "image/png",
                    "size": len(content),
                },
            )
            assert initialized.status_code == 201
            upload_id = initialized.json()["uploadId"]
            upload_ids.append(upload_id)
            for number, offset in enumerate(range(0, len(content), imports.chunk_size)):
                response = client.put(
                    f"/api/v1/researcher/chat-submission-imports/{upload_id}/chunks/{number}",
                    headers={**headers, "Content-Type": "application/octet-stream"},
                    content=content[offset : offset + imports.chunk_size],
                )
                assert response.status_code == 204
        completed = client.post(
            f"/api/v1/researcher/chat-submission-imports/{upload_ids[0]}/complete",
            headers=headers,
            json={"uploadIds": upload_ids},
        )

    assert completed.status_code == 200
    assert len(submissions.submissions) == 1
    submission = submissions.submissions[0]
    assert submission.source_type == "image"
    assert submission.tool == "zeta"
    assert [attachment.filename for attachment in submission.attachments] == [
        "second.png",
        "first.png",
    ]


def _seed_legacy_upload(app, submissions, uploads, submission_id, tool, filename):
    service = ChatUploadService(app.state.participant_account_repository, submissions, uploads)
    asyncio.run(service.submit(
        "participant-1", "afterRound1", "file", tool, submission_id,
        [ChatUploadFile(filename=filename, content_type="application/zip", data=b"PK\x03\x04example")],
    ))


def test_queued_legacy_participant_submission_is_parsed_and_saved() -> None:
    app, jobs, submissions, _ = _app(True)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/participant/login",
            json={
                "phone": "01012345678",
                "password": "password-2026",
                "audience": "elementary",
            },
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        job = asyncio.run(ChatSubmissionService(app.state.participant_account_repository, jobs).submit(
            "participant-1", ChatSubmissionCreate.model_validate({
                "submissionPoint": "afterRound1",
                "sourceType": "text",
                "rawInput": "사용자: 안녕하세요\nAI: 반가워요",
                "submissionId": "chat-1",
            }),
        ))
        worker = QueueWorker(
            jobs,
            {
                "chat_submission": lambda payload: store_chat_submission(
                    payload, submissions
                )
            },
        )
        assert asyncio.run(worker.process_one()) is True
        status_response = client.get(
            f"/api/v1/submission-jobs/{job.id}",
            headers=headers,
        )

    assert status_response.json()["status"] == "completed"
    assert submissions.submissions[0].raw_input == "사용자: 안녕하세요\nAI: 반가워요"
    assert submissions.submissions[0].transcript.status == "parsed"


def test_paused_chat_lock_blocks_overlap_and_releases_after_invalid_upload():
    app, _, submissions, _ = _app(True)
    with TestClient(app) as client:
        app.state.application_settings_repository.paused = True
        login = client.post("/api/v1/auth/participant/login", json={
            "phone": "01012345678", "password": "password-2026", "audience": "elementary",
        })
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        participants = app.state.participant_account_repository
        participants.chat_lock = "other-request"
        payload = {"submissionPoint": "afterRound1", "sourceType": "text", "rawInput": "hello", "submissionId": "overlap"}
        assert client.post("/api/v1/chat-submissions", headers=headers, json=payload).status_code == 409
        assert participants.chat_lock == "other-request"
        participants.chat_lock = None
        invalid = client.post("/api/v1/chat-submissions/uploads", headers=headers,
            data={"tool": "chatgpt", "submissionPoint": "afterRound1", "sourceType": "file", "submissionId": "bad-upload"},
            files={"files": ("export.txt", b"invalid", "text/plain")})
        assert invalid.status_code == 422
        assert participants.chat_lock is None
        uploaded = client.post("/api/v1/chat-submissions/uploads", headers=headers,
            data={"tool": "zeta", "submissionPoint": "afterRound1", "sourceType": "image", "submissionId": "good-upload"},
            files={"files": ("chat.png", b"png-data", "image/png")})
        assert uploaded.status_code == 202, uploaded.json()
        assert len(submissions.submissions) == 1
        assert participants.chat_lock is None
        assert client.post("/api/v1/chat-submissions", headers=headers, json=payload).status_code == 422
        assert participants.chat_lock is None


def test_unavailable_pause_policy_blocks_writes_but_preserves_login_and_history():
    app, jobs, submissions, uploads = _app(True)
    with TestClient(app) as client:
        app.state.application_settings_repository.participation_settings = AsyncMock(side_effect=TimeoutError("settings unavailable"))
        login = client.post("/api/v1/auth/participant/login", json={
            "phone": "01012345678", "password": "password-2026", "audience": "elementary",
        })
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        assert client.get("/api/v1/applications/status").status_code == 503
        assert client.get("/api/v1/chat-submissions/mine", headers=headers).status_code == 200
        assert client.post("/api/v1/chat-submissions", headers=headers, json={
            "submissionPoint": "afterRound1", "sourceType": "text", "rawInput": "hello", "submissionId": "unavailable",
        }).status_code == 503
        assert client.post("/api/v1/chat-submissions/uploads", headers=headers,
            data={"tool": "chatgpt", "submissionPoint": "afterRound1", "sourceType": "file", "submissionId": "unavailable-upload"},
            files={"files": ("export.zip", b"not read", "application/zip")}).status_code == 503
        assert client.post("/api/v1/survey-responses", headers=headers, json={
            "surveyRound": 1, "surveyVersion": "part2", "answers": {}, "submissionId": "unavailable-survey",
        }).status_code == 503
        assert not jobs.jobs and not submissions.submissions and not uploads.files


def test_paused_participation_keeps_login_and_allows_additional_chat_submission():
    app, _, submissions, uploads = _app(True)
    with TestClient(app) as client:
        app.state.application_settings_repository.paused = True
        public = client.get("/api/v1/applications/status")
        assert public.json()["participationPaused"] is True
        rejected_signup = client.post("/api/v1/applications", json={
            "gender": "여", "grade": "중학교 2학년", "phone": "01012345678", "guardianPhone": "01098765432",
            "consents": {"documentRead": True, "survey": True, "chat": False, "participant": True, "guardian": True},
        })
        assert rejected_signup.status_code == 403
        assert rejected_signup.json()["detail"] == public.json()["notice"]
        login = client.post("/api/v1/auth/participant/login", json={
            "phone": "01012345678", "password": "password-2026", "audience": "elementary",
        })
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        rejected_survey = client.post("/api/v1/survey-responses", headers=headers, json={
            "surveyRound": 1, "surveyVersion": "completed-part2", "answers": {}, "submissionId": "paused-survey",
        })
        assert rejected_survey.status_code == 403
        rejected_progress = client.put("/api/v1/survey-progress", headers=headers, json={
            "surveyRound": 1, "surveyVersion": "completed-part2", "answers": {}, "revision": 0,
            "completedPage": 0, "nextPage": 1, "totalPages": 1, "clientSavedAt": datetime.now(UTC).isoformat(),
        })
        assert rejected_progress.status_code == 403
        status = client.get("/api/v1/participant/survey-status", headers=headers).json()
        assert status["completedRounds"] == [1]
        assert not any(status["surveyRoundsOpen"].values())
        assert {status["surveyRoundStates"][str(round_number)] for round_number in [1, 2, 3]} == {"paused"}
        assert status["surveyRoundStates"]["4"] == "closed"
        assert status["chatSubmissionAllowed"] is True
        payload = {
            "submissionPoint": "afterRound1", "sourceType": "image",
            "tool": "zeta", "submissionId": "pause-first",
        }
        files = {"files": ("chat.png", b"png-data", "image/png")}
        assert client.post("/api/v1/chat-submissions/uploads", headers=headers, data=payload, files=files).status_code == 202
        status = client.get("/api/v1/participant/survey-status", headers=headers).json()
        assert status["chatSubmissionAllowed"] is True
        payload["submissionId"] = "pause-second"
        assert client.post("/api/v1/chat-submissions/uploads", headers=headers, data=payload, files=files).status_code == 202
        assert len(submissions.submissions) == len(uploads.files) == 2

        app.state.application_settings_repository.chat_paused = True
        payload["submissionId"] = "after-chat-closure"
        for paused in (True, False):
            app.state.application_settings_repository.paused = paused
            assert client.get("/api/v1/applications/status").json()["chatSubmissionsPaused"] is True
            status = client.get("/api/v1/participant/survey-status", headers=headers).json()
            assert status["chatSubmissionsPaused"] is True
            assert status["completedRounds"] == [1]
            assert status["chatSubmissionAllowed"] is False
            rejected = client.post("/api/v1/chat-submissions/uploads", headers=headers, data=payload, files=files)
            assert rejected.status_code == 403
            assert rejected.json()["detail"] == status["chatSubmissionUnavailableReason"]
            assert client.get("/api/v1/chat-submissions/mine", headers=headers).status_code == 200
        assert len(submissions.submissions) == len(uploads.files) == 2


def test_upload_uses_highest_completed_active_round_instead_of_requested_point(monkeypatch):
    app, _, submissions, _ = _app(True)
    completed_rounds = [2, 3]

    async def survey_status(request, participant_id):
        return {"completedRounds": completed_rounds, "participationPaused": True,
                "chatSubmissionAllowed": True}

    monkeypatch.setattr("app.api.chats._survey_status", survey_status)
    with TestClient(app) as client:
        app.state.application_settings_repository.paused = True
        login = client.post("/api/v1/auth/participant/login", json={
            "phone": "01012345678", "password": "password-2026", "audience": "elementary",
        })
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        for rounds, requested, expected in [([2, 3], 2, 3), ([2, 4], 3, 2), ([1], 2, 1)]:
            completed_rounds[:] = rounds
            response = client.post("/api/v1/chat-submissions/uploads", headers=headers,
                data={"tool": "zeta", "submissionPoint": f"afterRound{requested}",
                      "sourceType": "image", "submissionId": f"classified-{expected}"},
                files={"files": ("chat.png", b"png-data", "image/png")})
            assert response.status_code == 202, response.json()
            assert submissions.submissions[-1].submission_point == f"afterRound{expected}"


def test_paused_participation_allows_existing_chat_but_blocks_incomplete_survey():
    app, _, submissions, _ = _app(True)
    with TestClient(app) as client:
        app.state.application_settings_repository.paused = True
        login = client.post("/api/v1/auth/participant/login", json={
            "phone": "01012345678", "password": "password-2026", "audience": "elementary",
        })
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        submissions.submissions.append(ChatSubmissionRecord(
            submissionId="existing", participantId="participant-1", submissionPoint="afterRound1",
            sourceType="text", rawInput="", transcript=ParsedTranscript(
                status="placeholder", parserVersion="test", messages=[], plainText="", warnings=[]),
            submittedAt=datetime.now(UTC), status="deletion_requested",
        ))
        status = client.get("/api/v1/participant/survey-status", headers=headers).json()
        assert status["chatSubmissionAllowed"] is True
        assert status["chatSubmissionUnavailableReason"] == ""
        app.state.survey_response_repository.list_versions_for_participant = AsyncMock(return_value=[])
        response = client.post("/api/v1/chat-submissions", headers=headers, json={
            "submissionPoint": "afterRound1", "sourceType": "text",
            "rawInput": "User: hello\nAI: hi", "submissionId": "incomplete",
        })
        assert response.status_code == 403
        assert "설문" in response.json()["detail"]
        assert client.get("/api/v1/chat-submissions/mine", headers=headers).status_code == 200


def test_original_archive_includes_deletion_requested_attachments_only_when_requested() -> (
    None
):
    uploads = InMemoryChatUploads()
    file_id = asyncio.run(uploads.upload("original.txt", b"original", {}))
    submission = ChatSubmissionRecord(
        submissionId="chat-deletion-requested",
        participantId="participant-1",
        submissionPoint="afterRound1",
        sourceType="file",
        rawInput="",
        transcript=ParsedTranscript(
            status="placeholder",
            parserVersion="v1",
            messages=[],
            plainText="",
            warnings=[],
        ),
        submittedAt=datetime.now(UTC),
        attachments=[
            {
                "fileId": file_id,
                "filename": "original.txt",
                "contentType": "text/plain",
                "size": 8,
            }
        ],
        status="deletion_requested",
    )
    with tempfile.TemporaryDirectory() as directory:
        bulk_path = Path(directory) / "bulk.zip"
        original_path = Path(directory) / "original.zip"
        assert asyncio.run(build_chat_archive([submission], uploads, bulk_path)) == 0
        assert (
            asyncio.run(
                build_chat_archive(
                    [submission],
                    uploads,
                    original_path,
                    include_deletion_requested=True,
                )
            )
            == 1
        )
        with zipfile.ZipFile(original_path) as archive:
            assert archive.read("chat-deletion-requested/original.txt") == b"original"


def test_original_download_uses_target_lookup_and_rechecks_consent() -> None:
    for submission_status in ("active", "deletion_requested"):
        app, _, submissions, uploads = _app(True)
        file_id = asyncio.run(uploads.upload("original.txt", b"original", {}))
        submissions.submissions.append(
            ChatSubmissionRecord(
                submissionId="target-chat", participantId="participant-1",
                submissionPoint="afterRound1", sourceType="file", rawInput="",
                transcript=ParsedTranscript(status="placeholder", parserVersion="test", messages=[], plainText="", warnings=[]),
                submittedAt=datetime.now(UTC), status=submission_status,
                attachments=[{"fileId": file_id, "filename": "original.txt", "contentType": "text/plain", "size": 8}],
            )
        )
        submissions.list_submissions = AsyncMock(side_effect=AssertionError("Single-file downloads must not list all submissions"))
        submissions.get_by_id = AsyncMock(wraps=submissions.get_by_id)
        with TestClient(app) as client:
            login = client.post("/api/v1/auth/researcher/login", json={"username": "researcher", "password": "researcher-password"})
            headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
            path = "/api/v1/researcher/chat-submissions/files/target-chat/download"
            response = client.get(path, headers=headers)
            assert response.status_code == 200
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                assert archive.read("target-chat/original.txt") == b"original"
            assert submissions.get_by_id.await_count == 2
            assert all(call.args == ("target-chat",) for call in submissions.get_by_id.await_args_list)
            assert client.get("/api/v1/researcher/chat-submissions/files/missing/download", headers=headers).status_code == 404

            participants = app.state.participant_account_repository
            download_to_path = uploads.download_to_path

            async def withdraw_during_read(file_id: str, target: Path) -> None:
                await download_to_path(file_id, target)
                participants.account = replace(participants.account, chat_consent=False, chat_restricted_before=datetime.now(UTC))

            uploads.download_to_path = withdraw_during_read
            submissions.get_by_id.reset_mock()
            assert client.get(path, headers=headers).status_code == 409
            assert submissions.get_by_id.await_count == 2
            submissions.list_submissions.assert_not_awaited()


def test_mongo_preview_reader_uses_metadata_only_and_preserves_parse_headers() -> None:
    from types import SimpleNamespace
    from bson import ObjectId

    document = {"_id": ObjectId(), "participant_id": "participant-1", "submission_point": "afterRound2",
                "source_type": "file", "tool": "gemini", "submitted_at": datetime.now(UTC),
                "transcript": {"status": "invalid_source", "parser_version": "source-validation-v1",
                               "source_error_code": "wrong_service_export"}, "attachments": []}

    class Cursor:
        def sort(self, key, direction):
            assert (key, direction) == ("submitted_at", 1)
            return self

        def __aiter__(self):
            async def values():
                yield document
            return values()

    calls = []
    def find(filters, *, projection):
        calls.append((filters, projection))
        assert not any(key in projection for key in ("raw_input", "transcript", "transcript.messages",
                                                     "transcript.plain_text", "transcript.compressedJson"))
        return Cursor()

    records = asyncio.run(MongoChatSubmissionRepository(SimpleNamespace(find=find)).list_preview_submissions("afterRound2"))
    assert calls[0][0]["submission_point"] == "afterRound2"
    assert records[0].transcript.status == "invalid_source"
    assert records[0].transcript.source_error_code == "wrong_service_export"
    assert records[0].transcript.messages == [] and records[0].raw_input == ""


def test_mongo_submission_lookup_uses_id_and_preserves_legacy_and_deletion_statuses() -> None:
    from types import SimpleNamespace
    from bson import ObjectId

    identifier = ObjectId()
    collection = SimpleNamespace(find_one=AsyncMock())
    repository = MongoChatSubmissionRepository(collection)
    for submission_status in (None, "active", "deletion_requested"):
        document = {
            "_id": identifier, "participant_id": "participant-1",
            "submission_point": "afterRound1", "source_type": "file", "raw_input": "",
            "transcript": {"status": "placeholder", "parserVersion": "test", "messages": [], "plainText": "", "warnings": []},
            "submitted_at": datetime.now(UTC),
        }
        if submission_status is not None:
            document["status"] = submission_status
        collection.find_one.reset_mock()
        collection.find_one.return_value = document
        record = asyncio.run(repository.get_by_id(str(identifier)))
        assert record is not None and record.status == (submission_status or "active")
        collection.find_one.assert_awaited_once_with({
            "_id": identifier,
            "$or": [{"status": {"$in": ["active", "deletion_requested"]}}, {"status": {"$exists": False}}],
        })
    collection.find_one.reset_mock()
    assert asyncio.run(repository.get_by_id("invalid-id")) is None
    collection.find_one.assert_not_awaited()
    collection.find_one.return_value = None
    assert asyncio.run(repository.get_by_id(str(identifier))) is None


def test_bulk_chat_download_filename_uses_kst() -> None:
    assert chat_download_filename(datetime(2026, 9, 22, 15, 4, 5, tzinfo=UTC)) == (
        "chat-submissions_2026-09-23_00-04-05.zip"
    )
    assert transcript_download_filename(
        datetime(2026, 9, 22, 15, 4, 5, tzinfo=UTC)
    ) == ("transcripts_2026-09-23_00-04-05.zip")


def test_transcript_archive_auto_parses_and_stores_separate_csv_files() -> None:
    submissions = InMemoryChatSubmissions()
    uploads = InMemoryChatUploads()
    runs = InMemoryTranscriptParseRuns()
    for submission_id, conversation_id in (
        ("submission-a", "grok-a"),
        ("submission-b", "grok-b"),
    ):
        export = {
            "conversations": [
                {
                    "conversation": {"id": conversation_id, "title": conversation_id},
                    "responses": [
                        {
                            "response": {
                                "sender": "human",
                                "message": conversation_id,
                                "create_time": {
                                    "$date": {"$numberLong": "1700000000000"}
                                },
                            }
                        }
                    ],
                }
            ]
        }
        content = json.dumps(export).encode()
        file_id = asyncio.run(uploads.upload(f"{conversation_id}.json", content, {}))
        asyncio.run(
            submissions.create_submission(
                ChatSubmissionRecord(
                    submissionId=submission_id,
                    participantId="participant-1",
                    submissionPoint="afterRound1",
                    sourceType="file",
                    tool="grok",
                    rawInput=f"{conversation_id}.json",
                    transcript=ParsedTranscript(
                        status="placeholder",
                        parserVersion="attachment-v1",
                        messages=[],
                        plainText="",
                        warnings=[],
                    ),
                    submittedAt=datetime.now(UTC),
                    attachments=[
                        {
                            "fileId": file_id,
                            "filename": f"{conversation_id}.json",
                            "contentType": "application/json",
                            "size": len(content),
                        }
                    ],
                )
            )
        )

    with tempfile.TemporaryDirectory() as directory:
        archive_path = Path(directory) / "transcripts.zip"
        completed, failed = asyncio.run(
            build_transcript_archive(
                submissions.submissions, submissions, uploads, runs, archive_path
            )
        )
        with zipfile.ZipFile(archive_path) as archive:
            assert sorted(archive.namelist()) == [
                "transcript-submission-a.csv",
                "transcript-submission-b.csv",
            ]
            assert "grok_grok-a" in archive.read("transcript-submission-a.csv").decode(
                "utf-8-sig"
            )
            assert "grok_grok-b" in archive.read("transcript-submission-b.csv").decode(
                "utf-8-sig"
            )

    assert (completed, failed) == (2, 0)
    assert all(
        submission.transcript.status == "parsed"
        for submission in submissions.submissions
    )


def test_transcript_archive_records_unsupported_files_without_dummy_transcript() -> (
    None
):
    submissions = InMemoryChatSubmissions()
    uploads = InMemoryChatUploads()
    runs = InMemoryTranscriptParseRuns()
    file_id = asyncio.run(uploads.upload("screen.png", b"png-data", {}))
    asyncio.run(
        submissions.create_submission(
            ChatSubmissionRecord(
                submissionId="image-submission",
                participantId="participant-1",
                submissionPoint="afterRound1",
                sourceType="image",
                tool="other",
                rawInput="screen.png",
                transcript=ParsedTranscript(
                    status="placeholder",
                    parserVersion="attachment-v1",
                    messages=[],
                    plainText="",
                    warnings=[],
                ),
                submittedAt=datetime(2026, 9, 22, 15, 4, 5, tzinfo=UTC),
                attachments=[
                    {
                        "fileId": file_id,
                        "filename": "screen.png",
                        "contentType": "image/png",
                        "size": 8,
                    }
                ],
            )
        )
    )

    with tempfile.TemporaryDirectory() as directory:
        archive_path = Path(directory) / "transcripts.zip"
        completed, failed = asyncio.run(
            build_transcript_archive(
                submissions.submissions,
                submissions,
                uploads,
                runs,
                archive_path,
                {"participant-1": ("01012345678", "초등", 3)},
            )
        )
        with zipfile.ZipFile(archive_path) as archive:
            assert archive.namelist() == ["parse-failures.csv"]
            failure_csv = archive.read("parse-failures.csv").decode("utf-8-sig")

    assert (completed, failed) == (0, 1)
    rows = list(csv.DictReader(io.StringIO(failure_csv)))
    assert len(rows) == 1
    assert rows[0] | {"reason": ""} == {
        "submissionId": "image-submission",
        "participantId": "participant-1",
        "제출 회차": "대화문 1 (1차 후)",
        "학교급": "초등",
        "학년": "3",
        "휴대폰": "01012345678",
        "제출일": "2026. 09. 23.",
        "platform": "other",
        "reason": "",
    }
    assert "parser adapter" in rows[0]["reason"]


def test_participant_without_chat_consent_cannot_submit() -> None:
    app, _, _, _ = _app(False)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/participant/login",
            json={
                "phone": "01012345678",
                "password": "password-2026",
                "audience": "elementary",
            },
        )
        response = client.post(
            "/api/v1/chat-submissions",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={
                "submissionPoint": "afterRound1",
                "sourceType": "text",
                "rawInput": "사용자: 안녕하세요",
                "submissionId": "chat-2",
            },
        )

    assert response.status_code == 403


def test_legacy_snake_case_transcript_fields_are_accepted() -> None:
    transcript = ParsedTranscript.model_validate(
        {
            "status": "placeholder",
            "parser_version": "attachment-v1",
            "messages": [],
            "plain_text": "",
            "warnings": ["원본 파일"],
        }
    )

    assert transcript.parser_version == "attachment-v1"
    assert transcript.plain_text == ""


def test_researcher_can_export_completed_chat_submission() -> None:
    app, _, submissions, _ = _app(True)
    with TestClient(app) as client:
        asyncio.run(store_chat_submission(
            {
                "participantId": "participant-1",
                "submissionPoint": "afterRound4",
                "sourceType": "text",
                "rawInput": "사용자: 마지막 대화",
                "submissionId": "chat-3",
            },
            submissions,
        ))
        researcher_login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        export = client.get(
            "/api/v1/researcher/exports/chat-submissions",
            headers={
                "Authorization": f"Bearer {researcher_login.json()['accessToken']}"
            },
            params={"submission_point": "afterRound4"},
        )

    assert export.status_code == 200
    assert "마지막 대화" not in export.text
    assert "participant-1,01012345678,초등,,afterRound4,text" in export.text
    assert re.fullmatch(
        r'attachment; filename="C2_all_status_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.csv"',
        export.headers["content-disposition"],
    )


def test_chat_preview_pages_reach_old_submissions_and_keep_legacy_response() -> None:
    app, _, submissions, _ = _app(True)
    for index in range(205):
        asyncio.run(submissions.create_submission(ChatSubmissionRecord(
            submissionId=f"page-{index}", participantId="participant-1", submissionPoint="afterRound1",
            sourceType="text", rawInput="synthetic", submittedAt=datetime.now(UTC),
            transcript=ParsedTranscript(status="placeholder", parserVersion="v1", messages=[], plainText="", warnings=[]),
        )))
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/researcher/login", json={"username": "researcher", "password": "researcher-password"})
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        path = "/api/v1/researcher/chat-submission-previews"
        legacy = client.get(path, headers=headers).json()
        pages = [client.get(path, headers=headers, params={"page": page}).json() for page in (1, 2, 3)]
        assert len(legacy) == 100
        assert [len(page["items"]) for page in pages] == [100, 100, 5]
        assert all(page["total"] == 205 and page["pageSize"] == 100 for page in pages)
        identifiers = [item["submissionId"] for page in pages for item in page["items"]]
        assert len(set(identifiers)) == 205
        assert identifiers[0] == "page-204" and identifiers[-1] == "page-0"
        assert client.get(path, headers=headers, params={"page": 0}).status_code == 422
        assert client.get(path, headers=headers, params={"page": 999}).json()["page"] == 3
        empty = client.get(path, headers=headers, params={"page": 2, "submission_point": "afterRound4"}).json()
        assert empty["items"] == [] and empty["total"] == 0 and empty["page"] == 1


def test_researcher_can_review_submission_and_filter_preview() -> None:
    app, _, submissions, _ = _app(True)
    asyncio.run(
        submissions.create_submission(
            ChatSubmissionRecord(
                submissionId="review-chat",
                participantId="participant-1",
                submissionPoint="afterRound1",
                sourceType="text",
                rawInput="검토할 대화",
                transcript=ParsedTranscript(
                    status="parsed",
                    parserVersion="v1",
                    messages=[],
                    plainText="검토할 대화",
                    warnings=[],
                ),
                submittedAt=datetime.now(UTC),
            )
        )
    )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        before = client.get(
            "/api/v1/researcher/chat-submission-previews", headers=headers
        )
        reviewed = client.patch(
            "/api/v1/researcher/chat-submissions/review-chat/review",
            headers=headers,
            json={"status": "duplicate", "note": "매크로 의심으로 어뷰징 참가자"},
        )
        after = client.get(
            "/api/v1/researcher/chat-submission-previews", headers=headers
        )
        reviewed_only = client.get(
            "/api/v1/researcher/chat-submission-previews",
            headers=headers,
            params={"review_filter": "reviewed"},
        )
        cleared = client.delete(
            "/api/v1/researcher/chat-submissions/review-chat/review",
            headers=headers,
        )
        unreviewed_again = client.get(
            "/api/v1/researcher/chat-submission-previews", headers=headers
        )

    assert [row["submissionId"] for row in before.json()] == ["review-chat"]
    assert reviewed.status_code == 200
    assert reviewed.json()["status"] == "duplicate"
    assert reviewed.json()["note"] == "매크로 의심으로 어뷰징 참가자"
    assert after.json() == []
    assert [row["submissionId"] for row in reviewed_only.json()] == ["review-chat"]
    assert cleared.status_code == 204
    assert [row["submissionId"] for row in unreviewed_again.json()] == ["review-chat"]


def test_other_review_requires_note() -> None:
    app, _, _, _ = _app(True)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        response = client.patch(
            "/api/v1/researcher/chat-submissions/missing/review",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={"status": "other", "note": "  "},
        )

    assert response.status_code == 422


def test_withdrawal_hides_and_blocks_content_without_deleting_or_overwriting_reviews() -> None:
    from datetime import timedelta

    app, _, submissions, _ = _app(True, InMemoryTranscriptParseRuns())
    submitted_at = datetime.now(UTC) - timedelta(days=1)
    record = ChatSubmissionRecord(
        submissionId="withdrawn-chat", participantId="participant-1",
        submissionPoint="afterRound1", sourceType="text", rawInput="retained original",
        transcript=ParsedTranscript(status="parsed", parserVersion="test", messages=[], plainText="retained", warnings=[]),
        submittedAt=submitted_at,
        review=ChatSubmissionReview(status="incentive_paid", note="keep payment memo", updatedAt=submitted_at, updatedBy="researcher-1"),
    )
    submissions.submissions.append(record)
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/researcher/login", json={"username": "researcher", "password": "researcher-password"})
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        participants = app.state.participant_account_repository
        original = participants.account
        cutoff = datetime.now(UTC)
        participants.account = replace(original, chat_consent=False, chat_restricted_before=cutoff)
        for review_filter in ("unreviewed", "all", "reviewed", "incentive_paid"):
            assert client.get("/api/v1/researcher/chat-submission-previews", headers=headers, params={"review_filter": review_filter}).json() == []
        hidden = client.get("/api/v1/researcher/chat-submission-previews", headers=headers, params={"review_filter": "consent_restricted"})
        assert hidden.status_code == 200
        assert hidden.json()[0]["consentRestricted"] is True
        assert hidden.json()[0]["filenames"] == []
        assert hidden.json()[0]["review"]["note"] == "keep payment memo"
        for path in (
            "/chat-submissions/files/withdrawn-chat/download",
            "/chat-submissions/withdrawn-chat/latest-parse",
            "/chat-submissions/withdrawn-chat/latest-parse/download?format=json",
            "/chat-submissions/withdrawn-chat/latest-parse/download?format=csv",
            "/chat-submissions/withdrawn-chat/parse-runs/some-run",
        ):
            assert client.get("/api/v1/researcher" + path, headers=headers).status_code == 409
        assert client.post("/api/v1/researcher/chat-submissions/withdrawn-chat/parse", headers=headers).status_code == 409
        participants.account = replace(participants.account, chat_consent=True)
        assert asyncio.run(available_chat_submissions([record], participants)) == []
        future = record.model_copy(update={"submission_id": "new-chat", "submitted_at": cutoff + timedelta(seconds=1)})
        assert asyncio.run(available_chat_submissions([record, future], participants)) == [future]
        participants.account = replace(participants.account, chat_restricted_before=None)
        restored = client.get("/api/v1/researcher/chat-submission-previews", headers=headers, params={"review_filter": "all"})
        assert restored.json()[0]["submissionId"] == "withdrawn-chat"
        assert restored.json()[0]["review"]["status"] == "incentive_paid"
        assert submissions.submissions == [record]
        assert record.raw_input == "retained original"


def test_completed_archives_recheck_consent_including_during_file_read() -> None:
    from datetime import timedelta

    for job_type, route in (("chat_download", "download-jobs"), ("transcript_download", "transcript-download-jobs")):
        app, jobs, submissions, _ = _app(True)
        record = ChatSubmissionRecord(
            submissionId="archived-chat", participantId="participant-1",
            submissionPoint="afterRound1", sourceType="text", rawInput="original",
            transcript=ParsedTranscript(status="parsed", parserVersion="test", messages=[], plainText="", warnings=[]),
            submittedAt=datetime.now(UTC) - timedelta(days=1),
        )
        submissions.submissions.append(record)
        job = asyncio.run(jobs.enqueue(JobCreate(job_type=job_type, idempotency_key="archive", payload={})))
        with TestClient(app) as client:
            login = client.post("/api/v1/auth/researcher/login", json={"username": "researcher", "password": "researcher-password"})
            headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
            artifacts, uploads = AsyncMock(), AsyncMock()
            artifact = new_artifact("archive", "file-id", "archive.zip", 3, ["archived-chat"])
            artifacts.get.return_value = artifact
            uploads.read_bytes.return_value = ("archive.zip", b"zip", "application/zip")
            app.state.chat_download_artifact_repository = artifacts
            app.state.chat_download_upload_repository = uploads
            path = f"/api/v1/researcher/chat-submissions/{route}/{job.id}/file"
            assert client.get(path, headers=headers).status_code == 200
            participants = app.state.participant_account_repository
            account = participants.account
            participants.account = replace(account, chat_consent=False, chat_restricted_before=datetime.now(UTC))
            uploads.read_bytes.reset_mock()
            assert client.get(path, headers=headers).status_code == 409
            uploads.read_bytes.assert_not_awaited()
            participants.account = account

            async def withdraw_during_read(_file_id):
                participants.account = replace(account, chat_consent=False, chat_restricted_before=datetime.now(UTC))
                return "archive.zip", b"zip", "application/zip"

            uploads.read_bytes.side_effect = withdraw_during_read
            assert client.get(path, headers=headers).status_code == 409
            artifacts.get.return_value = new_artifact("archive", "file-id", "legacy.zip", 3)
            assert client.get(path, headers=headers).status_code == 409


def test_worker_selection_excludes_hidden_material_for_all_and_explicit_ids() -> None:
    from datetime import timedelta
    from app.worker import select_download_submissions

    participants = InMemoryParticipants(True)
    cutoff = datetime.now(UTC)
    participants.account = replace(participants.account, chat_restricted_before=cutoff)
    repository = InMemoryChatSubmissions()
    old = ChatSubmissionRecord(
        submissionId="old", participantId="participant-1", submissionPoint="afterRound1",
        sourceType="text", rawInput="retained", submittedAt=cutoff - timedelta(days=1),
        transcript=ParsedTranscript(status="parsed", parserVersion="test", messages=[], plainText="", warnings=[]),
    )
    future = old.model_copy(update={"submission_id": "new", "submitted_at": cutoff + timedelta(seconds=1)})
    repository.submissions.extend([old, future])
    for payload in ({"reviewFilter": "all"}, {"submissionIds": ["old", "new"], "reviewFilter": "all"}, {"schoolLevel": "초등", "reviewFilter": "all"}):
        assert asyncio.run(select_download_submissions(payload, repository, participants)) == [future]
    assert asyncio.run(select_download_submissions({"submissionIds": ["old"]}, repository, participants)) == []
    participants.account = replace(participants.account, chat_consent=False)
    assert asyncio.run(select_download_submissions({"reviewFilter": "all"}, repository, participants)) == []


def test_parse_does_not_publish_when_consent_is_withdrawn_during_processing() -> None:
    from app.services.transcript_runs import process_transcript_parse
    import pytest

    participants = InMemoryParticipants(True)
    consented = participants.account
    withdrawn = replace(consented, chat_consent=False, chat_restricted_before=datetime.now(UTC))
    participants.find_by_id = AsyncMock(side_effect=[consented, withdrawn])
    submissions = InMemoryChatSubmissions()
    record = ChatSubmissionRecord(
        submissionId="parse-withdrawal", participantId="participant-1", submissionPoint="afterRound1",
        sourceType="text", rawInput="retained original", submittedAt=datetime.now(UTC),
        transcript=ParsedTranscript(status="parsed", parserVersion="test", messages=[], plainText="", warnings=[]),
    )
    submissions.submissions.append(record)
    runs = InMemoryTranscriptParseRuns()
    run = asyncio.run(runs.create(record.submission_id, "text", "test"))
    with pytest.raises(ValueError, match="동의 철회"):
        asyncio.run(process_transcript_parse({"submissionId": record.submission_id, "runId": run.run_id}, submissions, InMemoryChatUploads(), runs, participants=participants))
    assert asyncio.run(runs.get(run.run_id)).status == "failed"
    assert submissions.submissions == [record]


def test_researcher_chat_export_filters_selected_submissions_and_uses_kst_filename() -> (
    None
):
    app, _, submissions, _ = _app(True)
    for submission_id, raw_input in (
        ("selected-chat", "선택한 대화"),
        ("other-chat", "제외할 대화"),
    ):
        asyncio.run(
            submissions.create_submission(
                ChatSubmissionRecord(
                    submissionId=submission_id,
                    participantId="participant-1",
                    submissionPoint="afterRound1",
                    sourceType="text",
                    rawInput=raw_input,
                    transcript=ParsedTranscript(
                        status="parsed",
                        parserVersion="v1",
                        messages=[],
                        plainText=raw_input,
                        warnings=[],
                    ),
                    submittedAt=datetime.now(UTC),
                )
            )
        )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        reviewed = client.patch(
            "/api/v1/researcher/chat-submissions/selected-chat/review",
            headers=headers,
            json={"status": "duplicate", "note": "중복 제출 확인"},
        )
        response = client.get(
            "/api/v1/researcher/exports/chat-submissions",
            headers=headers,
            params={"submission_id": "selected-chat"},
        )

    assert reviewed.status_code == 200
    assert response.status_code == 200
    assert "선택한 대화" not in response.text
    assert "제외할 대화" not in response.text
    assert "participantId,phone,schoolLevel,grade" in response.text
    assert "01012345678" in response.text
    assert "duplicate,중복 제출 확인" in response.text
    assert re.fullmatch(
        r'attachment; filename="C_all_all_status_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.csv"',
        response.headers["content-disposition"],
    )


def test_participant_can_only_submit_character_chat_images() -> None:
    app, _, submissions, uploads = _app(True)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/participant/login",
            json={
                "phone": "01012345678",
                "password": "password-2026",
                "audience": "elementary",
            },
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        upload_path = "/api/v1/chat-submissions/uploads"
        for tool in ("chatgpt", "gemini", "claude", "grok", "unknown"):
            blocked = client.post(
                upload_path,
                headers=headers,
                data={"tool": tool, "submissionPoint": "afterRound1", "sourceType": "image", "submissionId": f"blocked-{tool}"},
                files={"files": ("chat.png", b"png-data", "image/png")},
            )
            assert blocked.status_code == 422
            assert "캐릭터 챗봇" in blocked.json()["detail"]
        assert client.post(
            "/api/v1/chat-submissions",
            headers=headers,
            json={"submissionPoint": "afterRound1", "sourceType": "text", "rawInput": "hello", "submissionId": "blocked-text"},
        ).status_code == 422
        assert not submissions.submissions and not uploads.files
        zip_response = client.post(
            upload_path,
            headers=headers,
            data={
                "tool": "other",
                "submissionPoint": "afterRound1",
                "sourceType": "file",
                "submissionId": "zip-1",
            },
            files={
                "files": ("chat-export.zip", b"PK\x03\x04example", "application/zip")
            },
        )
        image_response = client.post(
            upload_path,
            headers=headers,
            data={
                "tool": "zeta",
                "submissionPoint": "afterRound4",
                "sourceType": "image",
                "submissionId": "image-1",
            },
            files=[
                ("files", ("chat-1.png", b"png-data", "image/png")),
                ("files", ("chat-2.jpg", b"jpg-data", "image/jpeg")),
            ],
        )
        for tool in ("crack", "other"):
            response = client.post(
                upload_path,
                headers=headers,
                data={"tool": tool, "submissionPoint": "afterRound1", "sourceType": "image", "submissionId": f"{tool}-1"},
                files={"files": (f"{tool}.png", b"png-data", "image/png")},
            )
            assert response.status_code == 202, response.json()
        researcher_login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        preview = client.get(
            "/api/v1/researcher/chat-submission-previews",
            headers={
                "Authorization": f"Bearer {researcher_login.json()['accessToken']}"
            },
        )

    assert zip_response.status_code == 422
    assert image_response.json() == {"submissionId": "image-1", "status": "completed"}
    assert len(uploads.files) == 4
    assert {item.tool for item in submissions.submissions} == {"zeta", "crack", "other"}
    assert [
        attachment.filename for attachment in submissions.submissions[0].attachments
    ] == [
        "chat-1.png",
        "chat-2.jpg",
    ]
    assert {item["parseStatus"] for item in preview.json()} == {"placeholder"}


def test_bulk_chat_download_job_keeps_selected_submission_ids_and_filters() -> None:
    app, jobs, _, _ = _app(True)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        response = client.post(
            "/api/v1/researcher/chat-submissions/download-jobs",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={
                "submissionIds": ["chat-a", "chat-b"],
                "submissionPoint": "afterRound1",
                "schoolLevel": "초등",
                "reviewFilter": "duplicate",
            },
        )

    assert response.status_code == 202
    assert jobs.jobs[0].job_type == "chat_download"
    assert jobs.jobs[0].payload["submissionIds"] == ["chat-a", "chat-b"]
    assert jobs.jobs[0].payload["submissionPoint"] == "afterRound1"
    assert jobs.jobs[0].payload["schoolLevel"] == "초등"
    assert jobs.jobs[0].payload["reviewFilter"] == "duplicate"


def test_bulk_transcript_download_queues_separate_job_type() -> None:
    app, jobs, _, _ = _app(True)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        response = client.post(
            "/api/v1/researcher/chat-submissions/transcript-download-jobs",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={"submissionIds": ["chat-a", "chat-b"]},
        )

    assert response.status_code == 202
    assert jobs.jobs[0].job_type == "transcript_download"
    assert jobs.jobs[0].payload["submissionIds"] == ["chat-a", "chat-b"]


def test_transcript_downloads_use_kst_timestamped_filenames() -> None:
    runs = InMemoryTranscriptParseRuns()
    run = asyncio.run(runs.create("grok-download", "grok-json", "grok-json-v1"))
    asyncio.run(
        runs.complete(
            run.run_id,
            "grok-json",
            "grok-json-v1",
            {"participantId": "participant-1", "platform": "grok", "sessions": []},
            [],
        )
    )
    app, _, submissions, _ = _app(True, runs)
    submissions.submissions.append(ChatSubmissionRecord(
        submissionId="grok-download", participantId="participant-1",
        submissionPoint="afterRound1", sourceType="text", rawInput="",
        transcript=ParsedTranscript(status="parsed", parserVersion="test", messages=[], plainText="", warnings=[]),
        submittedAt=datetime.now(UTC),
    ))
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        csv_response = client.get(
            "/api/v1/researcher/chat-submissions/grok-download/latest-parse/download?format=csv",
            headers=headers,
        )
        json_response = client.get(
            "/api/v1/researcher/chat-submissions/grok-download/latest-parse/download?format=json",
            headers=headers,
        )

    assert csv_response.status_code == 200
    assert json_response.status_code == 200
    pattern = r'attachment; filename="transcript-grok-download_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.(csv|json)"'
    assert re.fullmatch(pattern, csv_response.headers["content-disposition"])
    assert re.fullmatch(pattern, json_response.headers["content-disposition"])


def test_chat_preview_restores_persisted_parsed_transcript_status() -> None:
    app, _, submissions, _ = _app(True)
    asyncio.run(
        submissions.create_submission(
            ChatSubmissionRecord(
                submissionId="persisted-parse",
                participantId="participant-1",
                submissionPoint="afterRound1",
                sourceType="file",
                tool="grok",
                rawInput="grok.zip",
                transcript=ParsedTranscript(
                    status="parsed",
                    parserVersion="grok-json-v1",
                    messages=[{"speaker": "user", "text": "저장된 대화"}],
                    plainText="user: 저장된 대화",
                    warnings=[],
                ),
                submittedAt=datetime.now(UTC),
            )
        )
    )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        response = client.get(
            "/api/v1/researcher/chat-submission-previews",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
        )

    assert response.status_code == 200
    assert response.json()[0]["submissionId"] == "persisted-parse"
    assert response.json()[0]["parseStatus"] == "parsed"


def _source_validation_case() -> tuple[Any, ...]:
    runs = InMemoryTranscriptParseRuns()
    app, jobs, submissions, uploads = _app(True, runs)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("Takeout/내 활동/Gmail/내활동.html", '<div class="outer-cell"><div class="header-cell">Gmail</div><div class="content-cell">search</div></div>')
    content = archive.getvalue()
    uploads.files["source"] = ("takeout.zip", content, {})
    submissions.submissions.append(ChatSubmissionRecord(
        submissionId="source-validation", participantId="participant-1", submissionPoint="afterRound1",
        sourceType="file", tool="gemini", rawInput="takeout.zip", submittedAt=datetime.now(UTC),
        transcript=ParsedTranscript(status="placeholder", parserVersion="pending", messages=[], plainText="", warnings=[]),
        attachments=[{"fileId": "source", "filename": "takeout.zip", "contentType": "application/zip", "size": len(content)}],
    ))
    return app, jobs, submissions, uploads, runs


def test_invalid_source_persists_in_preview_and_blocks_new_jobs_but_allows_original_download() -> None:
    from app.services.transcript_runs import process_transcript_parse

    app, jobs, submissions, uploads, runs = _source_validation_case()
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/researcher/login", json={"username": "researcher", "password": "researcher-password"})
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        requested = client.post("/api/v1/researcher/chat-submissions/source-validation/parse", headers=headers)
        run_id = requested.json()["runId"]
        asyncio.run(process_transcript_parse({"submissionId": "source-validation", "runId": run_id}, submissions, uploads, runs))
        transcript = submissions.submissions[0].transcript
        assert transcript.status == "invalid_source"
        assert transcript.source_error_code == "wrong_service_export"
        submissions.submissions[0] = submissions.submissions[0].model_copy(update={
            "transcript": ParsedTranscript.model_validate(transcript.model_dump()),
        })
        for _ in range(2):
            preview = client.get("/api/v1/researcher/chat-submission-previews", headers=headers).json()[0]
            assert preview["parseStatus"] == "invalid_source"
            assert preview["sourceErrorCode"] == "wrong_service_export"
            assert preview["parseError"] == "다른 서비스 export"
            assert preview["attachmentCount"] == 1
            blocked = client.post("/api/v1/researcher/chat-submissions/source-validation/parse", headers=headers)
            assert blocked.status_code == 409
            assert "다른 서비스 export" in blocked.json()["detail"]
        state = client.get(f"/api/v1/researcher/chat-submissions/source-validation/parse-runs/{run_id}", headers=headers)
        assert state.json()["status"] == "failed"
        assert state.json()["sourceErrorCode"] == "wrong_service_export"
        assert len(jobs.jobs) == len(runs.runs) == 1
        original = client.get("/api/v1/researcher/chat-submissions/files/source-validation/download", headers=headers)
        assert original.status_code == 200
        with zipfile.ZipFile(io.BytesIO(original.content)) as archive:
            assert archive.testzip() is None
        participants = app.state.participant_account_repository
        participants.account = replace(participants.account, chat_consent=False, chat_restricted_before=datetime.now(UTC))
        restricted = client.get("/api/v1/researcher/chat-submission-previews?review_filter=consent_restricted", headers=headers).json()[0]
        assert restricted["parseError"] is None
        assert restricted["sourceErrorCode"] is None


def test_technical_failure_and_unsupported_export_remain_retryable() -> None:
    from app.services.transcript_runs import process_transcript_parse
    import pytest

    for unsupported in (False, True):
        app, jobs, submissions, uploads, runs = _source_validation_case()
        if unsupported:
            submissions.submissions[0] = submissions.submissions[0].model_copy(update={"tool": "perplexity"})
        else:
            uploads.read_bytes = AsyncMock(side_effect=TimeoutError("temporary storage timeout"))
        with TestClient(app) as client:
            login = client.post("/api/v1/auth/researcher/login", json={"username": "researcher", "password": "researcher-password"})
            headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
            first = client.post("/api/v1/researcher/chat-submissions/source-validation/parse", headers=headers).json()
            parsing = process_transcript_parse({"submissionId": "source-validation", "runId": first["runId"]}, submissions, uploads, runs)
            if unsupported:
                asyncio.run(parsing)
                assert runs.runs[-1].status == "warning"
            else:
                with pytest.raises(TimeoutError):
                    asyncio.run(parsing)
                assert runs.runs[-1].status == "failed"
            assert runs.runs[-1].source_error_code is None
            assert submissions.submissions[0].transcript.status == "placeholder"
            assert client.post("/api/v1/researcher/chat-submissions/source-validation/parse", headers=headers).status_code == 202
            assert len(jobs.jobs) == 2


def test_empty_export_source_error_survives_run_and_submission_storage() -> None:
    from app.services.transcript_runs import process_transcript_parse

    app, jobs, submissions, uploads, runs = _source_validation_case()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("Takeout/Gemini/MyActivity.html", "<div></div>")
    content = archive.getvalue()
    uploads.files["source"] = ("takeout.zip", content, {})
    run = asyncio.run(runs.create("source-validation", "adapter-router", "adapter-router-v1"))
    asyncio.run(process_transcript_parse({"submissionId": "source-validation", "runId": run.run_id},
                                        submissions, uploads, runs))
    transcript = ParsedTranscript.model_validate(submissions.submissions[0].transcript.model_dump())
    assert transcript.status == "invalid_source"
    assert transcript.source_error_code == "missing_required_files"
    assert runs.runs[-1].status == "failed"
    assert runs.runs[-1].source_error_code == "missing_required_files"
    assert uploads.files["source"][1] == content


def test_image_only_zip_uses_existing_screenshot_extractor_and_preserves_original() -> None:
    from app.services.transcript_runs import process_transcript_parse

    app, jobs, submissions, uploads, runs = _source_validation_case()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("capture.png", b"synthetic image")
    content = archive.getvalue()
    uploads.files["source"] = ("captures.zip", content, {})
    extractor = type("SyntheticExtractor", (), {})()
    extractor.extract = AsyncMock(return_value={"sessionTitle": "Synthetic", "turns": [
        {"role": "user", "content": "Synthetic question", "sourceImageIndexes": [1], "confidence": 1.0},
        {"role": "assistant", "content": "Synthetic answer", "sourceImageIndexes": [1], "confidence": 1.0},
    ]})
    run = asyncio.run(runs.create("source-validation", "adapter-router", "adapter-router-v1"))
    asyncio.run(process_transcript_parse({"submissionId": "source-validation", "runId": run.run_id},
                                        submissions, uploads, runs, extractor))
    assert runs.runs[-1].status == "completed"
    assert runs.runs[-1].parser_name == "screenshot-vlm"
    assert submissions.submissions[0].transcript.status == "parsed"
    assert submissions.submissions[0].source_type == "file"
    assert uploads.files["source"][1] == content


def test_mixed_zip_is_not_silently_reduced_to_images() -> None:
    from app.services.transcript_runs import process_transcript_parse

    app, jobs, submissions, uploads, runs = _source_validation_case()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("capture.png", b"synthetic image")
        zipper.writestr("other.pdf", b"synthetic document")
    uploads.files["source"] = ("mixed.zip", archive.getvalue(), {})
    extractor = type("SyntheticExtractor", (), {})()
    extractor.extract = AsyncMock()
    run = asyncio.run(runs.create("source-validation", "adapter-router", "adapter-router-v1"))
    asyncio.run(process_transcript_parse({"submissionId": "source-validation", "runId": run.run_id},
                                        submissions, uploads, runs, extractor))
    assert runs.runs[-1].status == "warning"
    assert submissions.submissions[0].transcript.status == "placeholder"
    extractor.extract.assert_not_called()


def test_source_error_does_not_replace_previously_completed_results() -> None:
    from app.services.transcript_runs import process_transcript_parse

    app, _, submissions, uploads, runs = _source_validation_case()
    previous = asyncio.run(runs.create("source-validation", "gemini", "previous-v1"))
    normalized = {"sessions": [{"turns": [{"role": "user", "content": "previous valid result"}]}]}
    asyncio.run(runs.complete(previous.run_id, "gemini", "previous-v1", normalized, []))
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/researcher/login", json={"username": "researcher", "password": "researcher-password"})
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        requested = client.post("/api/v1/researcher/chat-submissions/source-validation/parse", headers=headers).json()
        asyncio.run(process_transcript_parse({"submissionId": "source-validation", "runId": requested["runId"]}, submissions, uploads, runs))
        preview = client.get("/api/v1/researcher/chat-submission-previews", headers=headers).json()[0]
        assert preview["parseStatus"] == "parsed"
        assert preview["sourceErrorCode"] is None
        downloaded = client.get("/api/v1/researcher/chat-submissions/source-validation/latest-parse/download", headers=headers)
        assert downloaded.json() == normalized
        assert runs.runs[-1].status == "failed"
        assert runs.runs[-1].source_error_code is None
        assert submissions.submissions[0].transcript.plain_text == "user: previous valid result"


def test_known_invalid_source_skips_reading_files_in_worker_and_bulk_download() -> None:
    from app.services.transcript_runs import process_transcript_parse

    _, _, submissions, uploads, runs = _source_validation_case()
    run = asyncio.run(runs.create("source-validation", "adapter", "v1"))
    payload = {"submissionId": "source-validation", "runId": run.run_id}
    asyncio.run(process_transcript_parse(payload, submissions, uploads, runs))
    uploads.read_bytes = AsyncMock(side_effect=AssertionError("Known invalid files must not be read again"))
    duplicate = asyncio.run(runs.create("source-validation", "adapter", "v1"))
    asyncio.run(process_transcript_parse({**payload, "runId": duplicate.run_id}, submissions, uploads, runs))
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "transcripts.zip"
        before = len(runs.runs)
        assert asyncio.run(build_transcript_archive(submissions.submissions, submissions, uploads, runs, path)) == (0, 1)
        assert len(runs.runs) == before
        with zipfile.ZipFile(path) as archive:
            assert "다른 서비스 export" in archive.read("parse-failures.csv").decode("utf-8-sig")
    uploads.read_bytes.assert_not_called()


def test_source_error_is_not_projected_after_consent_withdrawal() -> None:
    from app.services.transcript_runs import process_transcript_parse
    import pytest

    _, _, submissions, uploads, runs = _source_validation_case()
    participants = InMemoryParticipants(True)
    consented = participants.account
    withdrawn = replace(consented, chat_consent=False, chat_restricted_before=datetime.now(UTC))
    participants.find_by_id = AsyncMock(side_effect=[consented, withdrawn])
    run = asyncio.run(runs.create("source-validation", "adapter", "v1"))
    with pytest.raises(ValueError, match="동의 철회"):
        asyncio.run(process_transcript_parse({"submissionId": "source-validation", "runId": run.run_id}, submissions, uploads, runs, participants=participants))
    assert runs.runs[-1].status == "failed"
    assert runs.runs[-1].source_error_code is None
    assert submissions.submissions[0].transcript.status == "placeholder"


def test_reparse_request_hides_previous_parse_until_completion() -> None:
    runs = InMemoryTranscriptParseRuns()
    app, _, submissions, _ = _app(True, runs)
    asyncio.run(
        submissions.create_submission(
            ChatSubmissionRecord(
                submissionId="reparse-pending",
                participantId="participant-1",
                submissionPoint="afterRound1",
                sourceType="file",
                tool="gemini",
                rawInput="takeout.zip",
                transcript=ParsedTranscript(
                    status="parsed",
                    parserVersion="gemini-takeout-html-v1",
                    messages=[{"speaker": "user", "text": "이전 결과"}],
                    plainText="user: 이전 결과",
                    warnings=[],
                ),
                submittedAt=datetime.now(UTC),
            )
        )
    )
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        requested = client.post(
            "/api/v1/researcher/chat-submissions/reparse-pending/parse", headers=headers
        )
        preview = client.get(
            "/api/v1/researcher/chat-submission-previews", headers=headers
        )

    assert requested.status_code == 202
    assert preview.status_code == 200
    assert preview.json()[0]["parseStatus"] == "placeholder"


def test_repeated_transcript_parse_request_reuses_active_run_and_job() -> None:
    runs = InMemoryTranscriptParseRuns()
    app, jobs, submissions, uploads = _app(True, runs)
    with TestClient(app) as client:
        _seed_legacy_upload(app, submissions, uploads, "grok-1", "grok", "grok.zip")
        researcher_login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {researcher_login.json()['accessToken']}"}
        first = client.post(
            "/api/v1/researcher/chat-submissions/grok-1/parse", headers=headers
        )
        repeated = client.post(
            "/api/v1/researcher/chat-submissions/grok-1/parse", headers=headers
        )

    assert first.status_code == 202
    assert repeated.status_code == 202
    assert repeated.json() == first.json()
    assert len(runs.runs) == 1
    assert len(jobs.jobs) == 1


def test_transcript_parse_request_replaces_active_run_with_terminal_job() -> None:
    runs = InMemoryTranscriptParseRuns()
    app, jobs, submissions, uploads = _app(True, runs)
    with TestClient(app) as client:
        _seed_legacy_upload(app, submissions, uploads, "grok-2", "grok", "grok.zip")
        researcher_login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        headers = {"Authorization": f"Bearer {researcher_login.json()['accessToken']}"}
        first = client.post(
            "/api/v1/researcher/chat-submissions/grok-2/parse", headers=headers
        )
        jobs._update(first.json()["jobId"], status="failed", error="worker failed")
        retried = client.post(
            "/api/v1/researcher/chat-submissions/grok-2/parse", headers=headers
        )

    assert retried.status_code == 202
    assert retried.json()["runId"] != first.json()["runId"]
    assert retried.json()["jobId"] != first.json()["jobId"]
    assert runs.runs[0].status == "failed"
    assert runs.runs[1].status == "queued"
    assert len(jobs.jobs) == 2


def test_chat_upload_rejects_invalid_file_type() -> None:
    app, _, _, uploads = _app(True)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/participant/login",
            json={
                "phone": "01012345678",
                "password": "password-2026",
                "audience": "elementary",
            },
        )
        response = client.post(
            "/api/v1/chat-submissions/uploads",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            data={
                "tool": "zeta",
                "submissionPoint": "afterRound1",
                "sourceType": "image",
                "submissionId": "bad-1",
            },
            files={"files": ("not-an-image.txt", b"text", "text/plain")},
        )

    assert response.status_code == 422
    assert "이미지" in response.json()["detail"]
    assert uploads.files == {}


def test_participant_can_manage_history_and_researcher_deletes_requested_upload() -> (
    None
):
    app, _, submissions, uploads = _app(True)
    with TestClient(app) as client:
        participant_login = client.post(
            "/api/v1/auth/participant/login",
            json={
                "phone": "01012345678",
                "password": "password-2026",
                "audience": "elementary",
            },
        )
        participant_headers = {
            "Authorization": f"Bearer {participant_login.json()['accessToken']}"
        }
        _seed_legacy_upload(app, submissions, uploads, "history-1", "chatgpt", "history.zip")
        history = client.get(
            "/api/v1/chat-submissions/mine", headers=participant_headers
        )
        submission_id = history.json()[0]["submissionId"]
        request_deletion = client.post(
            f"/api/v1/chat-submissions/{submission_id}/deletion-request",
            headers=participant_headers,
        )
        restore = client.post(
            f"/api/v1/chat-submissions/{submission_id}/restore",
            headers=participant_headers,
        )
        client.post(
            f"/api/v1/chat-submissions/{submission_id}/deletion-request",
            headers=participant_headers,
        )
        researcher_login = client.post(
            "/api/v1/auth/researcher/login",
            json={"username": "researcher", "password": "researcher-password"},
        )
        researcher_headers = {
            "Authorization": f"Bearer {researcher_login.json()['accessToken']}"
        }
        requested = client.get(
            "/api/v1/researcher/chat-submissions/files", headers=researcher_headers
        )
        original = client.get(
            f"/api/v1/researcher/chat-submissions/files/{submission_id}/download",
            headers=researcher_headers,
        )
        deleted = client.delete(
            f"/api/v1/researcher/chat-submissions/files/{submission_id}",
            headers=researcher_headers,
        )
        final_history = client.get(
            "/api/v1/chat-submissions/mine", headers=participant_headers
        )

    assert history.json()[0]["filenames"] == ["history.zip"]
    assert history.json()[0]["status"] == "active"
    assert request_deletion.json()["status"] == "deletion_requested"
    assert restore.json()["status"] == "active"
    assert original.status_code == 200
    assert original.headers["content-type"].startswith("application/zip")
    assert requested.json()[0]["submissionId"] == submission_id
    assert deleted.json() == {"status": "deleted"}
    assert final_history.json() == []
    assert submissions.submissions == []
    assert uploads.files == {}
