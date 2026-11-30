#!/usr/bin/env python3
"""Turn customer Mobile Money payments on or off in the live compose file (ABLINER_PAYMENTS_ENABLED, api only).

Run by the OWNER only, as `deploy`, on the owner's decision (docs/ABLINER_PAYMENTS_RELEASE_RECORD.md §5.9). Prints names
only: it never prints, logs or returns any environment value (the file holds the service secrets inline).

    python3 set_payments_flag.py --check        # read-only: current state and what --on would change
    python3 set_payments_flag.py --on           # api gets ABLINER_PAYMENTS_ENABLED=true
    python3 set_payments_flag.py --off          # removes ABLINER_PAYMENTS_ENABLED from api (the code default is false)

What it writes: in /home/deploy/nova-releases/firris-2f1b2dc/compose.active.json, only the `environment` list of
firris-2f1b2dc-api. First a copy compose.active.json.before-payments-<on|off>-<UTC stamp> (mode 600). The new file is
written to a temporary file (mode 600, same folder), flushed to disk, then renamed over the old one. Afterwards it is
re-read and compared with the copy: only ABLINER_PAYMENTS_ENABLED in the api may differ.
It refuses if: the file is not mode 600 or not owned by you; the running api/worker/bff images differ from the file;
ABLINER_API_KEY and ABLINER_WEBHOOK_SECRET are not both in api and worker (for --on); BILLING_ENFORCEMENT_ENABLED is
anything but false, or BILLING_VIEW_GRACE_DAYS is set, in any service; ABLINER_PAYMENTS_ENABLED is in any service but
the api. It does NOT restart anything.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

COMPOSE = "/home/deploy/nova-releases/firris-2f1b2dc/compose.active.json"
PROJECT = "firris-release-2f1b2dc"
API = "firris-2f1b2dc-api"
CHECKED = ("firris-2f1b2dc-api", "firris-2f1b2dc-worker", "firris-2f1b2dc-bff")
FLAG = "ABLINER_PAYMENTS_ENABLED"
SECRETS = ("ABLINER_API_KEY", "ABLINER_WEBHOOK_SECRET")


def fail(message: str) -> None:
    print("REFUSED: " + message)
    sys.exit(1)


def env_of(service: dict) -> dict[str, str]:
    env = service.get("environment") or []
    if not isinstance(env, list):
        fail("environment is not a list; this script expects the list form")
    return dict(item.split("=", 1) if "=" in item else (item, "") for item in env)


def state(value: str | None) -> str:
    if value is None:
        return "unset (off)"
    return "on" if value.strip().lower() in {"true", "1", "yes", "on"} else "off"


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--on", action="store_true")
    mode.add_argument("--off", action="store_true")
    parser.add_argument("--compose", default=COMPOSE)
    parser.add_argument("--skip-container-check", action="store_true", help=argparse.SUPPRESS)  # local tests only
    args = parser.parse_args()
    os.umask(0o077)

    info = os.stat(args.compose)
    if stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
        fail("the compose file must be mode 600 and owned by you")
    with open(args.compose, "rb") as handle:
        original = handle.read()
    compose = json.loads(original)
    services = compose.get("services") or {}
    for name in CHECKED:
        if name not in services:
            fail(f"service {name} is missing")
    envs = {name: env_of(service) for name, service in services.items()}
    for name, env in envs.items():
        if env.get("BILLING_ENFORCEMENT_ENABLED", "false").strip().lower() != "false":
            fail(f"BILLING_ENFORCEMENT_ENABLED is not false in {name}; this tool does not touch enforcement")
        if "BILLING_VIEW_GRACE_DAYS" in env:
            fail(f"BILLING_VIEW_GRACE_DAYS is set in {name}; it must stay unset")
        if name != API and FLAG in env:
            fail(f"{FLAG} is set in {name}; only the api may carry it")
        names = [k for k in env if k.startswith("ABLINER_") and k != FLAG]
        if name in ("firris-2f1b2dc-api", "firris-2f1b2dc-worker"):
            if sorted(names) != sorted(SECRETS) and (args.on or names):
                fail(f"{name}: expected exactly {', '.join(SECRETS)} (names found: {', '.join(sorted(names)) or 'none'})")
        elif names:
            fail(f"Abliner names found in {name}: {', '.join(sorted(names))}")
    if not args.skip_container_check:
        for name in CHECKED:
            running = subprocess.run(
                ["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}",
                 "--filter", f"label=com.docker.compose.service={name}"], capture_output=True, text=True).stdout.split()
            if len(running) != 1:
                fail(f"expected one running {name} container, found {len(running)}")
            image = subprocess.run(["docker", "inspect", "-f", "{{.Image}}", running[0]],
                                   capture_output=True, text=True).stdout.strip()
            if image != services[name].get("image"):
                fail(f"{name}: the running image differs from the compose file; stop and ask")

    current = envs[API].get(FLAG)
    print("compose file:", args.compose)
    print(f"  {API}: {FLAG} is {state(current)}; Abliner key and secret present in api and worker: "
          f"{all(k in envs[n] for k in SECRETS for n in ('firris-2f1b2dc-api', 'firris-2f1b2dc-worker'))}")
    print("  enforcement false and grace days unset in every service; the flag is in no other service")
    if args.check:
        print("CHECK ONLY: nothing written")
        return 0
    if args.on and state(current) == "on":
        print("Already on: nothing written")
        return 0
    if args.off and current is None:
        print("Already unset (off): nothing written")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder = os.path.dirname(os.path.abspath(args.compose))
    backup = f"{args.compose}.before-payments-{'on' if args.on else 'off'}-{stamp}"
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as dst:
        dst.write(original)
        dst.flush()
        os.fsync(dst.fileno())

    env = [item for item in services[API]["environment"] if item.split("=", 1)[0] != FLAG]
    if args.on:
        env.append(f"{FLAG}=true")
    services[API]["environment"] = env
    fd, temp = tempfile.mkstemp(prefix=".compose.active.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(compose, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, args.compose)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise
    directory = os.open(folder, os.O_RDONLY)
    os.fsync(directory)
    os.close(directory)

    with open(args.compose, encoding="utf-8") as handle:
        after = json.load(handle)
    before = json.loads(original)
    strip = lambda e: [item for item in e if item.split("=", 1)[0] != FLAG]  # noqa: E731
    if strip(after["services"][API]["environment"]) != strip(before["services"][API].get("environment") or []):
        fail(f"unexpected change in {API}; restore {backup}")
    if state(env_of(after["services"][API]).get(FLAG)) != ("on" if args.on else "unset (off)"):
        fail(f"{FLAG} did not land as intended; restore {backup}")
    after["services"][API]["environment"] = before["services"][API]["environment"] = None
    if after != before:
        fail(f"something other than the api environment changed; restore {backup}")
    mode = stat.S_IMODE(os.stat(args.compose).st_mode)
    print(f"OK: {API} {FLAG} is now {'on' if args.on else 'unset (off)'}; file mode {mode:o}; "
          f"copy of the previous file: {backup}")
    print("Next: recreate the api only (see the procedure). Nothing was restarted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
