"""Read-only network baseline for the VPS; never reads container environment or keys."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

EXISTING_CONTAINERS = ("hbbs", "hbbr", "amnezia-awg2")
DYNAMIC_CATEGORIES = {"firewall_dynamic_bans_v4", "firewall_dynamic_bans_v6"}


def run(*command):
    completed = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    if completed.returncode:
        # Do not echo stderr, command arguments, environment or arbitrary payloads.
        raise RuntimeError("read_command_failed: " + command[-1].split("/")[-1][:80])
    return completed.stdout


def canonical(items):
    return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))


def ip_data(family, resource):
    command = ["ip", "-j", family, resource, "show"]
    if resource == "route":
        command += ["table", "all"]
    items = json.loads(run(*command))
    # Dynamic lifetimes are not route configuration. Keep destinations, nexthops,
    # priorities, tables, metrics, interfaces and every other structural field.
    for item in items:
        for field in ("expires", "used", "age", "cache", "lastuse"):
            item.pop(field, None)
    return canonical(items)


def firewall(program):
    stable, dynamic = [], []
    for line in run("sudo", "-n", program).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"\[\d+:\d+\]", "[0:0]", line)
        line = re.sub(r"(?<!\S)-c \d+ \d+(?: |$)", "", line)
        # Fail2ban may add/remove bans independently while the deployment runs.
        (dynamic if re.search(r"\bf2b-", line) else stable).append(line)
    return stable, dynamic


def docker_networks():
    ids = run("sudo", "-n", "docker", "network", "ls", "--quiet").split()
    if not ids:
        return []
    records = json.loads(run("sudo", "-n", "docker", "network", "inspect", *ids))
    fields = ("Id", "Name", "Driver", "Scope", "Internal", "Attachable", "EnableIPv6", "IPAM", "Options")
    return canonical([{key: record.get(key) for key in fields} for record in records])


def existing_containers():
    template = ('{"id":{{json .Id}},"name":{{json .Name}},'
                '"running":{{json .State.Running}},"started_at":{{json .State.StartedAt}},'
                '"restart_count":{{json .RestartCount}},"network_mode":{{json .HostConfig.NetworkMode}},'
                '"networks":{{json .NetworkSettings.Networks}},"port_bindings":{{json .HostConfig.PortBindings}}}')
    records = []
    for name in EXISTING_CONTAINERS:
        completed = subprocess.run(
            ["sudo", "-n", "docker", "inspect", "--format", template, name],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if completed.returncode:
            records.append({"name": name, "inspect_failed": True})
        else:
            records.append(json.loads(completed.stdout))
    return canonical(records)


def listeners():
    records = []
    for line in run("sudo", "-n", "ss", "-H", "-lntup").splitlines():
        parts = re.split(r"\s+", line.strip(), maxsplit=6)
        if len(parts) < 6:
            raise RuntimeError("unrecognized_ss_output")
        records.append({"protocol": parts[0], "state": parts[1], "local": parts[4],
                        "processes": sorted(set(re.findall(r'"([^"\n]+)"', parts[6] if len(parts) > 6 else "")))})
    return canonical(records)


def proxy_services():
    fields = ("Id", "ActiveState", "SubState", "MainPID", "NRestarts", "ActiveEnterTimestampMonotonic")
    output = run("systemctl", "show", "caddy.service", "transcript-playlist-api.service",
                 "--property=" + ",".join(fields))
    records = []
    for block in re.split(r"\n\s*\n", output.strip()):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if values.get("Id"):
            records.append({field: values.get(field) for field in fields})
    if len(records) != 2:
        raise RuntimeError("proxy_service_inventory_incomplete")
    return canonical(records)


def proxy_config():
    # Local read-only Caddy admin endpoint. Disable environment proxies, retain
    # only a canonical fingerprint and whitelisted routing fields, never raw config.
    opener = build_opener(ProxyHandler({}))
    with opener.open("http://127.0.0.1:2019/config/", timeout=10) as response:
        config = json.load(response)
    serialized = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    fingerprint = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    hosts, listen, upstreams = set(), set(), set()

    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for matcher in value.get("match", []):
                if isinstance(matcher, dict):
                    hosts.update(item for item in matcher.get("host", []) if isinstance(item, str))
            if value.get("handler") == "reverse_proxy":
                for upstream in value.get("upstreams", []):
                    dial = upstream.get("dial") if isinstance(upstream, dict) else None
                    if isinstance(dial, str):
                        upstreams.add(dial.rsplit("@", 1)[-1])
            for item in value.values():
                visit(item)

    servers = config.get("apps", {}).get("http", {}).get("servers", {})
    for server in servers.values():
        listen.update(item for item in server.get("listen", []) if isinstance(item, str))
        visit(server.get("routes", []))
    return {"sha256": fingerprint, "hosts": sorted(hosts), "listeners": sorted(listen),
            "reverse_proxy_upstreams": sorted(upstreams)}


def snapshot(output):
    ipv4_rules, ipv4_bans = firewall("iptables-save")
    ipv6_rules, ipv6_bans = firewall("ip6tables-save")
    result = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "routes_ipv4": ip_data("-4", "route"),
        "routes_ipv6": ip_data("-6", "route"),
        "rules_ipv4": ip_data("-4", "rule"),
        "rules_ipv6": ip_data("-6", "rule"),
        "firewall_ipv4": ipv4_rules,
        "firewall_ipv6": ipv6_rules,
        "firewall_dynamic_bans_v4": ipv4_bans,
        "firewall_dynamic_bans_v6": ipv6_bans,
        "docker_networks": docker_networks(),
        "existing_containers": existing_containers(),
        "listening_sockets": listeners(),
        "proxy_services": proxy_services(),
        "proxy_config": proxy_config(),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        os.chmod(output, 0o600)
        json.dump(result, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    print("Snapshot saved with mode 600: " + str(output))


def compare(before, after):
    left = json.loads(before.read_text(encoding="utf-8"))
    right = json.loads(after.read_text(encoding="utf-8"))
    changed = False
    for category in sorted((left.keys() | right.keys()) - {"captured_at"}):
        if left.get(category) == right.get(category):
            print(category + ": unchanged")
        elif category in DYNAMIC_CATEGORIES:
            print(category + ": DYNAMIC_CHANGED (fail2ban; not attributed to deployment)")
        else:
            print(category + ": CHANGED (requires review; no automatic attribution)")
            changed = True
    return 1 if changed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    record = subparsers.add_parser("snapshot")
    record.add_argument("output", type=Path)
    diff = subparsers.add_parser("compare")
    diff.add_argument("before", type=Path)
    diff.add_argument("after", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "snapshot":
            snapshot(args.output)
        else:
            return compare(args.before, args.after)
    except Exception as error:
        print("Network snapshot failed: " + type(error).__name__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
