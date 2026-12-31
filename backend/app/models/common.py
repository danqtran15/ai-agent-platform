from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import Enum


def generate_id() -> str:
    return str(uuid4())


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def enum_type(enum_class):
    return Enum(
        enum_class,
        values_callable=lambda members: [
            member.value for member in members
        ],
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
    )
