"""One-Click SFTP & Systemd Deployment Script from Windows PC to Raspberry Pi 5."""

from __future__ import annotations

import getpass
import os
import posixpath
import sys
import time
from pathlib import Path

import paramiko

PI_HOST = os.environ.get("GIVENERGY_PI_HOST", "")
PI_USER = os.environ.get("GIVENERGY_PI_USER", "")
PI_PASS = os.environ.get("GIVENERGY_PI_PASS", "")
REMOTE_ROOT = "/opt/givenergy-web"

LOCAL_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

def _collect_files_to_deploy() -> list[tuple[str, str]]:
    """Collect all package and static files under givenergy_web/ (excluding __pycache__/*.pyc)."""
    pkg_dir = LOCAL_ROOT / "givenergy_web"
    items: list[tuple[str, str]] = []
    for path in sorted(pkg_dir.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        rel = path.relative_to(LOCAL_ROOT).as_posix()
        items.append((rel, rel))
    return items


FILES_TO_DEPLOY = _collect_files_to_deploy()

SYSTEMD_UNIT_TEMPLATE = """[Unit]
Description=GivEnergy Local Control & Historic Telemetry Web Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Group={user}
WorkingDirectory={remote_root}
Environment="GIVENERGY_DB_PATH={remote_root}/data/givenergy_history.db"
Environment="GIVENERGY_DB_FLUSH_INTERVAL={flush_interval}"
{ambient_caps}ExecStart={remote_root}/.venv/bin/uvicorn givenergy_web.server:app --host 0.0.0.0 --port {port} --no-access-log
Restart=always
RestartSec=5
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
"""


def run_remote(
    ssh: paramiko.SSHClient, cmd: str, sudo: bool = False, password: str | None = None
) -> tuple[int, str, str]:
    pw = PI_PASS if password is None else password
    if sudo:
        escaped = cmd.replace("'", "'\"'\"'")
        full_cmd = f"sudo -S -p '' bash -c '{escaped}'"
        stdin, stdout, stderr = ssh.exec_command(full_cmd)
        stdin.write(pw + "\n")
        stdin.flush()
    else:
        stdin, stdout, stderr = ssh.exec_command(cmd)
    rc = stdout.channel.recv_exit_status()
    out = stdout.read().decode("utf-8", errors="replace").strip()
    err = stderr.read().decode("utf-8", errors="replace").strip()
    return rc, out, err


def sftp_mkdir_p(sftp: paramiko.SFTPClient, remote_dir: str) -> None:
    parts = remote_dir.strip("/").split("/")
    cur = ""
    for p in parts:
        cur = f"{cur}/{p}"
        try:
            sftp.stat(cur)
        except FileNotFoundError:
            sftp.mkdir(cur)


def main(
    pi_host: str | None = None,
    pi_user: str | None = None,
    pi_pass: str | None = None,
    log_cb=None,
    flush_interval: float = 60.0,
    wipe_existing_data: bool = False,
    port: int = 80,
    remote_root: str | None = None,
) -> int:
    host = pi_host or PI_HOST or input("Raspberry Pi IP / Hostname: ").strip()
    user = pi_user or PI_USER or input("Raspberry Pi SSH Username: ").strip()
    pw = (pi_pass if pi_pass is not None else PI_PASS) or getpass.getpass(f"SSH Password for {user}@{host}: ")
    log = log_cb or print
    target_port = int(port)
    target_root = (remote_root or REMOTE_ROOT).rstrip("/") or REMOTE_ROOT
    ambient_caps = "AmbientCapabilities=CAP_NET_BIND_SERVICE\n" if target_port < 1024 else ""

    log(f"=== Deploying GivEnergy Web Service to Raspberry Pi ({user}@{host}, port={target_port}, dir={target_root}) ===")
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(host, username=user, password=pw, timeout=10.0)

    try:
        # 1. Optionally wipe existing data/hardware config, then ensure directory structure
        if wipe_existing_data:
            log("Wiping existing telemetry history & saved hardware configuration...")
            run_remote(ssh, "systemctl stop givenergy-web.service || true", sudo=True, password=pw)
            run_remote(
                ssh,
                f"rm -f {target_root}/data/givenergy_history.db* {target_root}/data/property_config.json",
                sudo=True,
                password=pw,
            )
            log("  [Wiped] Existing telemetry database and saved property/hardware config removed.")

        run_remote(ssh, f"mkdir -p {target_root}/data && chown -R {user}:{user} {target_root}", sudo=True, password=pw)

        # 2. Upload application files via SFTP
        sftp = ssh.open_sftp()
        try:
            for local_rel, remote_rel in FILES_TO_DEPLOY:
                local_path = LOCAL_ROOT / local_rel
                remote_path = posixpath.join(target_root, remote_rel)
                remote_dir = posixpath.dirname(remote_path)
                sftp_mkdir_p(sftp, remote_dir)
                sftp.put(str(local_path), remote_path)
                log(f"  [Uploaded] {local_rel} -> {remote_path}")

            # Upload systemd unit file to /tmp and move into /etc/systemd/system
            tmp_unit = "/tmp/givenergy-web.service"
            with sftp.file(tmp_unit, "w") as f:
                f.write(
                    SYSTEMD_UNIT_TEMPLATE.format(
                        user=user,
                        remote_root=target_root,
                        flush_interval=flush_interval,
                        ambient_caps=ambient_caps,
                        port=target_port,
                    )
                )

            # Upload least-privilege sudoers rule for web UI Pi maintenance actions
            tmp_sudo = "/tmp/givenergy-web-ops"
            sudo_rule = (
                f"Defaults:{user} env_keep += \"DEBIAN_FRONTEND\"\n"
                f"{user} ALL=(root) NOPASSWD: "
                "/bin/systemctl reboot, /bin/systemctl poweroff, /bin/systemctl restart givenergy-web.service, "
                "/usr/bin/systemctl reboot, /usr/bin/systemctl poweroff, /usr/bin/systemctl restart givenergy-web.service, "
                "/sbin/reboot, /sbin/poweroff, /usr/sbin/reboot, /usr/sbin/poweroff, "
                "/usr/bin/apt-get update, /usr/bin/apt-get upgrade -y\n"
            )
            with sftp.file(tmp_sudo, "w") as f:
                f.write(sudo_rule)
        finally:
            sftp.close()

        # 3. Install & enable systemd service + sudoers rule
        log(f"\n=== Configuring & Starting givenergy-web.service on port {target_port} ===")
        rc, out, err = run_remote(
            ssh,
            "chown root:root /tmp/givenergy-web-ops && "
            "chmod 440 /tmp/givenergy-web-ops && "
            "visudo -cf /tmp/givenergy-web-ops && "
            "mv /tmp/givenergy-web-ops /etc/sudoers.d/givenergy-web-ops && "
            "mv /tmp/givenergy-web.service /etc/systemd/system/givenergy-web.service && "
            "chmod 644 /etc/systemd/system/givenergy-web.service && "
            "systemctl daemon-reload && "
            "systemctl enable givenergy-web.service && "
            "systemctl restart givenergy-web.service",
            sudo=True,
            password=pw,
        )
        if rc != 0:
            log(f"Systemd setup failed (rc={rc}): {err}")
            return 1

        # 4. Wait a few seconds for first Modbus poll & verify service status
        log("Waiting 6 seconds for initial hardware poll on the Pi...")
        time.sleep(6)

        rc, out, err = run_remote(ssh, "systemctl is-active givenergy-web.service")
        log(f"Service status: {out}")

        api_base = "http://127.0.0.1" if target_port == 80 else f"http://127.0.0.1:{target_port}"
        rc, out, err = run_remote(
            ssh,
            f"curl -s {api_base}/api/snapshot | head -c 400",
        )
        log(f"Live API verification preview:\n{out}...\n")
        log("=== Deployment Complete! Click Next to view your links and open the site. ===")
        return 0
    finally:
        ssh.close()


if __name__ == "__main__":
    sys.exit(main())
