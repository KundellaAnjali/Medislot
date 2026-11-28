import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("ENVIRONMENT_NAME", "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("SLOTS_TABLE_NAME", "slots")

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "shared-slot-query" / "python"),
)

import doctor_availability


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 28, 12, tzinfo=tz)


class DoctorAvailabilityOrderTests(unittest.TestCase):
    def test_slots_are_sorted_and_returned_as_ist_timestamps(self):
        source_slots = [
            {
                "slot_id": 1,
                "doctor_id": 8,
                "consultation_type_id": 2,
                "slot_start_time": "2026-12-01T10:00:00Z",
                "slot_end_time": "2026-12-01T10:30:00Z",
                "capacity": 1,
                "booked_count": 0,
                "status": 1,
            },
            {
                "slot_id": 2,
                "doctor_id": 8,
                "consultation_type_id": 2,
                "slot_start_time": "2026-12-01T09:30:00+05:30",
                "slot_end_time": "2026-12-01T10:00:00+05:30",
                "capacity": 1,
                "booked_count": 0,
                "status": 1,
            },
        ]

        with (
            patch.object(
                doctor_availability,
                "query_slots_in_range",
                return_value=source_slots,
            ),
            patch.object(doctor_availability, "datetime", FrozenDateTime),
        ):
            result = doctor_availability.get_slots(
                8,
                doctor_availability.date(2026, 12, 1),
                doctor_availability.date(2026, 12, 1),
            )

        self.assertEqual(
            [slot["slot_id"] for slot in result],
            [2, 1],
        )
        self.assertEqual(
            result[1]["start_time"],
            "2026-12-01T10:00:00+05:30",
        )


if __name__ == "__main__":
    unittest.main()
