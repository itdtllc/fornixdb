"""Small repairs from a review: reminder phrases, folder letter case on a
Mac, a home folder cut at a folder boundary, paths with a space."""
import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import sys
from datetime import datetime
from pathlib import Path

import pytest

from fornixdb import capability, tasks
from fornixdb.timeparse import parse_due

NOON = datetime(2026, 7, 10, 12, 0)   # a Friday


@pytest.mark.parametrize("phrase, want", [
    ("today at 5pm", datetime(2026, 7, 10, 17, 0)),
    ("5pm tomorrow", datetime(2026, 7, 11, 17, 0)),
    ("9:30 monday", datetime(2026, 7, 13, 9, 30)),
    ("monday morning", datetime(2026, 7, 13, 9, 0)),
    ("friday at 3pm", datetime(2026, 7, 17, 15, 0)),
    ("feb 29", datetime(2028, 2, 29, 9, 0)),
])
def test_phrases_understood(phrase, want):
    assert parse_due(phrase, NOON) == want


def test_weekday_part_of_day():
    assert parse_due("friday evening", NOON) > parse_due("friday afternoon", NOON) \
        > parse_due("friday morning", NOON)
    assert parse_due("friday evening", NOON).date() == datetime(2026, 7, 17).date()


@pytest.mark.parametrize("phrase, said", [
    ("today at 9am", "in the past"),
    ("today", "time of day"),
    ("june 31", "no such date"),
    ("feb 30, 2027", "no such date"),
])
def test_phrases_refused_in_plain_words(phrase, said):
    with pytest.raises(ValueError, match=said):
        parse_due(phrase, NOON)


def test_mac_folder_matches_in_any_letter_case(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert capability._inside("/Users/x/Dev/Proj/sub", "/users/x/dev/proj")
    assert capability._same_folder("/Users/x/Dev", "/users/x/dev")


def test_other_systems_keep_letter_case(monkeypatch):
    if sys.platform == "win32":
        pytest.skip("Windows compares without case")
    monkeypatch.setattr(sys, "platform", "linux")
    assert not capability._inside("/home/x/Dev/sub", "/home/x/dev")


def test_home_is_shortened_only_at_a_folder_boundary(monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/Users/anna")))
    text = capability.location_text
    if sys.platform == "win32":
        pytest.skip("a Mac home folder")
    assert text([{"kind": "folder", "value": "/Users/annabel/work"}]) == "folder /Users/annabel/work"
    assert text([{"kind": "folder", "value": "/Users/anna/work"}]) == "folder ~/work"
    assert text([{"kind": "folder", "value": "/Users/anna"}]) == "folder ~"


def test_path_with_a_space_is_quoted():
    assert tasks.quoted(r"C:\Users\First Last\py.exe") == r'"C:\Users\First Last\py.exe"'
    assert tasks.quoted("/usr/bin/python3") == "/usr/bin/python3"
