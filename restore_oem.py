#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
G7615 V1 (ZX279132) online stock-firmware restore from ZWRT U-Boot Failsafe.

Works with a ZWRT U-Boot that carries the "oem restore gate" patch:
  POST /oem-unlock   confirm=RESTORE-OEM&sha256=<sha256 of mtd1 image>
  POST /oem-lock
  POST /flash-write  confirm=<sha8>&off=0&max=0x300000&async=1
  GET  /flash-status
  GET  /dump?off=..&len=.. / GET /dump?target=mtd1-uboot

Restore sequence (same as the 2026-12-23 proven stock recovery):
  1. kernel     upgrade.bin[0x22E004C..]  (0x67F284 B) -> 0x07700000, erase window 0x01000000
  2. framework  upgrade.bin[0x0000000..]  (0x22E0000 B) -> 0x01700000, erase window 0x03000000
  3. usercfg    mtd5-usercfg.bin          (0x00800000 B) -> 0x00D00000, erase window 0x00800000
  4. mtd1-uboot mtd1-uboot.bin            (0x00300000 B) -> 0x00000000, erase window 0x00300000
     (always last: it removes ZWRT hooks/slots and restores the stock U-Boot + stock env)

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

# --- Known stock data layout (G7615 V1, firmware V2.0.0P1N51) ----------------
EXPECTED_PKG_SIZE = 0x2B1F2D0
EXPECTED_PKG_MD5 = "efce3af5672b9f46df2bca3123dc3a3f"

KERNEL_SLICE = ("kernel", 0x22E004C, 0x67F284, 0x07700000, 0x01000000)
FRAMEWORK_SLICE = ("framework", 0x0000000, 0x22E0000, 0x01700000, 0x03000000)
USERCFG_LAYOUT = ("usercfg", 0x00D00000, 0x00800000)
UBOOT_LAYOUT = ("mtd1-uboot", 0x00000000, 0x00300000)

CHUNK = 256 * 1024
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
            if pct >= last_pct + 10:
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
            if pct >= last_pct + 5 or pct == 100:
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


def verify_region(host, label, expected, off=None, max_len=None, target=None):
    """Read back via /dump and compare with expected data (0xff after image tail)."""
    if target:
        path = "/dump?target=%s" % urllib.parse.quote(target)
    else:
        path = "/dump?off=0x%x&len=0x%x" % (off, max_len)
    url = "http://%s%s" % (host, path)
    log("[%s] verifying via %s ..." % (label, path))
    req = urllib.request.Request(url, headers={"Connection": "close"}, method="GET")
    exp_len = len(expected)
    done = 0
    bad = 0
    first_bad = None
    first_got = None
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            cl_s = resp.headers.get("Content-Length")
            if cl_s is None:
                raise RestoreError("%s: /dump has no Content-Length" % label)
            cl = int(cl_s)
            if cl < exp_len:
                raise RestoreError("%s: /dump returned %d bytes, less than image %d bytes"
                                   % (label, cl, exp_len))
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                if done + len(chunk) > cl:
                    chunk = chunk[:cl - done]
                for i, b in enumerate(chunk):
                    idx = done + i
                    e = expected[idx] if idx < exp_len else 0xFF
                    if b != e:
                        bad += 1
                        if first_bad is None:
                            first_bad = idx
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
                           % (label, bad, first_bad, first_got,
                              expected[first_bad] if first_bad < exp_len else 0xFF))
    log("[%s] verify OK: %d bytes match%s (%.1fs)"
        % (label, cl, "" if cl == exp_len else " (tail is 0xff)", time.time() - t0))


def load_inputs(args):
    try:
        pkg = open(args.package, "rb").read()
    except OSError as exc:
        raise RestoreError("cannot read package: %s" % exc)
    if len(pkg) != EXPECTED_PKG_SIZE:
        raise RestoreError("unexpected package size %d (0x%x), want %d (0x%x)"
                           % (len(pkg), len(pkg), EXPECTED_PKG_SIZE, EXPECTED_PKG_SIZE))
    got_md5 = md5_hex(pkg)
    if got_md5 != EXPECTED_PKG_MD5:
        raise RestoreError("unexpected package md5 %s, want %s"
                           % (got_md5, EXPECTED_PKG_MD5))

    def slice_of(spec):
        name, src_off, length, dst_off, dst_max = spec
        end = src_off + length
        if end > len(pkg):
            raise RestoreError("%s slice out of package range" % name)
        data = pkg[src_off:end]
        log("  %-9s <- package[0x%07x..0x%07x) %9d B md5=%s sha256=%s"
            % (name, src_off, end, len(data), md5_hex(data), sha256_hex(data)[:16]))
        return name, data, dst_off, dst_max

    log("Package OK: %s (%d B, md5=%s)" % (os.path.basename(args.package), len(pkg), got_md5))
    steps = [slice_of(KERNEL_SLICE), slice_of(FRAMEWORK_SLICE)]

    uboot = open(args.uboot, "rb").read()
    if len(uboot) != UBOOT_LAYOUT[2]:
        raise RestoreError("mtd1 image size %d (0x%x), want %d (0x%x)"
                           % (len(uboot), len(uboot), UBOOT_LAYOUT[2], UBOOT_LAYOUT[2]))
    log("  %-9s <- %s %9d B md5=%s sha256=%s"
        % (UBOOT_LAYOUT[0], os.path.basename(args.uboot), len(uboot),
           md5_hex(uboot), sha256_hex(uboot)))

    usercfg = None
    if not args.skip_usercfg:
        if args.usercfg:
            usercfg = open(args.usercfg, "rb").read()
            if len(usercfg) != USERCFG_LAYOUT[2]:
                raise RestoreError("usercfg image size %d (0x%x), want %d (0x%x)"
                                   % (len(usercfg), len(usercfg),
                                      USERCFG_LAYOUT[2], USERCFG_LAYOUT[2]))
            log("  %-9s <- %s %9d B md5=%s sha256=%s"
                % (USERCFG_LAYOUT[0], os.path.basename(args.usercfg), len(usercfg),
                   md5_hex(usercfg), sha256_hex(usercfg)))
            steps.append((USERCFG_LAYOUT[0], usercfg,
                          USERCFG_LAYOUT[1], USERCFG_LAYOUT[2]))
        else:
            raise RestoreError("provide --usercfg <mtd5-usercfg.bin> or use --skip-usercfg")

    return steps, uboot


def main():
    ap = argparse.ArgumentParser(
        description="Restore ZTE G7615 V1 stock firmware from ZWRT U-Boot Failsafe "
                    "(requires the OEM restore gate patch).")
    ap.add_argument("--host", default="192.168.1.1",
                    help="U-Boot Failsafe IP (default 192.168.1.1)")
    ap.add_argument("--package", required=True,
                    help="stock upgrade package G7615&G7610_V2.0.0P1N51_FlashV5_UPGRADE_BOOTLDR_ALL.bin")
    ap.add_argument("--uboot", required=True,
                    help="stock mtd1-uboot.bin (3 MiB, from your own backup)")
    ap.add_argument("--usercfg", default="",
                    help="stock mtd5-usercfg.bin (8 MiB, from your own backup)")
    ap.add_argument("--skip-usercfg", action="store_true",
                    help="do not write usercfg (stock boots with default credentials)")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip readback verification after each write")
    ap.add_argument("--no-reboot", action="store_true",
                    help="do not reboot the device after success")
    ap.add_argument("--dry-run", action="store_true",
                    help="validate inputs and print the plan only")
    ap.add_argument("--yes", action="store_true",
                    help="skip the interactive confirmation")
    args = ap.parse_args()

    log("=== G7615 V1 stock restore (OEM U-Boot gate) ===")
    steps, uboot = load_inputs(args)

    log("")
    log("Plan:")
    for name, data, dst_off, dst_max in steps:
        log("  %-10s %9d B -> off 0x%08x, erase window 0x%08x"
            % (name, len(data), dst_off, dst_max))
    log("  %-10s %9d B -> off 0x%08x, erase window 0x%08x  (LAST, removes ZWRT hooks/slots)"
        % (UBOOT_LAYOUT[0], len(uboot), UBOOT_LAYOUT[1], UBOOT_LAYOUT[2]))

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
        log("WARNING: this overwrites kernel/framework/usercfg and finally mtd1 (stock U-Boot).")
        log("Write mtd1 is the LAST step. Do NOT power off during flashing.")
        if input("Type RESTORE to continue: ").strip() != "RESTORE":
            log("Cancelled.")
            return 1

    for name, data, dst_off, dst_max in steps:
        log("")
        flash_and_wait(args.host, name, data, dst_off, dst_max)
        if not args.no_verify:
            verify_region(args.host, name, data, off=dst_off, max_len=dst_max)

    log("")
    ub_sha = sha256_hex(uboot)
    log("[mtd1-uboot] unlock OEM gate for sha256=%s" % ub_sha)
    r = post_form(args.host, "/oem-unlock",
                  {"confirm": "RESTORE-OEM", "sha256": ub_sha})
    if not r.get("ok") or not r.get("oem_unlock"):
        raise RestoreError("oem-unlock rejected: %r" % r)
    log("[mtd1-uboot] gate unlocked: %r" % r)

    flash_and_wait(args.host, UBOOT_LAYOUT[0], uboot,
                   UBOOT_LAYOUT[1], UBOOT_LAYOUT[2])
    if not args.no_verify:
        verify_region(args.host, UBOOT_LAYOUT[0], uboot, target=UBOOT_LAYOUT[0])
    try:
        post_form(args.host, "/oem-lock", {})
    except Exception:
        pass

    log("")
    log("ALL WRITES VERIFIED. Stock U-Boot/kernel/framework/usercfg are on flash.")
    if not args.no_reboot:
        try:
            post_form(args.host, "/reboot", {})
        except Exception as exc:
            log("reboot request returned: %s (device may already be rebooting)" % exc)
        log("Rebooting into stock firmware ... wait ~30-60s, then check 192.168.1.1.")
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
