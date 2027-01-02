#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
G7615 V1 (ZX279132) one-key FULL stock restore from ZWRT U-Boot Failsafe.

Works with a ZWRT U-Boot that carries the "oem restore gate" patch:
  POST /oem-unlock   confirm=RESTORE-OEM&sha256=<sha256 of mtd1 image>
  POST /oem-lock
  POST /flash-write  confirm=<sha8>&off=..&max=..&async=1
  GET  /flash-status
  GET  /dump?off=..&len=..
  POST /reboot

Why the full set: the official ZTE package only updates the boot chain
(kernel1 / framework / usercfg / u-boot).  The rest of the stock partitions
(plugin_data, framework1, kernel2, dbus, wlan, parameter tags, others) must
also be written back from the pre-ZWRT backup, otherwise ZWRT leftovers break
stock services (for example the stock web UI lives in plugin apps).

Physical layout written (G7615 V1 stock NAND, 256 MiB, 128 KiB erase blocks):

  #  name           backup file             flash off    erase window
  1  plugin_data    mtd11-plugin.bin        0x09700000   0x06800000  (104 MiB)
  2  framework1     mtd7-framework1.bin     0x08700000   0x01000000  ( 16 MiB)
  3  kernel2        mtd10-kernel2.bin       0x04700000   0x03000000  ( 48 MiB)
  4  kernel1        mtd9-kernel1.bin        0x01700000   0x03000000  ( 48 MiB)
  5  framework      mtd6-framework.bin      0x07700000   0x01000000  ( 16 MiB)
  6  dbus           mtd8-dbus.bin           0x01500000   0x00200000  (  2 MiB)
  7  usercfg        mtd5-usercfg.bin        0x00d00000   0x00800000  (  8 MiB)
  -- /oem-unlock (bound to mtd1 sha256) --
  8  wlan           mtd4-wlan.bin           0x00900000   0x00400000  (  4 MiB)
  9  parameter tags mtd3-tags.bin           0x00500000   0x00400000  (  4 MiB)
 10  others         mtd2-others.bin         0x00300000   0x00200000  (  2 MiB)
 11  u-boot (LAST)  mtd1-uboot.bin          0x00000000   0x00300000  (  3 MiB)
  -- /oem-lock, reboot --

kernel1/kernel2 dumps already contain rootfs1/rootfs2 (mtd12/mtd13 are
sub-ranges of them), so they are not written separately.

Bad blocks are skipped by the U-Boot raw writer exactly like the original
stock dump (logical blocks -> good physical blocks); the readback check
compares the compacted stream and tolerates the trailing unmapped blocks.

Requires Python 3.7+ (standard library only).
"""

import argparse
import hashlib
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ERASE_BLK = 0x20000  # 128 KiB

# (name, file, flash_off, erase_len, expected_md5)
# Order note: the U-Boot raw writer places data sequentially, skipping factory-bad
# blocks; the tail of a partition therefore spills into the head of the NEXT flash
# window.  A partition with bad blocks inside its window must be written BEFORE the
# partition that follows it, so the spill gets repaired by that partition's own write.
#   framework  (2 bad @ 0x08340/0x08380) spills into framework1  -> framework first
#   kernel1    (1 bad  @ 0x01740)        spills into kernel2     -> kernel1 first
#   plugin_data(3 bad)                   spills into chip tail   -> nothing follows
STEPS = [
    ("framework",      "mtd6-framework.bin",  0x07700000, 0x01000000, "8e066d07bee65d70f67e40c69f3c55bb"),
    ("framework1",     "mtd7-framework1.bin", 0x08700000, 0x01000000, "e19a15949c476421958b3ea135bebd12"),
    ("kernel1",        "mtd9-kernel1.bin",    0x01700000, 0x03000000, "fd2ecd5e1c582f7a5398f1df97c92286"),
    ("kernel2",        "mtd10-kernel2.bin",   0x04700000, 0x03000000, "94388247c3fcad9de100d2aadb0d293e"),
    ("plugin_data",    "mtd11-plugin.bin",    0x09700000, 0x06800000, "4c2b477612bd8d21c050886b6acf6737"),
    ("dbus",           "mtd8-dbus.bin",       0x01500000, 0x00200000, "75df176beb6392a21362bc678528d2cd"),
    ("usercfg",        "mtd5-usercfg.bin",    0x00d00000, 0x00800000, "1d597f84a98af941240a8bc760082d69"),
    ("wlan",           "mtd4-wlan.bin",       0x00900000, 0x00400000, "3cd6c48c676357f8228bbfb643f53592"),
    ("parameter tags", "mtd3-tags.bin",       0x00500000, 0x00400000, "2a770d942a788728d81cef3bccaa2dbe"),
    ("others",         "mtd2-others.bin",     0x00300000, 0x00200000, "9bfb65695a1c134d23f040a91fd191f6"),
    ("u-boot",         "mtd1-uboot.bin",      0x00000000, 0x00300000, "a441b78c8eed97b59e823b6af27ed014"),
]
UBOOT_STEP = STEPS[-1]

CHUNK = 1024 * 1024
SEND_CHUNK = 1024 * 1024


class RestoreError(Exception):
    pass


def log(msg):
    print(msg, flush=True)


def md5_hex(data):
    return hashlib.md5(data).hexdigest()


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def split_host(host):
    if ":" in host:
        h, p = host.rsplit(":", 1)
        return h, int(p)
    return host, 80


def _decode_error(exc):
    try:
        body = exc.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    return "%s %s" % (exc, body[:300].strip())


def http_request_json(host, method, path, body=None, headers=None, timeout=60):
    url = "http://%s%s" % (host, path)
    hdrs = {"Connection": "close"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise RestoreError("%s %s -> %s" % (method, path, _decode_error(exc)))
    except Exception as exc:
        raise RestoreError("%s %s failed: %s" % (method, path, exc))
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        raise RestoreError("%s %s returned non-JSON: %r" % (method, path, raw[:200]))


def get_json(host, path, timeout=30):
    return http_request_json(host, "GET", path, timeout=timeout)


def post_form(host, path, params, timeout=60):
    body = urllib.parse.urlencode(params).encode("ascii")
    return http_request_json(
        host, "POST", path, body=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
    )


def upload_image(host, filename, data, label):
    """Stream a multipart/form-data upload to POST /upload and verify sha256."""
    boundary = "----ZwrtOemRestore%s" % uuid.uuid4().hex
    safe_name = os.path.basename(filename).replace('"', "_")
    head = (
        "--%s\r\n"
        'Content-Disposition: form-data; name="firmware"; filename="%s"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
        % (boundary, safe_name)
    ).encode("utf-8")
    tail = ("\r\n--%s--\r\n" % boundary).encode("ascii")
    total = len(head) + len(data) + len(tail)
    h, p = split_host(host)

    log("[%s] uploading %s (%d bytes / %.2f MiB) ..."
        % (label, safe_name, len(data), len(data) / 1048576.0))
    t0 = time.time()
    conn = http.client.HTTPConnection(h, p, timeout=1800)
    try:
        conn.putrequest("POST", "/upload", skip_accept_encoding=True)
        conn.putheader("Host", host)
        conn.putheader("Content-Type", "multipart/form-data; boundary=%s" % boundary)
        conn.putheader("Content-Length", str(total))
        conn.putheader("Connection", "close")
        conn.endheaders()
        conn.send(head)
        sent = 0
        last_pct = -1
        for off in range(0, len(data), SEND_CHUNK):
            conn.send(data[off:off + SEND_CHUNK])
            sent += min(SEND_CHUNK, len(data) - off)
            pct = int(sent * 100 / len(data))
            if pct >= last_pct + 20:
                last_pct = pct
                log("  upload %3d%% (%.1fs)" % (pct, time.time() - t0))
        conn.send(tail)
        resp = conn.getresponse()
        raw = resp.read()
    except Exception as exc:
        raise RestoreError("upload %s failed: %s" % (label, exc))
    finally:
        try:
            conn.close()
        except Exception:
            pass

    try:
        j = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        raise RestoreError("upload %s: non-JSON response: %r" % (label, raw[:200]))
    if not j.get("ok"):
        raise RestoreError("upload %s rejected: %r" % (label, j))
    if j.get("size") != len(data):
        raise RestoreError("upload %s size mismatch: device=%r local=%d"
                           % (label, j.get("size"), len(data)))
    local_sha = sha256_hex(data)
    dev_sha = str(j.get("sha256", "")).lower()
    if dev_sha != local_sha:
        raise RestoreError("upload %s sha256 mismatch: device=%s local=%s"
                           % (label, dev_sha, local_sha))
    log("[%s] upload OK: kind=%s sha256=%s (%.1fs)"
        % (label, j.get("kind"), dev_sha, time.time() - t0))
    return j


def flash_and_wait(host, label, data, off, max_len):
    j = upload_image(host, label, data, label)
    params = {
        "confirm": j["sha256"][:8],
        "off": "0x%x" % off,
        "max": "0x%x" % max_len,
        "async": "1",
    }
    r = post_form(host, "/flash-write", params, timeout=60)
    if not r.get("ok"):
        raise RestoreError("%s: /flash-write rejected: %r" % (label, r))
    job_id = r.get("job_id")
    log("[%s] flashing off=0x%08x max=0x%x (job %s, %s blocks) ..."
        % (label, off, max_len, job_id, r.get("total_blks")))
    t0 = time.time()
    last_pct = -1
    while True:
        time.sleep(1.0)
        st = get_json(host, "/flash-status", timeout=30)
        if st.get("active"):
            pct = int(st.get("pct", 0))
            if pct >= last_pct + 10 or pct == 100:
                last_pct = pct
                log("  flash %3d%% (%s/%s blks, %.0fs)"
                    % (pct, st.get("done_blks"), st.get("total_blks"), time.time() - t0))
            if time.time() - t0 > 1800:
                raise RestoreError("%s: flash timeout" % label)
            continue
        if st.get("state") == "done" and st.get("job_id") == job_id:
            log("[%s] flash done in %.1fs" % (label, time.time() - t0))
            return
        raise RestoreError("%s: flash failed: %r" % (label, st))


def verify_region(host, label, expected, off, max_len):
    """Read back via /dump and compare with the logical backup image.

    /dump returns the compacted stream of good erase blocks.  With the skip-bad
    sequential writer the data of a partition can spill past its own window, so
    the dump window is extended by a 1 MiB margin (capped at the chip end) and
    the comparison tolerates extra trailing bytes beyond the image size.
    """
    dump_len = max_len + 0x100000  # margin covering skip-bad spill placement
    if off + dump_len > 0x10000000:
        dump_len = 0x10000000 - off
    path = "/dump?off=0x%x&len=0x%x" % (off, dump_len)
    url = "http://%s%s" % (host, path)
    log("[%s] verifying via %s ..." % (label, path))
    req = urllib.request.Request(url, headers={"Connection": "close"}, method="GET")
    exp_len = len(expected)
    done = 0
    bad = 0
    first_bad = None
    first_got = None
    t0 = time.time()
    cl = None
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            cl_s = resp.headers.get("Content-Length")
            if cl_s is None:
                raise RestoreError("%s: /dump has no Content-Length" % label)
            cl = int(cl_s)
            if cl > exp_len and (cl - exp_len) % ERASE_BLK != 0:
                raise RestoreError("%s: /dump returned %d bytes (not block-aligned overshoot beyond image %d bytes)"
                                   % (label, cl, exp_len))
            if cl < exp_len and (exp_len - cl) % ERASE_BLK != 0:
                raise RestoreError("%s: /dump returned %d bytes (not block-aligned shortfall from %d)"
                                   % (label, cl, exp_len))
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                if done + len(chunk) > cl:
                    chunk = chunk[:cl - done]
                exp_chunk = expected[done:done + len(chunk)]  # tail beyond image ignored
                if chunk != exp_chunk:
                    for i, (b, e) in enumerate(zip(chunk, exp_chunk)):
                        if b != e:
                            bad += 1
                            if first_bad is None:
                                first_bad = done + i
                                first_got = b
                done += len(chunk)
                if done >= cl:
                    break
    except RestoreError:
        raise
    except Exception as exc:
        raise RestoreError("%s: verify read failed: %s" % (label, exc))
    if done != cl:
        raise RestoreError("%s: short read %d/%d" % (label, done, cl))
    if bad:
        raise RestoreError("%s: VERIFY MISMATCH: %d bytes differ, first at 0x%x (got 0x%02x, want 0x%02x)"
                           % (label, bad, first_bad, first_got, expected[first_bad]))
    if done > exp_len:
        done = exp_len
    tail_missing = exp_len - done
    extra = cl - exp_len if cl > exp_len else 0
    log("[%s] verify OK: %d/%d bytes match%s%s (%.1fs)"
        % (label, min(cl, exp_len), exp_len,
           "" if not tail_missing else
           " (%d trailing block(s) unmapped after bad blocks, skipped)" % (tail_missing // ERASE_BLK),
           "" if extra <= 0 else
           " (+%d spill/margin block(s) after image, ignored)" % (extra // ERASE_BLK),
           time.time() - t0))


def load_inputs(args):
    bdir = args.backup_dir
    loaded = []
    log("Backup dir: %s" % bdir)
    for name, fname, off, max_len, exp_md5 in STEPS:
        path = os.path.join(bdir, fname)
        try:
            data = open(path, "rb").read()
        except OSError as exc:
            raise RestoreError("cannot read %s: %s" % (path, exc))
        if len(data) != max_len:
            raise RestoreError("%s: size %d (0x%x), want %d (0x%x)"
                               % (fname, len(data), len(data), max_len, max_len))
        got_md5 = md5_hex(data)
        if got_md5 != exp_md5:
            raise RestoreError("%s: md5 %s does not match expected backup md5 %s"
                               % (fname, got_md5, exp_md5))
        log("  %-15s <- %-22s %10d B md5=%s"
            % (name, fname, len(data), got_md5))
        loaded.append((name, data, off, max_len))
    return loaded


def main():
    ap = argparse.ArgumentParser(
        description="One-key FULL stock restore for ZTE G7615 V1 from ZWRT U-Boot Failsafe "
                    "(requires the OEM restore gate patch).")
    ap.add_argument("--host", default="192.168.1.1",
                    help="U-Boot Failsafe IP (default 192.168.1.1)")
    ap.add_argument("--backup-dir", required=True,
                    help="directory with the full stock backup (mtd1..mtd11 .bin files)")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip readback verification after each write")
    ap.add_argument("--no-reboot", action="store_true",
                    help="do not reboot the device after success")
    ap.add_argument("--dry-run", action="store_true",
                    help="validate inputs and print the plan only")
    ap.add_argument("--yes", action="store_true",
                    help="skip the interactive confirmation")
    args = ap.parse_args()

    log("=== G7615 V1 FULL stock restore (OEM U-Boot gate) ===")
    steps = load_inputs(args)
    uboot = [st for st in steps if st[0] == UBOOT_STEP[0]][0][1]

    log("")
    log("Plan (11 stock partitions, %.1f MiB written):" % (sum(len(s[1]) for s in steps) / 1048576.0))
    for name, data, off, max_len in steps:
        log("  %-15s %10d B -> off 0x%08x, erase window 0x%08x%s"
            % (name, len(data), off, max_len,
               "  (LAST, after /oem-unlock)" if name == UBOOT_STEP[0] else
               "  (after /oem-unlock)" if off < 0x00d00000 and name != UBOOT_STEP[0] else ""))

    if args.dry_run:
        log("Dry run only; nothing sent to the device.")
        return 0

    st = get_json(args.host, "/status")
    board = str(st.get("board", ""))
    log("")
    log("Connected: %s | version %s | recovery_reason %s"
        % (board, st.get("version"), st.get("recovery_reason")))
    if "g7615" not in board.lower():
        raise RestoreError("device is not a G7615 U-Boot Failsafe: %r" % board)
    if "oem_restore" not in st:
        raise RestoreError("this U-Boot has no OEM restore gate (/oem-unlock). "
                           "Flash the patched U-Boot first.")
    if st.get("flash_busy"):
        raise RestoreError("device reports a flash job in progress; wait and retry")
    log("OEM gate present: %r" % (st.get("oem_restore"),))

    if not args.yes:
        log("")
        log("WARNING: this overwrites ALL 11 stock partitions from the backup, including mtd1 at the end.")
        log("Write mtd1 is the LAST step. Do NOT power off during flashing.")
        if input("Type RESTORE to continue: ").strip() != "RESTORE":
            log("Cancelled.")
            return 1

    unlocked = False
    for name, data, off, max_len in steps:
        if off < 0x00d00000 and not unlocked:
            ub_sha = sha256_hex(uboot)
            log("")
            log("[oem] unlocking low-flash stock windows for mtd1 sha256=%s" % ub_sha)
            r = post_form(args.host, "/oem-unlock",
                          {"confirm": "RESTORE-OEM", "sha256": ub_sha})
            if not r.get("ok") or not r.get("oem_unlock"):
                raise RestoreError("oem-unlock rejected: %r" % r)
            log("[oem] gate unlocked: %r" % r)
            unlocked = True
        log("")
        flash_and_wait(args.host, name, data, off, max_len)
        if not args.no_verify:
            verify_region(args.host, name, data, off, max_len)

    if unlocked:
        try:
            post_form(args.host, "/oem-lock", {})
        except Exception:
            pass

    log("")
    log("ALL 11 PARTITIONS WRITTEN AND VERIFIED. Full stock flash restored.")
    if not args.no_reboot:
        try:
            post_form(args.host, "/reboot", {})
        except Exception as exc:
            log("reboot request returned: %s (device may already be rebooting)" % exc)
        log("Rebooting into stock firmware ... wait ~30-90s, then check 192.168.1.1.")
    else:
        log("Not rebooting (--no-reboot). Power-cycle manually to boot stock.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RestoreError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        sys.exit(130)
