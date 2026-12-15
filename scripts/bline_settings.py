#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
#
# bline_settings.py - saved-settings staleness detection and the backup-first reset-settings
# (item 4, subtask 4.4; docs/install.md, "Resetting saved settings"). Standalone: standard library
# only, nothing imported from the update lib. The API key is never read or touched here.
#
# $BLINE_HOME/settings.meta (written by install.sh / init-meta / reset-settings):
#   {"schema_version": 1, "installed_commit": "<sha>", "settings_commit": "<sha>",
#    "settings_updated_utc": "<ISO>", "preset_sha256": {"<preset>.env": "<64 hex>"}}
import hashlib, json, os, re, shutil, subprocess, sys, time

SCHEMA_VERSION = 1
REFUSE, FAILED = 2, 1        # the exit codes this module reports through SettingsError.code
# Engine switches documented in docs/server-env.md that start-server.sh does not always name:
# the frozen allowlist (exact names and prefixes).
ALLOWED_XEN = {"XEN_PLE_RESIDENT", "XEN_KV_FP4_QAT", "XEN_UNCOMPRESSED", "XEN_EFFORT_RAISE",
               "XEN_THINKING_BUDGET", "XEN_W8_ONE_CARD", "XEN_SLOTS_WIDE"}
ALLOWED_PREFIXES = ("XEN_PF_", "XEN_TRAINED_QSA_")
XEN_TOKEN_RE = re.compile(r"XEN_[A-Z0-9_]+")
XEN_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?(XEN_[A-Z0-9_]+)=")
COPIES_ENV_TEMPLATE = ("# bline copies.env: per-copy engine settings (XEN_* keys) that every B-Line copy\n"
                       "# reads at start. Empty (the default) = the cookbook settings of scripts/start-server.sh\n"
                       "# and of the model's preset. A key this version does not know is ignored.\n"
                       "# bline-settings-version: %s\n")


class SettingsError(Exception):
    """A refusal or failure with a plain-English message; code is the exit code to return."""

    def __init__(self, msg, code=FAILED):
        super().__init__(msg)
        self.code = code


def _git(repo, *args):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    return p.returncode, (p.stdout or "").strip()


def current_commit(repo):
    """The checkout's version: git HEAD sha, else the VERSION file, else ""."""
    rc, sha = _git(repo, "rev-parse", "HEAD")
    if rc == 0 and re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return sha
    try:
        with open(os.path.join(repo, "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return ""


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def collect_known_xen_keys(repo):
    """Every XEN_[A-Z0-9_]+ token start-server.sh and docs/server-env.md mention, plus the frozen
    allowlist. A key outside this set is one this version does not know."""
    known = set(ALLOWED_XEN)
    for rel in (("scripts", "start-server.sh"), ("docs", "server-env.md")):
        try:
            with open(os.path.join(repo, *rel)) as f:
                known.update(XEN_TOKEN_RE.findall(f.read()))
        except OSError:
            pass
    return known


def is_known_xen(key, known=None):
    if key in ALLOWED_XEN or any(key.startswith(p) for p in ALLOWED_PREFIXES):
        return True
    return known is None or key in known


def read_settings_meta(bline_home):
    try:
        with open(os.path.join(bline_home, "settings.meta")) as f:
            meta = json.load(f)
        return meta if isinstance(meta, dict) else None
    except (OSError, ValueError):
        return None


def preset_sha256s(repo):
    """{preset file name: sha256} of every models/presets/*.env ({} when there is no presets dir)."""
    out = {}
    d = os.path.join(repo, "models", "presets")
    if os.path.isdir(d):
        for n in sorted(os.listdir(d)):
            if n.endswith(".env") and os.path.isfile(os.path.join(d, n)):
                out[n] = sha256_file(os.path.join(d, n))
    return out


def write_settings_meta(bline_home, repo, meta=None):
    """Write (or refresh) settings.meta from the current checkout: the commit this install runs and
    the sha256 of every preset. Returns the written meta."""
    os.makedirs(bline_home, exist_ok=True)
    commit = current_commit(repo)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = {"schema_version": SCHEMA_VERSION,
           "installed_commit": (meta or {}).get("installed_commit") or commit,
           "settings_commit": commit,
           "settings_updated_utc": now,
           "preset_sha256": preset_sha256s(repo)}
    path = os.path.join(bline_home, "settings.meta")
    with open(path, "w") as f:
        json.dump(out, f, indent=1, sort_keys=True)
        f.write("\n")
    return out


def _xen_keys_in(path):
    keys = []
    try:
        with open(path) as f:
            for line in f:
                m = XEN_ASSIGN_RE.match(line)
                if m:
                    keys.append(m.group(1))
    except OSError:
        pass
    return keys


def _settings_files(bline_home, repo):
    """(copies.env path, [models/<id>*.env paths]): the files the staleness rules look at."""
    files = [os.path.join(bline_home, "copies.env")]
    models_dir = os.path.join(repo, "models")
    if os.path.isdir(models_dir):
        files += [os.path.join(models_dir, n) for n in sorted(os.listdir(models_dir)) if n.endswith(".env")]
    return files[0], files[1:]


def check_stale_settings(bline_home, repo):
    """The fixed staleness rules (docs/install.md): returns {"stale", "warnings", "infos"}.
    1. warn  a XEN_* key in copies.env or models/*.env this version does not know (key and file named)
    2. warn  a user override models/<id>*.env whose preset changed since the settings were saved,
             or whose preset hash was never recorded (a custom file with no preset is never warned)
    3. info  settings_commit differs from the current commit and nothing conflicts - never a warn
    4.       no settings.meta: rule-3 info only; a first run after an upgrade must not alarm users
    Never raises for a missing file."""
    warnings, infos = [], []
    meta = read_settings_meta(bline_home)
    if meta is None:
        infos.append("no settings.meta: nothing was recorded when these settings were saved "
                     "(a first run after an upgrade, or an older version); no conflicts detected. "
                     "Run: python3 -I scripts/bline-update.py init-meta")
        return {"stale": False, "warnings": warnings, "infos": infos}
    known = collect_known_xen_keys(repo)
    copies_env, model_files = _settings_files(bline_home, repo)
    for path in [copies_env] + model_files:
        if not os.path.isfile(path):
            continue
        for key in _xen_keys_in(path):
            if not is_known_xen(key, known):
                warnings.append("%s: %s is not a setting this version knows about; it is ignored. "
                                "Remove the line or run: scripts/bline-ctl.sh reset-settings" % (path, key))
    recorded = meta.get("preset_sha256") or {}
    for path in model_files:
        name = os.path.basename(path)
        preset = os.path.join(repo, "models", "presets", name)
        if not os.path.isfile(preset):
            continue                                    # a custom file with no preset: never touched
        have = sha256_file(preset)
        want = recorded.get(name)
        if want is None:
            warnings.append("%s: the preset it came from (models/presets/%s) has no recorded hash in "
                            "settings.meta; review the file or run: scripts/bline-ctl.sh reset-settings"
                            % (path, name))
        elif want != have:
            warnings.append("%s: the preset it came from (models/presets/%s) changed since the settings "
                            "were saved; review the file or run: scripts/bline-ctl.sh reset-settings"
                            % (path, name))
    cur, saved = current_commit(repo), meta.get("settings_commit", "")
    if cur and saved and cur != saved and not warnings:
        infos.append("settings were saved under %s; this is %s and nothing conflicts (no action needed)"
                     % (saved[:12], cur[:12]))
    return {"stale": bool(warnings), "warnings": warnings, "infos": infos}


def _unique_backup_dir(bline_home, prefix, stamp):
    """backups/<prefix><stamp>, with -1, -2, ... appended when one exists already (two resets in the
    same second must never share, let alone overwrite, a backup)."""
    base = os.path.join(bline_home, "backups")
    os.makedirs(base, exist_ok=True)
    cand = os.path.join(base, prefix + stamp)
    n = 0
    while os.path.exists(cand):
        n += 1
        cand = os.path.join(base, "%s%s-%d" % (prefix, stamp, n))
    return cand


def _backup_snapshot(bline_home, files, log_lines):
    """Copy the given files into a fresh backups/settings-<UTC-stamp>/ with a sha256 manifest and an
    operations log; the directory is complete BEFORE anything is mutated. Returns (dir, entries)."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bdir = _unique_backup_dir(bline_home, "settings-", stamp)
    os.makedirs(bdir, exist_ok=True)
    entries, log = [], []
    for path in files:
        if not os.path.isfile(path):
            continue
        name = path.replace(os.sep, "__")
        shutil.copy2(path, os.path.join(bdir, name))
        entries.append({"path": path, "backup": name, "sha256": sha256_file(path)})
        log.append("backup %s sha256=%s" % (path, entries[-1]["sha256"]))
    with open(os.path.join(bdir, "manifest.json"), "w") as f:
        json.dump({"schema_version": SCHEMA_VERSION, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "files": entries}, f, indent=1, sort_keys=True)
    log_lines.extend(log)
    with open(os.path.join(bdir, "reset.log"), "w") as f:
        f.write("\n".join(log_lines) + "\n")
    return bdir, entries


def reset_settings(bline_home, repo, target="all", dry_run=False, assume_yes=False):
    """Backup first, then reset: copies.env (a commented template, mode 0600, carrying the current
    commit) and the preset-backed models/<id>*.env files. Custom files without a preset, weights,
    the API key and the layout are never touched. settings.meta is updated to the current state.
    Without --yes a confirmation is asked; with stdin that is not a terminal this is a refusal
    (SettingsError code 2). Returns a report dict."""
    if target not in ("all", "copies", "models"):
        raise SettingsError("reset-settings: --target must be all, copies or models (got %s)" % target, REFUSE)
    copies_env = os.path.join(bline_home, "copies.env")
    models_dir = os.path.join(repo, "models")
    to_reset, kept = [], []
    if target in ("all", "copies") and os.path.isfile(copies_env):
        to_reset.append(copies_env)
    if target in ("all", "models") and os.path.isdir(models_dir):
        for n in sorted(os.listdir(models_dir)):
            if not n.endswith(".env"):
                continue
            path = os.path.join(models_dir, n)
            if os.path.isfile(os.path.join(models_dir, "presets", n)):
                to_reset.append(path)
            else:
                kept.append(path)                    # a custom file with no preset: never touched
    report = {"dry_run": dry_run, "target": target, "reset": [], "kept": kept, "backup": None, "cancelled": False}
    if dry_run:
        report["reset"] = to_reset
        return report
    if not to_reset:
        report["reset"] = []
        return report
    if not assume_yes:
        for p in to_reset:
            print("plan  reset %s" % p)
        for p in kept:
            print("info  kept (a custom file with no preset): %s" % p)
        if not sys.stdin.isatty():
            raise SettingsError("reset-settings needs a confirmation; re-run with --yes", REFUSE)
        if input("reset the saved settings listed above? [y/N] ").strip().lower() not in ("y", "yes"):
            report["cancelled"] = True
            return report
    log_lines = []
    bdir, _entries = _backup_snapshot(bline_home, to_reset, log_lines)   # complete BEFORE any mutation
    report["backup"] = bdir
    commit = current_commit(repo)
    for path in to_reset:
        if path == copies_env:
            with open(copies_env, "w") as f:
                f.write(COPIES_ENV_TEMPLATE % commit)
            os.chmod(copies_env, 0o600)
        else:
            os.remove(path)                          # the serve scripts recreate preset-backed files
        log_lines.append("reset %s" % path)
        report["reset"].append(path)
    write_settings_meta(bline_home, repo)
    log_lines.append("updated %s" % os.path.join(bline_home, "settings.meta"))
    with open(os.path.join(bdir, "reset.log"), "w") as f:
        f.write("\n".join(log_lines) + "\n")
    return report


def restore_settings_backup(bline_home, repo, backup_dir):
    """Restore a settings backup: the backup files are verified against their recorded sha256, the
    CURRENT state is snapshotted first (so a wrong restore is undoable), the files are copied back
    and their sha256 verified again after the copy."""
    try:
        with open(os.path.join(backup_dir, "manifest.json")) as f:
            manifest = json.load(f)
        entries = manifest.get("files", [])
    except (OSError, ValueError):
        raise SettingsError("restore: %s has no readable manifest.json (is it a settings backup?)" % backup_dir, REFUSE)
    if not entries:
        raise SettingsError("restore: %s records no files" % backup_dir, REFUSE)
    for e in entries:
        src = os.path.join(backup_dir, e["backup"])
        if not os.path.isfile(src) or sha256_file(src) != e["sha256"]:
            raise SettingsError("restore: the backup file %s does not match its recorded sha256; "
                                "refusing to restore a damaged backup" % e["backup"], FAILED)
    current = [e["path"] for e in entries if os.path.isfile(e["path"])]
    snap, _ = _backup_snapshot(bline_home, current, ["restore: snapshot of the current state"])
    for e in entries:
        dst = e["path"]
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(backup_dir, e["backup"]), dst)
        if sha256_file(dst) != e["sha256"]:
            raise SettingsError("restore: %s does not match its recorded sha256 after the copy" % dst, FAILED)
    return {"restored": [e["path"] for e in entries], "snapshot": snap}