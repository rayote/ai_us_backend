from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Protocol


class ApplicationSettingsRepository(Protocol):
    async def participation_settings(self) -> dict[str, Any]: ...

    async def set_participation_paused(self, paused: bool, updated_by: str) -> dict[str, Any]: ...

    async def set_survey_allowlist_closed(self, closed: bool, updated_by: str) -> dict[str, Any]: ...

    async def set_chat_submissions_paused(self, paused: bool, updated_by: str) -> dict[str, Any]: ...

    async def auto_approval_enabled(self) -> bool: ...

    async def set_auto_approval(self, enabled: bool, updated_by: str) -> bool: ...

    async def survey_rounds(self, t1_open: bool) -> dict[str, dict[str, Any]]: ...

    async def set_survey_round_open(
        self, survey_round: int, enabled: bool, updated_by: str
    ) -> None: ...

    async def update_survey_round(
        self, survey_round: int, changes: dict[str, Any], updated_by: str
    ) -> None: ...


def survey_configurations(definitions: list[Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[tuple[int, str], list[Any]] = {}
    for definition in definitions:
        if definition.part not in (1, 2) or not definition.question_count:
            continue
        family = re.sub(
            r"(^|-)(elem|elementary|secondary|all|common)(?=-|$)",
            r"\1",
            definition.survey_version,
        )
        family = re.sub(r"(^|-)part[12](?=-|$)", r"\1parts", family).strip("-")
        family = re.sub(r"-+", "-", family)
        grouped.setdefault((definition.survey_round, family), []).append(definition)
    result: dict[str, list[dict[str, Any]]] = {
        str(round_number): [] for round_number in range(1, 5)
    }
    for (round_number, family), records in sorted(grouped.items()):
        if str(round_number) not in result:
            continue
        identities = {(record.audience, record.part) for record in records}
        common = {("all", 1), ("all", 2)}
        separate = {
            ("elementary", 1),
            ("elementary", 2),
            ("secondary", 1),
            ("secondary", 2),
        }
        required = common if common.issubset(identities) else separate
        if not required.issubset(identities) or any(
            sum((record.audience, record.part) == identity for record in records) != 1
            for identity in required
        ):
            continue
        versions = [
            {
                "surveyVersion": record.survey_version,
                "audience": record.audience,
                "part": record.part,
            }
            for record in records
            if (record.audience, record.part) in required
        ]
        release = family.split("-parts-", 1)[-1]
        result[str(round_number)].append(
            {
                "id": family,
                "label": f"{round_number}회차 · {release} · "
                + ("공통" if required == common else "초등·중고등")
                + " 파트 1·2",
                "versions": versions,
            }
        )
    return result


def resolve_survey_rounds(
    records: dict[str, dict[str, Any]], configurations: dict[str, list[dict[str, Any]]]
) -> dict[str, dict[str, Any]]:
    result = {}
    for key, record in records.items():
        available = configurations.get(key, [])
        legacy_id = {"1": "t1-parts-v2-0916", "2": "t2-parts-v9-1022"}.get(key)
        selected_id = record.get("configuration_id", legacy_id)
        selected = next((item for item in available if item["id"] == selected_id), None)
        ended = record.get("period_ended", key == "1" and not record["is_open"]) is True
        allowed = record["is_open"] is True and not ended
        state = (
            "preparing"
            if selected is None
            else "closed" if ended else "open" if allowed else "preparing"
        )
        result[key] = {
            **record,
            "configuration_id": selected_id if selected else None,
            "period_ended": ended,
            "submission_allowed": allowed,
            "is_open": state == "open",
            "state": state,
            "configurations": available,
            "selected_configuration": selected,
        }
        if key == "4":
            result[key].update(is_open=False, submission_allowed=False, state="closed")
    return result


T2_FOLLOWUP_DEADLINE = datetime(2026, 11, 15, 15, tzinfo=UTC)


def t1_followup_deadline(record: dict[str, Any]) -> datetime | None:
    deadline = record.get("followup_deadline")
    if not isinstance(deadline, datetime):
        return None
    return deadline.replace(tzinfo=UTC) if deadline.tzinfo is None else deadline


def participant_survey_rounds(
    records: dict[str, dict[str, Any]],
    participant_id: str,
    existing_participant: bool,
    paused: bool,
    now: datetime | None = None,
    *,
    allowlist_closed: bool = False,
) -> dict[str, dict[str, Any]]:
    current_time = now or datetime.now(UTC)
    t1_members = records.get("1", {}).get("followup_participant_ids", [])
    t2_members = records.get("2", {}).get("followup_participant_ids", [])
    result = {}
    for key, record in records.items():
        allowed = not paused and record["is_open"]
        state = "paused" if paused else record.get("state", "open" if allowed else "preparing")
        listed = participant_id in record.get("followup_participant_ids", [])
        configured = record.get("selected_configuration") is not None
        tester_access = False
        if key == "1" and "followup_participant_ids" in record:
            deadline = t1_followup_deadline(record)
            unlimited = "followup_deadline" in record and record["followup_deadline"] is None
            allowed = bool(listed and configured and (unlimited or
                           (deadline is not None and current_time < deadline)))
            state = "open" if allowed else "closed"
        if key == "2" and "followup_participant_ids" in record:
            allowed = listed and configured and current_time < T2_FOLLOWUP_DEADLINE
            state = "open" if allowed else "closed"
        if key == "3":
            roster_configured = "followup_participant_ids" in record
            if roster_configured:
                allowed = (
                    existing_participant and listed and configured
                    and not record.get("period_ended")
                )
                state = "open" if allowed else "closed" if configured else state
            else:
                allowed = bool(record["is_open"] and existing_participant)
                state = "open" if allowed else "closed" if record["is_open"] else state
        if key in {"2", "3"} and participant_id in t1_members and not listed:
            allowed, state = False, "closed"
        if key == "3" and participant_id in t2_members and not listed:
            allowed, state = False, "closed"
        if key == "3":
            tester = participant_id in record.get("tester_participant_ids", [])
            if not allowlist_closed and not allowed and not record["is_open"] and tester and existing_participant and configured and not record.get("period_ended"):
                allowed, state = True, "open"
                tester_access = True
            elif tester and not listed and record["is_open"]:
                allowed, state = False, "closed"
        if key == "4" or (allowlist_closed and "followup_participant_ids" in record):
            allowed, state = False, "closed"
        result[key] = {**record, "is_open": allowed, "state": state, "tester_access": tester_access}
    return result


def default_survey_rounds(t1_open: bool) -> dict[str, dict[str, Any]]:
    return {
        str(survey_round): {"is_open": enabled}
        for survey_round, enabled in [(1, t1_open), (2, True), (3, False), (4, False)]
    }


async def load_survey_rounds(
    repository: ApplicationSettingsRepository | None,
    t1_open: bool,
    definitions: Any = None,
    researchers: Any = None,
) -> dict[str, dict[str, Any]]:
    if repository is None:
        return default_survey_rounds(t1_open)
    records = await repository.survey_rounds(t1_open)
    if definitions is not None:
        records = resolve_survey_rounds(
            records, survey_configurations(await definitions.list_definitions())
        )
    if researchers is not None:
        usernames: dict[str, str | None] = {}
        for survey_round, record in records.items():
            updated_by = record.get("updated_by")
            if updated_by:
                if updated_by not in usernames:
                    usernames[updated_by] = await researchers.find_username_by_id(
                        updated_by
                    )
                records[survey_round] = {
                    **record,
                    "updated_by": usernames[updated_by] or updated_by,
                }
    return records


class MongoApplicationSettingsRepository:
    _DOCUMENT_ID = "participant_application"

    def __init__(self, collection: Any) -> None:
        self._collection = collection

    async def participation_settings(self) -> dict[str, Any]:
        document = await self._collection.find_one(
            {"_id": self._DOCUMENT_ID},
            projection={
                "_id": 0, "participation_paused": 1,
                "participation_paused_updated_at": 1, "participation_paused_updated_by": 1,
                "survey_allowlist_closed": 1, "survey_allowlist_closed_updated_at": 1,
                "survey_allowlist_closed_updated_by": 1,
                "chat_submissions_paused": 1, "chat_submissions_paused_updated_at": 1,
                "chat_submissions_paused_updated_by": 1,
            },
        )
        document = document or {}
        paused = document.get("participation_paused", False)
        if type(paused) is not bool:
            raise ValueError("Invalid participation pause setting")
        closed = document.get("survey_allowlist_closed", False)
        if type(closed) is not bool:
            raise ValueError("Invalid survey allowlist closure setting")
        return {
            "participation_paused": paused,
            "updated_at": document.get("participation_paused_updated_at"),
            "updated_by": document.get("participation_paused_updated_by"),
            "survey_allowlist_closed": closed,
            "survey_allowlist_closed_updated_at": document.get("survey_allowlist_closed_updated_at"),
            "survey_allowlist_closed_updated_by": document.get("survey_allowlist_closed_updated_by"),
            "chat_submissions_paused": document.get("chat_submissions_paused", False),
            "chat_submissions_paused_updated_at": document.get("chat_submissions_paused_updated_at"),
            "chat_submissions_paused_updated_by": document.get("chat_submissions_paused_updated_by"),
        }

    async def set_participation_paused(self, paused: bool, updated_by: str) -> dict[str, Any]:
        updated_at = datetime.now(UTC)
        await self._collection.update_one(
            {"_id": self._DOCUMENT_ID},
            {"$set": {
                "participation_paused": paused,
                "participation_paused_updated_at": updated_at,
                "participation_paused_updated_by": updated_by,
            }},
            upsert=True,
        )
        return {"participation_paused": paused, "updated_at": updated_at, "updated_by": updated_by}

    async def set_survey_allowlist_closed(self, closed: bool, updated_by: str) -> dict[str, Any]:
        await self._collection.update_one(
            {"_id": self._DOCUMENT_ID},
            {"$set": {
                "survey_allowlist_closed": closed,
                "survey_allowlist_closed_updated_at": datetime.now(UTC),
                "survey_allowlist_closed_updated_by": updated_by,
            }},
            upsert=True,
        )
        return await self.participation_settings()

    async def set_chat_submissions_paused(self, paused: bool, updated_by: str) -> dict[str, Any]:
        updated_at = datetime.now(UTC)
        record = {
            "chat_submissions_paused": paused,
            "chat_submissions_paused_updated_at": updated_at,
            "chat_submissions_paused_updated_by": updated_by,
        }
        await self._collection.update_one(
            {"_id": self._DOCUMENT_ID}, {"$set": record}, upsert=True,
        )
        return record

    async def auto_approval_enabled(self) -> bool:
        document = await self._collection.find_one({"_id": self._DOCUMENT_ID})
        return bool(document and document.get("auto_approval", False))

    async def set_auto_approval(self, enabled: bool, updated_by: str) -> bool:
        await self._collection.update_one(
            {"_id": self._DOCUMENT_ID},
            {
                "$set": {
                    "auto_approval": enabled,
                    "updated_at": datetime.now(UTC),
                    "updated_by": updated_by,
                }
            },
            upsert=True,
        )
        return enabled

    async def survey_rounds(self, t1_open: bool) -> dict[str, dict[str, Any]]:
        document = await self._collection.find_one({"_id": self._DOCUMENT_ID})
        stored = (document or {}).get("survey_rounds", {})
        rounds = default_survey_rounds(t1_open)
        for key, default in rounds.items():
            record = stored.get(key, {})
            rounds[key] = {
                **record,
                "is_open": record.get("is_open", default["is_open"]) is True,
                "updated_at": record.get("updated_at"),
                "updated_by": record.get("updated_by"),
            }
        return rounds

    async def set_survey_round_open(
        self, survey_round: int, enabled: bool, updated_by: str
    ) -> None:
        await self.update_survey_round(survey_round, {"is_open": enabled}, updated_by)

    async def update_survey_round(
        self, survey_round: int, changes: dict[str, Any], updated_by: str
    ) -> None:
        if survey_round not in range(1, 5):
            raise ValueError("설문 회차가 올바르지 않습니다.")
        if not changes or set(changes) - {
            "is_open",
            "configuration_id",
            "period_ended",
            "followup_participant_ids",
            "followup_deadline",
            "followup_groups",
            "tester_participant_ids",
        }:
            raise ValueError("설문 설정 항목이 올바르지 않습니다.")
        prefix = f"survey_rounds.{survey_round}"
        await self._collection.update_one(
            {"_id": self._DOCUMENT_ID},
            {
                "$set": {
                    **{f"{prefix}.{key}": value for key, value in changes.items()},
                    f"{prefix}.updated_at": datetime.now(UTC),
                    f"{prefix}.updated_by": updated_by,
                }
            },
            upsert=True,
        )
