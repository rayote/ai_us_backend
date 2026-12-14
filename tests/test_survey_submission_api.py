import asyncio
from datetime import UTC, datetime

import pytest
from app.core.security import create_access_token, hash_password
from app.core.settings import Settings
from app.main import create_app
from app.schemas.jobs import Job, JobCreate
from app.schemas.survey import SurveyDefinition, SurveyQuestion, SurveyResponseRecord
from app.services.auth import ParticipantAccount, ParticipantAccountRepository
from app.services.jobs import JobRepository, QueueWorker
from app.services.submissions import store_survey_response
from app.services.surveys import SurveyDefinitionRepository, SurveyResponseRepository
from fastapi.testclient import TestClient


@pytest.fixture
def open_participation_policy(monkeypatch):
    from app.api import applications, chats, survey

    original = applications.participation_settings

    async def policy(request):
        if getattr(request.app.state, "application_settings_repository", None) is None:
            return {"participation_paused": False}
        return await original(request)

    for module in (applications, chats, survey):
        monkeypatch.setattr(module, "participation_settings", policy)


class InMemoryParticipantAccounts(ParticipantAccountRepository):
    def __init__(self) -> None:
        self.account = ParticipantAccount(
            "participant-1",
            "01012345678",
            hash_password("password-2026"),
            False,
            False,
            "초등",
            grade=4,
            guardian_phone="01098765432",
        )

    async def find_by_phone(self, phone: str) -> ParticipantAccount | None:
        return self.account if phone == self.account.phone else None

    async def find_by_id(self, participant_id: str) -> ParticipantAccount | None:
        return self.account if participant_id == self.account.participant_id else None

    async def update_password(self, participant_id: str, password_hash: str) -> bool:
        return False

    async def create(self, phone: str, password_hash: str) -> bool:
        return False


class InMemoryDefinitions(SurveyDefinitionRepository):
    def __init__(self) -> None:
        self.definition = SurveyDefinition(
            surveyRound=1,
            surveyVersion="2026-round-1-v1",
            questions=[SurveyQuestion(key="q1", csvColumn="첫 번째 문항", order=1)],
            createdAt=datetime.now(UTC),
        )

    async def create(self, definition: object) -> SurveyDefinition:
        raise NotImplementedError

    async def get(
        self, survey_round: int, survey_version: str
    ) -> SurveyDefinition | None:
        if (survey_round, survey_version) == (
            self.definition.survey_round,
            self.definition.survey_version,
        ):
            return self.definition
        return None


class InMemoryResponses(SurveyResponseRepository):
    def __init__(self) -> None:
        self.responses: list[SurveyResponseRecord] = []

    async def create_response(self, response: SurveyResponseRecord) -> None:
        self.responses.append(response)

    async def list_responses(
        self, survey_round: int, survey_version: str
    ) -> list[SurveyResponseRecord]:
        return self.responses

    async def list_versions_for_participant(
        self, participant_id: str, survey_round: int, *, include_tester: bool = True
    ) -> list[str]:
        return [
            response.survey_version
            for response in self.responses
            if response.participant_id == participant_id
            and response.survey_round == survey_round
            and (include_tester or not (response.detail or {}).get("testerSubmission"))
        ]


class InMemoryJobs(JobRepository):
    def __init__(self) -> None:
        self.jobs: list[Job] = []

    async def enqueue(self, job: JobCreate) -> Job:
        for existing in self.jobs:
            if (existing.job_type, existing.idempotency_key) == (
                job.job_type,
                job.idempotency_key,
            ):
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


class InMemorySurveySessions:
    def __init__(self) -> None:
        self.heartbeats: list[tuple[str, object]] = []

    async def heartbeat(self, participant_id: str, heartbeat: object) -> None:
        self.heartbeats.append((participant_id, heartbeat))


def test_submission_is_queued_then_completed_by_worker(open_participation_policy) -> None:
    definitions = InMemoryDefinitions()
    responses = InMemoryResponses()
    jobs = InMemoryJobs()
    app = create_app(
        Settings(
            "test", None, "ai_us_test", (), "test-secret-at-least-thirty-two-bytes", 60
        ),
        participant_account_repository=InMemoryParticipantAccounts(),
        survey_definition_repository=definitions,
        survey_response_repository=responses,
        job_repository=jobs,
    )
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
        submit = client.post(
            "/api/v1/survey-responses",
            headers=headers,
            json={
                "surveyRound": 1,
                "surveyVersion": "2026-round-1-v1",
                "answers": {"q1": "응답"},
                "submissionId": "browser-submission-1",
            },
        )
        submission_id = submit.json()["submissionId"]
        queued_status = client.get(
            f"/api/v1/submission-jobs/{submission_id}", headers=headers
        )
        worker = QueueWorker(
            jobs,
            {
                "survey_response": lambda payload: store_survey_response(
                    payload, definitions, responses
                )
            },
        )
        assert asyncio.run(worker.process_one()) is True
        completed_status = client.get(
            f"/api/v1/submission-jobs/{submission_id}", headers=headers
        )

    assert submit.status_code == 202
    assert queued_status.json()["status"] == "queued"
    assert completed_status.json()["status"] == "completed"
    assert responses.responses[0].answers == {"q1": "응답"}


def test_survey_heartbeat_is_saved_for_authenticated_participant() -> None:
    sessions = InMemorySurveySessions()
    app = create_app(
        Settings(
            "test", None, "ai_us_test", (), "test-secret-at-least-thirty-two-bytes", 60
        ),
        participant_account_repository=InMemoryParticipantAccounts(),
        survey_definition_repository=InMemoryDefinitions(),
        survey_response_repository=InMemoryResponses(),
        job_repository=InMemoryJobs(),
    )
    app.state.survey_session_repository = sessions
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
            "/api/v1/participant/survey-sessions/heartbeat",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={
                "sessionId": "session-1",
                "surveyRound": 1,
                "surveyVersion": "2026-round-1-v1",
                "startedAt": "2026-09-21T00:00:00Z",
                "lastHeartbeatAt": "2026-09-21T00:00:30Z",
                "activeSeconds": 30,
                "resumeCount": 1,
                "currentPage": 2,
                "visitedPageCount": 2,
                "totalPageCount": 15,
                "navigationCount": 2,
            },
        )

    assert response.status_code == 200
    assert sessions.heartbeats[0][0] == "participant-1"
    assert sessions.heartbeats[0][1].active_seconds == 30


def test_submission_rejects_unknown_question_key(open_participation_policy) -> None:
    app = create_app(
        Settings(
            "test", None, "ai_us_test", (), "test-secret-at-least-thirty-two-bytes", 60
        ),
        participant_account_repository=InMemoryParticipantAccounts(),
        survey_definition_repository=InMemoryDefinitions(),
        survey_response_repository=InMemoryResponses(),
        job_repository=InMemoryJobs(),
    )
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
            "/api/v1/survey-responses",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={
                "surveyRound": 1,
                "surveyVersion": "2026-round-1-v1",
                "answers": {"unknown": "응답"},
                "submissionId": "browser-submission-2",
            },
        )

    assert response.status_code == 422


def test_submission_overwrites_profile_answers_from_participant_account(open_participation_policy) -> None:
    definitions = InMemoryDefinitions()
    definitions.definition = SurveyDefinition(
        surveyRound=1,
        surveyVersion="profile-v1",
        questions=[
            SurveyQuestion(key="q1", csvColumn="첫 번째 문항", order=1),
            SurveyQuestion(key="demo.grade", csvColumn="학년", order=2),
            SurveyQuestion(key="demo.contact", csvColumn="연구 참여자 연락처", order=3),
            SurveyQuestion(
                key="demo.guardianContact", csvColumn="보호자 연락처", order=4
            ),
        ],
        createdAt=datetime.now(UTC),
    )
    jobs = InMemoryJobs()
    app = create_app(
        Settings(
            "test", None, "ai_us_test", (), "test-secret-at-least-thirty-two-bytes", 60
        ),
        participant_account_repository=InMemoryParticipantAccounts(),
        survey_definition_repository=definitions,
        survey_response_repository=InMemoryResponses(),
        job_repository=jobs,
    )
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
            "/api/v1/survey-responses",
            headers={"Authorization": f"Bearer {login.json()['accessToken']}"},
            json={
                "surveyRound": 1,
                "surveyVersion": "profile-v1",
                "answers": {
                    "q1": "응답",
                    "demo.grade": 9,
                    "demo.contact": {"demo.contact_phone": "01000000000"},
                    "demo.guardianContact": {
                        "demo.guardianContact_phone": "01011111111"
                    },
                },
                "submissionId": "browser-submission-profile",
            },
        )

    assert response.status_code == 202
    assert jobs.jobs[0].payload["answers"] == {
        "q1": "응답",
        "demo.grade": 1,
        "demo.contact": {"demo.contact_phone": "01012345678"},
        "demo.guardianContact": {"demo.guardianContact_phone": "01098765432"},
    }


@pytest.mark.parametrize("survey_round, participant_phone, guardian_phone", [
    (2, "01012345678", "01098765432"),
    (3, "01000000000", "01000000001"),
])
def test_reentered_demographics_and_round_specific_contact_policy(
    survey_round, participant_phone, guardian_phone
) -> None:
    from app.schemas.survey import SurveySubmissionCreate
    from app.services.submissions import SurveySubmissionService

    definitions = InMemoryDefinitions()
    definitions.definition = SurveyDefinition(
        surveyRound=survey_round,
        surveyVersion=f"t{survey_round}-part1-test",
        audience="all",
        questions=[
            SurveyQuestion(key=key, csvColumn=key, order=order)
            for order, key in enumerate(
                ["demo.grade", "demo.contact", "demo.guardianContact"]
            )
        ],
        createdAt=datetime.now(UTC),
    )
    accounts = InMemoryParticipantAccounts()
    jobs = InMemoryJobs()
    asyncio.run(
        SurveySubmissionService(definitions, jobs).submit(
            accounts.account.participant_id,
            SurveySubmissionCreate(
                surveyRound=survey_round,
                surveyVersion=definitions.definition.survey_version,
                submissionId="t2-reentry",
                answers={
                    "demo.grade": 9,
                    "demo.contact": {
                        "demo.contact_phone": "01000000000",
                        "demo.contact_email": "new@example.com",
                    },
                    "demo.guardianContact": {
                        "demo.guardianContact_phone": "01000000001"
                    },
                },
            ),
            accounts.account,
        )
    )

    assert jobs.jobs[0].payload["answers"] == {
        "demo.grade": 9,
        "demo.contact": {
            "demo.contact_phone": participant_phone,
            "demo.contact_email": "new@example.com",
        },
        "demo.guardianContact": {"demo.guardianContact_phone": guardian_phone},
    }
    assert accounts.account.grade == 4


def test_common_t2_registration_does_not_append_t1_followup() -> None:
    from app.schemas.survey import SurveyDefinitionCreate
    from scripts.register_frontend_surveys import build_payloads

    payload = build_payloads(
        {
            "common": [
                {
                    "surveyRound": 2,
                    "surveyVersion": "t2-part2-v9-1022",
                    "part": 2,
                    "scales": [
                        {
                            "scaleId": "followup",
                            "questions": [{"key": "followup.q1", "type": "single"}],
                        }
                    ],
                }
            ]
        },
        2,
    )[0]
    definition = SurveyDefinitionCreate.model_validate(payload)
    assert definition.audience == "all"
    assert [question.key for question in definition.questions] == ["followup.q1"]
    assert (
        SurveyDefinitionCreate.model_validate(
            {**payload, "audience": "common"}
        ).audience
        == "all"
    )


def test_partial_progress_revision_isolation_replacement_and_completion(open_participation_policy) -> None:
    from app.schemas.survey import SurveyProgressRecord
    from app.services.survey_progress import ProgressConflictError

    class MemoryProgress:
        def __init__(self):
            self.records = {}

        async def get(self, participant_id, survey_round, survey_version):
            return self.records.get((participant_id, survey_round, survey_version))

        async def save(self, participant_id, progress):
            key = (participant_id, progress.survey_round, progress.survey_version)
            previous = self.records.get(key)
            if progress.revision != (previous.revision if previous else 0):
                raise ProgressConflictError
            saved = SurveyProgressRecord(
                **progress.model_dump(exclude={"revision"}),
                revision=progress.revision + 1,
                updated_at=datetime.now(UTC),
            )
            self.records[key] = saved
            return saved

    definitions = InMemoryDefinitions()
    responses = InMemoryResponses()
    repository = MemoryProgress()
    secret = "test-secret-at-least-thirty-two-bytes"
    app = create_app(
        Settings("test", None, "ai_us_test", (), secret),
        participant_account_repository=InMemoryParticipantAccounts(),
        survey_definition_repository=definitions,
        survey_response_repository=responses,
        survey_progress_repository=repository,
    )
    headers = {
        "Authorization": "Bearer "
        + create_access_token("participant-1", "participant", secret, 60)
    }
    other_headers = {
        "Authorization": "Bearer "
        + create_access_token("other", "participant", secret, 60)
    }
    payload = {
        "surveyRound": 1,
        "surveyVersion": definitions.definition.survey_version,
        "revision": 0,
        "completedPage": 1,
        "nextPage": 2,
        "totalPages": 2,
        "answers": {"q1": "response"},
        "clientSavedAt": "2026-10-23T00:00:00Z",
    }
    query = f"/api/v1/survey-progress?surveyRound=1&surveyVersion={definitions.definition.survey_version}"
    with TestClient(app) as client:
        assert client.put("/api/v1/survey-progress", json=payload).status_code == 401
        assert client.get(query, headers=headers).status_code == 404
        saved = client.put("/api/v1/survey-progress", headers=headers, json=payload)
        assert saved.status_code == 200
        assert saved.json()["revision"] == 1
        assert client.get(query, headers=other_headers).status_code == 404
        assert (
            client.put(
                "/api/v1/survey-progress", headers=headers, json=payload
            ).status_code
            == 409
        )
        assert (
            client.get(
                "/api/v1/participant/survey-progress?survey_round=1", headers=headers
            ).json()["completedVersions"]
            == []
        )
        replaced = client.put(
            "/api/v1/survey-progress",
            headers=headers,
            json={**payload, "revision": 1, "answers": {}},
        )
        assert replaced.json()["revision"] == 2
        assert replaced.json()["answers"] == {}
        invalid = client.put(
            "/api/v1/survey-progress",
            headers=headers,
            json={**payload, "revision": 2, "answers": {"unknown": 1}},
        )
        assert invalid.status_code == 422
        responses.responses.append(
            SurveyResponseRecord(
                participantId="participant-1",
                surveyRound=1,
                surveyVersion=definitions.definition.survey_version,
                answers={"q1": "final"},
                submittedAt=datetime.now(UTC),
            )
        )
        assert (
            client.put(
                "/api/v1/survey-progress",
                headers=headers,
                json={**payload, "revision": 2},
            ).status_code
            == 409
        )


@pytest.mark.parametrize("audience, school", [("elementary", "초등"), ("secondary", "중등")])
@pytest.mark.parametrize("tester_mode", [True, False])
def test_t3_checkpoint_and_submission_stay_in_the_selected_audience(audience, school, tester_mode):
    from dataclasses import replace
    from app.schemas.survey import SurveyDefinitionSummary, SurveyProgressRecord

    versions = {
        f"t3-{slug}-part{part}-v4-1122": (group, part)
        for slug, group in (("elem", "elementary"), ("secondary", "secondary"))
        for part in (1, 2)
    }
    part1, part2 = [version for version, (group, _) in versions.items() if group == audience]
    wrong = next(version for version, (group, part) in versions.items() if group != audience and part == 1)
    now = datetime.now(UTC)

    class Definitions(InMemoryDefinitions):
        async def list_definitions(self):
            return [SurveyDefinitionSummary(surveyRound=3, surveyVersion=version, audience=group,
                part=part, questionCount=3, createdAt=now) for version, (group, part) in versions.items()]

        async def get(self, survey_round, survey_version):
            if survey_round != 3 or survey_version not in versions:
                return None
            group, part = versions[survey_version]
            return SurveyDefinition(surveyRound=3, surveyVersion=survey_version, audience=group,
                spec={"part": part}, createdAt=now, questions=[SurveyQuestion(key=key, csvColumn=key, order=index)
                    for index, key in enumerate(("demo.contact", "demo.guardianContact", "demo.age"))])

    class Admission:
        admitted = True
        paused = True

        async def participation_settings(self):
            return {"participation_paused": self.paused}

        async def survey_rounds(self, t1_open):
            return {str(number): {"is_open": False,
                **({"configuration_id": "t3-parts-v4-1122",
                    ("tester_participant_ids" if tester_mode else "followup_participant_ids"):
                    ["participant-1"] if self.admitted else []} if number == 3 else {})} for number in range(1, 5)}

    class Progress:
        records = {}

        async def get(self, participant_id, survey_round, survey_version):
            return self.records.get((participant_id, survey_round, survey_version))

        async def save(self, participant_id, progress):
            snapshot = SurveyProgressRecord(**progress.model_dump(exclude={"revision"}), revision=progress.revision + 1, updated_at=now)
            self.records[(participant_id, progress.survey_round, progress.survey_version)] = snapshot
            return snapshot

    accounts, definitions, responses, jobs, admission = InMemoryParticipantAccounts(), Definitions(), InMemoryResponses(), InMemoryJobs(), Admission()
    accounts.account = replace(accounts.account, school_level=school)
    secret = "test-secret-at-least-thirty-two-bytes"
    app = create_app(Settings("test", None, "ai_us_test", (), secret), application_settings_repository=admission,
        participant_account_repository=accounts, survey_definition_repository=definitions,
        survey_response_repository=responses, survey_progress_repository=Progress(), job_repository=jobs)
    headers = {"Authorization": "Bearer " + create_access_token("participant-1", "participant", secret, 60)}
    progress_url = "/api/v1/survey-progress"
    submit_url = "/api/v1/survey-responses"
    answers = {"demo.contact": {"demo.contact_phone": "01000000000"}, "demo.age": 13}
    detail = {"startedAt": now.isoformat(), "activeSeconds": 35, "visitedPageCount": 2}
    draft = {"surveyRound": 3, "surveyVersion": part1, "revision": 0, "completedPage": 1,
        "nextPage": 2, "totalPages": 8, "answers": answers, "detail": detail, "clientSavedAt": now.isoformat()}
    final = {"surveyRound": 3, "surveyVersion": part1, "submissionId": "t3-p1", "answers": answers, "detail": detail}
    with TestClient(app) as client:
        assert client.put(progress_url, headers=headers, json={**draft, "surveyVersion": wrong}).status_code == 403
        assert client.post(submit_url, headers=headers, json={**final, "surveyVersion": part2}).status_code == 403
        assert client.put(progress_url, headers=headers, json=draft).status_code == 200
        fresh_headers = {"Authorization": "Bearer " + create_access_token("participant-1", "participant", secret, 120)}
        restored = client.get(progress_url, headers=fresh_headers, params={"surveyRound": 3, "surveyVersion": part1}).json()
        assert (restored["answers"], restored["nextPage"], restored["detail"]["activeSeconds"]) == (answers, 2, 35)
        assert client.get(progress_url, headers=fresh_headers, params={"surveyRound": 3, "surveyVersion": part2}).status_code == 404
        assert client.post(submit_url, headers=headers, json=final).status_code == 202
        asyncio.run(store_survey_response(jobs.jobs[-1].payload, definitions, responses))
        assert responses.responses[-1].answers == answers
        part2_answers = {**answers, "demo.age": 14}
        part2_draft = {**draft, "surveyVersion": part2, "answers": part2_answers,
                       "totalPages": 4 if audience == "elementary" else 5}
        assert client.put(progress_url, headers=fresh_headers, json=part2_draft).status_code == 200
        part2_saved = client.get(progress_url, headers=headers, params={"surveyRound": 3, "surveyVersion": part2}).json()
        assert (part2_saved["answers"], part2_saved["nextPage"]) == (part2_answers, 2)
        part2_final = {**final, "surveyVersion": part2, "submissionId": "t3-p2", "answers": part2_answers}
        assert client.post(submit_url, headers=headers, json=part2_final).status_code == 202
        asyncio.run(store_survey_response(jobs.jobs[-1].payload, definitions, responses))
        assert [(response.survey_version, response.answers) for response in responses.responses] == [
            (part1, answers), (part2, part2_answers),
        ]
        assert all((response.detail.get("testerSubmission") is True) == tester_mode for response in responses.responses)
        status = client.get("/api/v1/participant/survey-status", headers=headers).json()
        assert status["surveyRoundsOpen"]["3"] is True
        configuration = client.get("/api/v1/participant/survey-configurations/3", headers=headers)
        assert configuration.status_code == 200
        assert {(item["surveyVersion"], item["audience"]) for item in configuration.json()} == {
            (item["surveyVersion"], item["audience"]) for item in status["surveyConfigurations"]["3"]
        } == {(version, group) for version, (group, _) in versions.items()}
        assert set(status["completedVersionsByRound"]["3"]) == {part1, part2}
        assert (3 in status["completedRounds"]) == (not tester_mode)
        if tester_mode:
            assert status["chatSubmissionAllowed"] is False
        admission.admitted = False
        for paused in (True, False):
            admission.paused = paused
            ordinary_status = client.get("/api/v1/participant/survey-status", headers=headers)
            assert ordinary_status.status_code == 200
            assert ordinary_status.json()["surveyRoundsOpen"]["3"] is False
            assert ordinary_status.json()["surveyConfigurations"]["3"] == []
            ordinary_configuration = client.get("/api/v1/participant/survey-configurations/3", headers=headers)
            assert ordinary_configuration.status_code == 200 and ordinary_configuration.json() == []
        assert client.post(submit_url, headers=headers, json=part2_final).status_code == 403


def test_survey_status_versions_use_the_production_mongo_wrapper() -> None:
    from unittest.mock import Mock, call

    from app.db.mongodb import AsyncCollection
    from app.services.surveys import MongoSurveyResponseRepository

    collection = Mock()
    collection.find.side_effect = [iter([{"survey_version": "t3-part2"}]), iter([])]
    repository = MongoSurveyResponseRepository(AsyncCollection(collection))

    async def check_versions():
        assert await repository.list_versions_for_participant("participant-1", 3) == ["t3-part2"]
        assert await repository.list_versions_for_participant("participant-1", 3, include_tester=False) == []

    asyncio.run(check_versions())
    query = {"participant_id": "participant-1", "survey_round": 3}
    assert collection.find.call_args_list == [
        call(query, projection={"survey_version": 1}),
        call({**query, "detail.testerSubmission": {"$ne": True}}, projection={"survey_version": 1}),
    ]


def test_merged_export_metadata_uses_the_production_mongo_wrapper() -> None:
    from unittest.mock import Mock

    from app.db.mongodb import AsyncCollection
    from app.services.survey_progress import MongoSurveyProgressRepository

    document = {"participant_id": "participant-1", "survey_version": "t3-part1"}
    collection = Mock()
    collection.find.return_value = iter([document])
    repository = MongoSurveyProgressRepository(AsyncCollection(collection))

    assert asyncio.run(repository.list_export_metadata(3, ["t3-part1"], ["participant-1"])) == [document]
    collection.find.assert_called_once_with(
        {"survey_round": 3, "survey_version": {"$in": ["t3-part1"]},
         "participant_id": {"$in": ["participant-1"]}},
        projection={"_id": 0, "participant_id": 1, "survey_version": 1, "completed": 1,
                    "detail": 1, "page_history": 1},
    )


def test_final_response_retry_repairs_progress_without_replacing_answers() -> None:
    import pytest
    from app.services.surveys import MongoSurveyResponseRepository
    from pymongo.errors import DuplicateKeyError

    class Responses:
        document = None

        async def insert_one(self, document):
            if self.document is not None:
                raise DuplicateKeyError("already submitted")
            self.document = document

        async def find_one(self, query):
            return self.document

    class Progress:
        calls = 0
        completed = False

        async def update_one(self, query, update, **options):
            self.calls += 1
            assert options["upsert"] is True
            assert query["_id"] == "participant-1:2:t2-part1"
            if self.calls == 1:
                raise RuntimeError("transient progress write failure")
            self.completed = update["$set"]["completed"]

    responses, progress = Responses(), Progress()
    repository = MongoSurveyResponseRepository(responses, progress)
    record = SurveyResponseRecord(
        participantId="participant-1",
        surveyRound=2,
        surveyVersion="t2-part1",
        answers={"q1": "original"},
        submittedAt=datetime.now(UTC),
    )
    with pytest.raises(RuntimeError):
        asyncio.run(repository.create_response(record))
    asyncio.run(repository.create_response(record))
    assert progress.completed is True
    with pytest.raises(DuplicateKeyError):
        asyncio.run(
            repository.create_response(
                record.model_copy(update={"answers": {"q1": "different"}})
            )
        )
    assert responses.document["answers"] == {"q1": "original"}


def test_retired_t4_blocks_new_writes_preserves_existing_exports():
    import csv
    import io
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.schemas.survey import SurveyDefinitionSummary
    from app.services.application_settings import default_survey_rounds

    class Definitions(InMemoryDefinitions):
        async def list_definitions(self):
            return [SurveyDefinitionSummary(surveyRound=4, surveyVersion=f"legacy-part{part}",
                audience="all", part=part, questionCount=1, createdAt=datetime.now(UTC)) for part in [1, 2]]

        async def get(self, survey_round, survey_version):
            if survey_round == 4 and survey_version in {"legacy-part1", "legacy-part2"}:
                return self.definition.model_copy(update={"survey_round": 4, "survey_version": survey_version,
                    "spec": {"part": int(survey_version[-1])}})
            return None

    records = default_survey_rounds(True)
    records["4"].update(is_open=True, configuration_id="legacy-parts", period_ended=False)
    records["4"]["followup_participant_ids"] = ["participant-1"]
    settings = SimpleNamespace(participation_settings=AsyncMock(return_value={"participation_paused": False}),
        survey_rounds=AsyncMock(return_value=records), update_survey_round=AsyncMock())
    accounts, responses, jobs = InMemoryParticipantAccounts(), InMemoryResponses(), InMemoryJobs()
    accounts.list_participants = AsyncMock(return_value=[accounts.account])
    responses.responses.append(SurveyResponseRecord(participantId="participant-1", surveyRound=4,
        surveyVersion="legacy-part2", answers={"q1": "legacy-answer"}, submittedAt=datetime.now(UTC)))
    progress = SimpleNamespace(get=AsyncMock(return_value=None), save=AsyncMock())
    secret = "test-secret-at-least-thirty-two-bytes"
    app = create_app(Settings("test", None, "ai_us_test", (), secret),
        application_settings_repository=settings, participant_account_repository=accounts,
        survey_definition_repository=Definitions(), survey_response_repository=responses,
        survey_progress_repository=progress, job_repository=jobs)
    participant = {"Authorization": "Bearer " + create_access_token("participant-1", "participant", secret, 60)}
    admin = {"Authorization": "Bearer " + create_access_token("admin-1", "admin", secret, 60)}
    with TestClient(app) as client:
        status = client.get("/api/v1/participant/survey-status", headers=participant).json()
        assert status["surveyRoundsOpen"]["4"] is False
        assert status["surveyAllowlistMember"] is False
        assert status["surveyRoundStates"]["4"] == "closed"
        assert 4 in status["completedRounds"]
        assert client.get("/api/v1/participant/survey-configurations/4", headers=participant).json() == []
        assert client.post("/api/v1/survey-responses", headers=participant, json={"surveyRound": 4,
            "surveyVersion": "legacy-part1", "answers": {"q1": "new"}, "submissionId": "retired"}).status_code == 403
        assert client.put("/api/v1/survey-progress", headers=participant, json={"surveyRound": 4,
            "surveyVersion": "legacy-part1", "answers": {"q1": "new"}, "revision": 0,
            "completedPage": 0, "nextPage": 1, "totalPages": 2,
            "clientSavedAt": datetime.now(UTC).isoformat()}).status_code == 403
        assert client.put("/api/v1/admin/survey-round-settings/4", headers=admin, json={"isOpen": True}).status_code == 410
        exported = client.get("/api/v1/researcher/exports/survey-responses?survey_round=4&survey_version=legacy-part2", headers=admin)
        assert exported.status_code == 200
        rows = list(csv.reader(io.StringIO(exported.text.lstrip("\ufeff"))))
        assert len(rows) == 2
        assert rows[1][rows[0].index("첫 번째 문항")] == "legacy-answer"
    settings.update_survey_round.assert_not_called()
    progress.save.assert_not_called()
    assert not jobs.jobs
    assert records["4"]["is_open"] is True
    assert len(responses.responses) == 1


@pytest.mark.parametrize("unlimited", [False, True])
@pytest.mark.parametrize("chat_consent", [False, True])
def test_t1_school_allowlist_allows_submission_without_reopening_signup_or_t3(unlimited, chat_consent):
    from dataclasses import replace
    from datetime import timedelta
    from app.schemas.survey import SurveyDefinitionSummary, SurveyProgressRecord

    class SettingsRepository:
        allowlist_closed = False
        records = {
            "1": {"configuration_id": "parts", "is_open": False, "period_ended": True,
                  "followup_participant_ids": ["participant-1"],
                  "followup_deadline": None if unlimited else (datetime.now(UTC) + timedelta(days=1)).replace(tzinfo=None)},
            "2": {"configuration_id": "parts", "is_open": True, "period_ended": False},
            "3": {"configuration_id": "parts", "is_open": True, "period_ended": False},
            "4": {"is_open": False},
        }

        async def participation_settings(self):
            return {"participation_paused": True, "survey_allowlist_closed": self.allowlist_closed}

        async def survey_rounds(self, t1_open):
            return self.records

    class Definitions(InMemoryDefinitions):
        async def list_definitions(self):
            return [SurveyDefinitionSummary(
                surveyRound=round_number, surveyVersion=f"part{part}", audience="all",
                part=part, questionCount=1, createdAt=datetime.now(UTC),
            ) for round_number in (1, 2, 3) for part in (1, 2)]

        async def get(self, survey_round, survey_version):
            if survey_version not in {"part1", "part2"}:
                return None
            return self.definition.model_copy(update={
                "survey_round": survey_round, "survey_version": survey_version,
                "spec": {"part": int(survey_version[-1])},
            })

    class Progress:
        async def get(self, participant_id, survey_round, survey_version):
            return None

        async def save(self, participant_id, progress):
            return SurveyProgressRecord(**progress.model_dump(exclude={"revision"}), revision=1, updatedAt=datetime.now(UTC))

    settings_repository, responses, jobs = SettingsRepository(), InMemoryResponses(), InMemoryJobs()
    accounts = InMemoryParticipantAccounts()
    accounts.account = replace(accounts.account, chat_consent=chat_consent)
    secret = "test-secret-at-least-thirty-two-bytes"
    app = create_app(
        Settings("test", None, "ai_us_test", (), secret),
        application_settings_repository=settings_repository,
        participant_account_repository=accounts,
        survey_definition_repository=Definitions(), survey_response_repository=responses,
        survey_progress_repository=Progress(), job_repository=jobs,
    )
    headers = {"Authorization": "Bearer " + create_access_token("participant-1", "participant", secret, 60)}
    payload = {"surveyRound": 1, "surveyVersion": "part1", "answers": {"q1": "answer"}, "submissionId": "school-t1-part1"}
    draft = {"surveyRound": 1, "surveyVersion": "part1", "answers": {"q1": "answer"}, "revision": 0,
             "completedPage": 0, "nextPage": 1, "totalPages": 2, "clientSavedAt": datetime.now(UTC).isoformat()}
    status_path = "/api/v1/participant/survey-status"
    with TestClient(app) as client:
        assert client.get("/api/v1/applications/status").json()["participationPaused"]
        assert not client.get(status_path, headers=headers).json()["chatSubmissionAllowed"]
        assert client.get(status_path, headers=headers).json()["surveyAllowlistMember"] is True
        assert client.get(status_path, headers=headers).json()["surveyRoundsOpen"] == {
            "1": True, "2": False, "3": False, "4": False,
        }
        assert len(client.get("/api/v1/participant/survey-configurations/1", headers=headers).json()) == 2
        assert client.put("/api/v1/survey-progress", headers=headers, json=draft).status_code == 200
        for round_number in (2, 3):
            assert client.get(f"/api/v1/participant/survey-configurations/{round_number}", headers=headers).json() == []
            assert client.put("/api/v1/survey-progress", headers=headers, json={**draft, "surveyRound": round_number}).status_code == 403
            assert client.post("/api/v1/survey-responses", headers=headers, json={**payload, "surveyRound": round_number}).status_code == 403
        worker = QueueWorker(jobs, {"survey_response": lambda queued: store_survey_response(
            queued, app.state.survey_definition_repository, responses)})
        for part in (1, 2):
            assert client.post("/api/v1/survey-responses", headers=headers, json={
                **payload, "surveyVersion": f"part{part}", "submissionId": f"school-t1-part{part}",
            }).status_code == 202
            assert not client.get(status_path, headers=headers).json()["chatSubmissionAllowed"]
            assert asyncio.run(worker.process_one())
        assert client.get(status_path, headers=headers).json()["completedRounds"] == [1]
        assert client.get(status_path, headers=headers).json()["chatSubmissionAllowed"] is chat_consent
        settings_repository.allowlist_closed = True
        closed = client.get(status_path, headers=headers).json()
        assert closed["surveyAllowlistMember"] is True
        assert closed["completedRounds"] == [1]
        assert closed["chatSubmissionAllowed"] is chat_consent
        assert closed["surveyRoundsOpen"]["1"] is False
        assert client.get("/api/v1/participant/survey-configurations/1", headers=headers).json() == []
        assert client.put("/api/v1/survey-progress", headers=headers, json=draft).status_code == 403
        assert client.post("/api/v1/survey-responses", headers=headers, json={**payload, "submissionId": "allowlist-closed"}).status_code == 403
        assert not asyncio.run(worker.process_one())
        settings_repository.allowlist_closed = False
        assert client.get(status_path, headers=headers).json()["surveyRoundsOpen"]["1"] is True
        if unlimited:
            assert settings_repository.records["1"]["followup_deadline"] is None
            assert client.get(status_path, headers=headers).json()["surveyRoundsOpen"]["1"]
        else:
            settings_repository.records["1"]["followup_deadline"] = datetime.now(UTC) - timedelta(seconds=1)
            assert not client.get(status_path, headers=headers).json()["surveyRoundsOpen"]["1"]
            assert client.get("/api/v1/participant/survey-configurations/1", headers=headers).json() == []
            assert client.put("/api/v1/survey-progress", headers=headers, json=draft).status_code == 403
            assert client.post("/api/v1/survey-responses", headers=headers, json={**payload, "submissionId": "expired"}).status_code == 403
        assert client.get(status_path, headers=headers).json()["completedRounds"] == [1]
        assert settings_repository.records["1"]["period_ended"] and not settings_repository.records["1"]["is_open"]
        assert len(responses.responses) == 2


def test_t2_only_allowlist_member_requires_explicit_t3_admission():
    from app.services.application_settings import participant_survey_rounds

    records = {
        "1": {"is_open": False, "followup_participant_ids": ["t1-member"]},
        "2": {"is_open": False, "followup_participant_ids": ["t2-member"]},
        "3": {"is_open": True, "selected_configuration": {"id": "t3-parts-v4-1122"}},
    }
    assert participant_survey_rounds(records, "ordinary", True, True)["3"]["is_open"]
    for participant in ("t1-member", "t2-member"):
        assert not participant_survey_rounds(records, participant, True, True)["3"]["is_open"]
    records["3"]["followup_participant_ids"] = ["t2-member"]
    assert participant_survey_rounds(records, "t2-member", True, True)["3"]["is_open"]
    records["3"]["is_open"] = False
    assert participant_survey_rounds(records, "t2-member", True, True)["3"]["is_open"]
    records["3"]["followup_participant_ids"] = []
    assert not participant_survey_rounds(records, "t2-member", True, True)["3"]["is_open"]


def test_t3_regular_roster_restricts_access_without_reopening_public_intake():
    from app.services.application_settings import participant_survey_rounds

    records = {"3": {
        "is_open": False,
        "selected_configuration": {"id": "selected"},
        "followup_participant_ids": ["regular", "missing"],
        "tester_participant_ids": ["tester", "regular"],
    }}
    for public_open in (False, True):
        records["3"]["is_open"] = public_open
        for paused in (False, True):
            regular = participant_survey_rounds(records, "regular", True, paused)["3"]
            assert regular["is_open"] and not regular["tester_access"]
            assert not participant_survey_rounds(records, "other", True, paused)["3"]["is_open"]
            assert not participant_survey_rounds(records, "missing", False, paused)["3"]["is_open"]
    records["3"]["is_open"] = False
    tester = participant_survey_rounds(records, "tester", True, True)["3"]
    assert tester["is_open"] and tester["tester_access"]
    records["3"]["period_ended"] = True
    for account in ("regular", "tester"):
        assert not participant_survey_rounds(records, account, True, True)["3"]["is_open"]


def test_closed_t3_opens_only_for_registered_testers_and_lists_them_separately():
    from app.services.application_settings import participant_survey_rounds
    from app.services.reporting import survey_allowlist_groups

    records = {
        "1": {"is_open": False, "followup_participant_ids": ["school-member"]},
        "3": {"is_open": False, "selected_configuration": {"id": "t3-parts-v4-1122"},
              "tester_participant_ids": ["tester-kid", "tester-teen"]},
    }
    assert [group["id"] for group in survey_allowlist_groups(records)] == ["t1-ungrouped", "t3-testing-accounts"]
    grouped_records = {
        **records,
        "2": {"followup_participant_ids": ["t2-member"]},
        "3": {
            **records["3"],
            "followup_participant_ids": ["t3-member", "t3-ungrouped-member"],
            "followup_groups": [{"id": "school", "participant_ids": ["t3-member"]}],
        },
    }
    assert [group["id"] for group in survey_allowlist_groups(grouped_records)] == [
        "t1-ungrouped", "t2-ungrouped", "t3-school", "t3-ungrouped", "t3-testing-accounts",
    ]
    for identifier in ("tester-kid", "tester-teen"):
        resolved = participant_survey_rounds(records, identifier, True, True)
        assert resolved["3"]["is_open"] and not resolved["1"]["is_open"]
        assert not participant_survey_rounds(records, identifier, True, True, allowlist_closed=True)["3"]["is_open"]
    for identifier in ("t3-member", "t3-ungrouped-member"):
        assert participant_survey_rounds(grouped_records, identifier, True, True)["3"]["is_open"]
        assert not participant_survey_rounds(grouped_records, identifier, True, True, allowlist_closed=True)["3"]["is_open"]
    assert not participant_survey_rounds(records, "tester-kid", False, True)["3"]["is_open"]
    assert not participant_survey_rounds(records, "ordinary", True, True)["3"]["is_open"]
    records["3"]["period_ended"] = True
    assert not participant_survey_rounds(records, "tester-kid", True, True)["3"]["is_open"]
    records["3"].update(period_ended=False, is_open=True)
    assert participant_survey_rounds(records, "ordinary", True, True)["3"]["is_open"]
    assert participant_survey_rounds(records, "ordinary", True, True, allowlist_closed=True)["3"]["is_open"]
    assert not participant_survey_rounds(records, "tester-kid", True, True)["3"]["is_open"]


def test_followup_allowlist_deadline_and_t3_without_t2(monkeypatch):
    import csv
    import io
    from datetime import timedelta
    import app.services.application_settings as policy
    from app.schemas.survey import SurveyDefinitionSummary, SurveyProgressRecord

    class SettingsRepository:
        records = {
            "1": {"configuration_id": "parts", "is_open": False, "period_ended": True},
            "2": {"configuration_id": "parts", "is_open": False, "period_ended": True},
            "3": {"configuration_id": "parts", "is_open": True, "period_ended": False},
            "4": {"is_open": False},
        }

        async def participation_settings(self):
            return {"participation_paused": True}

        async def survey_rounds(self, t1_open):
            return self.records

        async def update_survey_round(self, survey_round, changes, updated_by):
            self.records[str(survey_round)].update(changes)

    class Definitions(InMemoryDefinitions):
        async def list_definitions(self):
            return [SurveyDefinitionSummary(
                surveyRound=round_number, surveyVersion=f"part{part}", audience="all",
                part=part, questionCount=1, createdAt=datetime.now(UTC),
            ) for round_number in range(1, 5) for part in [1, 2]]

        async def get(self, survey_round, survey_version):
            if survey_version not in {"part1", "part2"}:
                return None
            return self.definition.model_copy(update={
                "survey_round": survey_round, "survey_version": survey_version,
                "spec": {"part": int(survey_version[-1])},
            })

    class Progress:
        async def get(self, participant_id, survey_round, survey_version):
            return None

        async def save(self, participant_id, progress):
            return SurveyProgressRecord(**progress.model_dump(exclude={"revision"}), revision=1, updatedAt=datetime.now(UTC))

    class Accounts(InMemoryParticipantAccounts):
        async def list_participants(self):
            return [self.account]

    class Responses(InMemoryResponses):
        async def list_responses(self, survey_round, survey_version):
            return [response for response in self.responses
                    if response.survey_round == survey_round and response.survey_version == survey_version]

    instant = policy.T2_FOLLOWUP_DEADLINE - timedelta(microseconds=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    monkeypatch.setattr(policy, "datetime", Clock)
    settings_repository, responses, jobs = SettingsRepository(), Responses(), InMemoryJobs()
    secret = "test-secret-at-least-thirty-two-bytes"
    app = create_app(
        Settings("test", None, "ai_us_test", (), secret),
        application_settings_repository=settings_repository,
        participant_account_repository=Accounts(),
        survey_definition_repository=Definitions(), survey_response_repository=responses,
        survey_progress_repository=Progress(), job_repository=jobs,
    )
    headers = {"Authorization": "Bearer " + create_access_token("participant-1", "participant", secret, 60)}
    admin = {"Authorization": "Bearer " + create_access_token("admin-1", "admin", secret, 60)}
    status_path = "/api/v1/participant/survey-status"
    payload = {"surveyRound": 2, "surveyVersion": "part1", "answers": {"q1": "answer"}, "submissionId": "followup"}
    draft = {"surveyRound": 2, "surveyVersion": "part1", "answers": {"q1": "answer"}, "revision": 0,
             "completedPage": 0, "nextPage": 1, "totalPages": 2, "clientSavedAt": datetime.now(UTC).isoformat()}
    with TestClient(app) as client:
        initial = client.get(status_path, headers=headers).json()
        assert initial["completedRounds"] == []
        assert initial["surveyAllowlistMember"] is False
        assert initial["surveyRoundsOpen"] == {"1": False, "2": False, "3": True, "4": False}
        assert client.get("/api/v1/participant/survey-configurations/2", headers=headers).json() == []
        assert client.post("/api/v1/survey-responses", headers=headers, json=payload).status_code == 403
        assert client.put("/api/v1/survey-progress", headers=headers, json=draft).status_code == 403
        assert client.post("/api/v1/survey-responses", headers=headers, json={**payload, "surveyRound": 3, "surveyVersion": "part2"}).status_code == 403
        assert client.post("/api/v1/survey-responses", headers=headers, json={**payload, "surveyRound": 3, "submissionId": "t3-no-t2"}).status_code == 202
        route = "/api/v1/admin/survey-round-settings/2"
        assert client.put(route, headers=headers, json={"followupParticipantIds": ["participant-1"]}).status_code == 403
        updated = client.put(route, headers=admin, json={"followupParticipantIds": ["participant-1", "participant-1"]})
        assert updated.status_code == 200
        assert updated.json()["followupParticipantCount"] == 1
        assert updated.json()["periodEnded"] is True and updated.json()["isOpen"] is False
        assert client.get(status_path, headers=headers).json()["surveyAllowlistMember"] is True
        assert client.get(status_path, headers=headers).json()["surveyRoundsOpen"]["2"] is True
        assert len(client.get("/api/v1/participant/survey-configurations/2", headers=headers).json()) == 2
        assert client.put("/api/v1/survey-progress", headers=headers, json=draft).status_code == 200
        assert client.post("/api/v1/survey-responses", headers=headers, json=payload).status_code == 202
        worker = QueueWorker(jobs, {"survey_response": lambda queued: store_survey_response(
            queued, app.state.survey_definition_repository, responses)})
        assert asyncio.run(worker.process_one())
        assert asyncio.run(worker.process_one())
        assert client.post("/api/v1/survey-responses", headers=headers, json={
            **payload, "surveyVersion": "part2", "answers": {"q1": "allowlisted-answer"},
            "submissionId": "followup-part2",
        }).status_code == 202
        assert asyncio.run(worker.process_one())
        export_path = "/api/v1/researcher/exports/survey-responses?survey_round=2&survey_version=part2"
        for suffix, expected_rows in [("", 1), ("&school_level=초등", 1), ("&school_level=중등", 0)]:
            exported = client.get(export_path + suffix, headers=admin)
            assert exported.status_code == 200
            rows = list(csv.reader(io.StringIO(exported.text.lstrip("\ufeff"))))
            assert len(rows) == expected_rows + 1
            if expected_rows:
                assert rows[1][rows[0].index("첫 번째 문항")] == "allowlisted-answer"
        assert client.get(export_path, headers=headers).status_code == 403
        for instant in [policy.T2_FOLLOWUP_DEADLINE, policy.T2_FOLLOWUP_DEADLINE + timedelta(seconds=1)]:
            assert client.get(status_path, headers=headers).json()["surveyAllowlistMember"] is True
            assert client.get(status_path, headers=headers).json()["surveyRoundsOpen"]["2"] is False
            assert client.get("/api/v1/participant/survey-configurations/2", headers=headers).json() == []
            assert client.put("/api/v1/survey-progress", headers=headers, json=draft).status_code == 403
            assert client.post("/api/v1/survey-responses", headers=headers, json={**payload, "submissionId": "late"}).status_code == 403
        assert settings_repository.records["2"]["period_ended"] is True
        assert settings_repository.records["4"]["is_open"] is False
        settings_repository.records["2"]["followup_participant_ids"] = ["participant-other"]
        assert client.get(status_path, headers=headers).json()["surveyAllowlistMember"] is False


@pytest.mark.parametrize("t1_fallback", [False, True])
def test_round_admission_blocks_writes_preserves_reads_and_finishes_queued_jobs(
    t1_fallback,
):
    from app.schemas.survey import SurveyProgressRecord
    from app.services.application_settings import default_survey_rounds

    class RoundSettings:
        async def participation_settings(self):
            return {"participation_paused": False}

        def __init__(self):
            self.records = {
                "1": {
                    "configuration_id": "parts",
                    "is_open": t1_fallback,
                    "period_ended": False,
                },
                "2": {
                    "configuration_id": "parts",
                    "is_open": True,
                    "period_ended": False,
                },
            }

        async def survey_rounds(self, t1_open):
            return {**default_survey_rounds(t1_open), **self.records}

        async def set_survey_round_open(self, survey_round, enabled, updated_by):
            self.records[str(survey_round)] = {
                "is_open": enabled,
                "updated_by": updated_by,
                "updated_at": datetime.now(UTC),
            }

        async def update_survey_round(self, survey_round, changes, updated_by):
            self.records.setdefault(str(survey_round), {"is_open": False}).update(
                {
                    **changes,
                    "updated_by": updated_by,
                    "updated_at": datetime.now(UTC),
                }
            )

    class Definitions(InMemoryDefinitions):
        async def list_definitions(self):
            from app.schemas.survey import SurveyDefinitionSummary

            return [
                SurveyDefinitionSummary(
                    surveyRound=round_number,
                    surveyVersion=f"part{part}",
                    audience="all",
                    part=part,
                    questionCount=1,
                    createdAt=datetime.now(UTC),
                )
                for round_number in range(1, 5)
                for part in [1, 2]
            ]

        async def get(self, survey_round, survey_version):
            if survey_round in range(1, 5) and survey_version in {"part1", "part2"}:
                return self.definition.model_copy(
                    update={
                        "survey_round": survey_round,
                        "survey_version": survey_version,
                        "spec": {"part": int(survey_version[-1])},
                    }
                )
            return None

    class Progress:
        record = None

        async def get(self, participant_id, survey_round, survey_version):
            return self.record

        async def save(self, participant_id, progress):
            self.record = SurveyProgressRecord(
                **progress.model_dump(exclude={"revision"}),
                revision=progress.revision + 1,
                updated_at=datetime.now(UTC),
            )
            return self.record

    settings_repository, definitions = RoundSettings(), Definitions()
    responses, jobs, progress = InMemoryResponses(), InMemoryJobs(), Progress()
    secret = "test-secret-at-least-thirty-two-bytes"
    app = create_app(
        Settings(
            "test", None, "ai_us_test", (), secret, t1_submissions_open=t1_fallback
        ),
        application_settings_repository=settings_repository,
        participant_account_repository=InMemoryParticipantAccounts(),
        survey_definition_repository=definitions,
        survey_response_repository=responses,
        survey_progress_repository=progress,
        job_repository=jobs,
    )
    headers = {
        "Authorization": "Bearer "
        + create_access_token("participant-1", "participant", secret, 60)
    }
    admin = {
        "Authorization": "Bearer " + create_access_token("admin-1", "admin", secret, 60)
    }
    submission = {
        "surveyRound": 2,
        "surveyVersion": "part1",
        "answers": {"q1": "original"},
        "submissionId": "accepted-before-close",
    }
    draft = {
        "surveyRound": 2,
        "surveyVersion": "part1",
        "answers": {"q1": "draft"},
        "revision": 0,
        "completedPage": 1,
        "nextPage": 2,
        "totalPages": 2,
        "clientSavedAt": "2026-10-23T00:00:00Z",
    }
    with TestClient(app) as client:
        status_path = "/api/v1/participant/survey-status"
        initial = client.get(status_path, headers=headers).json()
        assert initial["surveyRoundsOpen"] == {
            "1": t1_fallback,
            "2": True,
            "3": False,
            "4": False,
        }
        selected = client.get(
            "/api/v1/participant/survey-configurations/2", headers=headers
        )
        assert selected.status_code == 200
        assert [item["surveyVersion"] for item in selected.json()] == ["part1", "part2"]
        assert (
            client.get(
                "/api/v1/participant/survey-configurations/3", headers=headers
            ).json()
            == []
        )
        assert (
            client.get("/api/v1/participant/survey-configurations/2").status_code == 401
        )
        assert initial["surveyRoundStates"]["2"] == "open"
        assert (
            client.post(
                "/api/v1/survey-responses",
                headers=headers,
                json={**submission, "surveyVersion": "unselected"},
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/api/v1/survey-progress", headers=headers, json=draft
            ).status_code
            == 200
        )
        accepted = client.post(
            "/api/v1/survey-responses", headers=headers, json=submission
        )
        assert accepted.status_code == 202
        assert (
            client.put(
                "/api/v1/admin/survey-round-settings/2",
                headers=admin,
                json={"isOpen": False},
            ).status_code
            == 200
        )
        assert (
            client.get(status_path, headers=headers).json()["surveyRoundsOpen"]["2"]
            is False
        )
        before = progress.record.model_dump()
        assert (
            client.put(
                "/api/v1/survey-progress",
                headers=headers,
                json={**draft, "revision": 1, "answers": {"q1": "blocked"}},
            ).status_code
            == 403
        )
        assert progress.record.model_dump() == before
        assert (
            client.post(
                "/api/v1/survey-responses",
                headers=headers,
                json={**submission, "submissionId": "blocked-after-close"},
            ).status_code
            == 403
        )
        assert len(jobs.jobs) == 1
        saved = client.get(
            "/api/v1/survey-progress?surveyRound=2&surveyVersion=part1", headers=headers
        )
        assert saved.status_code == 200 and saved.json()["answers"] == {"q1": "draft"}
        worker = QueueWorker(
            jobs,
            {
                "survey_response": lambda payload: store_survey_response(
                    payload, definitions, responses
                )
            },
        )
        assert asyncio.run(worker.process_one()) is True
        assert (
            client.get(
                "/api/v1/submission-jobs/" + accepted.json()["submissionId"],
                headers=headers,
            ).json()["status"]
            == "completed"
        )
        assert responses.responses[0].answers == {"q1": "original"}
        assert client.get(status_path, headers=headers).json()[
            "completedVersionsByRound"
        ]["2"] == ["part1"]
        assert (
            client.get(
                "/api/v1/participant/survey-progress?survey_round=2", headers=headers
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/admin/survey-round-settings/2",
                headers=admin,
                json={"isOpen": True},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/survey-progress",
                headers=headers,
                json={**draft, "revision": 1},
            ).status_code
            == 409
        )
        assert (
            client.put(
                "/api/v1/survey-progress",
                headers=headers,
                json={**draft, "surveyVersion": "part2"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/survey-responses",
                headers=headers,
                json={
                    **submission,
                    "surveyVersion": "part2",
                    "submissionId": "reopened-part2",
                },
            ).status_code
            == 202
        )
        for enabled in [True, False]:
            assert (
                client.put(
                    "/api/v1/admin/survey-round-settings/1",
                    headers=admin,
                    json={"isOpen": enabled},
                ).status_code
                == 200
            )
            status = client.get(status_path, headers=headers).json()
            assert status["t1SubmissionsOpen"] is enabled
            assert status["surveyRoundsOpen"]["1"] is enabled
            assert client.post(
                "/api/v1/survey-responses",
                headers=headers,
                json={**submission, "surveyRound": 1, "submissionId": "t1-override"},
            ).status_code == (202 if enabled else 403)
        for survey_round in [3, 4]:
            assert (
                client.post(
                    "/api/v1/survey-responses",
                    headers=headers,
                    json={**submission, "surveyRound": survey_round},
                ).status_code
                == 403
            )
        assert (
            client.put(
                "/api/v1/admin/survey-round-settings/3",
                headers=admin,
                json={"configurationId": "parts"},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/admin/survey-round-settings/3",
                headers=admin,
                json={"isOpen": True},
            ).status_code
            == 200
        )
        status = client.get(status_path, headers=headers).json()
        assert status["surveyRoundsOpen"] == {
            "1": False,
            "2": True,
            "3": True,
            "4": False,
        }
        assert (
            client.post(
                "/api/v1/survey-responses",
                headers=headers,
                json={**submission, "surveyRound": 3, "submissionId": "t3-open"},
            ).status_code
            == 202
        )


def test_t2_first_part_order_completion_and_chat_gate_without_t1(open_participation_policy) -> None:
    from dataclasses import replace

    class Definitions(InMemoryDefinitions):
        async def get(self, survey_round, survey_version):
            if survey_round in {1, 2} and survey_version in {"part1", "part2"}:
                return self.definition.model_copy(
                    update={
                        "survey_round": survey_round,
                        "survey_version": survey_version,
                        "spec": {"part": int(survey_version[-1])},
                    }
                )
            return None

    definitions, responses, jobs = Definitions(), InMemoryResponses(), InMemoryJobs()
    participants = InMemoryParticipantAccounts()
    participants.account = replace(participants.account, chat_consent=True)
    secret = "test-secret-at-least-thirty-two-bytes"
    app = create_app(
        Settings("test", None, "ai_us_test", (), secret, t1_submissions_open=False),
        participant_account_repository=participants,
        survey_definition_repository=definitions,
        survey_response_repository=responses,
        job_repository=jobs,
    )
    headers = {
        "Authorization": "Bearer "
        + create_access_token("participant-1", "participant", secret, 60)
    }
    payload = {
        "surveyRound": 2,
        "surveyVersion": "part2",
        "answers": {"q1": "answer"},
        "submissionId": "second-before-first",
    }
    chat = {
        "submissionPoint": "afterRound2",
        "sourceType": "text",
        "rawInput": "synthetic test",
        "submissionId": "chat-t2",
    }
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/survey-responses", json=payload, headers=headers
            ).status_code
            == 403
        )
        assert jobs.jobs == []
        assert (
            client.post(
                "/api/v1/chat-submissions", json=chat, headers=headers
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/survey-responses",
                json={
                    **payload,
                    "surveyVersion": "part1",
                    "submissionId": "queued-part1",
                },
                headers=headers,
            ).status_code
            == 202
        )
        assert (
            client.post(
                "/api/v1/survey-responses", json=payload, headers=headers
            ).status_code
            == 403
        )
        responses.responses.append(
            SurveyResponseRecord(
                participantId="participant-1",
                surveyRound=2,
                surveyVersion="part1",
                answers={"q1": "first"},
                submittedAt=datetime.now(UTC),
            )
        )
        assert (
            client.get("/api/v1/participant/survey-status", headers=headers).json()[
                "completedRounds"
            ]
            == []
        )
        assert (
            client.post(
                "/api/v1/chat-submissions", json=chat, headers=headers
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/survey-responses", json=payload, headers=headers
            ).status_code
            == 202
        )
        responses.responses.append(
            SurveyResponseRecord(
                participantId="participant-1",
                surveyRound=2,
                surveyVersion="part2",
                answers={"q1": "second"},
                submittedAt=datetime.now(UTC),
            )
        )
        result = client.get("/api/v1/participant/survey-status", headers=headers).json()
        assert result["completedRounds"] == [2]
        assert result["completedVersionsByRound"]["1"] == []
        assert result["t1SubmissionsOpen"] is False
        response = client.post("/api/v1/chat-submissions", json=chat, headers=headers)
        assert response.status_code == 422
        assert "캐릭터 챗봇" in response.json()["detail"]
        participants.account = replace(participants.account, chat_consent=False)
        assert (
            client.post(
                "/api/v1/chat-submissions", json=chat, headers=headers
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/survey-responses",
                json={**payload, "surveyRound": 1},
                headers=headers,
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/v1/participant/survey-progress?survey_round=1", headers=headers
            ).status_code
            == 200
        )
