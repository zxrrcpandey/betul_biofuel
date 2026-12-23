# Copyright (c) 2026, Trustbit Software and contributors
# v2.50.0 — CEO/MD extended idle sessions (exec PWA).
#
# Frappe has ONE global idle window (System Settings session_expiry, live
# '06:00' on both sites), so the /exec PWA logs executives out every 6 idle
# hours. This module gives holders of role CEO or MD an N-day idle window
# while every other user keeps the global one. Four things kill a session;
# three mechanisms cover them all:
#
#   sid cookie (auth.py init_cookies, max_age = global) ....... after_request
#       hook re-issues the cookie with the longer max_age — after_request
#       hooks run at app.py:152, BEFORE process_response()/flush_cookies at
#       app.py:158, and CookieManager.cookies is a plain dict, so the later
#       write wins.
#   cache resume (sessions.py:358 honours the PER-SESSION session_expiry
#       stamped into session data at login) .................... login hook
#       stamps "168:00:00" and persists it via session_obj.update(force=True)
#       (the same pattern generate_csrf_token uses) — mutating the dict alone
#       is NOT durable, the DB/cache copies are flushed before
#       on_session_creation runs.
#   DB resume + midnight reaper (both gate on tabSessions.lastupdate against
#       the GLOBAL threshold) .................................. hourly job
#       slides lastupdate, bounded per row by that session's OWN real
#       activity (sessiondata['last_updated'], which this job never writes).
#
# Fail postures: the feature never ARMS unless site_config carries
# ts_exec_session_days >= 1 (missing/0/garbage = OFF — this weakens auth, so
# it must never arm itself). S-2 caveat: switching OFF stops new extensions
# but already-stamped sessions keep their long expiry until they die or are
# cleared — full rollback = key off + clear_sessions(user, force=True) for
# the exec accounts (see the feature doc runbook). Every entry point is fail-soft: after_request
# runs on EVERY request and on_session_creation has no framework net
# (see ts_exec_login_alert.py) — an uncaught raise there is a site-wide
# login outage.
#
# HARD INVARIANTS (revocation integrity — do not "improve" these away):
#   * never write frappe.cache "session"/"last_db_session_update" here and
#     never call Session.update() for touched rows — a cache write racing a
#     revocation would resurrect a session whose DB row is already deleted;
#   * never write tabUser.last_active — it drives the Usage Report inactive
#     buckets and the PWA Usage tab;
#   * never log a sid — it is a bearer credential (Error Log is readable by
#     every System Manager).

import re

import frappe
from frappe.utils import add_to_date, cint, now, time_diff_in_seconds

_EXEC_ROLES = ("CEO", "MD")  # role-driven, never a hardcoded account list (L221)
_CONF_KEY = "ts_exec_session_days"
_MAX_DAYS = 30  # sanity ceiling
_STAMP_RE = re.compile(r"^\d{1,4}:\d{2}:\d{2}$")  # get_expiry_in_seconds needs H*:MM:SS
_SID_RE = re.compile(r"^[a-f0-9]{16,}\Z")  # Session.start sids = generate_hash() lowercase hex
_ROWS_PER_USER_WARN = 50  # get_sessions_to_clear limit(100) is the revocation ceiling
_LOG_THROTTLE_SEC = 3600


def _extended_days():
	"""site_config ts_exec_session_days, validated. 0 == feature OFF (fail-closed)."""
	try:
		days = cint(frappe.conf.get(_CONF_KEY))
	except Exception:
		return 0
	if days < 1:
		return 0
	return min(days, _MAX_DAYS)


def _expiry_stamp(days):
	"""Hours-based 'HHH:MM:SS' string or None. A malformed stamp persisted into
	tabSessions.sessiondata would 500 every request of that user (core splits it
	on ':' unguarded) and SURVIVES the kill switch — so validate, never trust."""
	stamp = "%d:00:00" % (days * 24)
	return stamp if _STAMP_RE.match(stamp) else None


def _is_exec(user):
	try:
		return bool(set(frappe.get_roles(user)) & set(_EXEC_ROLES))
	except Exception:
		return False  # fail-closed: cannot verify the role -> no extension


def _throttled_log(title, message):
	"""frappe.log_error at most once per hour per title. Never pass a sid in.
	Mirrors the redis write into frappe.local.cache because set_value with an
	expiry writes redis ONLY, while get_value caches the miss locally (the
	v2.32 D1 dedupe class)."""
	try:
		key = "ts_session_extend:" + title
		if frappe.cache.get_value(key):
			return
		frappe.cache.set_value(key, 1, expires_in_sec=_LOG_THROTTLE_SEC)
		try:
			frappe.local.cache[frappe.cache.make_key(key)] = 1
		except Exception:
			pass
		frappe.log_error(title=title, message=message)
	except Exception:
		pass


def extend_exec_session_cookie(response=None, request=None):
	"""after_request hook: re-issue the sid cookie with the extended max_age for
	CEO/MD. Runs on EVERY request for EVERY user — guard order is the
	performance contract (cheapest first). No DB writes here: the transaction
	is already synced by the time after_request hooks run."""
	try:
		days = _extended_days()
		if not days:
			return
		cookie_manager = getattr(frappe.local, "cookie_manager", None)
		if cookie_manager is None:
			return  # OPTIONS preflight never builds an HTTPRequest (app.py:199)
		session = getattr(frappe.local, "session", None) or {}
		user = session.get("user")
		sid = session.get("sid")
		# Administrator is an ops account, deliberately excluded from every
		# extension mechanism (S-4; get_roles('Administrator') claims all roles)
		if not user or user in ("Guest", "Administrator") or not sid or sid == "Guest":
			return
		# S-1: frappe.set_user() mid-request overwrites session.sid with the
		# USERNAME — re-issuing that as the cookie would clobber the browser's
		# real sid and force-log the exec out. Only ever extend a value shaped
		# like a real session hash.
		if sid == user or not _SID_RE.match(sid):
			return
		if "sid" in getattr(cookie_manager, "to_delete", ()):
			return  # this response is a logout — never re-arm a dying cookie
		if not _is_exec(user):
			return
		# mirrors auth.py init_cookies exactly; only max_age differs
		cookie_manager.set_cookie("sid", sid, max_age=days * 86400, httponly=True)
	except Exception as exc:
		try:  # S-5: a raise while formatting would escape with sid-bearing locals
			_throttled_log(
				"exec session cookie hook failed",
				"user=%s error=%s: %s"
				% (getattr(frappe.session, "user", "?"), type(exc).__name__, str(exc)[:300]),
			)
		except Exception:
			pass


def stamp_exec_session_expiry(login_manager=None):
	"""on_session_creation hook (registered LAST; check_force_password_change
	stays first). Stamps the per-session expiry the cache resume path honours.
	run_trigger has NO exception net — the entire body must be fail-soft."""
	try:
		days = _extended_days()
		if not days:
			return
		user = getattr(frappe.session, "user", None)
		if not user or user in ("Guest", "Administrator"):
			return
		if not _is_exec(user):
			return
		try:
			# no 7-day session on a login that is being forced to reset its password
			if frappe.db.get_value("User", user, "ts_force_password_change"):
				return
		except Exception:
			return  # fail-closed: cannot verify the latch -> no extension
		stamp = _expiry_stamp(days)
		if not stamp:
			return
		session_obj = getattr(frappe.local, "session_obj", None)
		if session_obj is None:
			return
		# frappe.session is session_obj.data; .data is the inner dict that
		# start() seeds with session_expiry (sessions.py:265-273)
		frappe.session.data.session_expiry = stamp
		session_obj.update(force=True)  # persist to tabSessions + redis (sessions.py:204 pattern)
	except Exception as exc:
		try:
			_throttled_log(
				"exec session stamp failed",
				"user=%s error=%s: %s"
				% (getattr(frappe.session, "user", "?"), type(exc).__name__, str(exc)[:300]),
			)
		except Exception:
			pass


def touch_exec_sessions():
	"""Hourly scheduler job: keep CEO/MD session rows above the GLOBAL 6h
	DB-resume/reaper threshold, bounded by each session's OWN last real
	activity. Writes ONLY tabSessions.lastupdate (raw SQL — the table has no
	name/modified column), with Python timestamps (prod SQL NOW() is UTC while
	lastupdate is IST — the v2.45.0 skew class)."""
	try:
		days = _extended_days()
		if not days:
			return
		stamp = _expiry_stamp(days)
		if not stamp:
			return
		users = frappe.get_all(
			"Has Role",
			filters={"role": ["in", list(_EXEC_ROLES)], "parenttype": "User"},
			pluck="parent",
			distinct=True,
		)
		if users:
			users = frappe.get_all(
				"User", filters={"name": ["in", users], "enabled": 1}, pluck="name"
			)
		if not users:
			return
		rows = frappe.db.sql(
			"""select sid, user, sessiondata from tabSessions
			where user in %(users)s order by lastupdate desc limit 200""",
			{"users": users},
			as_dict=True,
		)
		bound_seconds = days * 86400
		base_now = now()
		touched = 0
		per_user = {}
		for i, row in enumerate(rows):
			try:
				per_user[row.user] = per_user.get(row.user, 0) + 1
				data = frappe._dict(frappe.safe_eval(row.sessiondata or "{}"))
				# F1: only touch rows this feature itself stamped — auto-excludes
				# Administrator, force-password-change logins and pre-deploy
				# sessions, whose DB-path lifetime must stay the global 6h.
				# (Changing ts_exec_session_days orphans old stamps; execs just
				# log in once more.)
				if data.get("session_expiry") != stamp:
					continue
				last_real = data.get("last_updated")
				if not last_real:
					continue
				idle = time_diff_in_seconds(base_now, last_real)
				if idle > bound_seconds:
					continue  # genuinely idle past the window: let the reaper have it
				# stagger one second per row so lastupdate never ties across a
				# user's sessions (get_sessions_to_clear orders by it).
				# NB: distinct name — reusing `stamp` here clobbered the F1
				# comparison value and silently skipped every row after the
				# first match (caught by the harness, 30 Aug)
				touch_ts = add_to_date(base_now, seconds=-i, as_string=True, as_datetime=True)
				frappe.db.sql(
					"update tabSessions set lastupdate=%s where sid=%s", (touch_ts, row.sid)
				)
				touched += 1
			except Exception:
				continue  # one corrupt sessiondata blob must not kill the sweep
		for user, count in per_user.items():
			if count > _ROWS_PER_USER_WARN:
				_throttled_log(
					"exec session row count high",
					"user=%s holds %d session rows; clear_sessions limit(100) is the "
					"revocation ceiling — investigate before it is reached" % (user, count),
				)
		if touched:
			frappe.db.commit()
	except Exception as exc:
		try:  # S-5: a raise here would escape into the RQ error handler, which
			# logs a traceback WITH LOCALS — and `rows` holds live sids
			_throttled_log(
				"exec session touch job failed",
				"error=%s: %s" % (type(exc).__name__, str(exc)[:300]),
			)
		except Exception:
			pass
