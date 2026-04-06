#!/usr/bin/env python3
"""Setup passwordless sudo for a user on the local machine and all servers.

Adds a NOPASSWD sudoers entry on:
  1. The current (orchestrator) machine — via local sudo
  2. All servers registered in the orchestrator — via SSH (paramiko)

Usage:
    python setup_sudo.py --url http://orchestrator:8000
    python setup_sudo.py --url http://orchestrator:8000 --sudo-user DOMAIN\\user
    python setup_sudo.py --local-only --sudo-user myuser
"""

import argparse
import getpass
import json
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def safe_name(username):
    """Convert DOMAIN\\user or user@domain to a safe filename."""
    return username.replace("\\", "_").replace("@", "_").replace(" ", "_")


def sudo_file_content(username):
    return f"{username} ALL=(ALL) NOPASSWD:ALL"


# ---------------------------------------------------------------------------
# Local machine sudo setup
# ---------------------------------------------------------------------------

def setup_local_sudo(sudo_username):
    """Add passwordless sudo for a user on the current machine."""
    sname = safe_name(sudo_username)
    sudoers_path = f"/etc/sudoers.d/{sname}"
    content = sudo_file_content(sudo_username)

    print(f"\n{'='*60}")
    print(f"  LOCAL MACHINE — Setting up sudo for '{sudo_username}'")
    print(f"{'='*60}")

    # Check if we can sudo
    check = subprocess.run(["sudo", "-n", "true"], capture_output=True)
    if check.returncode != 0:
        print("  Current user does not have passwordless sudo.")
        print("  Enter password for sudo (on this machine):")
        local_pass = getpass.getpass("  sudo password: ")
        sudo_prefix = f"echo '{local_pass}' | sudo -S"
    else:
        sudo_prefix = "sudo"

    commands = [
        f"{sudo_prefix} bash -c \"echo '{content}' > {sudoers_path}\"",
        f"{sudo_prefix} chmod 440 {sudoers_path}",
        f"{sudo_prefix} visudo -cf {sudoers_path}",
        # Grant rwx on /data to the user
        f"{sudo_prefix} setfacl -R -m u:{sudo_username}:rwx /data",
        f"{sudo_prefix} setfacl -R -d -m u:{sudo_username}:rwx /data",
    ]

    for cmd in commands:
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
        if result.returncode != 0 and "password" not in (result.stderr or "").lower():
            print(f"  WARN: {result.stderr.strip()}")

    # Verify sudo
    result = subprocess.run(
        f"sudo -u {sudo_username} sudo -n whoami 2>&1",
        shell=True, capture_output=True, text=True,
    )
    if "root" in result.stdout:
        print(f"  OK — Passwordless sudo configured for '{sudo_username}' on local machine.")
        print(f"  OK — /data rwx granted to '{sudo_username}'.")
        return True
    else:
        print(f"  WARNING — Verification returned: {result.stdout.strip()}")
        print(f"  The sudoers file was written to {sudoers_path} — check manually.")
        return True


# ---------------------------------------------------------------------------
# Remote server sudo setup (via SSH)
# ---------------------------------------------------------------------------

def setup_remote_sudo(hostname, ip_address, sudo_username, ssh_user, ssh_pass):
    """Add passwordless sudo for a user on a remote server via SSH."""
    if paramiko is None:
        print(f"  SKIP {hostname} — paramiko not installed (pip install paramiko)")
        print(f"  Manual: ssh {ip_address} then run:")
        print(f"    sudo bash -c \"echo '{sudo_file_content(sudo_username)}' > /etc/sudoers.d/{safe_name(sudo_username)}\"")
        print(f"    sudo chmod 440 /etc/sudoers.d/{safe_name(sudo_username)}")
        return False

    print(f"\n  {hostname} ({ip_address})...")
    sname = safe_name(sudo_username)
    content = sudo_file_content(sudo_username)
    sudoers_path = f"/etc/sudoers.d/{sname}"
    SUDO_S = f"echo '{ssh_pass}' | sudo -S"

    try:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(ip_address, username=ssh_user, password=ssh_pass, timeout=30)

        commands = [
            f"{SUDO_S} bash -c \"echo '{content}' > {sudoers_path}\" 2>&1",
            f"{SUDO_S} chmod 440 {sudoers_path} 2>&1",
            f"{SUDO_S} visudo -cf {sudoers_path} 2>&1",
            # Grant rwx on /data to the user
            f"{SUDO_S} setfacl -R -m u:{sudo_username}:rwx /data 2>&1",
            f"{SUDO_S} setfacl -R -d -m u:{sudo_username}:rwx /data 2>&1",
        ]
        for cmd in commands:
            stdin, stdout, stderr = client.exec_command(cmd)
            out = stdout.read().decode().strip()
            err = stderr.read().decode().strip()
            if err and "password" not in err.lower():
                print(f"    WARN: {err}")

        # Verify
        stdin, stdout, stderr = client.exec_command(f"sudo -u {sudo_username} sudo -n whoami 2>&1")
        result = stdout.read().decode().strip()
        client.close()

        if "root" in result:
            print(f"    OK — sudo configured + /data rwx granted for '{sudo_username}'")
            return True
        else:
            print(f"    WARNING — Verification returned: {result}")
            return True
    except Exception as e:
        print(f"    ERROR: {e}")
        return False


# ---------------------------------------------------------------------------
# Orchestrator API
# ---------------------------------------------------------------------------

def login_and_get_servers(base_url, username, password):
    """Login to orchestrator and fetch all servers."""
    session = requests.Session()
    resp = session.post(
        f"{base_url.rstrip('/')}/api/auth/login",
        data={"username": username, "password": password},
    )
    if resp.status_code != 200:
        print(f"  Login failed: {resp.status_code} {resp.text[:200]}")
        sys.exit(1)

    token = resp.json().get("access_token")
    session.headers["Authorization"] = f"Bearer {token}"

    resp = session.get(f"{base_url.rstrip('/')}/api/admin/servers")
    if resp.status_code != 200:
        print(f"  Failed to fetch servers: {resp.status_code}")
        sys.exit(1)

    return resp.json()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Setup passwordless sudo on orchestrator + all servers")
    parser.add_argument("--url", default="http://localhost:8000", help="Orchestrator URL")
    parser.add_argument("--sudo-user", help="Username to grant sudo (prompted if not given)")
    parser.add_argument("--local-only", action="store_true", help="Only set up sudo on local machine")
    args = parser.parse_args()

    print(f"\n{'='*60}")
    print(f"  Passwordless Sudo Setup")
    print(f"{'='*60}")

    # Who gets sudo?
    sudo_username = args.sudo_user
    if not sudo_username:
        sudo_username = input("  Username to grant sudo (e.g. DOMAIN\\user or user@domain): ").strip()
    if not sudo_username:
        print("  No username provided. Exiting.")
        return

    print(f"\n  Will set up passwordless sudo for: {sudo_username}")
    print(f"  Safe filename: /etc/sudoers.d/{safe_name(sudo_username)}")

    # Step 1: Local machine
    setup_local_sudo(sudo_username)

    if args.local_only:
        print("\n  --local-only specified, skipping remote servers.")
        return

    # Step 2: Fetch servers from orchestrator
    print(f"\n{'='*60}")
    print(f"  REMOTE SERVERS — Fetching from orchestrator")
    print(f"{'='*60}")

    orch_user = input("  Orchestrator username [admin]: ").strip() or "admin"
    orch_pass = getpass.getpass("  Orchestrator password: ")

    servers = login_and_get_servers(args.url, orch_user, orch_pass)
    if not servers:
        print("  No servers found in orchestrator.")
        return

    print(f"\n  Found {len(servers)} servers:")
    print(f"  {'#':<4} {'Hostname':<25} {'IP':<18} {'Role'}")
    print(f"  {'-'*60}")
    for s in servers:
        print(f"  {s['id']:<4} {s['hostname']:<25} {s['ip_address']:<18} {s['role']}")

    # Get SSH credentials (service account — same for all servers)
    print(f"\n  SSH credentials (service account) for connecting to servers:")
    ssh_user = input("  SSH username: ").strip()
    ssh_pass = getpass.getpass("  SSH password: ")

    # Step 3: Setup sudo on each server
    print(f"\n{'='*60}")
    print(f"  Setting up sudo on {len(servers)} servers...")
    print(f"{'='*60}")

    ok_count = 0
    fail_count = 0
    for s in servers:
        success = setup_remote_sudo(
            s["hostname"], s["ip_address"],
            sudo_username, ssh_user, ssh_pass,
        )
        if success:
            ok_count += 1
        else:
            fail_count += 1

    # Summary
    print(f"\n{'='*60}")
    print(f"  SUMMARY")
    print(f"{'='*60}")
    print(f"  User:      {sudo_username}")
    print(f"  Local:     done")
    print(f"  Servers:   {ok_count} OK, {fail_count} failed (of {len(servers)})")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
