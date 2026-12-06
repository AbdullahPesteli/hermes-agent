"""A palette read signs each skills root once (P1: commands.catalog stalls under GIL pressure)."""
import sys
from types import SimpleNamespace

import pytest

import gateway.run  # imported at collection, before the isolated HERMES_HOME guard is armed
import tools.skills_tool as st
from gateway.session_discovery import discover_commands


def _authority(home):
    return SimpleNamespace(profile_id=str(home), runner=None)


def _actor(home):
    return SimpleNamespace(capabilities={"session:read"}, profile_id=str(home))


def _inside_discover() -> bool:
    """True only for a walk made by the palette read itself. The change watcher (started by earlier tests
    in the same process) signs the same roots from its own thread and must not be counted."""
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_code.co_name == "discover" and frame.f_code.co_filename.endswith("session_discovery.py"):
            return True
        frame = frame.f_back
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", [False, True])
async def test_each_skills_root_is_walked_once_per_palette_read(tmp_path, monkeypatch, completion):
    home = tmp_path / "home"
    (home / "skills" / "cat" / "demo").mkdir(parents=True)
    (home / "skills" / "cat" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nbody\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    walked: list[str] = []
    real = st._dir_tree_signature

    def counting(root, sig, depth=st._SIGNATURE_MAX_DEPTH):
        if depth == st._SIGNATURE_MAX_DEPTH and _inside_discover():  # a root's own walk, not its recursion
            walked.append(str(root))
        return real(root, sig, depth)

    monkeypatch.setattr(st, "_dir_tree_signature", counting)
    params = {"text": "/"} if completion else {}
    await discover_commands(_authority(home), _actor(home), params, completion=completion)
    assert walked, "the skills signature was never computed by the palette read"
    assert len(walked) == len(set(walked)), f"a skills root was signed more than once: {walked}"


@pytest.mark.asyncio
async def test_the_memo_does_not_outlive_the_call(tmp_path, monkeypatch):
    """A skill installed between two palette reads must show up in the second one."""
    home = tmp_path / "home"
    (home / "skills").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    first = await discover_commands(_authority(home), _actor(home), {})
    skill = home / "skills" / "later-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: later-skill\ndescription: added after the first read\n---\nbody\n")
    second = await discover_commands(_authority(home), _actor(home), {})
    assert "/later-skill" not in {p[0] for p in first["pairs"]}
    assert "/later-skill" in {p[0] for p in second["pairs"]}
