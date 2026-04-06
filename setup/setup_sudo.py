#!/usr/bin/env python3
"""Setup passwordless sudo + /data rwx for a user on orchestrator and all servers.

Reads SSH credentials from orchestrator/config/credentials.json automatically.

Run from the orchestrator machine:
    python3 setup_sudo.py USERNAME
    python3 setup_sudo.py DOMAIN\\user
"""

import json
import re
import subprocess
import sys
from pathlib import Path

try:
    import paramiko
except ImportError:
    paramiko = None

CREDS_PATH = Path(__file__).parent.parent / "orchestrator" / "config" / "credentials.json"


def safe_name(username):
    return re.sub(r'[\\@\s]', '_', username)


def load_credentials():
    """Load credentials.json and return the raw dict."""
    if not CREDS_PATH.exists():
        print(f"  ERROR: {CREDS_PATH} not found")
        sys.exit(1)
    with open(CREDS_PATH) as f:
        return json.load(f)


def get_ssh_creds(creds, server_id, os_family="linux"):
    """Get SSH username/password for a server from credentials.json."""
    servers = creds.get("servers", {})
    # Try by_server_id first
    entry = servers.get("by_server_id", {}).get(str(server_id))
    if entry:
        return entry["username"], entry["password"]
    # Fall back to by_os_type
    entry = servers.get("by_os_type", {}).get(os_family)
    if entry:
        return entry["username"], entry["password"]
    return None, None


def get_servers():
    """Login to local orchestrator and fetch all servers."""
    try:
        import requests
    except ImportError:
        print("  Install requests: pip install requests")
        sys.exit(1)
    s = requests.Session()
    r = s.post("http://localhost:8000/api/auth/login", data={"username": "admin", "password": "admin"})
    if r.status_code != 200:
        print("  Orchestrator login failed. Is it running on localhost:8000?")
        return []
    s.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    return s.get("http://localhost:8000/api/admin/servers").json()


def run_local(sudo_username):
    """Setup sudo + /data rwx on this machine."""
    sname = safe_name(sudo_username)
    content = f"{sudo_username} ALL=(ALL) NOPASSWD:ALL"
    commands = [
        f"sudo bash -c \"echo '{content}' > /etc/sudoers.d/{sname}\"",
        f"sudo chmod 440 /etc/sudoers.d/{sname}",
        f"sudo visudo -cf /etc/sudoers.d/{sname}",
        f"sudo setfacl -R -m u:{sudo_username}:rwx /data",
        f"sudo setfacl -R -d -m u:{sudo_username}:rwx /data",
    ]
    for cmd in commands:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        if r.returncode != 0:
            print(f"  WARN: {r.stderr.strip()}")
    print(f"  LOCAL: OK")


def run_remote(hostname, ip, sudo_username, ssh_user, ssh_pass):
    """Setup sudo + /data rwx on a remote server."""
    if not paramiko:
        print(f"  {hostname}: SKIP (pip install paramiko)")
        return
    sname = safe_name(sudo_username)
    content = f"{sudo_username} ALL=(ALL) NOPASSWD:ALL"
    S = f"echo '{ssh_pass}' | sudo -S"
    try:
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        c.connect(ip, username=ssh_user, password=ssh_pass, timeout=30)
        commands = [
            f"{S} bash -c \"echo '{content}' > /etc/sudoers.d/{sname}\" 2>&1",
            f"{S} chmod 440 /etc/sudoers.d/{sname} 2>&1",
            f"{S} visudo -cf /etc/sudoers.d/{sname} 2>&1",
            f"{S} setfacl -R -m u:{sudo_username}:rwx /data 2>&1",
            f"{S} setfacl -R -d -m u:{sudo_username}:rwx /data 2>&1",
        ]
        for cmd in commands:
            stdin, stdout, stderr = c.exec_command(cmd)
            stdout.channel.recv_exit_status()  # wait for command to finish
        c.close()
        print(f"  {hostname} ({ip}): OK")
    except Exception as e:
        print(f"  {hostname} ({ip}): FAILED — {e}")


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 setup_sudo.py USERNAME")
        sys.exit(1)

    sudo_username = sys.argv[1]
    print(f"\n  Setting up sudo + /data rwx for: {sudo_username}\n")

    # Load SSH creds from credentials.json
    creds = load_credentials()

    # Local machine
    run_local(sudo_username)

    # All servers from orchestrator
    servers = get_servers()
    if not servers:
        return

    for s in servers:
        os_family = (s.get("os_family") or "linux").lower()
        ssh_user, ssh_pass = get_ssh_creds(creds, s["id"], os_family)
        if not ssh_user:
            print(f"  {s['hostname']}: SKIP — no credentials in credentials.json")
            continue
        masked_pass = ssh_pass[:2] + "*" * (len(ssh_pass) - 2) if len(ssh_pass) > 2 else "**"
        print(f"  Using: {ssh_user} / {masked_pass} for {s['hostname']}")
        run_remote(s["hostname"], s["ip_address"], sudo_username, ssh_user, ssh_pass)

    print(f"\n  Done. {len(servers)} servers configured.")


if __name__ == "__main__":
    main()
