import csv
import os
import re
import time
import signal
import getpass
import yaml
import subprocess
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
MAX_HEAL_ATTEMPTS = desired["guardian"]["max_heal_attempts"]

LOOPBACK = desired["router_policy"]["loopback"]
VLAN = desired["switch_policy"]["critical_vlan"]

CSV_FILE = os.path.join(BASE_DIR, "monitoring_log_048.csv")
REPORT_FILE = os.path.join(BASE_DIR, "incident_report_048.md")
PLAYBOOK = "deploy_golden.yaml"
ANSIBLE_TIMEOUT = 180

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
    "timestamp", "cycle", "device", "ip", "code",
    "item", "expected", "actual", "status", "action"
]

if not os.path.exists(CSV_FILE):
    with open(CSV_FILE, "w", newline="") as f:
        csv.DictWriter(f, fieldnames=CSV_HEADERS).writeheader()


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write_report(content):
    with open(REPORT_FILE, "a") as f:
        f.write(content + "\n")


def check_hostname(expected, output):
    match = re.search(r"(?m)^hostname\s+(\S+)", output)
    actual = match.group(1) if match else "hostname missing"

    return {
        "code": "GS-01",
        "item": "hostname",
        "expected": expected,
        "actual": actual,
        "status": "OK" if actual == expected else "DRIFT"
    }


def check_syslog(output):
    match = re.search(r"(?m)^logging host\s+(\S+)", output)
    actual = match.group(1) if match else "logging host missing"

    return {
        "code": "GS-02",
        "item": "syslog",
        "expected": SYSLOG_SERVER,
        "actual": actual,
        "status": "OK" if actual == SYSLOG_SERVER else "DRIFT"
    }


def check_loopback(config, brief):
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
            f"ip address {LOOPBACK['ip']} {LOOPBACK['mask']}"
            in section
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

        actual_parts = [
            "IP correct" if ip_ok else "IP incorrect",
            "description correct" if description_ok
            else "description incorrect",
            "up" if interface_up and not shutdown else "down/shutdown"
        ]

        actual = ", ".join(actual_parts)
        status = (
            "OK" if ip_ok and description_ok
            and interface_up and not shutdown else "DRIFT"
        )

    expected = (
        f"{LOOPBACK['ip']}/32, description "
        f"{LOOPBACK['description']}, up"
    )

    return {
        "code": "GS-03",
        "item": "loopback",
        "expected": expected,
        "actual": actual,
        "status": status
    }


def check_vlan(output):
    match = re.search(
        r"(?m)^\s*" + str(VLAN["id"]) + r"\s+(\S+)",
        output
    )

    actual = (
        f"{VLAN['id']} {match.group(1)}"
        if match else "VLAN missing"
    )

    return {
        "code": "GS-04",
        "item": "vlan",
        "expected": f"{VLAN['id']} {VLAN['name']}",
        "actual": actual,
        "status": (
            "OK" if match and match.group(1) == VLAN["name"]
            else "DRIFT"
        )
    }


def poll_device(device):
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

        results = [
            check_hostname(device["hostname_expected"], running_config),
            check_syslog(running_config)
        ]

        if device["group"] == "routers":
            loopback_config = connection.send_command(
                f"show running-config interface {LOOPBACK['name']}"
            )
            interface_brief = connection.send_command(
                f"show interfaces {LOOPBACK['name']}"
            )
            results.append(
                check_loopback(loopback_config, interface_brief)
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


def run_ansible(hosts):
    limit = ",".join(sorted(set(hosts)))

    command = [
        "ansible-playbook",
        "-i", "inventory.yaml",
        PLAYBOOK,
        "--limit", limit,
        "-k", "-K"
    ]

    print(
        f"\n[AUTO-HEAL] {PLAYBOOK} --limit {limit}"
    )

    try:
        result = subprocess.run(
            command,
            cwd=BASE_DIR,
            input=PASSWORD + "\n" + ENABLE_PASSWORD + "\n",
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=ANSIBLE_TIMEOUT
        )

        print(result.stdout)
        print(f"[AUTO-HEAL] exit status: {result.returncode}")

        return result.returncode, result.stdout

    except subprocess.TimeoutExpired as error:
        output = error.stdout or ""
        if isinstance(output, bytes):
            output = output.decode(errors="replace")

        print(output)
        print("[AUTO-HEAL] TIMEOUT")
        return 124, output + "\nTIMEOUT"

    except Exception as error:
        print(f"[AUTO-HEAL] ERROR: {error}")
        return 1, str(error)


def open_incident(drift_devices):
    incident = {
        "number": int(time.time()),
        "start": time.time(),
        "start_text": now(),
        "attempts": 0,
        "escalated": False,
        "devices": sorted(set(drift_devices))
    }

    write_report(
        f"\n## Incident #{incident['number']}\n"
        f"- Detection time: {incident['start_text']}\n"
        f"- Drift devices: {', '.join(incident['devices'])}\n"
        f"- Status: OPEN\n"
    )

    print(
        f"\n[INCIDENT] #{incident['number']} opened: "
        f"{', '.join(incident['devices'])}"
    )

    return incident


def heal_incident(incident, drift_devices):
    if incident["attempts"] >= MAX_HEAL_ATTEMPTS:
        return

    incident["attempts"] += 1

    print(
        f"\n[AUTO-HEAL] attempt "
        f"{incident['attempts']}/{MAX_HEAL_ATTEMPTS}"
    )

    exit_code, output = run_ansible(drift_devices)

    write_report(
        f"\n### Heal attempt {incident['attempts']} "
        f"({now()})\n"
        f"- Devices: {', '.join(drift_devices)}\n"
        f"- Exit status: {exit_code}\n"
        f"```text\n{output[-5000:]}\n```\n"
    )

    if exit_code != 0 and incident["attempts"] >= MAX_HEAL_ATTEMPTS:
        if not incident["escalated"]:
            incident["escalated"] = True
            message = (
                f"\n### Escalation ({now()})\n"
                "Still drifting after 3 remediation attempts.\n"
                "Waiting for human intervention.\n"
            )
            write_report(message)
            print(
                "[ESCALATE] auto-heal limit reached, "
                "waiting for a human"
            )

def close_incident(incident):
    recovered_at = time.time()
    duration = int(recovered_at - incident["start"])

    message = (
        f"\n[RECOVERED] incident #{incident['number']} closed, "
        f"time to recover {duration}s"
    )

    print(message)

    write_report(
        f"\n### Recovered ({now()})\n"
        f"- Incident: #{incident['number']}\n"
        f"- Time to recover: {duration} seconds\n"
        f"- Status: CLOSED\n"
    )


def poll_all(cycle):
    print(
        f"\n[{now()}] === cycle {cycle} ==="
    )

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
                mark = {
                    "OK": "[OK]",
                    "DRIFT": "[DRIFT]",
                    "UNREACHABLE": "[UNREACHABLE]"
                }[result["status"]]

                print(
                    f"{mark} {device['hostname_expected']} "
                    f"{result['code']} {result['item']}: "
                    f"{result['actual']}"
                )

                all_results.append({
                    "timestamp": now(),
                    "cycle": cycle,
                    "device": device["hostname_expected"],
                    "ip": device["ip"],
                    "code": result["code"],
                    "item": result["item"],
                    "expected": result["expected"],
                    "actual": result["actual"],
                    "status": result["status"],
                    "action": "NONE"
                })

    elapsed = time.time() - start

    print(
        f"\npolled {len(DEVICES)} devices in {elapsed:.2f}s"
    )

    return all_results


def main():
    print("GUARDIAN-048 monitoring R1, CORE, S1, S2, S3, S4, S5")
    print("Mode: AUTO-HEAL")
    print(f"Polling interval: {POLL_INTERVAL} seconds")
    print(f"Maximum heal attempts: {MAX_HEAL_ATTEMPTS}")
    print("Press Ctrl+C to stop.")

    cycle = 0
    incident = None
    previous_drift = set()

    try:
        while True:
            cycle += 1
            rows = poll_all(cycle)

            drift_devices = sorted(set(
                row["device"].split("-")[0]
                for row in rows
                if row["status"] == "DRIFT"
            ))

            unreachable = any(
                row["status"] == "UNREACHABLE"
                for row in rows
            )

            for row in rows:
                key = (row["device"], row["code"])

                if row["status"] == "DRIFT":
                    row["action"] = "DRIFT"

                if (
                    incident is not None
                    and not drift_devices
                    and not unreachable
                    and key in previous_drift
                ):
                    row["action"] = "VERIFIED_RECOVERED"

            if drift_devices:
                if incident is None:
                    incident = open_incident(drift_devices)

                for row in rows:
                    if row["status"] == "DRIFT":
                        row["action"] = "TRIGGER_ANSIBLE"

                heal_incident(incident, drift_devices)

            elif incident is not None and not unreachable:
                close_incident(incident)
                incident = None

            elif incident is not None and unreachable:
                print(
                    "[VERIFY] waiting: device UNREACHABLE; "
                    "incident remains open"
                )

            previous_drift = {
                (row["device"], row["code"])
                for row in rows
                if row["status"] == "DRIFT"
            }

            with open(CSV_FILE, "a", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
                writer.writerows(rows)

            print(f"CSV rows written: {len(rows)}")
            print(f"CSV file: {CSV_FILE}")
            print(f"Incident report: {REPORT_FILE}")

            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\nGuardian stopped by user.")
        print(f"Monitoring log saved: {CSV_FILE}")
        print(f"Incident report saved: {REPORT_FILE}")


if __name__ == "__main__":
    main()
