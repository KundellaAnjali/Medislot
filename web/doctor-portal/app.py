import json
import logging
import os
import uuid
from time import perf_counter
from datetime import date, datetime, timedelta
from functools import wraps
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from flask import Flask, flash, g, jsonify, redirect, render_template, request, session, url_for
from flask_session import Session

CONSULTATION_TYPES = (
    "Quick Consult",
    "Standard Consult",
    "Detailed Consult",
    "Health Camp Session",
)


app = Flask(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
app.config.update(
    SECRET_KEY=os.environ["FLASK_SECRET_KEY"],
    SESSION_TYPE="filesystem",
    SESSION_FILE_DIR=os.environ.get(
        "SESSION_FILE_DIR",
        os.path.join(app.instance_path, "sessions"),
    ),
    SESSION_PERMANENT=False,
    SESSION_USE_SIGNER=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
Session(app)

API_BASE_URL = os.environ["MEDISLOT_API_BASE_URL"].rstrip("/") + "/"
INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")


def format_display_date(value):
    if isinstance(value, datetime):
        parsed_date = value.date()
    elif isinstance(value, date):
        parsed_date = value
    else:
        parsed_date = date.fromisoformat(str(value)[:10])
    return parsed_date.strftime("%d %b %Y")


def format_display_datetime(value):
    parsed_datetime = datetime.fromisoformat(str(value).replace("Z", "+05:30"))
    return parsed_datetime.replace(tzinfo=INDIA_TIMEZONE).strftime(
        "%d %b %Y, %H:%M"
    )


def format_display_india_date(value):
    parsed_datetime = datetime.fromisoformat(str(value).replace("Z", "+05:30"))
    return parsed_datetime.replace(tzinfo=INDIA_TIMEZONE).strftime("%Y-%m-%d")


def parse_india_datetime(value):
    parsed_datetime = datetime.fromisoformat(value)
    if parsed_datetime.tzinfo is None:
        parsed_datetime = parsed_datetime.replace(tzinfo=INDIA_TIMEZONE)
    else:
        parsed_datetime = parsed_datetime.replace(tzinfo=INDIA_TIMEZONE)
    return parsed_datetime.isoformat(timespec="seconds")


def parse_slot_start_time(value):
    if not isinstance(value, str):
        raise ValueError("Slot start time must be an IST timestamp.")
    try:
        slot_start = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Slot start time must be a valid IST timestamp.") from error
    return slot_start.replace(tzinfo=INDIA_TIMEZONE)


app.jinja_env.filters["display_date"] = format_display_date
app.jinja_env.filters["display_datetime"] = format_display_datetime
app.jinja_env.filters["display_india_date"] = format_display_india_date


@app.before_request
def start_request_timer():
    g.request_started_at = perf_counter()


@app.after_request
def log_request(response):
    duration_ms = (perf_counter() - g.request_started_at) * 1000
    app.logger.info(
        "Portal request completed: method=%s path=%s status=%s duration_ms=%.2f",
        request.method,
        request.path,
        response.status_code,
        duration_ms,
    )
    return response


class ApiError(Exception):
    def __init__(self, message, status_code=502):
        super().__init__(message)
        self.status_code = status_code


def role_required(role, profile_path, missing_profile_message):
    def decorate(handler):
        @wraps(handler)
        def wrapped(*args, **kwargs):
            access_token = session.get("access_token")
            refresh_token = session.get("refresh_token")
            if (
                not access_token
                or not refresh_token
                or session.get("role") != role
            ):
                app.logger.info(
                    "Redirecting to sign-in: expected_role=%s session_role=%s "
                    "access_token_present=%s refresh_token_present=%s",
                    role,
                    session.get("role"),
                    bool(access_token),
                    bool(refresh_token),
                )
                return redirect(url_for("auth", mode="login", role=role))

            try:
                g.authorized_profile_response = api_request(
                    "GET",
                    profile_path,
                )
            except ApiError as error:
                if error.status_code == 401:
                    session.clear()
                    flash(
                        "Your session is invalid or has expired. Please sign in again.",
                        "error",
                    )
                    return redirect(url_for("auth", mode="login", role=role))
                if error.status_code == 403:
                    app.logger.warning(
                        "Portal session was denied after refresh: role=%s",
                        role,
                    )
                    return "You are not authorized to access this page.", 403
                if (
                    error.status_code == 404
                    and str(error) == missing_profile_message
                ):
                    g.authorized_profile_response = None
                else:
                    if error.status_code == 404:
                        session.clear()
                        flash(
                            "Your session could not be verified. Please sign in again.",
                            "error",
                        )
                        return redirect(
                            url_for("auth", mode="login", role=role)
                        )
                    app.logger.error(
                        "Could not verify session: role=%s status=%s",
                        role,
                        error.status_code,
                    )
                    return (
                        "Unable to verify your session. Please try again.",
                        503,
                    )

            return handler(*args, **kwargs)

        return wrapped

    return decorate


doctor_required = role_required(
    "DOCTOR",
    "/doctors/me",
    "Doctor profile not found",
)
patient_required = role_required(
    "PATIENT",
    "/patients/me",
    "Patient profile not found.",
)

def refresh_access_token():

    refresh_token = session.get("refresh_token")

    if not refresh_token:
        app.logger.warning("Access token refresh requested without a refresh token")
        raise ApiError("Your session has expired. Please sign in again.", 401)

    try:
        result = requests.post(
            urljoin(API_BASE_URL, "auth/refresh"),
            json={
                "refresh_token": refresh_token
            },
            timeout=15,
        )
    except requests.RequestException as error:
        app.logger.exception(
            "MediSlot API request failed: "
            "method=POST path=auth/refresh outcome=FAILED "
            "failure_type=%s failure_reason=%s",
            type(error).__name__,
            str(error),
        )
        raise ApiError("Session refresh is temporarily unavailable. Please try again.", 503)

    if result.status_code in {401, 403}:
        app.logger.warning(
            "MediSlot API request completed: "
            "method=POST path=auth/refresh outcome=FAILED "
            "status=%s failure_reason=Refresh token was rejected",
            result.status_code,
        )
        session.clear()
        raise ApiError("Your session has expired. Please sign in again.", 401)
    if not result.ok:
        app.logger.error(
            "MediSlot API request completed: "
            "method=POST path=auth/refresh outcome=FAILED "
            "status=%s failure_reason=Refresh endpoint returned an unsuccessful response "
            "response=%s",
            result.status_code,
            result.text[:300],
        )
        raise ApiError("Session refresh is temporarily unavailable. Please try again.", 503)

    try:
        payload = result.json()
    except ValueError as error:
        app.logger.error(
            "MediSlot API request completed: "
            "method=POST path=auth/refresh outcome=FAILED "
            "status=%s failure_reason=Refresh endpoint returned invalid JSON "
            "content_type=%s",
            result.status_code,
            result.headers.get("content-type", "unknown"),
        )
        raise ApiError("Session refresh returned an invalid response.", 503) from error

    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token.strip():
        app.logger.error(
            "MediSlot API request completed: "
            "method=POST path=auth/refresh outcome=FAILED "
            "status=%s failure_reason=Refresh endpoint did not return an access token "
            "response_keys=%s",
            result.status_code,
            sorted(payload.keys()) if isinstance(payload, dict) else [],
        )
        raise ApiError("Session refresh returned an invalid response.", 503)

    session["access_token"] = access_token
    session.modified = True
    app.logger.info(
        "MediSlot API request completed: "
        "method=POST path=auth/refresh outcome=SUCCESS "
        "status=%s response_keys=%s elapsed_ms=%.2f",
        result.status_code,
        sorted(payload.keys()) if isinstance(payload, dict) else [],
        result.elapsed.total_seconds() * 1000,
    )
    return True

def api_request(
    method,
    path,
    *,
    json_body=None,
    params=None,
    request_headers=None,
    authenticated=True
):
    headers = dict(request_headers or {})
    safe_params = {
        key: "[REDACTED]" if key in {"search", "name", "email"} else value
        for key, value in (params or {}).items()
    }

    if authenticated:
        headers["Authorization"] = (
            f"Bearer {session['access_token']}"
        )

    try:
        result = requests.request(
            method,
            urljoin(
                API_BASE_URL,
                path.lstrip("/")
            ),
            headers=headers,
            json=json_body,
            params=params,
            timeout=15,
        )
    except requests.RequestException as error:
        app.logger.exception(
            "MediSlot API request failed: "
            "method=%s path=%s outcome=FAILED "
            "failure_type=%s failure_reason=%s "
            "query_params=%s",
            method,
            path,
            type(error).__name__,
            str(error),
            safe_params,
        )
        raise ApiError(
            f"MediSlot API connection failed ({type(error).__name__}: {error})"
        ) from error

    #
    # Access token expired
    #
    if authenticated and result.status_code in {401, 403}:

        app.logger.info(
            "Received authentication failure: status=%s. Attempting token refresh.",
            result.status_code,
        )

        if session.get("refresh_token"):
            refresh_access_token()

            headers["Authorization"] = (
                f"Bearer {session['access_token']}"
            )

            try:
                result = requests.request(
                    method,
                    urljoin(
                        API_BASE_URL,
                        path.lstrip("/")
                    ),
                    headers=headers,
                    json=json_body,
                    params=params,
                    timeout=15,
                )
            except requests.RequestException as error:
                app.logger.exception(
                    "MediSlot API retry failed: "
                    "method=%s path=%s outcome=FAILED "
                    "failure_type=%s failure_reason=%s",
                    method,
                    path,
                    type(error).__name__,
                    str(error),
                )
                raise ApiError(
                    f"MediSlot API connection failed "
                    f"({type(error).__name__}: {error})"
                ) from error

    try:
        payload = result.json()
    except ValueError:
        payload = {}

    if not result.ok:
        message = None
        if isinstance(payload, dict):
            message = (
                payload.get("message")
                or payload.get("Message")
                or payload.get("error")
                or payload.get("errorMessage")
            )
        if not message:
            content_type = result.headers.get("content-type", "unknown")
            response_text = result.text.strip()
            response_detail = ""
            if response_text and "html" not in content_type.lower():
                response_detail = f", response={response_text[:300]}"
            message = (
                f"API returned HTTP {result.status_code} without an error message "
                f"(content-type={content_type}{response_detail})"
            )
        app.logger.warning(
            "MediSlot API returned an error: "
            "method=%s path=%s outcome=FAILED "
            "status=%s failure_reason=%s "
            "response_content_type=%s response_keys=%s "
            "query_params=%s",
            method,
            path,
            result.status_code,
            message,
            result.headers.get("content-type", "unknown"),
            sorted(payload.keys()) if isinstance(payload, dict) else [],
            safe_params,
        )

        raise ApiError(
            message,
            result.status_code,
        )

    if isinstance(payload, list):
        response_details = f"response_type=list response_count={len(payload)}"
    elif isinstance(payload, dict):
        response_details = (
            f"response_type=object response_keys={sorted(payload.keys())}"
        )
        for key in (
            "appointment_id",
            "patient_id",
            "doctor_id",
            "slot_id",
            "status",
            "payment_status",
            "message",
        ):
            if key in payload:
                response_details += f" {key}={payload[key]}"
    else:
        response_details = f"response_type={type(payload).__name__}"

    app.logger.info(
        "MediSlot API request completed: "
        "method=%s path=%s outcome=SUCCESS "
        "status=%s content_type=%s %s "
        "elapsed_ms=%.2f query_params=%s",
        method,
        path,
        result.status_code,
        result.headers.get("content-type", "unknown"),
        response_details,
        result.elapsed.total_seconds() * 1000,
        safe_params,
    )

    return payload

def with_api_errors(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        try:
            return handler(*args, **kwargs)

        except ApiError as error:
            app.logger.warning(
                "Portal action failed: endpoint=%s status=%s",
                request.endpoint,
                error.status_code,
            )

            if error.status_code == 401:
                role = session.get("role")
                session.clear()
                flash(
                    "Your session expired. Please sign in again.",
                    "error"
                )
                return redirect(
                    url_for(
                        "auth",
                        mode="login",
                        role=role if role in {"DOCTOR", "PATIENT"} else None,
                    )
                )

            app.logger.error(
                "API FAILURE endpoint=%s status=%s error=%s",
                request.endpoint,
                error.status_code,
                str(error)
            )

            flash(str(error), "error")

            view_by_endpoint = {
                "update_profile": "profile-view-tab",
                "create_consultation_type": "consulting-view",
                "update_consultation_type": "consulting-view",
                "delete_consultation_type": "consulting-view",
                "save_availability": "availability-view",
                "add_blackout": "blackout-view",
                "delete_blackout": "blackout-view",
            }
            return redirect(
                request.referrer
                or url_for(
                    "doctor_dashboard",
                    view=view_by_endpoint.get(
                        request.endpoint, "dashboard-view"
                    ),
                )
            )

    return wrapped



@app.get("/")
def home():
    return redirect(url_for("auth", mode="login"))

@app.route("/auth", methods=["GET", "POST"])
def auth():
    mode = request.values.get("mode", "login")
    role = request.values.get("role", "DOCTOR").upper()
    if mode not in {"login", "register"}:
        mode = "login"
    if role not in {"DOCTOR", "PATIENT"}:
        role = "DOCTOR"
    if request.method == "GET":
        return render_template("auth.html", mode=mode, role=role)

    mode = request.form.get("mode", "login")
    role = request.form.get("role", "DOCTOR").upper()
    if mode not in {"login", "register"} or role not in {"DOCTOR", "PATIENT"}:
        flash("Choose a valid account type and action.", "error")
        return render_template("auth.html", mode="login", role="DOCTOR"), 400
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if not email or not password:
        flash("Enter your email and password.", "error")
        return render_template("auth.html", mode=mode, role=role), 400
    if mode == "register":
        payload = {
            "role": role,
            "first_name": request.form.get("first_name", "").strip(),
            "last_name": request.form.get("last_name", "").strip(),
            "email": email,
            "password": password,
        }
        if not payload["first_name"] or not payload["last_name"]:
            flash("Enter your first and last name.", "error")
            return render_template("auth.html", mode=mode, role=role), 400
        if password != request.form.get("confirm_password", ""):
            flash("Passwords do not match.", "error")
            return render_template("auth.html", mode=mode, role=role), 400
        try:
            api_request("POST", "/auth/register", json_body=payload, authenticated=False)
        except ApiError as error:
            flash(str(error), "error")
            return render_template("auth.html", mode=mode, role=role), error.status_code
        flash("Account created. Sign in to continue.", "success")
        return redirect(url_for("auth", mode="login", role=role))

    try:
        result = api_request(
            "POST",
            "/auth/login",
            json_body={"email": email, "password": password},
            authenticated=False,
        )
    except ApiError as error:
        flash(str(error), "error")
        return render_template("auth.html", mode=mode, role=role), error.status_code
    if result.get("role", "").upper() != role:
        flash("That account does not match the selected role.", "error")
        return render_template("auth.html", mode=mode, role=role), 403
    session.clear()
    session["access_token"] = result["access_token"]
    session["refresh_token"] = result["refresh_token"]
    session["role"] = role
    endpoint = "doctor_dashboard" if role == "DOCTOR" else "patient_dashboard"
    return redirect(url_for(endpoint))


@app.get("/doctor/login")
@app.get("/doctor/register")
def doctor_auth_alias():
    mode = "register" if request.path.endswith("/register") else "login"
    return redirect(url_for("auth", mode=mode, role="DOCTOR"))


@app.get("/patient/login")
@app.get("/patient/register")
def patient_auth_alias():
    mode = "register" if request.path.endswith("/register") else "login"
    return redirect(url_for("auth", mode=mode, role="PATIENT"))


@app.post("/doctor/logout")
@app.post("/logout")
def logout():
    if not session.get("refresh_token"):
        session.clear()
        return redirect(url_for("auth"))
    try:
        api_request(
            "POST",
            "/auth/logout",
            json_body={"refresh_token": session.get("refresh_token")},
            authenticated=False,
        )
    except ApiError as error:
        app.logger.warning("Logout request failed: status=%s", error.status_code)
    session.clear()
    return redirect(url_for("auth"))


@app.get("/dashboard/doctor")
@doctor_required
@with_api_errors
def doctor_dashboard():
    profile = g.authorized_profile_response
    consultations = api_request("GET", "/doctors/me/consultation-types").get(
        "consultation_types", []
    )
    availability = api_request("GET", "/doctors/me/availability").get("patterns", [])
    blackouts = api_request("GET", "/doctors/me/blackouts").get("blackouts", [])
    today = datetime.now(INDIA_TIMEZONE).date()
    blackouts = [
        blackout
        for blackout in blackouts
        if date.fromisoformat(str(blackout["end_date"])[:10]) >= today
    ]
    active_names = {
        item["consultation_name"]
        for item in consultations
        if item.get("is_active")
    }
    try:
        schedule_date = request.args.get("date") or datetime.now(
            INDIA_TIMEZONE
        ).date().isoformat()
        schedule = api_request(
            "GET", "/doctors/me/schedule", params={"date": schedule_date}
        )
    except ApiError as error:
        if error.status_code == 404:
            schedule = {"slots": [], "date": schedule_date}
        else:
            raise
    schedule_now = datetime.now(INDIA_TIMEZONE)
    for slot in schedule.get("slots", []):
        slot["can_cancel"] = parse_slot_start_time(slot["start_time"]) > schedule_now
    today_india = datetime.now(INDIA_TIMEZONE).date().isoformat()
    next_schedule_slots = schedule.get("slots", [])
    if schedule.get("date") == today_india:
        now_utc = datetime.now(INDIA_TIMEZONE)
        next_schedule_slots = [
            slot
            for slot in next_schedule_slots
            if parse_slot_start_time(slot["start_time"]) > now_utc
        ]
    schedule_filter = request.args.get("status", "all")
    if schedule_filter not in {"all", "booked", "blocked", "open"}:
        schedule_filter = "all"
    appointments_offset = max(
        request.args.get("appointments_offset", 0, type=int) or 0,
        0,
    )
    appointments_date = request.args.get("appointments_date", "")
    appointments_status = request.args.get("appointments_status", "all")
    if appointments_status not in {
        "all",
        "booked",
        "cancelled",
        "completed",
        "no_show",
    }:
        appointments_status = "all"
    appointments_search = request.args.get("appointments_search", "").strip()
    appointments_result = api_request(
        "GET",
        "/appointments",
        params={
            "limit": 50,
            "offset": appointments_offset,
            "appointment_date": appointments_date,
            "appointment_status": appointments_status,
            "search": appointments_search,
        },
    )
    if not isinstance(appointments_result, dict) or not isinstance(
        appointments_result.get("appointments"), list
    ):
        raise ApiError("Appointments API returned an invalid response.")
    return render_template(
        "dashboard.html",
        profile=profile,
        consultations=consultations,
        available_consultation_types=[
            item for item in CONSULTATION_TYPES if item not in active_names
        ],
        patterns=availability,
        blackouts=blackouts,
        schedule=schedule,
        next_schedule_slots=next_schedule_slots,
        schedule_display_date=format_display_date(schedule["date"]),
        schedule_filter=schedule_filter,
        appointments=appointments_result["appointments"],
        appointments_offset=appointments_offset,
        appointments_has_more=bool(appointments_result.get("has_more")),
        appointments_next_offset=appointments_result.get("next_offset"),
        appointments_date=appointments_date,
        appointments_status=appointments_status,
        appointments_search=appointments_search,
    )


@app.get("/doctor")
def old_doctor_dashboard():
    return redirect(url_for("doctor_dashboard"))


@app.get("/dashboard/patient")
@patient_required
def patient_dashboard():
    profile_response = g.authorized_profile_response
    profile = profile_response.get("profile") if profile_response else None
    try:
        email_notification_preferences = api_request(
            "GET",
            "/patients/me/email-notifications",
        )
    except ApiError as error:
        if error.status_code in {401, 403}:
            return patient_api_error(error)
        app.logger.exception("Could not load patient email notification preferences")
        flash("Email notification settings could not be loaded.", "error")
        email_notification_preferences = {
            "enabled": False,
            "status": "UNAVAILABLE",
            "email": profile.get("email") if profile else None,
        }
    appointments_offset = max(
        request.args.get("appointments_offset", 0, type=int) or 0,
        0,
    )
    appointments, appointments_error, has_more, next_offset = get_patient_appointments(
        appointments_offset
    )
    if appointments_error and appointments_error.status_code in {401, 403}:
        return patient_api_error(appointments_error)
    if appointments_error:
        flash(f"Appointments could not be loaded: {appointments_error}", "error")
    waitlists, offers, waitlists_error = get_patient_waitlist_data()
    if waitlists_error and waitlists_error.status_code in {401, 403}:
        return patient_api_error(waitlists_error)
    doctor_search_filters = {
        field: ""
        for field in ("name", "hospital", "specialization", "city")
    }
    try:
        doctor_search_results = api_request(
            "GET",
            "/doctors/search",
            params={**doctor_search_filters, "page": 1, "limit": 10},
        )
    except ApiError as error:
        if error.status_code in {401, 403}:
            return patient_api_error(error)
        flash(f"Could not load doctors: {error}", "error")
        doctor_search_results = {
            "doctors": [],
            "pagination": {"page": 1, "limit": 10, "total": 0, "total_pages": 0},
        }
    if not isinstance(doctor_search_results, dict) or not isinstance(
        doctor_search_results.get("doctors"), list
    ):
        raise ApiError("Doctor search API returned an invalid response.")
    return render_template(
        "patient_dashboard.html",
        profile=profile,
        email_notification_preferences=email_notification_preferences,
        appointments=appointments,
        appointments_error=appointments_error,
        appointments_offset=appointments_offset,
        appointments_has_more=has_more,
        appointments_next_offset=next_offset,
        patient_waitlists=waitlists,
        patient_waitlist_offers=offers,
        waitlists_error=waitlists_error,
        doctor_search=doctor_search_results,
        doctor_search_filters=doctor_search_filters,
        today_display_date=format_display_date(datetime.now(INDIA_TIMEZONE).date()),
    )


def get_patient_appointments(offset=0):
    try:
        result = api_request(
            "GET",
            "/appointments",
            params={"limit": 50, "offset": offset},
        )
    except ApiError as error:
        return [], error, False, None
    if not isinstance(result, dict) or not isinstance(
        result.get("appointments"), list
    ):
        return (
            [],
            ApiError("Appointments API returned an invalid response."),
            False,
            None,
        )
    return (
        result["appointments"],
        None,
        bool(result.get("has_more")),
        result.get("next_offset"),
    )


def get_patient_waitlist_data():
    try:
        waitlist_result = api_request("GET", "/waitlists")
        offer_result = api_request("GET", "/waitlist-offers")
    except ApiError as error:
        return [], [], error
    if (
        not isinstance(waitlist_result, dict)
        or not isinstance(waitlist_result.get("waitlists"), list)
        or not isinstance(offer_result, dict)
        or not isinstance(offer_result.get("offers"), list)
    ):
        return [], [], ApiError("Waitlist API returned an invalid response.")
    return waitlist_result["waitlists"], offer_result["offers"], None


def patient_api_error(error, view="patient-dashboard-view"):
    if error.status_code == 401:
        session.clear()
        flash("Invalid credentials or your session has expired. Please sign in again.", "error")
        return redirect(url_for("auth", mode="login", role="PATIENT"))
    if error.status_code == 403:
        flash("You are not allowed to access this patient profile.", "error")
        return render_template(
            "patient_dashboard.html",
            profile=None,
            appointments=[],
            appointments_error=error,
            appointments_offset=0,
            appointments_has_more=False,
            appointments_next_offset=None,
            today_display_date=format_display_date(datetime.now(INDIA_TIMEZONE).date()),
        ), 403
    else:
        flash(str(error), "error")
    return redirect(url_for("patient_dashboard", view=view))


def redirect_to_patient_availability(
    doctor_id,
    start_date="",
    end_date="",
    page=1,
    consultation_type="",
    availability_status="",
    reschedule_appointment_id=None,
):
    return redirect(
        url_for(
            "patient_doctor_availability",
            doctor_id=doctor_id,
            **({"start_date": start_date} if start_date else {}),
            **({"end_date": end_date} if end_date else {}),
            **({"page": page} if page and page > 1 else {}),
            **(
                {"consultation_type": consultation_type}
                if consultation_type
                else {}
            ),
            **(
                {"availability_status": availability_status}
                if availability_status
                else {}
            ),
            **(
                {"reschedule_appointment_id": reschedule_appointment_id}
                if reschedule_appointment_id
                else {}
            ),
        )
    )


@app.get("/patient/doctors")
@patient_required
def patient_doctor_search():
    filters = {
        field: request.args.get(field, "").strip()
        for field in ("name", "hospital", "specialization", "city")
    }
    try:
        page = request.args.get("page", "1")
        limit = request.args.get("limit", "10")
        results = api_request(
            "GET",
            "/doctors/search",
            params={**filters, "page": page, "limit": limit},
        )
    except ApiError as error:
        if error.status_code in {401, 403}:
            return patient_api_error(error)
        flash(str(error), "error")
        results = {
            "doctors": [],
            "pagination": {"page": 1, "limit": 10, "total": 0, "total_pages": 0},
        }

    profile_response = g.authorized_profile_response
    profile = profile_response.get("profile") if profile_response else None

    appointments, appointments_error, has_more, next_offset = get_patient_appointments()
    if appointments_error and appointments_error.status_code in {401, 403}:
        return patient_api_error(appointments_error)
    if appointments_error:
        flash(f"Appointments could not be loaded: {appointments_error}", "error")
    waitlists, offers, waitlists_error = get_patient_waitlist_data()
    if waitlists_error and waitlists_error.status_code in {401, 403}:
        return patient_api_error(waitlists_error)
    return render_template(
        "patient_dashboard.html",
        profile=profile,
        appointments=appointments,
        appointments_error=appointments_error,
        appointments_offset=0,
        appointments_has_more=has_more,
        appointments_next_offset=next_offset,
        patient_waitlists=waitlists,
        patient_waitlist_offers=offers,
        waitlists_error=waitlists_error,
        doctor_search=results,
        doctor_search_filters=filters,
        today_display_date=format_display_date(datetime.now(INDIA_TIMEZONE).date()),
    )


@app.get("/patient/doctors/<int:doctor_id>/availability")
@patient_required
def patient_doctor_availability(doctor_id):
    profile_response = g.authorized_profile_response
    profile = profile_response.get("profile") if profile_response else None
    start_date = request.args.get("start_date") or datetime.now(
        INDIA_TIMEZONE
    ).date().isoformat()
    end_date = request.args.get("end_date")
    if not end_date:
        try:
            end_date = (
                datetime.fromisoformat(start_date).date() + timedelta(days=7)
            ).isoformat()
        except ValueError:
            end_date = start_date
    availability = None
    error_message = None
    status_code = 200
    page_size = 12
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    availability_total = 0
    availability_total_pages = 0
    consultation_type = request.args.get("consultation_type", "").strip()
    availability_status = request.args.get("availability_status", "").strip()
    if availability_status not in {"available", "unavailable"}:
        availability_status = ""
    waitlisted_slots = set()
    waitlist_status_available = True
    reschedule_appointment_id = request.args.get(
        "reschedule_appointment_id", type=int
    )
    if reschedule_appointment_id is not None and reschedule_appointment_id < 1:
        reschedule_appointment_id = None
    consultation_types = []

    try:
        public_profile_response = api_request(
            "GET",
            f"/doctors/{doctor_id}/profile",
            authenticated=False,
        )
        if not isinstance(public_profile_response, dict) or not isinstance(
            public_profile_response.get("profile"), dict
        ):
            raise ApiError("Doctor profile API returned an invalid response.")
        public_profile = public_profile_response["profile"]
        consultation_types = public_profile.get("consultation_details", [])
        if not isinstance(consultation_types, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("consultation_type"), str)
            for item in consultation_types
        ):
            raise ApiError("Doctor consultation types API returned an invalid response.")
    except ApiError as error:
        app.logger.warning(
            "Could not load consultation types for availability filter: "
            "doctor_id=%s status=%s",
            doctor_id,
            error.status_code,
        )

    try:
        payload = api_request(
            "GET",
            f"/doctors/{doctor_id}/availability",
            params={"start_date": start_date, "end_date": end_date},
        )
        if not isinstance(payload, dict) or not isinstance(
            payload.get("slots"), list
        ):
            raise ApiError("Availability API returned an invalid response.")
        now = datetime.now(INDIA_TIMEZONE)
        try:
            availability = [
                slot
                for slot in payload["slots"]
                if parse_slot_start_time(slot.get("start_time")) > now
                and not (
                    reschedule_appointment_id
                    and slot.get("patient_has_active_booking")
                )
            ]
        except (AttributeError, ValueError) as error:
            raise ApiError(
                "Availability API returned a slot with an invalid start time."
            ) from error
        if not consultation_types:
            consultation_types = [
                {"consultation_type": name}
                for name in sorted(
                    {
                        slot.get("consultation_type", "")
                        for slot in availability
                        if slot.get("consultation_type")
                    }
                )
            ]
        if consultation_type:
            availability = [
                slot
                for slot in availability
                if slot.get("consultation_type") == consultation_type
            ]
        availability_total = len(availability)
        availability_total_pages = (
            (availability_total + page_size - 1) // page_size
        )
        page = min(page, availability_total_pages) if availability_total_pages else 1
        start_index = (page - 1) * page_size
        availability = availability[start_index : start_index + page_size]
    except ApiError as error:
        if error.status_code in {401, 403}:
            return patient_api_error(error)
        error_message = str(error)
        status_code = error.status_code if error.status_code >= 400 else 502

    if (
        reschedule_appointment_id is None
        and any(
            slot.get("is_full")
            or int(slot.get("available_seats") or 0) <= 0
            for slot in availability or []
        )
    ):
        try:
            waitlist_result = api_request("GET", "/waitlists")
            if not isinstance(waitlist_result, dict) or not isinstance(
                waitlist_result.get("waitlists"), list
            ):
                raise ApiError("Waitlist API returned an invalid response.")
            for item in waitlist_result["waitlists"]:
                if not isinstance(item, dict):
                    raise ApiError("Waitlist API returned an invalid response.")
                if item.get("status") not in {"WAITING", "OFFERED"}:
                    continue
                try:
                    waitlisted_slots.add(
                        (int(item["doctor_id"]), int(item["slot_id"]))
                    )
                except (KeyError, TypeError, ValueError) as error:
                    raise ApiError(
                        "Waitlist API returned an invalid response."
                    ) from error
        except ApiError as error:
            if error.status_code in {401, 403}:
                return patient_api_error(error)
            app.logger.warning(
                "Could not load patient waitlists for availability: "
                "doctor_id=%s status=%s",
                doctor_id,
                error.status_code,
            )
            waitlist_status_available = False

    availability_by_date = []
    if availability:
        slots_by_date = {}
        for slot in availability:
            slot_date = slot["start_time"][:10]
            slots_by_date.setdefault(slot_date, []).append(slot)
        availability_by_date = [
            {"date": slot_date, "slots": slots_by_date[slot_date]}
            for slot_date in sorted(slots_by_date)
        ]

    stored_keys = session.setdefault("appointment_idempotency_keys", {})
    idempotency_keys = {}
    for slot in availability or []:
        key = f"{doctor_id}:{slot['start_time']}"
        if key not in stored_keys:
            stored_keys[key] = uuid.uuid4().hex
        idempotency_keys[slot["start_time"]] = stored_keys[key]
    session["appointment_idempotency_keys"] = stored_keys

    return render_template(
        "patient_availability.html",
        profile=profile,
        doctor_id=doctor_id,
        start_date=start_date,
        end_date=end_date,
        consultation_types=consultation_types,
        selected_consultation_type=consultation_type,
        selected_availability_status=availability_status,
        availability=availability,
        availability_by_date=availability_by_date,
        availability_page=page,
        availability_page_size=page_size,
        availability_total=availability_total,
        availability_total_pages=availability_total_pages,
        idempotency_keys=idempotency_keys,
        waitlisted_slots=waitlisted_slots,
        waitlist_status_available=waitlist_status_available,
        reschedule_appointment_id=reschedule_appointment_id,
        error_message=error_message,
    ), status_code


@app.post("/patient/appointments/book")
@patient_required
def book_appointment():
    doctor_id = request.form.get("doctor_id", type=int)
    slot_start_time = request.form.get("slot_start_time", "").strip()
    start_date = request.form.get("start_date", "").strip()
    end_date = request.form.get("end_date", "").strip()
    availability_page = max(request.form.get("page", 1, type=int) or 1, 1)
    consultation_type = request.form.get("consultation_type", "").strip()
    availability_status = request.form.get("availability_status", "").strip()
    payment_method = request.form.get("payment_method", "UPI").strip().upper()
    idempotency_key = request.form.get("idempotency_key", "").strip()
    if not doctor_id or doctor_id <= 0 or not slot_start_time:
        flash("Choose a valid appointment slot before booking.", "error")
        return redirect(
            url_for("patient_dashboard", view="doctor-search-view")
        )
    try:
        if parse_slot_start_time(slot_start_time) <= datetime.now(INDIA_TIMEZONE):
            flash(
                "This appointment slot has already started. Choose a future slot.",
                "error",
            )
            return redirect(
                url_for(
                    "patient_doctor_availability",
                    doctor_id=doctor_id,
                    **({"start_date": start_date} if start_date else {}),
                    **({"end_date": end_date} if end_date else {}),
                    **({"page": availability_page} if availability_page > 1 else {}),
                    **(
                        {"consultation_type": consultation_type}
                        if consultation_type
                        else {}
                    ),
                    **(
                        {"availability_status": availability_status}
                        if availability_status
                        else {}
                    ),
                )
            )
    except ValueError:
        flash("Choose a valid appointment slot.", "error")
        return redirect_to_patient_availability(
            doctor_id,
            start_date,
            end_date,
            availability_page,
            consultation_type,
            availability_status,
        )
    if not idempotency_key:
        flash("Booking request is missing its idempotency key. Please retry.", "error")
        return redirect(
            url_for(
                "patient_doctor_availability",
                doctor_id=doctor_id,
                **({"start_date": start_date} if start_date else {}),
                **({"end_date": end_date} if end_date else {}),
                **({"page": availability_page} if availability_page > 1 else {}),
                **(
                    {"consultation_type": consultation_type}
                    if consultation_type
                    else {}
                ),
                **(
                    {"availability_status": availability_status}
                    if availability_status
                    else {}
                ),
            )
        )


    try:
        result = api_request(
            "POST",
            "/appointments/book",
            json_body={
                "doctor_id": doctor_id,
                "slot_start_time": slot_start_time,
                "payment_method": payment_method,
            },
            request_headers={"Idempotency-Key": idempotency_key},
        )
    except ApiError as error:
        if error.status_code in {401, 403}:
            return patient_api_error(error, view="doctor-search-view")
        if error.status_code == 402:
            session_keys = session.get("appointment_idempotency_keys", {})
            session_keys.pop(f"{doctor_id}:{slot_start_time}", None)
            session["appointment_idempotency_keys"] = session_keys
            flash(
                "Payment failed. The slot is available again; you can retry booking.",
                "error",
            )
        else:
            flash(str(error), "error")
            return redirect_to_patient_availability(
                doctor_id,
                start_date,
                end_date,
                availability_page,
                consultation_type,
                availability_status,
            )
    else:
        if not isinstance(result, dict) or not result.get("appointment_id"):
            app.logger.error("Appointment booking API returned an invalid response.")
            flash(
                "Appointment booking response was invalid. "
                "Please check availability again.",
                "error",
            )
            return redirect_to_patient_availability(
                doctor_id,
                start_date,
                end_date,
                availability_page,
                consultation_type,
                availability_status,
            )
        appointment_id = result["appointment_id"]
        session_keys = session.get("appointment_idempotency_keys", {})
        session_keys.pop(f"{doctor_id}:{slot_start_time}", None)
        session["appointment_idempotency_keys"] = session_keys
        if result.get("payment_status") == "FAILED":
            flash(
                f"Payment failed for appointment {appointment_id}. The slot is available again.",
                "error",
            )
        else:
            flash(
                f"Appointment booked successfully. Reference: {appointment_id}.",
                "success",
            )

    return redirect(
        url_for(
            "patient_doctor_availability",
            doctor_id=doctor_id,
            **({"start_date": start_date} if start_date else {}),
            **({"end_date": end_date} if end_date else {}),
            **({"page": availability_page} if availability_page > 1 else {}),
            **(
                {"consultation_type": consultation_type}
                if consultation_type
                else {}
            ),
            **(
                {"availability_status": availability_status}
                if availability_status
                else {}
            ),
        )
    )


@app.post("/patient/appointments/<int:appointment_id>/reschedule")
@patient_required
def reschedule_patient_appointment(appointment_id):
    slot_start_time = request.form.get("slot_start_time", "").strip()
    doctor_id = request.form.get("doctor_id", type=int)
    start_date = request.form.get("start_date", "")
    end_date = request.form.get("end_date", "")
    page = max(request.form.get("page", 1, type=int) or 1, 1)
    consultation_type = request.form.get("consultation_type", "")
    availability_status = request.form.get("availability_status", "")
    if not slot_start_time:
        flash("Choose a valid target appointment slot.", "error")
        return redirect_to_patient_availability(
            doctor_id,
            start_date,
            end_date,
            page,
            consultation_type,
            availability_status,
            appointment_id,
        )
    try:
        target_time = parse_slot_start_time(slot_start_time)
        if target_time <= datetime.now(INDIA_TIMEZONE):
            raise ValueError("The target appointment must be in the future.")
        result = api_request(
            "PATCH",
            f"/appointments/{appointment_id}",
            json_body={"slot_start_time": target_time.isoformat()},
        )
    except ApiError as error:
        if error.status_code in {401, 403}:
            return patient_api_error(error, view="patient-appointments-view")
        flash(str(error), "popup" if error.status_code == 409 else "error")
        return redirect_to_patient_availability(
            doctor_id,
            start_date,
            end_date,
            page,
            consultation_type,
            availability_status,
            appointment_id,
        )
    except ValueError:
        flash("Blackout times must be valid India local date and time values.", "error")
        return redirect_to_patient_availability(
            doctor_id,
            start_date,
            end_date,
            page,
            consultation_type,
            availability_status,
            appointment_id,
        )
    if not isinstance(result, dict) or result.get("status") != "PROCESSING":
        raise ApiError("Reschedule API returned an invalid response.")
    flash(
        "Your reschedule request is processing. Refresh your appointments in a moment.",
        "success",
    )
    return redirect_to_patient_availability(
        doctor_id,
        start_date,
        end_date,
        page,
        consultation_type,
        availability_status,
        appointment_id,
    )


@app.post("/patient/waitlists/join")
@patient_required
def join_patient_waitlist():
    try:
        request_payload = {
            "doctor_id": int(request.form.get("doctor_id", "")),
            "slot_id": int(request.form.get("slot_id", "")),
            "slot_start_time": request.form.get("slot_start_time", "").strip(),
            "consultation_type_id": int(
                request.form.get("consultation_type_id", "")
            ),
        }
        if not request_payload["slot_start_time"]:
            raise ValueError
    except (TypeError, ValueError):
        flash("Choose a valid appointment slot for the waitlist.", "error")
        doctor_id = request.form.get("doctor_id", type=int)
        if doctor_id:
            return redirect_to_patient_availability(
                doctor_id,
                request.form.get("start_date", ""),
                request.form.get("end_date", ""),
                max(request.form.get("page", 1, type=int) or 1, 1),
                request.form.get("consultation_type", ""),
                request.form.get("availability_status", ""),
            )
        return redirect(url_for("patient_dashboard", view="doctor-search-view"))
    try:
        result = api_request("POST", "/waitlists", json_body=request_payload)
    except ApiError as error:
        if error.status_code in {401, 403}:
            return patient_api_error(error, view="doctor-search-view")
        flash(str(error), "error")
        return redirect_to_patient_availability(
            request_payload["doctor_id"],
            request.form.get("start_date", ""),
            request.form.get("end_date", ""),
            max(request.form.get("page", 1, type=int) or 1, 1),
            request.form.get("consultation_type", ""),
            request.form.get("availability_status", ""),
        )
    if not isinstance(result, dict) or not result.get("waitlist_id"):
        raise ApiError("Waitlist API returned an invalid response.")
    flash("You have joined the waitlist for this appointment slot.", "success")
    return redirect_to_patient_availability(
        request_payload["doctor_id"],
        request.form.get("start_date", ""),
        request.form.get("end_date", ""),
        max(request.form.get("page", 1, type=int) or 1, 1),
        request.form.get("consultation_type", ""),
        request.form.get("availability_status", ""),
    )


@app.post("/patient/waitlists/<waitlist_id>/leave")
@patient_required
def leave_patient_waitlist(waitlist_id):
    try:
        api_request("DELETE", f"/waitlists/{waitlist_id}")
    except ApiError as error:
        return patient_api_error(error, view="patient-waitlists-view")
    flash("You have left the waitlist.", "success")
    return redirect(url_for("patient_dashboard", view="patient-waitlists-view"))


@app.post("/patient/waitlist-offers/<int:offer_id>/accept")
@patient_required
def accept_patient_waitlist_offer(offer_id):
    try:
        result = api_request(
            "POST",
            f"/waitlist-offers/{offer_id}/accept",
            json_body={},
        )
    except ApiError as error:
        return patient_api_error(error, view="patient-waitlists-view")
    if not isinstance(result, dict) or result.get("status") != "ACCEPTED":
        raise ApiError("Waitlist offer API returned an invalid response.")
    flash(
        f"Waitlist offer accepted. Appointment reference: {result['appointment_id']}.",
        "success",
    )
    return redirect(url_for("patient_dashboard", view="patient-waitlists-view"))


@app.post("/patient/waitlist-offers/<int:offer_id>/decline")
@patient_required
def decline_patient_waitlist_offer(offer_id):
    try:
        result = api_request(
            "POST",
            f"/waitlist-offers/{offer_id}/decline",
            json_body={},
        )
    except ApiError as error:
        return patient_api_error(error, view="patient-waitlists-view")
    if not isinstance(result, dict) or result.get("status") != "DECLINED":
        raise ApiError("Waitlist offer API returned an invalid response.")
    flash(
        "Offer declined. You have been removed from this waitlist; "
        "the seat will be offered to the next patient if one is waiting.",
        "success",
    )
    return redirect(url_for("patient_dashboard", view="patient-waitlists-view"))


@app.post("/patient/appointments/<int:appointment_id>/cancel")
@patient_required
def cancel_patient_appointment(appointment_id):
    try:
        api_request("POST", f"/appointments/{appointment_id}/cancel")
    except ApiError as error:
        return patient_api_error(error, view="patient-appointments-view")
    flash(f"Appointment {appointment_id} cancelled.", "success")
    return redirect(
        url_for("patient_dashboard", view="patient-appointments-view")
        + "#my-appointments"
    )


@app.post("/doctor/appointments/<int:appointment_id>/cancel")
@doctor_required
@with_api_errors
def cancel_doctor_appointment(appointment_id):
    api_request(
        "POST",
        f"/appointments/{appointment_id}/cancel",
    )
    flash(
        "The slot and all appointments booked for it have been cancelled.",
        "success",
    )
    if "appointments_status" in request.form:
        status_filter = request.form.get("appointments_status", "all")
        if status_filter not in {
            "all",
            "booked",
            "cancelled",
            "completed",
            "no_show",
        }:
            status_filter = "all"
        try:
            appointments_offset = max(
                int(request.form.get("appointments_offset", "0")),
                0,
            )
        except ValueError:
            appointments_offset = 0
        return redirect(
            url_for(
                "doctor_dashboard",
                view="appointments-view",
                appointments_offset=appointments_offset,
                appointments_date=request.form.get("appointments_date", "") or None,
                appointments_status=status_filter,
                appointments_search=request.form.get("appointments_search", "") or None,
            )
        )
    return redirect_to_doctor_schedule()

@app.post("/doctor/appointments/<int:appointment_id>/no-show")
@doctor_required
@with_api_errors
def mark_doctor_appointment_no_show(appointment_id):
    result = api_request(
        "POST",
        f"/appointments/{appointment_id}/no-show",
    )
    if (
        not isinstance(result, dict)
        or result.get("success") is not True
        or result.get("status") != "NO_SHOW"
    ):
        raise ApiError("No-show API returned an invalid response.")

    flash(f"Appointment {appointment_id} marked as no-show.", "success")
    status_filter = request.form.get("appointments_status", "all")
    if status_filter not in {
        "all",
        "booked",
        "cancelled",
        "completed",
        "no_show",
    }:
        status_filter = "all"
    try:
        appointments_offset = max(
            int(request.form.get("appointments_offset", "0")),
            0,
        )
    except ValueError:
        appointments_offset = 0
    return redirect(
        url_for(
            "doctor_dashboard",
            view="appointments-view",
            appointments_offset=appointments_offset,
            appointments_date=request.form.get("appointments_date", "") or None,
            appointments_status=status_filter,
            appointments_search=request.form.get("appointments_search", "") or None,
        )
    )


@app.post("/doctor/appointments/<int:appointment_id>/complete")
@doctor_required
@with_api_errors
def mark_doctor_appointment_completed(appointment_id):
    result = api_request(
        "POST",
        f"/appointments/{appointment_id}/complete",
    )
    if (
        not isinstance(result, dict)
        or result.get("success") is not True
        or result.get("status") != "COMPLETED"
    ):
        raise ApiError("Appointment completion API returned an invalid response.")

    flash(f"Appointment {appointment_id} marked as completed.", "success")
    status_filter = request.form.get("appointments_status", "all")
    if status_filter not in {
        "all",
        "booked",
        "cancelled",
        "completed",
        "no_show",
    }:
        status_filter = "all"
    try:
        appointments_offset = max(
            int(request.form.get("appointments_offset", "0")),
            0,
        )
    except ValueError:
        appointments_offset = 0
    return redirect(
        url_for(
            "doctor_dashboard",
            view="appointments-view",
            appointments_offset=appointments_offset,
            appointments_date=request.form.get("appointments_date", "") or None,
            appointments_status=status_filter,
            appointments_search=request.form.get("appointments_search", "") or None,
        )
    )


def redirect_to_doctor_schedule():
    schedule_date = request.form.get("schedule_date", "").strip()
    status_filter = request.form.get("status_filter", "all")
    if status_filter not in {"all", "booked", "blocked", "open"}:
        status_filter = "all"
    return redirect(
        url_for(
            "doctor_dashboard",
            date=schedule_date,
            status=status_filter,
            view="schedule-view",
        )
        + "#schedule-view"
    )


@app.post("/doctor/appointments/bulk-cancel")
@doctor_required
@with_api_errors
def bulk_cancel_doctor_appointments():
    raw_ids = request.form.getlist("appointment_id")
    try:
        appointment_ids = list(dict.fromkeys(int(value) for value in raw_ids))
    except (TypeError, ValueError):
        flash("The selected appointments could not be identified.", "error")
        return redirect_to_doctor_schedule()
    if not appointment_ids or len(appointment_ids) > 50 or any(
        appointment_id <= 0 for appointment_id in appointment_ids
    ):
        flash("Select between 1 and 50 valid booked slots.", "error")
        return redirect_to_doctor_schedule()

    cancelled = 0
    failures = []
    for appointment_id in appointment_ids:
        try:
            api_request("POST", f"/appointments/{appointment_id}/cancel")
        except ApiError as error:
            failures.append(appointment_id)
            app.logger.warning(
                "Bulk slot cancellation failed: appointment_id=%s status=%s",
                appointment_id,
                error.status_code,
            )
        else:
            cancelled += 1

    if failures:
        flash(
            f"{cancelled} slot(s) cancelled; {len(failures)} could not be cancelled.",
            "error" if not cancelled else "warning",
        )
    else:
        flash(f"{cancelled} slot(s) and their bookings cancelled.", "success")
    return redirect_to_doctor_schedule()


@app.get("/doctors/<int:doctor_id>")
def public_doctor_profile(doctor_id):
    try:
        payload = api_request(
            "GET",
            f"/doctors/{doctor_id}/profile",
            authenticated=False,
        )
    except ApiError as error:
        if error.status_code == 404:
            return render_template(
                "public_doctor_profile.html",
                profile=None,
                error_message="Doctor profile not found.",
            ), 404
        app.logger.error(
            "Could not load public doctor profile: doctor_id=%s status=%s",
            doctor_id,
            error.status_code,
        )
        return render_template(
            "public_doctor_profile.html",
            profile=None,
            error_message="Unable to load this doctor profile right now.",
        ), 502

    profile = payload.get("profile") if isinstance(payload, dict) else None
    if not isinstance(profile, dict):
        app.logger.error(
            "Public doctor profile API returned an invalid response: doctor_id=%s",
            doctor_id,
        )
        return render_template(
            "public_doctor_profile.html",
            profile=None,
            error_message="Unable to load this doctor profile right now.",
        ), 502
    return render_template("public_doctor_profile.html", profile=profile)


@app.get("/patient/doctors/<int:doctor_id>/profile-details")
@patient_required
def patient_doctor_profile_details(doctor_id):
    try:
        payload = api_request(
            "GET",
            f"/doctors/{doctor_id}/profile",
            authenticated=False,
        )
    except ApiError as error:
        app.logger.warning(
            "Could not load doctor profile details: doctor_id=%s status=%s",
            doctor_id,
            error.status_code,
        )
        status_code = error.status_code if error.status_code < 500 else 502
        return jsonify({"message": str(error)}), status_code

    profile = payload.get("profile") if isinstance(payload, dict) else None
    if not isinstance(profile, dict):
        app.logger.error(
            "Doctor profile API returned an invalid response: doctor_id=%s",
            doctor_id,
        )
        return jsonify({"message": "Doctor profile returned an invalid response."}), 502
    return jsonify({"profile": profile})


def patient_profile_payload():
    return {
        field: request.form.get(field, "").strip()
        for field in (
            "first_name",
            "last_name",
            "phone_number",
            "date_of_birth",
            "gender",
            "emergency_contact",
            "emergency_contact_name",
        )
    }


@app.post("/patient/profile")
@patient_required
def update_patient_profile():
    try:
        api_request(
            "PUT",
            "/patients/me",
            json_body=patient_profile_payload(),
        )
    except ApiError as error:
        return patient_api_error(error, view="patient-profile-view")
    flash("Patient profile saved.", "success")
    return redirect(url_for("patient_dashboard", view="patient-profile-view"))


@app.post("/patient/notifications/email")
@patient_required
def update_patient_email_notifications():
    enabled_value = request.form.get("enabled")
    if enabled_value not in {"true", "false"}:
        flash("Choose whether to enable or disable email notifications.", "error")
        return redirect(url_for("patient_dashboard", view="patient-profile-view"))
    try:
        result = api_request(
            "PUT",
            "/patients/me/email-notifications",
            json_body={"enabled": enabled_value == "true"},
        )
    except ApiError as error:
        return patient_api_error(error, view="patient-profile-view")
    if not isinstance(result, dict):
        raise ApiError("Email notification API returned an invalid response.")
    if result.get("status") == "PENDING_CONFIRMATION":
        flash(
            "Check your account email and confirm the SNS subscription to receive appointment notifications.",
            "success",
        )
    elif result.get("enabled"):
        flash("Appointment email notifications are enabled.", "success")
    else:
        flash("Appointment email notifications are disabled.", "success")
    return redirect(url_for("patient_dashboard", view="patient-profile-view"))


@app.post("/patient/profile/delete")
@patient_required
def delete_patient_profile():
    try:
        api_request("DELETE", "/patients/me")
    except ApiError as error:
        return patient_api_error(error, view="patient-profile-view")
    flash("Patient profile cleared.", "success")
    return redirect(url_for("patient_dashboard", view="patient-profile-view"))


@app.post("/doctor/profile")
@doctor_required
@with_api_errors
def update_profile():
    fields = (
        "first_name",
        "last_name",
        "phone_number",
        "license_number",
        "experience_years",
        "qualification",
        "languages",
        "specializations",
        "hospital_name",
        "city",
        "address",
        "hospital_phone",
    )
    payload = {field: request.form.get(field, "").strip() for field in fields}
    if payload["experience_years"]:
        payload["experience_years"] = int(payload["experience_years"])
    payload = {key: value for key, value in payload.items() if value != ""}
    api_request("PUT", "/doctors/me", json_body=payload)
    flash("Profile saved.", "success")
    return redirect(url_for("doctor_dashboard", view="profile-view-tab"))


@app.post("/doctor/consultation-types")
@doctor_required
@with_api_errors
def create_consultation_type():
    api_request(
        "POST",
        "/doctors/me/consultation-types",
        json_body={
            "consultation_name": request.form["consultation_name"],
            "duration_minutes": int(request.form["duration_minutes"]),
            "capacity": int(request.form["capacity"]),
            "fee": request.form["fee"],
        },
    )
    flash("Consultation type added.", "success")
    return redirect(url_for("doctor_dashboard", view="consulting-view"))


@app.post("/doctor/consultation-types/<int:consultation_id>")
@doctor_required
@with_api_errors
def update_consultation_type(consultation_id):
    api_request(
        "PUT",
        f"/doctors/me/consultation-types/{consultation_id}",
        json_body={
            "consultation_name": request.form["consultation_name"],
            "duration_minutes": int(request.form["duration_minutes"]),
            "capacity": int(request.form["capacity"]),
            "fee": request.form["fee"],
        },
    )
    flash("Consultation type updated.", "success")
    return redirect(url_for("doctor_dashboard", view="consulting-view"))


@app.post("/doctor/consultation-types/<int:consultation_id>/delete")
@doctor_required
@with_api_errors
def delete_consultation_type(consultation_id):
    api_request("DELETE", f"/doctors/me/consultation-types/{consultation_id}")
    flash("Consultation type deleted.", "success")
    return redirect(url_for("doctor_dashboard", view="consulting-view"))


@app.post("/doctor/availability")
@doctor_required
@with_api_errors
def save_availability():
    consultation_ids = request.form.getlist("consultation_type_id")
    weekdays = request.form.getlist("day_of_week")
    starts = request.form.getlist("start_time")
    ends = request.form.getlist("end_time")
    patterns = []
    for consultation_id, weekday, start, end in zip(
        consultation_ids, weekdays, starts, ends
    ):
        if consultation_id and weekday and start and end:
            patterns.append(
                {
                    "consultation_type_id": int(consultation_id),
                    "day_of_week": weekday,
                    "start_time": start,
                    "end_time": end,
                }
            )
    result = api_request(
        "PUT", "/doctors/me/availability", json_body={"patterns": patterns}
    )
    added_count = int(result.get("patterns_added", 0))
    removed_count = int(result.get("patterns_removed", 0))
    if removed_count and not added_count:
        message = (
            "Availability pattern deleted."
            if removed_count == 1
            else "Availability patterns deleted."
        )
    elif added_count and removed_count:
        message = "Weekly availability updated."
    elif added_count:
        message = (
            "Availability pattern added."
            if added_count == 1
            else "Availability patterns added."
        )
    else:
        message = "Weekly availability saved."
    flash(message, "success")
    return redirect(
        url_for("doctor_dashboard", view="availability-view")
    )


@app.post("/doctor/blackouts")
@doctor_required
@with_api_errors
def add_blackout():
    start_date = request.form.get("start_date", "").strip()
    end_date = request.form.get("end_date", "").strip()
    if not start_date or not end_date:
        flash("Start date and end date are required.", "error")
        return redirect(url_for("doctor_dashboard", view="blackout-view"))
    try:
        parsed_start = date.fromisoformat(start_date)
        parsed_end = date.fromisoformat(end_date)
        if parsed_end < parsed_start:
            raise ValueError("End date must be on or after start date.")
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("doctor_dashboard", view="blackout-view"))
    try:
        confirmation_received = (
            request.form.get("confirm_booked_cancellations") == "true"
        )
        booked = api_request(
            "GET",
            "/doctors/me/blackouts/booked-appointments",
            params={
                "start_date": parsed_start.isoformat(),
                "end_date": parsed_end.isoformat(),
            },
        )
        appointment_ids = booked.get("appointment_ids", [])
        if appointment_ids and not confirmation_received:
            flash(
                "Booked appointments were found. Confirm the cancellation "
                "prompt before adding this blackout.",
                "error",
            )
            return redirect(url_for("doctor_dashboard", view="blackout-view"))
        cancelled_count = 0
        if confirmation_received:
            for attempt in range(3):
                if attempt:
                    booked = api_request(
                        "GET",
                        "/doctors/me/blackouts/booked-appointments",
                        params={
                            "start_date": parsed_start.isoformat(),
                            "end_date": parsed_end.isoformat(),
                        },
                    )
                    appointment_ids = booked.get("appointment_ids", [])
                if not appointment_ids:
                    break
                for appointment_id in appointment_ids:
                    api_request(
                        "POST",
                        f"/appointments/{int(appointment_id)}/cancel",
                    )
                    cancelled_count += 1
            else:
                booked = api_request(
                    "GET",
                    "/doctors/me/blackouts/booked-appointments",
                    params={
                        "start_date": parsed_start.isoformat(),
                        "end_date": parsed_end.isoformat(),
                    },
                )
                if booked.get("appointment_ids"):
                    raise ApiError(
                        "New bookings are still appearing in this date range. "
                        "Some slots may have been cancelled; review the schedule "
                        "and retry before adding the blackout.",
                        409,
                    )
    except ApiError as error:
        app.logger.error(
            "Could not cancel booked slots before adding blackout: "
            "status=%s reason=%s",
            error.status_code,
            str(error),
        )
        flash(
            "The blackout was not added because one or more booked slots "
            f"could not be cancelled: {error}. Review the schedule and retry.",
            "error",
        )
        return redirect(url_for("doctor_dashboard", view="blackout-view"))
    api_request(
        "POST",
        "/doctors/me/blackouts",
        json_body={
            "start_date": parsed_start.isoformat(),
            "end_date": parsed_end.isoformat(),
        },
    )
    if cancelled_count:
        flash(
            f"Blackout day added. {cancelled_count} booked slot(s) were "
            "cancelled with full doctor-cancellation refunds.",
            "success",
        )
    else:
        flash("Blackout day added.", "success")
    return redirect(url_for("doctor_dashboard", view="blackout-view"))


@app.post("/doctor/blackouts/booked-appointments")
@doctor_required
def preview_blackout_appointments():
    body = request.get_json(silent=True) or {}
    try:
        start_day = date.fromisoformat(str(body.get("start_date", "")))
        end_day = date.fromisoformat(str(body.get("end_date", "")))
        if end_day < start_day:
            raise ValueError("End date must be on or after start date.")
        result = api_request(
            "GET",
            "/doctors/me/blackouts/booked-appointments",
            params={
                "start_date": start_day.isoformat(),
                "end_date": end_day.isoformat(),
            },
        )
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    except ApiError as error:
        app.logger.error(
            "Could not check blackout appointments: status=%s reason=%s",
            error.status_code,
            str(error),
        )
        return jsonify(
            {"message": "Could not check booked appointments for these dates."}
        ), error.status_code
    return jsonify({"slot_count": int(result.get("slot_count", 0))})


@app.post("/doctor/blackouts/<int:blackout_id>/delete")
@doctor_required
@with_api_errors
def delete_blackout(blackout_id):
    api_request("DELETE", f"/doctors/me/blackouts/{blackout_id}")
    flash("Blackout day removed.", "success")
    return redirect(url_for("doctor_dashboard", view="blackout-view"))


@app.post("/doctor/photo-url")
@doctor_required
def photo_upload_url():
    content_type = request.form.get("content_type", "")
    try:
        result = api_request(
            "POST",
            "/doctors/me/photo",
            json_body={"content_type": content_type},
        )
        return jsonify(result)
    except ApiError as error:
        return jsonify({"message": str(error)}), error.status_code


@app.post("/doctor/photo-confirm")
@doctor_required
def confirm_photo_upload():
    key = request.form.get("key", "")
    try:
        result = api_request(
            "POST",
            "/doctors/me/photo/confirm",
            json_body={"key": key},
        )
        return jsonify(result)
    except ApiError as error:
        return jsonify({"message": str(error)}), error.status_code


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000)