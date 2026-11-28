"""Incoming-call ring push owned by the calling app.

Sent when a call starts ringing, regardless of recipient presence.
Android receives a data-only, high-priority FCM message so the app builds its
own ringing UI; iOS receives a PushKit VoIP push (CallKit) when a VoIP token is
registered, or an FCM alert as a fallback. A dismiss push is sent when the call
leaves the ringing state so a terminated device stops ringing.
"""

from datetime import timedelta
from time import time
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone

from agora_integration.services.voip_devices import VOIP_REGISTRATION_DOCTYPE, recipient_voip_devices

REGISTRATION_DOCTYPE = "Flutter Device Credential"
IOS_CALL_CATEGORY = "agora_call"
PUSH_TTL_SECONDS = 90
DEDUPE_SECONDS = 60
DISMISS_DEDUPE_SECONDS = 30
#: States after which the recipient's ringing UI must be dismissed.
DISMISS_STATES = ("Ended", "Declined", "Cancelled", "Timed Out", "Failed")


def enqueue_ring_push(call: Any) -> None:
	"""Queue the ring push after commit so a rolled-back call never rings."""
	if not getattr(call, "recipient", None):
		return
	frappe.enqueue(
		"agora_integration.services.push.send_ring_push",
		enqueue_after_commit=True,
		call=call.name,
	)


def enqueue_call_dismiss(call: Any) -> None:
	"""Queue the dismiss push after commit so a finished call stops ringing."""
	if not getattr(call, "recipient", None):
		return
	frappe.enqueue(
		"agora_integration.services.push.send_call_dismiss",
		enqueue_after_commit=True,
		call=call.name,
	)


def _load_session(call: str) -> Any:
	return frappe.db.get_value(
		"Agora Call Session",
		call,
		["name", "caller", "recipient", "mode", "state", "project", "deadline"],
		as_dict=True,
	)


def _ring_expiration(session: Any) -> int:
	if session.state != "Ringing" or not session.deadline:
		return 0
	return int(get_datetime(session.deadline).replace(tzinfo=ZoneInfo(get_system_timezone())).timestamp())


def send_ring_push(call: str) -> None:
	settings = frappe.get_single("Flutter Utils Settings")
	if not settings.get("enable_firebase_push"):
		return
	if frappe.cache.get_value(_dedupe_key(call)):
		return
	session = _load_session(call)
	if not session or not session.recipient or _ring_expiration(session) <= time():
		return
	registrations = _recipient_registrations(session.recipient, session.project)
	voip = _recipient_voip(session.recipient, session.project)
	if not registrations and not voip:
		return
	if voip:
		_safe_voip(session, voip, "ring", call)
	if registrations:
		_safe_fcm(settings, session, registrations, event="incoming_call", label=call)
	frappe.cache.set_value(_dedupe_key(call), 1, expires_in_sec=DEDUPE_SECONDS)


def send_call_dismiss(call: str) -> None:
	settings = frappe.get_single("Flutter Utils Settings")
	if not settings.get("enable_firebase_push"):
		return
	if frappe.cache.get_value(_dismiss_key(call)):
		return
	session = _load_session(call)
	if not session or not session.recipient:
		return
	registrations = _recipient_registrations(session.recipient, session.project)
	voip = _recipient_voip(session.recipient, session.project)
	if not registrations and not voip:
		return
	if voip:
		_safe_voip(session, voip, "end", call)
	if registrations:
		_safe_fcm(settings, session, registrations, event="call_ended", label=call)
	frappe.cache.set_value(_dismiss_key(call), 1, expires_in_sec=DISMISS_DEDUPE_SECONDS)


def _safe_voip(session: Any, rows: list[Any], action: str, call: str) -> None:
	try:
		_deliver_voip(session, rows, action)
	except Exception:
		frappe.log_error(title="agora_integration.push", message=f"Call VoIP push failed for {call}")


def _safe_fcm(settings: Any, session: Any, registrations: list[Any], *, event: str, label: str) -> None:
	try:
		from firebase_admin import messaging
		from flutter_utils.firebase import get_firebase_app

		_deliver(messaging, get_firebase_app(settings), session, registrations, event=event)
	except Exception:
		frappe.log_error(title="agora_integration.push", message=f"Call push failed for {label}")


def _deliver(
	messaging: Any,
	firebase_app: Any,
	session: Any,
	registrations: list[Any],
	event: str = "incoming_call",
) -> None:
	caller_name = frappe.db.get_value("User", session.caller, "first_name") or "Someone"
	ring = event == "incoming_call"
	if ring:
		expiration = _ring_expiration(session)
		ttl = min(PUSH_TTL_SECONDS, int(expiration - time()))
		if ttl <= 0:
			return
	else:
		ttl = PUSH_TTL_SECONDS
		expiration = int(time()) + ttl
	alert = messaging.ApsAlert(title="Incoming call", body=f"Incoming {session.mode} call") if ring else None
	response = messaging.send_each_for_multicast(
		messaging.MulticastMessage(
			tokens=[row.fcm_token for row in registrations],
			data={
				"type": event,
				"call_id": str(session.name),
				"mode": str(session.mode),
				"name": caller_name,
				"project": str(session.project or ""),
				"state": str(session.state),
			},
			android=messaging.AndroidConfig(
				priority="high",
				ttl=timedelta(seconds=ttl),
			),
			apns=messaging.APNSConfig(
				headers={
					"apns-priority": "10" if ring else "5",
					"apns-push-type": "alert" if ring else "background",
					"apns-expiration": str(expiration),
				},
				payload=messaging.APNSPayload(
					aps=messaging.Aps(
						alert=alert,
						sound="default" if ring else None,
						category=IOS_CALL_CATEGORY if ring else None,
						content_available=True,
					)
				),
			),
		),
		app=firebase_app,
	)
	_handle_responses(messaging, session, registrations, response)


def _handle_responses(messaging: Any, session: Any, registrations: list[Any], response: Any) -> None:
	"""Log per-token delivery failures and disable permanently dead devices."""
	results = getattr(response, "responses", None)
	if not isinstance(results, (list, tuple)):
		return
	failed: list[str] = []
	for row, result in zip(registrations, results, strict=True):
		if getattr(result, "success", True):
			continue
		exception = getattr(result, "exception", None)
		code = str(getattr(exception, "code", "") or type(exception).__name__)
		failed.append(code)
		if isinstance(exception, messaging.UnregisteredError):
			frappe.db.set_value(
				REGISTRATION_DOCTYPE,
				{
					"name": row.name,
					"fcm_token": row.fcm_token,
					"push_last_seen_at": row.push_last_seen_at,
				},
				"push_enabled",
				0,
				update_modified=False,
			)
	if not failed:
		return
	frappe.log_error(
		title="agora_integration.push",
		message=(
			f"Call push {session.name}: {len(failed)} of {len(registrations)} token(s) failed "
			f"({', '.join(sorted(set(failed)))})."
		),
	)


def _deliver_voip(session: Any, rows: list[Any], action: str) -> None:
	from agora_integration.services import apns

	payload = apns.build_payload(
		call_id=str(session.name),
		name=frappe.db.get_value("User", session.caller, "first_name") or "Someone",
		mode=str(session.mode),
		handle=str(session.caller or ""),
		action=action,
	)
	expiration = _ring_expiration(session) if action == "ring" else None
	dead = apns.send_voip_push([row.voip_token for row in rows], payload, expires_at=expiration)
	for row in rows:
		if row.voip_token in dead:
			frappe.db.set_value(VOIP_REGISTRATION_DOCTYPE, row.name, "voip_enabled", 0, update_modified=False)


def _recipient_registrations(user: str, project: str | None) -> list[Any]:
	filters: dict[str, Any] = {"user": user, "enabled": 1, "push_enabled": 1}
	if project:
		filters["app"] = project
	return [
		row
		for row in frappe.get_all(
			REGISTRATION_DOCTYPE, filters=filters, fields=["name", "fcm_token", "push_last_seen_at"]
		)
		if row.fcm_token
	]


def _recipient_voip(user: str, project: str | None) -> list[Any]:
	return recipient_voip_devices(user, project)


def _dedupe_key(call_id: str) -> str:
	return f"agora_integration:call_push:{call_id}"


def _dismiss_key(call_id: str) -> str:
	return f"agora_integration:call_dismiss:{call_id}"
