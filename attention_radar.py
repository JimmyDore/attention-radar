"""Menu bar inbox: Claude Code sessions in Paradev (formerly Superset) that wait for you.

Reads only: the Paradev CLI and host database, Claude Code session files and transcripts,
and optional orchestrator records. Writes only its own state files. Never types into a session:
the only sessions it touches are the ones you click Resume or Pause on.
"""
import datetime as dt
import glob
import html
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field, fields
from typing import Dict, List, Optional

HOME = os.path.expanduser("~")
CONFIG_FILE = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"),
                           "attention-radar", "config.json")
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state"),
                         "attention-radar")
CLI_CANDIDATES = ["~/.paradev/bin/paradev", "~/.paradev/bin/superset", "~/.superset/bin/superset"]
CLI_NAMES = ["paradev", "superset"]

TAIL_BYTES = 512 * 1024
EXCERPT_CHARS = 90
MESSAGE_CHARS = 6000  # a detail view shows the end of a long message: that is where the ask sits
DIALOG_TOOLS = {"AskUserQuestion", "ExitPlanMode"}
PLACEHOLDER_NAMES = {"local", "main"}
RUNNING_STATUSES = {"busy", "shell"}
# Labels a topic session writes in its status file: the first ones want you, the last ones don't.
WANTS_YOU = {"decisions", "approve", "question", "review"}
WANTS_NOTHING = {"working", "quiet"}
# A session you can pause: its turn is over, so killing it loses nothing the transcript lacks.
PAUSABLE_STATUSES = {"idle", "waiting", "shell"}
# How a paused session's binding ends in host.db. Paradev resumes any pane on screen whose binding ended
# "terminal-exited"; a reason it doesn't know keeps a paused pane dead until you resume it.
PAUSED_REASON = "paused"
INTERRUPTED_DAYS = 7
# Claude Code fires each recurring cron at its own fixed delay after the schedule, measured on the
# last tick seen. A tick later than that delay plus this margin was missed.
TICK_GRACE = 15 * 60

NEEDS = "needs"
CHECK = "check"
HIDDEN = "hidden"
HANDED = "handed"  # a worker whose turn ended on a report: it waits on its orchestrator, not on you
INTERRUPTED = "interrupted"


@dataclass
class Config:
    language: str = "en"
    paradev_cli: str = ""
    claude_dir: str = ""
    host_dbs: List[str] = field(default_factory=lambda: ["~/.paradev/host/*/host.db", "~/.superset/host/*/host.db"])
    stale_after_minutes: int = 60
    morning_hour: int = 9
    snooze_hours: List[int] = field(default_factory=lambda: [12, 18])
    ignore_projects: List[str] = field(default_factory=list)
    orchestrators_dir: str = ""
    orchestrators_dirs: List[str] = field(default_factory=list)
    status_dirs: List[str] = field(default_factory=lambda: ["~/.cache/topic-orchestrator/*/status"])
    snooze_file: str = os.path.join(STATE_DIR, "snoozes.json")
    opened_file: str = os.path.join(STATE_DIR, "opened.json")
    focus_file: str = os.path.join(STATE_DIR, "focus.json")
    ignored_file: str = os.path.join(STATE_DIR, "ignored.json")
    dismissed_file: str = os.path.join(STATE_DIR, "dismissed.json")
    paused_file: str = os.path.join(STATE_DIR, "paused.json")
    last_project_file: str = os.path.join(STATE_DIR, "last_project.json")
    demo: bool = False

    @property
    def claude(self):
        return os.path.expanduser(self.claude_dir or os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")

    @property
    def cli(self):
        if self.paradev_cli:
            return os.path.expanduser(self.paradev_cli)
        for path in map(os.path.expanduser, CLI_CANDIDATES):
            if os.access(path, os.X_OK):
                return path
        found = [shutil.which(name) for name in CLI_NAMES]
        return next((path for path in found if path), "paradev")

    @property
    def orchestrator_roots(self):
        return [root for root in [self.orchestrators_dir, *self.orchestrators_dirs] if root]


def load_config(path=None):
    """Defaults, overridden by the JSON file if there is one. A bad file raises, so the menu shows it."""
    path = path or CONFIG_FILE
    if not os.path.exists(path):
        return Config()
    with open(path) as handle:
        data = json.load(handle)
    if "superset_cli" in data:  # the key's name before the app became Paradev
        data.setdefault("paradev_cli", data.pop("superset_cli"))
    known = {f.name for f in fields(Config)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ValueError(f"unknown key(s) in {path}: {', '.join(unknown)}")
    return Config(**data)


TEXTS = {
    "en": {
        "open": "Open workspace",
        "snooze": "Snooze",
        "until": "Until {hour}:00",
        "until_next": "Until its next message",
        "tomorrow": "Tomorrow {hour}:00",
        "inbox_zero": "Inbox zero",
        "check": "to check: silent for {minutes} min",
        "snoozed": "Snoozed ({count})",
        "unsnooze": "Unsnooze",
        "unsnooze_all": "Unsnooze all {count}",
        "legend": "Legend",
        "focus": "Focus on this project",
        "focus_on": "Focus: {project} until {time}",
        "unfocus": "Stop focusing",
        "others": "Other projects  ·  {count}",
        "ignore": "Ignore this project",
        "ignored": "Ignored projects  ·  {count}",
        "ignored_until": "{project} until {time}",
        "unignore": "Stop ignoring",
        "interrupted": "INTERRUPTED  ·  {count}  ·  terminal gone, conversation kept",
        "resume": "Resume",
        "resume_all": "Resume all {count}",
        "dismiss": "Dismiss",
        "pause": "Pause (frees memory)",
        "pause_all": "Pause all {count}",
        "paused": "Paused ({count})",
        "reports": "{count} report(s)",
        "next": "→  Next: {label}",
        "skip": "Skip, come back later",
        "no_match": "No Claude session matched a terminal: did an internal format change?",
        "broken": "Radar broken: {error}",
        "snapshot_failed": "paradev snapshot failed",
        "urgency": ("blocked: dialog or failure", "under 1 h", "1 to 24 h", "over 24 h: finished?"),
    },
    "fr": {
        "open": "Ouvrir le workspace",
        "snooze": "Snoozer",
        "until": "Jusqu'à {hour} h",
        "until_next": "Jusqu'à son prochain message",
        "tomorrow": "Demain {hour} h",
        "inbox_zero": "Inbox zéro",
        "check": "à vérifier : silencieuse depuis {minutes} min",
        "snoozed": "Snoozées ({count})",
        "unsnooze": "Réveiller",
        "unsnooze_all": "Tout réveiller ({count})",
        "legend": "Légende",
        "focus": "Focus sur ce projet",
        "focus_on": "Focus : {project} jusqu'à {time}",
        "unfocus": "Arrêter le focus",
        "others": "Autres projets  ·  {count}",
        "ignore": "Ignorer ce projet",
        "ignored": "Projets ignorés  ·  {count}",
        "ignored_until": "{project} jusqu'à {time}",
        "unignore": "Ne plus ignorer",
        "interrupted": "INTERROMPUES  ·  {count}  ·  terminal fermé, conversation gardée",
        "resume": "Reprendre",
        "resume_all": "Tout reprendre ({count})",
        "dismiss": "Ignorer",
        "pause": "Mettre en pause (libère la mémoire)",
        "pause_all": "Tout mettre en pause ({count})",
        "paused": "En pause ({count})",
        "reports": "{count} rapport(s)",
        "next": "→  Suivant : {label}",
        "skip": "Passer, j'y reviens après",
        "no_match": "Aucune session Claude reliée : format interne changé ?",
        "broken": "Radar en panne : {error}",
        "snapshot_failed": "paradev snapshot a échoué",
        "urgency": ("bloquée : dialogue ou échec", "moins d'1 h", "1 à 24 h", "plus de 24 h : finie ?"),
    },
}

CONFIG = Config()


def configure(config):
    global CONFIG
    CONFIG = config


def text(key, **values):
    table = TEXTS.get(CONFIG.language, TEXTS["en"])
    value = table[key]
    return value.format(**values) if values else value


@dataclass
class Transcript:
    last_ts: Optional[float] = None
    last_ts_raw: str = ""
    last_text: str = ""
    dialog_text: str = ""
    open_dialog: bool = False
    wake_at: Optional[float] = None
    recurring_cron: bool = False
    asks: bool = False  # the turn ended on a question to you
    turn_start: Optional[float] = None  # when the last prompt (yours, a tick, a cron) arrived
    dialog_count: int = 0  # questions in the open AskUserQuestion, 0 for a plan to approve
    handed_off: bool = False  # the last thing the session did was report to its orchestrator
    cron_due: Optional[float] = None  # when the next recurring tick should fire after the last activity
    you_at: Optional[float] = None  # your last message
    held_ask: bool = False  # a turn since your last message ended on a question, even if later turns did not
    held_text: str = ""
    held_at: Optional[float] = None
    held_at_raw: str = ""
    title: str = ""  # the title Claude Code gave the session, which it only puts on the terminal after a turn


@dataclass
class Verdict:
    bucket: str
    rank: int = 1
    kind: str = ""


@dataclass
class Row:
    workspace_id: str
    terminal_id: str
    label: str
    project: str
    verdict: Verdict
    since: Optional[float]
    excerpt: str
    activity: str = ""
    session_id: Optional[str] = None
    pane_id: str = ""
    opened: bool = False
    opened_at: float = 0.0  # when you last opened its current message, 0 if not since it wrote
    agent: str = ""
    status: str = ""  # the Claude session's own status, empty when no session file matched
    topic: str = ""  # the orchestrated topic this session belongs to
    role: str = ""  # "orchestrator" or "worker" within that topic
    reason: str = ""  # what it wants from you: "decisions 5", "approve", "question", "review"…
    hint: str = ""  # the first question or next step, shown on hover
    held: bool = False  # its binding ended as paused: you paused it, however long ago
    message: str = ""  # the whole text the row asks about, for a detail view (Raycast)

    @property
    def title(self):
        return f"{self.reason}  ·  {self.label}" if self.reason else self.label

    @property
    def pausable(self):
        return self.verdict.bucket in (NEEDS, HANDED) and self.status in PAUSABLE_STATUSES


@dataclass
class Radar:
    rows: List[Row] = field(default_factory=list)
    snoozed: List[Row] = field(default_factory=list)
    interrupted: List[Row] = field(default_factory=list)
    paused: List[Row] = field(default_factory=list)
    warning: str = ""


def classify(state, status, transcript, failed, now, activity_at=None, serving=False):
    """Decide where a session goes. `status` is None when no session file matched.

    `shell` means the turn is over but a background shell still runs. That shell is usually work
    Claude waits on, but a dev server never ends: when the turn ended on a question, or every
    background shell is a server listening on a port, the next move is yours."""
    if state == "blocked" or status == "waiting" or transcript.open_dialog:
        return Verdict(NEEDS, 0, "dialog")
    if status == "shell" and (transcript.asks or serving) and not transcript.recurring_cron \
            and not (transcript.wake_at and transcript.wake_at > now):
        return Verdict(NEEDS)
    if status is None:
        return Verdict(HIDDEN) if state in ("working", "starting") else Verdict(NEEDS)
    if status in RUNNING_STATUSES:
        seen = [t for t in (activity_at, transcript.last_ts) if t]
        stale = seen and now - max(seen) > CONFIG.stale_after_minutes * 60
        if stale and not (transcript.wake_at and transcript.wake_at > now):
            return Verdict(CHECK)
        return Verdict(HIDDEN)
    if transcript.recurring_cron:
        return classify_loop(transcript, now)
    if transcript.wake_at and transcript.wake_at > now:
        return Verdict(HIDDEN)
    if failed:
        return Verdict(NEEDS, 0, "failed")
    return Verdict(NEEDS)


def classify_loop(transcript, now):
    """A session that a recurring cron wakes up: between ticks it waits on its cron, not on you.

    A question from any tick since your last message stays in the queue until you answer, even when
    later ticks end on "no change". Without a question it stays hidden until a tick is missed."""
    if transcript.held_ask:
        return Verdict(NEEDS)
    if transcript.cron_due is None:
        stale = transcript.last_ts and now - transcript.last_ts > CONFIG.stale_after_minutes * 60
        return Verdict(CHECK) if stale else Verdict(HIDDEN)
    return Verdict(CHECK) if now > transcript.cron_due + TICK_GRACE else Verdict(HIDDEN)


def _cron_values(spec, low, high):
    values = set()
    for part in spec.split(","):
        span, slash, step = part.partition("/")
        step = int(step) if slash else 1
        if span == "*":
            start, end = low, high
        elif "-" in span:
            start, end = (int(v) for v in span.split("-", 1))
        else:
            start = int(span)
            end = high if slash else start
        if step < 1 or start < low or end > high:
            raise ValueError(spec)
        values.update(range(start, end + 1, step))
    return values


def cron_next(expr, after):
    """Next local time a five-field cron is scheduled strictly after `after`, None if unreadable or over a week off."""
    return _cron_scan(expr, after, 1)


def cron_prev(expr, at):
    """Last local time a five-field cron was scheduled at or before `at`."""
    return _cron_scan(expr, at, -1)


def _cron_scan(expr, start, direction):
    try:
        minute, hour, dom, month, dow = expr.split()
        minutes, hours = _cron_values(minute, 0, 59), _cron_values(hour, 0, 23)
        days, months = _cron_values(dom, 1, 31), _cron_values(month, 1, 12)
        weekdays = {d % 7 for d in _cron_values(dow, 0, 7)}
    except (ValueError, AttributeError):
        return None
    moment = dt.datetime.fromtimestamp(start).replace(second=0, microsecond=0)
    if direction < 0:
        moment += dt.timedelta(minutes=1)
    for _ in range(8 * 24 * 60):
        moment += dt.timedelta(minutes=direction)
        if moment.minute not in minutes or moment.hour not in hours or moment.month not in months:
            continue
        on_day, on_weekday = moment.day in days, (moment.weekday() + 1) % 7 in weekdays
        # Cron's rule: with both day fields restricted, either one matching is enough.
        if (on_day or on_weekday) if dom != "*" and dow != "*" else (on_day and on_weekday):
            return moment.timestamp()
    return None


def tick_due(cron, fired, last_ts):
    """When the next tick of a recurring cron should have arrived, its usual delay included.

    The delay comes from the last tick seen. Without one, allow half a period."""
    expr, prompt = cron
    last = fired.get(prompt.strip()) if prompt else None
    if last:
        scheduled, upcoming = cron_prev(expr, last), cron_next(expr, last)
        return upcoming + (last - scheduled) if scheduled and upcoming else None
    upcoming = cron_next(expr, last_ts) if last_ts else None
    following = upcoming and cron_next(expr, upcoming)
    return upcoming + (following - upcoming) / 2 if following else None


def _from_you(entry, prompt):
    origin = entry.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    return not entry.get("isMeta") and not prompt.lstrip().startswith("<")


def parse_transcript(lines):
    info = Transcript()
    open_ids = set()
    crons = {}  # recurring cron id -> (expression, prompt), None if the CronCreate call fell outside the tail
    exprs = {}  # CronCreate tool_use id -> (expression, prompt)
    fired = {}  # prompt the session did not get from you -> when it last arrived
    asks = handed = False
    asked_at = asked_raw = None
    held = None

    def prompt_arrives(entry, prompt):
        nonlocal held
        if asks:
            held = (info.last_text, asked_at, asked_raw)
        if _from_you(entry, prompt):
            held = None
            info.you_at = info.last_ts
        elif info.last_ts:
            fired[prompt.strip()] = info.last_ts

    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") == "ai-title" and entry.get("aiTitle"):
            info.title = entry["aiTitle"]
        if entry.get("isSidechain") or entry.get("type") not in ("user", "assistant"):
            continue
        stamp = entry.get("timestamp")
        if stamp:
            info.last_ts_raw = stamp
            info.last_ts = _parse_iso(stamp)
        result = entry.get("toolUseResult")
        if isinstance(result, dict) and result.get("scheduledFor"):
            info.wake_at = result["scheduledFor"] / 1000
        if isinstance(result, dict) and result.get("nextFireAt"):
            if result.get("recurring"):
                calls = [b.get("tool_use_id") for b in (entry.get("message") or {}).get("content") or []
                         if isinstance(b, dict) and b.get("type") == "tool_result"]
                crons[result.get("id")] = next((exprs[c] for c in calls if c in exprs), None)
            else:
                info.wake_at = result["nextFireAt"] / 1000
        content = (entry.get("message") or {}).get("content")
        if not isinstance(content, list):
            if entry["type"] == "user" and isinstance(content, str) and content.strip():
                prompt_arrives(entry, content)
                asks = handed = False
                info.turn_start = info.last_ts
            continue
        prompts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if entry["type"] == "user" and prompts:
            prompt_arrives(entry, prompts[0])
            info.turn_start = info.last_ts
        for block in content:
            kind = block.get("type") if isinstance(block, dict) else None
            if kind == "text" and entry["type"] == "assistant" and block.get("text", "").strip():
                info.last_text = block["text"]
                asks = asks_question(block["text"])
                asked_at, asked_raw = info.last_ts, info.last_ts_raw
            elif kind == "tool_use" or (kind == "text" and entry["type"] == "user"):
                asks = False
                handed = kind == "tool_use" and hands_off(block)
            if kind == "tool_use" and block.get("name") == "CronDelete":
                crons.pop((block.get("input") or {}).get("id"), None)
            elif kind == "tool_use" and block.get("name") == "CronCreate":
                made = block.get("input") or {}
                exprs[block.get("id")] = (made.get("cron"), made.get("prompt") or "")
            elif kind == "tool_use" and block.get("name") in DIALOG_TOOLS:
                open_ids.add(block.get("id"))
                questions = (block.get("input") or {}).get("questions") or [{}]
                info.dialog_count = len(questions) if block.get("name") == "AskUserQuestion" else 0
                info.dialog_text = questions[0].get("question", "") if isinstance(questions[0], dict) else ""
            elif kind == "tool_result":
                open_ids.discard(block.get("tool_use_id"))
    info.open_dialog = bool(open_ids)
    info.recurring_cron = bool(crons)
    dues = [d for d in (tick_due(cron, fired, info.last_ts) for cron in crons.values() if cron) if d]
    if dues and len(dues) == len(crons):
        info.cron_due = min(dues)
    if asks:
        held = (info.last_text, asked_at, asked_raw)
    if held:
        info.held_ask = True
        info.held_text, info.held_at, info.held_at_raw = held[0], held[1], held[2] or ""
    info.asks = asks
    info.handed_off = handed
    return info


REPORT = re.compile(r"orch\.py\S*\s+report\s")
REPORT_KIND = re.compile(r"--kind[= ]+[\"']?(\w+)")


def hands_off(block):
    """A report to an orchestrator (`orch.py report`), except `waiting`: that one points the orchestrator back at you."""
    command = (block.get("input") or {}).get("command") if block.get("name") == "Bash" else None
    if not isinstance(command, str) or not REPORT.search(command):
        return False
    kind = REPORT_KIND.search(command)
    return not (kind and kind.group(1) == "waiting")


Q_MARK = re.compile(r"(?:❓\s*\**|\*\*)Q(\d+)\b")
NUMBERED_QUESTION = re.compile(r"^\s*\**(\d+)[.)]\s.*\?\W*$", re.M)
CLOSING_APPROVAL = re.compile(r"\bapprove\b|\b(go|apply|merge|ship|send|deploy|run)\b[^?\n]*\?\W*$", re.I)
ARTIFACT_LINK = re.compile(r"claude\.ai/(?:code/)?artifact/")


def infer_reason(text_):
    """What a turn that ended without a status file wants: numbered questions are decisions,
    a closing go/apply asks for approval, a published artifact asks for a review."""
    numbers = {m.group(1) for m in Q_MARK.finditer(text_)} or set(NUMBERED_QUESTION.findall(text_))
    if numbers:
        return f"decisions {len(numbers)}"
    paragraphs = [p for p in re.split(r"\n\s*\n", text_) if p.strip()]
    if paragraphs and CLOSING_APPROVAL.search(paragraphs[-1].strip()):
        return "approve"
    if ARTIFACT_LINK.search(text_):
        return "review"
    return "question"


def status_reason(status):
    count = status.get("count")
    return f"{status['label']} {count}" if isinstance(count, int) and count > 0 else status["label"]


def load_statuses(patterns=None):
    """Status files topic sessions write each turn, by terminal id and by workspace id (the file name)."""
    statuses = {}
    patterns = CONFIG.status_dirs if patterns is None else patterns
    for pattern in patterns:
        for path in glob.glob(os.path.join(os.path.expanduser(pattern), "*.json")):
            data = _load_json(path)
            if not isinstance(data, dict) or not data.get("label"):
                continue
            workspace = os.path.splitext(os.path.basename(path))[0]
            for key in (workspace, data.get("terminal")):
                if key and data.get("at", 0) >= statuses.get(key, {}).get("at", 0):
                    statuses[key] = data
    return statuses


def asks_question(content):
    """A line outside code blocks that ends with a question mark, markdown and quotes aside."""
    fenced = False
    for raw in content.splitlines():
        if raw.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced and raw.rstrip(" *_`\"'»)").endswith("?"):
            return True
    return False


def _parse_iso(value):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def excerpt(content, limit=EXCERPT_CHARS):
    """End of the last paragraph: that is where the ask sits."""
    paragraphs = [p for p in re.split(r"\n\s*\n", content) if p.strip()]
    tail = paragraphs[-1] if paragraphs else ""
    tail = re.sub(r"[*`#|]", "", " ".join(tail.split())).strip()
    return "…" + tail[-limit:].lstrip() if len(tail) > limit else tail


def clean_title(title):
    return re.sub(r"^[^\w«\"']+", "", html.unescape(title or "")).strip()


def next_morning(now):
    tomorrow = dt.datetime.fromtimestamp(now).date() + dt.timedelta(days=1)
    return dt.datetime.combine(tomorrow, dt.time(CONFIG.morning_hour)).timestamp()


def is_snoozed(snooze, activity, now):
    return bool(snooze) and now < snooze.get("until", 0) and snooze.get("activity") == activity


def _load_json(path):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w") as handle:
        json.dump(data, handle)
    os.replace(temp, path)


def load_snoozes(path=None):
    return _load_json(path or CONFIG.snooze_file)


def load_opened(path=None):
    return _load_json(path or CONFIG.opened_file)


def load_focus(now, path=None):
    """The project to focus on, while its end is still ahead."""
    focus = _load_json(path or CONFIG.focus_file)
    return focus if focus.get("project") and focus.get("until", 0) > now else None


def save_focus(project, until, path=None):
    _save_json(path or CONFIG.focus_file, {"project": project, "until": until} if project else {})


def load_ignored(now, path=None):
    """{project: until} for the projects set aside from the menu, while their end is still ahead."""
    return {k: v for k, v in _load_json(path or CONFIG.ignored_file).items() if v > now}


def save_ignored(project, until, now, path=None):
    """Set a project aside until then, or bring it back when until is None."""
    path = path or CONFIG.ignored_file
    ignored = load_ignored(now, path)
    ignored.pop(project, None)
    if until:
        ignored[project] = until
    _save_json(path, ignored)


def load_dismissed(path=None):
    return _load_json(path or CONFIG.dismissed_file)


def save_dismissed(session_id, now, path=None):
    """Interrupted sessions you chose not to resume. Kept a little longer than they can show."""
    path = path or CONFIG.dismissed_file
    keep = now - (INTERRUPTED_DAYS + 1) * 86400
    dismissed = {k: v for k, v in load_dismissed(path).items() if v > keep}
    dismissed[session_id] = now
    _save_json(path, dismissed)


def is_paused(row, paused):
    """You paused it: the radar remembers the terminal, or host.db says its binding ended paused."""
    return row.terminal_id in paused or row.held


def load_paused(path=None):
    return _load_json(path or CONFIG.paused_file)


def save_paused(terminal_ids, now, path=None):
    """The terminals you paused, so their sessions wait under Paused, apart from the ones a crash killed.
    Keyed by the dead terminal: once resumed, the session runs in another one, and a later crash shows."""
    path = path or CONFIG.paused_file
    keep = now - (INTERRUPTED_DAYS + 1) * 86400
    paused = {k: v for k, v in load_paused(path).items() if v > keep}
    paused.update({terminal_id: now for terminal_id in terminal_ids})
    _save_json(path, paused)


def load_last_project(path=None):
    return _load_json(path or CONFIG.last_project_file).get("project")


def save_last_project(project, now, path=None):
    """The project you last opened a session in: Next stays there while it has something for you."""
    _save_json(path or CONFIG.last_project_file, {"project": project, "at": now})


def save_opened(terminal_id, activity, now, path=None, skipped=False):
    """Remember that this message was opened, so the row drops to the end of its group
    until the session writes again, instead of waiting for the next refresh to clear it.
    A skip goes the same way, marked so it does not count as the session you are looking at."""
    path = path or CONFIG.opened_file
    opened = {k: v for k, v in load_opened(path).items() if v.get("at", 0) > now - 86400}
    opened[terminal_id] = {"activity": activity, "at": now, **({"skipped": True} if skipped else {})}
    _save_json(path, opened)


def current_row(rows, opened):
    """The session you are looking at, as far as the radar can tell: the last one you opened (from Next,
    the menu or Raycast, not a skip), if it is still listed. Paradev does not say which pane is on screen."""
    by_terminal = {r.terminal_id: r for r in rows}
    seen = sorted(((v.get("at", 0), k) for k, v in opened.items() if not v.get("skipped")), reverse=True)
    return next((by_terminal[k] for _, k in seen if k in by_terminal), None)


def snooze_choices(now):
    """(label, until) pairs still in the future: 1 h, 2 h, the configured hours today, tomorrow morning."""
    today = dt.datetime.fromtimestamp(now).date()
    choices = [("1 h", now + 3600), ("2 h", now + 7200)]
    for hour in CONFIG.snooze_hours:
        moment = dt.datetime.combine(today, dt.time(hour)).timestamp()
        if moment > now + 3600:
            choices.append((text("until", hour=hour), moment))
    return choices + [(text("tomorrow", hour=CONFIG.morning_hour), next_morning(now))]


# "Until its next message": a snooze already ends when the session writes again, so this one has
# no real deadline. A week only keeps a session that never speaks again from piling up in snoozes.json.
NEXT_MESSAGE = 7 * 86400


def save_snooze(terminal_id, activity, now, path=None, until=None):
    path = path or CONFIG.snooze_file
    snoozes = {k: v for k, v in load_snoozes(path).items() if v.get("until", 0) > now}
    snoozes[terminal_id] = {"until": until or next_morning(now), "activity": activity}
    _save_json(path, snoozes)


def unsnooze(terminal_ids, path=None):
    """Bring these sessions back into the menu now, before their snooze ends."""
    path = path or CONFIG.snooze_file
    snoozes = load_snoozes(path)
    if any(t in snoozes for t in terminal_ids):
        _save_json(path, {k: v for k, v in snoozes.items() if k not in terminal_ids})


def load_sessions():
    """Live sessions keyed by Paradev terminal id."""
    files = {}
    for path in glob.glob(os.path.join(CONFIG.claude, "sessions", "*.json")):
        try:
            with open(path) as handle:
                data = json.load(handle)
            files[int(data["pid"])] = data
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not files:
        return {}
    output = subprocess.run(
        ["/bin/ps", "eww", "-o", "pid=,command=", "-p", ",".join(map(str, files))],
        capture_output=True, text=True, timeout=10,
    ).stdout
    sessions = {}
    for line in output.splitlines():
        match = re.match(r"\s*(\d+)\s", line)
        terminal = re.search(r"\b(?:PARADEV|SUPERSET)_TERMINAL_ID=(\S+)", line)
        if not (match and terminal):
            continue
        session = files.get(int(match.group(1)))
        current = sessions.get(terminal.group(1))
        if session and (not current or session.get("startedAt", 0) > current.get("startedAt", 0)):
            sessions[terminal.group(1)] = session
    return sessions


SHELLS = {"zsh", "bash", "sh", "fish", "dash"}


def serving_sessions(sessions):
    """Claude pids in status `shell` whose every background shell runs a server listening on TCP.

    Claude Code starts each background shell as a shell child of its own process. A build or a
    `Monitor` has no listening socket and keeps the session hidden; a dev server does not end."""
    pids = {int(s["pid"]) for s in sessions.values() if s.get("status") == "shell" and s.get("pid")}
    if not pids:
        return set()
    try:
        table = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid=,comm="],
                               capture_output=True, text=True, timeout=5).stdout
        listening = subprocess.run(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fp"],
                                   capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return serving_pids(pids, table, listening)


def process_table(table):
    """`ps -o pid=,ppid=,comm=` output -> (children by pid, parent by pid, short name by pid)."""
    children, parents, names = {}, {}, {}
    for line in table.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
            parents[int(parts[0])] = int(parts[1])
            names[int(parts[0])] = os.path.basename(parts[2].strip()).lstrip("-")
    return children, parents, names


def terminal_processes(claude_pid, table):
    """Every process of the terminal a Claude runs in, Claude first, the terminal's own shell last.

    Paradev types `claude` into a login shell, so Claude exiting alone leaves the terminal open and
    tells Paradev the session ended for good. The terminal dying with it is what Paradev reads as a
    crash, and a crash it offers to resume in the same pane."""
    children, parents, names = process_table(table)
    root = claude_pid
    while names.get(parents.get(root)) in SHELLS:
        root = parents[root]
    others = sorted(_descendants(root, children) - {claude_pid})
    return [claude_pid] + others + ([root] if root != claude_pid else [])


def _descendants(pid, children):
    seen, todo = set(), list(children.get(pid, []))
    while todo:
        current = todo.pop()
        if current not in seen:
            seen.add(current)
            todo += children.get(current, [])
    return seen


def serving_pids(pids, table, listening):
    children, _, names = process_table(table)
    servers = {int(l[1:]) for l in listening.splitlines() if l[:1] == "p" and l[1:].isdigit()}

    def serves(pid, depth=0):
        return pid in servers or (depth < 8 and any(serves(c, depth + 1) for c in children.get(pid, [])))

    found = set()
    for pid in pids:
        shells = [c for c in children.get(pid, []) if names.get(c) in SHELLS]
        if shells and all(serves(c) for c in shells):
            found.add(pid)
    return found


def host_db_paths():
    return sorted({os.path.realpath(path) for pattern in CONFIG.host_dbs for path in glob.glob(os.path.expanduser(pattern))})


def load_failed_terminals():
    failed = set()
    for path in host_db_paths():
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
            try:
                rows = connection.execute(
                    "select terminal_id from terminal_agent_bindings"
                    " where last_event_type = 'Failed' and ended_at is null"
                ).fetchall()
            finally:
                connection.close()
            failed.update(row[0] for row in rows)
        except sqlite3.Error:
            continue
    return failed


def load_bindings(now):
    """Recent agent bindings: which session ran in which terminal, and how that ended.
    A session paused at some point keeps all its bindings however old: whether it still waits for you
    to resume it depends on its latest one. A crash waits only a week."""
    bindings = []
    since = (now - INTERRUPTED_DAYS * 86400) * 1000
    for path in host_db_paths():
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
            connection.row_factory = sqlite3.Row
            try:
                rows = connection.execute(
                    "select terminal_id, workspace_id, agent_id, agent_session_id, started_at, last_event_at,"
                    " ended_at, end_reason from terminal_agent_bindings"
                    " where coalesce(ended_at, last_event_at) > ? or agent_session_id in"
                    " (select agent_session_id from terminal_agent_bindings where end_reason = ?)",
                    (since, PAUSED_REASON),
                ).fetchall()
            finally:
                connection.close()
            bindings += [dict(row) for row in rows]
        except sqlite3.Error:
            continue
    return bindings


def interrupted_rows(snapshot, bindings, dismissed=()):
    """Sessions killed with their terminal (shutdown, crash) in a workspace that is still there.

    Right after a reboot the binding is still open with no terminal behind it. Some minutes later
    Paradev sweeps those and closes them as `terminal-exited`, which closing a pane never gives
    (that is `disposed`). Only a session's latest binding counts, and a session is back once a live
    terminal holds it, since resuming from the CLI leaves the old binding open."""
    workspaces = {w["id"]: w for w in snapshot.get("workspaces", []) if w.get("project") not in CONFIG.ignore_projects}
    live = {t["id"] for w in snapshot.get("workspaces", []) for t in w.get("terminals", [])}
    back = {b["agent_session_id"] for b in bindings if b["terminal_id"] in live}
    latest = {}
    for binding in bindings:
        session_id = binding["agent_session_id"]
        if session_id and (session_id not in latest or binding["started_at"] > latest[session_id]["started_at"]):
            latest[session_id] = binding
    rows = []
    for session_id, binding in latest.items():
        killed = binding["end_reason"] in ("terminal-exited", PAUSED_REASON) or (binding["ended_at"] is None and binding["terminal_id"] not in live)
        if not killed or session_id in back or session_id in dismissed or binding["workspace_id"] not in workspaces:
            continue
        workspace = workspaces[binding["workspace_id"]]
        # Several sessions paused in one workspace would all read as its name: their panes keep their titles.
        titles = pane_titles(workspace)
        label = session_label(workspace, titles.get(binding["terminal_id"]), len(titles) > 1)
        row = Row(workspace["id"], binding["terminal_id"], label,
                  workspace.get("project") or "", Verdict(INTERRUPTED), (binding["last_event_at"] or 0) / 1000,
                  "", session_id=session_id)
        row.agent = binding["agent_id"] or "claude"
        row.held = binding["end_reason"] == PAUSED_REASON
        # The pane keeps the dead terminal's id: Paradev resumes the session there when it shows.
        row.pane_id = pane_ids(workspace).get(binding["terminal_id"], "")
        rows.append(row)
    rows.sort(key=lambda r: -(r.since or 0))
    return rows


def _workspace_in(path):
    try:
        with open(path) as handle:
            return json.load(handle).get("workspace")
    except (OSError, ValueError, AttributeError):
        return None


def load_orchestrators(roots=None):
    """Orchestrator terminal -> its topic, its worker workspaces, its unread report count and the
    workspaces whose report it hasn't read yet.

    Each root is a topic folder or holds one folder per topic. A topic folder has orchestrator.json
    {"terminal": ...}, inbox/*.json for reports the orchestrator has not read yet, handled/*.json for
    the ones it has, and optionally workers/*.json {"workspace": ...}. A worker is any workspace
    listed in workers/ or named by a report.
    """
    roots = CONFIG.orchestrator_roots if roots is None else ([roots] if isinstance(roots, str) else roots)
    orchestrators = {}
    for root in filter(None, map(os.path.expanduser, roots)):
        pointers = glob.glob(os.path.join(root, "orchestrator.json")) + \
            glob.glob(os.path.join(root, "*", "orchestrator.json"))
        for pointer in pointers:
            topic = os.path.dirname(pointer)
            try:
                with open(pointer) as handle:
                    data = json.load(handle)
                terminal = data["terminal"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            inbox = glob.glob(os.path.join(topic, "inbox", "*.json"))
            files = [*glob.glob(os.path.join(topic, "workers", "*.json")), *inbox,
                     *glob.glob(os.path.join(topic, "handled", "*.json"))]
            workers = {w for w in map(_workspace_in, files) if w} - {data.get("workspace")}
            orchestrators[terminal] = {"topic": os.path.basename(topic), "workers": workers, "inbox": len(inbox),
                                       "unread": {w for w in map(_workspace_in, inbox) if w}}
            if data.get("workspace"):
                orchestrators[terminal]["workspace"] = data["workspace"]
    return orchestrators


def session_dir(session):
    cwd = re.sub(r"[^A-Za-z0-9]", "-", session.get("cwd", ""))
    return os.path.join(CONFIG.claude, "projects", cwd, session.get("sessionId", ""))


def read_transcript(session):
    return read_transcript_file(session_dir(session) + ".jsonl")


def read_transcript_file(path):
    try:
        with open(path, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read()
    except OSError:
        return Transcript()
    lines = data.decode("utf-8", "replace").splitlines()
    return parse_transcript(lines[1:] if size > TAIL_BYTES else lines)


def newest_subagent_write(session):
    times = []
    for path in glob.glob(os.path.join(session_dir(session), "subagents", "*.jsonl")):
        try:
            times.append(os.path.getmtime(path))
        except OSError:
            continue
    return max(times) if times else None


def _terminal_panes(workspace):
    """The panes holding a terminal, across the main area and the right sidebar."""
    layout = workspace.get("layout") or {}
    tabs = list(layout.get("tabs") or []) + list((layout.get("sidebar") or {}).get("tabs") or [])
    return [pane for tab in tabs for pane in tab.get("panes") or [] if pane.get("terminalId")]


def pane_ids(workspace):
    """terminal id -> pane id."""
    return {pane["terminalId"]: pane.get("id") for pane in _terminal_panes(workspace)}


def pane_titles(workspace):
    """terminal id -> the title its session last gave it. A pane keeps it after its terminal dies."""
    return {pane["terminalId"]: pane.get("terminalTitle") or "" for pane in _terminal_panes(workspace)}


def session_label(workspace, title, shared):
    """The workspace, and the session's own title when the workspace holds several or has no real name."""
    name = workspace.get("name") or ""
    label, title = html.unescape(name), clean_title(title)
    if name in PLACEHOLDER_NAMES and not shared:
        return title or label
    return f"{label} › {title}" if shared and title else label


def terminal_agent(terminal, sessions):
    """The terminal's agent, as Paradev reports it, or a stand-in when a live Claude runs there anyway.

    Paradev drops the agent when a Claude that a session started from its own shell ends: it inherits
    the terminal id and its hooks, so its end reads as the parent's. The parent keeps running unseen."""
    if terminal.get("agent"):
        return terminal["agent"]
    session = sessions.get(terminal.get("id"))
    if session and session.get("kind", "interactive") == "interactive":
        return {"id": "claude", "state": None}
    return None


def build(snapshot, sessions, failed, snoozes, now, read=read_transcript, subagents=newest_subagent_write,
          orchestrators=None, opened=None, bindings=None, dismissed=None, serving=None, paused=None,
          statuses=None):
    radar = Radar()
    for row in interrupted_rows(snapshot, bindings or [], dismissed or {}):
        (radar.paused if is_paused(row, paused or {}) else radar.interrupted).append(row)
    orchestrators = orchestrators or {}
    opened = opened or {}
    serving = serving or set()
    statuses = statuses or {}
    # Workspace and terminal ids holding a Claude, to tell whether an orchestrator is there to read a report.
    live = {i for w in snapshot.get("workspaces", []) for t in w.get("terminals", []) if terminal_agent(t, sessions)
            for i in (w["id"], t["id"])}
    # The terminal in orchestrator.json goes stale when the session is resumed in a new one: the workspace doesn't.
    orchestrating = {o["workspace"]: o for o in orchestrators.values() if o.get("workspace")}
    # workspace -> (topic, whether its report still waits for a live orchestrator to read it)
    topics = {}
    for orch_terminal, orchestrator in orchestrators.items():
        live_orch = orch_terminal in live or orchestrator.get("workspace") in live
        for workspace_id in orchestrator["workers"]:
            unread = workspace_id in orchestrator.get("unread", ())
            topics.setdefault(workspace_id, (orchestrator.get("topic") or "topic", live_orch and unread))
    ignored = set(CONFIG.ignore_projects)
    agents = matched = 0
    seen_sessions = set()
    for workspace in snapshot.get("workspaces", []):
        if workspace.get("project") in ignored:
            continue
        panes = pane_ids(workspace)
        shared = sum(1 for t in workspace.get("terminals", []) if terminal_agent(t, sessions)) > 1
        for terminal in workspace.get("terminals", []):
            agent = terminal_agent(terminal, sessions)
            if not agent:
                continue
            agents += 1
            session = sessions.get(terminal["id"])
            matched += bool(session)
            session_id = session.get("sessionId") if session else None
            if session_id and session_id in seen_sessions:
                continue
            seen_sessions.add(session_id)
            transcript = read(session) if session else Transcript()
            session_status = session.get("status") if session else None
            activity_at = None
            if session_status in RUNNING_STATUSES:
                updated = session.get("statusUpdatedAt")
                writes = subagents(session)
                activity_at = max([t for t in (updated and updated / 1000, writes) if t], default=None)
            verdict = classify(agent.get("state"), session_status, transcript, terminal["id"] in failed, now, activity_at,
                               serving=bool(session) and session.get("pid") in serving)
            orchestrator = orchestrators.get(terminal["id"]) or orchestrating.get(workspace["id"])
            topic, picked_up = topics.get(workspace["id"], ("", False))
            role = "orchestrator" if orchestrator else ("worker" if topic else "")
            # The session's own word for this turn, if it wrote one since the prompt that started it.
            # A session on a recurring cron keeps its word from any tick since your last message.
            loop = transcript.recurring_cron and session_status not in RUNNING_STATUSES
            status = statuses.get(terminal["id"]) or statuses.get(workspace["id"])
            turn = transcript.turn_start or ((transcript.last_ts or 0) - 300)
            if loop and transcript.you_at:
                turn = min(turn, transcript.you_at)
            if status and status.get("at", 0) < turn:
                status = None
            # Its turn ended on a report the orchestrator hasn't read yet: it answers it, or tells you to go there.
            # Once read, an answer would have started a new turn here: a worker still on its report waits on you.
            # Unless the worker's own status says the next move is yours: a `done` report followed by
            # "approve: run /implement-prd here" waits on you, not on an orchestrator that may sleep for an hour.
            asks_you = bool(status) and status["label"] in WANTS_YOU
            if role == "worker" and verdict.bucket == NEEDS and verdict.rank and picked_up and transcript.handed_off \
                    and not asks_you:
                verdict = Verdict(HANDED)
            if loop and status and status["label"] in WANTS_YOU and verdict.bucket != NEEDS:
                verdict = Verdict(NEEDS)
            # A tick that ended on "nothing for you": not waiting, unless a dialog, a failure or an
            # unanswered question from an earlier tick says otherwise.
            # A question from an earlier tick holds until a later status says otherwise: the session
            # may have dropped it on its own.
            held = loop and transcript.held_ask and not (status and status.get("at", 0) >= (transcript.held_at or 0))
            if status and status["label"] in WANTS_NOTHING and verdict.bucket == NEEDS and verdict.rank and not held:
                continue
            if verdict.bucket == HIDDEN:
                continue
            # A resumed session has no terminal title until its next turn: its transcript has it.
            label = session_label(workspace, terminal.get("title") or transcript.title, shared)
            since = transcript.last_ts or (session and (session.get("statusUpdatedAt") or 0) / 1000) or None
            said, activity = transcript.last_text, transcript.last_ts_raw
            # A question an earlier tick asked: show it, and date it from then so later ticks
            # neither reset its age nor end a snooze.
            if held and not transcript.open_dialog:
                said, since, activity = transcript.held_text, transcript.held_at or since, \
                    transcript.held_at_raw or activity
            shown = transcript.dialog_text if transcript.open_dialog and transcript.dialog_text else said
            row = Row(
                workspace["id"], terminal["id"], label, workspace.get("project") or "", verdict,
                since, excerpt(shown), activity, session_id,
            )
            row.pane_id = panes.get(terminal["id"], "")
            row.message = shown[-MESSAGE_CHARS:]
            row.topic = (orchestrator.get("topic") or "topic") if orchestrator else topic
            row.role = role
            if orchestrator and orchestrator["inbox"]:
                row.label += f"  ·  {text('reports', count=orchestrator['inbox'])}"
            elif role == "worker" and verdict.bucket == NEEDS:
                row.label += f"  ·  ↳ {topic}"
            row.status = session.get("status", "") if session else ""
            if verdict.bucket == NEEDS:
                if verdict.kind == "failed":
                    row.reason = "failed"
                elif status and status["label"] in WANTS_YOU:
                    row.reason, row.hint = status_reason(status), status.get("next") or ""
                elif transcript.open_dialog:
                    row.reason = f"decisions {transcript.dialog_count}" if transcript.dialog_count else "approve"
                    row.hint = transcript.dialog_text
                else:
                    row.reason = infer_reason(said)
                row.hint = row.hint or row.excerpt
            seen = opened.get(terminal["id"]) or {}
            row.opened = seen.get("activity") == row.activity
            row.opened_at = seen.get("at", 0.0) if row.opened else 0.0
            if verdict.bucket == NEEDS and is_snoozed(snoozes.get(terminal["id"]), row.activity, now):
                radar.snoozed.append(row)
            else:
                radar.rows.append(row)
    if agents and not matched:
        radar.warning = text("no_match")
    radar.rows.sort(key=lambda r: (r.verdict.rank, r.since or 0))
    return radar


def _safe(content):
    return content.replace("|", " ").replace("\n", " ")


# SwiftBar drops an empty param, which shifts every later one: a click on a row whose pane id was not
# known yet marked the wrong session opened. Empty values travel as this and come back empty.
EMPTY_PARAM = "-"


def _params(plugin, *args):
    parts = [f"bash=\"{plugin}\""]
    parts += [f"param{i + 1}=\"{value or EMPTY_PARAM}\"" for i, value in enumerate(args)]
    return " ".join(parts) + " terminal=false"


FLAGS = "emojize=false symbolize=false trim=true"
GREY = "#8E8E93"
# Emoji, because SwiftBar draws SF Symbols white in a dropdown whatever their colour.
MARKS = ("🔴", "🟠", "🟡", "⚪")


def urgency(row, now):
    if row.verdict.rank == 0:
        return 0
    age = now - row.since if row.since else float("inf")
    return 1 if age < 3600 else (2 if age < 86400 else 3)


def _opener(row, plugin):
    """Open the row's pane, mark its message opened, and remember its project for Next."""
    return _params(plugin, "open", row.workspace_id, row.pane_id, row.terminal_id, row.activity, row.project)


def _skip(row, plugin):
    return _params(plugin, "skip", row.terminal_id, row.activity)


def next_row(rows, last_project=None):
    """Where to go now: the oldest unopened row of the project you were last in, so you finish a
    project before switching, else the oldest anywhere. Dialogs and failures come first either way.
    Once every row is opened and still waits, the one you looked at longest ago: Next never goes
    away while something waits for you, and Skip sends a row to the back of that round."""
    needs = [r for r in rows if r.verdict.bucket == NEEDS]
    waiting = sorted((r for r in needs if not r.opened), key=lambda r: (r.verdict.rank, r.since or 0))
    if waiting:
        here = [r for r in waiting if last_project and r.project == last_project]
        return (here or waiting)[0]
    return min(needs, key=lambda r: (r.opened_at, r.verdict.rank, r.since or 0), default=None)


def _next_lines(row, plugin):
    if not row:
        return []
    label = f"{row.title}  ·  {row.project}" if row.project else row.title
    opener = _opener(row, plugin)
    return [f"{text('next', label=_safe(label))} | {opener} refresh=true length=70 {FLAGS}",
            f"--{text('open')} | sfimage=arrow.up.forward.app {opener} refresh=true {FLAGS}",
            *([f"--{_safe(row.hint)} | size=11 color={GREY} length=90 {FLAGS}"] if row.hint else []),
            f"--{text('skip')} | sfimage=forward {_skip(row, plugin)} refresh=true {FLAGS}",
            "---"]


def _row_lines(row, plugin, now, mark, depth=0):
    """One short line; hovering opens Open and Snooze, so Open sits right under the pointer."""
    p = "--" * depth
    # refresh=true redraws the menu right after the click, with this row moved to the end.
    opener = _opener(row, plugin)
    # SwiftBar 2.1 drops the submenu routing of an action-less row when it patches the menu in
    # place, which greys the row out. An action on the row itself keeps it enabled.
    lines = [f"{p}{mark}  {_safe(row.title)} | {opener} refresh=true length=60 {FLAGS}"]
    lines.append(f"{p}--{text('open')} | sfimage=arrow.up.forward.app {opener} refresh=true {FLAGS}")
    if row.hint:
        lines.append(f"{p}--{_safe(row.hint)} | size=11 color={GREY} length=90 {FLAGS}")
    if row.verdict.bucket == NEEDS:
        lines.append(f"{p}--{text('skip')} | sfimage=forward {_skip(row, plugin)} refresh=true {FLAGS}")
        lines.append(f"{p}--{text('snooze')} | sfimage=moon.zzz {FLAGS}")
        for label, until in [(text("until_next"), now + NEXT_MESSAGE)] + snooze_choices(now):
            action = _params(plugin, "snooze", row.terminal_id, row.activity, int(until))
            lines.append(f"{p}----{label} | {action} refresh=true {FLAGS}")
    if row.pausable:
        lines.append(f"{p}--{text('pause')} | sfimage=pause.circle {_params(plugin, 'pause', row.terminal_id)} "
                     f"refresh=true {FLAGS}")
    return lines


def _project_actions(project, plugin, now, depth, focus=None):
    """Focus and Ignore, under the project's own header, each with its durations."""
    p = "--" * depth
    lines = []
    for action, icon in (("focus", "scope"), ("ignore", "eye.slash")):
        if action == "focus" and project == focus:
            continue
        lines.append(f"{p}--{text(action)} | sfimage={icon} refresh=true {FLAGS}")
        for choice, until in snooze_choices(now):
            lines.append(f"{p}----{choice} | {_params(plugin, action, project, int(until))} refresh=true {FLAGS}")
    return lines


def grouped(rows):
    """Rows by project, the project holding the most urgent row first.

    Dialogs and failures first, then oldest first, so nothing rots at the bottom. A row opened
    since its last message goes last: it is being answered, not waiting. A project with only
    silent sessions comes after every project that waits for you."""
    groups = {}
    for row in sorted((r for r in rows if r.verdict.bucket == NEEDS), key=lambda r: (r.opened, r.verdict.rank, r.since or 0)):
        groups.setdefault(row.project, []).append(row)
    # Silent sessions close their project's group: they do not wait for you, so they do not count.
    for row in rows:
        if row.verdict.bucket == CHECK:
            groups.setdefault(row.project, []).append(row)
    return groups


def _groups(rows, plugin, now, depth=0, focus=None, actions=True):
    """Rows grouped by project, see grouped().

    actions puts Focus and Ignore under each project header; an ignored project's groups go without."""
    p = "--" * depth
    groups, lines = grouped(rows), []
    for index, (project, members) in enumerate(groups.items()):
        if index:
            lines.append(f"{p}---")
        pausable = [r.terminal_id for r in members if r.pausable]
        submenu = []
        if pausable:
            submenu.append(f"{p}--{text('pause_all', count=len(pausable))} | sfimage=pause.circle "
                           f"{_params(plugin, 'pause', *pausable)} refresh=true {FLAGS}")
        if actions and project:
            submenu += _project_actions(project, plugin, now, depth, focus)
        waiting = sum(r.verdict.bucket == NEEDS for r in members)
        # refresh=true: a submenu parent needs an action of its own or SwiftBar greys it out.
        lines.append(f"{p}{_safe(project.upper())}{f'  ·  {waiting}' if waiting else ''} | size=11 color={GREY}"
                     f"{' refresh=true' if submenu else ''} {FLAGS}")
        lines += submenu
        for row in members:
            mark = MARKS[urgency(row, now)] if row.verdict.bucket == NEEDS else "⏳"
            lines += _row_lines(row, plugin, now, mark, depth)
    return lines


def _interrupted_lines(rows, plugin, depth=0):
    """Sessions to bring back, newest first, with one click to resume them all."""
    if not rows:
        return []
    p = "--" * depth
    projects = {r.project for r in rows}
    scope = rows[0].project if len(projects) == 1 and depth else ""
    lines = [f"{p}{text('interrupted', count=len(rows))} | size=11 color={GREY} {FLAGS}",
             f"{p}{text('resume_all', count=len(rows))} | sfimage=arrow.clockwise "
             f"{_params(plugin, 'resume-all', *([scope] if scope else []))} refresh=true {FLAGS}"]
    for row in rows:
        resume = _params(plugin, "resume", row.workspace_id, row.terminal_id, row.pane_id)
        # Showing the dead pane is enough for Paradev to resume it there.
        opener = _params(plugin, "open", row.workspace_id, row.pane_id)
        lines.append(f"{p}↻  {_safe(row.label)}  ·  {_safe(row.project)} | {resume} refresh=true length=55 {FLAGS}")
        lines.append(f"{p}--{text('resume')} | sfimage=arrow.clockwise {resume} refresh=true {FLAGS}")
        lines.append(f"{p}--{text('open')} | sfimage=arrow.up.forward.app {opener} refresh=false {FLAGS}")
        dismiss = _params(plugin, "dismiss", row.session_id)
        lines.append(f"{p}--{text('dismiss')} | sfimage=xmark {dismiss} refresh=true {FLAGS}")
    return lines


def _ignored_lines(ignored, rows, lost, plugin, now):
    """The projects set aside: each one comes back on its own, or from Stop ignoring."""
    if not ignored:
        return []
    count = sum(r.verdict.bucket == NEEDS for r in rows) + len(lost)
    lines = ["---", f"{text('ignored', count=count)} | sfimage=eye.slash refresh=true {FLAGS}"]
    for name, until in sorted(ignored.items(), key=lambda item: item[1]):
        time_ = dt.datetime.fromtimestamp(until).strftime("%H:%M")
        lines.append(f"--{text('ignored_until', project=_safe(name.upper()), time=time_)} | refresh=true {FLAGS}")
        lines.append(f"----{text('unignore')} | {_params(plugin, 'unignore', name)} refresh=true {FLAGS}")
    if rows or lost:
        lines.append("-----")
    lines += _interrupted_lines(lost, plugin, depth=1) + (["-----"] if lost and rows else [])
    return lines + _groups(rows, plugin, now, depth=1, actions=False)


def _snoozed_lines(rows, plugin):
    """Snoozed sessions by project, each one or a whole project one click from coming back."""
    if not rows:
        return []
    unsnooze_all = _params(plugin, "unsnooze", *(r.terminal_id for r in rows))
    lines = ["---", f"{text('snoozed', count=len(rows))} | sfimage=moon.zzz refresh=true {FLAGS}",
             f"--{text('unsnooze_all', count=len(rows))} | sfimage=sun.max {unsnooze_all} refresh=true {FLAGS}"]
    groups = {}
    for row in rows:
        groups.setdefault(row.project, []).append(row)
    for project, members in groups.items():
        everyone = _params(plugin, "unsnooze", *(r.terminal_id for r in members))
        # refresh=true: a submenu parent needs an action of its own or SwiftBar greys it out.
        lines += ["-----", f"--{_safe(project.upper())}  ·  {len(members)} | size=11 color={GREY} refresh=true {FLAGS}",
                  f"----{text('unsnooze_all', count=len(members))} | sfimage=sun.max {everyone} refresh=true {FLAGS}"]
        for row in members:
            opener = _params(plugin, "open", row.workspace_id, row.pane_id)
            lines.append(f"--{_safe(row.label)} | {opener} refresh=false {FLAGS}")
            lines.append(f"----{text('open')} | sfimage=arrow.up.forward.app {opener} refresh=false {FLAGS}")
            lines.append(f"----{text('unsnooze')} | sfimage=sun.max "
                         f"{_params(plugin, 'unsnooze', row.terminal_id)} refresh=true {FLAGS}")
    return lines


def _paused_lines(rows, plugin):
    """Sessions you paused, by project: set aside like snoozed ones, not counted, one click from coming back."""
    if not rows:
        return []
    lines = ["---", f"{text('paused', count=len(rows))} | sfimage=pause.circle refresh=true {FLAGS}",
             f"--{text('resume_all', count=len(rows))} | sfimage=arrow.clockwise "
             f"{_params(plugin, 'resume-paused')} refresh=true {FLAGS}"]
    groups = {}
    for row in rows:
        groups.setdefault(row.project, []).append(row)
    for project, members in groups.items():
        # refresh=true: a submenu parent needs an action of its own or SwiftBar greys it out.
        lines += ["-----", f"--{_safe(project.upper())}  ·  {len(members)} | size=11 color={GREY} refresh=true {FLAGS}",
                  f"----{text('resume_all', count=len(members))} | sfimage=arrow.clockwise "
                  f"{_params(plugin, 'resume-paused', project)} refresh=true {FLAGS}"]
        for row in members:
            resume = _params(plugin, "resume", row.workspace_id, row.terminal_id, row.pane_id)
            lines.append(f"--{_safe(row.label)} | {resume} refresh=true length=55 {FLAGS}")
            lines.append(f"----{text('resume')} | sfimage=arrow.clockwise {resume} refresh=true {FLAGS}")
            lines.append(f"----{text('open')} | sfimage=arrow.up.forward.app "
                         f"{_params(plugin, 'open', row.workspace_id, row.pane_id)} refresh=false {FLAGS}")
            lines.append(f"----{text('dismiss')} | sfimage=xmark "
                         f"{_params(plugin, 'dismiss', row.session_id)} refresh=true {FLAGS}")
    return lines


def visible_rows(radar, focus=None, ignored=None):
    """The rows the menu lists at the top: not in an ignored project, and in the focused one if any."""
    ignored = ignored or {}
    project = focus["project"] if focus else None
    # An ignored project neither shows nor counts, even if it is the one in focus.
    rows = [r for r in radar.rows if r.project not in ignored]
    return rows, [r for r in rows if project is None or r.project == project]


def render(radar, plugin, now, focus=None, ignored=None, last_project=None):
    ignored = ignored or {}
    project = focus["project"] if focus else None
    rows, shown = visible_rows(radar, focus, ignored)
    interrupted = [r for r in radar.interrupted if r.project not in ignored]
    others = [r for r in rows if project is not None and r.project != project]
    lost = [r for r in interrupted if project is None or r.project == project]
    lost_others = [r for r in interrupted if project is not None and r.project != project]
    needs = [r for r in shown if r.verdict.bucket == NEEDS] + lost
    if radar.warning:
        lines = ["! | sfimage=exclamationmark.triangle", "---", f"{_safe(radar.warning)} | {FLAGS}"]
    else:
        lines = [f"{len(needs)} | sfimage={'tray.full' if needs else 'checkmark.circle'}", "---"]
    if focus:
        until = dt.datetime.fromtimestamp(focus["until"]).strftime("%H:%M")
        # refresh=true: a submenu parent needs an action of its own or SwiftBar greys it out.
        lines.append(f"{text('focus_on', project=_safe(project.upper()), time=until)} | sfimage=scope refresh=true {FLAGS}")
        lines.append(f"--{text('unfocus')} | {_params(plugin, 'unfocus')} refresh=true {FLAGS}")
        lines.append("---")
    if not radar.warning and not needs:
        lines.append(f"{text('inbox_zero')} | {FLAGS}")
    lines += _next_lines(next_row(shown, last_project), plugin)
    if lost:
        lines += _interrupted_lines(lost, plugin) + (["---"] if shown else [])
    lines += _groups(shown, plugin, now, focus=project)
    if others or lost_others:
        count = sum(r.verdict.bucket == NEEDS for r in others) + len(lost_others)
        lines += ["---", f"{text('others', count=count)} | refresh=true {FLAGS}"]
        lines += _interrupted_lines(lost_others, plugin, depth=1) + (["-----"] if lost_others and others else [])
        lines += _groups(others, plugin, now, depth=1, focus=project)
    lines += _snoozed_lines(radar.snoozed, plugin)
    lines += _paused_lines(radar.paused, plugin)
    lines += _ignored_lines(ignored, [r for r in radar.rows if r.project in ignored],
                            [r for r in radar.interrupted if r.project in ignored], plugin, now)
    lines += ["---", f"{text('legend')} | size=11 color={GREY} refresh=true {FLAGS}"]
    lines += [f"--{mark}  {label} | {FLAGS}" for mark, label in zip(MARKS, text("urgency"))]
    lines.append(f"--⏳  {text('check', minutes=CONFIG.stale_after_minutes)} | {FLAGS}")
    return "\n".join(lines)


def _row_json(row, now, interrupted=False):
    return {
        "workspaceId": row.workspace_id, "terminalId": row.terminal_id, "paneId": row.pane_id,
        "activity": row.activity, "sessionId": row.session_id or "", "project": row.project, "label": row.label,
        "reason": row.reason, "hint": row.hint, "message": row.message, "since": row.since,
        "waiting": interrupted or row.verdict.bucket == NEEDS, "urgency": urgency(row, now),
        "opened": row.opened, "interrupted": interrupted, "pausable": row.pausable,
    }


def radar_json(radar, now, focus=None, ignored=None, last_project=None, opened=None):
    """What the menu lists at the top, as data for another front end (the Raycast extension):
    the same rows in the same order, the same count, and the same Next. current is the session
    you opened last, wherever it is listed, to act on it from a hotkey."""
    ignored = ignored or {}
    project = focus["project"] if focus else None
    shown = visible_rows(radar, focus, ignored)[1]
    lost = [r for r in radar.interrupted if r.project not in ignored and (project is None or r.project == project)]
    rows = [r for members in grouped(shown).values() for r in members]
    nxt = next_row(shown, last_project)
    current = current_row(radar.rows + radar.snoozed, opened or {})
    return {
        "count": sum(r.verdict.bucket == NEEDS for r in shown) + len(lost),
        "warning": radar.warning,
        "focus": focus,
        "next": nxt.terminal_id if nxt else None,
        "current": _row_json(current, now) | {"snoozed": current in radar.snoozed} if current else None,
        "rows": [_row_json(r, now, interrupted=True) for r in lost] + [_row_json(r, now) for r in rows],
        "snoozed": [_row_json(r, now) for r in radar.snoozed],
        "snoozeChoices": [{"label": label, "until": int(until)}
                          for label, until in [(text("until_next"), now + NEXT_MESSAGE)] + snooze_choices(now)],
    }


DEMO = [
    # (workspace, project, bucket, rank, minutes ago, last text)
    ("fix-login-redirect", "web-app", NEEDS, 0, 3, "Keep the session cookie, or move to a short-lived token?"),
    ("add-billing-page", "web-app", NEEDS, 1, 12, "The billing page is done and the tests pass. Should I open the PR?"),
    ("postgres-16-upgrade", "api", NEEDS, 1, 190, "The migration script is ready. Run it on staging now?"),
    ("rate-limit-webhooks", "api", NEEDS, 1, 75, "Two options for the limit: per customer or per endpoint. Which one?"),
    ("refactor-auth-module", "api", NEEDS, 1, 3000, "Done: the PR is merged and the old module is deleted."),
    ("nightly-docs-sync", "docs", CHECK, 1, 95, "Watching the docs build in a background shell."),
]


def demo_radar(now):
    """Made-up sessions, for a screenshot that shows nothing of your own work."""
    radar = Radar()
    for index, (name, project, bucket, rank, minutes, last) in enumerate(DEMO):
        row = Row(f"demo-{index}", f"demo-{index}", name, project, Verdict(bucket, rank), now - minutes * 60,
                  excerpt(last), "demo", message=last)
        radar.rows.append(row)
    radar.snoozed.append(Row("demo-s", "demo-s", "update-dependencies", "web-app", Verdict(NEEDS), now - 600, ""))
    return radar


def error_output(message):
    return "\n".join(["! | sfimage=exclamationmark.triangle", "---", f"{_safe(message)} | {FLAGS}"])


def host_of(terminal_id):
    """The local Paradev host service (endpoint, token) whose database knows this terminal."""
    for path in host_db_paths():
        manifest = _load_json(os.path.join(os.path.dirname(path), "manifest.json"))
        if not (manifest.get("endpoint") and manifest.get("authToken")):
            continue
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
            try:
                known = connection.execute("select 1 from terminal_agent_bindings where terminal_id = ?",
                                           (terminal_id,)).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            continue
        if known:
            return manifest["endpoint"], manifest["authToken"]
    return None


def host_call(host, procedure, payload, timeout=60):
    endpoint, token = host
    request = urllib.request.Request(
        f"{endpoint}/trpc/{procedure}", data=json.dumps({"json": payload}).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)["result"]["data"]["json"]


def _update_binding(terminal_id, sql, params):
    """Run an update on the binding of this terminal, in the host database that has it."""
    for path in host_db_paths():
        try:
            connection = sqlite3.connect(path, timeout=5)
            try:
                with connection:
                    if connection.execute(sql, (*params, terminal_id)).rowcount:
                        return True
            finally:
                connection.close()
        except sqlite3.Error:
            continue
    return False


def hold_binding(terminal_id, now):
    """End the binding as paused before the kill. Paradev only records how a binding ended once, so the
    "terminal-exited" it writes when the terminal dies is dropped, and the pane, even on screen, stays put."""
    return _update_binding(terminal_id, "update terminal_agent_bindings set ended_at = ?, end_reason = ?"
                           " where ended_at is null and terminal_id = ?", (int(now * 1000), PAUSED_REASON))


def release_binding(terminal_id):
    """Make a paused session a resume candidate again, the only kind Paradev resumes."""
    return _update_binding(terminal_id, "update terminal_agent_bindings set end_reason = 'terminal-exited'"
                           " where end_reason = ? and terminal_id = ?", (PAUSED_REASON,))


def binding_session(terminal_id):
    """The Claude session id a terminal held, from the host database."""
    for path in host_db_paths():
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
            try:
                row = connection.execute("select agent_session_id from terminal_agent_bindings where terminal_id = ?"
                                         " order by started_at desc limit 1", (terminal_id,)).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            continue
        if row and row[0]:
            return row[0]
    return None


def session_title(session_id):
    """The last title Claude Code gave this session, read from its transcript."""
    for path in glob.glob(os.path.join(CONFIG.claude, "projects", "*", f"{session_id}.jsonl")):
        return read_transcript_file(path).title
    return ""


def retitle(session_id, title, timeout=60, sleep=time.sleep):
    """Put the session's title back on its terminal once the resumed Claude is up.

    Claude Code only sends its title to the terminal after a turn, so a resumed pane reads "Claude"
    until you talk to it. Writing the title escape to the session's tty sets it the way Claude does."""
    if not (session_id and title):
        return False
    safe = re.sub(r"[\x00-\x1f\x7f]", "", title)
    for _ in range(timeout):
        for path in glob.glob(os.path.join(CONFIG.claude, "sessions", "*.json")):
            data = _load_json(path)
            if data.get("sessionId") != session_id or not data.get("pid"):
                continue
            tty = subprocess.run(["/bin/ps", "-o", "tty=", "-p", str(data["pid"])],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            if not tty or tty.startswith("?"):
                continue
            try:
                with open(f"/dev/{tty}", "w") as handle:
                    handle.write(f"\x1b]0;{safe}\x07")
                return True
            except OSError:
                continue
        sleep(1)
    return False


def resume(workspace_id, terminal_id):
    """Have Paradev resume the session the way it does when you look at the dead pane.

    Paradev claims the dead terminal, so the session can never start twice, and the pane that held
    it picks the new terminal up. `paradev agents create --resume-session` did neither: it opened a
    second tab, and Paradev later resumed the old pane as well. False when Paradev declined: right
    after a reboot, before it has marked the terminal as exited, the pane resumes once it shows."""
    host = host_of(terminal_id)
    if not host:
        return False
    session_id = binding_session(terminal_id)
    release_binding(terminal_id)
    try:
        result = host_call(host, "terminalAgents.resume", {"workspaceId": workspace_id, "terminalId": terminal_id})
    except (OSError, ValueError, KeyError, TypeError):
        return False
    resumed = bool(result and result.get("resumed"))
    title = session_title(session_id) if resumed and session_id else ""
    if title:
        # In the background: the new Claude takes a few seconds to start, and the menu should not wait.
        subprocess.Popen([sys.executable, "-B", os.path.realpath(__file__), "retitle", session_id, title],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    return resumed


def pause(terminal_ids, sessions=None, table=None, kill=os.kill, hold=None, now=None):
    """End these sessions' terminals the way a crash does, so they come back under Interrupted.

    Only a session whose turn is over: a running turn would lose what it has not written yet."""
    sessions = load_sessions() if sessions is None else sessions
    if table is None:
        table = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid=,comm="],
                               capture_output=True, text=True, timeout=5).stdout
    hold = hold or hold_binding
    now = time.time() if now is None else now
    paused = []
    for terminal_id in terminal_ids:
        session = sessions.get(terminal_id)
        if not session or not session.get("pid") or session.get("status") not in PAUSABLE_STATUSES:
            continue
        hold(terminal_id, now)
        for pid in terminal_processes(int(session["pid"]), table):
            try:
                kill(pid, signal.SIGKILL)  # no SessionEnd hook, which would tell Paradev it ended for good
            except OSError:
                pass
        paused.append(terminal_id)
    return paused


FOCUS_TRIES = 8
FOCUS_WAIT = 0.25


def open_workspace(workspace_id, pane_id="", run=subprocess.run, sleep=time.sleep):
    """Show the workspace, then bring the session's pane to the front.
    A workspace not shown yet since the app started has no tabs on screen when `workspaces open` returns,
    so a focus sent at once is lost and the app shows its first tab (often the setup script's). Focus
    again until the pane's tab is the active one."""
    run([CONFIG.cli, "workspaces", "open", "--local", workspace_id], timeout=20)
    if not pane_id:
        return
    for attempt in range(FOCUS_TRIES):
        run([CONFIG.cli, "panes", "focus", "--workspace", workspace_id, "--pane", pane_id],
            capture_output=True, timeout=20)
        if pane_in_front(workspace_id, pane_id, run):
            return
        sleep(FOCUS_WAIT)


def pane_in_front(workspace_id, pane_id, run=subprocess.run):
    done = run([CONFIG.cli, "panes", "list", "--workspace", workspace_id, "--json"],
               capture_output=True, text=True, timeout=20)
    try:
        layout = json.loads(done.stdout)
    except (TypeError, ValueError):
        return True  # can't tell: don't keep pulling the user around
    for area in (layout, layout.get("sidebar") or {}):
        for tab in area.get("tabs") or []:
            if any(pane.get("id") == pane_id for pane in tab.get("panes") or []):
                return area.get("activeTabId") == tab.get("id")
    return True  # the pane is gone: nothing to focus


def load_snapshot():
    done = subprocess.run([CONFIG.cli, "snapshot", "--json"], capture_output=True, text=True, timeout=20)
    if done.returncode != 0:
        raise RuntimeError(cli_error(done.stderr) or text("snapshot_failed"))
    return json.loads(done.stdout)


def cli_error(stderr):
    """The CLI's error, with its "Run: superset ..." hint pointing at the binary we call,
    since ~/.paradev/bin is usually not on PATH."""
    return re.sub(r"\bRun: (?:superset|paradev)\b", lambda _: "Run: " + CONFIG.cli, stderr.strip())[:300]


def load_radar(now):
    sessions = load_sessions()
    return build(load_snapshot(), sessions, load_failed_terminals(), load_snoozes(), now,
                 orchestrators=load_orchestrators(), opened=load_opened(),
                 bindings=load_bindings(now), dismissed=load_dismissed(), serving=serving_sessions(sessions),
                 paused=load_paused(), statuses=load_statuses())


def refresh_menu():
    """Redraw the SwiftBar menu now, so the session just opened leaves Next there too."""
    subprocess.run(["open", "-g", "swiftbar://refreshallplugins"], timeout=5, capture_output=True)


def go_next(now):
    """Open what Next points at, worked out now (for a hotkey, e.g. the Raycast command).
    Prints one line saying where it went, which Raycast shows as a toast."""
    if CONFIG.demo:
        print(text("inbox_zero"))
        return 0
    try:
        radar = load_radar(now)
    except Exception as error:
        print(text("broken", error=error))
        return 1
    row = next_row(visible_rows(radar, load_focus(now), load_ignored(now))[1], load_last_project())
    if not row:
        print(text("inbox_zero"))
        return 0
    save_opened(row.terminal_id, row.activity, now)
    if row.project:
        save_last_project(row.project, now)
    open_workspace(row.workspace_id, row.pane_id)
    refresh_menu()
    print(f"{row.title}  ·  {row.project}" if row.project else row.title)
    return 0


def print_json(now):
    """The radar as JSON on stdout. A broken radar prints {"error": …}, never an empty inbox."""
    try:
        radar = demo_radar(now) if CONFIG.demo else load_radar(now)
    except Exception as error:
        print(json.dumps({"error": text("broken", error=error)}))
        return 1
    print(json.dumps(radar_json(radar, now, load_focus(now), load_ignored(now), load_last_project(), load_opened())))
    return 0


def doctor():
    """Print what the radar found, for a first install."""
    print(f"config file      {CONFIG_FILE} ({'found' if os.path.exists(CONFIG_FILE) else 'not found, defaults'})")
    print(f"paradev cli      {CONFIG.cli}")
    print(f"claude dir       {CONFIG.claude}")
    print(f"host databases   {', '.join(host_db_paths()) or 'none found (failed turns will not show)'}")
    print(f"orchestrators    {', '.join(CONFIG.orchestrator_roots) or 'off'}")
    print(f"snooze file      {CONFIG.snooze_file}")
    try:
        snapshot = load_snapshot()
    except Exception as error:
        print(f"snapshot         FAILED: {error}")
        return 1
    sessions = load_sessions()
    terminals = [t for w in snapshot.get("workspaces", []) for t in w.get("terminals", []) if t.get("agent")]
    linked = sum(1 for t in terminals if t["id"] in sessions)
    print(f"agent terminals  {len(terminals)}, {linked} linked to a Claude session")
    return 0 if linked or not terminals else 1


def main(argv, plugin):
    now = dt.datetime.now().timestamp()
    argv = ["" if arg == EMPTY_PARAM else arg for arg in argv]
    try:
        configure(load_config())
    except (OSError, ValueError, TypeError) as error:
        if argv[:1] == ["json"]:
            print(json.dumps({"error": f"attention-radar config: {error}"}))
            return 1
        print(error_output(f"attention-radar config: {error}"))
        return 0
    if argv[:1] == ["doctor"]:
        return doctor()
    if argv[:1] == ["json"]:
        return print_json(now)
    if CONFIG.demo or argv[:1] == ["demo"]:
        print(render(demo_radar(now), plugin, now))
        return 0
    if argv[:1] == ["open"] and not argv[1].startswith("demo-"):
        if len(argv) > 3 and argv[3]:
            save_opened(argv[3], argv[4] if len(argv) > 4 else "", now)
        if len(argv) > 5 and argv[5]:
            save_last_project(argv[5], now)
        open_workspace(argv[1], argv[2] if len(argv) > 2 else "")
        return 0
    if argv[:1] == ["next"]:
        return go_next(now)
    if argv[:1] in (["open"], ["snooze"], ["focus"], ["unfocus"], ["ignore"], ["unignore"], ["resume"], ["resume-all"],
                    ["dismiss"], ["pause"], ["resume-paused"], ["skip"], ["unsnooze"]) and CONFIG.demo:
        return 0
    if argv[:1] == ["resume"] and len(argv) > 2:
        resume(argv[1], argv[2])
        open_workspace(argv[1], argv[3] if len(argv) > 3 else "")
        return 0
    if argv[:1] == ["retitle"] and len(argv) > 2:
        retitle(argv[1], argv[2])
        return 0
    if argv[:1] == ["pause"]:
        save_paused(pause(argv[1:], now=now), now)
        return 0
    if argv[:1] == ["dismiss"] and len(argv) > 1:
        save_dismissed(argv[1], now)
        return 0
    if argv[:1] in (["resume-all"], ["resume-paused"]):
        project = argv[1] if len(argv) > 1 else None
        paused = load_paused()
        for row in interrupted_rows(load_snapshot(), load_bindings(now), load_dismissed()):
            if is_paused(row, paused) == (argv[0] == "resume-paused") and (project is None or row.project == project):
                resume(row.workspace_id, row.terminal_id)
                time.sleep(2)  # one Claude at a time starting up, not twenty at once
        return 0
    if argv[:1] == ["skip"] and len(argv) > 1:
        save_opened(argv[1], argv[2] if len(argv) > 2 else "", now, skipped=True)
        return 0
    if argv[:1] == ["snooze"]:
        until = float(argv[3]) if len(argv) > 3 and argv[3] else None
        save_snooze(argv[1], argv[2] if len(argv) > 2 else "", now, until=until)
        return 0
    if argv[:1] == ["unsnooze"]:
        unsnooze([t for t in argv[1:] if t])
        return 0
    if argv[:1] == ["focus"] and len(argv) > 2:
        save_focus(argv[1], float(argv[2]))
        return 0
    if argv[:1] == ["unfocus"]:
        save_focus(None, 0)
        return 0
    if argv[:1] == ["ignore"] and len(argv) > 2:
        save_ignored(argv[1], float(argv[2]), now)
        return 0
    if argv[:1] == ["unignore"] and len(argv) > 1:
        save_ignored(argv[1], None, now)
        return 0
    try:
        radar = load_radar(now)
    except Exception as error:  # a broken radar must never read as inbox zero
        print(error_output(text("broken", error=error)))
        return 0
    print(render(radar, plugin, now, load_focus(now), load_ignored(now), load_last_project()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.realpath(sys.argv[0])))
