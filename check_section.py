#!/usr/bin/env python3
"""
Watches a Stanford course section on ExploreCourses and sends a phone
notification (through a Discord webhook, and/or the ntfy app) when a
seat opens up.

It never logs in to anything and never enrolls you. It only reads the
public course catalog and tells you to go enroll in Axess yourself.

Settings come from environment variables, set in watch.yml:
  COURSE_SUBJECT, COURSE_CODE, SECTION_COMPONENT, SECTION_NUMBER,
  SECTION_TERM, REMIND_MINUTES, DISCORD_WEBHOOK_URL, NTFY_TOPIC, TEST_NOTIFY
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SUBJECT = os.environ.get("COURSE_SUBJECT", "BIO").strip()
CODE = os.environ.get("COURSE_CODE", "199A").strip()
COMPONENT = os.environ.get("SECTION_COMPONENT", "LEC").strip()
SECTION = os.environ.get("SECTION_NUMBER", "01").strip()
TERM = os.environ.get("SECTION_TERM", "Winter").strip()  # "" = any term
ACADEMIC_YEAR = os.environ.get("ACADEMIC_YEAR", "").strip()  # e.g. 20262027; "" = current
REMIND_MINUTES = int(os.environ.get("REMIND_MINUTES", "30") or 0)
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TEST_NOTIFY = os.environ.get("TEST_NOTIFY", "").strip().lower() == "true"
MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

FAILURE_ALERT_AFTER = 6  # consecutive failed checks (~30 min) before warning you
STATE_FILE = "state.json"
SEARCH_URL = "https://explorecourses.stanford.edu/search"
XML_VIEWS = ["xml-20140630", "xml-20200810"]  # tried in order
ENROLL_URL = "https://axess.stanford.edu"
USER_AGENT = "Mozilla/5.0 (compatible; personal-section-watcher)"
LABEL = f"{SUBJECT} {CODE} {COMPONENT} {SECTION}"


# ---------- fetching and parsing ----------

def fetch_xml(view):
    params = {
        "view": view,
        "filter-coursestatus-Active": "on",
        "q": f"{SUBJECT} {CODE}",
        "page": "0",
    }
    if ACADEMIC_YEAR:
        params["academicYear"] = ACADEMIC_YEAR
    url = SEARCH_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def _norm(s):
    return (s or "").replace(" ", "").upper()


def _text(elem, name):
    return (elem.findtext(name) or "").strip()


def _num(elem, *names):
    for name in names:
        t = elem.findtext(name)
        if t is not None and t.strip():
            try:
                return int(t.strip())
            except ValueError:
                pass
    return None


def _schedule_text(sec):
    parts = []
    for s in sec.iter("schedule"):
        days = " ".join(_text(s, "days").split())
        start, end = _text(s, "startTime"), _text(s, "endTime")
        if days or start:
            parts.append(f"{days} {start}-{end}".strip())
    return "; ".join(parts) or "time TBA"


def find_sections(xml_bytes):
    """Return (matching sections, every section seen for this course)."""
    root = ET.fromstring(xml_bytes)
    for el in root.iter():  # drop any XML namespaces
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]

    matches, seen = [], []
    for course in root.iter("course"):
        if _norm(_text(course, "subject")) != _norm(SUBJECT):
            continue
        if _norm(_text(course, "code")) != _norm(CODE):
            continue
        for sec in course.iter("section"):
            info = {
                "term": _text(sec, "term"),
                "component": _text(sec, "component"),
                "section": _text(sec, "sectionNumber"),
                "enrolled": _num(sec, "currentClassSize", "numEnrolled"),
                "capacity": _num(sec, "maxClassSize", "maxEnrolled"),
                "waitlist": _num(sec, "currentWaitlistSize", "numWaitlist"),
                "waitlist_max": _num(sec, "maxWaitlistSize", "maxWaitlist"),
                "status": _text(sec, "enrollStatus"),
                "times": _schedule_text(sec),
            }
            seen.append(info)
            if (
                info["component"].upper() == COMPONENT.upper()
                and info["section"].lstrip("0") == SECTION.lstrip("0")
                and (not TERM or TERM.lower() in info["term"].lower())
            ):
                matches.append(info)
    return matches, seen


def get_target_sections():
    last_err = None
    for view in XML_VIEWS:
        try:
            matches, seen = find_sections(fetch_xml(view))
        except Exception as e:  # network error, or the page wasn't XML
            last_err = e
            continue
        if matches:
            for m in matches:
                if m["enrolled"] is None and m["capacity"] is None and not m["status"]:
                    raise ValueError(
                        "Found the section but couldn't read its enrollment numbers. "
                        "ExploreCourses may have changed its format."
                    )
            return matches
        if seen:
            listing = "\n".join(
                f"  {s['term']} | {s['component']} {s['section']} | {s['times']}" for s in seen
            )
            where = f" in {TERM}" if TERM else ""
            raise LookupError(
                f"Found {SUBJECT} {CODE}, but no {COMPONENT} {SECTION} section{where}. "
                f"Sections listed:\n{listing}"
            )
    if last_err:
        raise last_err
    raise LookupError(f"Couldn't find {SUBJECT} {CODE} on ExploreCourses.")


def is_open(s):
    if s["capacity"]:
        return s["enrolled"] is not None and s["enrolled"] < s["capacity"]
    return s["status"].lower() == "open"


def describe(s):
    wl = ""
    if s["waitlist_max"]:
        wl = f", waitlist {s['waitlist']}/{s['waitlist_max']}"
    return (
        f"{s['term']} {s['component']} {s['section']} ({s['times']}): "
        f"{s['enrolled']}/{s['capacity']} enrolled{wl}, status: {s['status'] or 'unknown'}"
    )


# ---------- notifications and state ----------

def _post(url, data, headers):
    headers = {"User-Agent": USER_AGENT, **headers}  # Discord rejects Python's default agent
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from None


def _send_discord(title, message, priority, click):
    loud = priority in ("urgent", "high")
    content = f"**{title}**\n{message}"
    if click:
        content += f"\n<{click}>"  # angle brackets = clickable link without a big preview
    if loud:
        content = "@everyone " + content  # a ping notifies even if the server is muted to @mentions
    payload = {
        "content": content[:2000],
        "allowed_mentions": {"parse": ["everyone"] if loud else []},
    }
    _post(DISCORD_WEBHOOK_URL, json.dumps(payload).encode("utf-8"),
          {"Content-Type": "application/json"})


def _send_ntfy(title, message, priority, tags, click):
    headers = {"Title": title, "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if click:
        headers["Click"] = click
    _post("https://ntfy.sh/" + urllib.parse.quote(NTFY_TOPIC), message.encode("utf-8"), headers)


def notify(title, message, priority="default", tags=None, click=None):
    """Send to every destination that's set up. Returns True if any worked."""
    if not DISCORD_WEBHOOK_URL and not NTFY_TOPIC:
        print(f"[no notification destination set, so nothing sent] {title}: {message}")
        return False
    ok = False
    if DISCORD_WEBHOOK_URL:
        try:
            _send_discord(title, message, priority, click)
            print(f"Sent Discord notification: {title}")
            ok = True
        except Exception as e:
            print(f"Couldn't send Discord notification: {e}")
    if NTFY_TOPIC:
        try:
            _send_ntfy(title, message, priority, tags, click)
            print(f"Sent ntfy notification: {title}")
            ok = True
        except Exception as e:
            print(f"Couldn't send ntfy notification: {e}")
    return ok


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(old, new):
    if new == old:
        return
    with open(STATE_FILE, "w") as f:
        json.dump(new, f)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write("changed=true\n")


# ---------- main ----------

def main():
    state = load_state()
    new_state = dict(state)
    problems = []

    if not DISCORD_WEBHOOK_URL and not NTFY_TOPIC:
        problems.append(
            "No notification destination is set. Add the DISCORD_WEBHOOK_URL secret "
            "(or NTFY_TOPIC) in GitHub."
        )
        print("WARNING: " + problems[-1])

    try:
        sections = get_target_sections()
    except Exception as e:
        print(f"ERROR: {e}")
        failures = state.get("failures", 0) + 1
        new_state["failures"] = failures
        if failures == FAILURE_ALERT_AFTER:
            notify(
                f"{LABEL} watcher is having trouble",
                f"The last {failures} checks failed: {e}\n"
                "Check the class manually for now, and look at the GitHub Actions log.",
                priority="high",
                tags="warning",
            )
        if TEST_NOTIFY:
            notify(f"Test: {LABEL} watcher hit a problem", str(e), tags="warning")
        save_state(state, new_state)
        # Scheduled runs exit cleanly so GitHub doesn't email you every 5 minutes.
        return 1 if MANUAL_RUN else 0

    new_state["failures"] = 0
    any_open = any(is_open(s) for s in sections)
    summary = "\n".join(describe(s) for s in sections)
    print(summary)
    print("Result: OPEN SEAT" if any_open else "Result: full")

    if TEST_NOTIFY:
        if not notify(f"Test: {LABEL} watcher is working", "Right now:\n" + summary,
                      priority="urgent", tags="white_check_mark"):
            problems.append("The test notification didn't go through.")

    now = time.time()
    was_open = state.get("open", False)
    if any_open:
        reminder_due = REMIND_MINUTES > 0 and now - state.get("last_alert", 0) >= REMIND_MINUTES * 60
        if not was_open or reminder_due:
            title = f"{LABEL} has an open seat!" if not was_open else f"{LABEL} still has an open seat"
            notify(
                title,
                summary + "\n\nGo enroll in Axess now:",
                priority="urgent",
                tags="rotating_light",
                click=ENROLL_URL,
            )
            new_state["last_alert"] = now
    elif was_open:
        notify(f"{LABEL} is full again", summary, priority="low", tags="no_entry")

    new_state["open"] = any_open
    save_state(state, new_state)

    if problems and MANUAL_RUN:
        print("\n".join("PROBLEM: " + p for p in problems))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
