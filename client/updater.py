"""
Auto-updater for WinZapp.

Flow:
  1. UpdateChecker runs in a background thread at startup (if updates_enabled).
  2. If a newer version is found, show UpdateDialog on the main thread.
  3. User clicks "Sim" -> UpdateProgressDialog downloads the ZIP then installs.
  4. User clicks "Nao" -> retry in 3 hours.
  5. User clicks "Quais as novidades?" -> WhatsNewDialog shows changelog.
  6. After install: batch script waits for our PID, copies files, restarts.
"""

import hashlib
import json
import os
import re
import sys
import time
import zipfile
import tempfile
import threading
import logging
import ctypes
import subprocess
import requests
import wx

from app_paths import _outer_exe_dir, _is_frozen, resource_path, log_path
from config import GITHUB_API_LATEST_RELEASE
from update_node_kill import bridge_stop_lines, node_kill_lines, own_node_pids
from version import __version__

try:
    from core.connection_engine import NEONIZE_PORT as BRIDGE_PORT
    from core.neonize_bridge_process import PACKAGED_EXE as BRIDGE_EXE, recorded_bridge_pid
except Exception:  # the updater must never fail over the bridge lookup
    BRIDGE_PORT = 6300
    BRIDGE_EXE = "neonize_bridge.exe"

    def recorded_bridge_pid():
        return 0


# ── Dedicated persistent updater log ─────────────────────────────────────────
# The main log.log is truncated on every launch (see setup_logging in
# main.py), so an updater that "shows it updated" but then fails mid-install
# would leave no trace by the time the new build boots. This module-level
# logger appends to a separate updater.log in the SAME logs/ folder (next to
# wppconnect.log etc.), does NOT rotate/truncate, and records every step of
# the update flow with full context so the failure point is always findable.
_UPDATER_LOGGER = None
_UPDATER_LOG_PATH = None


def _ensure_updater_logger():
    """Create (once) the dedicated updater file logger.

    The log goes in the APP ROOT's logs/ folder — the same place the batch
    installer writes updater_installer.log (next to api/, lib/, WinZapp.exe),
    NOT the per-account data dir that log_path() resolves to. A user who must
    diagnose a failed update looks in the install folder, so both updater
    logs must live side by side there.
    """
    global _UPDATER_LOGGER, _UPDATER_LOG_PATH
    if _UPDATER_LOGGER is not None:
        return _UPDATER_LOGGER
    _logger = logging.getLogger("updater.dedicated")
    _logger.setLevel(logging.DEBUG)
    _logger.propagate = False  # keep it self-contained; main logging already knows
    try:
        # Primary: app root logs/ dir (same folder as updater_installer.log).
        log_dir = os.path.join(_outer_exe_dir(), "logs")
        log_file = os.path.join(log_dir, "updater.log")
        os.makedirs(log_dir, exist_ok=True)
        # If the app root is not writable (rare), fall back to log_path().
        if not os.access(log_dir, os.W_OK):
            raise OSError(f"app-root logs dir not writable: {log_dir}")
        _UPDATER_LOG_PATH = log_file
        fh = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] (%(filename)s:%(lineno)d) - %(message)s"
        ))
        _logger.addHandler(fh)
        _logger.debug("=" * 70)
        _logger.debug("UPDATER DEDICATED LOG SESSION START — local version=%s", __version__)
        _logger.debug("=" * 70)
    except Exception:
        try:
            # Fallback: per-account logs dir (log_path()) if app root unusable.
            log_dir = log_path()
            os.makedirs(log_dir, exist_ok=True)
            log_file = log_path("updater.log")
            _UPDATER_LOG_PATH = log_file
            fh = logging.FileHandler(log_file, mode="a", encoding="utf-8")
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(logging.Formatter(
                "%(asctime)s [%(levelname)s] (%(filename)s:%(lineno)d) - %(message)s"
            ))
            _logger.addHandler(fh)
            _logger.debug("=" * 70)
            _logger.debug("UPDATER DEDICATED LOG SESSION START (fallback path) — local version=%s", __version__)
            _logger.debug("=" * 70)
        except Exception:
            # Never let logging setup break the updater itself.
            _logger = logging.getLogger("updater.dedicated")
            _logger.setLevel(logging.DEBUG)
            _logger.propagate = True
    _UPDATER_LOGGER = _logger
    return _logger


def log_updater(level: int, msg: str, *args, **kwargs):
    """Log to BOTH the normal app log and the dedicated updater.log.

    Use this everywhere inside the updater flow so the failure point is
    always visible in updater.log regardless of main logging rotation.
    """
    logging.log(level, "Auto-updater: " + msg, *args, **kwargs)  # normal log
    try:
        _ensure_updater_logger().log(level, msg, *args, **kwargs)  # dedicated
    except Exception:
        pass


FULL_UPDATE_ASSET = "WinZapp.zip"
CLIENT_ONLY_UPDATE_ASSET = "WinZappClient.zip"
DISTRIBUTION_METADATA = "distribution.json"


def _distribution_variant(install_dir: str | None = None) -> str:
    """Return the installed package flavor; old installs default to full."""
    root = install_dir or _outer_exe_dir()
    path = os.path.join(root, DISTRIBUTION_METADATA)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        variant = str(data.get("variant") or "").strip().lower()
        if variant == "client-only":
            return "client-only"
    except Exception:
        pass
    return "full"


def is_client_only_install(install_dir: str | None = None) -> bool:
    return _distribution_variant(install_dir) == "client-only"


def find_zip_asset(assets, *, client_only: bool | None = None) -> str:
    """Find the update ZIP matching this installation's distribution flavor.

    Client-only installations deliberately have no fallback to WinZapp.zip:
    falling back would silently reinstall node/, api/, api_patches/ and git/.
    """
    if client_only is None:
        client_only = is_client_only_install()
    desired = CLIENT_ONLY_UPDATE_ASSET if client_only else FULL_UPDATE_ASSET
    fallback = ""
    for asset in assets or []:
        name = str(asset.get("name") or "")
        url = asset.get("browser_download_url") or ""
        if name.lower() == desired.lower():
            return url
        if (not client_only and name.lower().endswith(".zip")
                and name.lower() != CLIENT_ONLY_UPDATE_ASSET.lower() and not fallback):
            fallback = url
    return "" if client_only else fallback


def _find_sha256sums_asset(assets: list) -> str:
    """Return the browser_download_url of a SHA256SUMS.txt asset in a GitHub
    release's asset list, or "" if the release predates this check (older
    releases published before CI started generating one)."""
    for asset in assets:
        if (asset.get("name") or "").lower() == "sha256sums.txt":
            return asset.get("browser_download_url", "")
    return ""


def _verify_sha256sums(file_path: str, filename: str, sha256sums_url: str) -> "tuple[bool, str]":
    """Verify file_path's SHA256 against the checksum manifest published
    alongside the GitHub release (see .github/workflows/release.yml's
    "Generate SHA256SUMS.txt" step). Returns (ok, detail).

    Fails OPEN (ok=True) only when sha256sums_url itself is empty — i.e. the
    release predates this feature and never published a manifest at all;
    there is nothing to compare against, so refusing to update forever on
    every pre-existing release would be worse than the risk it closes going
    forward. Any release that DOES publish a manifest is fully enforced:
    a fetch failure, a missing entry for our filename, or an actual hash
    mismatch all fail CLOSED and abort the install.
    """
    if not sha256sums_url:
        log_updater(
            logging.WARNING,
            "Release has no SHA256SUMS.txt asset (older release) — skipping checksum verification for %s.",
            filename,
        )
        return True, ""
    try:
        resp = requests.get(sha256sums_url, timeout=15)
        resp.raise_for_status()
    except Exception as exc:
        return False, f"Failed to download SHA256SUMS.txt: {exc}"

    expected = ""
    for line in resp.text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip().lstrip("*") == filename:
            expected = parts[0].strip().lower()
            break

    if not expected:
        return False, f"No checksum entry for {filename} in SHA256SUMS.txt"

    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha256.update(chunk)
    actual = sha256.hexdigest().lower()

    if actual != expected:
        return False, f"Checksum mismatch for {filename}: expected {expected}, got {actual}"

    log_updater(logging.INFO, "Checksum verified for %s (%s).", filename, actual)
    return True, ""


def _safe_extract_zip(zf: zipfile.ZipFile, dest_dir: str) -> None:
    """Extract *zf* into *dest_dir*, rejecting any member whose path would
    land outside dest_dir (zip-slip: a member name like "../../evil.exe" or
    an absolute path). zipfile.ZipFile.extractall() sanitizes some of this on
    modern Python but not all of it, and this ZIP is untrusted content
    downloaded over the network (a GitHub release asset, but still an
    external input) rather than something WinZapp generated itself."""
    dest_dir = os.path.abspath(dest_dir)
    for member in zf.namelist():
        target = os.path.abspath(os.path.join(dest_dir, member))
        if not (target == dest_dir or target.startswith(dest_dir + os.sep)):
            raise ValueError(f"Refusing to extract unsafe zip member path: {member!r}")
    zf.extractall(dest_dir)


# ── Version helpers ───────────────────────────────────────────────────────────

_PRE_ORDER = {"dev": 0, "alpha": 1, "beta": 2, "": 3}

_VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.(\d+)(dev|alpha|beta)?$", re.IGNORECASE)


def parse_version(v: str):
    """Parse "1.2.3.4suffix" -> ((1,2,3,4), suffix) or None on failure."""
    if not v:
        return None
    m = _VER_RE.match(v.strip())
    if not m:
        return None
    nums   = tuple(int(m.group(i)) for i in range(1, 5))
    suffix = (m.group(5) or "").lower()
    return (nums, suffix)


def is_newer(remote: str, local: str) -> bool:
    """Return True if remote version is strictly newer than local."""
    r = parse_version(remote)
    lo = parse_version(local)
    if r is None or lo is None:
        return False
    r_nums, r_suf = r
    l_nums, l_suf = lo
    r_key = (r_nums, _PRE_ORDER.get(r_suf, 0))
    l_key = (l_nums, _PRE_ORDER.get(l_suf, 0))
    return r_key > l_key


# ── Changelog parser ──────────────────────────────────────────────────────────

_HDR_RE = re.compile(r"^V(\d+\.\d+\.\d+\.(?:\d+)(?:dev|alpha|beta)?)\s*$", re.IGNORECASE)


def get_changelog_for_update(changelog_text: str, current: str, new: str) -> str:
    """
    Extract changelog entries for all versions > current and <= new.
    Returns empty string if no relevant entries found.
    """
    c_parsed = parse_version(current)
    n_parsed = parse_version(new)
    if c_parsed is None or n_parsed is None:
        return ""

    c_key = (c_parsed[0], _PRE_ORDER.get(c_parsed[1], 0))
    n_key = (n_parsed[0], _PRE_ORDER.get(n_parsed[1], 0))

    # Split into sections by "V1.2.3.4" header lines
    sections = []
    cur_ver   = None
    cur_lines = []
    for line in changelog_text.splitlines():
        m = _HDR_RE.match(line.strip())
        if m:
            if cur_ver is not None:
                sections.append((cur_ver, cur_lines))
            cur_ver   = m.group(1)
            cur_lines = []
        else:
            if cur_ver is not None:
                cur_lines.append(line)
    if cur_ver is not None:
        sections.append((cur_ver, cur_lines))

    result_parts = []
    for ver_str, lines in sections:
        parsed = parse_version(ver_str)
        if parsed is None:
            continue
        key = (parsed[0], _PRE_ORDER.get(parsed[1], 0))
        if c_key < key <= n_key:
            body = "\n".join(lines).strip()
            if body:
                result_parts.append(f"V{ver_str}\n{body}")

    return "\n\n".join(result_parts)


def _read_changelog_file(lang_code: str) -> str:
    """Return the raw text of changelog_<lang_code>.txt shipped next to the
    app, or "" if it doesn't exist / can't be read."""
    path = resource_path(f"changelog_{lang_code}.txt")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        log_updater(logging.WARNING, "Failed to read changelog file %s", path, exc_info=True)
        return ""


def load_changelog_text(lang_code: str) -> str:
    """
    Resolve the changelog text to show in "What's new".

    Looks for changelog_<lang_code>.txt next to the app first (kept current
    without a WinZapp rebuild, just like language_map.json is for language
    names), falls back to changelog_en-US.txt if the user's configured
    language has none, and returns "" if neither exists so the caller can
    fall back to the GitHub release notes as a last resort.
    """
    text = _read_changelog_file(lang_code)
    if text:
        return text
    if lang_code != "en-US":
        text = _read_changelog_file("en-US")
        if text:
            return text
    return ""


def resolve_changelog(local_version: str, remote_version: str, lang_code: str, release_body: str = "") -> str:
    """
    Resolve the text to show in the "What's new" dialog for an update from
    *local_version* to *remote_version*.

    Preference order:
      1. changelog_<lang_code>.txt (or changelog_en-US.txt as fallback),
         filtered down to just the entries between local_version (exclusive)
         and remote_version (inclusive) via get_changelog_for_update(). If a
         file was found but has no version-tagged entries in that range
         (e.g. it predates the "V1.2.3.4" header convention), its raw
         content is shown as-is rather than being silently discarded.
      2. The raw GitHub release body — used only when neither changelog
         file exists at all, since it's written per-release rather than
         per-version and isn't guaranteed to describe every version in the
         jump when several were skipped between checks.
    """
    raw = load_changelog_text(lang_code)
    if raw:
        filtered = get_changelog_for_update(raw, local_version, remote_version)
        return filtered if filtered else raw.strip()
    return (release_body or "").strip()


def _wrap_changelog_text(text: str, width: int = 100) -> str:
    """Word-wrap *text* to *width* columns per line for display in the
    What's New TextCtrl, never breaking a word mid-way. Blank lines
    (paragraph/section breaks) are preserved as-is."""
    import textwrap
    out_lines = []
    for line in text.splitlines():
        if not line.strip():
            out_lines.append("")
            continue
        wrapped = textwrap.wrap(line, width=width, break_long_words=False, break_on_hyphens=False)
        out_lines.extend(wrapped if wrapped else [""])
    return "\n".join(out_lines)


# ── Install helpers ───────────────────────────────────────────────────────────

def _oem_encoding() -> str:
    """The code page cmd.exe decodes a .bat file with.

    Not the one Python writes text in by default, and not UTF-8: a console
    reads a batch script in the OEM code page (CP852 on a Polish Windows,
    CP850 on a Portuguese one, ...). GetOEMCP() is what actually answers
    that; cp850 is a last-resort guess if the call is unavailable.
    """
    try:
        return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
    except Exception:
        return "cp850"


def _console_safe_path(path: str) -> str:
    """*path* in a form a batch script can carry safely — its 8.3 short form
    when the long one has characters outside ASCII.

    A path like ``C:\\Users\\Paweł\\AppData\\Local\\WinZapp`` written into a
    .bat as UTF-8 reaches cmd.exe as mojibake, because cmd decodes the file in
    the OEM code page (see _oem_encoding()). Every command that path appears
    in then addresses a directory that does not exist — which is exactly how
    an update could copy nothing, write no failure marker (the marker path
    contains the same character), and never relaunch the app (so does the
    exe path), leaving no trace of why. Reported from a Windows account whose
    name contains "ł" (issue #83).

    GetShortPathNameW returns the 8.3 alias, which is pure ASCII, so the
    script becomes code-page-independent. It needs the path to exist and 8.3
    generation to be enabled on the volume; when either isn't true it returns
    the long path unchanged and the caller falls back to writing the script
    in the OEM code page instead.
    """
    if not path or path.isascii() or sys.platform != "win32":
        return path
    try:
        buf = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(path, buf, len(buf))
        if length and buf.value and buf.value.isascii():
            return buf.value
        logging.info(
            "Auto-updater: no ASCII 8.3 name for %r (8.3 generation disabled?) "
            "— falling back to the OEM code page for the script.", path,
        )
    except Exception:
        logging.exception("Auto-updater: GetShortPathNameW failed for %r", path)
    return path


def _build_installer_script(source_dir: str, install_dir: str, exe_path: str,
                            log_path: str, marker_path: str, pid: int,
                            api_port: int, extra_pids: "list[int] | tuple" = (),
                            node_pids: "list[int] | tuple" = (),
                            bridge_pids: "list[int] | tuple" = ()) -> str:
    """The batch script text. Pure — every path is already console-safe.

    Kept apart from _run_batch_installer() so what the script says can be
    asserted without launching anything.

    ``extra_pids`` are the other accounts' processes: the script must not
    copy over WinZapp.exe and its DLLs while any of them still has those
    files mapped — that xcopy fails with a sharing violation and relaunches
    the old build, which the next update check offers again (the "atualiza
    e não muda" loop with two accounts open). They have already been asked
    to quit over IPC by the time this runs; waiting here covers the seconds
    between their ACK and the process actually being gone.

    ``node_pids`` are WinZapp's own Node processes on ``api_port`` and
    ``bridge_pids`` its Neonize bridge, both found by
    update_node_kill.own_node_pids()/recorded_bridge_pid() while WinZapp was
    still running. Nothing else is ever stopped: this script used to
    taskkill node.exe/chrome.exe/chromium.exe by name, machine-wide, which
    closed the user's own Chrome (and any Node of theirs) on every update.
    """
    in_progress_marker = os.path.join(install_dir, "update_in_progress.marker")

    wait_blocks = "".join(
        f"set /a WAIT{i}_SECONDS=0\n"
        f":WAIT{i}\n"
        f'tasklist /FI "PID eq {p}" 2>NUL | find "{p}" >NUL\n'
        "if not errorlevel 1 (\n"
        f"    set /a WAIT{i}_SECONDS+=1\n"
        f"    if !WAIT{i}_SECONDS! GEQ 60 goto OTHER_ACCOUNT_TIMEOUT\n"
        "    timeout /t 1 /nobreak >NUL\n"
        f"    goto WAIT{i}\n"
        ")\n"
        for i, p in enumerate(extra_pids, start=1)
    )
    return (
        "@echo off\n"
        "setlocal EnableDelayedExpansion\n"
        # Keep one previous run's log (as .old) before truncating: this file
        # is the only record of what the installer actually did, and an
        # update that goes wrong right as the app exits (issue: a Node/
        # WPPConnect crash mid-update, "desconexão ao atualizar") is exactly
        # the case where the CURRENT run's log alone can't show whether this
        # same update flow has misbehaved before. A silent `> "{log_path}"`
        # below would erase that history on every single update, healthy or
        # not — so move it aside first (best-effort; a locked/missing file
        # from the very first update ever just does nothing here).
        f'move /Y "{log_path}" "{log_path}.old" >NUL 2>&1\n'
        f'echo update_in_progress > "{in_progress_marker}"\n'
        f'> "{log_path}" echo [WinZapp] update started %DATE% %TIME%\n'
        # The active code page goes into the log first: when a path does come
        # out wrong, this is the single fact that explains it, and the old
        # script left no record of anything at all.
        f'>> "{log_path}" chcp\n'
        f'>> "{log_path}" echo source: {source_dir}\n'
        f'>> "{log_path}" echo target: {install_dir}\n'
        ":WAIT\n"
        f'tasklist /FI "PID eq {pid}" 2>NUL | find "{pid}" >NUL\n'
        "if not errorlevel 1 (\n"
        "    timeout /t 1 /nobreak >NUL\n"
        "    goto WAIT\n"
        ")\n"
        + wait_blocks +
        # Give child processes a moment to exit, then stop only WinZapp's
        # own Node/bridge if either is still holding its files. Never by
        # image name: chrome.exe/node.exe by name is the user's browser and
        # their own programs too (update_node_kill.py).
        "timeout /t 2 /nobreak >NUL\n"
        + node_kill_lines(node_pids, api_port, log_path)
        + bridge_stop_lines(bridge_pids, log_path, image=BRIDGE_EXE) +
        "timeout /t 1 /nobreak >NUL\n"
        f'if exist "{install_dir}\\api\\src" rmdir /s /q "{install_dir}\\api\\src"\n'
        f'if exist "{install_dir}\\api\\dist" rmdir /s /q "{install_dir}\\api\\dist"\n'
        f'if exist "{install_dir}\\api_patches" rmdir /s /q "{install_dir}\\api_patches"\n'
        # xcopy's exit code was previously never checked, so a failed copy
        # (locked file, disk full, permissions) silently relaunched whatever
        # was already in install_dir — the user saw the app come back and
        # assumed the update worked. errorlevel 4+ means xcopy itself failed
        # (as opposed to 0/1, which just mean "nothing to copy"/"success");
        # leave a marker file WinZapp checks on next startup so the user is
        # told instead of silently running a stale/partial install.
        f'xcopy /E /Y /I /H "{source_dir}\\*" "{install_dir}\\" >> "{log_path}" 2>&1\n'
        # One retry, because the failure this converts is transient and
        # common. Reported live: an update that copied hundreds of files
        # into the install directory and then died on "Violacao de
        # compartilhamento" — a sharing violation on a freshly-written
        # .pyd, i.e. an on-access antivirus scan holding a file xcopy had
        # just put there. WinZapp itself had already exited (the WAIT loop
        # above) and its Node was killed, so nothing of ours held it; five
        # seconds later it would have been free. Without a retry the user
        # got update_failed.marker, an install that had ALREADY been
        # partially overwritten, and the old exe relaunched over it.
        #
        # Safe to repeat: xcopy /E /Y /I /H is idempotent — every file it
        # already wrote is overwritten with the same bytes — so the second
        # pass either finishes the copy or fails the same way, and only
        # then is the update declared failed.
        "if errorlevel 4 (\n"
        f'    >> "{log_path}" echo xcopy hit a locked file - retrying once in 5s\n'
        "    timeout /t 5 /nobreak >NUL\n"
        f'    xcopy /E /Y /I /H "{source_dir}\\*" "{install_dir}\\" >> "{log_path}" 2>&1\n'
        ")\n"
        "if errorlevel 4 (\n"
        f'    >> "{log_path}" echo xcopy FAILED\n'
        f'    echo update failed > "{marker_path}"\n'
        f'    del /q "{in_progress_marker}" 2>NUL\n'
        f'    if exist "{exe_path}" start "" "{exe_path}"\n'
        # Deliberately not deleted on failure: the script and its log are the
        # only evidence of what went wrong, and erasing them is what made the
        # original report impossible to diagnose from the user's machine.
        "    exit /b 1\n"
        ")\n"
        f'>> "{log_path}" echo xcopy OK\n'
        f'del /q "{in_progress_marker}" 2>NUL\n'
        f'if exist "{exe_path}" start "" "{exe_path}"\n'
        'del "%~f0"\n'
        "goto :EOF\n"
        ":OTHER_ACCOUNT_TIMEOUT\n"
        f'>> "{log_path}" echo timed out waiting for another WinZapp account to exit\n'
        f'echo update failed: another WinZapp account did not exit > "{marker_path}"\n'
        f'del /q "{in_progress_marker}" 2>NUL\n'
        f'if exist "{exe_path}" start "" "{exe_path}"\n'
        "exit /b 1\n"
    )


def _write_installer_script(bat_path: str, script: str) -> bool:
    """Write *script* so cmd.exe reads it back correctly. Returns success.

    ASCII (the normal case, and what _console_safe_path() aims for) is written
    as-is. Anything left over is written in the code page cmd will decode it
    with — never UTF-8, which is what made a non-ASCII install path unusable.
    A script that cannot be represented at all is refused rather than written
    corrupt: the caller then reports a failed update instead of closing the
    app for an installer that would quietly do nothing.
    """
    encoding = "ascii" if script.isascii() else _oem_encoding()
    try:
        with open(bat_path, "w", encoding=encoding, errors="strict", newline="\r\n") as f:
            f.write(script)
    except (UnicodeEncodeError, LookupError) as exc:
        logging.error(
            "Auto-updater: installer script cannot be written in %s (%s) — "
            "the install path has characters cmd.exe cannot read back. "
            "Aborting instead of running a script with broken paths.",
            encoding, exc,
        )
        return False
    logging.info("Auto-updater: Wrote batch installer script to %s (encoding=%s)",
                 bat_path, encoding)
    return True


def _needs_admin() -> bool:
    """Return True if the install directory is not writable by the current user."""
    install_dir = _outer_exe_dir()
    test_path   = os.path.join(install_dir, ".wz_write_test")
    try:
        with open(test_path, "w") as f:
            f.write("x")
        os.remove(test_path)
        return False
    except OSError:
        return True


def _run_batch_installer(extracted_dir: str, install_dir: str, exe_name: str, pid: int, api_port: int = 6300,
                         extra_pids: "list[int] | tuple" = ()) -> bool:
    """
    Write a batch script that:
      1. Waits for PID (and every other account's PID in extra_pids) to exit.
      2. Stops any leftover WinZapp Node (api_port) / Neonize bridge process.
      3. Copies all extracted files to install_dir.
      4. Restarts the client executable.
    Then launches it (elevated if the directory needs admin).

    Returns True if the script was actually launched. Callers must check
    this — previously it was ignored, so a declined UAC prompt (ShellExecuteW
    returns an error code <= 32, e.g. ERROR_CANCELLED when the user clicks
    "No") still reported the update as successful and closed the app, even
    though the batch script never ran and nothing was actually installed.
    """
    source_dir = extracted_dir
    winzapp_sub = os.path.join(extracted_dir, "WinZapp")
    if os.path.isdir(winzapp_sub):
        source_dir = winzapp_sub

    bat_fd, bat_path = tempfile.mkstemp(suffix=".bat", prefix="winzapp_upd_")
    os.close(bat_fd)

    # Every path the script carries is made console-safe: a non-ASCII install
    # path (a Windows account named "Paweł", issue #83) reached cmd.exe as
    # mojibake and every command in the script then addressed a directory that
    # does not exist. Only the DIRECTORIES are converted — GetShortPathNameW
    # answers for paths that exist, and the exe/marker/log are files the
    # script is about to create — so the ASCII file names are joined onto the
    # already-safe directory afterwards.
    safe_source  = _console_safe_path(source_dir)
    safe_install = _console_safe_path(install_dir)

    # The log goes into the current account's own logs/ folder (same place
    # log.log and shutdown_audit.log live), not loose next to the exe —
    # multi-account installs share one exe dir across every account's
    # process, and dropping an unaccounted-for file there is exactly the
    # "solto com os arquivos principais do programa" complaint this fixes.
    # update_failed.marker stays in the install dir on purpose: main.py
    # reads it at the very start of __init__, before an account is even
    # chosen, so it has to live somewhere account-agnostic.
    try:
        account_log_dir = log_path()
        os.makedirs(account_log_dir, exist_ok=True)
        safe_log_dir = _console_safe_path(account_log_dir)
    except Exception:
        # No active account yet (shouldn't happen — this runs from a live
        # MainWindow instance — but the update must not be blocked by it).
        safe_log_dir = safe_install

    # Which processes are ours to stop is decided now, while WinZapp is
    # still running and can compare executable paths: only WinZapp's own
    # node.exe listening on exactly api_port, and its Neonize bridge (on
    # its own port, on api_port when Settings > Advanced moved it there,
    # or the pid bridge.pid recorded). Anything else — the user's Chrome,
    # their Node, a PostgreSQL — is never touched. A lookup failure means
    # stop nothing, never fall back to killing by name.
    try:
        node_pids = own_node_pids(api_port, (resource_path("node", "node.exe"),
                                             os.path.join(install_dir, "node", "node.exe")))
    except Exception:
        logging.exception("Auto-updater: own Node lookup failed; stopping nothing")
        node_pids = []
    bridge_pids = []
    try:
        for bridge_port in dict.fromkeys((BRIDGE_PORT, api_port)):
            bridge_pids += [p for p in own_node_pids(bridge_port, (
                resource_path("neonize_bridge", BRIDGE_EXE),
                os.path.join(install_dir, "neonize_bridge", BRIDGE_EXE))) if p not in bridge_pids]
        recorded = recorded_bridge_pid()
        if recorded and recorded not in bridge_pids:
            bridge_pids.append(recorded)
    except Exception:
        logging.exception("Auto-updater: bridge lookup failed; stopping no bridge")
        bridge_pids = []

    script = _build_installer_script(
        safe_source,
        safe_install,
        os.path.join(safe_install, exe_name),
        os.path.join(safe_log_dir, "update_install.log"),
        os.path.join(safe_install, "update_failed.marker"),
        pid,
        api_port,
        extra_pids=extra_pids,
        node_pids=node_pids,
        bridge_pids=bridge_pids,
    )
    if not _write_installer_script(bat_path, script):
        return False

    if sys.platform == "win32":
        needs_admin = _needs_admin()
        if needs_admin:
            # ShellExecuteW returns an HINSTANCE-shaped value that is > 32 on
            # success and an SE_ERR_* code <= 32 on failure — notably
            # ERROR_CANCELLED (1223) when the user clicks "No" on the UAC
            # consent prompt. That return value used to be discarded, so a
            # declined prompt still left the caller believing the update had
            # been launched (self._install_ok = True), when in fact nothing
            # ran and the app was about to close having done nothing.
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", "cmd.exe", f'/c "{bat_path}"', None, 0
            )
            if result <= 32:
                logging.warning(
                    "Auto-updater: ShellExecuteW('runas', ...) failed or was "
                    "declined by the user (result=%s); batch installer was "
                    "not launched.", result,
                )
                return False
        else:
            # DETACHED_PROCESS is deliberately NOT used here: it gives the child no
            # console at all, and a console-less cmd.exe decodes the batch
            # script's text with the ANSI code page instead of the OEM one
            # _oem_encoding()/_write_installer_script() use — reintroducing
            # issue #83 (non-ASCII path mojibake) for any user whose ANSI and
            # OEM code pages differ, which is most non-English Windows
            # installs. CREATE_NO_WINDOW alone still gives the child a
            # hidden console using the system's default OEM code page, which
            # is exactly what matches _oem_encoding()'s GetOEMCP() call —
            # confirmed empirically (see tests/test_updater_unicode_paths.py).
            #
            # This used to read `| getattr(subprocess, "DETACH_PROCESS", 0)`,
            # which only ever contributed 0 because the real constant is
            # DETACHED_PROCESS — the correct behaviour depended on the typo
            # surviving, which is the kind of thing a linter or a helpful
            # reviewer "fixes" straight back into issue #83.
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                ["cmd.exe", "/c", bat_path],
                creationflags=flags,
            )
        return True
    else:
        logging.warning("Auto-updater: Platform %s is not supported for batch installer execution.", sys.platform)
        return False


# ── WhatsNewDialog ────────────────────────────────────────────────────────────

class WhatsNewDialog(wx.Dialog):
    """Shows the changelog entries between the current and new version."""

    def __init__(self, parent, changelog: str):
        # parent is the UpdateDialog, which stores the real MainWindow as
        # _main_window (not main_window) and never kept its own .i18n
        # attribute — looking those up directly raised an AttributeError
        # every time "Quais as novidades?" was clicked.
        mw = getattr(parent, "main_window", None) or getattr(parent, "_main_window", None) or parent
        i18n = mw.i18n
        super().__init__(
            parent,
            title=i18n.t("whats_new_title"),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self._build(parent, changelog, i18n)
        self.SetMinSize((400, 300))
        self.SetSize((520, 400))
        self.Centre()

    def _build(self, parent, changelog, i18n):
        sizer = wx.BoxSizer(wx.VERTICAL)

        text_ctrl = wx.TextCtrl(
            self,
            value=_wrap_changelog_text(changelog),
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP,
        )
        sizer.Add(text_ctrl, 1, wx.EXPAND | wx.ALL, 8)

        close_btn = wx.Button(self, wx.ID_CLOSE, label=i18n.t("whats_new_close"))
        sizer.Add(close_btn, 0, wx.ALIGN_CENTER | wx.BOTTOM, 8)
        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_CLOSE))

        self.SetSizer(sizer)


# ── UpdateProgressDialog ──────────────────────────────────────────────────────

class UpdateProgressDialog(wx.Dialog):
    """
    Shows download + install progress.
    Runs the download in a background thread, updates gauge via CallAfter.
    """

    def __init__(self, parent, new_version: str, main_window, zip_url: str, sha256sums_url: str = ""):
        i18n = main_window.i18n
        super().__init__(
            parent,
            title=i18n.t("update_progress_title"),
            style=wx.DEFAULT_DIALOG_STYLE,
        )
        self._main_window    = main_window
        self._new_version    = new_version
        self._zip_url        = zip_url
        self._sha256sums_url = sha256sums_url
        self._cancelled      = False
        self._install_ok     = False
        self._error_msg      = ""
        self._build(i18n)
        self.SetMinSize((400, -1))
        self.Fit()
        self.Centre()

    def _build(self, i18n):
        sizer = wx.BoxSizer(wx.VERTICAL)

        self._status_label = wx.StaticText(self, label=i18n.t("update_downloading"))
        sizer.Add(self._status_label, 0, wx.ALL, 12)

        self._gauge = wx.Gauge(self, range=100, style=wx.GA_HORIZONTAL | wx.GA_SMOOTH)
        sizer.Add(self._gauge, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

        self._cancel_btn = wx.Button(self, wx.ID_CANCEL, label=i18n.t("cancel"))
        self._cancel_btn.Bind(wx.EVT_BUTTON, self._on_cancel)
        sizer.Add(self._cancel_btn, 0, wx.ALIGN_CENTER | wx.BOTTOM, 12)

        self.SetSizer(sizer)

    def _on_cancel(self, event):
        self._cancelled = True
        self.EndModal(wx.ID_CANCEL)

    def run(self):
        """Start the download thread and show the dialog modally."""
        t = threading.Thread(target=self._worker, daemon=True)
        t.start()
        return self.ShowModal()

    def _worker(self):
        """Download, extract, and launch installer — all in a background thread."""
        update_token = None
        installer_handed_off = False
        try:
            # ── Download ──────────────────────────────────────────────────────
            zip_fd, zip_path = tempfile.mkstemp(suffix=".zip", prefix="winzapp_upd_")
            os.close(zip_fd)

            log_updater(logging.INFO, "Downloading ZIP from %s to %s", self._zip_url, zip_path)
            resp = requests.get(self._zip_url, stream=True, timeout=60)
            resp.raise_for_status()

            total = int(resp.headers.get("content-length", 0))
            downloaded = 0
            with open(zip_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if self._cancelled:
                        log_updater(logging.INFO, "Download cancelled by user.")
                        return
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = min(int(downloaded * 100 / total), 99)
                        wx.CallAfter(self._gauge.SetValue, pct)

            if self._cancelled:
                log_updater(logging.INFO, "Download cancelled by user.")
                return

            log_updater(logging.INFO, "Download completed successfully.")

            # ── Verify integrity ─────────────────────────────────────────────────
            # Before this ZIP is trusted with elevated write access to the
            # install directory (below), confirm it's byte-for-byte what CI
            # actually built — not a MITM'd download or a tampered/hijacked
            # release edit. See _verify_sha256sums()'s docstring for the
            # fail-open/fail-closed policy.
            filename = os.path.basename(self._zip_url.split("?")[0])
            log_updater(logging.INFO, "Downloaded %d bytes to %s (filename=%s)", downloaded, zip_path, filename)
            ok, detail = _verify_sha256sums(zip_path, filename, self._sha256sums_url)
            log_updater(logging.INFO, "Checksum verification result: ok=%s detail=%r", ok, detail)
            if not ok:
                log_updater(logging.ERROR, "Checksum verification failed for %s: %s", filename, detail)
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
                self._error_msg = self._main_window.i18n.t("update_checksum_mismatch").format(detail=detail)
                wx.CallAfter(self.EndModal, wx.ID_ABORT)
                return

            # ── Extract ───────────────────────────────────────────────────────
            extract_dir = tempfile.mkdtemp(prefix="winzapp_ext_")
            log_updater(logging.INFO, "Extracting update to %s", extract_dir)
            with zipfile.ZipFile(zip_path, "r") as zf:
                _n_members = len(zf.namelist())
                _safe_extract_zip(zf, extract_dir)
            os.remove(zip_path)
            log_updater(logging.INFO, "Extraction done: %d entries in ZIP.", _n_members)

            # If the ZIP placed all files inside a single top-level folder,
            # point extract_dir at that folder so xcopy copies the contents.
            _entries = [e for e in os.listdir(extract_dir) if not e.startswith(".")]
            log_updater(logging.INFO, "Extract top-level entries: %r", _entries)
            if len(_entries) == 1 and os.path.isdir(
                os.path.join(extract_dir, _entries[0])
            ):
                extract_dir = os.path.join(extract_dir, _entries[0])
                log_updater(logging.INFO, "ZIP had single top-level folder; extract_dir now = %s", extract_dir)

            if self._cancelled:
                log_updater(logging.INFO, "Extraction cancelled by user.")
                return

            # ── Install ───────────────────────────────────────────────────────
            wx.CallAfter(
                self._status_label.SetLabel,
                self._main_window.i18n.t("update_installing"),
            )
            wx.CallAfter(self._gauge.SetValue, 100)

            if not _is_frozen():
                log_updater(logging.INFO, "Dev mode detected. Skipping real installation.")
                time.sleep(1)
                self._install_ok = True
                wx.CallAfter(self.EndModal, wx.ID_OK)
                return

            install_dir = _outer_exe_dir()
            exe_name    = os.path.basename(sys.argv[0]) if sys.argv else "WinZapp.exe"
            pid         = os.getpid()

            # Every account is a separate WinZapp process sharing the same
            # program directory. A second live process keeps DLLs such as
            # lib\\bass.dll mapped, which makes xcopy fail with a sharing
            # violation. Ask peers to quit first, then atomically claim the
            # machine-wide install slot before handing off to the batch file.
            other_pids = self._quit_other_accounts()
            update_token = self._claim_install_slot()
            if update_token is None:
                self._error_msg = self._main_window.i18n.t("update_other_accounts_running")
                wx.CallAfter(self.EndModal, wx.ID_ABORT)
                return

            log_updater(
                logging.INFO,
                "Launching batch installer from %s (PID %d, also waiting on %s)",
                install_dir, pid, other_pids or "no other account",
            )
            launched = _run_batch_installer(
                extract_dir,
                install_dir,
                exe_name,
                pid,
                api_port=getattr(self._main_window, "wpp_port", 6300),
                extra_pids=other_pids,
            )
            if not launched:
                self._end_install_slot(update_token)
                log_updater(logging.ERROR, "Batch installer was NOT launched (launched=False) — update reported as FAILED.")
                self._error_msg = self._main_window.i18n.t("update_uac_declined")
                wx.CallAfter(self.EndModal, wx.ID_ABORT)
                return
            log_updater(
                logging.INFO,
                "Batch installer launched OK — install_dir=%s exe=%s pid=%d. "
                "install_ok set True; batch will write logs/update_install.log "
                "while the app closes and copies files.",
                install_dir, exe_name, pid,
            )
            self._install_ok = True
            installer_handed_off = True
            wx.CallAfter(self.EndModal, wx.ID_OK)
            log_updater(logging.INFO, "EndModal(wx.ID_OK) queued — dialog will now close and app will exit for the batch to finish.")

        except Exception as exc:
            log_updater(logging.ERROR, "Exception during update installation", exc_info=True)
            if update_token and not installer_handed_off:
                self._end_install_slot(update_token)
            self._error_msg = str(exc)
            wx.CallAfter(self.EndModal, wx.ID_ABORT)


    # ── Multi-account installation coordination ──────────────────────────────
    def _coord(self):
        """Return (global_dir, account_id), or None when coordination is unavailable."""
        gd = getattr(self._main_window, "global_dir", None)
        acc = getattr(self._main_window, "account_id", None)
        return (gd, acc) if gd and acc else None

    def _quit_other_accounts(self) -> list:
        """Ask every other live WinZapp account to quit and return their PIDs."""
        coord = self._coord()
        if coord is None:
            return []
        gd, acc_id = coord
        pids = []
        try:
            import ipc
            import node_coord
            import update_coord

            pids = [
                int(lease["pid"])
                for lease in update_coord.other_live_leases(gd)
                if not lease.get("_corrupt") and lease.get("pid")
            ]
            others = [
                lease.get("account_id")
                for lease in node_coord.live_node_leases(
                    gd, is_alive=update_coord.lease_alive
                )
                if not lease.get("_corrupt")
            ]
            others = [account for account in others if account and account != acc_id]
            if others:
                wx.CallAfter(
                    self._status_label.SetLabel,
                    self._main_window.i18n.t("update_closing_other_accounts"),
                )
            for other in others:
                try:
                    log_updater(
                        logging.INFO,
                        "Asking account %s to quit before installing update.",
                        other,
                    )
                    ipc.request_quit(gd, other)
                except Exception:
                    log_updater(
                        logging.ERROR,
                        "request_quit failed for account %s",
                        other,
                        exc_info=True,
                    )
        except Exception:
            log_updater(
                logging.ERROR,
                "Failed to enumerate other WinZapp accounts before update.",
                exc_info=True,
            )
        return pids

    def _claim_install_slot(self):
        """Claim the global install slot; fail closed if coordination is uncertain."""
        coord = self._coord()
        if coord is None:
            return {}
        try:
            import update_coord
            return update_coord.try_begin_update(coord[0])
        except Exception:
            log_updater(
                logging.ERROR,
                "try_begin_update failed — blocking installation to avoid locked/partial update.",
                exc_info=True,
            )
            return None

    def _end_install_slot(self, token) -> None:
        coord = self._coord()
        if coord is None or not token:
            return
        try:
            import update_coord
            update_coord.end_update(coord[0], token)
        except Exception:
            log_updater(logging.ERROR, "end_update failed", exc_info=True)


# ── UpdateDialog ──────────────────────────────────────────────────────────────

class UpdateDialog(wx.Dialog):
    """
    Prompts the user to install an available update.
    Buttons: Sim | Nao | Quais as novidades? (hidden when no changelog)
    """

    def __init__(self, parent, new_version: str, changelog: str, main_window=None):
        mw = main_window or getattr(parent, "_main_window", None) or getattr(parent, "main_window", None) or parent
        self._main_window = mw
        i18n = getattr(mw, "i18n", None)
        title = i18n.t("update_available_title") if i18n else "Atualização disponível"
        super().__init__(
            parent,
            title=title,
            style=wx.DEFAULT_DIALOG_STYLE,
        )
        self._new_version = new_version
        self._changelog   = changelog
        self._build(i18n)
        self.Fit()
        self.SetMinSize((360, -1))
        self.Centre()

    def _build(self, i18n):
        sizer = wx.BoxSizer(wx.VERTICAL)

        msg = i18n.t("update_available_msg").format(new_version=self._new_version)
        label = wx.StaticText(self, label=msg)
        label.Wrap(380)
        sizer.Add(label, 0, wx.ALL, 12)

        btn_sizer = wx.BoxSizer(wx.HORIZONTAL)

        self._yes_btn = wx.Button(self, wx.ID_YES, label=i18n.t("update_yes"))
        self._no_btn  = wx.Button(self, wx.ID_NO,  label=i18n.t("update_no"))
        btn_sizer.Add(self._yes_btn, 0, wx.RIGHT, 4)
        btn_sizer.Add(self._no_btn,  0, wx.RIGHT, 4)

        if self._changelog:
            self._news_btn = wx.Button(self, wx.ID_MORE, label=i18n.t("whats_new_btn"))
            btn_sizer.Add(self._news_btn, 0)
            self._news_btn.Bind(wx.EVT_BUTTON, self._on_whats_new)
        else:
            self._news_btn = None

        sizer.Add(btn_sizer, 0, wx.ALIGN_CENTER | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)
        self.SetSizer(sizer)

        self._yes_btn.Bind(wx.EVT_BUTTON, self._on_yes)
        self._no_btn.Bind(wx.EVT_BUTTON,  self._on_no)
        self._yes_btn.SetDefault()

    def _on_yes(self, event):
        self.EndModal(wx.ID_YES)

    def _on_no(self, event):
        self.EndModal(wx.ID_NO)

    def _on_whats_new(self, event):
        dlg = WhatsNewDialog(self, self._changelog)
        dlg.ShowModal()
        dlg.Destroy()


# ── UpdateChecker ─────────────────────────────────────────────────────────────

class UpdateChecker:
    """
    Runs version checks in a background thread.
    Shows UpdateDialog on the main thread when a newer version is found.
    Retries every 3 hours on decline or when already up-to-date.
    """

    _RETRY_INTERVAL = 3 * 60 * 60  # 3 hours in seconds

    def __init__(self, main_window):
        self._mw           = main_window
        self._retry_timer  = None
        self._force        = False

    def start(self):
        """Launch the first check in a background thread."""
        t = threading.Thread(target=self._check_once, daemon=True)
        t.start()

    def force_check(self):
        """Called from the Help > Check for Updates menu item."""
        self._force = True
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        t = threading.Thread(target=self._check_once, daemon=True)
        t.start()

    def force_reinstall(self):
        """
        Called from the Help > Force Reinstall from ZIP menu item.
        Unlike force_check(), this skips the version comparison entirely and
        always re-downloads and reinstalls whatever ZIP is attached to the
        latest GitHub release — used to recover a broken install without
        waiting for a newer version to exist.
        """
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        t = threading.Thread(target=self._fetch_latest_release_for_reinstall, daemon=True)
        t.start()

    # ── Internal ──────────────────────────────────────────────────────────────

    def _check_once(self):
        log_updater(logging.INFO, "Checking GitHub Releases for updates...")
        try:
            resp = requests.get(
                GITHUB_API_LATEST_RELEASE,
                headers={"User-Agent": f"WinZapp/{__version__}"},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception:
            log_updater(logging.ERROR, "Exception checking for updates", exc_info=True)
            self._schedule_retry()
            return

        tag_name       = data.get("tag_name", "")
        remote_version = tag_name.lstrip("vV")
        log_updater(logging.INFO, "Latest release tag=%s version=%s", tag_name, remote_version)

        if not remote_version:
            log_updater(logging.WARNING, "Could not parse version from tag_name=%r", tag_name)
            self._schedule_retry()
            return

        client_only = is_client_only_install()
        zip_url = find_zip_asset(data.get("assets", []), client_only=client_only)
        log_updater(
            logging.INFO,
            "Update package flavor=%s asset=%s",
            "client-only" if client_only else "full",
            CLIENT_ONLY_UPDATE_ASSET if client_only else FULL_UPDATE_ASSET,
        )

        if not zip_url:
            log_updater(logging.WARNING, "No ZIP asset found in release %s", tag_name)
            self._schedule_retry()
            return

        sha256sums_url = _find_sha256sums_asset(data.get("assets", []))

        local_version = __version__
        log_updater(logging.INFO, "Local version is %s", local_version)

        if not is_newer(remote_version, local_version):
            log_updater(logging.INFO, "WinZapp is already up-to-date.")
            if self._force:
                self._force = False
                wx.CallAfter(self._show_no_update)
            else:
                self._schedule_retry()
            return

        log_updater(logging.INFO, "Newer version %s is available!", remote_version)
        self._force = False

        # Prefer a local, per-version changelog file (see resolve_changelog())
        # over the GitHub release body — only used as a last resort.
        lang_code = self._mw.i18n.get_language() if hasattr(self._mw, "i18n") else "pt-BR"
        changelog = resolve_changelog(local_version, remote_version, lang_code, data.get("body", ""))

        wx.CallAfter(self._show_update_dialog, remote_version, changelog, zip_url, sha256sums_url)

    def _show_no_update(self):
        i18n = self._mw.i18n
        wx.MessageBox(
            i18n.t("update_not_available"),
            i18n.t("update_not_available_title"),
            wx.OK | wx.ICON_INFORMATION,
            self._mw,
        )

    def _fetch_latest_release_for_reinstall(self):
        log_updater(logging.INFO, "Fetching latest GitHub release for forced ZIP reinstall...")
        try:
            resp = requests.get(
                GITHUB_API_LATEST_RELEASE,
                headers={"User-Agent": f"WinZapp/{__version__}"},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            log_updater(logging.ERROR, "Exception fetching latest release for forced reinstall", exc_info=True)
            wx.CallAfter(self._show_reinstall_error, str(exc))
            return

        tag_name       = data.get("tag_name", "")
        remote_version = tag_name.lstrip("vV") or tag_name

        client_only = is_client_only_install()
        zip_url = find_zip_asset(data.get("assets", []), client_only=client_only)

        if not zip_url:
            log_updater(logging.WARNING, "No ZIP asset found in latest release %s", tag_name)
            wx.CallAfter(self._show_reinstall_error, self._mw.i18n.t("update_no_zip_asset"))
            return

        sha256sums_url = _find_sha256sums_asset(data.get("assets", []))

        wx.CallAfter(self._confirm_and_reinstall, remote_version, zip_url, sha256sums_url)

    def _confirm_and_reinstall(self, remote_version: str, zip_url: str, sha256sums_url: str = ""):
        i18n = self._mw.i18n
        if wx.MessageBox(
            i18n.t("force_reinstall_confirm_msg").format(version=remote_version),
            i18n.t("force_reinstall_confirm_title"),
            wx.YES_NO | wx.ICON_WARNING,
            self._mw,
        ) != wx.YES:
            return
        self._do_install(remote_version, zip_url, sha256sums_url)

    def _show_reinstall_error(self, error_msg: str):
        i18n = self._mw.i18n
        wx.MessageBox(
            i18n.t("update_error_msg").format(error=error_msg),
            i18n.t("update_error_title"),
            wx.OK | wx.ICON_ERROR,
            self._mw,
        )

    def _get_active_parent(self):
        mw = self._mw
        # Check if there is an active modal dialog (e.g. connection_dial, pairing_dial, settings)
        cd = getattr(getattr(mw, "connect", None), "connection_dial", None)
        if cd is not None and hasattr(cd, "IsShown") and cd.IsShown():
            pd = getattr(getattr(mw, "connect", None), "pairing_dial", None)
            if pd is not None and hasattr(pd, "IsShown") and pd.IsShown():
                return pd
            return cd
        # Fallback to focused top-level window or main window
        focused = wx.Window.FindFocus()
        if focused:
            tlw = wx.GetTopLevelParent(focused)
            if tlw and hasattr(tlw, "IsShown") and tlw.IsShown():
                return tlw
        return mw

    def _show_update_dialog(self, remote_version: str, changelog: str, zip_url: str, sha256sums_url: str = ""):
        previously_focused = wx.Window.FindFocus()
        parent_window = self._get_active_parent()

        dlg    = UpdateDialog(parent_window, remote_version, changelog, main_window=self._mw)
        result = dlg.ShowModal()
        dlg.Destroy()

        # Restore focus to whichever window or control was active before the dialog appeared
        def _restore_focus():
            if previously_focused:
                try:
                    if hasattr(previously_focused, "IsShownOnScreen") and previously_focused.IsShownOnScreen():
                        previously_focused.SetFocus()
                        return
                except Exception:
                    pass

            mw = self._mw
            if hasattr(mw, "IsShown") and mw.IsShown():
                mw.Raise()
                mw.SetFocus()
                # If connection_dial is active, focus its main element/panel
                cd = getattr(getattr(mw, "connect", None), "connection_dial", None)
                if cd is not None and hasattr(cd, "IsShown") and cd.IsShown():
                    cd.Raise()
                    cd.SetFocus()
                    return
                # If conversations panel exists and has list, focus it
                cp = getattr(mw, "conversations_panel", None)
                if cp is not None and hasattr(cp, "conversations_list"):
                    cp.conversations_list.SetFocus()
                elif hasattr(mw, "navigation_panel"):
                    mw.navigation_panel.nav_list.SetFocus()

        wx.CallAfter(_restore_focus)

        if result == wx.ID_YES:
            self._do_install(remote_version, zip_url, sha256sums_url)
        else:
            # User said No — retry in 3 hours
            self._schedule_retry()

    def _do_install(self, new_version: str, zip_url: str, sha256sums_url: str = ""):
        parent_window = self._get_active_parent()
        while True:
            prog = UpdateProgressDialog(parent_window, new_version, self._mw, zip_url, sha256sums_url)
            result = prog.run()
            prog.Destroy()

            if result == wx.ID_OK:
                # Install launched — quit the app so the batch script can run
                self._mw.real_exit()
                return

            if result == wx.ID_CANCEL:
                # User cancelled
                self._schedule_retry()
                return

            # wx.ID_ABORT: error occurred
            error_msg = prog._error_msg
            i18n = self._mw.i18n
            retry = wx.MessageBox(
                i18n.t("update_error_msg").format(error=error_msg),
                i18n.t("update_error_title"),
                wx.YES_NO | wx.ICON_ERROR,
                self._mw,
            )
            if retry != wx.YES:
                self._schedule_retry()
                return
            # else: loop and retry the download

    def _schedule_retry(self):
        self._retry_timer = threading.Timer(self._RETRY_INTERVAL, self._check_once)
        self._retry_timer.daemon = True
        self._retry_timer.start()

    def stop(self):
        """Cancel any pending retry timer."""
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None


# ── WppUpdateChecker ───────────────────────────────────────────────────────────

class WppUpdateChecker:
    """
    Periodically checks whether a newer wppconnect-server release exists than
    the one currently installed in client/api/ — independent of WinZapp's own
    release cycle. WPPConnect breaks upstream between WinZapp releases too,
    and until this existed the only fix was a user manually deleting
    client/api/ and node_modules so WinZapp would reinstall from scratch.

    Unlike UpdateChecker above, accepting the prompt here doesn't just
    download a new WinZapp build — it stops the *running* API session,
    reinstalls it in place (reusing ApiSetupDialog's ZIP-download flow, no
    git required, works in a compiled build), and restarts it. That's why the
    retry interval is much longer and the first check is delayed well past
    startup by the caller (see MainWindow._start_wpp_update_checker): this
    must never fire while pairing or the initial sync is still settling.

    Version comparison uses packaging.version.Version (plain semver), not
    parse_version()/is_newer() above — those are tailored to WinZapp's own
    hybrid date/semver tag scheme, which wppconnect-server's plain-semver
    tags (e.g. "2.5.3") don't follow.
    """

    _RETRY_INTERVAL = 12 * 60 * 60  # 12 hours

    def __init__(self, main_window):
        self._mw          = main_window
        self._retry_timer = None

    def start(self):
        """Launch the first check in a background thread."""
        t = threading.Thread(target=self._check_once, daemon=True)
        t.start()

    def force_check(self):
        """Called from a forced re-check (mirrors UpdateChecker.force_check)."""
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        t = threading.Thread(target=self._check_once, daemon=True)
        t.start()

    def force_reinstall(self):
        """
        Called from Help > Force Reinstall WPPConnect. Skips the version
        comparison entirely — always fetches whatever is currently the
        latest release and replaces the installed one with it, to recover a
        broken/corrupted API install without waiting for a real version
        bump to be detected.
        """
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
        t = threading.Thread(target=self._force_reinstall_worker, daemon=True)
        t.start()

    # ── Internal ──────────────────────────────────────────────────────────────

    @staticmethod
    def _fetch_latest_tag() -> str:
        from ui.dialogs.api_setup import fetch_latest_wpp_tag
        return fetch_latest_wpp_tag()

    def _check_once(self):
        logging.info("[WppUpdateChecker] Checking for wppconnect-server commit updates...")
        installed = self._mw._get_installed_wpp_version()
        if not installed:
            self._schedule_retry()
            return

        tag = self._fetch_latest_tag()
        if not tag:
            self._schedule_retry()
            return
        remote_version = tag.lstrip("vV")

        # If installed was read from package.json ("2.10.0") on a fresh install without .commit_sha,
        # seed .commit_sha with the remote SHA instead of prompting a false positive update dialog.
        if "." in installed and "." not in remote_version and len(remote_version) <= 12:
            try:
                from app_paths import resource_path
                sha_file = resource_path("api", ".commit_sha")
                with open(sha_file, "w", encoding="utf-8") as f:
                    f.write(remote_version)
                logging.info("[WppUpdateChecker] Seeded .commit_sha with initial remote SHA: %s", remote_version)
            except Exception:
                pass
            self._schedule_retry()
            return

        newer_available = (remote_version != installed)

        if not newer_available:
            logging.info("[WppUpdateChecker] wppconnect-server is up to date (commit %s).", installed)
            self._schedule_retry()
            return

        logging.info(
            "[WppUpdateChecker] Newer wppconnect-server commit available: %s -> %s",
            installed, remote_version,
        )
        wx.CallAfter(self._prompt_update, installed, remote_version, tag)

    def _prompt_update(self, installed: str, remote_version: str, tag: str):
        i18n = self._mw.i18n
        if wx.MessageBox(
            i18n.t("wpp_update_available_msg").format(current=installed, new=remote_version),
            i18n.t("wpp_update_available_title"),
            wx.YES_NO | wx.ICON_INFORMATION,
            self._mw,
        ) == wx.YES:
            self._mw._update_wpp_server(tag)
        else:
            self._schedule_retry()

    def _force_reinstall_worker(self):
        logging.info("[WppUpdateChecker] Force-reinstall requested — fetching latest commit SHA...")
        tag = self._fetch_latest_tag()
        if not tag:
            wx.CallAfter(
                wx.MessageBox,
                self._mw.i18n.t("wpp_update_fetch_failed_msg"),
                self._mw.i18n.t("update_error_title"),
                wx.OK | wx.ICON_ERROR,
                self._mw,
            )
            return
        remote_version = tag.lstrip("vV")
        wx.CallAfter(self._confirm_force_reinstall, remote_version, tag)

    def _confirm_force_reinstall(self, remote_version: str, tag: str):
        i18n = self._mw.i18n
        if wx.MessageBox(
            i18n.t("wpp_force_reinstall_confirm_msg").format(version=remote_version),
            i18n.t("wpp_force_reinstall_confirm_title"),
            wx.YES_NO | wx.ICON_WARNING,
            self._mw,
        ) != wx.YES:
            return
        self._mw._update_wpp_server(tag)

    def _schedule_retry(self):
        self._retry_timer = threading.Timer(self._RETRY_INTERVAL, self._check_once)
        self._retry_timer.daemon = True
        self._retry_timer.start()

    def stop(self):
        """Cancel any pending retry timer."""
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None
