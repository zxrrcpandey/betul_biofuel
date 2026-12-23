"""v2.50.0 exec session extension — test harness (demo only, NEVER production).

Exercises the executable core of the 56-scenario plan: kill-switch postures,
cookie hook, per-session expiry stamp, hourly touch job (per-session activity
bound, tz sanity, revocation race), and the core resume-threshold semantics —
using SYNTHETIC sessions and dedicated test users only; real sessions are
never read or written.

Usage (demo):
    cd /home/frappe/frappe-bench/sites
    sudo -u frappe env FRAPPE_SITE=betulbiofuel.mkasystem.com \
        /home/frappe/frappe-bench/env/bin/python \
        ../apps/trustbit_ethanol/trustbit_ethanol/ts_gate_entry/tests/test_session_extend.py

Exit code: 0 = all passed, 1 = failures.
"""

import atexit
import os
import sys

import frappe

SITE = os.environ.get("FRAPPE_SITE") or "betulbiofuel.mkasystem.com"
frappe.init(site=SITE)
frappe.connect()
frappe.set_user("Administrator")

from frappe.auth import CookieManager  # noqa: E402
from frappe.sessions import (  # noqa: E402
    Session,
    delete_session,
    get_expired_threshold,
    get_expiry_in_seconds,
)
from frappe.utils import add_to_date, now, time_diff_in_seconds  # noqa: E402

from trustbit_ethanol.ts_gate_entry import ts_session_extend as tse  # noqa: E402

CEO_USER = "session_extend_ceo@test.local"
CTRL_USER = "session_extend_ctrl@test.local"
results = {"passed": 0, "failed": 0, "errors": []}
synthetic_sids = []


def test(name, fn):
    try:
        fn()
        results["passed"] += 1
        sys.stdout.write(".")
    except Exception as e:
        results["failed"] += 1
        results["errors"].append({"test": name, "error": str(e)[:400]})
        sys.stdout.write("F")
    sys.stdout.flush()


def _assert(cond, msg="assertion failed"):
    if not cond:
        raise AssertionError(msg)


def make_user(email, role):
    if not frappe.db.exists("User", email):
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "SessExt Test",
                "user_type": "System User",
                "send_welcome_email": 0,
                "roles": [{"role": role}],
            }
        ).insert(ignore_permissions=True)
    frappe.db.commit()


def raw_session(user, lastupdate_ago_sec, real_activity_ago_sec, sessiondata=None, stamp="168:00:00"):
    """INSERT a synthetic tabSessions row; returns sid. Default stamp mimics a
    row the feature itself stamped (post-F1, only those get touched)."""
    sid = "tse-test-" + frappe.generate_hash(length=20)
    data = sessiondata or str(
        {
            "user": user,
            "last_updated": add_to_date(now(), seconds=-real_activity_ago_sec, as_string=True, as_datetime=True),
            "session_expiry": stamp,
        }
    )
    frappe.db.sql(
        "insert into tabSessions (sid, user, sessiondata, lastupdate, status) values (%s,%s,%s,%s,'Active')",
        (sid, user, data, add_to_date(now(), seconds=-lastupdate_ago_sec, as_string=True, as_datetime=True)),
    )
    frappe.db.commit()
    synthetic_sids.append(sid)
    return sid


def lastupdate_of(sid):
    return frappe.db.sql("select lastupdate from tabSessions where sid=%s", sid)[0][0]


def conf_on(days=7):
    frappe.conf[tse._CONF_KEY] = days


def conf_off():
    frappe.conf.pop(tse._CONF_KEY, None)


_cleaned = {"done": False}


def cleanup():
    if _cleaned["done"]:
        return
    _cleaned["done"] = True
    print("\n\n=== CLEANUP ===")
    conf_off()
    for sid in synthetic_sids:
        try:
            frappe.db.sql("delete from tabSessions where sid=%s", sid)
            frappe.cache.hdel("session", sid)
            frappe.cache.hdel("last_db_session_update", sid)
        except Exception:
            pass
    for u in (CEO_USER, CTRL_USER):
        try:
            # belt-and-braces: also delete by USER, so Session.start() rows can
            # never orphan (the 30 Aug F4 debris class)
            frappe.db.sql("delete from tabSessions where user=%s", u)
            if frappe.db.exists("User", u):
                frappe.delete_doc("User", u, force=True, ignore_permissions=True)
        except Exception as e:
            print("cleanup warn:", u, str(e)[:120])
    try:
        frappe.db.commit()
    except Exception:
        pass
    print("Removed synthetic sessions + test users (%d sids tracked)" % len(synthetic_sids))


# S-6: cleanup must run even if the harness aborts outside a test() wrapper —
# registered BEFORE the first user is created so no fixture can orphan
atexit.register(cleanup)
make_user(CEO_USER, "CEO")
make_user(CTRL_USER, "Stores User")

print("\n[A] Kill switch / helpers")
test("days: absent=0", lambda: (conf_off(), _assert(tse._extended_days() == 0))[-1])
test("days: zero=0", lambda: (conf_on(0), _assert(tse._extended_days() == 0))[-1])
test("days: garbage=0", lambda: (conf_on("abc"), _assert(tse._extended_days() == 0))[-1])
test("days: negative=0", lambda: (conf_on(-1), _assert(tse._extended_days() == 0))[-1])
test("days: 7=7", lambda: (conf_on(7), _assert(tse._extended_days() == 7))[-1])
test("days: 999 clamped", lambda: (conf_on(999), _assert(tse._extended_days() == tse._MAX_DAYS))[-1])
test("stamp format + roundtrip", lambda: _assert(
    tse._expiry_stamp(7) == "168:00:00" and get_expiry_in_seconds("168:00:00") == 604800
))
test("stamp regex rejects junk", lambda: _assert(not tse._STAMP_RE.match("7 00:00:00") and not tse._STAMP_RE.match("168:0:0")))

print("\n[B] Cookie hook")


def cookie_env(user, sid="a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c"):
    frappe.local.cookie_manager = CookieManager()
    frappe.local.session = frappe._dict({"user": user, "sid": sid, "data": frappe._dict()})
    return frappe.local.cookie_manager


def test_cookie_exec():
    conf_on(7)
    cm = cookie_env(CEO_USER)
    tse.extend_exec_session_cookie()
    _assert(cm.cookies.get("sid", {}).get("max_age") == 604800, "exec cookie not extended")


def test_cookie_ctrl():
    conf_on(7)
    cm = cookie_env(CTRL_USER)
    tse.extend_exec_session_cookie()
    _assert("sid" not in cm.cookies, "non-exec cookie must be untouched")


def test_cookie_off():
    conf_off()
    cm = cookie_env(CEO_USER)
    tse.extend_exec_session_cookie()
    _assert("sid" not in cm.cookies, "feature off must be a no-op")


def test_cookie_guest():
    conf_on(7)
    cm = cookie_env("Guest", sid="Guest")
    tse.extend_exec_session_cookie()
    _assert("sid" not in cm.cookies, "Guest must be untouched")


def test_cookie_logout_path():
    conf_on(7)
    cm = cookie_env(CEO_USER)
    cm.to_delete.append("sid")
    tse.extend_exec_session_cookie()
    _assert("sid" not in cm.cookies, "logout response must not re-arm the cookie")


def test_cookie_no_manager():
    conf_on(7)
    if hasattr(frappe.local, "cookie_manager"):
        del frappe.local.cookie_manager
    tse.extend_exec_session_cookie()  # must not raise (OPTIONS preflight path)


def test_cookie_fault_injection():
    conf_on(7)
    cookie_env(CEO_USER)
    orig = tse._is_exec
    tse._is_exec = lambda u: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        tse.extend_exec_session_cookie()  # must swallow
    finally:
        tse._is_exec = orig


def test_cookie_sid_shape():
    # S-1: frappe.set_user() overwrites session.sid with the USERNAME — the
    # hook must refuse anything not shaped like a real session hash
    conf_on(7)
    cm = cookie_env(CEO_USER, sid=CEO_USER)
    tse.extend_exec_session_cookie()
    _assert("sid" not in cm.cookies, "username-shaped sid must never be re-issued")
    cm = cookie_env(CEO_USER, sid="not-a-hex-sid!")
    tse.extend_exec_session_cookie()
    _assert("sid" not in cm.cookies, "non-hex sid must never be re-issued")


def test_cookie_administrator():
    conf_on(7)
    cm = cookie_env("Administrator")
    tse.extend_exec_session_cookie()
    _assert("sid" not in cm.cookies, "Administrator must be excluded from cookie extension")


test("exec gets 7d cookie", test_cookie_exec)
test("control keeps vanilla", test_cookie_ctrl)
test("off = no-op", test_cookie_off)
test("guest untouched", test_cookie_guest)
test("logout not re-armed", test_cookie_logout_path)
test("no cookie_manager tolerated", test_cookie_no_manager)
test("hook swallows exceptions", test_cookie_fault_injection)
test("S-1 sid shape guard", test_cookie_sid_shape)
test("Administrator excluded", test_cookie_administrator)

print("\n[C] Login stamp")


def real_session(user):
    frappe.form_dict["sid"] = "Guest"
    # Session.__init__ already start()s when resume=False — calling start()
    # again mints a SECOND sid whose row orphans (30 Aug code-tester finding)
    s = Session(user=user, resume=False, full_name="SessExt Test", user_type="System User")
    synthetic_sids.append(s.sid)
    frappe.local.session_obj = s
    frappe.local.session = s.data
    return s


def stamped_value(sid):
    raw = frappe.db.sql("select sessiondata from tabSessions where sid=%s", sid)
    data = frappe._dict(frappe.safe_eval(raw[0][0])) if raw else frappe._dict()
    return data.get("session_expiry")


def test_stamp_exec():
    conf_on(7)
    s = real_session(CEO_USER)
    tse.stamp_exec_session_expiry()
    _assert(stamped_value(s.sid) == "168:00:00", "stamp not persisted to DB")
    cached = frappe.cache.hget("session", s.sid)
    _assert(cached and cached["data"].get("session_expiry") == "168:00:00", "stamp not in redis")


def test_stamp_ctrl():
    conf_on(7)
    s = real_session(CTRL_USER)
    tse.stamp_exec_session_expiry()
    _assert(stamped_value(s.sid) == "06:00:00", "non-exec must keep the global stamp")


def test_stamp_force_pw():
    conf_on(7)
    frappe.db.set_value("User", CEO_USER, "ts_force_password_change", 1, update_modified=False)
    frappe.db.commit()
    try:
        s = real_session(CEO_USER)
        tse.stamp_exec_session_expiry()
        _assert(stamped_value(s.sid) == "06:00:00", "forced-reset login must not be extended")
    finally:
        frappe.db.set_value("User", CEO_USER, "ts_force_password_change", 0, update_modified=False)
        frappe.db.commit()


def test_stamp_fault_injection():
    conf_on(7)
    real_session(CEO_USER)
    frappe.local.session_obj = None  # broken state
    tse.stamp_exec_session_expiry()  # must not raise (login must survive)


test("stamp persisted DB+redis", test_stamp_exec)
test("control not stamped", test_stamp_ctrl)
test("force-pw login not stamped", test_stamp_force_pw)
test("stamp hook swallows exceptions", test_stamp_fault_injection)

print("\n[D] Touch job")


def test_touch_job():
    conf_on(7)
    fresh = raw_session(CEO_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=2 * 3600)
    stale = raw_session(CEO_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=8 * 86400)
    ctrl = raw_session(CTRL_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=2 * 3600)
    before_active = frappe.db.get_value("User", CEO_USER, "last_active")
    frappe.cache.hdel("session", fresh)
    tse.touch_exec_sessions()
    idle_after = time_diff_in_seconds(now(), str(lastupdate_of(fresh)))
    _assert(idle_after < 600, "fresh exec session not touched (or tz skew: %ss)" % idle_after)
    _assert(time_diff_in_seconds(now(), str(lastupdate_of(stale))) > 4 * 3600, "8d-idle session must NOT be touched")
    _assert(time_diff_in_seconds(now(), str(lastupdate_of(ctrl))) > 4 * 3600, "control session must NOT be touched")
    _assert(str(frappe.db.get_value("User", CEO_USER, "last_active")) == str(before_active), "last_active must be untouched")
    _assert(frappe.cache.hget("session", fresh) is None, "job must never write the session cache")


def test_touch_revocation_race():
    conf_on(7)
    sid = raw_session(CEO_USER, lastupdate_ago_sec=3600, real_activity_ago_sec=3600)
    delete_session(sid, reason="User Manually Logged Out")
    frappe.db.commit()
    tse.touch_exec_sessions()
    _assert(not frappe.db.sql("select sid from tabSessions where sid=%s", sid), "revoked session resurrected")
    _assert(frappe.cache.hget("session", sid) is None, "revoked session back in cache")


def test_touch_corrupt_row():
    conf_on(7)
    good = raw_session(CEO_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=1800)
    raw_session(CEO_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=1800, sessiondata="{broken")
    tse.touch_exec_sessions()
    _assert(time_diff_in_seconds(now(), str(lastupdate_of(good))) < 600, "corrupt row aborted the sweep")


def test_touch_off():
    conf_off()
    sid = raw_session(CEO_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=1800)
    tse.touch_exec_sessions()
    _assert(time_diff_in_seconds(now(), str(lastupdate_of(sid))) > 4 * 3600, "off job must not touch")


def test_touch_idempotent():
    conf_on(7)
    tse.touch_exec_sessions()
    tse.touch_exec_sessions()  # second run must not raise


def test_touch_unstamped_excluded():
    # F1: rows the feature did not itself stamp (pre-deploy sessions,
    # Administrator, force-password-change logins) must NOT be touched
    conf_on(7)
    sid = raw_session(CEO_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=1800, stamp="06:00:00")
    tse.touch_exec_sessions()
    _assert(
        time_diff_in_seconds(now(), str(lastupdate_of(sid))) > 4 * 3600,
        "unstamped row must NOT be touched",
    )


test("per-session bound + tz + cache/last_active invariants", test_touch_job)
test("revocation race: no resurrection", test_touch_revocation_race)
test("corrupt sessiondata skipped", test_touch_corrupt_row)
test("off = no touch", test_touch_off)
test("idempotent re-run", test_touch_idempotent)
test("F1 unstamped rows excluded", test_touch_unstamped_excluded)

print("\n[E] Resume-threshold semantics (core functions, not reimplementations)")


def test_cache_path_semantics():
    seven_h = time_diff_in_seconds(now(), add_to_date(now(), hours=-7, as_string=True, as_datetime=True))
    _assert(seven_h < get_expiry_in_seconds("168:00:00"), "7h idle must survive a 168h stamp")
    _assert(seven_h > get_expiry_in_seconds("06:00:00"), "7h idle must exceed the 6h stamp")


def test_db_path_semantics():
    conf_on(7)
    sid = raw_session(CEO_USER, lastupdate_ago_sec=5 * 3600, real_activity_ago_sec=1800)
    tse.touch_exec_sessions()
    alive = frappe.db.sql(
        "select sid from tabSessions where sid=%s and lastupdate > %s", (sid, get_expired_threshold())
    )
    _assert(alive, "touched row must pass the DB-resume threshold")
    stale = raw_session(CTRL_USER, lastupdate_ago_sec=7 * 3600, real_activity_ago_sec=7 * 3600)
    dead = frappe.db.sql(
        "select sid from tabSessions where sid=%s and lastupdate > %s", (stale, get_expired_threshold())
    )
    _assert(not dead, "7h-stale untouched row must fail the DB-resume threshold")


test("cache-path expiry math", test_cache_path_semantics)
test("DB-path threshold behaviour", test_db_path_semantics)

# ═════════ CLEANUP ═════════
cleanup()

print("\n" + "=" * 60)
print("SESSION EXTEND TEST RESULTS")
print("Total: %d | Passed: %d | Failed: %d" % (results["passed"] + results["failed"], results["passed"], results["failed"]))
for err in results["errors"]:
    print("  FAIL %(test)s: %(error)s" % err)
sys.exit(1 if results["failed"] else 0)
