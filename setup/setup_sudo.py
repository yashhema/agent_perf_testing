#!/usr/bin/env python3
"""Setup passwordless sudo + /data rwx for a user on orchestrator and all servers.

Run from the orchestrator machine:
    python3 setup_sudo.py USERNAME
    python3 setup_sudo.py DOMAIN\\user
"""

import getpass
import re
import subprocess
import sys

try:
    import requests
except ImportError:
    print("Install requests: pip install requests")
    sys.exit(1)

try:
    import paramiko
except ImportError:
    paramiko = None


def safe_name(username):
    return re.sub(r'[\\@\s]', '_', username)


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
            c.exec_command(cmd)
        c.close()
        print(f"  {hostname} ({ip}): OK")
    except Exception as e:
        print(f"  {hostname} ({ip}): FAILED — {e}")


def get_servers():
    """Login to local orchestrator and fetch all servers."""
    s = requests.Session()
    r = s.post("http://localhost:8000/api/auth/login", data={"username": "admin", "password": "admin"})
    if r.status_code != 200:
        print(f"  Orchestrator login failed. Is it running on localhost:8000?")
        return []
    s.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    return s.get("http://localhost:8000/api/admin/servers").json()


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 setup_sudo.py USERNAME")
        sys.exit(1)

    sudo_username = sys.argv[1]
    print(f"\n  Setting up sudo + /data rwx for: {sudo_username}\n")

    # Local machine
    run_local(sudo_username)

    # All servers from orchestrator
    servers = get_servers()
    if not servers:
        return

    # SSH creds — asked once
    ssh_user = input("  SSH service account username: ").strip()
    ssh_pass = getpass.getpass("  SSH password: ")

    for s in servers:
        run_remote(s["hostname"], s["ip_address"], sudo_username, ssh_user, ssh_pass)

    print(f"\n  Done. {len(servers)} servers configured.")


if __name__ == "__main__":
    main()
