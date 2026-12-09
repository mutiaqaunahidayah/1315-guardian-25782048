import csv
import os
import re
import time
import signal
import getpass
import yaml
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from netmiko import ConnectHandler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(BASE_DIR, "inventory.yaml")) as f:
    inventory = yaml.safe_load(f)

with open(os.path.join(BASE_DIR, "desired_state.yaml")) as f:
    desired = yaml.safe_load(f)

NPM = str(desired["npm_xyz"])
SYSLOG_SERVER = desired["syslog_server"]
POLL_INTERVAL = desired["guardian"]["poll_interval"]

LOOPBACK = desired["router_policy"]["loopback"]
VLAN = desired["switch_policy"]["critical_vlan"]

CSV_FILE = os.path.join(BASE_DIR, "monitoring_log_048.csv")

USERNAME = inventory["all"]["vars"]["ansible_user"]
PASSWORD = getpass.getpass("Masukkan password SSH guardian: ")
ENABLE_PASSWORD = getpass.getpass("Masukkan enable password: ")

DEVICES = []

for group in ("routers", "switches"):
    for name, data in inventory["all"]["children"][group]["hosts"].items():
        DEVICES.append({
            "name": name,
            "hostname_expected": f"{name}-{NPM}",
            "ip": data["ansible_host"],
            "group": group
        })

CSV_HEADERS = [
    "timestamp",
    "cycle",
    "device",
    "ip",
    "code",
    "item",
    "expected",
    "actual",
    "status",
    "action"
]

if not os.path.exists(CSV_FILE):
    with open(CSV_FILE, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()


def check_hostname(expected, output):
    match = re.search(r"(?m)^hostname\s+(\S+)", output)
    actual = match.group(1) if match else "hostname missing"
    status = "OK" if actual == expected else "DRIFT"

    return {
        "code": "GS-01",
        "item": "hostname",
        "expected": expected,
        "actual": actual,
        "status": status
    }


def check_syslog(output):
    expected = SYSLOG_SERVER
    match = re.search(r"(?m)^logging host\s+(\S+)", output)
    actual = match.group(1) if match else "logging host missing"
    status = "OK" if actual == expected else "DRIFT"

    return {
        "code": "GS-02",
        "item": "syslog",
        "expected": expected,
        "actual": actual,
        "status": status
    }


def check_loopback(config, brief):
    expected = (
        f"{LOOPBACK['ip']}/32, "
        f"description {LOOPBACK['description']}, up"
    )

    interface_match = re.search(
        r"(?ms)^interface " + re.escape(LOOPBACK["name"]) +
        r"\s*\n(.*?)(?=^interface |\Z)",
        config
    )

    if not interface_match:
        actual = "Loopback missing"
        status = "DRIFT"
    else:
        section = interface_match.group(1)
        ip_ok = (
            f"ip address {LOOPBACK['ip']} "
            f"{LOOPBACK['mask']}" in section
        )
        description_ok = (
            f"description {LOOPBACK['description']}" in section
        )
        shutdown = bool(re.search(r"(?m)^\s*shutdown\s*$", section))

        interface_up = bool(re.search(
            r"(?m)^" + re.escape(LOOPBACK["name"]) +
            r" is up, line protocol is up",
            brief
        ))

        actual_parts = []
        actual_parts.append("IP correct" if ip_ok else "IP incorrect")
        actual_parts.append(
            "description correct" if description_ok
            else "description incorrect"
        )
        actual_parts.append(
            "shutdown" if shutdown or not interface_up else "up"
        )
        actual = ", ".join(actual_parts)

        status = (
            "OK"
            if ip_ok and description_ok and not shutdown and interface_up
            else "DRIFT"
        )

    return {
        "code": "GS-03",
        "item": "loopback",
        "expected": expected,
        "actual": actual,
        "status": status
    }


def check_vlan(output):
    expected = f"{VLAN['id']} {VLAN['name']}"
    match = re.search(
        r"(?m)^\s*" + str(VLAN["id"]) + r"\s+(\S+)",
        output
    )

    actual = (
        f"{VLAN['id']} {match.group(1)}"
        if match else "VLAN missing"
    )

    status = (
        "OK"
        if match and match.group(1) == VLAN["name"]
        else "DRIFT"
    )

    return {
        "code": "GS-04",
        "item": "vlan",
        "expected": expected,
        "actual": actual,
        "status": status
    }


def poll_device(device):
    results = []
    connection = None

    try:
        connection = ConnectHandler(
            device_type="cisco_ios",
            host=device["ip"],
            username=USERNAME,
            password=PASSWORD,
            secret=ENABLE_PASSWORD,
            conn_timeout=10
        )

        connection.enable()

        running_config = connection.send_command(
            "show running-config",
            read_timeout=30
        )

        results.append(
            check_hostname(device["hostname_expected"], running_config)
        )
        results.append(check_syslog(running_config))

        if device["group"] == "routers":
            loopback_config = connection.send_command(
                f"show running-config interface {LOOPBACK['name']}"
            )
            interface_brief = connection.send_command(
                f"show interfaces {LOOPBACK['name']}"
            )
            results.append(
                check_loopback(
                    loopback_config,
                    interface_brief
                )
            )
        else:
            vlan_output = connection.send_command(
                f"show vlan id {VLAN['id']}"
            )
            results.append(check_vlan(vlan_output))

        return device, results

    except Exception as error:
        checks = [
            ("GS-01", "hostname", device["hostname_expected"]),
            ("GS-02", "syslog", SYSLOG_SERVER)
        ]
        if device["group"] == "routers":
            checks.append(("GS-03", "loopback", LOOPBACK["name"]))
        else:
            checks.append(("GS-04", "vlan", str(VLAN["id"])))

        message = str(error).splitlines()[0][:180]
        return device, [
            {
                "code": code,
                "item": item,
                "expected": expected,
                "actual": "UNREACHABLE: " + message,
                "status": "UNREACHABLE"
            }
            for code, item, expected in checks
        ]

    finally:
        if connection:
            connection.disconnect()


def poll_all(cycle):
    print(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] === cycle {cycle} ===")

    start = time.time()
    all_results = []

    with ThreadPoolExecutor(max_workers=7) as executor:
        futures = [
            executor.submit(poll_device, device)
            for device in DEVICES
        ]

        for future in as_completed(futures):
            device, results = future.result()

            for result in results:
                row = {
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "cycle": cycle,
                    "device": device["hostname_expected"],
                    "ip": device["ip"],
                    "code": result["code"],
                    "item": result["item"],
                    "expected": result["expected"],
                    "actual": result["actual"],
                    "status": result["status"],
                    "action": "WATCH"
                }

                all_results.append(row)

                mark = "[OK]" if result["status"] == "OK" else "[DRIFT]"
                if result["status"] == "UNREACHABLE":
                    mark = "[UNREACHABLE]"

                print(
                    f"{mark} {device['hostname_expected']} "
                    f"{result['code']} {result['item']}: "
                    f"{result['actual']}"
                )

    with open(CSV_FILE, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writerows(all_results)

    elapsed = time.time() - start
    print(f"\npolled {len(DEVICES)} devices in {elapsed:.2f}s")
    print(f"CSV rows written: {len(all_results)}")
    print(f"CSV file: {CSV_FILE}")


def main():
    print("GUARDIAN-048 monitoring R1, CORE, S1, S2, S3, S4, S5")
    print("Mode: WATCH ONLY (no automatic remediation)")
    print(f"Polling interval: {POLL_INTERVAL} seconds")
    print("Press Ctrl+C to stop.")

    cycle = 0

    try:
        while True:
            cycle += 1
            poll_all(cycle)
            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\nGuardian stopped by user.")
        print(f"Monitoring log saved: {CSV_FILE}")


if __name__ == "__main__":
    main()
