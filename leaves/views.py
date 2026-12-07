import logging
from calendar import month_name
from datetime import date, datetime, timedelta
from io import BytesIO

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required

User = get_user_model()
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, HRFlowable

from .models import AttendanceLog, AttendanceRequest, FieldWorkRequest, HolidayWorkRequest, LeaveBalance, LeaveRequest, LeaveType, MovementOption, StaffMovement, StaffMovementAssistant, StaffMovementStop
from .permissions import manager_required, manager_or_proxy_required, _is_proxy_logger

logger = logging.getLogger(__name__)
from leaves.bs_convert import (
    _BS, ad_to_bs, bs_to_ad, bs_month_name, build_ad_label, ad_to_bs_display,
)
from leaves.attendance_utils import (
    get_daily_attendance_summary,
    get_monthly_attendance_summary,
    get_today_team_attendance_summary,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_fiscal_year_start(today=None):
    """Return the start date of the current Nepali fiscal year (Shrawan 1 = July 17).

    The new fiscal year begins on July 17. Dates from July 1-16 still belong
    to the *previous* fiscal year, so we check both month and day.
    """
    today = today or date.today()
    # New FY starts on July 17; before that date we are still in the previous FY
    in_new_fy = today.month > 7 or (today.month == 7 and today.day >= 17)
    year = today.year if in_new_fy else today.year - 1
    return date(year, 7, 17)


def _ceo_recipients(exclude_user_id=None):
    """Email addresses for CEO-role users, optionally excluding one user."""
    User = get_user_model()
    qs = User.objects.filter(role='ceo')
    if exclude_user_id is not None:
        qs = qs.exclude(id=exclude_user_id)
    return list(qs.values_list('email', flat=True))


def _is_proxy_logger(user):
    """Return True if user is configured as a proxy logger in settings."""
    if not user or not user.is_authenticated:
        return False
    return user.username in getattr(settings, "STAFF_MOVEMENT_PROXY_LOGGER_USERNAMES", [])


# ---------------------------------------------------------------------------
# PDF export helper (landscape, multi-record tables — reports, history)
# ---------------------------------------------------------------------------

def _build_pdf_response(filename, title, subtitle, sections):
    """Build a landscape PDF made of one or more titled tables and return it
    as a downloadable HttpResponse.

    sections: list of (section_title, headers, rows) tuples. `rows` is a
    list of row-lists; values are coerced to strings automatically.
    """
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ExportTitle", parent=styles["Heading1"], fontSize=16, spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "ExportSubtitle", parent=styles["Normal"], fontSize=9,
        textColor=colors.grey, spaceAfter=12,
    )
    section_style = ParagraphStyle(
        "ExportSection", parent=styles["Heading2"], fontSize=12,
        spaceBefore=14, spaceAfter=6,
    )

    elements = [Paragraph(title, title_style)]
    if subtitle:
        elements.append(Paragraph(subtitle, subtitle_style))

    for section_title, headers, rows in sections:
        if section_title:
            elements.append(Paragraph(section_title, section_style))

        if not rows:
            elements.append(Paragraph("No records.", styles["Normal"]))
            continue

        table_data = [headers] + [
            ["" if cell is None else str(cell) for cell in row] for row in rows
        ]
        table = Table(table_data, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f4f6")]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        elements.append(table)
        elements.append(Spacer(1, 10))

    doc.build(elements)
    buffer.seek(0)

    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


# ---------------------------------------------------------------------------
# Single-request PDF (paper-form style, digitized) — shared helpers
#
# Used by both _build_single_leave_pdf and _build_single_day_request_pdf so
# the two builders don't duplicate style/layout code. Signature lines are
# always left blank — these are meant to be printed and signed by hand.
# ---------------------------------------------------------------------------

def _paper_form_styles():
    styles = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "FormTitle", parent=styles["Heading1"], fontSize=18,
            alignment=TA_CENTER, spaceAfter=18,
        ),
        "section": ParagraphStyle(
            "FormSection", parent=styles["Normal"], fontSize=11,
            textColor=colors.HexColor("#111827"), fontName="Helvetica-Bold",
            spaceBefore=14, spaceAfter=6,
        ),
        "label": ParagraphStyle(
            "FormLabel", parent=styles["Normal"], fontSize=10,
            textColor=colors.HexColor("#111827"), leading=14,
        ),
        "disclaimer": ParagraphStyle(
            "FormDisclaimer", parent=styles["Normal"], fontSize=9,
            textColor=colors.HexColor("#374151"), spaceBefore=16, spaceAfter=6,
        ),
    }


def _form_section_box(lines, label_style, width=6.5 * inch):
    """A single bordered box containing plain 'Label: value' lines — one
    outer box per section, matching the paper form. No inner grid lines,
    so there are no empty boxes around individual fields."""
    data = [[Paragraph(line, label_style)] for line in lines]
    t = Table(data, colWidths=[width])
    t.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#9ca3af")),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
    ]))
    return t


def _signature_line(label, width=6.5 * inch, with_date=False):
    """A single full-width 'Label ____________  [Date: ____]' line — left
    blank for physical signing after printing. Each signature gets its
    own line rather than several crammed into one row."""
    label_style = ParagraphStyle(
        "SigLineLabel", fontName="Helvetica", fontSize=10,
        textColor=colors.HexColor("#111827"),
    )
    if with_date:
        data = [[
            Paragraph(label, label_style), "",
            Paragraph("Date:", label_style), "",
        ]]
        t = Table(data, colWidths=[1.6 * inch, 2.4 * inch, 0.6 * inch, width - 4.6 * inch])
        style = [
            ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LINEBELOW", (1, 0), (1, 0), 0.75, colors.HexColor("#9ca3af")),
            ("LINEBELOW", (3, 0), (3, 0), 0.75, colors.HexColor("#9ca3af")),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
            ("TOPPADDING", (0, 0), (-1, 0), 20),
        ]
    else:
        data = [[Paragraph(label, label_style), ""]]
        t = Table(data, colWidths=[1.8 * inch, width - 1.8 * inch])
        style = [
            ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LINEBELOW", (1, 0), (1, 0), 0.75, colors.HexColor("#9ca3af")),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
            ("TOPPADDING", (0, 0), (-1, 0), 20),
        ]
    t.setStyle(TableStyle(style))
    return t


def _signature_line(label, width=6.5 * inch, with_date=False):
    """A single full-width 'Label ____________  [Date: ____]' line — left
    blank for physical signing after printing. Each signature gets its
    own line rather than several crammed side-by-side into one row."""
    label_style = ParagraphStyle(
        "SigLineLabel", fontName="Helvetica", fontSize=10,
        textColor=colors.HexColor("#111827"),
    )
    if with_date:
        data = [[
            Paragraph(label, label_style), "",
            Paragraph("Date:", label_style), "",
        ]]
        t = Table(data, colWidths=[1.6 * inch, 2.4 * inch, 0.6 * inch, width - 4.6 * inch])
        style = [
            ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LINEBELOW", (1, 0), (1, 0), 0.75, colors.HexColor("#9ca3af")),
            ("LINEBELOW", (3, 0), (3, 0), 0.75, colors.HexColor("#9ca3af")),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
            ("TOPPADDING", (0, 0), (-1, 0), 20),
        ]
    else:
        data = [[Paragraph(label, label_style), ""]]
        t = Table(data, colWidths=[1.8 * inch, width - 1.8 * inch])
        style = [
            ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LINEBELOW", (1, 0), (1, 0), 0.75, colors.HexColor("#9ca3af")),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
            ("TOPPADDING", (0, 0), (-1, 0), 20),
        ]
    t.setStyle(TableStyle(style))
    return t


def _paper_form_disclaimer_and_signatures(elements, styles):
    """Disclaimer + signatures. Employee Signature appears once, at the
    bottom, and each signature gets its own full-width line."""
    elements.append(Paragraph(
        "I understand that this request is subject to approval by my employer.",
        styles["disclaimer"],
    ))
    elements.append(_signature_line("Employee Signature", with_date=True))
    elements.append(_signature_line("Approved By"))
    elements.append(_signature_line("Director Approval"))


# ---------------------------------------------------------------------------
# Single leave-request PDF (paper-form style, digitized)
# ---------------------------------------------------------------------------

def _build_single_leave_pdf(leave):
    """Single-page PDF for one approved leave request, matching the
    original paper Leave Request Form. Signature lines are left blank
    for physical signing after printing.
    """
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        topMargin=0.7 * inch,
        bottomMargin=0.7 * inch,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
    )

    s = _paper_form_styles()
    employee = leave.employee

    date_of_absent = (
        ad_to_bs_display(leave.start_date) if leave.start_date == leave.end_date
        else f"{ad_to_bs_display(leave.start_date)} to {ad_to_bs_display(leave.end_date)}"
    )

    elements = [Paragraph("Leave Request Form", s["title"])]

    elements.append(Paragraph("Employee information:", s["section"]))
    elements.append(_form_section_box([
        f"<b>Name:</b> {employee.get_full_name() or employee.username}",
        f"<b>Department:</b> {employee.department or '—'}"
        f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Position:</b> {employee.position or '—'}",
        f"<b>Request Type:</b> Leave Request",
        f"<b>Date of Absent:</b> {date_of_absent}"
        f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Days:</b> {leave.days}",
    ], s["label"]))
    elements.append(Spacer(1, 14))

    elements.append(Paragraph("Type of leave:", s["section"]))
    elements.append(_form_section_box([f"<b>Leave Type:</b> {leave.leave_type.name}"], s["label"]))
    elements.append(Spacer(1, 14))

    elements.append(Paragraph("Remarks:", s["section"]))
    elements.append(_form_section_box([leave.reason or "—"], s["label"]))
    elements.append(Spacer(1, 10))

    _paper_form_disclaimer_and_signatures(elements, s)

    doc.build(elements)
    buffer.seek(0)
    return buffer


# ---------------------------------------------------------------------------
# Email notifications
# ---------------------------------------------------------------------------

def send_leave_notification_email(leave_request, action_type):
    subject = ""
    message = ""
    recipient_list = []

    employee_name = leave_request.employee.get_full_name() or leave_request.employee.username

    if action_type == 'requested':
        subject = f"New Leave Request from {employee_name}"
        message = (
            f"Dear CEO,\n\n"
            f"{employee_name} has submitted a new leave request:\n"
            f"- Leave Type: {leave_request.leave_type.name}\n"
            f"- Dates: {leave_request.start_date} to {leave_request.end_date} ({leave_request.days} day(s))\n"
            f"- Reason: {leave_request.reason}\n\n"
            f"Please log in to the portal to review and decide on this request."
        )
        recipient_list = _ceo_recipients(exclude_user_id=leave_request.employee.id)

    elif action_type in ('approved', 'rejected'):
        status_label = "approved" if action_type == 'approved' else "rejected"
        subject = f"Leave Request {status_label.capitalize()}"
        message = (
            f"Dear {employee_name},\n\n"
            f"Your request for {leave_request.leave_type.name} leave "
            f"from {leave_request.start_date} to {leave_request.end_date} has been {status_label}.\n"
            f"CEO Note: {leave_request.decision_note or 'No additional note'}\n\n"
            f"Thank you."
        )
        recipient_list = [leave_request.employee.email] if leave_request.employee.email else []

    elif action_type == 'cancelled':
        subject = f"Leave Request Cancelled by {employee_name}"
        message = (
            f"Dear CEO,\n\n"
            f"{employee_name} has cancelled their leave request:\n"
            f"- Leave Type: {leave_request.leave_type.name}\n"
            f"- Dates: {leave_request.start_date} to {leave_request.end_date} ({leave_request.days} day(s))\n\n"
            f"The leave status has been updated to Cancelled and any used balance has been refunded."
        )
        recipient_list = _ceo_recipients(exclude_user_id=leave_request.employee.id)

    elif action_type == 'revoked':
        subject = "Approved Leave Request Revoked"
        message = (
            f"Dear {employee_name},\n\n"
            f"Your approved request for {leave_request.leave_type.name} leave "
            f"from {leave_request.start_date} to {leave_request.end_date} "
            f"has been revoked/rejected by a CEO.\n"
            f"CEO Note: {leave_request.decision_note or 'No additional note'}\n\n"
            f"Your leave balance has been refunded."
        )
        recipient_list = [leave_request.employee.email] if leave_request.employee.email else []

    recipient_list = [e for e in recipient_list if e]
    if not recipient_list:
        return

    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=None,
            recipient_list=recipient_list,
            fail_silently=False,
        )
    except Exception as exc:
        logger.error("Failed to send leave notification email (action=%s, leave_id=%s): %s",
                     action_type, leave_request.id, exc)


def send_day_request_notification_email(day_request, action_type, label):
    """Notification email for AttendanceRequest / HolidayWorkRequest / FieldWorkRequest."""
    subject = ""
    message = ""
    recipient_list = []

    employee_name = day_request.employee.get_full_name() or day_request.employee.username

    if hasattr(day_request, 'date'):
        date_str = str(day_request.date)
    else:
        if day_request.start_date == day_request.end_date:
            date_str = str(day_request.start_date)
        else:
            date_str = f"{day_request.start_date} to {day_request.end_date}"

    extra_info = ""
    if hasattr(day_request, 'location') and day_request.location:
        extra_info = f"- Location: {day_request.location}\n"

    if action_type == 'requested':
        subject = f"New {label} Request from {employee_name}"
        message = (
            f"Dear CEO,\n\n"
            f"{employee_name} has submitted a new {label.lower()} request:\n"
            f"- Date: {date_str}\n"
            f"{extra_info}"
            f"- Reason: {day_request.reason}\n\n"
            f"Please log in to the portal to review and decide on this request."
        )
        recipient_list = _ceo_recipients(exclude_user_id=day_request.employee.id)

    elif action_type in ('approved', 'rejected'):
        status_label = "approved" if action_type == 'approved' else "rejected"
        subject = f"{label} Request {status_label.capitalize()}"
        message = (
            f"Dear {employee_name},\n\n"
            f"Your {label.lower()} request for {date_str} has been {status_label}.\n"
            f"CEO Note: {day_request.decision_note or 'No additional note'}\n\n"
            f"Thank you."
        )
        recipient_list = [day_request.employee.email] if day_request.employee.email else []

    recipient_list = [e for e in recipient_list if e]
    if not recipient_list:
        return

    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=None,
            recipient_list=recipient_list,
            fail_silently=False,
        )
    except Exception as exc:
        logger.error("Failed to send day-request notification email (action=%s, id=%s): %s",
                     action_type, day_request.id, exc)


# ---------------------------------------------------------------------------
# Employee leave views
# ---------------------------------------------------------------------------

@login_required
def ad_to_bs_api(request):
    from leaves.bs_convert import ad_to_bs_display
    d = request.GET.get("date")
    try:
        from datetime import datetime
        parsed = datetime.strptime(d, "%Y-%m-%d").date()
        return JsonResponse({"bs": ad_to_bs_display(parsed)})
    except Exception:
        return JsonResponse({"bs": ""})

@login_required
def apply_leave(request):
    today = date.today()

    if request.method == "POST":
        leave_type_id = request.POST.get("leave_type")
        from_date_str = request.POST.get("from_date")
        to_date_str = request.POST.get("to_date")
        reason = request.POST.get("reason", "").strip()

        errors = []

        if not leave_type_id:
            errors.append("Please select a leave type.")
        if not from_date_str or not to_date_str:
            errors.append("Please select the leave dates.")

        from_date = None
        to_date = None

        if from_date_str and to_date_str:
            try:
                from_date = datetime.strptime(from_date_str, "%Y-%m-%d").date()
                to_date = datetime.strptime(to_date_str, "%Y-%m-%d").date()

                if from_date < today:
                    errors.append("You cannot request leave for a date in the past.")
                elif to_date < from_date:
                    errors.append("To date cannot be before from date.")
            except ValueError:
                errors.append("Invalid date format.")

        if not reason:
            errors.append("Please provide a reason for leave.")

        if from_date and to_date and not errors:
            overlapping = LeaveRequest.objects.filter(
                employee=request.user,
                start_date__lte=to_date,
                end_date__gte=from_date,
            ).exclude(status__in=['cancelled', 'rejected'])
            if overlapping.exists():
                errors.append("You have an overlapping leave request for these dates.")

        leave_type = None
        requested_days = None

        if leave_type_id and from_date and to_date and not errors:
            try:
                leave_type = LeaveType.objects.get(id=leave_type_id)
                temp_request = LeaveRequest(
                    employee=request.user,
                    leave_type=leave_type,
                    start_date=from_date,
                    end_date=to_date,
                )
                requested_days = temp_request.days
                if requested_days <= 0:
                    errors.append("The requested period does not contain any working days.")
            except LeaveType.DoesNotExist:
                errors.append("Invalid leave type selected.")

        if errors:
            for e in errors:
                messages.error(request, e)
        else:
            with transaction.atomic():
                leave = LeaveRequest.objects.create(
                    employee=request.user,
                    leave_type=leave_type,
                    start_date=from_date,
                    end_date=to_date,
                    reason=reason,
                )

            send_leave_notification_email(leave, 'requested')

            request.session["show_success_modal"] = True
            request.session["modal_summary"] = {
                "type": leave.leave_type.name,
                "from_date": ad_to_bs_display(from_date),
                "to_date": ad_to_bs_display(to_date),
                "days": leave.days,
            }
            return redirect("my_leaves")

    return render(
        request,
        "leaves/apply_leave.html",
        {"leave_types": LeaveType.objects.all()},
    )


@login_required
def my_leaves(request):
    leaves = LeaveRequest.objects.filter(employee=request.user).select_related("leave_type")

    status = request.GET.get("status")
    if status == "pending":
        leaves = leaves.filter(status="pending")
    elif status == "approved":
        leaves = leaves.filter(status="approved")
    elif status == "rejected":
        leaves = leaves.filter(status__in=["rejected", "cancelled"])

    attendance_requests = AttendanceRequest.objects.filter(employee=request.user)
    holiday_work_requests = HolidayWorkRequest.objects.filter(employee=request.user)
    field_work_requests = FieldWorkRequest.objects.filter(employee=request.user)

    context = {
        "leaves": leaves,
        "attendance_requests": attendance_requests,
        "holiday_work_requests": holiday_work_requests,
        "field_work_requests": field_work_requests,
        "today": date.today(),
    }

    if request.session.pop("show_success_modal", False):
        context["show_success_modal"] = True
        context["modal_summary"] = request.session.pop("modal_summary", None)

    return render(request, "leaves/my_leaves.html", context)


@login_required
@require_POST
def cancel_leave(request, id):
    with transaction.atomic():
        leave = get_object_or_404(
            LeaveRequest.objects.select_for_update(), id=id, employee=request.user
        )

        if leave.status == "pending":
            leave.status = "cancelled"
            leave.save(update_fields=["status"])
            messages.success(request, "Leave request cancelled.")
            send_leave_notification_email(leave, 'cancelled')

        elif leave.status == "approved":
            if leave.start_date <= date.today():
                messages.error(
                    request,
                    "This leave has already started or finished and can no longer be "
                    "cancelled. Please contact your CEO if changes are needed."
                )
                return redirect("my_leaves")

            leave.status = "cancelled"
            leave.save(update_fields=["status"])

            # FIX: use F() + clamp instead of read-modify-write
            LeaveBalance.objects.filter(employee=leave.employee).update(
                used=F('used') - leave.days
            )
            LeaveBalance.objects.filter(employee=leave.employee, used__lt=0).update(used=0)

            messages.success(request, "Approved leave request cancelled. Balance refunded.")
            send_leave_notification_email(leave, 'cancelled')

        else:
            messages.error(request, "Cannot cancel this request.")

    return redirect("my_leaves")


# ---------------------------------------------------------------------------
# Manager approval views
# ---------------------------------------------------------------------------

@manager_required
def approvals(request):
    pending = (
        LeaveRequest.objects.filter(status="pending")
        .exclude(employee=request.user)
        .select_related("employee", "leave_type")
    )
    recent = (
        LeaveRequest.objects.filter(status__in=["approved", "rejected"])
        .exclude(employee=request.user)
        .select_related("employee", "leave_type")
        .order_by("-decided_at")[:10]
    )

    pending_approvals = [{
        "id": l.id,
        "employee_name": l.employee.get_full_name() or l.employee.username,
        "employee_initials": l.employee.initials,
        "type": l.leave_type.name,
        "from_date": l.start_date,
        "to_date": l.end_date,
        "days": l.days,
        "reason": l.reason,
        "applied_on": l.created_at,
    } for l in pending]

    recently_processed = [{
        "id": l.id,
        "employee_name": l.employee.get_full_name() or l.employee.username,
        "type": l.leave_type.name,
        "dates": l.date_range,
        "decision": l.get_status_display(),
        "note": l.decision_note,
        "end_date": l.end_date,
    } for l in recent]

    def _serialize_day_requests(qs):
        return [{
            "id": r.id,
            "employee_name": r.employee.get_full_name() or r.employee.username,
            "employee_initials": r.employee.initials,
            "date": r.date,
            "reason": r.reason,
            "applied_on": r.created_at,
        } for r in qs]

    def _serialize_processed_day_requests(qs):
        return [{
            "id": r.id,
            "employee_name": r.employee.get_full_name() or r.employee.username,
            "date": r.date,
            "decision": r.get_status_display(),
            "note": r.decision_note,
        } for r in qs]

    pending_attendance = _serialize_day_requests(
        AttendanceRequest.objects.filter(status="pending")
        .exclude(employee=request.user)
        .select_related("employee")
    )
    pending_holiday_work = _serialize_day_requests(
        HolidayWorkRequest.objects.filter(status="pending")
        .exclude(employee=request.user)
        .select_related("employee")
    )

    total_pending_count = len(pending_approvals) + len(pending_attendance) + len(pending_holiday_work)

    breakdown_parts = []
    if pending_approvals:
        breakdown_parts.append(f"{len(pending_approvals)} leave")
    if pending_attendance:
        breakdown_parts.append(f"{len(pending_attendance)} attendance")
    if pending_holiday_work:
        breakdown_parts.append(f"{len(pending_holiday_work)} holiday work")
    pending_breakdown_text = ", ".join(breakdown_parts)

    recently_processed_attendance = _serialize_processed_day_requests(
        AttendanceRequest.objects.filter(status__in=["approved", "rejected"])
        .exclude(employee=request.user)
        .select_related("employee")
        .order_by("-decided_at")[:10]
    )
    recently_processed_holiday_work = _serialize_processed_day_requests(
        HolidayWorkRequest.objects.filter(status__in=["approved", "rejected"])
        .exclude(employee=request.user)
        .select_related("employee")
        .order_by("-decided_at")[:10]
    )

    return render(request, "leaves/approvals.html", {
        "pending_approvals": pending_approvals,
        "recently_processed": recently_processed,
        "pending_attendance": pending_attendance,
        "pending_holiday_work": pending_holiday_work,
        "recently_processed_attendance": recently_processed_attendance,
        "recently_processed_holiday_work": recently_processed_holiday_work,
        "total_pending_count": total_pending_count,
        "pending_breakdown_text": pending_breakdown_text,
        "today": date.today(),
    })


@manager_or_proxy_required
@require_POST
def approve_leave(request, id):
    tab = request.POST.get("tab", "leave")
    next_url = request.POST.get("next", "")

    with transaction.atomic():
        leave = get_object_or_404(
            LeaveRequest.objects.select_for_update(), id=id, status="pending"
        )
        balance, _ = LeaveBalance.objects.select_for_update().get_or_create(
            employee=leave.employee,
            defaults={"total": 12},
        )

        leave.status = "approved"
        leave.decided_at = timezone.now()
        leave.decision_note = request.POST.get("note", "").strip()
        leave.save(update_fields=["status", "decided_at", "decision_note"])

        balance.used = F("used") + leave.days
        balance.save(update_fields=["used"])

    messages.success(
        request,
        f"Leave request for {leave.employee.get_full_name() or leave.employee.username} approved."
    )
    send_leave_notification_email(leave, 'approved')
    if next_url:
        return redirect(next_url)
    return redirect(f"{reverse('approvals')}?tab={tab}")


@manager_or_proxy_required
@require_POST
def reject_leave(request, id):
    tab = request.POST.get("tab", "leave")
    next_url = request.POST.get("next", "")
    redirect_url = next_url if next_url else f"{reverse('approvals')}?tab={tab}"

    with transaction.atomic():
        leave = get_object_or_404(LeaveRequest.objects.select_for_update(), id=id)

        if leave.status == "pending":
            leave.status = "rejected"
            leave.decided_at = timezone.now()
            leave.decision_note = request.POST.get("note", "").strip()
            leave.save(update_fields=["status", "decided_at", "decision_note"])

            messages.success(
                request,
                f"Leave request for {leave.employee.get_full_name() or leave.employee.username} rejected."
            )
            send_leave_notification_email(leave, 'rejected')

        elif leave.status == "approved":
            if leave.end_date < date.today():
                messages.error(request, "This leave has already finished and can no longer be revoked.")
                return redirect(redirect_url)

            leave.status = "rejected"
            leave.decided_at = timezone.now()
            leave.decision_note = request.POST.get("note", "").strip()
            leave.save(update_fields=["status", "decided_at", "decision_note"])

            # FIX: use F() + clamp instead of read-modify-write
            LeaveBalance.objects.filter(employee=leave.employee).update(
                used=F('used') - leave.days
            )
            LeaveBalance.objects.filter(employee=leave.employee, used__lt=0).update(used=0)

            messages.success(
                request,
                f"Approved leave request for "
                f"{leave.employee.get_full_name() or leave.employee.username} has been revoked."
            )
            send_leave_notification_email(leave, 'revoked')

        else:
            messages.error(request, "Cannot reject/revoke this request.")

    return redirect(redirect_url)


# ---------------------------------------------------------------------------
# Team view
# ---------------------------------------------------------------------------

@manager_required
def team(request):
    from accounts.models import User

    today = date.today()
    employees = list(
        User.objects.filter(is_active=True)
        .exclude(role__in=['ceo'])
        .order_by('first_name', 'last_name')
    )
    emp_ids = [e.id for e in employees]

    # Prefetch all balances in one query
    balance_map = {
        b.employee_id: b
        for b in LeaveBalance.objects.filter(employee_id__in=emp_ids)
    }

    # Prefetch current leaves (on leave today) in one query
    current_leave_map = {}
    for l in (
        LeaveRequest.objects.filter(
            employee_id__in=emp_ids,
            status="approved",
            start_date__lte=today,
            end_date__gte=today,
        ).select_related("leave_type")
    ):
        current_leave_map.setdefault(l.employee_id, l)

    # Prefetch pending counts in three queries (one per model) then merge
    leave_pending = dict(
        LeaveRequest.objects.filter(employee_id__in=emp_ids, status="pending")
        .values('employee_id')
        .annotate(cnt=Sum('id'))  # just counting rows
        .values_list('employee_id', 'cnt')
    )
    # Use a proper Count instead
    from django.db.models import Count
    leave_pending = {
        row['employee_id']: row['cnt']
        for row in LeaveRequest.objects.filter(employee_id__in=emp_ids, status="pending")
        .values('employee_id').annotate(cnt=Count('id'))
    }
    attendance_pending = {
        row['employee_id']: row['cnt']
        for row in AttendanceRequest.objects.filter(employee_id__in=emp_ids, status="pending")
        .values('employee_id').annotate(cnt=Count('id'))
    }
    holiday_pending = {
        row['employee_id']: row['cnt']
        for row in HolidayWorkRequest.objects.filter(employee_id__in=emp_ids, status="pending")
        .values('employee_id').annotate(cnt=Count('id'))
    }

    # Prefetch last approved leave per employee in one query
    # We can't do "first per group" in one ORM call easily, so we fetch all
    # approved and then pick the latest in Python.
    approved_leaves = list(
        LeaveRequest.objects.filter(employee_id__in=emp_ids, status="approved")
        .select_related("leave_type")
        .order_by('employee_id', '-end_date')
    )
    last_leave_map = {}
    for l in approved_leaves:
        if l.employee_id not in last_leave_map:
            last_leave_map[l.employee_id] = l

    summary = []
    for emp in employees:
        balance = balance_map.get(emp.id)
        current_leave = current_leave_map.get(emp.id)
        last_leave = last_leave_map.get(emp.id)

        pending_count = (
            leave_pending.get(emp.id, 0)
            + attendance_pending.get(emp.id, 0)
            + holiday_pending.get(emp.id, 0)
        )

        summary.append({
            "id": emp.id,
            "name": emp.get_full_name() or emp.username,
            "initials": emp.initials,
            "department": emp.department or "—",
            "position": emp.position or "—",
            "leave_used": balance.used if balance else 0,
            "leave_total": balance.total if balance else 12,
            "leave_remaining": balance.remaining if balance else 12,
            "pending_count": pending_count,
            "status": "On Leave" if current_leave else "Active",
            "current_leave_type": current_leave.leave_type.name if current_leave else None,
            "last_leave": (
                f"{last_leave.leave_type.name} · {last_leave.date_range}"
                if last_leave else "—"
            ),
        })

    summary.sort(key=lambda s: (-s["pending_count"], s["name"]))
    return render(request, "leaves/team.html", {"team_summary": summary})


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def _get_reports_data(today=None):
    from accounts.models import User
    from django.db.models import Count, Sum

    today = today or date.today()

    departments = (
        User.objects.exclude(department__isnull=True)
        .exclude(department="")
        .values_list("department", flat=True)
        .distinct()
    )

    # Pull per-department balance totals in one query
    dept_balance_qs = (
        LeaveBalance.objects.exclude(employee__department__isnull=True)
        .exclude(employee__department="")
        .values("employee__department")
        .annotate(total_days=Sum("used"), emp_count=Count("employee"))
    )
    dept_balance_map = {
        row["employee__department"]: row
        for row in dept_balance_qs
    }

    department_usage = []
    for dept in departments:
        row = dept_balance_map.get(dept, {})
        emp_count = row.get("emp_count", 0)
        total_days = row.get("total_days", 0) or 0
        department_usage.append({
            "name": dept,
            "employees": emp_count,
            "total_days": total_days,
            "avg_per_person": round(total_days / emp_count, 1) if emp_count else 0,
        })

    from leaves.bs_convert import ad_to_bs, bs_month_name, bs_to_ad, _BS
    from datetime import timedelta
    from leaves.models import PublicHoliday

    bs_y_today, bs_m_today, _ = ad_to_bs(today)

    # Pre-filter to current BS year's AD date range so we don't scan all years
    _year_start = bs_to_ad(bs_y_today, 1, 1)
    _year_end = bs_to_ad(bs_y_today, 12, _BS.get(bs_y_today, [30] * 12)[11])

    all_holidays = list(PublicHoliday.objects.all())

    monthly_qs = list(
        LeaveRequest.objects.filter(
            status="approved",
            end_date__gte=_year_start,
            start_date__lte=_year_end,
        )
        .exclude(employee__department__isnull=True)
        .exclude(employee__department="")
        .select_related("employee", "leave_type")
        .only("start_date", "end_date", "leave_type_id", "employee__gender", "employee__department")
    )

    # Leave type breakdown — aggregated fast in memory using the year's leaves
    leave_types = list(LeaveType.objects.all())
    req_counts = dict(
        LeaveRequest.objects.exclude(employee__department__isnull=True)
        .exclude(employee__department="")
        .values("leave_type_id")
        .annotate(c=Count("id"))
        .values_list("leave_type_id", "c")
    )
    pending_counts = dict(
        LeaveRequest.objects.filter(status="pending")
        .exclude(employee__department__isnull=True)
        .exclude(employee__department="")
        .values("leave_type_id")
        .annotate(c=Count("id"))
        .values_list("leave_type_id", "c")
    )

    days_by_lt = {}
    monthly_days_map = {m: 0 for m in range(1, 13)}

    for l in monthly_qs:
        emp_holidays = set(h.date for h in all_holidays if h.applies_to(l.employee))
        curr = l.start_date
        while curr <= l.end_date:
            if curr.weekday() != 5 and curr not in emp_holidays:
                try:
                    bs_y, bs_m, _ = ad_to_bs(curr)
                    if bs_y == bs_y_today:
                        monthly_days_map[bs_m] = monthly_days_map.get(bs_m, 0) + 1
                        days_by_lt[l.leave_type_id] = days_by_lt.get(l.leave_type_id, 0) + 1
                except (ValueError, AttributeError):
                    pass
            curr += timedelta(days=1)

    leave_type_breakdown = [
        {
            "name": lt.name,
            "requests": req_counts.get(lt.id, 0),
            "days_taken": days_by_lt.get(lt.id, 0),
            "pending": pending_counts.get(lt.id, 0),
        }
        for lt in leave_types
    ]

    monthly_days = [monthly_days_map[m] for m in range(1, 13)]

    max_days = max(monthly_days) or 1
    monthly_trend = [{
        "label": bs_month_name(m)[:3],
        "days": monthly_days[m - 1],
        "bar_height": round((monthly_days[m - 1] / max_days) * 100),
        "is_current": m == bs_m_today,
        "is_future": m > bs_m_today,
    } for m in range(1, 13)]

    return department_usage, leave_type_breakdown, monthly_trend, bs_y_today


# ---------------------------------------------------------------------------
# Comp-off (holiday work compensation) — 1 approved holiday-work day = 2 days
# ---------------------------------------------------------------------------

def _get_comp_off_data(today=None):
    from leaves.bs_convert import ad_to_bs, bs_month_name, bs_to_ad, _BS

    today = today or date.today()
    bs_y_today, bs_m_today, _ = ad_to_bs(today)
    _year_start = bs_to_ad(bs_y_today, 1, 1)
    _year_end = bs_to_ad(bs_y_today, 12, _BS.get(bs_y_today, [30] * 12)[11])

    approved = (
        HolidayWorkRequest.objects.filter(
            status="approved",
            date__range=(_year_start, _year_end),
        )
        .exclude(employee__department__isnull=True)
        .exclude(employee__department="")
        .select_related("employee")
    )

    monthly_map = {m: 0 for m in range(1, 13)}
    per_employee = {}

    for h in approved:
        bs_y, bs_m, _ = ad_to_bs(h.date)
        if bs_y == bs_y_today:
            monthly_map[bs_m] += 1

        entry = per_employee.setdefault(h.employee_id, {
            "name": h.employee.get_full_name() or h.employee.username,
            "holiday_days": 0,
            "unpaid_count": 0,
        })
        entry["holiday_days"] += 1
        if not h.comp_off_paid:
            entry["unpaid_count"] += 1

    max_days = max(monthly_map.values()) or 1
    comp_off_monthly_trend = [{
        "label": bs_month_name(m)[:3],
        "holiday_days": monthly_map[m],
        "comp_off_days": monthly_map[m] * 2,
        "bar_height": round((monthly_map[m] / max_days) * 100),
        "is_current": m == bs_m_today,
    } for m in range(1, 13)]

    comp_off_by_employee = sorted([
        {
            "name": v["name"],
            "holiday_days": v["holiday_days"],
            "comp_off_days": v["holiday_days"] * 2,
            "unpaid_days": v["unpaid_count"] * 2,
        }
        for v in per_employee.values()
    ], key=lambda x: -x["holiday_days"])

    total_comp_off_days = sum(v["holiday_days"] for v in per_employee.values()) * 2

    return comp_off_monthly_trend, comp_off_by_employee, total_comp_off_days


def _get_monthly_employee_leave_stats(bs_year, bs_month):
    from leaves.bs_convert import ad_to_bs, bs_month_name, bs_to_ad, _BS
    from datetime import timedelta
    from leaves.models import PublicHoliday

    total_month_days = _BS.get(bs_year, [30] * 12)[bs_month - 1]
    month_start = bs_to_ad(bs_year, bs_month, 1)
    month_end = bs_to_ad(bs_year, bs_month, total_month_days)

    approved_leaves = (
        LeaveRequest.objects.filter(
            status="approved",
            end_date__gte=month_start,
            start_date__lte=month_end,
        )
        .exclude(employee__department__isnull=True)
        .exclude(employee__department="")
        .select_related("employee", "leave_type")
        .order_by("employee__first_name", "employee__username")
    )

    all_holidays = list(PublicHoliday.objects.all())
    per_emp_map = {}

    for l in approved_leaves:
        # Build employee-specific holiday date set
        emp_holidays = set(h.date for h in all_holidays if h.applies_to(l.employee))
        curr = l.start_date
        while curr <= l.end_date:
            if curr.weekday() != 5 and curr not in emp_holidays:
                try:
                    bs_y, bs_m, _ = ad_to_bs(curr)
                except (ValueError, AttributeError):
                    curr += timedelta(days=1)
                    continue

                if bs_y == bs_year and bs_m == bs_month:
                    emp_id = l.employee_id
                    if emp_id not in per_emp_map:
                        per_emp_map[emp_id] = {
                            "name": l.employee.get_full_name() or l.employee.username,
                            "total_days": 0,
                            "type_breakdown": {},
                        }
                    per_emp_map[emp_id]["total_days"] += 1
                    lt_name = l.leave_type.name
                    per_emp_map[emp_id]["type_breakdown"][lt_name] = (
                        per_emp_map[emp_id]["type_breakdown"].get(lt_name, 0) + 1
                    )
            curr += timedelta(days=1)

    emp_leave_stats = []
    for emp_id, data in per_emp_map.items():
        breakdown_str_parts = [
            f"{lt}: {d if d % 1 != 0 else int(d)}"
            for lt, d in data["type_breakdown"].items()
        ]
        emp_leave_stats.append({
            "name": data["name"],
            "total_days": data["total_days"],
            "breakdown_str": ", ".join(breakdown_str_parts),
        })

    emp_leave_stats.sort(key=lambda x: -x["total_days"])

    if bs_month == 1:
        prev_month, prev_year = 12, bs_year - 1
    else:
        prev_month, prev_year = bs_month - 1, bs_year

    if bs_month == 12:
        next_month, next_year = 1, bs_year + 1
    else:
        next_month, next_year = bs_month + 1, bs_year

    return {
        "emp_leave_stats": emp_leave_stats,
        "stats_bs_year": bs_year,
        "stats_bs_month": bs_month,
        "stats_bs_month_name": bs_month_name(bs_month),
        "prev_month": prev_month,
        "prev_year": prev_year,
        "next_month": next_month,
        "next_year": next_year,
    }


@manager_required
def employee_leave_stats_api(request):
    today = date.today()
    from leaves.bs_convert import ad_to_bs
    bs_y_today, bs_m_today, _ = ad_to_bs(today)

    try:
        stats_bs_month = int(request.GET.get("stats_month", bs_m_today))
        if stats_bs_month < 1 or stats_bs_month > 12:
            stats_bs_month = bs_m_today
    except ValueError:
        stats_bs_month = bs_m_today

    try:
        stats_bs_year = int(request.GET.get("stats_year", bs_y_today))
    except ValueError:
        stats_bs_year = bs_y_today

    stats_data = _get_monthly_employee_leave_stats(stats_bs_year, stats_bs_month)
    return JsonResponse(stats_data)


def _get_staff_movement_reports_data(bs_year, bs_month):
    from leaves.bs_convert import ad_to_bs, bs_month_name

    # Pre-compute AD date bounds for the requested BS year and month
    year_start = bs_to_ad(bs_year, 1, 1)
    year_end = bs_to_ad(bs_year, 12, _BS.get(bs_year, [30] * 12)[11])
    total_month_days = _BS.get(bs_year, [30] * 12)[bs_month - 1]
    month_start = bs_to_ad(bs_year, bs_month, 1)
    month_end = bs_to_ad(bs_year, bs_month, total_month_days)

    # Year movements — only used for the bar chart counts (no prefetch needed)
    year_movements = StaffMovement.objects.filter(
        is_cancelled=False,
        date__gte=year_start,
        date__lte=year_end,
    ).values_list("date", flat=True)

    monthly_counts = {m: 0 for m in range(1, 13)}
    for d in year_movements:
        try:
            _, bs_m, _ = ad_to_bs(d)
            monthly_counts[bs_m] += 1
        except (ValueError, AttributeError):
            continue

    # Month movements — full objects needed for breakdown
    month_movements = list(StaffMovement.objects.filter(
        is_cancelled=False,
        date__gte=month_start,
        date__lte=month_end,
    ).select_related("employee").prefetch_related("assistant_links__employee"))

    max_visits = max(monthly_counts.values()) or 1
    movement_monthly_trend = [{
        "label": bs_month_name(m)[:3],
        "visits": monthly_counts[m],
        "bar_height": round((monthly_counts[m] / max_visits) * 100),
        "is_current": m == bs_month,
    } for m in range(1, 13)]

    purpose_labels = dict(StaffMovement.PURPOSE_CHOICES)
    purpose_counts = {}
    for m in month_movements:
        p_type = m.purpose_type or "other"
        p_label = purpose_labels.get(p_type, "Other / Custom")
        purpose_counts[p_label] = purpose_counts.get(p_label, 0) + 1

    purpose_breakdown = sorted([
        {"name": k, "count": v} for k, v in purpose_counts.items()
    ], key=lambda x: -x["count"])

    client_counts = {}
    for m in month_movements:
        stops = m.get_stops_list()
        for s in stops:
            raw_client = s["client"].strip()
            if "," in raw_client:
                c_names = [c.strip() for c in raw_client.split(",") if c.strip()]
            else:
                c_names = [raw_client] if raw_client else []
            for c_name in c_names:
                client_counts[c_name] = client_counts.get(c_name, 0) + 1

    top_clients = sorted([
        {"client": k, "count": v} for k, v in client_counts.items()
    ], key=lambda x: -x["count"])[:10]

    per_emp_map = {}
    for m in month_movements:
        if not m.employee.department:
            continue
        # Count primary employee
        emp_id = m.employee_id
        if emp_id not in per_emp_map:
            per_emp_map[emp_id] = {
                "name": m.employee.get_full_name() or m.employee.username,
                "total_visits": 0,
                "completed_visits": 0,
            }
        per_emp_map[emp_id]["total_visits"] += 1
        if m.in_time is not None:
            per_emp_map[emp_id]["completed_visits"] += 1

        # Count each assistant as well
        for asst in m.assistant_links.all():
            if not asst.employee.department:
                continue
            asst_id = asst.employee_id
            if asst_id not in per_emp_map:
                per_emp_map[asst_id] = {
                    "name": asst.employee.get_full_name() or asst.employee.username,
                    "total_visits": 0,
                    "completed_visits": 0,
                }
            per_emp_map[asst_id]["total_visits"] += 1
            if asst.in_time is not None:
                per_emp_map[asst_id]["completed_visits"] += 1

    employee_movement_stats = sorted([
        {
            "name": data["name"],
            "total_visits": data["total_visits"],
            "completed_visits": data["completed_visits"],
        }
        for data in per_emp_map.values()
    ], key=lambda x: -x["total_visits"])

    total_month_visits = len(month_movements)

    if bs_month == 1:
        mov_prev_month, mov_prev_year = 12, bs_year - 1
    else:
        mov_prev_month, mov_prev_year = bs_month - 1, bs_year

    if bs_month == 12:
        mov_next_month, mov_next_year = 1, bs_year + 1
    else:
        mov_next_month, mov_next_year = bs_month + 1, bs_year

    return {
        "movement_monthly_trend": movement_monthly_trend,
        "purpose_breakdown": purpose_breakdown,
        "top_clients": top_clients,
        "employee_movement_stats": employee_movement_stats,
        "total_month_visits": total_month_visits,
        "movement_bs_year": bs_year,
        "movement_bs_month": bs_month,
        "movement_bs_month_name": bs_month_name(bs_month),
        "mov_prev_month": mov_prev_month,
        "mov_prev_year": mov_prev_year,
        "mov_next_month": mov_next_month,
        "mov_next_year": mov_next_year,
    }


def _get_attendance_reports_data(bs_year, bs_month):
    from leaves.bs_convert import _BS, bs_to_ad, bs_month_name, ad_to_bs
    from datetime import time, timedelta
    from leaves.attendance_utils import get_monthly_attendance_summary

    today = date.today()
    total_bs_days = _BS.get(bs_year, [30] * 12)[bs_month - 1]
    month_start_ad = bs_to_ad(bs_year, bs_month, 1)
    month_end_ad = bs_to_ad(bs_year, bs_month, total_bs_days)

    active_employees = list(
        User.objects.filter(is_active=True)
        .exclude(department__isnull=True)
        .exclude(department="")
        .order_by("department", "first_name", "username")
    )

    from leaves.models import PublicHoliday, HolidayWorkRequest
    from django.db.models import Count
    month_holidays = list(
        PublicHoliday.objects.filter(date__range=(month_start_ad, month_end_ad))
    )
    month_holiday_dates = set(h.date for h in month_holidays)

    month_days = total_bs_days
    month_saturdays = 0
    month_working_days = 0
    elapsed_working_days = 0
    curr = month_start_ad
    while curr <= month_end_ad:
        if curr.weekday() == 5:
            month_saturdays += 1
        elif curr not in month_holiday_dates:
            month_working_days += 1
            if curr <= today:
                elapsed_working_days += 1
        curr += timedelta(days=1)

    if today > month_end_ad:
        elapsed_working_days = month_working_days
    elif today < month_start_ad:
        elapsed_working_days = 0

    is_current_month = (month_start_ad <= today <= month_end_ad)
    month_holidays_count = len(month_holiday_dates)
    active_employee_count = len(active_employees)

    holiday_work_counts = dict(
        HolidayWorkRequest.objects.filter(
            date__range=(month_start_ad, month_end_ad),
            status="approved"
        ).values("employee_id").annotate(c=Count("id")).values_list("employee_id", "c")
    )

    employee_att_stats = []
    dept_map = {}

    total_team_present = 0
    total_team_late = 0
    total_team_work_hours = 0.0
    total_team_ot_hours = 0.0
    total_team_leaves = 0
    total_team_absent = 0
    total_team_missing = 0

    status_counts = {
        "Present": 0,
        "Late Arrival": 0,
        "On Leave": 0,
        "Absent": 0,
        "Regularized": 0,
        "Holiday Work": 0,
    }

    for emp in active_employees:
        summary = get_monthly_attendance_summary(emp, month_start_ad, month_end_ad)

        missing_count = sum(
            1 for day_sum in summary["days"].values()
            if (day_sum.get("has_missing_in") or day_sum.get("has_missing_out")) and day_sum.get("date") <= today
        )

        emp_name = emp.get_full_name() or emp.username
        dept_name = emp.department or "General / Unassigned"

        emp_holidays = set(h.date for h in month_holidays if h.applies_to(emp))
        working_days = 0
        curr = month_start_ad
        while curr <= month_end_ad:
            if curr.weekday() != 5 and curr not in emp_holidays:
                working_days += 1
            curr += timedelta(days=1)

        emp_stat = {
            "id": emp.id,
            "name": emp_name,
            "department": dept_name,
            "total_working_days": working_days,
            "present_days": summary["total_present"],
            "late_count": summary["total_late"],
            "work_hours": summary["total_work_hours"],
            "avg_hours": summary["avg_daily_hours"],
            "overtime_hours": summary["total_overtime_hours"],
            "leaves": summary["total_leaves"],
            "absences": summary["total_absent"],
            "missing_punches": missing_count,
            "holiday_work": holiday_work_counts.get(emp.id, 0),
        }
        employee_att_stats.append(emp_stat)

        if dept_name not in dept_map:
            dept_map[dept_name] = {
                "name": dept_name,
                "headcount": 0,
                "present_days": 0,
                "late_count": 0,
                "work_hours": 0.0,
                "overtime_hours": 0.0,
                "leaves": 0,
                "absences": 0,
            }
        d = dept_map[dept_name]
        d["headcount"] += 1
        d["present_days"] += summary["total_present"]
        d["late_count"] += summary["total_late"]
        d["work_hours"] += summary["total_work_hours"]
        d["overtime_hours"] += summary["total_overtime_hours"]
        d["leaves"] += summary["total_leaves"]
        d["absences"] += summary["total_absent"]

        total_team_present += summary["total_present"]
        total_team_late += summary["total_late"]
        total_team_work_hours += summary["total_work_hours"]
        total_team_ot_hours += summary["total_overtime_hours"]
        total_team_leaves += summary["total_leaves"]
        total_team_absent += summary["total_absent"]
        total_team_missing += missing_count

        for day_sum in summary["days"].values():
            if day_sum.get("date") <= today:
                st = day_sum.get("status")
                if st in ("present", "short_hours"):
                    status_counts["Present"] += 1
                elif st == "late":
                    status_counts["Late Arrival"] += 1
                elif st == "on_leave":
                    status_counts["On Leave"] += 1
                elif st == "absent":
                    status_counts["Absent"] += 1
                elif st == "regularized":
                    status_counts["Regularized"] += 1
                elif st == "holiday_work":
                    status_counts["Holiday Work"] += 1

    dept_attendance_summary = []
    for d in dept_map.values():
        avg_h = round(d["work_hours"] / d["present_days"], 1) if d["present_days"] > 0 else 0.0
        dept_attendance_summary.append({
            "name": d["name"],
            "headcount": d["headcount"],
            "present_days": d["present_days"],
            "late_count": d["late_count"],
            "work_hours": round(d["work_hours"], 1),
            "overtime_hours": round(d["overtime_hours"], 1),
            "avg_hours": avg_h,
            "leaves": d["leaves"],
            "absences": d["absences"],
        })
    dept_attendance_summary.sort(key=lambda x: -x["present_days"])

    employee_att_stats.sort(key=lambda x: x["name"].lower())

    total_team_work_hours = round(total_team_work_hours, 1)
    total_team_ot_hours = round(total_team_ot_hours, 1)

    avg_present_days_per_emp = (
        round(total_team_present / active_employee_count, 1) if active_employee_count else 0.0
    )
    team_avg_daily_hours = (
        round(total_team_work_hours / total_team_present, 1) if total_team_present else 0.0
    )

    bench_days = (
        elapsed_working_days if is_current_month else (month_working_days if today > month_end_ad else 0)
    )
    expected_person_days = bench_days * active_employee_count
    if expected_person_days > 0:
        team_attendance_rate = round(min(100.0, (total_team_present / expected_person_days) * 100), 1)
    else:
        team_attendance_rate = 0.0

    # 12-month BS attendance trend
    monthly_present_counts = {m: 0 for m in range(1, 13)}
    try:
        y_start_ad = bs_to_ad(bs_year, 1, 1)
        y_end_ad = bs_to_ad(bs_year, 12, _BS.get(bs_year, [30] * 12)[11])
        tz = timezone.get_current_timezone()
        dt_y_start = timezone.make_aware(datetime.combine(y_start_ad, time.min), tz)
        dt_y_end = timezone.make_aware(datetime.combine(y_end_ad, time.max), tz)

        emp_punch_dates = (
            AttendanceLog.objects.filter(timestamp__range=(dt_y_start, dt_y_end))
            .values_list("employee_id", "timestamp")
        )
        seen_emp_days = set()
        for emp_id, ts in emp_punch_dates:
            local_dt = timezone.localtime(ts).date()
            if (emp_id, local_dt) not in seen_emp_days:
                seen_emp_days.add((emp_id, local_dt))
                try:
                    by, bm, _ = ad_to_bs(local_dt)
                    if by == bs_year and 1 <= bm <= 12:
                        monthly_present_counts[bm] += 1
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"Error computing yearly attendance trend: {e}")

    max_presents = max(monthly_present_counts.values()) or 1
    today_bs_y, today_bs_m, _ = ad_to_bs(today)

    attendance_monthly_trend = [{
        "label": bs_month_name(m)[:3],
        "month_num": m,
        "count": monthly_present_counts[m],
        "bar_height": round((monthly_present_counts[m] / max_presents) * 100),
        "is_current": m == bs_month,
        "is_future": (bs_year > today_bs_y) or (bs_year == today_bs_y and m > today_bs_m),
    } for m in range(1, 13)]

    total_status_days = sum(status_counts.values()) or 1
    att_status_distribution = [
        {
            "name": k,
            "count": v,
            "percentage": round((v / total_status_days) * 100, 1),
        }
        for k, v in status_counts.items() if v > 0
    ]
    att_status_distribution.sort(key=lambda x: -x["count"])

    if bs_month == 1:
        att_prev_month, att_prev_year = 12, bs_year - 1
    else:
        att_prev_month, att_prev_year = bs_month - 1, bs_year

    if bs_month == 12:
        att_next_month, att_next_year = 1, bs_year + 1
    else:
        att_next_month, att_next_year = bs_month + 1, bs_year

    return {
        "att_bs_year": bs_year,
        "att_bs_month": bs_month,
        "att_bs_month_name": bs_month_name(bs_month),
        "att_prev_month": att_prev_month,
        "att_prev_year": att_prev_year,
        "att_next_month": att_next_month,
        "att_next_year": att_next_year,
        "total_team_present": total_team_present,
        "total_team_late": total_team_late,
        "total_team_work_hours": total_team_work_hours,
        "total_team_ot_hours": total_team_ot_hours,
        "total_team_leaves": total_team_leaves,
        "total_team_absent": total_team_absent,
        "total_team_missing": total_team_missing,
        "month_days": month_days,
        "month_working_days": month_working_days,
        "month_saturdays": month_saturdays,
        "month_holidays_count": month_holidays_count,
        "elapsed_working_days": elapsed_working_days,
        "is_current_month": is_current_month,
        "active_employee_count": active_employee_count,
        "avg_present_days_per_emp": avg_present_days_per_emp,
        "team_attendance_rate": team_attendance_rate,
        "team_avg_daily_hours": team_avg_daily_hours,
        "dept_attendance_summary": dept_attendance_summary,
        "employee_att_stats": employee_att_stats,
        "attendance_monthly_trend": attendance_monthly_trend,
        "att_status_distribution": att_status_distribution,
    }


@login_required
def attendance_reports_api(request):
    is_staff_movement_admin = _is_proxy_logger(request.user)
    if not (request.user.has_management_access or is_staff_movement_admin):
        raise PermissionDenied("You don't have permission to view attendance stats.")

    today = date.today()
    from leaves.bs_convert import ad_to_bs
    bs_y_today, bs_m_today, _ = ad_to_bs(today)

    try:
        att_month = int(request.GET.get("att_month", bs_m_today))
        if att_month < 1 or att_month > 12:
            att_month = bs_m_today
    except ValueError:
        att_month = bs_m_today

    try:
        att_year = int(request.GET.get("att_year", bs_y_today))
    except ValueError:
        att_year = bs_y_today

    att_data = _get_attendance_reports_data(att_year, att_month)
    return JsonResponse(att_data)


@login_required
def movement_stats_api(request):
    is_staff_movement_admin = _is_proxy_logger(request.user)
    if not (request.user.has_management_access or is_staff_movement_admin):
        raise PermissionDenied("You don't have permission to view staff movement stats.")

    today = date.today()
    from leaves.bs_convert import ad_to_bs
    bs_y_today, bs_m_today, _ = ad_to_bs(today)

    try:
        mov_month = int(request.GET.get("mov_month", bs_m_today))
        if mov_month < 1 or mov_month > 12:
            mov_month = bs_m_today
    except ValueError:
        mov_month = bs_m_today

    try:
        mov_year = int(request.GET.get("mov_year", bs_y_today))
    except ValueError:
        mov_year = bs_y_today

    mov_data = _get_staff_movement_reports_data(mov_year, mov_month)
    return JsonResponse(mov_data)


@login_required
def reports(request):
    is_staff_movement_admin = _is_proxy_logger(request.user)
    can_view_leave_reports = request.user.has_management_access
    can_view_attendance_reports = request.user.has_management_access or is_staff_movement_admin
    can_view_movement_reports = can_view_leave_reports or is_staff_movement_admin

    if not (can_view_leave_reports or can_view_movement_reports or can_view_attendance_reports):
        raise PermissionDenied("You don't have permission to access reports.")

    active_tab = request.GET.get("tab")
    if not active_tab:
        active_tab = "leave" if can_view_leave_reports else "movement"
    elif active_tab == "leave" and not can_view_leave_reports:
        active_tab = "movement"
    elif active_tab == "attendance" and not can_view_attendance_reports:
        active_tab = "movement"
    elif active_tab not in ("leave", "movement", "attendance"):
        active_tab = "leave" if can_view_leave_reports else "movement"

    today = date.today()
    from leaves.bs_convert import ad_to_bs
    bs_y_today, bs_m_today, _ = ad_to_bs(today)

    # ── Leave tab ──────────────────────────────────────────────────────────
    if active_tab == "leave":
        department_usage, leave_type_breakdown, monthly_trend, bs_year = _get_reports_data()
        comp_off_monthly_trend, comp_off_by_employee, total_comp_off_days = _get_comp_off_data()

        try:
            stats_bs_month = int(request.GET.get("stats_month", bs_m_today))
            if stats_bs_month < 1 or stats_bs_month > 12:
                stats_bs_month = bs_m_today
        except ValueError:
            stats_bs_month = bs_m_today

        try:
            stats_bs_year = int(request.GET.get("stats_year", bs_y_today))
        except ValueError:
            stats_bs_year = bs_y_today

        stats_data = _get_monthly_employee_leave_stats(stats_bs_year, stats_bs_month)

        comp_off_filter = request.GET.get("comp_off", "unpaid")
        comp_off_qs = (
            HolidayWorkRequest.objects.filter(status="approved")
            .exclude(employee__department__isnull=True)
            .exclude(employee__department="")
            .select_related("employee")
            .order_by("-date")
        )
        if comp_off_filter == "unpaid":
            comp_off_qs = comp_off_qs.filter(comp_off_paid=False)
        elif comp_off_filter == "paid":
            comp_off_qs = comp_off_qs.filter(comp_off_paid=True)

        comp_off_records = [{
            "id": h.id,
            "employee_name": h.employee.get_full_name() or h.employee.username,
            "date": h.date,
            "date_bs": h.date_bs,
            "comp_off_days": 2,
            "paid": h.comp_off_paid,
            "paid_at": h.comp_off_paid_at,
        } for h in comp_off_qs]

        ctx = {
            "active_tab": active_tab,
            "can_view_leave_reports": can_view_leave_reports,
            "can_view_attendance_reports": can_view_attendance_reports,
            "can_view_movement_reports": can_view_movement_reports,
            "department_usage": department_usage,
            "leave_type_breakdown": leave_type_breakdown,
            "monthly_trend": monthly_trend,
            "bs_year": bs_year,
            "comp_off_monthly_trend": comp_off_monthly_trend,
            "comp_off_by_employee": comp_off_by_employee,
            "comp_off_records": comp_off_records,
            "comp_off_filter": comp_off_filter,
            "total_comp_off_days": total_comp_off_days,
        }
        ctx.update(stats_data)
        return render(request, "leaves/reports.html", ctx)

    # ── Attendance tab ─────────────────────────────────────────────────────
    if active_tab == "attendance":
        try:
            att_bs_month = int(request.GET.get("att_month", bs_m_today))
            if att_bs_month < 1 or att_bs_month > 12:
                att_bs_month = bs_m_today
        except ValueError:
            att_bs_month = bs_m_today

        try:
            att_bs_year = int(request.GET.get("att_year", bs_y_today))
        except ValueError:
            att_bs_year = bs_y_today

        attendance_reports_data = _get_attendance_reports_data(att_bs_year, att_bs_month)

        ctx = {
            "active_tab": active_tab,
            "can_view_leave_reports": can_view_leave_reports,
            "can_view_attendance_reports": can_view_attendance_reports,
            "can_view_movement_reports": can_view_movement_reports,
            # Attendance data
            "att_bs_year": att_bs_year,
            "att_bs_month": att_bs_month,
        }
        ctx.update(attendance_reports_data)
        return render(request, "leaves/reports.html", ctx)

    # ── Movement tab (default fallback) ───────────────────────────────────
    try:
        mov_bs_month = int(request.GET.get("mov_month", bs_m_today))
        if mov_bs_month < 1 or mov_bs_month > 12:
            mov_bs_month = bs_m_today
    except ValueError:
        mov_bs_month = bs_m_today

    try:
        mov_bs_year = int(request.GET.get("mov_year", bs_y_today))
    except ValueError:
        mov_bs_year = bs_y_today

    movement_reports_data = _get_staff_movement_reports_data(mov_bs_year, mov_bs_month)

    ctx = {
        "active_tab": active_tab,
        "can_view_leave_reports": can_view_leave_reports,
        "can_view_attendance_reports": can_view_attendance_reports,
        "can_view_movement_reports": can_view_movement_reports,
    }
    ctx.update(movement_reports_data)
    return render(request, "leaves/reports.html", ctx)


@manager_required
@require_POST
def toggle_comp_off_paid(request, id):
    holiday_work = get_object_or_404(HolidayWorkRequest, id=id, status="approved")

    if holiday_work.comp_off_paid:
        holiday_work.comp_off_paid = False
        holiday_work.comp_off_paid_at = None
        holiday_work.comp_off_paid_by = None
        msg = "marked as unpaid"
    else:
        holiday_work.comp_off_paid = True
        holiday_work.comp_off_paid_at = timezone.now()
        holiday_work.comp_off_paid_by = request.user
        msg = "marked as paid"

    holiday_work.save(update_fields=["comp_off_paid", "comp_off_paid_at", "comp_off_paid_by"])

    employee_name = holiday_work.employee.get_full_name() or holiday_work.employee.username
    messages.success(request, f"Comp-off for {employee_name} ({holiday_work.date}) {msg}.")

    filter_param = request.POST.get("comp_off_filter", "unpaid")
    return redirect(f"{reverse('reports')}?comp_off={filter_param}")


@login_required
def export_attendance_excel(request):
    """Export monthly employee attendance summary as an Excel (.xlsx) file with only requested columns."""
    is_staff_movement_admin = _is_proxy_logger(request.user)
    if not (request.user.has_management_access or is_staff_movement_admin):
        raise PermissionDenied("You don't have permission to export attendance data.")

    from leaves.bs_convert import ad_to_bs, bs_month_name
    today = date.today()
    bs_y_today, bs_m_today, _ = ad_to_bs(today)

    try:
        att_month = int(request.GET.get("att_month", bs_m_today))
        if att_month < 1 or att_month > 12:
            att_month = bs_m_today
    except ValueError:
        att_month = bs_m_today

    try:
        att_year = int(request.GET.get("att_year", bs_y_today))
    except ValueError:
        att_year = bs_y_today

    data = _get_attendance_reports_data(att_year, att_month)
    month_label = f"{bs_month_name(att_month)} {att_year}"

    from django.http import HttpResponse

    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Monthly Attendance"

        # Style helpers
        header_fill = PatternFill("solid", fgColor="1E3A5F")
        header_font = Font(bold=True, color="FFFFFF", size=11)
        thin = Side(style="thin", color="CCCCCC")
        cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)
        center = Alignment(horizontal="center", vertical="center")
        left = Alignment(horizontal="left", vertical="center")

        # Title row
        ws.merge_cells("A1:H1")
        title_cell = ws["A1"]
        title_cell.value = f"Monthly Attendance Report — {month_label}"
        title_cell.font = Font(bold=True, size=13, color="1E3A5F")
        title_cell.alignment = center
        ws.row_dimensions[1].height = 28

        # Headers requested: sn, name, total working days, present_days, absences, leaves, late_count, holiday work
        headers = [
            "SN",
            "Name",
            "Total Working Days",
            "Present Days",
            "Absences",
            "Leaves",
            "Late Count",
            "Holiday Work",
        ]
        for col_idx, header in enumerate(headers, start=1):
            cell = ws.cell(row=2, column=col_idx, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center
            cell.border = cell_border
        ws.row_dimensions[2].height = 24

        # Data rows
        alt_fill = PatternFill("solid", fgColor="F8FAFC")
        for sn, emp in enumerate(data["employee_att_stats"], start=1):
            row_idx = sn + 2
            row_fill = alt_fill if (sn % 2 == 0) else None

            values = [
                sn,
                emp["name"],
                emp.get("total_working_days", 0),
                emp.get("present_days", 0),
                emp.get("absences", 0),
                emp.get("leaves", 0),
                emp.get("late_count", 0),
                emp.get("holiday_work", 0),
            ]
            for col_idx, val in enumerate(values, start=1):
                cell = ws.cell(row=row_idx, column=col_idx, value=val)
                cell.border = cell_border
                cell.alignment = left if col_idx == 2 else center
                if row_fill:
                    cell.fill = row_fill
                # Subtle colour highlighting for notable attendance metrics
                if col_idx == 5 and val and val > 0:  # Absences
                    cell.font = Font(bold=True, color="DC2626")
                elif col_idx == 7 and val and val > 0:  # Late count
                    cell.font = Font(bold=True, color="B45309")
                elif col_idx == 8 and val and val > 0:  # Holiday work
                    cell.font = Font(bold=True, color="2563EB")
            ws.row_dimensions[row_idx].height = 20

        # Column widths
        col_widths = [8, 26, 20, 16, 14, 14, 14, 16]
        for i, w in enumerate(col_widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w

        # Freeze header
        ws.freeze_panes = "A3"

        filename = f"attendance_{att_year}_{att_month:02d}.xlsx"
        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        wb.save(response)
        return response

    except ImportError:
        # Fallback to standard library CSV if openpyxl is not installed on the server
        import csv
        filename = f"attendance_{att_year}_{att_month:02d}.csv"
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        # Add UTF-8 BOM so Excel opens text/symbols properly
        response.write('\ufeff')

        writer = csv.writer(response)
        writer.writerow([f"Monthly Attendance Report — {month_label}"])
        writer.writerow([])
        writer.writerow([
            "SN",
            "Name",
            "Total Working Days",
            "Present Days",
            "Absences",
            "Leaves",
            "Late Count",
            "Holiday Work",
        ])
        for sn, emp in enumerate(data["employee_att_stats"], start=1):
            writer.writerow([
                sn,
                emp["name"],
                emp.get("total_working_days", 0),
                emp.get("present_days", 0),
                emp.get("absences", 0),
                emp.get("leaves", 0),
                emp.get("late_count", 0),
                emp.get("holiday_work", 0),
            ])
        return response


@manager_required
def export_reports_pdf(request):
    today = date.today()
    department_usage, leave_type_breakdown, monthly_trend, bs_year = _get_reports_data(today)

    sections = [
        (
            "Department-wise Leave Usage",
            ["Department", "Employees", "Total Days", "Avg per Person"],
            [[d["name"], d["employees"], d["total_days"], d["avg_per_person"]] for d in department_usage],
        ),
        (
            "Leave Type Breakdown",
            ["Leave Type", "Requests", "Days Taken", "Pending"],
            [[lt["name"], lt["requests"], lt["days_taken"], lt["pending"]] for lt in leave_type_breakdown],
        ),
        (
            f"Monthly Leave Trend — {bs_year}",
            ["Month", "Days Taken"],
            [[m["label"], m["days"]] for m in monthly_trend],
        ),
    ]

    return _build_pdf_response(
        filename=f"leave_reports_{today.isoformat()}.pdf",
        title=f"Leave Reports & Analytics — {today.year}",
        subtitle=f"Generated on {today}",
        sections=sections,
    )


# ---------------------------------------------------------------------------
# Day requests (attendance / holiday work)
# ---------------------------------------------------------------------------

def _apply_day_request(request, model, success_msg, tab_key, label):
    if request.method == "POST":
        date_str = request.POST.get("date")
        reason = request.POST.get("reason", "").strip()
        errors = []

        req_date = None
        if not date_str:
            errors.append("Please select a date.")
        else:
            try:
                req_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                errors.append("Invalid date format.")

        if not reason:
            errors.append("Please provide a reason.")

        if errors:
            for e in errors:
                messages.error(request, e)
            return redirect(f"{reverse('apply_leave')}?tab={tab_key}")

        obj = model.objects.create(employee=request.user, date=req_date, reason=reason)
        messages.success(request, success_msg)
        send_day_request_notification_email(obj, 'requested', label)
        return redirect("my_leaves")

    return redirect(f"{reverse('apply_leave')}?tab={tab_key}")


@login_required
def apply_attendance_request(request):
    return _apply_day_request(request, AttendanceRequest, "Attendance request submitted.", "attendance", "Attendance")


@login_required
def apply_holiday_work(request):
    return _apply_day_request(request, HolidayWorkRequest, "Holiday work request submitted.", "holiday", "Holiday Work")


_DAY_REQUEST_MODELS = {
    'attendance': AttendanceRequest,
    'holiday_work': HolidayWorkRequest,
}

_DAY_REQUEST_LABELS = {
    'attendance': "Attendance",
    'holiday_work': "Holiday Work",
}

_VALID_DAY_REQUEST_DECISIONS = {'approved', 'rejected'}

_DAY_REQUEST_TAB_KEYS = {
    'attendance': "attendance",
    'holiday_work': "holiday",
}


@manager_or_proxy_required
@require_POST
def decide_day_request(request, request_type, id, decision):
    default_tab = _DAY_REQUEST_TAB_KEYS.get(request_type, "leave")
    tab = request.POST.get("tab", default_tab)
    next_url = request.POST.get("next", "")
    redirect_url = next_url if next_url else f"{reverse('approvals')}?tab={tab}"

    model = _DAY_REQUEST_MODELS.get(request_type)
    if model is None:
        messages.error(request, "Invalid request type.")
        return redirect(redirect_url)

    if decision not in _VALID_DAY_REQUEST_DECISIONS:
        messages.error(request, "Invalid decision.")
        return redirect(redirect_url)

    # FIX: wrap in transaction + select_for_update to prevent double-decision
    with transaction.atomic():
        obj = get_object_or_404(model.objects.select_for_update(), id=id, status="pending")
        obj.status = decision
        obj.decided_at = timezone.now()
        obj.decision_note = request.POST.get("note", "").strip()
        obj.save(update_fields=["status", "decided_at", "decision_note"])

    label = _DAY_REQUEST_LABELS.get(request_type, request_type.replace('_', ' ').title())
    messages.success(request, f"{label} request {decision}.")
    send_day_request_notification_email(obj, decision, label)

    return redirect(redirect_url)


@login_required
def apply_field_work(request):
    is_proxy = _is_proxy_logger(request.user)
    if request.user.role == 'ceo' or (not request.user.has_management_access and not is_proxy):
        raise PermissionDenied("Field work management is reserved for Managers.")

    active_employees = list(User.objects.filter(is_active=True).exclude(role="ceo").order_by("first_name", "username"))

    if request.method == "POST":
        errors = []
        from_str = request.POST.get("start_date", "").strip()
        to_str = request.POST.get("end_date", "").strip()
        location = request.POST.get("location", "").strip()
        reason = request.POST.get("reason", "").strip()
        selected_emp_ids = request.POST.getlist("employee_ids")

        if not from_str:
            errors.append("Start date is required.")
        if not to_str:
            to_str = from_str  # single-day fallback

        from_date = None
        to_date = None
        if from_str:
            try:
                from_date = datetime.strptime(from_str, "%Y-%m-%d").date()
            except ValueError:
                errors.append("Invalid start date format.")
        if to_str:
            try:
                to_date = datetime.strptime(to_str, "%Y-%m-%d").date()
            except ValueError:
                errors.append("Invalid end date format.")

        if from_date and to_date and to_date < from_date:
            errors.append("End date cannot be earlier than start date.")

        if not selected_emp_ids:
            errors.append("Please select at least one staff member.")
            target_users = []
        else:
            target_users = list(User.objects.filter(id__in=selected_emp_ids, is_active=True))
            if not target_users:
                errors.append("No valid staff members selected.")

        if errors:
            for e in errors:
                messages.error(request, e)
        else:
            created_count = 0
            with transaction.atomic():
                for emp in target_users:
                    FieldWorkRequest.objects.create(
                        employee=emp,
                        start_date=from_date,
                        end_date=to_date,
                        location=location,
                        reason=reason or (f"Field work at {location}" if location else "Field work"),
                        status="approved",
                        decided_at=timezone.now(),
                        decision_note="Assigned by proxy logger" if is_proxy and not request.user.has_management_access else "Assigned by manager",
                    )
                    created_count += 1

            messages.success(request, f"Field work successfully logged and approved for {created_count} employee(s).")
            return redirect("apply_field_work")

    all_recent_field_works = FieldWorkRequest.objects.all().select_related("employee").order_by("-created_at")[:35]

    return render(request, "leaves/apply_field_work.html", {
        "is_manager": True,
        "employees": active_employees,
        "all_recent_field_works": all_recent_field_works,
        "today": date.today(),
    })


@login_required
@require_POST
def cancel_field_work(request, id):
    is_proxy = _is_proxy_logger(request.user)
    if request.user.role == 'ceo' or (not request.user.has_management_access and not is_proxy):
        raise PermissionDenied("Field work management is reserved for Managers.")

    with transaction.atomic():
        fw = get_object_or_404(FieldWorkRequest.objects.select_for_update(), id=id)
        if fw.status in ("pending", "approved"):
            fw.status = "cancelled"
            fw.save(update_fields=["status"])
            messages.success(request, "Field work entry cancelled.")
        else:
            messages.error(request, "This field work entry cannot be cancelled.")

    return redirect(request.META.get("HTTP_REFERER", "apply_field_work"))


# ---------------------------------------------------------------------------
# Employee detail & PDF exports
# ---------------------------------------------------------------------------

@manager_required
def employee_detail(request, employee_id):
    from accounts.models import User

    employee = get_object_or_404(User, id=employee_id)
    today = date.today()

    balance = LeaveBalance.objects.filter(employee=employee).first()

    leave_history = (
        LeaveRequest.objects.filter(employee=employee)
        .select_related("leave_type")
        .order_by("-start_date")
    )
    attendance_history = AttendanceRequest.objects.filter(employee=employee).order_by("-date")
    holiday_work_history = HolidayWorkRequest.objects.filter(employee=employee).order_by("-date")

    current_leave = leave_history.filter(
        status="approved", start_date__lte=today, end_date__gte=today,
    ).first()

    fiscal_start = get_fiscal_year_start(today)
    fy_leaves = leave_history.filter(status="approved", start_date__gte=fiscal_start)
    type_breakdown = {}
    for l in fy_leaves:
        type_breakdown[l.leave_type.name] = type_breakdown.get(l.leave_type.name, 0) + l.days

    context = {
        "employee": employee,
        "balance": balance,
        "current_leave": current_leave,
        "leave_history": leave_history,
        "attendance_history": attendance_history,
        "holiday_work_history": holiday_work_history,
        "type_breakdown": type_breakdown,
        "rejected_count": leave_history.filter(status="rejected").count(),
        "cancelled_count": leave_history.filter(status="cancelled").count(),
    }
    return render(request, "leaves/employee_detail.html", context)


@manager_required
def export_employee_pdf(request, employee_id):
    from accounts.models import User

    today = date.today()
    employee = get_object_or_404(User, id=employee_id)

    leave_history = (
        LeaveRequest.objects.filter(employee=employee)
        .select_related("leave_type")
        .order_by("-start_date")
    )
    attendance_history = AttendanceRequest.objects.filter(employee=employee).order_by("-date")
    holiday_work_history = HolidayWorkRequest.objects.filter(employee=employee).order_by("-date")

    sections = [
        (
            "Leave Requests",
            ["Type", "From", "To", "Days", "Status", "Reason", "Decision Note", "Applied On"],
            [
                [
                    l.leave_type.name, l.start_date, l.end_date, l.days,
                    l.get_status_display(), l.reason,
                    l.decision_note or "", l.created_at.strftime("%Y-%m-%d"),
                ]
                for l in leave_history
            ],
        ),
        (
            "Attendance Requests",
            ["Date", "Status", "Reason", "Decision Note"],
            [
                [a.date, a.get_status_display(), a.reason, a.decision_note or ""]
                for a in attendance_history
            ],
        ),
        (
            "Holiday Work Requests",
            ["Date", "Status", "Reason", "Decision Note"],
            [
                [h.date, h.get_status_display(), h.reason, h.decision_note or ""]
                for h in holiday_work_history
            ],
        ),
    ]

    filename = f"leave_history_{employee.username}_{today.isoformat()}.pdf"
    return _build_pdf_response(
        filename=filename,
        title=f"Leave History — {employee.get_full_name() or employee.username}",
        subtitle=f"Exported on {today}",
        sections=sections,
    )


@login_required
def export_leave_pdf(request, id):
    leave = get_object_or_404(
        LeaveRequest.objects.select_related("leave_type", "employee"),
        id=id, employee=request.user, status="approved",
    )

    buffer = _build_single_leave_pdf(leave)
    filename = f"leave_request_{leave.employee.username}_{leave.id:03d}.pdf"
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _build_single_day_request_pdf(day_request, request_type_label):
    """Single-page PDF for one approved AttendanceRequest or
    HolidayWorkRequest, matching the paper Leave Request Form layout.
    Signature lines are left blank for physical signing after printing.
    """
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        topMargin=0.7 * inch,
        bottomMargin=0.7 * inch,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
    )

    s = _paper_form_styles()
    employee = day_request.employee

    elements = [Paragraph(f"{request_type_label} Request Form", s["title"])]

    request_type_text = "Attendance Request" if request_type_label == "Attendance" else "Holiday Work"

    elements.append(Paragraph("Employee information:", s["section"]))
    elements.append(_form_section_box([
        f"<b>Name:</b> {employee.get_full_name() or employee.username}",
        f"<b>Department:</b> {employee.department or '—'}"
        f"&nbsp;&nbsp;&nbsp;&nbsp;<b>Position:</b> {employee.position or '—'}",
        f"<b>Request Type:</b> {request_type_text}",
        f"<b>Date:</b> {ad_to_bs_display(day_request.date)}",
    ], s["label"]))
    elements.append(Spacer(1, 14))

    elements.append(Paragraph("Remarks:", s["section"]))
    elements.append(_form_section_box([day_request.reason or "—"], s["label"]))
    elements.append(Spacer(1, 10))

    _paper_form_disclaimer_and_signatures(elements, s)

    doc.build(elements)
    buffer.seek(0)
    return buffer


@login_required
def export_attendance_request_pdf(request, id):
    day_request = get_object_or_404(
        AttendanceRequest, id=id, employee=request.user, status="approved",
    )
    buffer = _build_single_day_request_pdf(day_request, "Attendance")
    filename = f"attendance_request_{day_request.employee.username}_{day_request.id:03d}.pdf"
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def export_holiday_work_request_pdf(request, id):
    day_request = get_object_or_404(
        HolidayWorkRequest, id=id, employee=request.user, status="approved",
    )
    buffer = _build_single_day_request_pdf(day_request, "Holiday Work")
    filename = f"holiday_work_request_{day_request.employee.username}_{day_request.id:03d}.pdf"
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


from leaves.movement_constants import (
    get_amc_clients,
    get_movement_options_context,
)


def _get_client_suggestions():
    amc_clients = get_amc_clients()
    clients = set(amc_clients)
    for name in StaffMovementStop.objects.values_list("client", flat=True):
        if name and name.strip():
            clients.add(name.strip())
    for name in StaffMovement.objects.values_list("client", flat=True):
        if name:
            for part in name.split(","):
                part_clean = part.strip()
                if part_clean:
                    clients.add(part_clean)
    amc_set = set(amc_clients)
    other_clients = sorted([c for c in clients if c not in amc_set])
    return amc_clients + other_clients


@login_required
def staff_movement(request):
    from accounts.utils import get_view_mode, exclude_staff_movement_ineligible
    from accounts.models import User
    from django.conf import settings
    from django.db.models import Q
    from leaves.models import StaffMovementDepartmentWork

    today = date.today()
    is_manager = get_view_mode(request) == 'manager' and request.user.has_management_access
    existing_clients = _get_client_suggestions()

    if is_manager:
        filter_date = request.GET.get("date")
        filter_date_from = request.GET.get("date_from")
        filter_date_to = request.GET.get("date_to")
        filter_employee_id = request.GET.get("employee")
        filter_client = request.GET.get("client", "").strip()
        show_all = request.GET.get("all") == "1"

        movements = StaffMovement.objects.all().select_related(
            "employee", "logged_by"
        ).prefetch_related("assistant_links__employee", "stops__department_works")

        if not filter_date and not filter_date_from and not filter_date_to and not show_all and not filter_employee_id and not filter_client:
            filter_date_from = today.strftime("%Y-%m-%d")
            filter_date_to = today.strftime("%Y-%m-%d")

        from leaves.bs_convert import ad_to_bs_display

        filter_date_obj = None
        filter_date_bs = ""
        if filter_date:
            try:
                filter_date_obj = datetime.strptime(filter_date, "%Y-%m-%d").date()
                movements = movements.filter(date=filter_date_obj)
                filter_date_bs = ad_to_bs_display(filter_date_obj)
            except ValueError:
                pass

        filter_date_from_obj = None
        filter_date_from_bs = ""
        if filter_date_from:
            try:
                filter_date_from_obj = datetime.strptime(filter_date_from, "%Y-%m-%d").date()
                movements = movements.filter(date__gte=filter_date_from_obj)
                filter_date_from_bs = ad_to_bs_display(filter_date_from_obj)
            except ValueError:
                pass

        filter_date_to_obj = None
        filter_date_to_bs = ""
        if filter_date_to:
            try:
                filter_date_to_obj = datetime.strptime(filter_date_to, "%Y-%m-%d").date()
                movements = movements.filter(date__lte=filter_date_to_obj)
                filter_date_to_bs = ad_to_bs_display(filter_date_to_obj)
            except ValueError:
                pass

        if filter_employee_id:
            try:
                filter_employee_id = int(filter_employee_id)
                movements = movements.filter(
                    Q(employee_id=filter_employee_id) | Q(assistants__id=filter_employee_id)
                ).distinct()
            except ValueError:
                filter_employee_id = None

        if filter_client:
            client_terms = [c.strip() for c in filter_client.split(",") if c.strip()]
            if client_terms:
                client_q = Q()
                for term in client_terms:
                    client_q |= Q(client__icontains=term) | Q(stops__client__icontains=term)
                movements = movements.filter(client_q).distinct()

        filter_purpose = request.GET.get("purpose", "").strip().lower()
        if filter_purpose == "main":
            movements = movements.filter(
                Q(purpose_type__in=["amc", "repair"]) | Q(stops__purpose_type__in=["amc", "repair"])
            ).distinct()
        elif filter_purpose in dict(StaffMovement.PURPOSE_CHOICES):
            movements = movements.filter(
                Q(purpose_type=filter_purpose) | Q(stops__purpose_type=filter_purpose)
            ).distinct()

        movements_list = list(movements)
        client_terms_lower = [c.strip().lower() for c in filter_client.split(",") if c.strip()] if filter_client else []
        for m in movements_list:
            stops = list(m.stops.all())
            # Backfill stop-level in_time from parent movement for legacy records
            if m.in_time:
                for s in stops:
                    if s.in_time is None:
                        s.in_time = m.in_time
            if client_terms_lower and stops:
                m.matching_stops = [s for s in stops if any(term in s.client.lower() for term in client_terms_lower)]
                matching_notes = [f"[{s.client}]: {s.completion_notes}" if len(m.matching_stops) > 1 else s.completion_notes for s in m.matching_stops if s.completion_notes]
                m.filtered_completion_notes = " ".join(matching_notes) if matching_notes else ""
                matching_purposes = [f"[{s.client}]: {s.purpose}" if len(m.matching_stops) > 1 else s.purpose for s in m.matching_stops if s.purpose]
                m.filtered_purpose = " ".join(matching_purposes) if matching_purposes else (m.purpose or "")
            else:
                m.matching_stops = stops
                m.filtered_completion_notes = m.completion_notes or ""
                m.filtered_purpose = m.purpose or ""

        employees = exclude_staff_movement_ineligible(
            User.objects.exclude(role="ceo")
        ).order_by("first_name", "username")

        return render(request, "leaves/staff_movement.html", {
            "movements": movements_list,
            "employees": employees,
            "existing_clients": existing_clients,
            **get_movement_options_context(),
            "purpose_choices": StaffMovement.PURPOSE_CHOICES,
            "filter_date": filter_date,
            "filter_date_obj": filter_date_obj,
            "filter_date_bs": filter_date_bs,
            "filter_date_from": filter_date_from,
            "filter_date_from_obj": filter_date_from_obj,
            "filter_date_from_bs": filter_date_from_bs,
            "filter_date_to": filter_date_to,
            "filter_date_to_obj": filter_date_to_obj,
            "filter_date_to_bs": filter_date_to_bs,
            "filter_employee_id": filter_employee_id,
            "filter_client": filter_client,
            "filter_purpose": filter_purpose,
            "show_all": show_all,
            "is_manager": True,
        })
    else:
        other_employees = exclude_staff_movement_ineligible(
            User.objects.exclude(id=request.user.id).exclude(role="ceo")
        ).order_by("first_name", "username")

        is_staff_movement_admin = request.user.username in getattr(settings, "STAFF_MOVEMENT_PROXY_LOGGER_USERNAMES", [])
        can_log_on_behalf = is_staff_movement_admin
        proxy_employees = (
            exclude_staff_movement_ineligible(
                User.objects.exclude(role="ceo").exclude(pk=request.user.pk)
            ).order_by("first_name", "username")
            if can_log_on_behalf
            else None
        )

        if request.method == "POST":
            date_str = request.POST.get("date")
            client_str = request.POST.get("client", "").strip()
            work_done_for_str = request.POST.get("work_done_for", "").strip()
            stop_clients = [c.strip() for c in request.POST.getlist("stop_client") if c.strip()]
            stop_out_times = request.POST.getlist("stop_out_time")
            stop_contacts = [w.strip() for w in request.POST.getlist("stop_work_done_for")]
            stop_purposes = [p.strip() for p in request.POST.getlist("stop_purpose")]
            stop_purpose_types = [pt.strip() for pt in request.POST.getlist("stop_purpose_type")]
            in_time_str = request.POST.get("in_time")
            purpose_type = request.POST.get("purpose_type", "").strip()
            purpose = request.POST.get("purpose", "").strip()
            assistant_ids = request.POST.getlist("assistants")
            on_behalf_of_id = request.POST.get("on_behalf_of", "").strip()

            out_time = datetime.now().time()
            errors = []

            if not date_str:
                errors.append("Please select a date.")
            if not client_str and not stop_clients:
                errors.append("Please specify at least one client / destination.")
            if in_time_str:
                errors.append("Return time must be filled in after the movement is logged.")
            if purpose_type and purpose_type not in dict(StaffMovement.PURPOSE_CHOICES):
                errors.append("Please select a valid purpose.")

            # Parse and validate per-stop data
            parsed_stops = []
            if stop_clients:
                amc_clients_set = set(get_amc_clients())
                for idx, cname in enumerate(stop_clients):
                    s_out_str = stop_out_times[idx].strip() if idx < len(stop_out_times) else ""
                    s_contact = stop_contacts[idx].strip() if idx < len(stop_contacts) else ""
                    s_purp = stop_purposes[idx].strip() if idx < len(stop_purposes) else ""
                    s_ptype = stop_purpose_types[idx].strip() if idx < len(stop_purpose_types) else ""
                    if not s_ptype or s_ptype not in dict(StaffMovement.PURPOSE_CHOICES):
                        s_ptype = "amc" if ("amc" in cname.lower() or cname in amc_clients_set) else "repair"

                    # Service checkboxes per stop
                    s_svcs = request.POST.getlist(f"stop_services_{idx}") or request.POST.getlist(f"stop_services_{idx}[]")

                    parsed_s_out = None
                    if s_out_str:
                        try:
                            parsed_s_out = datetime.strptime(s_out_str, "%H:%M").time()
                        except ValueError:
                            try:
                                parsed_s_out = datetime.strptime(s_out_str, "%H:%M:%S").time()
                            except ValueError:
                                errors.append(f"Invalid Out Time format for stop #{idx+1}: {cname}.")
                    else:
                        parsed_s_out = out_time or datetime.now().time()

                    parsed_stops.append({
                        "order": idx + 1,
                        "client": cname,
                        "out_time": parsed_s_out,
                        "services": s_svcs,
                        "purpose": s_purp,
                        "work_done_for": s_contact,
                        "purpose_type": s_ptype,
                    })

                if not purpose_type:
                    purpose_type = parsed_stops[0]["purpose_type"] if parsed_stops else ("amc" if any("amc" in c.lower() or c in amc_clients_set for c in stop_clients) else "repair")

                client_str = " , ".join(stop_clients)
                if any(stop_contacts):
                    work_done_for_str = " , ".join(c for c in stop_contacts if c)
                if any(stop_purposes) and not purpose:
                    if len(stop_clients) > 1:
                        purpose = " , ".join(f"[{c}]: {p}" for c, p in zip(stop_clients, stop_purposes) if p)
                    elif stop_purposes:
                        purpose = stop_purposes[0]
            elif client_str:
                single_out_str = request.POST.get("out_time", "").strip()
                s_svcs = request.POST.getlist("services") or request.POST.getlist("services[]")
                parsed_s_out = None
                if single_out_str:
                    try:
                        parsed_s_out = datetime.strptime(single_out_str, "%H:%M").time()
                    except ValueError:
                        try:
                            parsed_s_out = datetime.strptime(single_out_str, "%H:%M:%S").time()
                        except ValueError:
                            errors.append("Invalid Out Time format.")
                else:
                    parsed_s_out = out_time or datetime.now().time()

                parsed_stops.append({
                    "order": 1,
                    "client": client_str,
                    "out_time": parsed_s_out,
                    "services": s_svcs,
                    "purpose": purpose,
                    "work_done_for": work_done_for_str,
                })

            valid_stop_outs = [s["out_time"] for s in parsed_stops if s["out_time"]]
            if valid_stop_outs:
                out_time = min(valid_stop_outs)

            target_employee = request.user
            if can_log_on_behalf and on_behalf_of_id:
                try:
                    target_employee = exclude_staff_movement_ineligible(
                        User.objects.exclude(role="ceo")
                    ).get(id=int(on_behalf_of_id))
                except (ValueError, User.DoesNotExist):
                    errors.append("Please select a valid employee to log this visit for.")

            movement_date = None
            if date_str:
                try:
                    movement_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                except ValueError:
                    errors.append("Invalid date format.")

            assistant_id_ints = []
            if not errors:
                try:
                    assistant_id_ints = [int(a) for a in assistant_ids]
                except ValueError:
                    errors.append("Invalid assistant selection.")

            if not errors:
                check_ids = set(assistant_id_ints)
                check_ids.add(target_employee.id)
                out_ids = StaffMovement.get_currently_out_employee_ids(check_ids, movement_date)

                if target_employee.id in out_ids:
                    errors.append(
                        f"{target_employee.get_full_name() or target_employee.username} "
                        "is already logged as out on another movement today and must return first."
                    )

                conflicting_ids = out_ids - {target_employee.id}
                if conflicting_ids:
                    conflicting_names = ", ".join(
                        u.get_full_name() or u.username
                        for u in User.objects.filter(id__in=conflicting_ids)
                    )
                    errors.append(
                        f"{conflicting_names} already out on another movement today "
                        "and can't be added as assist(s)."
                    )

            if not errors:
                movement = StaffMovement.objects.create(
                    employee=target_employee,
                    logged_by=request.user if target_employee != request.user else None,
                    date=movement_date,
                    client=client_str,
                    work_done_for=work_done_for_str,
                    out_time=out_time,
                    in_time=None,
                    purpose_type=purpose_type,
                    purpose=purpose,
                )
                for s_data in parsed_stops:
                    StaffMovementStop.objects.create(
                        movement=movement,
                        order=s_data["order"],
                        client=s_data["client"],
                        out_time=s_data["out_time"],
                        services=s_data["services"],
                        purpose=s_data["purpose"],
                        work_done_for=s_data["work_done_for"],
                        purpose_type=s_data.get("purpose_type") or purpose_type,
                    )
                if assistant_id_ints:
                    movement.assistants.set(
                        exclude_staff_movement_ineligible(
                            User.objects.filter(id__in=assistant_id_ints)
                        ).exclude(id=target_employee.id)
                    )
                if target_employee == request.user:
                    messages.success(request, "Staff movement record logged successfully.")
                else:
                    messages.success(
                        request,
                        f"Movement logged on behalf of {target_employee.get_full_name() or target_employee.username}."
                    )
                return redirect("staff_movement")

            for err in errors:
                messages.error(request, err)

        movements = list(
            StaffMovement.objects.filter(
                Q(employee=request.user) | Q(assistants=request.user) | Q(logged_by=request.user)
            ).distinct().select_related("employee", "logged_by").prefetch_related("assistant_links__employee", "stops__department_works")
        )

        my_links = {
            l.movement_id: l for l in StaffMovementAssistant.objects.filter(
                movement__in=movements, employee=request.user
            )
        }
        active_movements = []
        for m in movements:
            m.my_assistant_link = my_links.get(m.id)
            m.is_primary_for_me = request.user.id in (m.employee_id, m.logged_by_id)
            m.matching_stops = list(m.stops.all())
            # Backfill stop-level in_time from parent movement for legacy records
            if m.in_time:
                for s in m.matching_stops:
                    if s.in_time is None:
                        s.in_time = m.in_time
            m.filtered_completion_notes = m.completion_notes or ""
            m.filtered_purpose = m.purpose or ""
            
            if m.date == today and not m.is_cancelled:
                is_active = False
                if m.is_primary_for_me:
                    is_active = (m.in_time is None)
                else:
                    is_active = (m.my_assistant_link and m.my_assistant_link.in_time is None)
                if is_active:
                    active_movements.append(m)

        today_field_movements = list(
            StaffMovement.objects.filter(
                date=today,
                is_cancelled=False,
                in_time__isnull=True,
            ).select_related("employee").prefetch_related("assistant_links__employee", "stops__department_works")
            .order_by("out_time")
        )
        for m in today_field_movements:
            m.matching_stops = list(m.stops.all())
            m.filtered_purpose = m.purpose or ""

        context = {
            "movements": movements,
            "active_movements": active_movements,
            "is_manager": False,
            "today": today,
            "other_employees": other_employees,
            "purpose_choices": StaffMovement.PURPOSE_CHOICES,
            "existing_clients": existing_clients,
            **get_movement_options_context(),
            "can_log_on_behalf": can_log_on_behalf,
            "proxy_employees": proxy_employees,
            "is_staff_movement_admin": is_staff_movement_admin,
            "today_field_movements": today_field_movements,
        }

        if is_staff_movement_admin:
            admin_filter_date = request.GET.get("admin_date") or request.GET.get("date")
            admin_filter_date_from = request.GET.get("admin_date_from") or request.GET.get("date_from")
            admin_filter_date_to = request.GET.get("admin_date_to") or request.GET.get("date_to")
            admin_filter_employee_id = request.GET.get("admin_employee") or request.GET.get("employee")
            admin_filter_client = (request.GET.get("admin_client") or request.GET.get("client") or "").strip()
            admin_show_all = (request.GET.get("admin_all") == "1") or (request.GET.get("all") == "1")

            admin_movements = StaffMovement.objects.all().select_related(
                "employee", "logged_by"
            ).prefetch_related("assistant_links__employee", "stops__department_works")

            if not admin_filter_date and not admin_filter_date_from and not admin_filter_date_to and not admin_show_all and not admin_filter_employee_id and not admin_filter_client:
                admin_filter_date_from = today.strftime("%Y-%m-%d")
                admin_filter_date_to = today.strftime("%Y-%m-%d")

            from leaves.bs_convert import ad_to_bs_display

            admin_filter_date_obj = None
            admin_filter_date_bs = ""
            if admin_filter_date:
                try:
                    admin_filter_date_obj = datetime.strptime(admin_filter_date, "%Y-%m-%d").date()
                    admin_movements = admin_movements.filter(date=admin_filter_date_obj)
                    admin_filter_date_bs = ad_to_bs_display(admin_filter_date_obj)
                except ValueError:
                    pass

            admin_filter_date_from_obj = None
            admin_filter_date_from_bs = ""
            if admin_filter_date_from:
                try:
                    admin_filter_date_from_obj = datetime.strptime(admin_filter_date_from, "%Y-%m-%d").date()
                    admin_movements = admin_movements.filter(date__gte=admin_filter_date_from_obj)
                    admin_filter_date_from_bs = ad_to_bs_display(admin_filter_date_from_obj)
                except ValueError:
                    pass

            admin_filter_date_to_obj = None
            admin_filter_date_to_bs = ""
            if admin_filter_date_to:
                try:
                    admin_filter_date_to_obj = datetime.strptime(admin_filter_date_to, "%Y-%m-%d").date()
                    admin_movements = admin_movements.filter(date__lte=admin_filter_date_to_obj)
                    admin_filter_date_to_bs = ad_to_bs_display(admin_filter_date_to_obj)
                except ValueError:
                    pass

            if admin_filter_employee_id:
                try:
                    admin_filter_employee_id = int(admin_filter_employee_id)
                    admin_movements = admin_movements.filter(
                        Q(employee_id=admin_filter_employee_id) | Q(assistants__id=admin_filter_employee_id)
                    ).distinct()
                except ValueError:
                    admin_filter_employee_id = None

            if admin_filter_client:
                admin_client_terms = [c.strip() for c in admin_filter_client.split(",") if c.strip()]
                if admin_client_terms:
                    admin_client_q = Q()
                    for term in admin_client_terms:
                        admin_client_q |= Q(client__icontains=term) | Q(stops__client__icontains=term)
                    admin_movements = admin_movements.filter(admin_client_q).distinct()

            admin_filter_purpose = (request.GET.get("admin_purpose") or request.GET.get("purpose") or "").strip().lower()
            if admin_filter_purpose == "main":
                admin_movements = admin_movements.filter(
                    Q(purpose_type__in=["amc", "repair"]) | Q(stops__purpose_type__in=["amc", "repair"])
                ).distinct()
            elif admin_filter_purpose in dict(StaffMovement.PURPOSE_CHOICES):
                admin_movements = admin_movements.filter(
                    Q(purpose_type=admin_filter_purpose) | Q(stops__purpose_type=admin_filter_purpose)
                ).distinct()

            admin_movements_list = list(admin_movements)
            admin_terms_lower = [c.strip().lower() for c in admin_filter_client.split(",") if c.strip()] if admin_filter_client else []
            for m in admin_movements_list:
                stops = list(m.stops.all())
                # Backfill stop-level in_time from parent movement for legacy records
                if m.in_time:
                    for s in stops:
                        if s.in_time is None:
                            s.in_time = m.in_time
                if admin_terms_lower and stops:
                    m.matching_stops = [s for s in stops if any(term in s.client.lower() for term in admin_terms_lower)]
                    matching_notes = [f"[{s.client}]: {s.completion_notes}" if len(m.matching_stops) > 1 else s.completion_notes for s in m.matching_stops if s.completion_notes]
                    m.filtered_completion_notes = " ".join(matching_notes) if matching_notes else ""
                    matching_purposes = [f"[{s.client}]: {s.purpose}" if len(m.matching_stops) > 1 else s.purpose for s in m.matching_stops if s.purpose]
                    m.filtered_purpose = " ".join(matching_purposes) if matching_purposes else (m.purpose or "")
                else:
                    m.matching_stops = stops
                    m.filtered_completion_notes = m.completion_notes or ""
                    m.filtered_purpose = m.purpose or ""

            admin_employees = exclude_staff_movement_ineligible(
                User.objects.exclude(role="ceo")
            ).order_by("first_name", "username")

            context.update({
                "admin_movements": admin_movements_list,
                "admin_employees": admin_employees,
                "admin_filter_date": admin_filter_date,
                "admin_filter_date_obj": admin_filter_date_obj,
                "admin_filter_date_bs": admin_filter_date_bs,
                "admin_filter_date_from": admin_filter_date_from,
                "admin_filter_date_from_obj": admin_filter_date_from_obj,
                "admin_filter_date_from_bs": admin_filter_date_from_bs,
                "admin_filter_date_to": admin_filter_date_to,
                "admin_filter_date_to_obj": admin_filter_date_to_obj,
                "admin_filter_date_to_bs": admin_filter_date_to_bs,
                "admin_filter_employee_id": admin_filter_employee_id,
                "admin_filter_client": admin_filter_client,
                "admin_filter_purpose": admin_filter_purpose,
                "admin_show_all": admin_show_all,
            })

        return render(request, "leaves/staff_movement.html", context)


def _sync_movement_stops_and_assistants(movement, request):
    edit_clients = request.POST.getlist("edit_stop_client")
    edit_out_times = request.POST.getlist("edit_stop_out_time")
    edit_purposes = request.POST.getlist("edit_stop_purpose")
    edit_purpose_types = request.POST.getlist("edit_stop_purpose_type")
    edit_ids = request.POST.getlist("edit_stop_id")
    errors = []

    if edit_clients:
        amc_clients_set = set(get_amc_clients())
        cleaned = []
        for idx, (cid, cname) in enumerate(zip(edit_ids, edit_clients)):
            if cname.strip():
                cpur = edit_purposes[idx].strip() if idx < len(edit_purposes) else ""
                cptype = edit_purpose_types[idx].strip() if idx < len(edit_purpose_types) else ""
                if not cptype or cptype not in dict(StaffMovement.PURPOSE_CHOICES):
                    cptype = "amc" if ("amc" in cname.lower() or cname in amc_clients_set) else "repair"
                cout_str = edit_out_times[idx].strip() if idx < len(edit_out_times) else ""
                csvcs = request.POST.getlist(f"edit_stop_services_{idx}") or request.POST.getlist(f"edit_stop_services_{idx}[]")
                p_out = None
                if cout_str:
                    try:
                        p_out = datetime.strptime(cout_str, "%H:%M").time()
                    except ValueError:
                        try:
                            p_out = datetime.strptime(cout_str, "%H:%M:%S").time()
                        except ValueError:
                            pass
                cleaned.append((cid.strip(), cname.strip(), cpur, cptype, p_out, csvcs))

        if not cleaned:
            errors.append("Please enter at least one destination.")
        else:
            existing_stop_ids = set(str(s.id) for s in movement.stops.all())
            kept_ids = set()

            for order, (stop_id, client_name, stop_purpose, stop_ptype, stop_out, stop_svcs) in enumerate(cleaned, start=1):
                if stop_id and stop_id in existing_stop_ids:
                    stop = StaffMovementStop.objects.get(id=int(stop_id), movement=movement)
                    stop.client = client_name
                    stop.purpose = stop_purpose
                    stop.purpose_type = stop_ptype
                    if stop_out:
                        stop.out_time = stop_out
                    if stop_svcs is not None:
                        stop.services = stop_svcs
                    stop.order = order
                    stop.save()
                    kept_ids.add(stop_id)
                else:
                    new_stop = StaffMovementStop.objects.create(
                        movement=movement,
                        client=client_name,
                        purpose=stop_purpose,
                        purpose_type=stop_ptype,
                        out_time=stop_out or movement.out_time,
                        services=stop_svcs or [],
                        order=order,
                    )
                    kept_ids.add(str(new_stop.id))

            for old_id in existing_stop_ids - kept_ids:
                StaffMovementStop.objects.filter(id=int(old_id), movement=movement).delete()

            all_stops = list(movement.stops.order_by("order", "id"))
            if all_stops:
                movement.client = ", ".join(s.client for s in all_stops)
                if len(all_stops) > 1:
                    movement.purpose = " , ".join(f"[{s.client}]: {s.purpose}" for s in all_stops if s.purpose)
                elif all_stops:
                    movement.purpose = all_stops[0].purpose
                valid_stop_outs = [s.out_time for s in all_stops if s.out_time]
                if valid_stop_outs:
                    movement.out_time = min(valid_stop_outs)
                movement.save(update_fields=["client", "purpose", "out_time"])

    # Update assistants if rendered
    if "assistants_present" in request.POST:
        target_ids = set(int(aid) for aid in request.POST.getlist("assistants") if aid.isdigit())
        current_ids = set(movement.assistants.values_list("id", flat=True))
        for aid in target_ids - current_ids:
            StaffMovementAssistant.objects.create(movement=movement, employee_id=aid)
        for aid in current_ids - target_ids:
            StaffMovementAssistant.objects.filter(movement=movement, employee_id=aid).delete()

    return errors


@login_required
def staff_movement_edit(request, id):
    from accounts.models import User
    from accounts.utils import exclude_staff_movement_ineligible
    from django.conf import settings
    from django.db.models import Q
    from leaves.models import StaffMovementDepartmentWork, StaffMovementStop

    is_staff_movement_admin = request.user.username in getattr(settings, "STAFF_MOVEMENT_PROXY_LOGGER_USERNAMES", [])
    is_manager = request.user.has_management_access
    can_edit_all = is_staff_movement_admin or is_manager

    if can_edit_all:
        # Managers and proxy loggers can reach and edit any record, not just ones they're party to.
        movement = get_object_or_404(
            StaffMovement.objects.select_related("employee", "logged_by").prefetch_related("assistant_links__employee", "stops__department_works"),
            id=id
        )
    else:
        movement = get_object_or_404(
            StaffMovement.objects.filter(
                Q(employee=request.user) | Q(logged_by=request.user) | Q(assistants=request.user)
            ).distinct().select_related("employee").prefetch_related("assistant_links__employee", "stops__department_works"),
            id=id
        )

    is_primary = request.user.id in (movement.employee_id, movement.logged_by_id)
    acting_as_primary = is_primary or can_edit_all

    my_assistant_link = None
    if not is_primary and not can_edit_all:
        my_assistant_link = get_object_or_404(StaffMovementAssistant, movement=movement, employee=request.user)

    # Hard lock for regular employees: once a person's own in_time is set, it's final for that person,
    # and old records close after the day ends. Managers and staff movement admins are exempt
    # from both — they have full access to edit even after completion and across past dates.
    if not can_edit_all:
        if is_primary:
            if movement.in_time:
                messages.error(request, "This record already has a return time and can no longer be edited.")
                return redirect("staff_movement")
        else:
            if my_assistant_link.in_time:
                messages.error(request, "You've already recorded your return time for this visit and it can no longer be edited.")
                return redirect("staff_movement")

        if movement.date != date.today():
            messages.error(
                request,
                "This record is from a previous day, so the self-service correction "
                "window has closed. Please contact your manager to update it."
            )
            return redirect("staff_movement")

    other_employees = exclude_staff_movement_ineligible(
        User.objects.exclude(id=request.user.id).exclude(role="ceo")
    ).order_by("first_name", "username")

    if can_edit_all:
        open_assistant_links = list(movement.assistant_links.all())
    elif is_primary:
        open_assistant_links = list(movement.assistant_links.filter(in_time__isnull=True))
    else:
        open_assistant_links = []

    if request.method == "POST":
        action_type = request.POST.get("action_type", "").strip()
        manage_stops = request.POST.get("manage_stops") == "1"
        in_time_str = request.POST.get("in_time", "").strip()
        work_done_for = request.POST.get("work_done_for", "").strip()
        completion_notes = request.POST.get("completion_notes", "").strip()
        separate_returns = request.POST.get("separate_returns") == "1"

        # --- Proxy Logger / Manager: Save Destinations Only (Staff Still OUT) ---
        if action_type == "update_stops_only":
            errors = _sync_movement_stops_and_assistants(movement, request)
            if not errors:
                messages.success(request, "Destinations updated successfully. Staff member remains active (OUT).")
                return redirect("staff_movement")

            for err in errors:
                messages.error(request, err)
            return render(request, "leaves/staff_movement.html", {
                "movement": movement,
                "is_edit": True,
                "is_manager": is_manager,
                "can_edit_all": can_edit_all,
                "is_primary": is_primary,
                "is_staff_movement_admin": is_staff_movement_admin,
                "my_assistant_link": my_assistant_link,
                "other_employees": other_employees,
                "open_assistant_links": open_assistant_links,
                "selected_assistant_ids": list(movement.assistants.values_list("id", flat=True)),
                "purpose_choices": StaffMovement.PURPOSE_CHOICES,
                "existing_clients": _get_client_suggestions(),
                **get_movement_options_context(),
            })

        # --- Record Return Flow (Marks return and saves all stop & department details) ---
        errors = []
        now_dt = datetime.now()

        if can_edit_all:
            sync_errors = _sync_movement_stops_and_assistants(movement, request)
            if sync_errors:
                errors.extend(sync_errors)

        stops_list = list(movement.stops.prefetch_related("department_works").all())

        if not stops_list and movement.client:
            s_initial = StaffMovementStop.objects.create(
                movement=movement,
                order=1,
                client=movement.client,
                out_time=movement.out_time,
                purpose=movement.purpose,
                purpose_type=movement.purpose_type,
            )
            stops_list = [s_initial]

        stop_parsed_data = {}
        for s in stops_list:
            s_out_str = request.POST.get(f"stop_out_time_{s.id}", "").strip() or request.POST.get("out_time", "").strip()
            s_in_str = request.POST.get(f"stop_in_time_{s.id}", "").strip() or in_time_str
            s_svcs = request.POST.getlist(f"stop_services_{s.id}") or request.POST.getlist(f"stop_services_{s.id}[]")
            s_snote = request.POST.get(f"stop_completion_notes_{s.id}", "").strip() or completion_notes
            s_swdf = request.POST.get(f"stop_work_done_for_{s.id}", "").strip() or work_done_for

            dept_names = request.POST.getlist(f"dept_department_{s.id}") or request.POST.getlist(f"dept_department_{s.id}[]")
            dept_wdf = request.POST.getlist(f"dept_work_done_for_{s.id}") or request.POST.getlist(f"dept_work_done_for_{s.id}[]")
            dept_desc = request.POST.getlist(f"dept_work_description_{s.id}") or request.POST.getlist(f"dept_work_description_{s.id}[]")

            s_out_time = None
            if s_out_str:
                try:
                    s_out_time = datetime.strptime(s_out_str, "%H:%M").time()
                except ValueError:
                    try:
                        s_out_time = datetime.strptime(s_out_str, "%H:%M:%S").time()
                    except ValueError:
                        errors.append(f"Invalid Out Time format for {s.client}.")
            else:
                s_out_time = s.out_time or movement.out_time or datetime.now().time()

            s_in_time = None
            if not s_in_str:
                errors.append(f"Return time (In Time) is compulsory for {s.client}.")
            else:
                try:
                    s_in_time = datetime.strptime(s_in_str, "%H:%M").time()
                except ValueError:
                    try:
                        s_in_time = datetime.strptime(s_in_str, "%H:%M:%S").time()
                    except ValueError:
                        errors.append(f"Invalid Return Time format for {s.client}.")

            if s_out_time and s_in_time:
                if s_in_time <= s_out_time:
                    errors.append(f"Return time must be later than departure time for {s.client}.")
                if datetime.combine(movement.date, s_in_time) > now_dt:
                    errors.append(f"Return time can't be in the future for {s.client}.")

            cleaned_depts = []
            for d_idx, (d_name, d_contact, d_work) in enumerate(zip(dept_names, dept_wdf, dept_desc), start=1):
                if d_name.strip() or d_contact.strip() or d_work.strip():
                    cleaned_depts.append({
                        "order": d_idx,
                        "department": d_name.strip() or "General",
                        "work_done_for": d_contact.strip(),
                        "work_description": d_work.strip(),
                    })

            stop_parsed_data[s.id] = {
                "out_time": s_out_time,
                "in_time": s_in_time,
                "services": s_svcs,
                "completion_notes": s_snote,
                "work_done_for": s_swdf,
                "departments": cleaned_depts,
            }

        overall_in_time = None
        if in_time_str:
            try:
                overall_in_time = datetime.strptime(in_time_str, "%H:%M").time()
            except ValueError:
                pass
        
        all_stop_in_times = [d["in_time"] for d in stop_parsed_data.values() if d["in_time"]]
        if all_stop_in_times:
            calculated_max_in = max(all_stop_in_times)
            if not overall_in_time or overall_in_time < calculated_max_in:
                overall_in_time = calculated_max_in

        if not overall_in_time and not all_stop_in_times:
            errors.append("Please enter the return time.")

        # Validate work_done_for / contact person is provided (via top-level or per-stop or department works)
        has_any_contact = bool(work_done_for)
        if not has_any_contact:
            for s_id, pdata in stop_parsed_data.items():
                if pdata["work_done_for"] or pdata["departments"]:
                    has_any_contact = True
                    break
        if not has_any_contact:
            errors.append("Please enter Work Done For / Contact Person for at least one stop.")

        assistant_updates = {}
        assistant_still_out = set()
        if acting_as_primary and separate_returns:
            for link in open_assistant_links:
                name = link.employee.get_full_name() or link.employee.username
                still_out = request.POST.get(f"assistant_still_out_{link.id}") == "1"
                field = f"assistant_in_time_{link.id}"
                val = request.POST.get(field, "").strip()

                if still_out:
                    if val:
                        errors.append(f"{name} can't have both a return time and 'Still out' checked.")
                        continue
                    assistant_still_out.add(link.id)
                    continue

                if not val:
                    if can_edit_all:
                        continue
                    errors.append(
                        f"Please enter a return time for {name}, or check 'Still out' if they haven't returned."
                    )
                    continue

                try:
                    a_time = datetime.strptime(val, "%H:%M").time()
                except ValueError:
                    errors.append(f"Invalid return time for {name}.")
                    continue
                if a_time <= movement.out_time:
                    errors.append(f"{name}'s return time must be after departure.")
                    continue
                if datetime.combine(movement.date, a_time) > now_dt:
                    errors.append(f"{name}'s return time can't be in the future.")
                    continue
                assistant_updates[link.id] = a_time

        if not errors:
            if acting_as_primary:
                movement.in_time = overall_in_time

                summary_notes_list = []
                summary_contacts_list = []
                for s in stops_list:
                    pdata = stop_parsed_data[s.id]
                    s.out_time = pdata["out_time"]
                    s.in_time = pdata["in_time"]
                    s.services = pdata["services"]
                    s.completion_notes = pdata["completion_notes"]
                    s.work_done_for = pdata["work_done_for"]

                    StaffMovementDepartmentWork.objects.filter(stop=s).delete()
                    for dept_item in pdata["departments"]:
                        StaffMovementDepartmentWork.objects.create(
                            stop=s,
                            order=dept_item["order"],
                            department=dept_item["department"],
                            work_done_for=dept_item["work_done_for"],
                            work_description=dept_item["work_description"],
                        )

                    if not s.completion_notes and pdata["departments"]:
                        dept_lines = [f"{d['department']}: {d['work_description']}" for d in pdata["departments"] if d['work_description']]
                        if dept_lines:
                            s.completion_notes = " ; ".join(dept_lines)

                    if not s.work_done_for and pdata["departments"]:
                        contact_lines = [f"{d['department']}: {d['work_done_for']}" for d in pdata["departments"] if d['work_done_for']]
                        if contact_lines:
                            s.work_done_for = " , ".join(contact_lines)

                    s.save()

                    if s.completion_notes:
                        summary_notes_list.append(f"[{s.client}]: {s.completion_notes}" if len(stops_list) > 1 else s.completion_notes)
                    if s.work_done_for:
                        summary_contacts_list.append(s.work_done_for)

                if summary_notes_list and not completion_notes:
                    movement.completion_notes = "\n\n".join(summary_notes_list)
                elif completion_notes:
                    movement.completion_notes = completion_notes

                if summary_contacts_list and not work_done_for:
                    movement.work_done_for = " , ".join(summary_contacts_list)
                elif work_done_for:
                    movement.work_done_for = work_done_for

                movement.save()

                for link in open_assistant_links:
                    if link.id in assistant_still_out:
                        if can_edit_all:
                            link.in_time = None
                            link.save()
                        continue
                    if link.id in assistant_updates:
                        link.in_time = assistant_updates[link.id]
                        link.save()
                    elif link.in_time is None:
                        link.in_time = overall_in_time
                        link.save()
            else:
                my_assistant_link.in_time = overall_in_time
                my_assistant_link.save()

                if work_done_for:
                    movement.work_done_for = work_done_for
                if completion_notes:
                    movement.completion_notes = completion_notes
                movement.save()

            messages.success(request, "Staff movement record updated successfully.")
            return redirect("staff_movement")

        for err in errors:
            messages.error(request, err)

    # Backfill stop out_time from movement for legacy stops missing per-stop time
    for stop in movement.stops.all():
        if stop.out_time is None and movement.out_time:
            stop.out_time = movement.out_time
            stop.save(update_fields=["out_time"])

    return render(request, "leaves/staff_movement.html", {
        "movement": movement,
        "is_edit": True,
        "is_manager": is_manager,
        "can_edit_all": can_edit_all,
        "is_primary": is_primary,
        "is_staff_movement_admin": is_staff_movement_admin,
        "my_assistant_link": my_assistant_link,
        "other_employees": other_employees,
        "open_assistant_links": open_assistant_links,
        "selected_assistant_ids": list(movement.assistants.values_list("id", flat=True)),
        "purpose_choices": StaffMovement.PURPOSE_CHOICES,
        "existing_clients": _get_client_suggestions(),
        **get_movement_options_context(),
    })


@login_required
def staff_movement_cancel(request, id):
    from django.conf import settings
    from django.db.models import Q

    is_staff_movement_admin = request.user.username in getattr(settings, "STAFF_MOVEMENT_PROXY_LOGGER_USERNAMES", [])
    can_cancel_all = is_staff_movement_admin or request.user.has_management_access

    if can_cancel_all:
        movement = get_object_or_404(StaffMovement, id=id)
    else:
        # Regular users can only cancel movements they are primary on or logged
        movement = get_object_or_404(
            StaffMovement.objects.filter(
                Q(employee=request.user) | Q(logged_by=request.user)
            ).distinct(),
            id=id
        )

    # Check if already completed or cancelled
    if movement.in_time is not None:
        messages.error(request, "Cannot cancel a completed movement.")
        return redirect("staff_movement")
    if movement.is_cancelled:
        messages.error(request, "This movement has already been cancelled.")
        return redirect("staff_movement")

    # Only same-day cancellation for non-admin/non-manager
    if not can_cancel_all and movement.date != date.today():
        messages.error(request, "Cancellation window for this movement has closed.")
        return redirect("staff_movement")

    if request.method == "POST":
        reason = request.POST.get("cancellation_reason", "").strip()
        if not reason:
            messages.error(request, "Please specify a cancellation reason.")
            return redirect("staff_movement")

        movement.is_cancelled = True
        movement.cancellation_reason = reason
        movement.save()

        # Revert assistant times to null as the visit was cancelled
        movement.assistant_links.all().update(in_time=None)

        messages.success(request, "Staff movement visit cancelled.")

    return redirect("staff_movement")


@login_required
def staff_movement_export_pdf(request):
    from accounts.models import User
    from accounts.utils import exclude_staff_movement_ineligible, get_view_mode
    from django.conf import settings
    from django.db.models import Q

    is_staff_movement_admin = request.user.username in getattr(settings, "STAFF_MOVEMENT_PROXY_LOGGER_USERNAMES", [])
    is_manager = (get_view_mode(request) == 'manager' and request.user.has_management_access) or is_staff_movement_admin
    if not is_manager:
        messages.error(request, "Permission denied. Company report export is only available in Manager View or for proxy loggers.")
        return redirect("staff_movement")

    filter_date = request.GET.get("date") or request.GET.get("admin_date")
    filter_date_from = request.GET.get("date_from") or request.GET.get("admin_date_from")
    filter_date_to = request.GET.get("date_to") or request.GET.get("admin_date_to")
    filter_employee_id = request.GET.get("employee") or request.GET.get("admin_employee")
    filter_client = (request.GET.get("client") or request.GET.get("admin_client") or "").strip()
    show_all = (request.GET.get("all") == "1") or (request.GET.get("admin_all") == "1")
    filter_ids_raw = (request.GET.get("ids") or request.POST.get("ids") or "").strip()
    filter_ids = []
    if filter_ids_raw:
        try:
            filter_ids = [int(i.strip()) for i in filter_ids_raw.split(",") if i.strip()]
        except ValueError:
            filter_ids = []

    movements = StaffMovement.objects.all().select_related(
        "employee", "logged_by"
    ).prefetch_related("assistant_links__employee", "stops__department_works")

    if filter_ids:
        movements = movements.filter(id__in=filter_ids)
    elif not filter_date and not filter_date_from and not filter_date_to and not show_all and not filter_employee_id and not filter_client:
        today = date.today()
        filter_date_from = today.strftime("%Y-%m-%d")
        filter_date_to = today.strftime("%Y-%m-%d")

    from leaves.bs_convert import ad_to_bs_display

    filter_date_obj = None
    filter_date_bs = ""
    if filter_date:
        try:
            filter_date_obj = datetime.strptime(filter_date, "%Y-%m-%d").date()
            movements = movements.filter(date=filter_date_obj)
            filter_date_bs = ad_to_bs_display(filter_date_obj)
        except ValueError:
            pass

    filter_date_from_obj = None
    filter_date_from_bs = ""
    if filter_date_from:
        try:
            filter_date_from_obj = datetime.strptime(filter_date_from, "%Y-%m-%d").date()
            movements = movements.filter(date__gte=filter_date_from_obj)
            filter_date_from_bs = ad_to_bs_display(filter_date_from_obj)
        except ValueError:
            pass

    filter_date_to_obj = None
    filter_date_to_bs = ""
    if filter_date_to:
        try:
            filter_date_to_obj = datetime.strptime(filter_date_to, "%Y-%m-%d").date()
            movements = movements.filter(date__lte=filter_date_to_obj)
            filter_date_to_bs = ad_to_bs_display(filter_date_to_obj)
        except ValueError:
            pass

    if filter_employee_id:
        try:
            filter_employee_id = int(filter_employee_id)
            movements = movements.filter(
                Q(employee_id=filter_employee_id) | Q(assistants__id=filter_employee_id)
            ).distinct()
        except ValueError:
            filter_employee_id = None

    if filter_client:
        pdf_client_terms = [c.strip() for c in filter_client.split(",") if c.strip()]
        if pdf_client_terms:
            pdf_client_q = Q()
            for term in pdf_client_terms:
                pdf_client_q |= Q(client__icontains=term) | Q(stops__client__icontains=term)
            movements = movements.filter(pdf_client_q).distinct()

    filter_purpose = (request.GET.get("purpose") or request.GET.get("admin_purpose") or ("all" if filter_ids else "main")).strip().lower()

    movements_list = list(movements)
    pdf_terms_lower = [c.strip().lower() for c in filter_client.split(",") if c.strip()] if filter_client else []
    MAIN_PURPOSES = {"amc", "repair"}
    for m in movements_list:
        stops = list(m.stops.all())
        # Backfill stop-level in_time from parent movement for legacy records
        if m.in_time:
            for s in stops:
                if s.in_time is None:
                    s.in_time = m.in_time
        if pdf_terms_lower and stops:
            m.matching_stops = [s for s in stops if any(term in s.client.lower() for term in pdf_terms_lower)]
            matching_purposes = [f"[{s.client}]: {s.purpose}" if len(m.matching_stops) > 1 else s.purpose for s in m.matching_stops if s.purpose]
            m.filtered_purpose = " ".join(matching_purposes) if matching_purposes else (m.purpose or "")
        else:
            m.matching_stops = stops
            m.filtered_purpose = m.purpose or ""

        # Determine purpose codes
        m_purposes = set()
        if m.purpose_type:
            m_purposes.add(m.purpose_type)
        for s in getattr(m, "matching_stops", []):
            if s.purpose_type:
                m_purposes.add(s.purpose_type)
        if not m_purposes:
            m_purposes.add("amc")

        m.is_main_purpose = bool(m_purposes & MAIN_PURPOSES)
        m.purpose_codes_str = " ".join(m_purposes)

    selected_employee = None
    if filter_employee_id:
        selected_employee = User.objects.filter(pk=filter_employee_id).first()

    today_ad = date.today()
    today_bs = ad_to_bs_display(today_ad)

    context = {
        "movements": movements_list,
        "filter_client": filter_client,
        "filter_purpose": filter_purpose,
        "filter_date": filter_date,
        "filter_date_obj": filter_date_obj,
        "filter_date_bs": filter_date_bs,
        "filter_date_from": filter_date_from,
        "filter_date_from_obj": filter_date_from_obj,
        "filter_date_from_bs": filter_date_from_bs,
        "filter_date_to": filter_date_to,
        "filter_date_to_obj": filter_date_to_obj,
        "filter_date_to_bs": filter_date_to_bs,
        "selected_employee": selected_employee,
        "today_ad": today_ad,
        "today_bs": today_bs,
        **get_movement_options_context(),
    }
    return render(request, "leaves/staff_movement_pdf.html", context)


# ---------------------------------------------------------------------------
# Attendance Views
# ---------------------------------------------------------------------------

@login_required
def my_attendance(request):
    today = date.today()
    bs_y_today, bs_m_today, _ = ad_to_bs(today)

    try:
        bs_y = int(request.GET.get("bs_year", bs_y_today))
        bs_m = int(request.GET.get("bs_month", bs_m_today))
        if bs_y not in _BS or not (1 <= bs_m <= 12):
            bs_y, bs_m = bs_y_today, bs_m_today
    except (ValueError, TypeError):
        bs_y, bs_m = bs_y_today, bs_m_today

    is_manager = request.user.has_management_access or _is_proxy_logger(request.user)
    target_employee = request.user
    emp_id = request.GET.get("employee_id")
    if is_manager and emp_id:
        target_employee = get_object_or_404(User, pk=emp_id)

    total_bs_days = _BS[bs_y][bs_m - 1]
    bs_month_start_ad = bs_to_ad(bs_y, bs_m, 1)
    bs_month_end_ad = bs_to_ad(bs_y, bs_m, total_bs_days)

    monthly_summary = get_monthly_attendance_summary(target_employee, bs_month_start_ad, bs_month_end_ad)
    days_summary = monthly_summary["days"]

    first_weekday_py = bs_month_start_ad.weekday()  # Monday=0, Sunday=6
    first_weekday_sun = (first_weekday_py + 1) % 7   # Sunday=0, Saturday=6

    days_flat = [{}] * first_weekday_sun
    for bs_d in range(1, total_bs_days + 1):
        ad_date = bs_month_start_ad + timedelta(days=bs_d - 1)
        day_sum = days_summary.get(ad_date)
        days_flat.append({
            "bs_d": bs_d,
            "ad_date": ad_date,
            "is_today": ad_date == today,
            "is_saturday": ad_date.weekday() == 5,
            "summary": day_sum,
        })

    remainder = len(days_flat) % 7
    if remainder:
        days_flat.extend([{}] * (7 - remainder))

    calendar_weeks = [days_flat[i:i + 7] for i in range(0, len(days_flat), 7)]

    if bs_m == 1:
        prev_y, prev_m = bs_y - 1, 12
    else:
        prev_y, prev_m = bs_y, bs_m - 1

    if bs_m == 12:
        next_y, next_m = bs_y + 1, 1
    else:
        next_y, next_m = bs_y, bs_m + 1

    prev_url = f"?bs_year={prev_y}&bs_month={prev_m}" if prev_y in _BS else None
    next_url = f"?bs_year={next_y}&bs_month={next_m}" if next_y in _BS else None

    team_employees = None
    if is_manager:
        team_employees = User.objects.filter(is_active=True).exclude(role="ceo").order_by("first_name", "username")

    context = {
        "target_employee": target_employee,
        "is_manager": is_manager,
        "team_employees": team_employees,
        "current_bs_year": bs_y,
        "current_bs_month": bs_m,
        "calendar_bs_month_label": f"{bs_month_name(bs_m)} {bs_y}",
        "calendar_ad_month_label": build_ad_label(bs_month_start_ad, bs_month_end_ad),
        "calendar_weeks": calendar_weeks,
        "summary_stats": monthly_summary,
        "prev_url": prev_url,
        "next_url": next_url,
    }
    return render(request, "leaves/my_attendance.html", context)


@login_required
def team_attendance(request):
    if not (request.user.has_management_access or _is_proxy_logger(request.user)):
        raise PermissionDenied("You don't have permission to access team attendance.")

    today = date.today()
    date_str = request.GET.get("date")
    target_date = today
    if date_str:
        try:
            target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            target_date = today

    target_date_bs = ad_to_bs_display(target_date)
    active_employees = list(User.objects.filter(is_active=True).exclude(role="ceo").order_by("first_name", "username"))

    roster_rows = []
    present_cnt = 0
    late_cnt = 0
    on_leave_cnt = 0
    not_in_cnt = 0

    for emp in active_employees:
        summary = get_daily_attendance_summary(emp, target_date)
        roster_rows.append({
            "employee": emp,
            "summary": summary,
        })
        st = summary["status"]
        if st in ("present", "short_hours"):
            present_cnt += 1
        elif st == "late":
            late_cnt += 1
            present_cnt += 1
        elif st == "on_leave":
            on_leave_cnt += 1
        elif st in ("absent", "not_checked_in"):
            not_in_cnt += 1

    roster_stats = {
        "total": len(active_employees),
        "present": present_cnt,
        "late": late_cnt,
        "on_leave": on_leave_cnt,
        "not_in": not_in_cnt,
    }

    context = {
        "target_date": target_date,
        "target_date_bs_display": target_date_bs,
        "roster_rows": roster_rows,
        "roster_stats": roster_stats,
    }
    return render(request, "leaves/team_attendance.html", context)


@login_required
def attendance_day_detail_api(request):
    try:
        emp_id = request.GET.get("employee_id")
        date_str = request.GET.get("date")

        if not date_str:
            return JsonResponse({"success": False, "error": "Missing date parameter"}, status=400)

        try:
            target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            return JsonResponse({"success": False, "error": "Invalid date format"}, status=400)

        can_view_all = request.user.has_management_access or _is_proxy_logger(request.user)
        if emp_id and (can_view_all or str(request.user.id) == str(emp_id)):
            employee = get_object_or_404(User, pk=emp_id)
        else:
            employee = request.user

        summary = get_daily_attendance_summary(employee, target_date)

        in_time_str = timezone.localtime(summary["first_punch"].timestamp).strftime("%I:%M %p") if summary["first_punch"] else "—"
        out_time_str = timezone.localtime(summary["last_punch"].timestamp).strftime("%I:%M %p") if summary["last_punch"] else "—"

        punches_data = []
        for p in summary["punches"]:
            dev_name = "Biometric"
            if p.device:
                dev_name = p.device.name or p.device.serial_number or "Biometric"
            punches_data.append({
                "time": timezone.localtime(p.timestamp).strftime("%I:%M:%S %p"),
                "status_display": p.get_status_display(),
                "verify_mode": p.get_verify_mode_display() if p.verify_mode is not None else "Device",
                "device": dev_name,
            })

        return JsonResponse({
            "success": True,
            "employee_name": employee.get_full_name() or employee.username,
            "date_ad": target_date.strftime("%Y-%m-%d"),
            "date_bs": ad_to_bs_display(target_date),
            "status": summary["status"],
            "status_label": summary["status_label"],
            "in_time_display": in_time_str,
            "out_time_display": out_time_str,
            "duration_formatted": summary["duration_formatted"],
            "overtime_formatted": summary.get("overtime_formatted"),
            "has_missing_in": summary.get("has_missing_in", False),
            "has_missing_out": summary.get("has_missing_out", False),
            "is_today": target_date == date.today(),
            "first_punch": bool(summary["first_punch"]),
            "leave_info": summary["leave_info"],
            "field_work_info": summary.get("field_work_info"),
            "holiday_name": summary["holiday_name"],
            "holiday_work_approved": summary.get("holiday_work_approved", False),
            "movement_info": summary["movement_info"],
            "punches": punches_data,
        })
    except Exception as e:
        logger.exception("Error in attendance_day_detail_api: %s", e)
        return JsonResponse({"success": False, "error": f"Server error: {str(e)}"}, status=500)


@login_required
def team_leave_requests(request):
    """Read-only view for proxy loggers and managers to monitor all team leave & duty requests."""
    if not (request.user.has_management_access or _is_proxy_logger(request.user)):
        raise PermissionDenied("You don't have permission to access team leave requests.")

    from django.db.models import Q
    from accounts.models import User
    from leaves.models import LeaveRequest, AttendanceRequest, HolidayWorkRequest, FieldWorkRequest, LeaveType

    status_filter = request.GET.get("status", "all")
    q = request.GET.get("q", "").strip()
    leave_type_id = request.GET.get("leave_type", "")

    leaves_qs = LeaveRequest.objects.select_related("employee", "leave_type").order_by("-created_at")
    att_qs = AttendanceRequest.objects.select_related("employee").order_by("-created_at")
    hol_qs = HolidayWorkRequest.objects.select_related("employee").order_by("-created_at")
    fw_qs = FieldWorkRequest.objects.select_related("employee").order_by("-created_at")

    if q:
        user_filter = (
            Q(employee__first_name__icontains=q)
            | Q(employee__last_name__icontains=q)
            | Q(employee__username__icontains=q)
        )
        leaves_qs = leaves_qs.filter(user_filter)
        att_qs = att_qs.filter(user_filter)
        hol_qs = hol_qs.filter(user_filter)
        fw_qs = fw_qs.filter(user_filter)

    if leave_type_id:
        try:
            leaves_qs = leaves_qs.filter(leave_type_id=int(leave_type_id))
        except ValueError:
            pass

    if status_filter in ("pending", "approved", "rejected", "cancelled"):
        leaves_qs = leaves_qs.filter(status=status_filter)
        att_qs = att_qs.filter(status=status_filter)
        hol_qs = hol_qs.filter(status=status_filter)
        fw_qs = fw_qs.filter(status=status_filter)

    from django.core.paginator import Paginator

    # Per tab pagination: 20 per page
    leaves_paginator = Paginator(leaves_qs, 20)
    leaves_page_number = request.GET.get("page_leaves", 1)
    leaves_page = leaves_paginator.get_page(leaves_page_number)

    att_paginator = Paginator(att_qs, 20)
    att_page_number = request.GET.get("page_att", 1)
    att_page = att_paginator.get_page(att_page_number)

    hol_paginator = Paginator(hol_qs, 20)
    hol_page_number = request.GET.get("page_hol", 1)
    hol_page = hol_paginator.get_page(hol_page_number)

    fw_paginator = Paginator(fw_qs, 20)
    fw_page_number = request.GET.get("page_fw", 1)
    fw_page = fw_paginator.get_page(fw_page_number)

    context = {
        "leaves": leaves_page,
        "leaves_count": leaves_paginator.count,
        "attendance_requests": att_page,
        "attendance_count": att_paginator.count,
        "holiday_work_requests": hol_page,
        "holiday_count": hol_paginator.count,
        "field_work_requests": fw_page,
        "fieldwork_count": fw_paginator.count,
        "leave_types": LeaveType.objects.all(),
        "selected_status": status_filter,
        "selected_leave_type": int(leave_type_id) if leave_type_id.isdigit() else "",
        "search_query": q,
        "total_leaves_count": leaves_qs.count(),
        "pending_leave_count": LeaveRequest.objects.filter(status="pending").count(),
        "today": date.today(),
    }
    return render(request, "leaves/team_leave_requests.html", context)


# ---------------------------------------------------------------------------
# Staff Movement Options Management (Web UI replacement for movement_constants.py)
# ---------------------------------------------------------------------------

def _get_allowed_movement_categories(user):
    """Managers get all option categories; proxy loggers only get AMC Clients."""
    if user.has_management_access:
        return [
            MovementOption.CATEGORY_AMC_CLIENT,
            MovementOption.CATEGORY_SERVICE_REPAIR,
            MovementOption.CATEGORY_SERVICE_SETUP,
            MovementOption.CATEGORY_DEPARTMENT,
        ]
    if _is_proxy_logger(user):
        return [MovementOption.CATEGORY_AMC_CLIENT]
    return []


def _check_movement_option_access(user, category=None):
    """Verify user can manage movement options, and optionally a specific category."""
    allowed = _get_allowed_movement_categories(user)
    if not allowed:
        raise PermissionDenied("You don't have permission to manage movement options.")
    if category is not None:
        valid_categories = dict(MovementOption.CATEGORY_CHOICES)
        if category not in valid_categories:
            raise PermissionDenied("Invalid option category.")
        if category not in allowed:
            raise PermissionDenied("Only managers can manage this option category.")
    return allowed


@manager_or_proxy_required
def movement_options(request):
    """List and add Staff Movement dropdown/checkbox options via the web app."""
    allowed_categories = _check_movement_option_access(request.user)
    category_labels = dict(MovementOption.CATEGORY_CHOICES)

    if request.method == "POST":
        category = (request.POST.get("category") or MovementOption.CATEGORY_AMC_CLIENT).strip()
        _check_movement_option_access(request.user, category)

        name = (request.POST.get("name") or "").strip()
        sort_order_raw = (request.POST.get("sort_order") or "").strip()
        is_active = request.POST.get("is_active") == "on"

        if not name:
            messages.error(request, "Option name cannot be empty.")
        elif len(name) > 255:
            messages.error(request, "Option name must be 255 characters or fewer.")
        elif MovementOption.objects.filter(category=category, name__iexact=name).exists():
            messages.error(request, f'"{name}" already exists in {category_labels.get(category, category)}.')
        else:
            sort_order = None
            if sort_order_raw:
                try:
                    sort_order = int(sort_order_raw)
                    if sort_order < 0:
                        sort_order = 0
                except ValueError:
                    messages.error(request, "Sort order must be a valid non-negative integer.")
                    sort_order = None
            else:
                max_order = (
                    MovementOption.objects.filter(category=category)
                    .aggregate(m=Max("sort_order"))["m"]
                    or 0
                )
                sort_order = max_order + 1

            if sort_order is not None:
                try:
                    MovementOption.objects.create(
                        category=category,
                        name=name,
                        sort_order=sort_order,
                        is_active=is_active,
                    )
                    messages.success(
                        request,
                        f'Added "{name}" to {category_labels.get(category, category)}.',
                    )
                except IntegrityError:
                    messages.error(request, f'"{name}" already exists in {category_labels.get(category, category)}.')

        return redirect(f"{reverse('movement_options')}?tab={category}")

    active_tab = (request.GET.get("tab") or allowed_categories[0]).strip()
    if active_tab not in dict(MovementOption.CATEGORY_CHOICES):
        active_tab = allowed_categories[0]
    elif active_tab not in allowed_categories:
        raise PermissionDenied("Only managers can access this option category.")

    q = (request.GET.get("q") or "").strip()
    status_filter = (request.GET.get("status") or "").strip().lower()

    options_qs = MovementOption.objects.filter(category=active_tab)
    if q:
        options_qs = options_qs.filter(name__icontains=q)
    if status_filter == "active":
        options_qs = options_qs.filter(is_active=True)
    elif status_filter == "inactive":
        options_qs = options_qs.filter(is_active=False)

    options_list = list(options_qs.order_by("sort_order", "name", "id"))

    all_tab_qs = MovementOption.objects.filter(category=active_tab)
    total_count = all_tab_qs.count()
    active_count = all_tab_qs.filter(is_active=True).count()
    inactive_count = total_count - active_count

    tabs = []
    for cat in allowed_categories:
        tabs.append({
            "key": cat,
            "label": category_labels[cat],
            "count": MovementOption.objects.filter(category=cat, is_active=True).count(),
            "manager_only": cat != MovementOption.CATEGORY_AMC_CLIENT,
        })

    next_sort_order = (all_tab_qs.aggregate(m=Max("sort_order"))["m"] or 0) + 1

    return render(request, "leaves/movement_options.html", {
        "tabs": tabs,
        "active_tab": active_tab,
        "active_tab_label": category_labels[active_tab],
        "options": options_list,
        "total_count": total_count,
        "active_count": active_count,
        "inactive_count": inactive_count,
        "next_sort_order": next_sort_order,
        "q": q,
        "status_filter": status_filter,
        "is_manager_user": request.user.has_management_access,
    })


@manager_or_proxy_required
@require_POST
def movement_option_edit(request, option_id):
    """Update an existing Staff Movement option."""
    option = get_object_or_404(MovementOption, id=option_id)
    _check_movement_option_access(request.user, option.category)

    name = (request.POST.get("name") or "").strip()
    sort_order_raw = (request.POST.get("sort_order") or "").strip()
    is_active = request.POST.get("is_active") == "on"

    if not name:
        messages.error(request, "Option name cannot be empty.")
    elif len(name) > 255:
        messages.error(request, "Option name must be 255 characters or fewer.")
    elif MovementOption.objects.filter(category=option.category, name=name).exclude(id=option.id).exists():
        messages.error(request, f'"{name}" already exists in {option.get_category_display()}.')
    else:
        try:
            sort_order = int(sort_order_raw) if sort_order_raw else option.sort_order
            if sort_order < 0:
                sort_order = 0
        except ValueError:
            messages.error(request, "Sort order must be a valid non-negative integer.")
            return redirect(f"{reverse('movement_options')}?tab={option.category}")

        try:
            option.name = name
            option.sort_order = sort_order
            option.is_active = is_active
            option.save(update_fields=["name", "sort_order", "is_active", "updated_at"])
            messages.success(request, f'Updated "{option.name}".')
        except IntegrityError:
            messages.error(request, f'"{name}" already exists in {option.get_category_display()}.')

    return redirect(f"{reverse('movement_options')}?tab={option.category}")


@manager_or_proxy_required
@require_POST
def movement_option_toggle(request, option_id):
    """Activate or deactivate a Staff Movement option."""
    option = get_object_or_404(MovementOption, id=option_id)
    _check_movement_option_access(request.user, option.category)

    option.is_active = not option.is_active
    option.save(update_fields=["is_active", "updated_at"])
    state_label = "activated" if option.is_active else "deactivated"
    messages.success(request, f'"{option.name}" has been {state_label}.')
    return redirect(f"{reverse('movement_options')}?tab={option.category}")


@manager_or_proxy_required
@require_POST
def movement_option_delete(request, option_id):
    """Permanently delete a Staff Movement option."""
    option = get_object_or_404(MovementOption, id=option_id)
    _check_movement_option_access(request.user, option.category)

    category = option.category
    name = option.name
    option.delete()
    messages.success(request, f'Deleted "{name}".')
    return redirect(f"{reverse('movement_options')}?tab={category}")
