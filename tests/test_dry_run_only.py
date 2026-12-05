"""Dry run only, and no personal data in recorded notices. The only code that sends
anything out is the opt-in AI call and the Monday push, which refuses to run unless the owner
switches it on. Nothing emails anyone."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
SOURCES = {p.relative_to(ROOT).as_posix(): p.read_text() for p in (ROOT / "src").rglob("*.py")}


def test_only_the_ai_judge_and_the_guarded_monday_client_send_requests():
    senders = {name for name, text in SOURCES.items() if ".post_json(" in text}
    assert senders == {"src/biddue/ai.py", "src/biddue/monday.py"}
    assert 'ALLOW_LIVE_ENV) != "yes"' in SOURCES["src/biddue/monday.py"]


def test_nothing_can_send_email_or_run_commands():
    pattern = re.compile(r"smtplib|imaplib|sendmail|subprocess|os\.system|webbrowser")
    assert [name for name, text in SOURCES.items() if pattern.search(text)] == []


def workflow_commands(path: Path) -> list[str]:
    """Every `run:` command and `env:` name in a workflow (comments are not commands)."""
    out = []
    for job in yaml.safe_load(path.read_text())["jobs"].values():
        for step in job.get("steps", []):
            out.append(step.get("run", ""))
            out += list((step.get("env") or {}).keys())
    return out


def test_no_workflow_or_script_switches_on_live_sending_or_ai():
    live = re.compile(r"--live\b|--ai\b|BIDDUE_ALLOW_LIVE_PUSH|GEMINI_API_KEY")
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        commands = workflow_commands(path)
        assert commands and not [c for c in commands if live.search(c)], path
    for path in (ROOT / "scripts").glob("*.sh"):
        assert not re.search(r"--live\b|BIDDUE_ALLOW_LIVE_PUSH", path.read_text()), path


def test_recorded_notices_carry_no_personal_contact_details():
    email = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    titled_name = re.compile(r"\b(Mr|Mrs|Ms|Miss|Dr)\.? [A-Z][a-z]+")  # a person named in text
    # a person named just before a redacted address, e.g. "contact Jo Bloggs at [redacted email]"
    named_contact = re.compile(
        r"\b[A-Z][a-z]+ [A-Z][a-zA-Z'’-]+\s*(?:at|-|–|,)\s*\[redacted email\]"
    )
    for path in (ROOT / "tests/fixtures/uk_fts").rglob("*.json"):
        text = path.read_text()
        assert not email.search(text), path
        assert not titled_name.search(text), path
        assert not named_contact.search(text), path
        for key in ('"name"', '"email"', '"telephone"', '"faxNumber"'):
            for contact in re.findall(r'"contactPoint": \{[^}]*\}', text):
                values = re.findall(key + r': "([^"]*)"', contact)
                assert all(v == "[redacted]" for v in values), (path, key)
