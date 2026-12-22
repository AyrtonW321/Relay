#!/usr/bin/env python3
"""Relay: move work between Claude, agy, and Codex through Orca."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-6"
DEFAULT_THRESHOLD = 0.05
CLAUDE_OUT_SECONDS = 5 * 3600
AGY_USAGE_CACHE_SECONDS = 5 * 60
LAUNCH_FAIL_COOLDOWN_SECONDS = 5 * 60

# Hook timeout is 90 s. Keep worst-case sum strictly below 90 s:
# 15 (agy usage) + 12 (up to 6 non-baseline git calls @ 2 s) + 6 (baseline git budget)
# + 5 (orca status) + 25 (orca open) + 15 (launch) + 5 (notify) = 83 s.
AGY_USAGE_TIMEOUT = 15
ORCA_STATUS_TIMEOUT = 5
ORCA_OPEN_TIMEOUT = 25
ORCA_LAUNCH_TIMEOUT = 15
NOTIFY_TIMEOUT = 5
GIT_TIMEOUT = 2
GIT_OTHER_MAX_CALLS = 6
GIT_BASELINE_BUDGET = 6.0

SCRIPT_PATH = Path(__file__).resolve()

_last_launch_uncertain = False


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def relay_home() -> Path:
    env = os.environ.get("RELAY_HOME")
    if env:
        return Path(env)
    return Path.home() / ".relay"


def _norm_key(path: str | Path) -> str:
    p = Path(path)
    try:
        resolved = p.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(p)))
    return os.path.normcase(os.path.normpath(str(resolved)))


def _canonical_posix(path: str | Path) -> str:
    p = Path(path)
    try:
        return p.resolve().as_posix()
    except OSError:
        return Path(os.path.abspath(str(p))).as_posix()


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_safe(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def _safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw).strip())
    return cleaned or "unknown"


def find_orca() -> str:
    env_cmd = os.environ.get("ORCA_CLI_COMMAND")
    if env_cmd and Path(env_cmd).exists():
        return env_cmd
    found = shutil.which("orca")
    if found:
        return found
    fallback = Path.home() / "AppData/Local/Programs/orca/resources/bin/orca.exe"
    if fallback.exists():
        return str(fallback)
    return "orca"


def find_agy() -> str:
    found = shutil.which("agy")
    if found:
        return found
    fallback = Path.home() / "AppData/Local/agy/bin/agy.exe"
    if fallback.exists():
        return str(fallback)
    return "agy"


def _run_text(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _git_common_dir(folder: Path, timeout: float = GIT_TIMEOUT) -> Path | None:
    try:
        proc = _run_text(
            ["git", "-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        out = proc.stdout.strip()
        if not out:
            return None
        return Path(out).resolve()
    except (OSError, subprocess.SubprocessError):
        return None


def _git_toplevel(folder: Path, timeout: float = GIT_TIMEOUT) -> Path | None:
    try:
        proc = _run_text(
            ["git", "-C", str(folder), "rev-parse", "--show-toplevel"],
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        out = proc.stdout.strip()
        if not out:
            return None
        return Path(out).resolve()
    except (OSError, subprocess.SubprocessError):
        return None


def _is_submodule_common_dir(common: Path) -> bool:
    posix = common.as_posix().lower()
    return "/.git/modules/" in posix or posix.endswith("/.git/modules")


def _is_home_or_parent(path: Path) -> bool:
    try:
        target = path.resolve()
    except OSError:
        target = Path(os.path.abspath(str(path)))
    home = Path.home().resolve()
    target_key = _norm_key(target)
    if target_key == _norm_key(home):
        return True
    for parent in home.parents:
        if target_key == _norm_key(parent):
            return True
    return False


def project(folder: str | Path) -> tuple[str, Path]:
    folder_path = Path(folder)
    try:
        folder_resolved = folder_path.resolve()
    except OSError:
        folder_resolved = Path(os.path.abspath(str(folder_path)))

    common = _git_common_dir(folder_resolved)
    if common is None:
        name = folder_resolved.name or _safe_id(str(folder_resolved))
        return name, folder_resolved

    if _is_submodule_common_dir(common):
        root = _git_toplevel(folder_resolved) or folder_resolved
        name = common.name or root.name or _safe_id(str(root))
        return name, root

    parent = common.parent
    home = Path.home().resolve()
    if _norm_key(parent) == _norm_key(home):
        name = folder_resolved.name or _safe_id(str(folder_resolved))
        return name, folder_resolved

    name = parent.name or _safe_id(str(parent))
    return name, parent


def _config_path() -> Path:
    return relay_home() / "config.json"


def _default_config() -> dict[str, Any]:
    return {
        "projects": [],
        "claude_model": DEFAULT_CLAUDE_MODEL,
        "threshold": DEFAULT_THRESHOLD,
    }


def load_config() -> dict[str, Any]:
    raw = _read_json_safe(_config_path())
    if not isinstance(raw, dict):
        return _default_config()

    cfg = _default_config()
    raw_projects = raw.get("projects")
    if isinstance(raw_projects, list):
        cfg["projects"] = [p for p in raw_projects if isinstance(p, str) and p.strip()]
    elif isinstance(raw_projects, dict):
        cfg["projects"] = [k for k, v in raw_projects.items() if isinstance(k, str) and v]

    model = raw.get("claude_model")
    if isinstance(model, str) and model.strip():
        cfg["claude_model"] = model.strip()

    threshold = raw.get("threshold")
    if isinstance(threshold, (int, float)) and not isinstance(threshold, bool):
        cfg["threshold"] = float(threshold)

    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    out = {
        "projects": sorted({str(p) for p in cfg.get("projects", []) if isinstance(p, str) and p.strip()}),
        "claude_model": str(cfg.get("claude_model", DEFAULT_CLAUDE_MODEL)),
        "threshold": float(cfg.get("threshold", DEFAULT_THRESHOLD)),
    }
    _atomic_write_json(_config_path(), out)


def _enabled_ancestor(folder_resolved: Path) -> Path | None:
    cfg = load_config()
    entries = cfg.get("projects", [])
    if not entries:
        return None
    entry_map = {_norm_key(e): Path(e) for e in entries}

    for cand in (folder_resolved, *folder_resolved.parents):
        if _is_home_or_parent(cand):
            break
        key = _norm_key(cand)
        if key in entry_map:
            return cand
    return None


def enabled_root(folder: str | Path) -> Path | None:
    cfg = load_config()
    entries = cfg.get("projects", [])
    if not entries:
        return None
    entry_map = {_norm_key(e): Path(e) for e in entries}

    folder_path = Path(folder)
    try:
        folder_resolved = folder_path.resolve()
    except OSError:
        folder_resolved = Path(os.path.abspath(str(folder_path)))

    # 1. Exact match on folder or any ancestor (deepest first), ignoring home and its parents.
    for cand in (folder_resolved, *folder_resolved.parents):
        if _is_home_or_parent(cand):
            break
        key = _norm_key(cand)
        if key in entry_map:
            return cand

    # 2. Match via git common-dir main repo root (for linked worktrees).
    _, root = project(folder_resolved)
    root_key = _norm_key(root)
    if root_key in entry_map:
        return root

    return None


def enabled(folder: str | Path) -> bool:
    return enabled_root(folder) is not None


def _resolve_workspace_and_project(folder: str | Path) -> tuple[str, Path, Path]:
    """Resolve (project_name, project_root, workspace_folder) with at most 2 git calls."""
    folder_path = Path(folder)
    try:
        folder_resolved = folder_path.resolve()
    except OSError:
        folder_resolved = Path(os.path.abspath(str(folder_path)))

    common = _git_common_dir(folder_resolved)
    if common is not None:
        if _is_submodule_common_dir(common):
            top = _git_toplevel(folder_resolved) or folder_resolved
            name = common.name or top.name or _safe_id(str(top))
            return name, top, top

        parent = common.parent
        home = Path.home().resolve()
        if _norm_key(parent) != _norm_key(home):
            top = _git_toplevel(folder_resolved) or folder_resolved
            name = parent.name or _safe_id(str(parent))
            return name, parent, top

    # Non-git folder or home-folder repo subfolder: prefer enabled ancestor, else CLAUDE_PROJECT_DIR, else folder.
    ws = _enabled_ancestor(folder_resolved)
    if ws is None:
        claude_dir = os.environ.get("CLAUDE_PROJECT_DIR")
        if claude_dir:
            try:
                cpath = Path(claude_dir).resolve()
                if not _is_home_or_parent(cpath) and _is_under_dir(folder_resolved, cpath):
                    ws = cpath
            except OSError:
                pass
    if ws is None:
        ws = folder_resolved

    name = ws.name or _safe_id(str(ws))
    return name, ws, ws


def workspace_folder(folder: str | Path) -> Path:
    """Resolve the Orca launchable workspace root for a folder (may be a subfolder)."""
    _, _, ws = _resolve_workspace_and_project(folder)
    return ws


def record_path(folder: str | Path, chat_id: str) -> Path:
    name, _ = project(folder)
    return relay_home() / name / f"switch-{_safe_id(chat_id)}.json"


def find_record(chat_id: str) -> Path | None:
    """Locate a switch record by chat id across all project folders under ~/.relay/*/."""
    if not chat_id:
        return None
    safe = _safe_id(chat_id)
    home = relay_home()
    if not home.is_dir():
        return None
    for match in sorted(home.glob(f"*/switch-{safe}.json")):
        if match.is_file():
            return match
    return None


def _claude_out_path() -> Path:
    return relay_home() / "claude-out.json"


def claude_out_info() -> dict[str, Any] | None:
    raw = _read_json_safe(_claude_out_path())
    if not isinstance(raw, dict):
        return None
    until = raw.get("until")
    if not isinstance(until, (int, float)) or isinstance(until, bool):
        return None
    if time.time() >= float(until):
        return None
    return raw


def claude_is_out() -> bool:
    return claude_out_info() is not None


def mark_claude_out(model: str) -> None:
    _atomic_write_json(
        _claude_out_path(),
        {
            "at": _now_iso(),
            "until": time.time() + CLAUDE_OUT_SECONDS,
            "model": model,
        },
    )


def _agy_cache_path() -> Path:
    return relay_home() / "agy-usage-cache.json"


def _write_agy_cache(quota: float | None, failed: bool) -> None:
    try:
        _atomic_write_json(_agy_cache_path(), {"at": time.time(), "quota": quota, "failed": failed})
    except OSError:
        pass


def agy_quota(use_cache: bool = False) -> float | None:
    if use_cache:
        cached = _read_json_safe(_agy_cache_path())
        if isinstance(cached, dict):
            at = cached.get("at")
            if isinstance(at, (int, float)) and not isinstance(at, bool):
                if (time.time() - float(at)) < AGY_USAGE_CACHE_SECONDS:
                    if cached.get("failed"):
                        return None
                    quota = cached.get("quota")
                    if isinstance(quota, (int, float)) and not isinstance(quota, bool):
                        return float(quota)

    agy = find_agy()
    try:
        proc = _run_text([agy, "usage", "--json"], timeout=AGY_USAGE_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        _write_agy_cache(None, failed=True)
        return None

    if proc.returncode != 0:
        _write_agy_cache(None, failed=True)
        return None

    try:
        data = json.loads(proc.stdout)
    except ValueError:
        _write_agy_cache(None, failed=True)
        return None

    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        _write_agy_cache(None, failed=True)
        return None

    groups = data.get("command", {}).get("data", {}).get("groups")
    if not isinstance(groups, list):
        _write_agy_cache(None, failed=True)
        return None

    fractions: list[float] = []
    for group in groups:
        if not isinstance(group, dict) or group.get("name") != "Gemini Models":
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bid = bucket.get("id")
            win = bucket.get("window")
            if bid in ("gemini-weekly", "gemini-5h") or win in ("weekly", "5h"):
                frac = bucket.get("remaining_fraction")
                if isinstance(frac, (int, float)) and not isinstance(frac, bool):
                    fractions.append(float(frac))

    if not fractions:
        _write_agy_cache(None, failed=True)
        return None

    quota = min(fractions)
    _write_agy_cache(quota, failed=False)
    return quota


def _launch_fail_path() -> Path:
    return relay_home() / "launch-fail-cache.json"


def record_launch_failure(target: str) -> None:
    tgt = normalize_agent(target)
    data = _read_json_safe(_launch_fail_path())
    if not isinstance(data, dict):
        data = {}
    data[tgt] = {"at": time.time()}
    try:
        _atomic_write_json(_launch_fail_path(), data)
    except OSError:
        pass


def clear_launch_failure(target: str) -> None:
    tgt = normalize_agent(target)
    p = _launch_fail_path()
    data = _read_json_safe(p)
    if isinstance(data, dict) and tgt in data:
        data.pop(tgt, None)
        try:
            _atomic_write_json(p, data)
        except OSError:
            pass


def recent_launch_failure(target: str) -> bool:
    tgt = normalize_agent(target)
    data = _read_json_safe(_launch_fail_path())
    if not isinstance(data, dict):
        return False
    entry = data.get(tgt)
    if not isinstance(entry, dict):
        return False
    at = entry.get("at")
    if not isinstance(at, (int, float)) or isinstance(at, bool):
        return False
    return (time.time() - float(at)) < LAUNCH_FAIL_COOLDOWN_SECONDS


def brief_for_reply(reply_path: str | Path) -> Path | None:
    p = Path(reply_path)
    low = p.name.lower()
    if low.endswith(".reply.md"):
        return p.with_name(p.name[: -len(".reply.md")] + ".md")
    return None


def write_blocked_reply(reply_path: str | Path, reason: str) -> bool:
    p = Path(reply_path)
    brief = brief_for_reply(p)
    if brief is not None and not brief.is_file():
        return False
    if has_status_line(p):
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        existing = p.read_text(encoding="utf-8-sig", errors="replace") if p.is_file() else ""
        block = f"- Status: blocked\n- Reason: {reason.strip()}\n"
        if existing and not existing.endswith("\n"):
            existing += "\n"
        p.write_text(existing + block, encoding="utf-8")
        return True
    except OSError:
        return False


def _take_back_command(chat_id: str) -> str:
    # Bare "python": PowerShell reads a line that starts with a quoted path as a string, not a command.
    return f'python "{SCRIPT_PATH.as_posix()}" take-back {chat_id}'


def switch(
    source: str,
    chat_id: str,
    folder: str | Path,
    transcript: str | Path,
    extra_user_text: str | None = None,
) -> bool:
    global _last_launch_uncertain
    src = normalize_agent(source)
    target = "antigravity" if src == "claude" else "claude"

    # Never switch a chat that already has a record anywhere under ~/.relay/*/.
    if find_record(chat_id) is not None:
        return False

    proj_name, _, ws_folder = _resolve_workspace_and_project(folder)
    rec_path = relay_home() / proj_name / f"switch-{_safe_id(chat_id)}.json"
    rec_path.parent.mkdir(parents=True, exist_ok=True)

    initial_rec = {
        "from": src,
        "to": target,
        "folder": _canonical_posix(ws_folder),
        "at": _now_iso(),
        "owner": target,
        "state": "opening",
        "stopped": False,
    }
    try:
        fd = os.open(str(rec_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(initial_rec, f, indent=2)
            f.write("\n")
    except FileExistsError:
        return False
    except OSError:
        return False

    launch_attempted = False
    try:
        if src == "claude":
            users, replies = claude_messages(transcript) if transcript else ([], [])
        else:
            users, replies = agy_messages(transcript) if transcript else ([], [])
        if extra_user_text and extra_user_text.strip():
            cleaned_extra = _strip_side_sessions(extra_user_text)
            if cleaned_extra and (not users or users[-1].strip() != cleaned_extra):
                users.append(cleaned_extra)

        brief = write_brief(ws_folder, target, users, replies, transcript, proj_name=proj_name)
        _last_launch_uncertain = False
        launch_attempted = True
        ok = launch(target, ws_folder, brief, _workspace_resolved=True)
        if not ok:
            if _last_launch_uncertain:
                # Chat may already exist; leave the "opening" record so neither agent double-edits.
                notify(
                    f"Relay launch for {target} in {ws_folder.name} timed out or had unknown outcome. "
                    f"Check Orca before editing."
                )
                return False
            try:
                rec_path.unlink(missing_ok=True)
            except OSError:
                pass
            record_launch_failure(target)
            notify(f"Relay failed to open {target} for {ws_folder.name}. Task stayed in {src}.")
            return False

        clear_launch_failure(target)
        initial_rec["state"] = "open"
        initial_rec["brief"] = brief.as_posix()
        initial_rec["reply"] = reply_for_brief(brief).as_posix()
        try:
            _atomic_write_json(rec_path, initial_rec)
        except OSError:
            # Launch already succeeded; keep the "opening" record intact rather than deleting it.
            pass
        return True
    except Exception:
        record_kept = True
        if not launch_attempted:
            try:
                rec_path.unlink(missing_ok=True)
                record_kept = rec_path.exists()
            except OSError:
                record_kept = True
        if record_kept:
            notify(
                f"Relay handover to {target} in {ws_folder.name} ended unexpectedly after starting. "
                f"Check Orca before editing."
            )
        else:
            notify(f"Relay failed to hand over to {target} for {ws_folder.name}. Task stayed in {src}.")
        return False


def _read_stdin_json() -> dict[str, Any] | None:
    try:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw = buf.read().decode("utf-8", errors="replace")
        else:
            raw = sys.stdin.read()
        if not raw.strip():
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _claude_folder_with_enabled(payload: dict[str, Any]) -> tuple[str | None, bool]:
    cwd = payload.get("cwd")
    proj_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    if isinstance(cwd, str) and cwd.strip():
        cwd_s = cwd.strip()
        if enabled(cwd_s):
            return cwd_s, True
        if proj_dir and Path(proj_dir).exists() and enabled(proj_dir):
            return proj_dir, True
        return cwd_s, False
    if proj_dir and Path(proj_dir).exists():
        return proj_dir, enabled(proj_dir)
    return None, False


def _claude_folder(payload: dict[str, Any]) -> str | None:
    folder, _ = _claude_folder_with_enabled(payload)
    return folder


def _handle_claude_limit(payload: dict[str, Any]) -> dict[str, Any]:
    error = payload.get("error")
    if error not in ("rate_limit", "billing_error"):
        return {}

    cfg = load_config()
    model = payload.get("model") or ""
    if isinstance(model, str) and model == cfg["claude_model"]:
        mark_claude_out(model)

    session_id = payload.get("session_id") or ""
    folder, is_enabled = _claude_folder_with_enabled(payload)
    transcript = payload.get("transcript_path") or ""

    users, _ = claude_messages(transcript) if transcript else ([], [])
    first_user = users[0] if users else ""
    reply_path = receiving_reply(first_user)
    if reply_path is not None:
        detail = payload.get("last_assistant_message") or payload.get("error_details") or str(error)
        write_blocked_reply(reply_path, f"Claude hit {error} ({model}): {str(detail)[:300]}")
        return {}

    if not session_id or not folder or not is_enabled:
        return {}
    if find_record(session_id) is not None:
        return {}

    quota = agy_quota(use_cache=False)
    if quota is None or quota <= float(cfg["threshold"]):
        return {}

    switch("claude", session_id, folder, transcript)
    return {}


def _handle_claude_prompt(payload: dict[str, Any]) -> dict[str, Any]:
    session_id = payload.get("session_id") or ""
    if not session_id:
        return {}

    rec_path = find_record(session_id)
    if rec_path is None:
        return {}

    rec = _read_json_safe(rec_path)
    if not isinstance(rec, dict):
        return {}

    owner = rec.get("owner")
    if not owner:
        return {}

    at = rec.get("at") or "earlier"
    cmd = _take_back_command(session_id)
    if rec.get("state") == "opening":
        msg = (
            f"Relay notice: a handover of this task to {owner} started at {at} and may have been "
            f"interrupted before finishing. Do not edit files until you check Orca. "
            f"If no {owner} chat opened, take the task back with: {cmd}"
        )
    else:
        msg = (
            f"Relay notice: {owner} took over this task at {at}. Do not edit project files while "
            f"{owner} owns it. To take the task back here, run: {cmd}"
        )

    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": msg,
        }
    }


def _is_scratch_path(p: str) -> bool:
    low = p.replace("\\", "/").lower()
    return "/chat-scratch/" in low or "/agent-session-attachments" in low


def _agy_folder(payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip() and not _is_scratch_path(cwd):
        return cwd.strip()
    ws = payload.get("workspacePaths")
    if isinstance(ws, list):
        for item in ws:
            if isinstance(item, str) and item.strip() and not _is_scratch_path(item):
                return item.strip()
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    return None


def _handle_agy_stop(payload: dict[str, Any]) -> dict[str, Any]:
    conv_id = payload.get("conversationId") or ""
    root_conv_id = payload.get("rootConversationId") or ""
    if root_conv_id and conv_id and root_conv_id != conv_id:
        return {"decision": ""}

    reason = payload.get("terminationReason") or ""
    if reason != "ERROR":
        return {"decision": ""}
    transcript = payload.get("transcriptPath") or ""
    users, _ = agy_messages(transcript) if transcript else ([], [])
    first_user = users[0] if users else (payload.get("lastUserInput") or "")
    reply_path = receiving_reply(first_user)
    if reply_path is not None:
        err = payload.get("error") or "agy turn ended with ERROR"
        write_blocked_reply(reply_path, f"agy stopped with ERROR: {str(err)[:300]}")
    return {"decision": ""}


def _opening_notice(owner: str, at: str, conv_id: str) -> str:
    cmd = _take_back_command(conv_id)
    return (
        f"Relay notice: a handover of this task to {owner} started at {at} and may have been "
        f"interrupted before finishing. Check Orca to see if a {owner} chat opened; "
        f"if not, take the task back with: {cmd}"
    )


def _handle_agy_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    conv_id = payload.get("conversationId") or ""
    root_conv_id = payload.get("rootConversationId") or ""
    if not conv_id:
        return {}

    # Subagent: never initiate a switch; stop immediately if the root conversation is owned.
    if root_conv_id and root_conv_id != conv_id:
        root_rec_path = find_record(root_conv_id)
        if root_rec_path is not None:
            root_rec = _read_json_safe(root_rec_path)
            if isinstance(root_rec, dict) and root_rec.get("owner"):
                owner = root_rec["owner"]
                msg = (
                    f"Relay: parent conversation {root_conv_id} is owned by {owner}. "
                    f"Stopping subagent to avoid concurrent edits."
                )
                return {
                    "injectSteps": [{"errorMessage": {"userMessage": msg}}],
                    "terminationBehavior": "terminate",
                }
        return {}

    try:
        invocation_num = int(payload.get("invocationNum", 0))
    except (TypeError, ValueError):
        invocation_num = 0

    rec_path = find_record(conv_id)
    if rec_path is not None:
        rec = _read_json_safe(rec_path)
        if not isinstance(rec, dict):
            return {}
        owner = rec.get("owner")
        if not owner:
            return {}

        at = rec.get("at") or "earlier"
        cmd = _take_back_command(conv_id)
        is_opening = rec.get("state") == "opening"

        if is_opening:
            notice = _opening_notice(owner, at, conv_id)
        else:
            notice = (
                f"Relay notice: {owner} took over this task at {at}. Do not edit project files while "
                f"{owner} owns it. To take the task back here, run: {cmd}"
            )

        if invocation_num > 0:
            if rec.get("stopped"):
                return {}
            rec["stopped"] = True
            try:
                _atomic_write_json(rec_path, rec)
            except OSError:
                pass
            return {
                "injectSteps": [{"errorMessage": {"userMessage": notice}}],
                "terminationBehavior": "terminate",
            }

        return {
            "injectSteps": [{"systemMessage": {"systemMessage": notice}}],
        }

    # No existing switch record: decide whether to switch to Claude.
    folder = _agy_folder(payload)
    if not folder or not enabled(folder):
        return {}

    transcript = payload.get("transcriptPath") or ""
    last_user = payload.get("lastUserInput") or ""
    users, _ = agy_messages(transcript) if transcript else ([], [])
    first_user = users[0] if users else last_user
    if receiving_reply(first_user) is not None:
        return {}

    if claude_is_out() or recent_launch_failure("claude"):
        return {}

    quota = agy_quota(use_cache=True)
    if quota is None:
        return {}

    cfg = load_config()
    threshold = float(cfg["threshold"])
    below = (quota < threshold) or (threshold >= 1.0 and quota <= 1.0)
    if not below:
        return {}

    switched = switch("antigravity", conv_id, folder, transcript, extra_user_text=last_user)
    if not switched:
        uncertain_rec_path = find_record(conv_id)
        if uncertain_rec_path is not None:
            uncertain_rec = _read_json_safe(uncertain_rec_path)
            if isinstance(uncertain_rec, dict) and uncertain_rec.get("owner"):
                owner = uncertain_rec["owner"]
                at = uncertain_rec.get("at") or "earlier"
                uncertain_rec["stopped"] = True
                try:
                    _atomic_write_json(uncertain_rec_path, uncertain_rec)
                except OSError:
                    pass
                return {
                    "injectSteps": [{"errorMessage": {"userMessage": _opening_notice(owner, at, conv_id)}}],
                    "terminationBehavior": "terminate",
                }
        return {}

    new_rec_path = find_record(conv_id)
    if new_rec_path is not None:
        rec = _read_json_safe(new_rec_path)
        if isinstance(rec, dict):
            rec["stopped"] = True
            try:
                _atomic_write_json(new_rec_path, rec)
            except OSError:
                pass

    cmd = _take_back_command(conv_id)
    msg = (
        f"Relay: agy quota ({quota:.0%}) is below threshold ({threshold:.0%}). "
        f"Handed this task over to Claude in Orca. To take it back here later, run: {cmd}"
    )
    return {
        "injectSteps": [{"errorMessage": {"userMessage": msg}}],
        "terminationBehavior": "terminate",
    }


def _handle_agy_hook(payload: dict[str, Any]) -> dict[str, Any]:
    event = payload.get("hookEventName") or "PreInvocation"
    if event == "Stop":
        return _handle_agy_stop(payload)
    if event == "PreInvocation":
        return _handle_agy_pre_invocation(payload)
    return {}


def _cmd_hook(args: argparse.Namespace) -> int:
    _configure_stdio()
    try:
        payload = _read_stdin_json()
        if payload is None:
            print("{}")
            return 0
        if args.kind == "claude-limit":
            out = _handle_claude_limit(payload)
        elif args.kind == "claude-prompt":
            out = _handle_claude_prompt(payload)
        elif args.kind == "agy":
            out = _handle_agy_hook(payload)
        else:
            out = {}
        print(json.dumps(out if isinstance(out, dict) else {}))
    except Exception:
        print("{}")
    return 0


_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_TASK_NOTIF_RE = re.compile(r"<task-notification>.*?</task-notification>", re.DOTALL)
_LOCAL_CMD_TAG_RE = re.compile(r"<local-command[^>]*>.*?</local-command[^>]*>", re.DOTALL)
_SIDE_SESSIONS_EVENT_RE = re.compile(r"<side-sessions-event\b[^>]*>.*?</side-sessions-event>", re.DOTALL)
_COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_COMMAND_MSG_RE = re.compile(r"<command-message>.*?</command-message>", re.DOTALL)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
_RECEIVING_RE = re.compile(
    r"""Read\s+(?:"(?P<dq>[^\r\n"]+?\.md)"|`(?P<bq>[^\r\n`]+?\.md)`|'(?P<sq>[^\r\n]+?\.md)'|(?P<uq>[^\r\n"`]+?\.md))\s+and\s+follow\s+it""",
    re.IGNORECASE,
)

MAX_MSG_CHARS = 2000
KEEP_FIRST_USERS = 3
KEEP_LAST_USERS = 20
KEEP_LAST_REPLIES = 5


def _truncate_msg(text: str, limit: int = MAX_MSG_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated]"


def _extract_text_content(content: Any) -> str:
    parts: list[str] = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
    return "\n".join(parts)


def _strip_side_sessions(raw: str) -> str:
    text = _SIDE_SESSIONS_EVENT_RE.sub("", raw).strip()
    if not text or text.startswith("<side-sessions-event"):
        return ""
    return text


def _clean_claude_user_text(raw: str) -> str:
    text = _SYSTEM_REMINDER_RE.sub("", raw)
    text = _TASK_NOTIF_RE.sub("", text)
    text = _LOCAL_CMD_TAG_RE.sub("", text)
    text = _SIDE_SESSIONS_EVENT_RE.sub("", text)
    text = text.strip()
    if not text:
        return ""
    if (
        text.startswith("<task-notification")
        or text.startswith("<local-command")
        or text.startswith("<side-sessions-event")
        or text.startswith("[Request interrupted")
    ):
        return ""

    m_name = _COMMAND_NAME_RE.search(text)
    if m_name:
        cmd_name = m_name.group(1).strip()
        m_args = _COMMAND_ARGS_RE.search(text)
        cmd_args = m_args.group(1).strip() if m_args else ""
        remainder = _COMMAND_MSG_RE.sub("", text)
        remainder = _COMMAND_NAME_RE.sub("", remainder)
        remainder = _COMMAND_ARGS_RE.sub("", remainder).strip()
        pieces = [p for p in (cmd_name, cmd_args, remainder) if p]
        return " ".join(pieces).strip()

    return text


def claude_messages(path: str | Path) -> tuple[list[str], list[str]]:
    users: list[str] = []
    replies: list[str] = []
    p = Path(path)
    if not p.is_file():
        return users, replies

    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("isMeta") or obj.get("isSidechain") or obj.get("isCompactSummary"):
                    continue

                typ = obj.get("type")

                if typ == "attachment":
                    att = obj.get("attachment")
                    if not isinstance(att, dict) or att.get("type") != "queued_command":
                        continue
                    origin = att.get("origin") or obj.get("origin")
                    if not isinstance(origin, dict) or origin.get("kind") != "human":
                        continue
                    cleaned = _clean_claude_user_text(_extract_text_content(att.get("prompt")))
                    if cleaned:
                        users.append(cleaned)
                    continue

                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue

                if typ == "user":
                    cleaned = _clean_claude_user_text(_extract_text_content(msg.get("content")))
                    if cleaned:
                        users.append(cleaned)

                elif typ == "assistant":
                    if msg.get("model") == "<synthetic>":
                        continue
                    cleaned = _extract_text_content(msg.get("content")).strip()
                    if cleaned:
                        replies.append(cleaned)
    except OSError:
        return users, replies

    return users, replies


def agy_messages(path: str | Path) -> tuple[list[str], list[str]]:
    users: list[str] = []
    replies: list[str] = []
    p = Path(path)
    if not p.is_file():
        return users, replies

    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue

                typ = obj.get("type")
                content = obj.get("content")
                if not isinstance(content, str):
                    continue

                if typ == "USER_INPUT":
                    m = _USER_REQUEST_RE.search(content)
                    extracted = _strip_side_sessions(m.group(1) if m else content)
                    if extracted:
                        users.append(extracted)
                elif typ == "PLANNER_RESPONSE":
                    cleaned = content.strip()
                    if cleaned:
                        replies.append(cleaned)
    except OSError:
        return users, replies

    return users, replies


def _is_under_dir(candidate: Path, base: Path) -> bool:
    try:
        cand_norm = Path(_norm_key(candidate))
        base_norm = Path(_norm_key(base))
        return cand_norm.is_relative_to(base_norm)
    except ValueError:
        return False


def receiving_reply(first_user_message: str | None) -> Path | None:
    if not first_user_message or not isinstance(first_user_message, str):
        return None
    for match in _RECEIVING_RE.finditer(first_user_message):
        raw_path = (
            match.group("dq") or match.group("bq") or match.group("sq") or match.group("uq") or ""
        ).strip()
        if not raw_path:
            continue
        cand = Path(raw_path)
        in_relay = _is_under_dir(cand, relay_home()) or any(part.lower() == ".relay" for part in cand.parts)
        if not in_relay:
            continue
        if cand.name.lower().endswith(".reply.md"):
            return cand
        return cand.with_name(cand.stem + ".reply.md")
    return None


def _run_git_text(folder: Path, *args: str, timeout: float = GIT_TIMEOUT) -> tuple[int, str]:
    try:
        proc = _run_text(["git", "-C", str(folder), *args], timeout=timeout)
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _workspace_baseline(folder: Path) -> str:
    deadline = time.monotonic() + GIT_BASELINE_BUDGET
    folder_posix = _canonical_posix(folder)

    def _budget_timeout() -> float | None:
        left = deadline - time.monotonic()
        if left <= 0.05:
            return None
        return min(GIT_TIMEOUT, left)

    rem = _budget_timeout()
    if rem is None:
        return f"{folder_posix}\nBaseline: unavailable"
    common = _git_common_dir(folder, timeout=rem)
    if common is None:
        return f"{folder_posix}\nNot a git repository."

    rem = _budget_timeout()
    rc_b, branch = _run_git_text(folder, "rev-parse", "--abbrev-ref", "HEAD", timeout=rem) if rem else (1, "")
    rem = _budget_timeout()
    rc_c, commit = _run_git_text(folder, "rev-parse", "--short", "HEAD", timeout=rem) if rem else (1, "")
    branch_s = branch.strip() if rc_b == 0 and branch.strip() else "unborn"
    commit_s = commit.strip() if rc_c == 0 and commit.strip() else "none"

    home = Path.home().resolve()
    is_home_repo = (not _is_submodule_common_dir(common)) and (_norm_key(common.parent) == _norm_key(home))
    rem = _budget_timeout()
    if is_home_repo:
        status_cmd = "git status --porcelain -- ."
        rc_s, status_out = (
            _run_git_text(folder, "status", "--porcelain", "--", ".", timeout=rem) if rem else (1, "")
        )
    else:
        status_cmd = "git status --porcelain"
        rc_s, status_out = (
            _run_git_text(folder, "status", "--porcelain", timeout=rem) if rem else (1, "")
        )

    lines = [f"{folder_posix} (branch {branch_s}, commit {commit_s})"]
    if rc_s != 0:
        lines.append(f"Baseline (`{status_cmd}`): unavailable")
        return "\n".join(lines)

    status_lines = [ln for ln in status_out.splitlines() if ln.strip()]
    if not status_lines:
        lines.append(f"Baseline (`{status_cmd}`): clean")
        return "\n".join(lines)

    lines.append(f"Baseline (`{status_cmd}`):")
    lines.extend(status_lines)

    rem = _budget_timeout()
    toplevel = (_git_toplevel(folder, timeout=rem) if rem else None) or folder
    hashes: list[str] = []
    for ln in status_lines:
        rem = _budget_timeout()
        if rem is None:
            break
        if len(ln) < 4:
            continue
        rel = ln[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel.startswith('"') and rel.endswith('"'):
            rel = rel[1:-1]
        fpath = toplevel / rel
        if fpath.is_file():
            rc_h, h_out = _run_git_text(toplevel, "hash-object", str(fpath), timeout=rem)
            if rc_h == 0 and h_out.strip():
                hashes.append(f"- {rel} {h_out.strip()}")
    if hashes:
        lines.append("Hashes (git hash-object):")
        lines.extend(hashes)
    return "\n".join(lines)


def _unique_brief_path(proj_dir: Path, slug: str) -> Path:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    base = f"{stamp}-{slug}"
    done_dir = proj_dir / "done"
    cand = proj_dir / f"{base}.md"
    if not cand.exists() and not (done_dir / cand.name).exists():
        return cand
    idx = 2
    while True:
        cand = proj_dir / f"{base}-{idx}.md"
        if not cand.exists() and not (done_dir / cand.name).exists():
            return cand
        idx += 1


def reply_for_brief(brief_path: str | Path) -> Path:
    p = Path(brief_path)
    if p.name.lower().endswith(".reply.md"):
        return p
    return p.with_name(p.stem + ".reply.md")


def write_brief(
    folder: str | Path,
    target: str,
    users: list[str],
    replies: list[str],
    transcript: str | Path,
    *,
    proj_name: str | None = None,
) -> Path:
    folder_path = Path(folder)
    if proj_name is None:
        proj_name, _ = project(folder_path)
    proj_dir = relay_home() / proj_name
    proj_dir.mkdir(parents=True, exist_ok=True)

    target_label = "agy" if target in ("antigravity", "agy") else target
    brief_path = _unique_brief_path(proj_dir, f"takeover-{_safe_id(target_label)}")
    reply_path = reply_for_brief(brief_path)

    newest_user = users[-1] if users else "(no user message found in transcript)"
    earlier_users = users[:-1] if len(users) > 1 else []

    if len(earlier_users) > KEEP_FIRST_USERS + (KEEP_LAST_USERS - 1):
        omitted = len(earlier_users) - (KEEP_FIRST_USERS + (KEEP_LAST_USERS - 1))
        kept_earlier = (
            earlier_users[:KEEP_FIRST_USERS]
            + [f"[... {omitted} earlier user messages omitted; see full transcript ...]"]
            + earlier_users[-(KEEP_LAST_USERS - 1) :]
        )
    else:
        kept_earlier = earlier_users

    kept_replies = replies[-KEEP_LAST_REPLIES:] if replies else []

    sections: list[str] = [
        f"# Takeover for {target_label}: continue the unfinished task",
        "",
        "## Work in",
        _workspace_baseline(folder_path),
        "",
        "## Unfinished request",
        newest_user,
        "",
        "## Earlier user messages",
    ]
    if kept_earlier:
        for i, msg in enumerate(kept_earlier, 1):
            sections.append(f"### User {i}")
            sections.append(_truncate_msg(msg))
            sections.append("")
    else:
        sections.append("(none)")
        sections.append("")

    sections.append("## Last replies from previous agent")
    if kept_replies:
        for i, rep in enumerate(kept_replies, 1):
            sections.append(f"### Reply {i}")
            sections.append(_truncate_msg(rep))
            sections.append("")
    else:
        sections.append("(none)")
        sections.append("")

    sections.extend(
        [
            "## Context",
            f"Full transcript (includes tool output): {Path(transcript).as_posix() if transcript else '(unavailable)'}",
            "",
            "## Rules",
            "- First, briefly tell the user what you understood from this brief.",
            "- Read the last replies and check the workspace first; the request above may already be finished.",
            "- Carry on the unfinished request above.",
            "- Do not commit or push.",
            "- Ask the user before you send, publish, delete anything you did not create, or spend anything (the previous agent may have already done part of the work).",
            "",
            "## Reply",
            f"Write {reply_path.as_posix()} starting with a line `Status: done`, `Status: partly done`, or `Status: blocked`, followed by:",
            "- Files changed, and each check run with its output",
            "- Open questions",
            "",
        ]
    )

    brief_path.write_text("\n".join(sections), encoding="utf-8", errors="replace")
    return brief_path


_STATUS_LINE_RE = re.compile(
    r"(?:^\s*(?:[-*]\s*)?(?:\*\*)?Status:(?:\*\*)?\s*\S|^\s*#{1,6}\s*Status\s*\r?\n\s*\S)",
    re.IGNORECASE | re.MULTILINE,
)

_AGENT_ALIASES = {
    "agy": "antigravity",
    "gemini": "antigravity",
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "codex",
    "chatgpt": "codex",
}


def normalize_agent(agent: str) -> str:
    return _AGENT_ALIASES.get(agent.strip().lower(), agent.strip().lower())


def has_status_line(reply_path: str | Path) -> bool:
    p = Path(reply_path)
    if not p.is_file():
        return False
    try:
        text = p.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    return _STATUS_LINE_RE.search(text) is not None


def _orca_is_ready(orca: str) -> bool:
    try:
        proc = _run_text([orca, "status", "--json"], timeout=ORCA_STATUS_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    out = proc.stdout.strip()
    if not out:
        return True
    try:
        data = json.loads(out)
    except ValueError:
        low = out.lower()
        return "apprunning: true" in low and "runtimereachable: true" in low
    if not isinstance(data, dict):
        return False
    if data.get("ok") is False:
        return False
    res = data.get("result")
    if isinstance(res, dict):
        app = res.get("app")
        rt = res.get("runtime")
        if isinstance(app, dict) and app.get("running") is False:
            return False
        if isinstance(rt, dict) and rt.get("reachable") is False:
            return False
    return True


def launch(
    agent: str,
    folder: str | Path,
    brief: str | Path,
    *,
    _workspace_resolved: bool = False,
) -> bool:
    global _last_launch_uncertain
    _last_launch_uncertain = False

    agent_id = normalize_agent(agent)
    orca = find_orca()

    if not _orca_is_ready(orca):
        try:
            open_proc = _run_text([orca, "open", "--json"], timeout=ORCA_OPEN_TIMEOUT)
            if open_proc.returncode != 0:
                return False
        except (OSError, subprocess.SubprocessError):
            return False

    ws = Path(folder) if _workspace_resolved else workspace_folder(folder)
    folder_posix = _canonical_posix(ws)
    brief_posix = _canonical_posix(brief)
    prompt = f"Read {brief_posix} and follow it."
    cmd = [
        orca,
        "agent",
        "launch",
        "--agent",
        agent_id,
        "--surface",
        "chat",
        "--worktree",
        f"path:{folder_posix}",
        "--prompt",
        prompt,
        "--focus",
        "--json",
    ]
    if agent_id == "claude":
        model = load_config().get("claude_model", DEFAULT_CLAUDE_MODEL)
        if model:
            cmd.extend(["--model", model])

    try:
        proc = _run_text(cmd, timeout=ORCA_LAUNCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        _last_launch_uncertain = True
        return False
    except (OSError, subprocess.SubprocessError):
        return False

    out = proc.stdout.strip()
    if "outcome_unknown" in out or "outcome_unknown" in (proc.stderr or ""):
        _last_launch_uncertain = True
        return False

    if proc.returncode != 0:
        return False
    if out:
        try:
            data = json.loads(out)
            if isinstance(data, dict) and data.get("ok") is False:
                return False
        except ValueError:
            pass
    return True


_TOAST_PS_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
    "$msg = [System.Security.SecurityElement]::Escape([string]$env:RELAY_NOTIFY_TEXT); "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">Relay</text><text id=\"2\">' + $msg + '</text></binding></visual></toast>'); "
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
    "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Windows PowerShell'); "
    "$notifier.Show($toast)"
)


def notify(text: str) -> bool:
    if sys.platform != "win32":
        return False
    env = os.environ.copy()
    env["RELAY_NOTIFY_TEXT"] = str(text).replace("\x00", "")
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _TOAST_PS_SCRIPT],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=NOTIFY_TIMEOUT,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def wait_for_reply(reply_path: str | Path, minutes: float = 30.0, poll_interval: float = 2.0) -> bool:
    p = Path(reply_path)
    deadline = time.monotonic() + max(0.0, float(minutes) * 60.0)
    while True:
        if has_status_line(p):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))


def _infer_folder_from_brief(brief_path: Path) -> str | None:
    try:
        text = brief_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    m = re.search(r"^##\s+Work in\s*\r?\n([^\r\n]+)", text, re.MULTILINE)
    if not m:
        return None
    line = m.group(1).strip()
    cand = line.split(" (", 1)[0].strip()
    if cand and Path(cand).exists():
        return cand
    return None


def _cmd_start(args: argparse.Namespace) -> int:
    brief = Path(args.brief)
    folder = args.folder or _infer_folder_from_brief(brief) or os.getcwd()
    if launch(args.agent, folder, brief):
        print(f"Started {normalize_agent(args.agent)} in {_canonical_posix(workspace_folder(folder))} with {_canonical_posix(brief)}")
        return 0
    print(f"Failed to start {args.agent} via Orca for {_canonical_posix(folder)}.", file=sys.stderr)
    return 1


def _cmd_wait(args: argparse.Namespace) -> int:
    reply = Path(args.reply)
    if wait_for_reply(reply, minutes=args.minutes):
        try:
            text = reply.read_text(encoding="utf-8-sig", errors="replace")
            m = _STATUS_LINE_RE.search(text)
            if m:
                end = text.find("\n", m.end())
                snippet = text[m.start() : end if end != -1 else len(text)]
                line = " ".join(snippet.split())
            else:
                line = "Status found"
            print(f"Reply ready ({reply.as_posix()}): {line}")
        except OSError:
            print(f"Reply ready: {reply.as_posix()}")
        return 0
    print(f"Timed out waiting for {reply.as_posix()}. Run /relay check when ready.", file=sys.stderr)
    return 1


def _cmd_auto(args: argparse.Namespace) -> int:
    folder = Path(args.folder or os.getcwd())
    try:
        folder_resolved = folder.resolve()
    except OSError:
        folder_resolved = Path(os.path.abspath(str(folder)))

    _, root = project(folder_resolved)
    cfg = load_config()

    if args.action == "on":
        if _is_home_or_parent(folder_resolved) or _is_home_or_parent(root):
            print("Refusing to enable auto-switching on the home folder or its parents.", file=sys.stderr)
            return 1
        orca = find_orca()
        add_cmd = [orca, "repo", "add", "--path", _canonical_posix(root), "--json"]
        if not (root / ".git").exists():
            add_cmd.extend(["--kind", "folder"])
        try:
            proc = _run_text(add_cmd, timeout=ORCA_LAUNCH_TIMEOUT)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                if "already" not in detail.lower():
                    print(f"orca repo add failed: {detail}", file=sys.stderr)
                    return 1
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"orca repo add failed: {exc}", file=sys.stderr)
            return 1

        root_posix = _canonical_posix(root)
        existing_keys = {_norm_key(p) for p in cfg["projects"]}
        if _norm_key(root_posix) not in existing_keys:
            cfg["projects"].append(root_posix)
        save_config(cfg)
        print(f"Auto-switching ON for {root_posix}")
        return 0

    # action == "off"
    drop_keys = {_norm_key(root), _norm_key(folder_resolved)}
    en = enabled_root(folder_resolved)
    if en is not None:
        drop_keys.add(_norm_key(en))
    cfg["projects"] = [p for p in cfg["projects"] if _norm_key(p) not in drop_keys]
    save_config(cfg)
    print(f"Auto-switching OFF for {_canonical_posix(root)}")
    return 0


def _cmd_take_back(args: argparse.Namespace) -> int:
    rec_path = find_record(args.chat_id)
    if rec_path is None:
        print(f"No switch record found for chat id: {args.chat_id}", file=sys.stderr)
        return 1
    data = _read_json_safe(rec_path)
    if not isinstance(data, dict):
        print(f"Switch record is damaged: {rec_path}", file=sys.stderr)
        return 1
    data["owner"] = None
    _atomic_write_json(rec_path, data)
    print(f"Cleared owner on {rec_path} (switched-once record kept).")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    folder = Path(args.folder or os.getcwd())
    ws = workspace_folder(folder)
    name, root = project(ws)
    cfg = load_config()
    is_on = enabled(folder)
    print(f"Project: {name} ({_canonical_posix(root)})")
    print(f"Auto-switching: {'on' if is_on else 'off'}")
    print(f"Claude model: {cfg['claude_model']}")
    print(f"Threshold: {cfg['threshold']:.0%}")

    proj_dir = relay_home() / name
    folder_key = _norm_key(ws)
    records: list[tuple[Path, dict[str, Any]]] = []
    if proj_dir.is_dir():
        for p in sorted(proj_dir.glob("switch-*.json")):
            rec = _read_json_safe(p)
            if isinstance(rec, dict):
                rec_folder = rec.get("folder")
                if not rec_folder or _norm_key(rec_folder) == folder_key:
                    records.append((p, rec))
    if records:
        print("Switch records:")
        for p, rec in records:
            print(
                f"  - {p.stem}: {rec.get('from')} -> {rec.get('to')}, "
                f"owner={rec.get('owner')}, state={rec.get('state')}, at={rec.get('at')}"
            )
    else:
        print("Switch records: none")

    out_info = claude_out_info()
    if out_info:
        until_dt = datetime.datetime.fromtimestamp(float(out_info["until"]), tz=datetime.timezone.utc)
        print(f"Claude status: out until {until_dt.strftime('%Y-%m-%dT%H:%M:%SZ')} (model={out_info.get('model')})")
    else:
        print("Claude status: available")

    quota = agy_quota(use_cache=False)
    if quota is None:
        print("agy quota: unavailable")
    else:
        print(f"agy quota: {quota:.1%}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="relay.py", description="Relay work between Claude, agy, and Codex.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auto = sub.add_parser("auto", help="Turn automatic switching on or off for a project.")
    p_auto.add_argument("action", choices=["on", "off"])
    p_auto.add_argument("folder", nargs="?", default=None)
    p_auto.set_defaults(func=_cmd_auto)

    p_status = sub.add_parser("status", help="Show relay status for a folder.")
    p_status.add_argument("folder", nargs="?", default=None)
    p_status.set_defaults(func=_cmd_status)

    p_tb = sub.add_parser("take-back", help="Clear owner on a switched chat record.")
    p_tb.add_argument("chat_id")
    p_tb.add_argument("--folder", default=None)
    p_tb.set_defaults(func=_cmd_take_back)

    p_start = sub.add_parser("start", help="Open Orca if needed and start an agent chat.")
    p_start.add_argument("agent", choices=["antigravity", "agy", "gemini", "claude", "codex", "chatgpt"])
    p_start.add_argument("brief")
    p_start.add_argument("--folder", default=None)
    p_start.set_defaults(func=_cmd_start)

    p_wait = sub.add_parser("wait", help="Wait until a reply file has a Status: line.")
    p_wait.add_argument("reply")
    p_wait.add_argument("--minutes", type=float, default=30.0)
    p_wait.set_defaults(func=_cmd_wait)

    p_hook = sub.add_parser("hook", help="Hook entry points (reads JSON on stdin).")
    p_hook.add_argument("kind", choices=["claude-limit", "claude-prompt", "agy"])
    p_hook.set_defaults(func=_cmd_hook)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
