import os
import unittest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
os.environ.setdefault("NOTIFICATION_SENDER_EMAIL", "sender@example.com")
os.environ.setdefault("NOTIFICATIONS_TABLE_NAME", "notifications")

import appointment_notification


class AppointmentNotificationTests(unittest.TestCase):
    def test_numeric_notification_record_ids_are_stable_and_type_specific(self):
        appointment_id = 123

        booked_id = appointment_notification.notification_record_id(
            appointment_id,
            "AppointmentBooked",
        )
        cancelled_id = appointment_notification.notification_record_id(
            appointment_id,
            "AppointmentCancelled",
        )

        self.assertIsInstance(booked_id, int)
        self.assertEqual(
            booked_id,
            appointment_notification.notification_record_id(
                appointment_id,
                "AppointmentBooked",
            ),
        )
        self.assertNotEqual(booked_id, cancelled_id)


if __name__ == "__main__":
    unittest.main()
