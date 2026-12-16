from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce


def dossier_time(prefix=""):
    return Coalesce(prefix + "submitted_at", prefix + "updated_at")


def verification_order(approved, registered_at, *approved_order):
    return (
        Case(When(approved, then=Value(1)), default=Value(0)),
        Case(When(~approved, then=registered_at)).asc(nulls_last=True),
        *approved_order,
        "pk",
    )


APPROVED_ACCOUNT = (
    Q(role="owner", owner_identity__status="approved")
    | Q(role="driver", driver_profile__status="approved", verified=True)
    | Q(role__in=("inspector", "operator"), verified=True)
)


def account_review_order(*approved_order):
    registered_at = Coalesce(
        Case(
            When(role="driver", then=dossier_time("driver_profile__")),
            When(role="owner", then=dossier_time("owner_identity__")),
        ),
        F("date_joined"),
    )
    return verification_order(APPROVED_ACCOUNT, registered_at, *approved_order)
