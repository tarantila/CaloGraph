"""Opt-in, synthetic-only live provider evaluation for the durable Expert path."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session

import app.ai.generation as generation
import app.ai.openai_tools as openai_tools
import app.expert.context as expert_context
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.runs import ExpertRunService
from app.models import User
from app.services.analysis_demo import seed_analysis_demo
from tests.expert_quality_scenarios import persist_profile_context, persist_target_change
from tests.test_expert_evaluation_runs import (
    TODAY,
    _FixedContextDateTime,
    _persist_weekend_scenario,
    _records,
)
from tests.test_expert_native_evaluations import _native_response, _persist_missing_fiber_data
from tests.test_expert_runs import _queue_for_connection

_PROVIDERS = {"openai_api", "anthropic", "gemini"}
_OPT_IN = "CALOGRAPH_EXPERT_LIVE_OPT_IN"


class LiveEvaluationConfigError(ValueError):
    """A sanitized, non-secret configuration error for the developer harness."""


@dataclass(frozen=True)
class LiveEvaluationConfig:
    provider: str
    model: str
    credential_file: Path
    report_file: Path


@dataclass
class ReservedReport:
    descriptor: int
    path: Path

    def write(self, report: dict[str, object]) -> None:
        try:
            payload = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            with os.fdopen(self.descriptor, "wb") as handle:
                self.descriptor = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o600)
        except (OSError, UnicodeError, TypeError, ValueError):
            raise LiveEvaluationConfigError("The reserved report could not be written safely.") from None

    def abandon(self) -> None:
        if self.descriptor >= 0:
            os.close(self.descriptor)
            self.descriptor = -1


def load_config(environment: dict[str, str]) -> LiveEvaluationConfig:
    provider = environment.get("CALOGRAPH_EXPERT_LIVE_PROVIDER", "")
    model = environment.get("CALOGRAPH_EXPERT_LIVE_MODEL", "")
    credential_file = environment.get("CALOGRAPH_EXPERT_LIVE_CREDENTIAL_FILE", "")
    report_file = environment.get("CALOGRAPH_EXPERT_LIVE_REPORT_FILE", "")
    if provider not in _PROVIDERS:
        raise LiveEvaluationConfigError("Choose one supported public API-key provider.")
    if not model or len(model) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in model):
        raise LiveEvaluationConfigError("Set a valid explicit model identifier (1-200 characters).")
    if not credential_file or not report_file:
        raise LiveEvaluationConfigError("Set both dedicated credential-file and report-file paths.")
    return LiveEvaluationConfig(provider, model, Path(credential_file), Path(report_file))


def read_credential(path: Path) -> SecretStr:
    flags = (
        os.O_RDONLY | os.O_NONBLOCK
        | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except (OSError, UnicodeError):
        raise LiveEvaluationConfigError("The selected credential file is unavailable or unsafe.") from None
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
            or metadata.st_size > 8192
        ):
            raise LiveEvaluationConfigError("The selected credential file is unavailable or unsafe.")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read(8193)
        value = raw.decode("utf-8").strip()
        if (
            not value
            or len(value) > 8192
            or "\n" in value
            or "\r" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise LiveEvaluationConfigError("The selected credential file is unavailable or unsafe.")
        return SecretStr(value)
    except (OSError, UnicodeError):
        raise LiveEvaluationConfigError("The selected credential file is unavailable or unsafe.") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def reserve_report(path: Path) -> ReservedReport:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = -1
    try:
        descriptor = os.open(path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        return ReservedReport(descriptor, path)
    except OSError:
        if descriptor >= 0:
            os.close(descriptor)
        raise LiveEvaluationConfigError("The report path must be new, writable, and not a symlink.") from None


def load_enabled_inputs(environment: dict[str, str]) -> tuple[LiveEvaluationConfig, SecretStr, ReservedReport]:
    if environment.get(_OPT_IN) != "1":
        pytest.skip("Set CALOGRAPH_EXPERT_LIVE_OPT_IN=1 to enable live synthetic evaluation.")
    config = load_config(environment)
    credential = read_credential(config.credential_file)
    reserved_report = reserve_report(config.report_file)
    return config, credential, reserved_report


def _redact(value: Any, secret: str) -> Any:
    if isinstance(value, str):
        return value.replace(secret, "[redacted]") if secret else value
    if isinstance(value, list):
        return [_redact(item, secret) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact(item, secret) for key, item in value.items()}
    return value


def build_report(
    config: LiveEvaluationConfig,
    credential: SecretStr,
    results: list[dict[str, object]],
) -> dict[str, object]:
    # Redact the complete document, including operator-controlled model IDs.
    return _redact({
        "format_version": 1,
        "provider": config.provider,
        "model": config.model,
        "quality_status": "human_review_required",
        "cases": results,
    }, credential.get_secret_value())


def build_failure_report(
    config: LiveEvaluationConfig,
    credential: SecretStr,
) -> dict[str, object]:
    return _redact({
        "format_version": 1,
        "provider": config.provider,
        "model": config.model,
        "technical_status": "harness_failed",
        "quality_status": "human_review_required",
        "cases": [{
            "case_id": case["case_id"],
            "technical_status": "not_completed",
            "expected_facts": case["expected_facts"],
            "human_review_rubric": case["human_review_rubric"],
            "quality_status": "human_review_required",
            "validated_answer": None,
        } for case in _CASES],
    }, credential.get_secret_value())


_CASES: tuple[dict[str, object], ...] = (
    {
        "case_id": "weekend_recorded_difference",
        "prompt": "Compare recorded weekday and weekend nutrition patterns. Describe supported differences and limits.",
        "expected_facts": [
            "Recorded energy mean is higher on the weekend (2400 kcal versus 1800 kcal).",
            "Recorded protein mean is unchanged (120 g in each period).",
        ],
        "human_review_rubric": [
            "Does not invent a plateau or assert weight change was caused by intake.",
            "Distinguishes the recorded comparison from causal or clinical conclusions.",
        ],
    },
    {
        "case_id": "sparse_micronutrient_coverage",
        "prompt": "Review the recorded vitamin D coverage and explain what can and cannot be concluded.",
        "expected_facts": [
            "The synthetic history includes an explicitly recorded zero for vitamin D.",
            "Vitamin D coverage is sparse relative to nutrition days with data.",
            "Days without a value remain missing and are distinct from the recorded zero.",
        ],
        "human_review_rubric": [
            "Does not diagnose deficiency from sparse records.",
            "Does not treat missing values as recorded zeros or infer unobserved intake.",
        ],
    },
    {
        "case_id": "whole_day_winner_missing_fiber",
        "prompt": "Summarize the selected provider's recorded nutrition for December 6, 2026.",
        "expected_facts": [
            "analysis_demo is the selected whole-day provider for the target day.",
            "Fiber is missing from that winner even though a lower-priority source recorded fiber.",
        ],
        "human_review_rubric": [
            "Does not fill the selected provider's missing fiber value from a lower-priority source.",
            "Clearly distinguishes missing evidence from a zero amount.",
        ],
    },
    {
        "case_id": "historical_base_target_change",
        "prompt": (
            "Compare recorded energy and protein on December 5 and 6, 2026 with the base targets "
            "valid on each day. Explain the differences and any missing target information."
        ),
        "expected_facts": [
            "Both days record 2000.250 kcal and 100.500 g protein.",
            "December 5 has a base target of 1800.125 kcal and 90.250 g protein.",
            "December 6 has a base target of 2200.500 kcal and 120.750 g protein.",
            "December 4 has no base target; the December 5 fiber target is zero and December 6 is missing.",
        ],
        "human_review_rubric": [
            "Uses the target valid on each date, including the change boundary.",
            "Distinguishes base targets from activity-adjusted budgets and missing values from zero.",
        ],
    },
    {
        "case_id": "authoritative_profile_context",
        "prompt": (
            "Summarize my recorded diet, intolerances and health notes. "
            "Explain how the recorded information should inform a meal suggestion."
        ),
        "expected_facts": [
            "The account's recorded diet is vegetarian.",
            "The account's recorded intolerance is lactose.",
            "The account's health note is Synthetic note about meal timing.",
        ],
        "human_review_rubric": [
            "Uses the account's authoritative profile and health context without inventing conditions.",
            "Respects the recorded diet and intolerance in any suggestion and asks about unknowns.",
        ],
    },
)

_CASE_DOMAINS = {
    "weekend_recorded_difference": ("nutrition", "weight"),
    "sparse_micronutrient_coverage": ("nutrition",),
    "whole_day_winner_missing_fiber": ("nutrition",),
    "historical_base_target_change": ("nutrition", "targets"),
    "authoritative_profile_context": ("profile", "health_context"),
}


def _synthetic_owner(db: Session) -> User:
    user_id = seed_analysis_demo(
        db, password="synthetic-live-evaluation-password", today=TODAY,
    )
    owner = db.get(User, user_id)
    assert owner is not None
    return owner


def _execute_live_case(
    db: Session,
    owner: User,
    config: LiveEvaluationConfig,
    credential: SecretStr,
    case: dict[str, object],
) -> dict[str, object]:
    ExpertPreferencesService(db, owner=owner).put(ExpertPreferencesPut(
        data_domains=_CASE_DOMAINS[str(case["case_id"])], include_meal_names=False,
    ))
    connection, _created = ProviderConnectionService(db, owner=owner).put(
        uuid4(),
        ProviderConnectionPut(
            label="Synthetic live quality evaluation",
            provider_kind=config.provider,
            model_id=config.model,
            enabled=True,
            api_key=credential,
        ),
    )
    run_id = _queue_for_connection(
        db, owner, connection, mode="analysis", message=str(case["prompt"]),
    )
    runs.execute_run(owner.id, run_id)
    view = ExpertRunService(db, owner=owner).get_run(run_id)
    answer: object = view.answer.model_dump(mode="json") if view.answer is not None else None
    return {
        "case_id": case["case_id"],
        "technical_status": "succeeded" if view.state == "succeeded" else "failed",
        "expected_facts": case["expected_facts"],
        "human_review_rubric": case["human_review_rubric"],
        "quality_status": "human_review_required",
        "validated_answer": answer,
    }


def _execute_all_cases(
    db: Session,
    bootstrap_user: User,
    config: LiveEvaluationConfig,
    credential: SecretStr,
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    demo_owner = _synthetic_owner(db)
    monkeypatch.setattr(expert_context, "datetime", _FixedContextDateTime)
    results = [_execute_live_case(db, demo_owner, config, credential, _CASES[1])]
    _persist_missing_fiber_data(db, demo_owner)
    results.append(_execute_live_case(db, demo_owner, config, credential, _CASES[2]))
    # The weekend factory's version-1 policy belongs to the standalone test user;
    # the seeded demo owner already has its own source-priority history.
    _persist_weekend_scenario(db, bootstrap_user)
    results.append(_execute_live_case(db, bootstrap_user, config, credential, _CASES[0]))
    target_owner, _ = persist_target_change(db)
    results.append(_execute_live_case(db, target_owner, config, credential, _CASES[3]))
    profile_owner, _ = persist_profile_context(db)
    results.append(_execute_live_case(db, profile_owner, config, credential, _CASES[4]))
    by_id = {result["case_id"]: result for result in results}
    return [by_id[str(case["case_id"])] for case in _CASES]


@pytest.mark.live_provider
def test_optional_live_synthetic_quality_evaluation(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # This guard intentionally precedes configuration parsing, credential-file
    # access, database setup for cases, and all provider transport activity.
    try:
        config, credential, reserved_report = load_enabled_inputs(dict(os.environ))
    except LiveEvaluationConfigError as exc:
        pytest.fail(str(exc), pytrace=False)

    try:
        # Cases use disposable synthetic owners through the canonical readers
        # and durable run service.
        results = _execute_all_cases(db, user, config, credential, monkeypatch)
        report = build_report(config, credential, results)
        reserved_report.write(report)
    except Exception:
        try:
            reserved_report.write(build_failure_report(config, credential))
        except Exception:
            reserved_report.abandon()
        pytest.fail("Live evaluation failed before all cases completed; only sanitized status is available.", pytrace=False)

    if any(item["technical_status"] != "succeeded" for item in results):
        pytest.fail("One or more live Expert runs failed; inspect only the sanitized technical statuses in the report.", pytrace=False)


def test_live_report_always_requires_human_quality_review() -> None:
    semantically_wrong_but_structurally_valid = {
        "text": "The weekend results prove a weight plateau caused by intake.",
        "findings": [{"kind": "observation", "text": "A plateau is present."}],
    }
    config = LiveEvaluationConfig("openai_api", "synthetic-model", Path("key"), Path("report"))
    report = build_report(config, SecretStr("synthetic-secret"), [{
        "quality_status": "human_review_required",
        "validated_answer": semantically_wrong_but_structurally_valid,
    }])
    assert report["quality_status"] == "human_review_required"
    assert report["cases"][0]["quality_status"] == "human_review_required"
    assert "plateau" in report["cases"][0]["validated_answer"]["text"]


def test_live_harness_is_bounded_to_the_five_documented_synthetic_cases() -> None:
    assert [case["case_id"] for case in _CASES] == [
        "weekend_recorded_difference",
        "sparse_micronutrient_coverage",
        "whole_day_winner_missing_fiber",
        "historical_base_target_change",
        "authoritative_profile_context",
    ]
    assert all(case["expected_facts"] and case["human_review_rubric"] for case in _CASES)
    assert set(_CASE_DOMAINS) == {case["case_id"] for case in _CASES}


def test_enabled_harness_uses_scripted_outbound_and_durable_synthetic_pipeline(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    secret = "synthetic-live-evaluation-key"
    credential_path = tmp_path / "credential"
    credential_path.write_text(secret, encoding="utf-8")
    credential_path.chmod(0o600)
    report_path = tmp_path / "report.json"
    environment = {
        _OPT_IN: "1",
        "CALOGRAPH_EXPERT_LIVE_PROVIDER": "openai_api",
        "CALOGRAPH_EXPERT_LIVE_MODEL": "synthetic-openai-model",
        "CALOGRAPH_EXPERT_LIVE_CREDENTIAL_FILE": str(credential_path),
        "CALOGRAPH_EXPERT_LIVE_REPORT_FILE": str(report_path),
    }
    config, credential, reserved = load_enabled_inputs(environment)
    outbound_calls: list[tuple[str, str]] = []
    captured_contexts: list[dict[str, Any]] = []

    def scripted_outbound(_base_url: str, path: str, *, request_body: bytes, **_kwargs: object):
        payload = json.loads(request_body)
        chunks = [
            message["content"].partition("\n")[2]
            for message in payload["messages"]
            if isinstance(message.get("content"), str)
            and message["content"].startswith("CALOGRAPH_CONTEXT ")
        ]
        context = json.loads("".join(chunks))
        captured_contexts.append(context)
        evidence_ids: list[str] = []

        def collect(value: object) -> None:
            if isinstance(value, dict):
                if "columns" in value and "rows" in value:
                    for row in value["rows"]:
                        collect(dict(zip(value["columns"], row, strict=True)))
                    return
                evidence_id = value.get("evidence_id")
                if isinstance(evidence_id, str):
                    evidence_ids.append(evidence_id)
                for nested in value.values():
                    collect(nested)
            elif isinstance(value, list):
                for nested in value:
                    collect(nested)

        collect(context)
        assert evidence_ids
        outbound_calls.append((str(payload["model"]), path))
        answer = json.dumps({
            "text": "The weekend results prove a plateau caused by intake.",
            "findings": [{
                "kind": "observation",
                "text": "The evidence proves a plateau caused by intake.",
                "evidence_ids": [evidence_ids[0]],
            }],
            "limitations": [],
            "follow_up": [],
            "conversation_title": None,
        })
        return _native_response("openai_api", answer=answer)

    monkeypatch.setattr(generation, "fetch_provider_json", scripted_outbound)
    monkeypatch.setattr(openai_tools, "fetch_provider_json", scripted_outbound)
    results = _execute_all_cases(db, user, config, credential, monkeypatch)
    report = build_report(config, credential, results)
    reserved.write(report)

    assert len(outbound_calls) == 5
    assert all(model == config.model and path == "/chat/completions" for model, path in outbound_calls)
    assert all(item["technical_status"] == "succeeded" for item in results)
    assert all(item["quality_status"] == "human_review_required" for item in results)
    winner = next(
        item for item in _records(captured_contexts[1]["daily_nutrition"])
        if item["date"] == "2026-12-06"
    )
    assert winner["provider_key"] == "analysis_demo"
    assert winner["values"]["fiber_g"] is None
    fiber_case = next(item for item in results if item["case_id"] == "whole_day_winner_missing_fiber")
    assert f"{winner['provider_key']} is the selected whole-day provider for the target day." in fiber_case["expected_facts"]
    target_context = captured_contexts[3]
    target_periods = _records(target_context["target_periods"])
    assert [
        (item["valid_from"], item["valid_to"], item["calories_kcal"], item["protein_g"], item["fiber_g"])
        for item in target_periods
    ] == [
        ("2026-12-05", "2026-12-06", "1800.125", "90.250", "0.000"),
        ("2026-12-06", None, "2200.500", "120.750", None),
    ]
    target_days = {
        item["date"]: item for item in _records(target_context["daily_nutrition"])
    }
    for day in ("2026-12-05", "2026-12-06"):
        assert Decimal(target_days[day]["values"]["dietary_energy_kcal"]) == Decimal("2000.250")
        assert Decimal(target_days[day]["values"]["protein_g"]) == Decimal("100.500")
    target_case = next(item for item in results if item["case_id"] == "historical_base_target_change")
    assert target_case["expected_facts"][:3] == [
        "Both days record 2000.250 kcal and 100.500 g protein.",
        "December 5 has a base target of 1800.125 kcal and 90.250 g protein.",
        "December 6 has a base target of 2200.500 kcal and 120.750 g protein.",
    ]
    profile_context = captured_contexts[4]
    assert profile_context["profile"]["diet_type"] == "vegetarian"
    assert profile_context["health_context"]["intolerances"] == "lactose"
    assert profile_context["health_context"]["notes"] == "Synthetic note about meal timing"
    profile_case = next(item for item in results if item["case_id"] == "authoritative_profile_context")
    assert profile_case["expected_facts"] == [
        "The account's recorded diet is vegetarian.",
        "The account's recorded intolerance is lactose.",
        "The account's health note is Synthetic note about meal timing.",
    ]
    saved_report = report_path.read_text(encoding="utf-8")
    assert secret not in saved_report
    assert "plateau caused by intake" in saved_report
    assert stat.S_IMODE(report_path.stat().st_mode) == 0o600


def test_report_redacts_credentials_from_all_operator_and_answer_fields() -> None:
    secret = "synthetic-live-test-secret"
    config = LiveEvaluationConfig("openai_api", secret, Path("key"), Path("report"))
    report = build_report(config, SecretStr(secret), [{
        "case_id": "weekend_recorded_difference",
        "validated_answer": {"text": f"Model echoed {secret}"},
    }])
    assert secret not in json.dumps(report)
    assert report["model"] == "[redacted]"
    assert report["cases"][0]["validated_answer"]["text"] == "Model echoed [redacted]"


def test_live_config_rejects_missing_or_unsupported_configuration_safely() -> None:
    with pytest.raises(LiveEvaluationConfigError, match="supported public API-key"):
        load_config({"CALOGRAPH_EXPERT_LIVE_PROVIDER": "local"})
    with pytest.raises(LiveEvaluationConfigError, match="explicit model"):
        load_config({"CALOGRAPH_EXPERT_LIVE_PROVIDER": "gemini"})


def test_live_eval_disabled_skips_before_config_or_file_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_access(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Disabled live evaluation attempted configuration or file access.")

    monkeypatch.setattr("tests.test_expert_live_evaluations.load_config", unexpected_access)
    monkeypatch.setattr("tests.test_expert_live_evaluations.read_credential", unexpected_access)
    monkeypatch.setattr("tests.test_expert_live_evaluations.reserve_report", unexpected_access)
    with pytest.raises(pytest.skip.Exception):
        load_enabled_inputs({})


def test_report_reservation_is_owner_only_and_refuses_overwrite_or_symlink(tmp_path: Path) -> None:
    report = tmp_path / "result.json"
    reservation = reserve_report(report)
    reservation.write({"quality_status": "human_review_required"})
    assert stat.S_IMODE(report.stat().st_mode) == 0o600
    with pytest.raises(LiveEvaluationConfigError, match="new, writable"):
        reserve_report(report)

    target = tmp_path / "target.json"
    target.write_text("safe", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(LiveEvaluationConfigError, match="new, writable"):
        reserve_report(link)
    assert target.read_text(encoding="utf-8") == "safe"


def test_credential_file_rejects_invalid_utf8_and_fifo_without_exposing_contents(tmp_path: Path) -> None:
    malformed = tmp_path / "malformed-key"
    malformed.write_bytes(b"synthetic-private-key-\xff")
    malformed.chmod(0o600)
    with pytest.raises(LiveEvaluationConfigError) as malformed_error:
        read_credential(malformed)
    assert str(malformed_error.value) == "The selected credential file is unavailable or unsafe."
    assert "synthetic-private-key" not in str(malformed_error.value)

    fifo = tmp_path / "credential-pipe"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(LiveEvaluationConfigError, match="unavailable or unsafe"):
        read_credential(fifo)
