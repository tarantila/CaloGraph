"""Exercise successive formal analyses with real, owner-bound canonical context."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.expert.context as context_module
import app.expert.runs as runs
import app.expert.subscription_tools as subscription_tools
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import CONSENT_POLICY_VERSION, AIConsentPut, ConsentHistory
from app.ai.contracts import FinishReason, GenerationResult, ProviderKind, ToolTurnResult
from app.expert.chat_contracts import RunPut
from app.expert.context_encoding import encode_context
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.importers.apple_xml import AppleFoodCorrelation, AppleFoodNutrient
from app.models import ExpertRun, NutritionTarget, User, UserProfile
from app.nutrition.enums import CoverageState
from app.nutrition.models import (
    NutritionConsumptionEvent,
    NutritionFieldObservation,
    NutritionIngestionRun,
    NutritionProvenance,
    NutritionSourceObservation,
)
from app.services.apple_health_nutrition_ingestion import (
    create_apple_health_nutrition_run,
    persist_apple_food_correlation,
)
from tests.expert_quality_scenarios import _persist_synthetic_nutrition_days, quality_facts
from tests.test_ai_connections import KEY
from tests.test_expert_runs import _plan_connection, _queue_for_connection

FIRST = date(2026, 6, 30)
START = FIRST - timedelta(days=99)


def _records(value):
    if isinstance(value, dict) and set(value) == {"columns", "rows"}:
        return [dict(zip(value["columns"], row, strict=True)) for row in value["rows"]]
    return value


def _window(context, name):
    return next(item for item in _records(context["nutrition_check_in_windows"]) if item["window_id"] == name)


def _metric(window, name):
    return next(item for item in _records(window["metrics"]) if item["metric"] == name)


def _append_days(db: Session, owner: User, days: dict[date, tuple[str, str]]) -> None:
    """Append source-backed days without changing the existing provider policy."""
    ingestion = create_apple_health_nutrition_run(db, user_id=owner.id)
    for day, (energy, protein) in days.items():
        instant = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
        event = persist_apple_food_correlation(
            db, user_id=owner.id, run=ingestion, timezone=owner.timezone,
            correlation=AppleFoodCorrelation(
                source_name="Synthetic Apple Health", source_version="test", device=None,
                start_at=instant, end_at=instant, creation_at=instant,
                food_name="Synthetic follow-up day", external_uuid=f"continuity-{day}",
                metadata=(),
                nutrients=tuple(
                    AppleFoodNutrient(
                        raw_type=raw, raw_value=value, value=Decimal(value), unit=unit,
                        start_at=instant, end_at=instant, source_name="Synthetic Apple Health",
                        source_version="test",
                    )
                    for raw, value, unit in (
                        ("HKQuantityTypeIdentifierDietaryEnergyConsumed", energy, "kcal"),
                        ("HKQuantityTypeIdentifierDietaryProtein", protein, "g"),
                        ("HKQuantityTypeIdentifierDietaryCarbohydrates", "200", "g"),
                        ("HKQuantityTypeIdentifierDietaryFatTotal", "60", "g"),
                    )
                ),
            ),
        )
        event.coverage_state = CoverageState.COMPLETE.value
        source = db.get(NutritionSourceObservation, event.source_observation_id)
        assert source is not None
        source.coverage_state = CoverageState.COMPLETE.value
        for field in db.scalars(select(NutritionFieldObservation).where(
            NutritionFieldObservation.user_id == owner.id,
            NutritionFieldObservation.source_observation_id == source.id,
        )):
            field.coverage_state = CoverageState.COMPLETE.value
    ingestion.coverage_state = CoverageState.COMPLETE.value
    ingestion.status = "completed"
    db.commit()


def _facts(db: Session, owner: User):
    """Snapshot canonical evidence and account data around each read-only run."""
    tables = (
        NutritionIngestionRun, NutritionSourceObservation, NutritionConsumptionEvent,
        NutritionFieldObservation, NutritionProvenance,
    )
    return (
        tuple(
            tuple(db.execute(select(table.__table__).where(table.user_id == owner.id).order_by(table.id)).all())
            for table in tables
        ),
        quality_facts(db, owner),
    )


def _connection(db: Session, owner: User, provider: str):
    if provider == "plan":
        return _plan_connection(db, owner)
    connection, _ = ProviderConnectionService(db, owner=owner).put(
        uuid4(),
        ProviderConnectionPut(
            label="Synthetic local provider", provider_kind="local", model_id="synthetic-local",
            base_url="http://local.example/v1", enabled=True, api_key=KEY,
        ),
    )
    return connection


def _install_provider(monkeypatch, provider, clock):
    """Capture the actual outbound request, leaving run orchestration and validation intact."""
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = clock[0]
            return value if tz is None else value.astimezone(tz)

    monkeypatch.setattr(context_module, "datetime", FixedDateTime)
    monkeypatch.setattr(runs, "_now", lambda: clock[0])
    sent = []

    def respond(request):
        encoded = "".join(
            message.content.partition("\n")[2]
            for message in request.messages if message.content.startswith("CALOGRAPH_CONTEXT ")
        )
        context = json.loads(encoded)
        metadata = next(
            json.loads(line) for line in request.system_instruction.splitlines() if line.startswith('{"language":')
        )
        message = request.messages[-1].content
        sent.append((message, context, metadata))
        windows = _records(context["nutrition_check_in_windows"])
        if message == "fail":
            evidence = _window(sent[0][1], "trailing_7")["evidence_id"]
            assert evidence not in {item["evidence_id"] for item in windows}
        elif windows:
            evidence = next(
                (item["evidence_id"] for item in windows if item["window_id"] == "since_previous"),
                windows[0]["evidence_id"],
            )
        else:
            evidence = None
        findings = [{"kind": "observation", "text": "Synthetic observation.", "evidence_ids": [evidence]}] if evidence else []
        return GenerationResult(
            content=json.dumps({"text": "Synthetic answer.", "findings": findings}),
            model_id=request.model_id, finish_reason=FinishReason.SUCCESS,
        )

    if provider == "plan":
        monkeypatch.setattr(
            runs, "generate", lambda *_args, **_kwargs: pytest.fail("unexpected one-shot dispatch"),
        )

        def plan_turn(grant, turn_request, timeout, **_preview):
            assert grant.user_id and turn_request.tools and not turn_request.exchanges
            assert timeout <= 60
            result = respond(turn_request.request)
            return ToolTurnResult(model_id=result.model_id, final=result)

        monkeypatch.setattr(subscription_tools, "generate_subscription_turn", plan_turn)
    else:
        def local_generate(kind, *, request, **_kwargs):
            assert kind == ProviderKind.LOCAL
            return respond(request)

        monkeypatch.setattr(runs, "generate", local_generate)
    return sent


def _run(db, owner, connection, *, message="analysis"):
    identifier = _queue_for_connection(db, owner, connection, mode="analysis", message=message)
    runs.execute_run(owner.id, identifier)
    return runs.ExpertRunService(db, owner=owner).get_run(identifier)


def _follow_up(db, owner, connection, analysis):
    prefs = ExpertPreferencesService(db, owner=owner).get()
    consent, _ = AIConsentService(db, owner=owner).put(uuid4(), AIConsentPut(
        connection_id=connection.id, configuration_version=connection.configuration_version,
        purpose="nutrition_chat", data_domains=prefs.data_domains, include_meal_names=prefs.include_meal_names,
        history=ConsentHistory(mode="all_available", start=None, end=None),
        policy_version=CONSENT_POLICY_VERSION,
    ))
    identifier = uuid4()
    service = runs.ExpertRunService(db, owner=owner)
    service.put_run(analysis.conversation_id, identifier, RunPut(
        kind="chat", message="chat", connection_id=connection.id,
        connection_version=connection.configuration_version, preferences_version=prefs.configuration_version,
        consent_id=consent.id,
    ))
    runs.execute_run(owner.id, identifier)
    return service.get_run(identifier)


def _stored_context(db, owner, view, outbound):
    row = db.get(ExpertRun, (owner.id, view.id), populate_existing=True)
    assert row is not None and row.context is not None
    stored = dict(row.context)
    assert stored.pop("attachments") == []
    assert json.loads(encode_context(stored)) == outbound
    return stored


def _assert_window(window, start, end, recorded):
    assert window["status"] == "available"
    assert (window["requested_start"], window["requested_end"]) == (start.isoformat(), end.isoformat())
    assert (window["covered_start"], window["covered_end"]) == (start.isoformat(), end.isoformat())
    days = (end - start).days + 1
    assert window["requested_calendar_days"] == window["covered_calendar_days"] == days
    selected = [values for day, values in recorded.items() if start <= day <= end]
    assert window["nutrition_days_with_data"] == len(selected)
    assert [(item["provider_key"], item["days_with_data"]) for item in _records(window["providers"])] == [
        ("apple_health", len(selected)),
    ]
    for name, position in (("dietary_energy_kcal", 0), ("protein_g", 1)):
        metric = _metric(window, name)
        expected = sum((values[position] for values in selected), Decimal(0))
        assert metric["count"] == len(selected)
        assert Decimal(metric["total"]) == expected
        assert Decimal(metric["mean"]) == expected / len(selected)
    missing = _metric(window, "fiber_g")
    assert missing["count"] == 0 and missing["total"] is None and missing["mean"] is None


@pytest.mark.parametrize("provider", ["local", "plan"])
@pytest.mark.parametrize("elapsed", [8, 40])
def test_successive_analyses_keep_the_last_successful_formal_anchor(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, provider: str, elapsed: int,
) -> None:
    clock = [datetime(2026, 6, 30, 12, tzinfo=UTC)]
    sent = _install_provider(monkeypatch, provider, clock)
    # Give the profile and targets a bounded, meaningful history as well.
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.valid_from = START
    db.add(UserProfile(user_id=user.id, diet_type="vegetarian", health_notes="Synthetic note"))
    db.commit()
    recorded = {
        START + timedelta(days=offset): (Decimal("1800.25") + offset, Decimal("0") if offset == 10 else Decimal("100"))
        for offset in range(100) if offset % 10 not in (4, 7)
    }
    _persist_synthetic_nutrition_days(db, user, tuple(
        (day, str(energy), str(protein)) for day, (energy, protein) in recorded.items()
    ), label="continuity-base")
    db.commit()
    connection = _connection(db, user, provider)
    before = _facts(db, user)

    first = _run(db, user, connection, message="first")
    assert first.state == "succeeded", first.error_code
    assert (first.coverage_start, first.coverage_end) == (START, FIRST)
    assert len(sent) == 1
    _, first_context, metadata = sent[0]
    assert metadata["previous_check_in_coverage_end"] is None
    assert {item["window_id"] for item in _records(first_context["nutrition_check_in_windows"])} == {
        "trailing_7", "previous_7", "trailing_30", "previous_30",
    }
    first_aggregates = _records(first_context["aggregates"])
    assert first_aggregates[0]["start"] == START.isoformat()
    assert first_aggregates[-1]["end"] == FIRST.isoformat()
    assert sum(item["nutrition_days_with_data"] for item in first_aggregates) == len(recorded)
    assert first.answer and first.answer.findings[0].evidence_ids[0] == _window(first_context, "trailing_7")["evidence_id"]
    _stored_context(db, user, first, first_context)
    assert _facts(db, user) == before

    extra = {
        FIRST + timedelta(days=1): (Decimal("1900.25"), Decimal("100")),
        FIRST + timedelta(days=3): (Decimal("1800.25"), Decimal("120")),
        FIRST + timedelta(days=elapsed): (Decimal("2000.25"), Decimal("0")),
    }
    _append_days(db, user, {day: (str(energy), str(protein)) for day, (energy, protein) in extra.items()})
    recorded.update(extra)
    after_ingestion = _facts(db, user)

    clock[0] += timedelta(days=elapsed - 1)
    chat = _follow_up(db, user, connection, first)
    assert chat.state == "succeeded", chat.error_code
    assert chat.conversation_id == first.conversation_id and chat.kind == "chat"
    assert sent[-1][1]["nutrition_check_in_windows"] == []
    _stored_context(db, user, chat, sent[-1][1])
    clock[0] += timedelta(seconds=1)
    failed = _run(db, user, connection, message="fail")
    assert failed.state == "failed" and failed.error_code == "invalid_evidence"
    clock[0] += timedelta(seconds=1)
    cancelled_id = _queue_for_connection(db, user, connection, mode="analysis", message="cancelled")
    service = runs.ExpertRunService(db, owner=user)
    assert service.cancel(cancelled_id).state == "cancelled"
    runs.execute_run(user.id, cancelled_id)
    assert [message for message, _, _ in sent] == ["first", "chat", "fail"]

    # A newer successful analysis belonging to another account is never an anchor.
    other = User(username="synthetic-continuity-other", password_hash="synthetic-only", timezone="Europe/Berlin")
    db.add(other)
    db.commit()
    other_connection = _connection(db, other, provider)
    clock[0] += timedelta(seconds=1)
    decoy = _run(db, other, other_connection, message="other")
    assert decoy.state == "succeeded", decoy.error_code
    assert decoy.coverage_end == FIRST + timedelta(days=elapsed - 1)
    assert decoy.preferences_version == first.preferences_version

    clock[0] = datetime(2026, 6, 30, 12, tzinfo=UTC) + timedelta(days=elapsed)
    second = _run(db, user, connection, message="second")
    assert second.state == "succeeded", second.error_code
    assert second.conversation_id != first.conversation_id
    assert (second.coverage_start, second.coverage_end) == (START, FIRST + timedelta(days=elapsed))
    assert [message for message, _, _ in sent] == ["first", "chat", "fail", "other", "second"]
    _, context, metadata = sent[-1]
    assert metadata["previous_check_in_coverage_end"] == FIRST.isoformat()
    assert len(_records(context["nutrition_check_in_windows"])) == 6
    _assert_window(_window(context, "since_previous"), FIRST + timedelta(days=1), FIRST + timedelta(days=elapsed), recorded)
    _assert_window(
        _window(context, "previous_since_previous"), FIRST - timedelta(days=elapsed - 1), FIRST, recorded,
    )
    daily = {item["date"]: item for item in _records(context["daily_nutrition"])}
    zero = daily[(FIRST + timedelta(days=elapsed)).isoformat()]
    missing = daily[(FIRST + timedelta(days=elapsed - 1)).isoformat()]
    assert zero["provider_key"] == "apple_health" and Decimal(zero["values"]["protein_g"]) == 0
    assert zero["values"]["fiber_g"] is None
    assert missing["provider_key"] is None and missing["values"]["protein_g"] is None
    current_aggregates = {item["evidence_id"]: item for item in _records(context["aggregates"])}
    assert all(current_aggregates[item["evidence_id"]] == item for item in first_aggregates)
    since = _window(context, "since_previous")
    assert second.answer and second.answer.findings[0].evidence_ids == (since["evidence_id"],)
    stored = _stored_context(db, user, second, context)
    assert any(item["evidence_id"] == since["evidence_id"] for item in stored["nutrition_check_in_windows"])
    assert _facts(db, user) == after_ingestion

    # A later analysis must use the most recent success when multiple anchors exist.
    second_end = FIRST + timedelta(days=elapsed)
    last_day = second_end + timedelta(days=1)
    _append_days(db, user, {last_day: ("2100.25", "110")})
    recorded[last_day] = (Decimal("2100.25"), Decimal("110"))
    after_ingestion = _facts(db, user)
    clock[0] += timedelta(days=2)
    third = _run(db, user, connection, message="third")
    assert third.state == "succeeded", third.error_code
    assert [message for message, _, _ in sent] == ["first", "chat", "fail", "other", "second", "third"]
    _, context, metadata = sent[-1]
    assert metadata["previous_check_in_coverage_end"] == second_end.isoformat()
    _assert_window(_window(context, "since_previous"), last_day, second_end + timedelta(days=2), recorded)
    _assert_window(_window(context, "previous_since_previous"), second_end - timedelta(days=1), second_end, recorded)
    assert third.answer and third.answer.findings[0].evidence_ids == (_window(context, "since_previous")["evidence_id"],)
    _stored_context(db, user, third, context)
    assert _facts(db, user) == after_ingestion


@pytest.mark.parametrize("provider", ["local", "plan"])
def test_changed_preferences_restart_formal_coverage_anchor(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    clock = [datetime(2026, 6, 30, 12, tzinfo=UTC)]
    sent = _install_provider(monkeypatch, provider, clock)
    _persist_synthetic_nutrition_days(db, user, tuple(
        (FIRST - timedelta(days=offset), "1800.25", "100") for offset in (2, 1, 0)
    ), label="continuity-reset")
    db.commit()
    connection = _connection(db, user, provider)
    first = _run(db, user, connection, message="old preferences")
    assert first.state == "succeeded", first.error_code
    prefs = ExpertPreferencesService(db, owner=user).get()
    changed = ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=prefs.data_domains, include_meal_names=False,
    ))
    assert changed.configuration_version > first.preferences_version
    clock[0] += timedelta(days=8)
    second = _run(db, user, connection, message="new preferences")
    assert second.state == "succeeded", second.error_code
    assert second.preferences_version == changed.configuration_version
    _, context, metadata = sent[-1]
    assert metadata["previous_check_in_coverage_end"] is None
    assert {item["window_id"] for item in _records(context["nutrition_check_in_windows"])} == {
        "trailing_7", "previous_7", "trailing_30", "previous_30",
    }
    assert _window(context, "trailing_30")["status"] == "clipped"
    assert _window(context, "previous_30")["status"] == "unavailable"
    empty = _metric(_window(context, "trailing_7"), "protein_g")
    assert empty["count"] == 0 and empty["total"] is None
    _stored_context(db, user, second, context)
    clock[0] += timedelta(days=1)
    third = _run(db, user, connection, message="same preferences")
    assert third.state == "succeeded", third.error_code
    assert sent[-1][2]["previous_check_in_coverage_end"] == second.coverage_end.isoformat()
    assert [message for message, _, _ in sent] == ["old preferences", "new preferences", "same preferences"]
