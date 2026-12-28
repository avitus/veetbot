"""Lock-screen presentation derived only from the closed notification payload."""

import re

from agent_core.domain.devices import is_folder_capability
from agent_core.domain.notifications import NotificationKind, NotificationPayload
from agent_core.domain.runs import RunStatus
from agent_core.domain.schedules import OccurrenceDisposition

_SCHEDULE_OUTCOMES = {
    RunStatus.COMPLETED: (
        "Scheduled run completed",
        "The scheduled task finished successfully. Open Veetbot to view the result.",
    ),
    RunStatus.FAILED: (
        "Scheduled run failed",
        "The scheduled task stopped before finishing. Open Veetbot to see the error.",
    ),
    RunStatus.CANCELLED: (
        "Scheduled run cancelled",
        "The scheduled task was cancelled before it finished.",
    ),
    OccurrenceDisposition.MISSED: (
        "Scheduled run missed",
        "The start window passed before this task could run.",
    ),
    OccurrenceDisposition.SKIPPED_OVERLAP: (
        "Scheduled run skipped",
        "An earlier run of this schedule was still active.",
    ),
    OccurrenceDisposition.AUTHORIZATION_FAILED: (
        "Scheduled run blocked",
        "The required access was no longer available. Review the schedule in Veetbot.",
    ),
    OccurrenceDisposition.CONFIGURATION_FAILED: (
        "Scheduled run needs attention",
        "The schedule could not start with its current configuration. Review it in Veetbot.",
    ),
}

_HEALTH_SIGNALS = {
    "readiness_local": "Application readiness",
    "readiness_public": "Public API availability",
    "tls_days_left": "TLS certificate renewal",
    "units_active": "Service availability",
    "units_failed": "Service health",
    "worker_watchdog": "Worker stability",
    "queue_lag": "Run queue delay",
    "schedule_lag": "Schedule delay",
    "notify_backlog": "Notification backlog",
    "disk_free": "Disk space",
    "postgres_ready": "Database availability",
    "backup_fresh": "Backup freshness",
    "rehearsal_verdict": "Backup restore verification",
    "secrets_unescrowed": "Secret backup coverage",
    "reboot_required": "Server reboot",
    "release_rollback": "Release rollback",
}
_INCIDENT_IMPACT = {
    "ops.recurring_error.completed": "All linked runs completed.",
    "ops.recurring_error.failed": "At least one linked run failed. The cause is unconfirmed.",
    "ops.recurring_error.unresolved": "User impact is unresolved.",
}
_SEVERITIES = {"info": "Info", "warn": "Warning", "critical": "Critical"}
_SIGN_IN_REASON = re.compile(
    r"ops\.mcp_sign_in\.(?P<phase>ending|ended)\.(?P<server>[a-z][a-z0-9_]{0,63})"
)


def apns_alert(payload: NotificationPayload) -> dict[str, str]:
    """Keep wire/deep-link titles stable while making the visible alert useful."""

    title = payload.title
    match payload.kind:
        case NotificationKind.APPROVAL_REQUESTED:
            body = (
                f"Review {payload.tool_name} to let this run continue."
                if payload.tool_name
                else "This run is paused. Open Veetbot to review the requested action."
            )
        case NotificationKind.QUESTION_ASKED:
            body = "This run is waiting for your answer. Open Veetbot to respond."
        case NotificationKind.RUN_FAILED:
            body = "This run stopped before finishing. Open Veetbot to see the error."
        case NotificationKind.SCHEDULE_RUN_FINISHED | NotificationKind.SCHEDULE_OCCURRENCE_SKIPPED:
            # NotificationPayload validates the status for each kind.
            assert isinstance(payload.status, (RunStatus, OccurrenceDisposition))
            title, body = _SCHEDULE_OUTCOMES[payload.status]
        case NotificationKind.OPS_ALERT | NotificationKind.OPS_RECOVERED:
            signal = _HEALTH_SIGNALS.get(payload.signal or "", "A production health check")
            if payload.kind is NotificationKind.OPS_RECOVERED:
                body = f"{signal} has recovered."
            elif payload.signal == "recurring_error" and payload.reason_code in _INCIDENT_IMPACT:
                body = (
                    "Veetbot investigated a recurring service error. "
                    + _INCIDENT_IMPACT[payload.reason_code]
                )
            elif payload.signal == "service_error":
                title = "Service error detected"
                body = {
                    "ops.service.pool_checkout_leak": (
                        "A database connection was not returned to the pool."
                    ),
                    "ops.service.shutdown_cancellation": (
                        "Service shutdown interrupted running tasks."
                    ),
                    "ops.service.widget_import_failed": "The Cockpit branch import failed.",
                    "ops.service.worker_iteration_failed": (
                        "The background worker reported an error."
                    ),
                }.get(payload.reason_code or "", "A service error could not be linked to a run.")
            elif payload.signal == "incident_repair":
                if payload.reason_code == "ops.repair.branch_pushed":
                    title = "Repair ready on GitHub"
                    body = "Review the tested commit on the dev-veetbot branch."
                elif payload.reason_code == "ops.repair.already_present":
                    title = "Fix already on GitHub"
                    body = (
                        "The tested source and regression already match dev-veetbot. No new commit "
                        "was needed."
                    )
                elif payload.reason_code == "ops.repair.branch_changed":
                    title = "Published repair changed"
                    body = "Review the original commit and later edits on dev-veetbot."
                elif payload.reason_code == "ops.repair.branch_waiting":
                    title = "Repair waiting for GitHub"
                    body = "The tested draft is queued. Veetbot will retry publication."
                elif payload.reason_code == "ops.repair.branch_unconfirmed":
                    title = "Check repair publication"
                    body = "Veetbot could not confirm the commit. Check dev-veetbot on GitHub."
                elif payload.reason_code == "ops.repair.branch_blocked":
                    title = "Repair could not reach GitHub"
                    body = "The tested draft is saved. Check its publication status."
                elif payload.reason_code == "ops.repair.ready_for_review":
                    title = "Tested fix ready for review"
                    body = "Review the regression and tested diff with agent run review-repair."
                else:
                    title = "Error needs investigation"
                    body = "Use agent run review-repair to see the outcome."
            elif payload.signal == "mcp_sign_in" and (
                sign_in := _SIGN_IN_REASON.fullmatch(payload.reason_code or "")
            ):
                # The server's name is its Settings row, so the owner knows which to renew.
                # The alert is about one sign-in and may be read after the owner has
                # replaced it, so it asks for nothing the owner may already have done.
                if sign_in["phase"] == "ending":
                    title = "Sign-in ends soon"
                    body = (
                        f"A {sign_in['server']} sign-in ends within three days. If you have "
                        "not renewed it since, renew it in Settings, under MCP servers."
                    )
                else:
                    title = "Sign-in ended"
                    body = (
                        f"A {sign_in['server']} sign-in has ended. If you have not signed "
                        "in again since, do so in Settings, under MCP servers."
                    )
            elif payload.signal == "release_rollback":
                body = "The application was rolled back to a previous release."
            else:
                severity = _SEVERITIES.get(payload.severity or "", "Alert")
                body = f"{severity}: {signal} needs attention."
        case NotificationKind.TEST:
            body = "Notifications are working on this device."
        case NotificationKind.CALL_FINISHED:
            # Caller, number and summary stay out of the lock screen.
            body = "Open Veetbot to read the transcript and summary."
        case NotificationKind.DEVICE_INVOCATION:
            if payload.tool_name == "device.sms.send":
                title = "Text message ready to review"
                body = (
                    "Open Veetbot on your iPhone to review the recipient and message, "
                    "then choose whether to send."
                )
            elif payload.tool_name and is_folder_capability(payload.tool_name):
                body = "Veetbot has a file for the selected folder on this Mac."
            elif payload.tool_name:
                body = f"Open Veetbot on the requested device to review {payload.tool_name}."
            else:
                body = "Open Veetbot on the requested device to review and complete the action."
    alert = {"title": title, "body": body}
    if payload.schedule_context is not None:
        context = payload.schedule_context
        offset = context.scheduled_for.strftime("%z")
        zone = "UTC" if offset == "+0000" else f"UTC{offset[:3]}:{offset[3:]}"
        scheduled_for = context.scheduled_for.strftime("%b %d, %Y at %H:%M")
        alert["subtitle"] = context.title
        alert["body"] = f"Scheduled for {scheduled_for} {zone}. {body}"
    return alert
