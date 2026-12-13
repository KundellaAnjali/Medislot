import logging
from zoneinfo import ZoneInfo

try:
    from .appointment_repository import get_connection
    from .patient_workflow_common import (
        get_parameter,
        india_now,
        publish_event,
        publish_metric,
    )
except ImportError:
    from appointment_repository import get_connection
    from patient_workflow_common import (
        get_parameter,
        india_now,
        publish_event,
        publish_metric,
    )


logger = logging.getLogger()
logger.setLevel(logging.INFO)
INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")


def india_iso(value):
    return value.replace(tzinfo=INDIA_TIMEZONE).isoformat(timespec="seconds")


def reminder_lambda_handler(event, context):
    reminder_windows = (
        get_parameter("REMINDER_24_HOURS_BEFORE"),
        get_parameter("REMINDER_2_HOURS_BEFORE"),
    )
    interval = get_parameter("REMINDER_SWEEP_INTERVAL_MINUTES")
    connection = get_connection()
    events = []
    now = india_now().replace(tzinfo=None)
    try:
        with connection.cursor() as cursor:
            for hours in reminder_windows:
                cursor.execute(
                    """
                    SELECT a.appointment_id, a.patient_id, a.doctor_id,
                           a.slot_id, a.slot_start_time
                    FROM appointments a
                    WHERE a.status = 'BOOKED'
                      AND a.slot_start_time > %s
                      AND a.slot_start_time <= DATE_ADD(
                          %s, INTERVAL %s HOUR
                      )
                      AND a.slot_start_time > DATE_SUB(
                          DATE_ADD(%s, INTERVAL %s HOUR),
                          INTERVAL %s MINUTE
                      )
                    """,
                    (now, now, hours, now, hours, interval),
                )
                events.extend(
                    {
                        "appointment_id": int(row["appointment_id"]),
                        "patient_id": int(row["patient_id"]),
                        "doctor_id": int(row["doctor_id"]),
                        "slot_id": int(row["slot_id"]),
                        "slot_start_time": india_iso(row["slot_start_time"]),
                        "reminder_hours": hours,
                    }
                    for row in cursor.fetchall()
                )
    finally:
        connection.close()

    dispatched = 0
    for reminder in events:
        reminder["notification_id"] = (
            f"appointment-reminder-{reminder['appointment_id']}-"
            f"{reminder['reminder_hours']}h"
        )
        publish_event("AppointmentReminder", reminder)
        dispatched += 1
    return {"success": True, "reminders_published": dispatched}
