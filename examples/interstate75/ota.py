"""Pull-based OTA updater for the flight display (device side).

flight_display lazily imports this only when a check-in reports `update_available`,
so an up-to-date device never pays its heap. It fetches the service manifest,
downloads each changed module, verifies its checksum and that it compiles, and
only then swaps them in (main.py last) - writing an `ota_pending` marker *before*
the swap so main.py's boot rollback catches even an interrupted swap.

Files are streamed to flash and checksummed in _CHUNK-sized pieces, never held
in RAM whole: after long uptime the heap is too fragmented for a ~50KB block,
and a whole-file download then failed every check-in until a reboot.

This module never imports flight_display (avoids a cycle, and keeps the updater
independent). The *rollback* on a crash-looping update lives in main.py, self-
contained, so it works even if a bad update broke this file.
"""

import binascii
import gc
import json
import os

import urequests

# Marker filenames - duplicated (as plain strings) in main.py and flight_display
# so neither has to import this module just to read them.
OTA_PENDING = "ota_pending.json"   # {"version": ..., "attempts": N} - update in flight
OTA_BAK_DIR = "ota_bak"            # pre-update copies of the changed files
OTA_FAILED = "ota_failed.txt"      # a version that was auto-rolled-back; don't re-pull it

_CHUNK = 512
_TIMEOUT_S = 20

# sha256 if the firmware has it (primary), else crc32 (fallback). Both are in
# the manifest, so we verify with whatever this build supports.
try:
    import hashlib
    hashlib.sha256
    _HAS_SHA256 = True
except (ImportError, AttributeError):
    try:
        import uhashlib as hashlib
        hashlib.sha256
        _HAS_SHA256 = True
    except (ImportError, AttributeError):
        _HAS_SHA256 = False

try:
    from binascii import hexlify
except ImportError:
    from ubinascii import hexlify


def _http_get(url, headers):
    try:
        return urequests.get(url, headers=headers, timeout=_TIMEOUT_S)
    except TypeError:
        return urequests.get(url, headers=headers)  # older urequests: no timeout kwarg


class _Digest:
    """Incremental checksum against one manifest entry: sha256 if the firmware
    has it, else crc32, else size alone as a last resort."""

    def __init__(self, entry):
        self.entry = entry
        self.size = 0
        self.crc = 0
        self.sha = hashlib.sha256() if (_HAS_SHA256 and entry.get("sha256")) else None

    def update(self, data):
        self.size += len(data)
        if self.sha is not None:
            self.sha.update(data)
        else:
            self.crc = binascii.crc32(data, self.crc)

    def ok(self):
        entry = self.entry
        if entry.get("size") is not None and self.size != entry["size"]:
            return False
        if self.sha is not None:
            return hexlify(self.sha.digest()).decode() == entry["sha256"]
        if entry.get("crc32"):
            return "%08x" % (self.crc & 0xffffffff) == entry["crc32"]
        return entry.get("size") is not None


def _local_matches(entry):
    """True if the on-disk file already equals the manifest entry."""
    digest = _Digest(entry)
    buf = bytearray(_CHUNK)
    view = memoryview(buf)
    try:
        with open(entry["name"], "rb") as f:
            while True:
                n = f.readinto(buf)
                if not n:
                    break
                digest.update(view[:n])
    except OSError:
        return False  # missing -> needs download
    return digest.ok()


def _copy(src_path, dst_path):
    buf = bytearray(_CHUNK)
    view = memoryview(buf)
    with open(src_path, "rb") as src:
        with open(dst_path, "wb") as dst:
            while True:
                n = src.readinto(buf)
                if not n:
                    break
                dst.write(view[:n])


def read_failed():
    try:
        with open(OTA_FAILED) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _clean_temp():
    """Drop any stale .ota download temp files from a prior interrupted attempt."""
    try:
        for name in os.listdir():
            if name.endswith(".ota"):
                _remove(name)
    except OSError:
        pass


def _compile_check(path, name):
    """None if `path` compiles, else the reason. compile() needs the whole source
    as one string; if the heap can't spare that, skip the check rather than block
    the update - the checksum already matched the published file (which the
    service compile-checks at publish), and main.py rolls back a build that
    fails to boot."""
    gc.collect()
    try:
        with open(path) as f:
            source = f.read()
        compile(source, name, "exec")
    except MemoryError:
        print(f"OTA: {name} compile check skipped (low memory); checksum OK")
    except Exception as e:
        return f"{name} does not compile: {e}"
    return None


def _download_verify(base_url, api_key, entry):
    """Stream one module to `<name>.ota`, checksumming as it arrives, then check
    it compiles. Returns None on success, else the reason it failed."""
    name = entry["name"]
    gc.collect()
    resp = _http_get(base_url + "/ota/file/" + name, {"X-API-Key": api_key})
    try:
        if resp.status_code != 200:
            return f"{name}: HTTP {resp.status_code}"
        digest = _Digest(entry)
        raw = resp.raw
        with open(name + ".ota", "wb") as f:
            while True:
                chunk = raw.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                f.write(chunk)
    finally:
        resp.close()
    if not digest.ok():
        return f"{name}: checksum mismatch ({digest.size} bytes received)"
    if name.endswith(".py"):
        return _compile_check(name + ".ota", name)
    return None


def _swap_order(changed):
    """Swap main.py last - it's the boot stub, so a mid-swap power loss leaves
    the old (working) boot stub until the very end."""
    return ([e for e in changed if e["name"] != "main.py"]
            + [e for e in changed if e["name"] == "main.py"])


def _write_pending(version):
    with open(OTA_PENDING, "w") as f:
        json.dump({"version": version, "attempts": 0}, f)


def apply_update(base_url, api_key, target_version, on_status=None):
    """Fetch the manifest and, if there's a newer verified build, install it.
    Returns 'updated' (caller should reboot), 'uptodate' or 'skipped-failed', or
    otherwise a short description of why the update failed (reported to the
    service on the next check-in). Never raises - a failed update must not
    disrupt the display."""
    def status(msg):
        print("OTA:", msg)
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass
    try:
        resp = _http_get(base_url + "/ota/manifest", {"X-API-Key": api_key})
        try:
            if resp.status_code != 200:
                return f"manifest HTTP {resp.status_code}"
            manifest = resp.json()
        finally:
            resp.close()

        version = manifest.get("version")
        files = manifest.get("files") or []
        if not version or not files:
            return "manifest empty"

        # Don't re-pull a build that already crash-looped this device; wait for a
        # newer one. A different target clears the stale failed marker.
        failed = read_failed()
        if failed == version:
            return "skipped-failed"
        if failed and failed != version:
            _remove(OTA_FAILED)

        changed = [e for e in files if not _local_matches(e)]
        if not changed:
            return "uptodate"

        status("Updating " + version)
        _clean_temp()
        try:
            os.mkdir(OTA_BAK_DIR)
        except OSError:
            pass

        # Download + verify + compile EVERYTHING before touching a live file.
        for entry in changed:
            error = _download_verify(base_url, api_key, entry)
            if error:
                _clean_temp()
                return error

        ordered = _swap_order(changed)
        # Back up current copies (a brand-new module has nothing to back up).
        for entry in ordered:
            name = entry["name"]
            try:
                _copy(name, OTA_BAK_DIR + "/" + name)
            except OSError:
                pass
        # Marker BEFORE the swap, so an interrupted swap is still rolled back.
        _write_pending(version)
        for entry in ordered:
            name = entry["name"]
            os.rename(name + ".ota", name)
        status("Updated - rebooting")
        return "updated"
    except Exception as e:
        print(f"OTA: update failed: {e!r}")
        _clean_temp()
        return f"error: {e!r}"
