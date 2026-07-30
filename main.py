"""
NX-OS image staging and upgrade automation.

The switch inventory lives in devices.yaml and the SFTP/image settings live in
sftp.yaml. By default this script connects to switches and runs the workflow;
pass --dry-run to preview the workflow without making changes.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    import yaml
except ImportError:
    yaml = None

try:
    from netmiko import ConnectHandler
    from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException
except ImportError:  # Allow dry-run/config validation before dependencies are installed.
    ConnectHandler = None

    class NetmikoAuthenticationException(Exception):
        pass

    class NetmikoTimeoutException(Exception):
        pass


DEFAULT_DEVICE_TYPE = "cisco_nxos"
DEFAULT_COPY_TIMEOUT = 3600
DEFAULT_INSTALL_TIMEOUT = 7200
DEFAULT_RELOAD_TIMEOUT = 1800
DEFAULT_RELOAD_WAIT = 300
DEFAULT_RECONNECT_INTERVAL = 30


class UpgradeError(RuntimeError):
    """Raised when a switch upgrade step fails."""


def load_yaml(path: Path) -> Any:
    if yaml is None:
        raise UpgradeError("PyYAML is not installed. Run: pip install -r requirements.txt")

    try:
        with path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise UpgradeError(f"Could not parse {path}: {exc}") from exc

    if data is None:
        raise UpgradeError(f"{path} is empty")
    return data


def normalize_devices(raw: Any) -> list[dict[str, Any]]:
    """
    Accept either:
      - a mapping with shared credentials and a hosts list
      - a list of full per-device dictionaries
    """
    if isinstance(raw, list):
        devices = raw
    elif isinstance(raw, dict) and isinstance(raw.get("hosts"), list):
        defaults = {k: v for k, v in raw.items() if k != "hosts"}
        devices = []
        for host_item in raw["hosts"]:
            if isinstance(host_item, str):
                device = {"host": host_item}
            elif isinstance(host_item, dict):
                device = dict(host_item)
            else:
                raise UpgradeError("Each hosts entry must be a string or mapping")
            merged = {**defaults, **device}
            devices.append(merged)
    else:
        raise UpgradeError(
            "devices.yaml must be a list of devices or a mapping with a hosts list"
        )

    normalized = []
    for device in devices:
        missing = [key for key in ("host", "username", "password") if not device.get(key)]
        if missing:
            raise UpgradeError(
                f"Device entry is missing required field(s): {', '.join(missing)}"
            )
        normalized.append(
            {
                **device,
                "device_type": device.get("device_type", DEFAULT_DEVICE_TYPE),
                "port": int(device.get("port", 22)),
            }
        )
    return normalized


def normalize_sftp(raw: dict[str, Any]) -> dict[str, Any]:
    required = ["server", "username", "remote_path"]
    missing = [key for key in required if not raw.get(key)]
    if missing:
        raise UpgradeError(f"sftp.yaml is missing required field(s): {', '.join(missing)}")

    remote_path = str(raw["remote_path"])
    image_name = raw.get("image_name") or Path(remote_path).name
    if not image_name:
        raise UpgradeError("Could not determine image_name from remote_path")

    return {
        "server": raw["server"],
        "port": int(raw.get("port", 22)),
        "username": raw["username"],
        "password": raw.get("password"),
        "remote_path": remote_path,
        "image_name": image_name,
        "destination_filesystem": raw.get("destination_filesystem", "bootflash:"),
        "vrf": raw.get("vrf", "management"),
        "copy_timeout": int(raw.get("copy_timeout", DEFAULT_COPY_TIMEOUT)),
        "install_timeout": int(raw.get("install_timeout", DEFAULT_INSTALL_TIMEOUT)),
        "reload_timeout": int(raw.get("reload_timeout", DEFAULT_RELOAD_TIMEOUT)),
        "reload_wait": int(raw.get("reload_wait", DEFAULT_RELOAD_WAIT)),
        "reconnect_interval": int(raw.get("reconnect_interval", DEFAULT_RECONNECT_INTERVAL)),
        "min_free_mb": int(raw.get("min_free_mb", 0)),
        "skip_copy_if_exists": bool(raw.get("skip_copy_if_exists", True)),
        "use_kstack": bool(raw.get("use_kstack", True)),
        "save_config": bool(raw.get("save_config", True)),
        "install_command": raw.get("install_command"),
        "expected_version": raw.get("expected_version"),
        "max_workers": int(raw.get("max_workers", 1)),
    }


def log(host: str, message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {host}: {message}", flush=True)


def clean_switch_output(output: str) -> str:
    return output.replace("\x00", "")


def debug_log(host: str, enabled: bool, title: str, output: str) -> None:
    output = clean_switch_output(output)
    if not enabled or not output or not output.strip():
        return
    print(output.rstrip(), flush=True)


def destination_uri(sftp: dict[str, Any]) -> str:
    filesystem = str(sftp["destination_filesystem"])
    image_name = str(sftp["image_name"])
    if filesystem.endswith(":"):
        return f"{filesystem}{image_name}"
    return f"{filesystem}/{image_name}"


def netmiko_params(device: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "device_type",
        "host",
        "username",
        "password",
        "port",
        "secret",
        "conn_timeout",
        "auth_timeout",
        "banner_timeout",
        "timeout",
        "global_delay_factor",
        "fast_cli",
    }
    params = {key: value for key, value in device.items() if key in allowed and value is not None}
    params.setdefault("device_type", DEFAULT_DEVICE_TYPE)
    return params


def parse_free_bytes(output: str) -> int | None:
    matches = re.findall(r"(\d+)\s+bytes\s+free", output, flags=re.IGNORECASE)
    if not matches:
        return None
    return int(matches[-1])


def debug_stream(host: str, enabled: bool, title: str, output: str, started: bool) -> bool:
    output = clean_switch_output(output)
    if not enabled or not output or not output.strip():
        return started
    print(output, end="" if output.endswith("\n") else "\n", flush=True)
    return True


def finish_debug_stream(host: str, enabled: bool, title: str, started: bool) -> None:
    return


def answer_for_prompt(
    output: str,
    password: str | None = None,
    destination_filename: str | None = None,
    vrf: str | None = None,
) -> tuple[str, str, int] | None:
    lower = output.lower()
    tail_start = max(0, len(lower) - 1000)
    tail = lower[tail_start:]

    if password and "password" in tail:
        return "password", password, lower.rfind("password")
    if "are you sure you want to continue connecting" in tail:
        marker = "are you sure you want to continue connecting"
        return "hostkey", "yes", lower.rfind(marker)
    if vrf and "enter vrf" in tail:
        return "vrf", vrf, lower.rfind("enter vrf")
    if destination_filename and "filename" in tail:
        return "filename", destination_filename, lower.rfind("filename")
    if "overwrite" in tail or "already exists" in tail:
        marker = "overwrite" if "overwrite" in tail else "already exists"
        return "overwrite", "yes", lower.rfind(marker)

    for marker in (
        "continue with the installation",
        "do you want to continue",
        "continue?",
        "proceed",
        "(y/n)",
        "[y/n]",
        "yes/no",
    ):
        if marker in tail:
            return "yesno", "yes", lower.rfind(marker)

    if "destination" in tail:
        return "destination", "", lower.rfind("destination")

    return None


def run_interactive_command(
    conn: Any,
    command: str,
    timeout: int,
    password: str | None = None,
    destination_filename: str | None = None,
    vrf: str | None = None,
    debug: bool = False,
    host: str = "",
    title: str | None = None,
    completion_patterns: tuple[str, ...] = (),
    disconnect_ok: bool = False,
    idle_timeout: int = 60,
) -> str:
    debug_title = title or command
    full_output = ""
    debug_started = False
    answered_positions: dict[str, int] = {}
    deadline = time.time() + timeout
    last_output_at = time.time()

    conn.write_channel(command + "\n")

    while time.time() < deadline:
        try:
            output = conn.read_channel()
        except Exception:
            if disconnect_ok:
                finish_debug_stream(host, debug, debug_title, debug_started)
                return full_output
            raise

        if output:
            full_output += output
            last_output_at = time.time()
            debug_started = debug_stream(host, debug, debug_title, output, debug_started)

            prompt_answer = answer_for_prompt(
                full_output,
                password=password,
                destination_filename=destination_filename,
                vrf=vrf,
            )
            if prompt_answer is not None:
                prompt_key, answer, prompt_position = prompt_answer
                if answered_positions.get(prompt_key) != prompt_position:
                    conn.write_channel(answer + "\n")
                    answered_positions[prompt_key] = prompt_position
                    if prompt_key == "yesno":
                        log(host, "answered install proceed prompt with yes")

        lowered = full_output.lower()
        if completion_patterns and any(pattern in lowered for pattern in completion_patterns):
            if time.time() - last_output_at >= 5:
                finish_debug_stream(host, debug, debug_title, debug_started)
                return full_output

        if not disconnect_ok and time.time() - last_output_at >= idle_timeout:
            finish_debug_stream(host, debug, debug_title, debug_started)
            return full_output

        if disconnect_ok:
            try:
                if not conn.is_alive():
                    finish_debug_stream(host, debug, debug_title, debug_started)
                    return full_output
            except Exception:
                finish_debug_stream(host, debug, debug_title, debug_started)
                return full_output

        time.sleep(1)

    finish_debug_stream(host, debug, debug_title, debug_started)
    raise UpgradeError(f"timed out waiting for command to finish: {command}")

    return full_output


def image_exists(conn: Any, image_uri: str) -> bool:
    output = conn.send_command(f"dir {image_uri}", read_timeout=60)
    lowered = output.lower()
    image_name = image_uri.split(":")[-1].split("/")[-1]
    if "no such file" not in lowered and "error" not in lowered and image_name in output:
        return True

    filesystem = image_uri.rsplit(image_name, 1)[0] or "bootflash:"
    output = conn.send_command(f"dir {filesystem}", read_timeout=60)
    return image_name in output


def verify_image(conn: Any, image_uri: str, host: str, debug: bool) -> bool:
    image_name = image_uri.split(":")[-1].split("/")[-1]
    output = conn.send_command(f"dir {image_uri}", read_timeout=60)
    debug_log(host, debug, f"dir {image_uri}", output)

    lowered = output.lower()
    if "no such file" not in lowered and "error" not in lowered and image_name in output:
        return True

    filesystem = image_uri.rsplit(image_name, 1)[0] or "bootflash:"
    output = conn.send_command(f"dir {filesystem}", read_timeout=60)
    debug_log(host, debug, f"dir {filesystem}", output)
    return image_name in output


def expected_version_patterns(sftp: dict[str, Any]) -> list[str]:
    configured = sftp.get("expected_version")
    if configured:
        return [str(configured)]

    image_name = str(sftp["image_name"])
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", image_name)
    if not match:
        return []

    major, minor, patch = match.groups()
    return [
        f"{major}.{minor}({patch})",
        f"{major}.{minor}.{patch}",
    ]


def reconnect_and_verify_upgrade(
    device: dict[str, Any],
    sftp: dict[str, Any],
    host: str,
    debug: bool,
) -> None:
    patterns = expected_version_patterns(sftp)
    if patterns:
        log(host, f"waiting for switch to return with NX-OS version matching {', '.join(patterns)}")
    else:
        log(host, "waiting for switch to return; no expected_version configured")

    reload_wait = int(sftp["reload_wait"])
    if reload_wait > 0:
        log(host, f"initial reload wait: sleeping {reload_wait}s before reconnect attempts")
        time.sleep(reload_wait)

    deadline = time.time() + int(sftp["reload_timeout"])
    interval = int(sftp["reconnect_interval"])
    last_error = ""

    while time.time() < deadline:
        try:
            with ConnectHandler(**netmiko_params(device)) as conn:
                if device.get("secret"):
                    conn.enable()

                output = conn.send_command("show version", read_timeout=120)
                debug_log(host, debug, "show version", output)

                if not patterns:
                    log(host, "switch is reachable after install; skipping version match")
                    return

                if any(pattern in output for pattern in patterns):
                    log(host, f"upgrade verified; matched version {next(pattern for pattern in patterns if pattern in output)}")
                    return

                last_error = f"switch is reachable, but expected version was not found in show version"
        except (NetmikoAuthenticationException, NetmikoTimeoutException) as exc:
            last_error = str(exc)
        except Exception as exc:
            last_error = str(exc)

        log(host, f"not ready yet; retrying in {interval}s")
        time.sleep(interval)

    raise UpgradeError(f"upgrade verification timed out after reload. Last error: {last_error}")


def check_free_space(conn: Any, sftp: dict[str, Any], host: str) -> None:
    min_free_mb = int(sftp["min_free_mb"])
    if min_free_mb <= 0:
        return

    filesystem = str(sftp["destination_filesystem"])
    output = conn.send_command(f"dir {filesystem}", read_timeout=60)
    free_bytes = parse_free_bytes(output)
    if free_bytes is None:
        log(host, "could not parse free space; continuing")
        return

    free_mb = free_bytes // (1024 * 1024)
    if free_mb < min_free_mb:
        raise UpgradeError(
            f"only {free_mb} MB free on {filesystem}; requires at least {min_free_mb} MB"
        )
    log(host, f"{free_mb} MB free on {filesystem}")


def copy_image(conn: Any, sftp: dict[str, Any], host: str, execute: bool, debug: bool) -> str:
    image_uri = destination_uri(sftp)
    destination_filesystem = str(sftp["destination_filesystem"])
    image_name = str(sftp["image_name"])
    username = quote(str(sftp["username"]), safe="")
    server = sftp["server"]
    port = sftp["port"]
    remote_path = sftp["remote_path"]

    port_suffix = f":{port}" if port != 22 else ""
    copy_source = f"sftp://{username}@{server}{port_suffix}{remote_path}"
    command = f"copy {copy_source} {destination_filesystem}"
    if sftp.get("vrf"):
        command = f"{command} vrf {sftp['vrf']}"
    if sftp["use_kstack"]:
        command = f"{command} use-kstack"

    if not execute:
        log(host, f"DRY RUN would copy {copy_source} to {image_uri}")
        return image_uri

    if sftp["skip_copy_if_exists"] and image_exists(conn, image_uri):
        log(host, f"{image_uri} already exists; skipping copy")
        return image_uri

    check_free_space(conn, sftp, host)
    log(host, f"copying image to {image_uri}")
    output = run_interactive_command(
        conn,
        command,
        timeout=sftp["copy_timeout"],
        password=str(sftp["password"]),
        destination_filename=image_name,
        vrf=str(sftp["vrf"]) if sftp.get("vrf") else None,
        debug=debug,
        host=host,
        title="copy image from SFTP",
        completion_patterns=("copy complete", "bytes copied", "copy completed"),
        idle_timeout=60,
    )

    lowered = output.lower()
    if any(token in lowered for token in ("failed", "permission denied", "no such file", "error")):
        raise UpgradeError(f"copy command reported a failure:\n{output}")

    if not verify_image(conn, image_uri, host, debug):
        raise UpgradeError(f"copy finished, but {image_uri} was not found. Copy output:\n{output}")

    log(host, "image copy verified")
    return image_uri


def install_image(conn: Any, sftp: dict[str, Any], image_uri: str, host: str, execute: bool, debug: bool) -> str:
    command = sftp["install_command"] or f"install all nxos {image_uri} non-interruptive"
    if not execute:
        log(host, f"DRY RUN would run: {command}")
        return ""

    if sftp["save_config"]:
        log(host, "saving running configuration")
        conn.save_config()

    log(host, "starting NX-OS install; the session may drop when the switch reloads")
    output = run_interactive_command(
        conn,
        command,
        timeout=sftp["install_timeout"],
        debug=debug,
        host=host,
        title="install image",
        completion_patterns=(
            "install has been successful",
            "installation is complete",
            "switch will reload",
            "system will be reloaded",
            "reloading",
        ),
        disconnect_ok=True,
        idle_timeout=300,
    )
    print(f"\n===== {host} install output =====\n{output}\n", flush=True)

    lowered = output.lower()
    if any(token in lowered for token in ("install has failed", "failed to", "error")):
        raise UpgradeError("install command reported a failure")
    return output


def process_switch(
    device: dict[str, Any],
    sftp: dict[str, Any],
    execute: bool,
    copy_only: bool,
    debug: bool,
) -> tuple[str, bool, str]:
    host = str(device["host"])

    if not execute:
        image_uri = destination_uri(sftp)
        log(host, "DRY RUN connecting skipped")
        log(host, f"DRY RUN target image is {image_uri}")
        copy_note = " with use-kstack" if sftp["use_kstack"] else ""
        log(host, f"DRY RUN would copy from sftp://{sftp['username']}@{sftp['server']}{sftp['remote_path']}{copy_note}")
        if not copy_only:
            log(host, f"DRY RUN would install {image_uri} using non-interruptive")
            log(host, "DRY RUN would reconnect after reload and verify show version")
        return host, True, "dry run complete"

    try:
        if ConnectHandler is None:
            raise UpgradeError("Netmiko is not installed. Run: pip install -r requirements.txt")

        log(host, "connecting")
        params = netmiko_params(device)
        with ConnectHandler(**params) as conn:
            if device.get("secret"):
                conn.enable()

            image_uri = copy_image(conn, sftp, host, execute=execute, debug=debug)

            if copy_only:
                return host, True, "copy complete"

            install_image(conn, sftp, image_uri, host, execute=execute, debug=debug)

        reconnect_and_verify_upgrade(device, sftp, host, debug)
        return host, True, "upgrade verified"
    except (NetmikoAuthenticationException, NetmikoTimeoutException, UpgradeError) as exc:
        return host, False, str(exc)
    except Exception as exc:  # Keep batch runs moving and report the device that failed.
        return host, False, f"unexpected error: {exc}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Stage and upgrade Cisco NX-OS images from SFTP")
    parser.add_argument("--devices", default="devices.yaml", help="Path to device inventory YAML")
    parser.add_argument("--sftp", default="sftp.yaml", help="Path to SFTP/image YAML")
    parser.add_argument("--limit", nargs="*", help="Only process these hostnames/IPs")
    parser.add_argument("--workers", type=int, help="Override max_workers from sftp.yaml")
    parser.add_argument("--copy-only", action="store_true", help="Only copy and verify the image")
    parser.add_argument("--debug", action="store_true", help="Print raw command/session output")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview actions without connecting to switches or making changes",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.getLogger("paramiko").setLevel(logging.CRITICAL)
    logging.getLogger("paramiko.transport").setLevel(logging.CRITICAL)

    base_dir = Path(__file__).resolve().parent
    devices_path = Path(args.devices)
    sftp_path = Path(args.sftp)
    if not devices_path.is_absolute():
        devices_path = base_dir / devices_path
    if not sftp_path.is_absolute():
        sftp_path = base_dir / sftp_path

    devices = normalize_devices(load_yaml(devices_path))
    sftp = normalize_sftp(load_yaml(sftp_path))
    execute = not args.dry_run

    if execute and not sftp.get("password"):
        sftp["password"] = getpass.getpass(f"SFTP password for {sftp['username']}@{sftp['server']}: ")

    if args.limit:
        wanted = set(args.limit)
        devices = [device for device in devices if str(device["host"]) in wanted]
        if not devices:
            raise UpgradeError("No devices matched --limit")

    if args.workers is not None:
        workers = args.workers
    else:
        workers = sftp["max_workers"]
    workers = max(1, min(workers, len(devices)))

    mode = "EXECUTE" if execute else "DRY RUN"
    print(f"NX-OS upgrade mode: {mode}")
    print(f"Devices: {len(devices)} | Workers: {workers}")
    print(f"Image: {sftp['remote_path']} -> {destination_uri(sftp)}")

    failures = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                process_switch,
                device,
                sftp,
                execute,
                args.copy_only,
                args.debug,
            )
            for device in devices
        ]

        for future in as_completed(futures):
            host, ok, message = future.result()
            status = "OK" if ok else "FAILED"
            print(f"[{status}] {host}: {message}", flush=True)
            if not ok:
                failures.append(host)

    if failures:
        print(f"Failed devices: {', '.join(failures)}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UpgradeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
