"""Synthetic account-local facts shared by the Expert evaluation harnesses."""

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.importers.apple_xml import AppleFoodCorrelation, AppleFoodNutrient
from app.models import NutritionTarget, User, UserProfile
from app.nutrition.enums import CoverageState
from app.nutrition.models import NutritionFieldObservation, NutritionSourceObservation
from app.services.apple_health_nutrition_ingestion import (
    create_apple_health_nutrition_run,
    persist_apple_food_correlation,
)
from app.source_priority.application import create_policy_with_rules
from app.source_priority.contracts import PriorityRuleSpec


def _persist_synthetic_nutrition_days(
    db: Session, owner: User, days: tuple[tuple[date, str, str], ...], *, label: str,
) -> None:
    """Persist complete synthetic Apple Health days through canonical ingestion."""
    create_policy_with_rules(
        db,
        user_id=owner.id,
        version=1,
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        rules=(
            PriorityRuleSpec("nutrition", None, "apple_health", 1),
            PriorityRuleSpec("weight", None, "apple_health", 1),
        ),
    )

    ingestion_run = create_apple_health_nutrition_run(db, user_id=owner.id)
    for day, energy, protein in days:
        instant = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
        event = persist_apple_food_correlation(
            db,
            user_id=owner.id,
            run=ingestion_run,
            correlation=AppleFoodCorrelation(
                source_name="Synthetic Apple Health",
                source_version="test",
                device=None,
                start_at=instant,
                end_at=instant,
                creation_at=instant,
                food_name="Synthetic complete daily record",
                external_uuid=f"{label}-{day.isoformat()}",
                metadata=(),
                nutrients=tuple(
                    AppleFoodNutrient(
                        raw_type=raw,
                        raw_value=value,
                        value=Decimal(value),
                        unit=unit,
                        start_at=instant,
                        end_at=instant,
                        source_name="Synthetic Apple Health",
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
            timezone=owner.timezone,
        )
        event.coverage_state = CoverageState.COMPLETE.value
        source = db.get(NutritionSourceObservation, event.source_observation_id)
        assert source is not None
        source.coverage_state = CoverageState.COMPLETE.value
        for field in db.query(NutritionFieldObservation).filter_by(
            user_id=owner.id,
            source_observation_id=source.id,
        ):
            field.coverage_state = CoverageState.COMPLETE.value

    ingestion_run.coverage_state = CoverageState.COMPLETE.value
    ingestion_run.status = "completed"
    db.flush()


TARGET_DAY_BEFORE = date(2026, 12, 5)
TARGET_CHANGE_DAY = date(2026, 12, 6)
TARGET_QUERY_START = date(2026, 12, 4)


def _quality_owner(db: Session, label: str, *, admin: bool = False) -> User:
    owner = User(
        username=f"synthetic-quality-{label}", password_hash="synthetic-only",
        timezone="UTC", is_admin=admin,
    )
    db.add(owner)
    db.flush()
    return owner


def persist_target_change(db: Session) -> tuple[User, User]:
    owner = _quality_owner(db, "target")
    other = _quality_owner(db, "target-other", admin=True)
    db.add_all((
        NutritionTarget(
            user_id=owner.id, valid_from=TARGET_DAY_BEFORE, valid_to=TARGET_CHANGE_DAY,
            calories_kcal=Decimal("1800.125"), protein_g=Decimal("90.250"),
            fiber_g=Decimal("0.000"), activity_mode="off",
        ),
        NutritionTarget(
            user_id=owner.id, valid_from=TARGET_CHANGE_DAY, valid_to=None,
            calories_kcal=Decimal("2200.500"), protein_g=Decimal("120.750"),
            fiber_g=None, activity_mode="off",
        ),
        NutritionTarget(
            user_id=other.id, valid_from=TARGET_QUERY_START, valid_to=None,
            calories_kcal=Decimal("9999.000"), protein_g=Decimal("999.000"),
            activity_mode="off",
        ),
    ))
    _persist_synthetic_nutrition_days(db, owner, (
        (TARGET_DAY_BEFORE, "2000.250", "100.500"),
        (TARGET_CHANGE_DAY, "2000.250", "100.500"),
    ), label="target-quality")
    db.commit()
    return owner, other


def persist_profile_context(db: Session) -> tuple[User, User]:
    owner = _quality_owner(db, "profile")
    other = _quality_owner(db, "profile-other", admin=True)
    db.add_all((
        UserProfile(
            user_id=owner.id, diet_type="vegetarian",
            health_notes="Synthetic note about meal timing", intolerances="lactose",
        ),
        UserProfile(
            user_id=other.id, diet_type="pescetarian",
            health_notes="Other account synthetic note", intolerances="other-account-only",
        ),
    ))
    db.commit()
    return owner, other


def quality_facts(db: Session, *owners: User) -> tuple:
    """Snapshot stored facts to detect unintended changes during a run."""
    ids = [owner.id for owner in owners]
    targets = tuple(db.execute(select(
        NutritionTarget.user_id, NutritionTarget.valid_from, NutritionTarget.valid_to,
        NutritionTarget.calories_kcal, NutritionTarget.maintenance_kcal, NutritionTarget.protein_g,
        NutritionTarget.carbs_g, NutritionTarget.fat_g, NutritionTarget.fiber_g,
        NutritionTarget.target_weight_min_kg, NutritionTarget.target_weight_max_kg,
        NutritionTarget.water_ml,
        NutritionTarget.activity_mode, NutritionTarget.activity_source_type,
    ).where(NutritionTarget.user_id.in_(ids)).order_by(
        NutritionTarget.user_id, NutritionTarget.valid_from,
    )).all())
    profiles = tuple(db.execute(select(
        UserProfile.user_id, UserProfile.display_name, UserProfile.gender,
        UserProfile.birth_date, UserProfile.height_cm,
        UserProfile.diet_type, UserProfile.health_notes, UserProfile.intolerances,
    ).where(UserProfile.user_id.in_(ids)).order_by(UserProfile.user_id)).all())
    return targets, profiles
