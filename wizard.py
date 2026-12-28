"""Windows Deployment Wizard for GivEnergy Local Control & Telemetry (Raspberry Pi)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import paramiko
from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QIntValidator
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QWizard,
    QWizardPage,
)

import deploy_to_pi
import deploy_windows
import setup_pi
import uninstall_pi
import windows_service
from givenergy_web import __version__ as APP_VERSION
from givenergy_web.tariffs import (
    UK_GSP_REGIONS,
    UK_TARIFF_PRESETS,
    fetch_octopus_product_summary,
    fetch_octopus_products,
    lookup_gsp_by_postcode,
)

# Official Raspberry Pi Foundation MAC OUI prefixes
RPI_MAC_PREFIXES = (
    "b8-27-eb",
    "dc-a6-32",
    "e4-5f-01",
    "d8-3a-dd",
    "2c-cf-67",
    "88-a2-9e",
    "80-69-1a",
)

WIZARD_STYLESHEET = """
QWizard, QWizardPage, QWidget {
    background-color: #0B101B;
    color: #F1F5F9;
    font-family: 'Segoe UI', sans-serif;
    font-size: 13px;
}
QLabel, QCheckBox, QRadioButton {
    background-color: transparent;
}
QGroupBox {
    background-color: #111827;
    border: 1px solid #1F2A40;
    border-radius: 8px;
    margin-top: 4px;
    padding: 28px 12px 12px 12px;
    font-weight: 700;
    color: #93C5FD;
}
QGroupBox::title {
    subcontrol-origin: padding;
    subcontrol-position: top left;
    left: 14px;
    top: 8px;
    padding: 0px;
    background-color: transparent;
}
QGroupBox:disabled {
    background-color: #0D1320;
    border-color: #162033;
    color: #475569;
}
QLabel:disabled {
    color: #475569;
}
QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox {
    background-color: #090D16;
    color: #F8FAFC;
    border: 1px solid #2E3F5E;
    border-radius: 6px;
    padding: 5px 10px;
    min-height: 22px;
    font-size: 13px;
}
QLineEdit:disabled, QComboBox:disabled, QDoubleSpinBox:disabled, QSpinBox:disabled {
    background-color: #0D1320;
    color: #475569;
    border-color: #1E293B;
}
QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, QSpinBox:focus {
    border-color: #3B82F6;
}
QPushButton {
    background-color: #192234;
    color: #F1F5F9;
    border: 1px solid #2E3F5E;
    border-radius: 6px;
    padding: 7px 14px;
    font-weight: 600;
}
QPushButton:disabled {
    background-color: #0D1320;
    color: #475569;
    border-color: #1E293B;
}
QPushButton:hover {
    background-color: #24314A;
    border-color: #47608A;
}
QPushButton#primaryBtn {
    background-color: #1D4ED8;
    border-color: #3B82F6;
    color: #FFFFFF;
}
QPushButton#primaryBtn:hover {
    background-color: #2563EB;
}
QPushButton#successBtn {
    background-color: #065F46;
    border-color: #10B981;
    color: #ECFDF5;
}
QPushButton#successBtn:hover {
    background-color: #047857;
}
QTableWidget {
    background-color: #090D16;
    border: 1px solid #1F2A40;
    border-radius: 6px;
    gridline-color: #1F2A40;
    selection-background-color: #1E3A8A;
}
QHeaderView::section {
    background-color: #162033;
    color: #94A3B8;
    padding: 6px;
    border: none;
    border-bottom: 1px solid #2E3F5E;
    font-weight: 700;
}
QTextEdit {
    background-color: #080B12;
    color: #CBD5E1;
    border: 1px solid #1F2A40;
    border-radius: 6px;
    font-family: 'Cascadia Code', Consolas, monospace;
    font-size: 12px;
}
QProgressBar {
    background-color: #090D16;
    border: 1px solid #1F2A40;
    border-radius: 6px;
    text-align: center;
    height: 20px;
}
QProgressBar::chunk {
    background-color: #10B981;
    border-radius: 5px;
}
"""


def _detect_pc_ipv4() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.0.1", 80))
        return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "192.168.0.1"
    finally:
        s.close()


def _parse_windows_arp() -> dict[str, str]:
    """Return {ip: mac} from Windows `arp -a` output."""
    mapping: dict[str, str] = {}
    try:
        out = subprocess.check_output(
            ["arp", "-a"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for line in out.splitlines():
            m = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})", line)
            if m:
                mapping[m.group(1)] = m.group(2).lower()
    except Exception:
        pass
    return mapping


async def _probe_tcp(ip: str, port: int, sem: asyncio.Semaphore, timeout: float = 0.35) -> bool:
    async with sem:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=timeout)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            return False


CANDIDATE_ALT_PORTS = (8081, 8082, 8000, 8080, 5000, 8888, 9000)


def _suggest_free_port(host: str, candidates: tuple[int, ...] = CANDIDATE_ALT_PORTS, timeout: float = 0.25) -> int:
    """Return the first candidate TCP port that does not appear to accept connections on host."""
    for port in candidates:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            if s.connect_ex((host, port)) != 0:
                return port
        except OSError:
            return port
        finally:
            s.close()
    return candidates[0]


def _parse_semver(ver: str | None) -> tuple[int, ...]:
    if not ver:
        return (0, 0, 0)
    parts = re.findall(r"\d+", ver)
    return tuple(int(p) for p in parts[:3]) if parts else (0, 0, 0)


def _probe_givenergy_stats(ip: str, ports: list[int], timeout: float = 0.6) -> tuple[int | None, dict | None]:
    """Return (port, stats_json) for the first port on ip serving GivEnergy /api/system/stats."""
    for port in ports:
        base = f"http://{ip}" if port == 80 else f"http://{ip}:{port}"
        try:
            with urllib.request.urlopen(f"{base}/api/system/stats", timeout=timeout) as resp:
                if resp.status == 200:
                    js = json.loads(resp.read().decode("utf-8"))
                    if isinstance(js, dict) and "hardware_model" in js:
                        return port, js
        except Exception:
            pass
    return None, None


async def _scan_lan_for_pis() -> tuple[str, list[dict]]:
    local_ip = _detect_pc_ipv4()
    net = ipaddress.ip_network(f"{local_ip}/24", strict=False)
    hosts = [str(ip) for ip in net.hosts()][:254]
    sem = asyncio.Semaphore(90)

    ssh_tasks = [_probe_tcp(ip, 22, sem) for ip in hosts]
    http_tasks = [_probe_tcp(ip, 80, sem) for ip in hosts]
    ssh_res, http_res = await asyncio.gather(asyncio.gather(*ssh_tasks), asyncio.gather(*http_tasks))

    arp_map = _parse_windows_arp()
    try:
        saved_cfg = _load_wizard_config()
    except Exception:
        saved_cfg = {}
    candidates: list[dict] = []

    for ip, has_ssh, has_http in zip(hosts, ssh_res, http_res):
        mac = arp_map.get(ip, "")
        is_rpi_mac = any(mac.startswith(prefix) for prefix in RPI_MAC_PREFIXES)
        if not (has_ssh or is_rpi_mac):
            continue

        info_str = ""
        is_givenergy = False
        givenergy_port: int | None = None
        installed_version = ""
        upgrade_needed = False

        # Build prioritized port list: 80 (if open), any saved custom port for this host, then common alt ports
        ports_to_check: list[int] = []
        if has_http:
            ports_to_check.append(80)
        try:
            host_creds = _get_saved_host_creds(saved_cfg, ip)
            saved_port = int(host_creds.get("http_port") or 0)
            if saved_port and saved_port not in ports_to_check:
                ports_to_check.append(saved_port)
        except Exception:
            pass
        for alt_p in CANDIDATE_ALT_PORTS:
            if alt_p not in ports_to_check:
                ports_to_check.append(alt_p)

        # Fast TCP check on non-80 ports before HTTP request to keep scan snappy
        open_alt = await asyncio.gather(
            *[_probe_tcp(ip, p, sem, timeout=0.25) for p in ports_to_check if p != 80]
        )
        http_candidates: list[int] = ([80] if has_http else []) + [
            p for p, is_open in zip([p for p in ports_to_check if p != 80], open_alt) if is_open
        ]
        found_port, stats_js = _probe_givenergy_stats(ip, http_candidates)
        if found_port is not None and stats_js is not None:
            is_givenergy = True
            givenergy_port = found_port
            installed_version = str(stats_js.get("app_version") or "").strip()
            info_str = f"{stats_js.get('hostname', 'pi')} ({stats_js.get('hardware_model', 'Raspberry Pi')})"

        if not info_str:
            try:
                hostname = socket.gethostbyaddr(ip)[0]
                info_str = f"{hostname} (Raspberry Pi)" if is_rpi_mac else hostname
            except Exception:
                info_str = "Raspberry Pi (MAC match)" if is_rpi_mac else "SSH Host"

        if is_givenergy:
            port_tag = "" if (givenergy_port is None or givenergy_port == 80) else f", :{givenergy_port}"
            if not installed_version:
                upgrade_needed = True
                status = f"Installed: < 1.0.0{port_tag} (Upgrade to v{APP_VERSION} recommended)"
            elif _parse_semver(installed_version) < _parse_semver(APP_VERSION):
                upgrade_needed = True
                status = f"Installed: v{installed_version}{port_tag} (Upgrade to v{APP_VERSION} available)"
            else:
                status = f"Up to date (v{installed_version}{port_tag})"
        else:
            status = "Ready for Setup (SSH)" if has_ssh else "Pi Detected (No SSH)"
        candidates.append(
            {
                "ip": ip,
                "mac": mac or "—",
                "is_rpi": is_rpi_mac or is_givenergy,
                "has_ssh": has_ssh,
                "has_http": has_http,
                "is_givenergy": is_givenergy,
                "givenergy_port": givenergy_port,
                "installed_version": installed_version,
                "upgrade_needed": upgrade_needed,
                "info": info_str,
                "status": status,
            }
        )

    # Sort: GivEnergy / RPi MAC matches first, then by IP
    candidates.sort(key=lambda c: (not c["is_rpi"], not c["has_ssh"], ipaddress.IPv4Address(c["ip"])))
    return str(net), candidates


class NetworkScanWorker(QThread):
    finished_scan = Signal(str, list)
    failed_scan = Signal(str)

    def run(self) -> None:
        try:
            subnet, results = asyncio.run(_scan_lan_for_pis())
            self.finished_scan.emit(subnet, results)
        except Exception as exc:
            self.failed_scan.emit(str(exc))


class DeployWorker(QThread):
    log_line = Signal(str)
    progress = Signal(int)
    tailscale_url = Signal(str)
    finished_deploy = Signal(bool, str, str, str)  # ok, local_url, ts_ip, ts_dns

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        install_tailscale: bool,
        tailscale_authkey: str,
        storage_mode: str = "sd",
        wipe_existing_data: bool = False,
        tariff_config_dict: dict | None = None,
        solar_forecast_config_dict: dict | None = None,
        port: int = 80,
        remote_root: str = "",
        skip_os_tuning: bool = False,
    ) -> None:
        super().__init__()
        self.host = host
        self.user = user
        self.password = password
        self.install_tailscale = install_tailscale
        self.tailscale_authkey = tailscale_authkey
        self.storage_mode = storage_mode
        self.wipe_existing_data = wipe_existing_data
        self.tariff_config_dict = tariff_config_dict
        self.solar_forecast_config_dict = solar_forecast_config_dict
        self.port = int(port) if port else 80
        self.remote_root = (remote_root or deploy_to_pi.REMOTE_ROOT).strip().rstrip("/") or deploy_to_pi.REMOTE_ROOT
        self.skip_os_tuning = bool(skip_os_tuning)

    def _run_remote(self, ssh: paramiko.SSHClient, cmd: str, sudo: bool = False) -> tuple[int, str, str]:
        return deploy_to_pi.run_remote(ssh, cmd, sudo=sudo, password=self.password)

    def run(self) -> None:
        ts_ip = ""
        ts_dns = ""
        try:
            self.log_line.emit(f"Connecting via SSH to {self.user}@{self.host}...")
            self.progress.emit(10)

            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(self.host, username=self.user, password=self.password, timeout=15.0)

            try:
                # 1. Storage & Filesystem Optimization
                is_ssd = self.storage_mode == "ssd"
                flush_interval = 15.0 if is_ssd else 60.0
                if self.skip_os_tuning:
                    self.log_line.emit(
                        f"\n[1/4] Shared-host mode: leaving journald, /etc/fstab, and fstrim.timer untouched "
                        f"(DB flush interval: {int(flush_interval)}s)."
                    )
                else:
                    if is_ssd:
                        self.log_line.emit("\n[1/4] Optimizing filesystem & logging for NVMe / USB SSD...")
                        journal_conf = "[Journal]\nStorage=persistent\nCompress=yes\nSystemMaxUse=128M\n"
                        conf_name = "ssdlog.conf"
                        other_conf = "ramlog.conf"
                    else:
                        self.log_line.emit("\n[1/4] Optimizing filesystem & logging for MicroSD Card (wear-protection)...")
                        journal_conf = setup_pi.RAMLOG_CONF
                        conf_name = "ramlog.conf"
                        other_conf = "ssdlog.conf"

                    sftp = ssh.open_sftp()
                    try:
                        with sftp.file(f"/tmp/{conf_name}", "w") as f:
                            f.write(journal_conf)
                    finally:
                        sftp.close()

                    fs_cmds = (
                        f"mkdir -p /etc/systemd/journald.conf.d && "
                        f"rm -f /etc/systemd/journald.conf.d/{other_conf} && "
                        f"mv /tmp/{conf_name} /etc/systemd/journald.conf.d/{conf_name} && "
                        f"chmod 644 /etc/systemd/journald.conf.d/{conf_name} && "
                        f"systemctl restart systemd-journald && "
                        f"mount -o remount,noatime / 2>/dev/null || true; "
                        f"python3 -c \"from pathlib import Path; p=Path('/etc/fstab'); "
                        f"lines=p.read_text().splitlines(); "
                        f"out=[]; "
                        f"exec('for l in lines:\\n parts=l.split()\\n if len(parts)>=4 and parts[1]==\\\"/\\\" and \\\"noatime\\\" not in parts[3]:\\n  parts[3]+=\\\",noatime\\\"; l=\\\" \\\\t\\\".join(parts)\\n out.append(l)'); "
                        f"p.write_text('\\\\n'.join(out)+'\\\\n')\""
                    )
                    if is_ssd:
                        fs_cmds += " && systemctl enable --now fstrim.timer 2>/dev/null || true"

                    rc, _, err = self._run_remote(ssh, fs_cmds, sudo=True)
                    if rc != 0:
                        raise RuntimeError(f"Filesystem setup failed: {err}")
                    if is_ssd:
                        self.log_line.emit("  [OK] SSD mode: persistent 128M journald, fstrim.timer, noatime, 15s DB flushes.")
                    else:
                        self.log_line.emit("  [OK] MicroSD mode: volatile 32M RAM journald, noatime, 60s DB batching.")
                self.progress.emit(25)

                # 2. System prerequisites & Python venv
                self.log_line.emit("\n[2/4] Ensuring Python 3 venv & installing GivEnergy dependencies...")
                rc, _, _ = self._run_remote(ssh, "which curl >/dev/null 2>&1 && python3 -m venv --help >/dev/null 2>&1")
                if rc != 0:
                    self.log_line.emit("  Installing curl and python3-venv via apt-get...")
                    rc, _, err = self._run_remote(
                        ssh,
                        "DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
                        "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl python3-venv",
                        sudo=True,
                    )
                    if rc != 0:
                        raise RuntimeError(f"apt-get failed: {err}")

                rc, _, err = self._run_remote(
                    ssh,
                    f"mkdir -p {self.remote_root}/data && "
                    f"chown -R {self.user}:{self.user} {self.remote_root}",
                    sudo=True,
                )
                if rc != 0:
                    raise RuntimeError(f"Directory creation failed: {err}")

                rc, _, _ = self._run_remote(ssh, f"test -x {self.remote_root}/.venv/bin/python")
                if rc != 0:
                    self.log_line.emit(f"  Creating virtual environment at {self.remote_root}/.venv ...")
                    rc, _, err = self._run_remote(ssh, f"python3 -m venv {self.remote_root}/.venv")
                    if rc != 0:
                        raise RuntimeError(f"venv creation failed: {err}")

                pkg_str = " ".join(f'"{p}"' for p in setup_pi.PI_PACKAGES)
                self.log_line.emit(f"  Installing/updating: {', '.join(setup_pi.PI_PACKAGES)} ...")
                rc, _, err = self._run_remote(
                    ssh, f"{self.remote_root}/.venv/bin/python -m pip install -q --upgrade {pkg_str}"
                )
                if rc != 0:
                    raise RuntimeError(f"pip install failed: {err}")
                self.log_line.emit("  [OK] Python virtual environment ready.")
                self.progress.emit(55)

                # 3. Tailscale
                if self.install_tailscale:
                    self.log_line.emit("\n[3/4] Installing & configuring Tailscale for remote access...")
                    rc, _, _ = self._run_remote(ssh, "which tailscale >/dev/null 2>&1")
                    if rc != 0:
                        self.log_line.emit("  Downloading & installing Tailscale...")
                        rc, _, err = self._run_remote(
                            ssh, "curl -fsSL https://tailscale.com/install.sh | sh", sudo=True
                        )
                        if rc != 0:
                            raise RuntimeError(f"Tailscale install failed: {err}")
                    self._run_remote(ssh, "systemctl enable --now tailscaled", sudo=True)

                    state, ts_ip, ts_dns = setup_pi.get_tailscale_info(ssh)
                    if state == "Running" and ts_ip:
                        self.log_line.emit(f"  [OK] Tailscale already connected: {ts_ip} ({ts_dns})")
                        ok_f, f_url, f_err = setup_pi.enable_tailscale_funnel(
                            ssh, local_port=self.port, password=self.password
                        )
                        if ok_f:
                            self.log_line.emit(f"  [OK] Tailscale Funnel enabled: {f_url or 'https://' + ts_dns}")
                        else:
                            self.log_line.emit(f"  [WARN] Tailscale Funnel not enabled: {f_err}")
                    elif self.tailscale_authkey:
                        self.log_line.emit("  Authenticating Tailscale with Auth Key...")
                        rc, out, err = self._run_remote(
                            ssh, f"tailscale up --authkey={self.tailscale_authkey}", sudo=True
                        )
                        if rc != 0:
                            raise RuntimeError(f"tailscale up failed: {err or out}")
                        _, ts_ip, ts_dns = setup_pi.get_tailscale_info(ssh)
                        self.log_line.emit(f"  [OK] Tailscale connected: {ts_ip} ({ts_dns})")
                        ok_f, f_url, f_err = setup_pi.enable_tailscale_funnel(
                            ssh, local_port=self.port, password=self.password
                        )
                        if ok_f:
                            self.log_line.emit(f"  [OK] Tailscale Funnel enabled: {f_url or 'https://' + ts_dns}")
                        else:
                            self.log_line.emit(f"  [WARN] Tailscale Funnel not enabled: {f_err}")
                    else:
                        self.log_line.emit("  Starting Tailscale browser authentication...")
                        self._run_remote(
                            ssh,
                            "systemctl stop givenergy-ts-up 2>/dev/null || true; "
                            "rm -f /tmp/ts_up.log && "
                            "systemd-run --unit=givenergy-ts-up --collect "
                            "-p StandardOutput=file:/tmp/ts_up.log -p StandardError=inherit "
                            "/usr/bin/tailscale up",
                            sudo=True,
                        )
                        auth_url = ""
                        for _ in range(15):
                            time.sleep(1)
                            _, log_txt, _ = self._run_remote(
                                ssh, "cat /tmp/ts_up.log 2>/dev/null || true; tailscale status 2>&1 || true"
                            )
                            m = re.search(r"https://login\.tailscale\.com/\S+", log_txt)
                            if m:
                                auth_url = m.group(0)
                                break
                            state, ts_ip, ts_dns = setup_pi.get_tailscale_info(ssh)
                            if state == "Running" and ts_ip:
                                break
                        if auth_url:
                            self.log_line.emit(f"  [ACTION] Tailscale Login URL: {auth_url}")
                            self.tailscale_url.emit(auth_url)
                else:
                    self.log_line.emit("\n[3/4] Skipping Tailscale installation (unchecked).")
                self.progress.emit(75)
            finally:
                ssh.close()

            # 4. Deploy application & systemd unit
            self.log_line.emit(
                f"\n[4/4] Uploading GivEnergy Web Service to {self.remote_root} & starting systemd service on port {self.port}..."
            )
            rc = deploy_to_pi.main(
                pi_host=self.host,
                pi_user=self.user,
                pi_pass=self.password,
                log_cb=self.log_line.emit,
                flush_interval=flush_interval,
                wipe_existing_data=self.wipe_existing_data,
                port=self.port,
                remote_root=self.remote_root,
            )
            if rc != 0:
                raise RuntimeError("Application deployment returned non-zero exit code.")

            if self.tariff_config_dict or self.solar_forecast_config_dict:
                ssh_t = paramiko.SSHClient()
                ssh_t.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                try:
                    ssh_t.connect(self.host, username=self.user, password=self.password, timeout=8.0)
                    sftp = ssh_t.open_sftp()
                    if self.tariff_config_dict:
                        self.log_line.emit("  Uploading pre-configured UK energy tariff settings...")
                        remote_tariff_path = f"{self.remote_root}/data/tariff_config.json"
                        with sftp.open(remote_tariff_path, "w") as f:
                            f.write(json.dumps(self.tariff_config_dict, indent=2))
                    if self.solar_forecast_config_dict:
                        self.log_line.emit("  Uploading pre-configured Open-Meteo solar forecast settings...")
                        remote_sf_path = f"{self.remote_root}/data/solar_forecast_config.json"
                        with sftp.open(remote_sf_path, "w") as f:
                            f.write(json.dumps(self.solar_forecast_config_dict, indent=2))
                    sftp.close()
                    self._run_remote(ssh_t, "systemctl restart givenergy-web", sudo=True)
                    self.log_line.emit("  [OK] Pre-configured settings saved and service restarted.")
                finally:
                    ssh_t.close()

            # Re-check Tailscale IP in case user clicked the login link during step 4
            if self.install_tailscale and not ts_ip:
                try:
                    ssh2 = paramiko.SSHClient()
                    ssh2.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                    ssh2.connect(self.host, username=self.user, password=self.password, timeout=6.0)
                    _, ts_ip, ts_dns = setup_pi.get_tailscale_info(ssh2)
                    if ts_ip:
                        ok_f, f_url, f_err = setup_pi.enable_tailscale_funnel(
                            ssh2, local_port=self.port, password=self.password
                        )
                        if ok_f:
                            self.log_line.emit(f"  [OK] Tailscale Funnel enabled: {f_url or 'https://' + ts_dns}")
                    ssh2.close()
                except Exception:
                    pass

            self.progress.emit(100)
            local_url = f"http://{self.host}" if self.port == 80 else f"http://{self.host}:{self.port}"
            self.finished_deploy.emit(True, local_url, ts_ip, ts_dns)
        except Exception as exc:
            self.log_line.emit(f"\n[ERROR] {exc}")
            self.finished_deploy.emit(False, "", "", "")


def _find_rpi_imager() -> str | None:
    """Detect Raspberry Pi Imager executable on this Windows PC."""
    which = shutil.which("rpi-imager") or shutil.which("rpi-imager.exe")
    if which:
        return which

    roots = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
    ]
    rel_paths = [
        Path("Raspberry Pi Ltd") / "Imager" / "rpi-imager.exe",
        Path("Raspberry Pi Imager") / "rpi-imager.exe",
    ]
    for root in roots:
        for rel in rel_paths:
            candidate = root / rel
            if candidate.is_file():
                return str(candidate)

    # Fallback: check Windows Uninstall registry keys
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for subkey in (
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        for i in range(winreg.QueryInfoKey(key)[0]):
                            sub_name = winreg.EnumKey(key, i)
                            with winreg.OpenKey(key, sub_name) as app_key:
                                try:
                                    name, _ = winreg.QueryValueEx(app_key, "DisplayName")
                                    if "Raspberry Pi Imager" in str(name):
                                        loc, _ = winreg.QueryValueEx(app_key, "InstallLocation")
                                        exe = Path(str(loc).strip('"')) / "rpi-imager.exe"
                                        if exe.is_file():
                                            return str(exe)
                                except OSError:
                                    continue
                except OSError:
                    continue
    except Exception:
        pass
    return None


PAGE_PLATFORM = 0
PAGE_PI_PREP = 1
PAGE_LINUX_PREP = 2
PAGE_WIN_PREP = 3
PAGE_DISCOVER = 4
PAGE_TARIFF = 5
PAGE_SOLAR = 6
PAGE_CREDS = 7
PAGE_DEPLOY = 8
PAGE_FINISH = 9


class TargetPlatformPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 1: Select Target Operating System")
        self.setSubTitle("Choose whether you are deploying to a Raspberry Pi, a Linux host, or this Windows PC.")

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        grp_os = QGroupBox("Target Platform")
        os_layout = QVBoxLayout(grp_os)
        os_layout.setSpacing(8)

        self.radio_pi = QRadioButton("🍓 Raspberry Pi (Raspberry Pi OS Lite)")
        self.radio_pi.setStyleSheet("font-size: 14px; font-weight: 600;")
        lbl_pi_desc = QLabel(
            "Best for dedicated 24/7 low-power monitoring. Includes Raspberry Pi Imager guide and "
            "optional MicroSD wear-protection (60s RAM-batched SQLite writes + volatile RAM logs)."
        )
        lbl_pi_desc.setWordWrap(True)
        lbl_pi_desc.setStyleSheet("color: #94A3B8; margin-left: 24px;")

        self.radio_linux = QRadioButton("🐧 Linux PC / Server / VM (Ubuntu / Debian)")
        self.radio_linux.setStyleSheet("font-size: 14px; font-weight: 600;")
        lbl_linux_desc = QLabel(
            "Best if you already run an always-on Ubuntu/Debian Mini-PC, home server, or Proxmox VM. "
            "Requires OpenSSH Server and defaults to SSD/NVMe storage tuning (15s SQLite flush)."
        )
        lbl_linux_desc.setWordWrap(True)
        lbl_linux_desc.setStyleSheet("color: #94A3B8; margin-left: 24px;")

        self.radio_windows = QRadioButton("🪟 This Windows PC (Local Windows Service)")
        self.radio_windows.setStyleSheet("font-size: 14px; font-weight: 600;")
        lbl_win_desc = QLabel(
            "Installs directly on this Windows machine as an automatic background Windows Service, "
            "with IIS/port selection, Windows Firewall rule, and Uninstall support in Windows Settings."
        )
        lbl_win_desc.setWordWrap(True)
        lbl_win_desc.setStyleSheet("color: #94A3B8; margin-left: 24px;")

        self.btn_group = QButtonGroup(self)
        self.btn_group.addButton(self.radio_pi)
        self.btn_group.addButton(self.radio_linux)
        self.btn_group.addButton(self.radio_windows)
        self.radio_pi.setChecked(True)
        self.radio_pi.toggled.connect(self._sync_choice)
        self.radio_linux.toggled.connect(self._sync_choice)
        self.radio_windows.toggled.connect(self._sync_choice)

        os_layout.addWidget(self.radio_pi)
        os_layout.addWidget(lbl_pi_desc)
        os_layout.addSpacing(2)
        os_layout.addWidget(self.radio_linux)
        os_layout.addWidget(lbl_linux_desc)
        os_layout.addSpacing(2)
        os_layout.addWidget(self.radio_windows)
        os_layout.addWidget(lbl_win_desc)
        layout.addWidget(grp_os)

        grp_guide = QGroupBox("Optimal Setup Guide (Power Efficiency, Storage && Reliability)")
        guide_layout = QVBoxLayout(grp_guide)
        lbl_guide = QLabel(
            "• <b>Power Efficiency:</b> A <b>Raspberry Pi 4/5</b> draws ~3–7 W idle (~25–60 kWh/yr), making it ideal "
            "as a dedicated 24/7 appliance. An existing <b>Ubuntu/Debian or Windows Mini-PC/Server</b> draws ~10–35 W+ "
            "idle, which is optimal when consolidating onto hardware already running 24/7.<br><br>"
            "• <b>Storage Longevity:</b> For a Pi on a <b>MicroSD card</b>, keep Wear-Protection mode enabled (60s "
            "RAM-batched DB flushes + volatile RAM logs). On an <b>NVMe/USB SSD</b>, Linux server, or Windows PC, "
            "15s DB flushes and rotating/compressed disk logs are used.<br><br>"
            "• <b>Reliability:</b> Use wired <b>Ethernet</b> over Wi-Fi where possible for uninterrupted Modbus TCP "
            "polling (ports <code>8899</code> &amp; <code>502</code>), and disable OS sleep/hibernate on desktop PCs."
        )
        lbl_guide.setWordWrap(True)
        guide_layout.addWidget(lbl_guide)
        layout.addWidget(grp_guide)
        layout.addStretch()

    def _sync_choice(self) -> None:
        if self.wizard() is not None:
            if self.radio_windows.isChecked():
                self.wizard().setProperty("target_os", "windows")
            elif self.radio_linux.isChecked():
                self.wizard().setProperty("target_os", "linux")
            else:
                self.wizard().setProperty("target_os", "pi")

    def initializePage(self) -> None:
        self._sync_choice()

    def nextId(self) -> int:
        if self.radio_windows.isChecked():
            return PAGE_WIN_PREP
        if self.radio_linux.isChecked():
            return PAGE_LINUX_PREP
        return PAGE_PI_PREP


class LinuxPrepPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 2: Prepare Linux Host (OpenSSH Prerequisite)")
        self.setSubTitle("Ensure OpenSSH Server is installed and running on your Ubuntu / Debian machine.")

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        grp_ssh = QGroupBox("1. Install && Enable OpenSSH Server (Required)")
        ssh_layout = QVBoxLayout(grp_ssh)
        lbl_ssh = QLabel(
            "The installer connects over SSH (port <code>22</code>) to deploy the service. "
            "On Ubuntu/Debian desktop or minimal installs, OpenSSH Server is not always installed by default.<br><br>"
            "Run these commands on your Linux host before clicking <b>Next</b>:"
        )
        lbl_ssh.setWordWrap(True)
        txt_cmds = QTextEdit()
        txt_cmds.setReadOnly(True)
        txt_cmds.setMaximumHeight(115)
        txt_cmds.setPlainText(
            "sudo apt update && sudo apt install -y openssh-server\n"
            "sudo systemctl enable --now ssh\n"
            "# If UFW firewall is active:\n"
            "sudo ufw allow ssh"
        )
        ssh_layout.addWidget(lbl_ssh)
        ssh_layout.addWidget(txt_cmds)
        layout.addWidget(grp_ssh)

        grp_tips = QGroupBox("2. Recommended Linux Host Settings")
        tips_layout = QVBoxLayout(grp_tips)
        lbl_tips = QLabel(
            "• <b>Disable Sleep / Suspend:</b> If running Ubuntu Desktop, set Power Mode to <i>Never Suspend</i> "
            "so 24/7 Modbus polling and EV solar charging are never paused.<br>"
            "• <b>Port 80 Availability:</b> Ensure Apache/Nginx is not already bound to port <code>80</code>.<br>"
            "• <b>User Permissions:</b> Use an account with <code>sudo</code> privileges for service setup."
        )
        lbl_tips.setWordWrap(True)
        tips_layout.addWidget(lbl_tips)
        layout.addWidget(grp_tips)
        layout.addStretch()

    def nextId(self) -> int:
        return PAGE_DISCOVER


class WindowsPrepPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 2: Windows Prerequisites & Service Port")
        self.setSubTitle("Review Windows Service prerequisites and choose how port 80 / IIS should be handled.")
        self._iis_info: dict[str, bool] = {"iis_installed": False, "iis_running": False, "port_80_in_use": False}

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        grp_prereq = QGroupBox("1. Windows Prerequisites")
        prereq_layout = QVBoxLayout(grp_prereq)
        self.lbl_prereq = QLabel(
            "• <b>Administrator Privileges:</b> Required to register the Windows Service, configure Windows Firewall, "
            "and optionally stop/disable IIS.<br>"
            "• <b>Power &amp; Sleep Settings:</b> Set Windows Sleep/Hibernate to <i>Never</i> on always-on PCs so "
            "24/7 Modbus polling and EV solar charging are never interrupted.<br>"
            "• <b>Service &amp; Uninstall:</b> Installs to <code>C:\\Program Files\\GivEnergy Local Control</code>, "
            "stores data in <code>%ProgramData%\\GivEnergyLocalControl</code>, and registers in "
            "<b>Windows Settings → Apps → Installed apps</b>."
        )
        self.lbl_prereq.setWordWrap(True)
        prereq_layout.addWidget(self.lbl_prereq)

        admin_row = QHBoxLayout()
        self.lbl_admin_status = QLabel("")
        self.btn_elevate = QPushButton("🛡 Restart Installer as Administrator")
        self.btn_elevate.setObjectName("primaryBtn")
        self.btn_elevate.clicked.connect(self._relaunch_elevated)
        admin_row.addWidget(self.lbl_admin_status, 1)
        admin_row.addWidget(self.btn_elevate)
        prereq_layout.addLayout(admin_row)
        layout.addWidget(grp_prereq)

        grp_port = QGroupBox("2. IIS && HTTP Port Selection")
        port_layout = QVBoxLayout(grp_port)
        self.lbl_iis_status = QLabel("Checking port 80 and IIS (W3SVC)...")
        self.lbl_iis_status.setWordWrap(True)
        port_layout.addWidget(self.lbl_iis_status)

        self.radio_port80 = QRadioButton("Use port 80 (default HTTP)")
        self.radio_custom_port = QRadioButton("Use a custom HTTP port:")
        self.spn_port = QSpinBox()
        self.spn_port.setRange(1, 65535)
        self.spn_port.setValue(8080)
        self.spn_port.setFixedWidth(100)
        self.radio_custom_port.toggled.connect(self.spn_port.setEnabled)

        self.port_group = QButtonGroup(self)
        self.port_group.addButton(self.radio_port80)
        self.port_group.addButton(self.radio_custom_port)

        custom_row = QHBoxLayout()
        custom_row.addWidget(self.radio_custom_port)
        custom_row.addWidget(self.spn_port)
        custom_row.addStretch()

        port_layout.addWidget(self.radio_port80)
        port_layout.addLayout(custom_row)
        layout.addWidget(grp_port)

        grp_opts = QGroupBox("3. Firewall && Data Options")
        opts_layout = QVBoxLayout(grp_opts)
        self.chk_firewall = QCheckBox("Add Windows Firewall inbound rule for selected TCP port (recommended for LAN access)")
        self.chk_firewall.setChecked(True)
        self.chk_win_wipe = QCheckBox("Wipe existing telemetry history && saved hardware configuration on this PC")
        self.chk_win_wipe.setChecked(False)
        opts_layout.addWidget(self.chk_firewall)
        opts_layout.addWidget(self.chk_win_wipe)
        layout.addWidget(grp_opts)
        layout.addStretch()

    def _relaunch_elevated(self) -> None:
        import ctypes

        if getattr(sys, "frozen", False):
            exe = sys.executable
            params = " ".join(f'"{a}"' for a in sys.argv[1:])
        else:
            exe = sys.executable
            params = " ".join(f'"{a}"' for a in [str(Path(__file__).resolve()), *sys.argv[1:]])
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params or None, None, 1)
        if rc > 32:
            QApplication.quit()
        else:
            QMessageBox.warning(self, "Elevation Cancelled", "Administrator elevation is required to install the Windows Service.")

    def initializePage(self) -> None:
        admin = deploy_windows.is_admin()
        if admin:
            self.lbl_admin_status.setStyleSheet("color: #34D399; font-weight: 600;")
            self.lbl_admin_status.setText("✓ Running with Administrator privileges.")
            self.btn_elevate.setVisible(False)
        else:
            self.lbl_admin_status.setStyleSheet("color: #FBBF24; font-weight: 600;")
            self.lbl_admin_status.setText("⚠ Not elevated — Administrator rights are required to install the service.")
            self.btn_elevate.setVisible(True)

        self._iis_info = deploy_windows.detect_iis_status()
        giv_running = bool(self._iis_info.get("givenergy_running"))
        giv_port = self._iis_info.get("givenergy_port")
        if self._iis_info["iis_running"]:
            self.lbl_iis_status.setStyleSheet("color: #FBBF24;")
            self.lbl_iis_status.setText(
                "⚠ Windows IIS (W3SVC) is currently running on port 80. "
                "You can replace the Default IIS Web Site (stops & disables IIS) or choose another port (e.g. 8080)."
            )
            self.radio_port80.setText("Replace Default IIS Web Site (stop && disable IIS, bind port 80)")
            self.radio_custom_port.setChecked(True)
            self.spn_port.setEnabled(True)
        elif giv_running and giv_port == 80:
            self.lbl_iis_status.setStyleSheet("color: #34D399;")
            self.lbl_iis_status.setText(
                "✓ GivEnergy Local Control is currently running on port 80 (the installer will stop and upgrade it)."
            )
            self.radio_port80.setText("Use standard HTTP port 80 (http://localhost)")
            self.radio_port80.setChecked(True)
            self.spn_port.setEnabled(False)
        elif giv_running and giv_port and giv_port != 80:
            self.lbl_iis_status.setStyleSheet("color: #34D399;")
            self.lbl_iis_status.setText(
                f"✓ GivEnergy Local Control is currently running on port {giv_port} (the installer will stop and upgrade it)."
            )
            self.radio_port80.setText("Use standard HTTP port 80 (http://localhost)")
            self.spn_port.setValue(int(giv_port))
            self.radio_custom_port.setChecked(True)
            self.spn_port.setEnabled(True)
        elif self._iis_info["port_80_in_use"]:
            self.lbl_iis_status.setStyleSheet("color: #FBBF24;")
            self.lbl_iis_status.setText(
                "⚠ Port 80 is currently in use by another process. Select a custom port (e.g. 8080) below."
            )
            self.radio_port80.setText("Use port 80 (currently occupied)")
            self.radio_custom_port.setChecked(True)
            self.spn_port.setEnabled(True)
        else:
            self.lbl_iis_status.setStyleSheet("color: #34D399;")
            self.lbl_iis_status.setText("✓ Port 80 is available (IIS is not active).")
            self.radio_port80.setText("Use standard HTTP port 80 (http://localhost)")
            self.radio_port80.setChecked(True)
            self.spn_port.setEnabled(False)

    def selected_port(self) -> int:
        return 80 if self.radio_port80.isChecked() else int(self.spn_port.value())

    def replace_iis(self) -> bool:
        return bool(self.radio_port80.isChecked() and (self._iis_info["iis_running"] or self._iis_info["iis_installed"]))

    def validatePage(self) -> bool:
        if not deploy_windows.is_admin():
            ans = QMessageBox.question(
                self,
                "Administrator Required",
                "Installing a Windows Service requires Administrator privileges.\n\n"
                "Restart the installer as Administrator now?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if ans == QMessageBox.Yes:
                self._relaunch_elevated()
            return False

        port = self.selected_port()
        giv_running = bool(self._iis_info.get("givenergy_running"))
        giv_port = self._iis_info.get("givenergy_port")
        if port != 80 and not (giv_running and giv_port == port) and deploy_windows.is_port_in_use(port):
            ans = QMessageBox.warning(
                self,
                "Port In Use",
                f"TCP port {port} appears to be in use on this PC. Continue anyway?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return False
        elif port == 80 and self._iis_info["port_80_in_use"] and not self._iis_info["iis_running"] and not (giv_running and giv_port == 80):
            ans = QMessageBox.warning(
                self,
                "Port 80 In Use",
                "Port 80 is in use by a non-IIS process. The service may fail to bind port 80.\n\nContinue anyway?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return False
        return True

    def nextId(self) -> int:
        return PAGE_TARIFF


class OSPrepPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 2: Prepare Raspberry Pi OS Lite")
        self.setSubTitle("Flash a fresh MicroSD card or SSD before running network discovery.")
        self._imager_path: str | None = None

        layout = QVBoxLayout(self)

        grp_dl = QGroupBox("1. Raspberry Pi Imager")
        dl_layout = QVBoxLayout(grp_dl)
        lbl_dl = QLabel(
            "Recommended OS: <b>Raspberry Pi OS (other) → Raspberry Pi OS Lite (64-bit)</b> "
            "(works on Pi 3B+, Pi 4, Pi 400, Pi 5, and Pi Zero 2 W; use 32-bit for Pi 2B)."
        )
        lbl_dl.setWordWrap(True)
        self.lbl_imager_status = QLabel("")
        self.lbl_imager_status.setWordWrap(True)

        btn_row = QHBoxLayout()
        self.btn_launch_imager = QPushButton("🚀 Launch Raspberry Pi Imager")
        self.btn_launch_imager.setObjectName("successBtn")
        self.btn_launch_imager.clicked.connect(self._launch_imager)

        self.btn_download_imager = QPushButton("🌐 Download Raspberry Pi Imager")
        self.btn_download_imager.setObjectName("primaryBtn")
        self.btn_download_imager.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl("https://www.raspberrypi.com/software/"))
        )

        self.btn_recheck_imager = QPushButton("↻ Re-check")
        self.btn_recheck_imager.clicked.connect(self._refresh_imager_status)

        btn_row.addWidget(self.btn_launch_imager)
        btn_row.addWidget(self.btn_download_imager)
        btn_row.addWidget(self.btn_recheck_imager)
        btn_row.addStretch()

        dl_layout.addWidget(lbl_dl)
        dl_layout.addWidget(self.lbl_imager_status)
        dl_layout.addLayout(btn_row)
        layout.addWidget(grp_dl)

        self._refresh_imager_status()

        grp_cfg = QGroupBox("2. Required OS Customisation Settings in Raspberry Pi Imager")
        cfg_layout = QVBoxLayout(grp_cfg)
        lbl_cfg = QLabel(
            "In Raspberry Pi Imager's OS customisation steps, configure:<br><br>"
            "• <b>Hostname:</b> <code>givenergy-pi</code> (or unique name like <code>givenergy-annex</code>)<br>"
            "• <b>Username &amp; Password:</b> Set your Pi login (e.g. <code>pi</code> or your preferred username)<br>"
            "• <b>Wireless LAN:</b> Configure Wi-Fi only if not plugging in an Ethernet cable<br>"
            "• <b>Enable SSH:</b> Turn SSH on and select <b>Use password authentication</b><br><br>"
            "Insert the card/drive into the Pi, power it on, and wait ~45 seconds for first boot before clicking <b>Next</b>."
        )
        lbl_cfg.setWordWrap(True)
        cfg_layout.addWidget(lbl_cfg)
        layout.addWidget(grp_cfg)
        layout.addStretch()

    def _refresh_imager_status(self) -> None:
        self._imager_path = _find_rpi_imager()
        if self._imager_path:
            self.lbl_imager_status.setStyleSheet("color: #34D399;")
            self.lbl_imager_status.setText(f"✓ Detected on this PC: <code>{self._imager_path}</code>")
            self.btn_launch_imager.setVisible(True)
            self.btn_download_imager.setObjectName("")
            self.btn_download_imager.setText("🌐 Download Update")
        else:
            self.lbl_imager_status.setStyleSheet("color: #FBBF24;")
            self.lbl_imager_status.setText("Raspberry Pi Imager was not detected on this PC. Download and install it first:")
            self.btn_launch_imager.setVisible(False)
            self.btn_download_imager.setObjectName("primaryBtn")
            self.btn_download_imager.setText("🌐 Download Raspberry Pi Imager (raspberrypi.com/software)")

    def _launch_imager(self) -> None:
        if self._imager_path:
            try:
                import ctypes

                rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", self._imager_path, None, None, 1)
                if rc <= 32:
                    raise OSError(f"ShellExecuteW failed with code {rc}")
            except Exception as exc:
                QMessageBox.warning(self, "Launch Failed", f"Could not launch Raspberry Pi Imager:\n{exc}")

    def nextId(self) -> int:
        return PAGE_DISCOVER


class DiscoverPiPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 2: Auto-Detect Raspberry Pis on Local Network")
        self.setSubTitle("Select a detected Raspberry Pi below, or enter an IP address manually to continue.")
        self._worker: NetworkScanWorker | None = None
        self._scan_results_by_ip: dict[str, dict] = {}

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        top_row = QHBoxLayout()
        self.lbl_status = QLabel("Ready to scan local network.")
        self.btn_scan = QPushButton("🔍 Scan Network for Pis")
        self.btn_scan.setObjectName("primaryBtn")
        self.btn_scan.setFixedHeight(34)
        self.btn_scan.clicked.connect(self.start_scan)
        top_row.addWidget(self.lbl_status, 1)
        top_row.addWidget(self.btn_scan)
        layout.addLayout(top_row)

        self.scan_progress = QProgressBar()
        self.scan_progress.setRange(0, 0)
        self.scan_progress.setFixedHeight(8)
        self.scan_progress.setTextVisible(False)
        self.scan_progress.hide()
        layout.addWidget(self.scan_progress)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["IP Address", "MAC Address", "Device Info", "SSH (:22)", "Status"])
        hdr = self.table.horizontalHeader()
        hdr.setMinimumSectionSize(75)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._on_select)
        layout.addWidget(self.table)

        self.selected_ip_edit = QLineEdit()
        self.selected_ip_edit.setFixedHeight(34)
        self.selected_ip_edit.setPlaceholderText("Selected IP (or enter an IP address manually)")
        self.registerField("detected_ip", self.selected_ip_edit)
        self.selected_ip_edit.textChanged.connect(lambda: self.completeChanged.emit())
        self.selected_ip_edit.textChanged.connect(self._update_uninstall_button)
        row_sel = QHBoxLayout()
        row_sel.addWidget(QLabel("Selected Target IP:"))
        row_sel.addWidget(self.selected_ip_edit, 1)
        self.btn_uninstall = QPushButton("🗑 Uninstall from Pi...")
        self.btn_uninstall.setFixedHeight(34)
        self.btn_uninstall.setVisible(False)
        self.btn_uninstall.setToolTip("Back up and completely remove GivEnergy Local Control from the selected Raspberry Pi")
        self.btn_uninstall.clicked.connect(self._open_uninstaller)
        row_sel.addWidget(self.btn_uninstall)
        layout.addLayout(row_sel)

    def isComplete(self) -> bool:
        return bool(self.selected_ip_edit.text().strip())

    def _is_linux_mode(self) -> bool:
        return bool(self.wizard() is not None and self.wizard().property("target_os") == "linux")

    def validatePage(self) -> bool:
        ip = self.selected_ip_edit.text().strip()
        item = self._scan_results_by_ip.get(ip)
        is_linux = self._is_linux_mode()
        if item is not None:
            warnings: list[str] = []
            port_80_busy = bool(item.get("has_http") and not item.get("is_givenergy"))
            if not item.get("has_ssh"):
                warnings.append("• SSH (port 22) is not open on this device.")
            if not is_linux and not item.get("is_rpi"):
                warnings.append(
                    f"• This device does not appear to be a Raspberry Pi ({item.get('info', 'SSH Host')}, MAC: {item.get('mac', '—')})."
                )
            suggested_port = 8081
            if port_80_busy:
                QApplication.setOverrideCursor(Qt.WaitCursor)
                try:
                    suggested_port = _suggest_free_port(ip)
                finally:
                    QApplication.restoreOverrideCursor()
                warnings.append(
                    "• Port 80 is already in use by another web service on this device."
                )
            if warnings:
                extra_note = (
                    f"\n\nContinuing will pre-select HTTP port {suggested_port} (first available port checked) "
                    "and Shared-host mode on Step 6 (leaving existing web services and OS settings untouched). "
                    "You can change this on Step 6."
                    if port_80_busy
                    else ""
                )
                ans = QMessageBox.warning(
                    self,
                    "Target Device Warning",
                    f"Device {ip} raised the following warning(s):\n\n"
                    + "\n".join(warnings)
                    + extra_note
                    + "\n\nDo you still want to select this device?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes if port_80_busy else QMessageBox.No,
                )
                if ans != QMessageBox.Yes:
                    return False
                if self.wizard() is not None:
                    self.wizard().setProperty("preflight_confirmed_ip", ip)
                    if port_80_busy:
                        self.wizard().setProperty("suggested_port_ip", ip)
                        self.wizard().setProperty("suggested_port", suggested_port)
                        self.wizard().setProperty("suggested_shared_host", True)
                    else:
                        self.wizard().setProperty("suggested_port_ip", "")
            elif self.wizard() is not None:
                self.wizard().setProperty("preflight_confirmed_ip", "")
                if item.get("is_givenergy") and item.get("givenergy_port"):
                    self.wizard().setProperty("suggested_port_ip", ip)
                    self.wizard().setProperty("suggested_port", int(item["givenergy_port"]))
                    self.wizard().setProperty("suggested_shared_host", False)
                else:
                    self.wizard().setProperty("suggested_port_ip", "")
        return super().validatePage()

    def _update_uninstall_button(self) -> None:
        ip = self.selected_ip_edit.text().strip()
        item = self._scan_results_by_ip.get(ip)
        self.btn_uninstall.setVisible(bool(item and item.get("is_givenergy")))

    def _open_uninstaller(self) -> None:
        ip = self.selected_ip_edit.text().strip()
        target_os = "linux" if self._is_linux_mode() else "pi"
        dlg = UninstallPiDialog(initial_ip=ip, target_os=target_os, parent=self)
        if dlg.exec() == QDialog.Accepted and dlg.uninstalled:
            self.start_scan()

    def initializePage(self) -> None:
        is_linux = self._is_linux_mode()
        if is_linux:
            self.setTitle("Step 3: Auto-Detect Linux Hosts on Local Network")
            self.setSubTitle("Select a detected Linux host below, or enter an IP address manually to continue.")
            self.btn_scan.setText("🔍 Scan Network for Hosts")
            self.btn_uninstall.setText("🗑 Uninstall from Host...")
            self.btn_uninstall.setToolTip("Back up and completely remove GivEnergy Local Control from the selected Linux host")
        else:
            self.setTitle("Step 3: Auto-Detect Raspberry Pis on Local Network")
            self.setSubTitle("Select a detected Raspberry Pi below, or enter an IP address manually to continue.")
            self.btn_scan.setText("🔍 Scan Network for Pis")
            self.btn_uninstall.setText("🗑 Uninstall from Pi...")
            self.btn_uninstall.setToolTip("Back up and completely remove GivEnergy Local Control from the selected Raspberry Pi")
        self.completeChanged.emit()
        if self.table.rowCount() == 0:
            self.start_scan()

    def start_scan(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        is_linux = self._is_linux_mode()
        self.btn_scan.setEnabled(False)
        self.btn_scan.setText("⏳ Scanning...")
        self.scan_progress.show()
        self.lbl_status.setText(
            "⏳ Scanning local /24 subnet for Linux hosts (SSH :22, Web :80)..."
            if is_linux
            else "⏳ Scanning local /24 subnet for Raspberry Pis (SSH :22, Web :80, RPi MACs)..."
        )
        if self.table.rowCount() == 0:
            self.table.setRowCount(1)
            self.table.setItem(0, 0, QTableWidgetItem("Scanning..."))
            self.table.setItem(0, 1, QTableWidgetItem("—"))
            self.table.setItem(
                0,
                2,
                QTableWidgetItem("Searching local network for Linux hosts..." if is_linux else "Searching local network for Raspberry Pis..."),
            )
            self.table.setItem(0, 3, QTableWidgetItem("—"))
            self.table.setItem(0, 4, QTableWidgetItem("In Progress"))
        self._worker = NetworkScanWorker()
        self._worker.finished_scan.connect(self._on_scan_done)
        self._worker.failed_scan.connect(self._on_scan_failed)
        self._worker.start()

    def _on_scan_done(self, subnet: str, results: list[dict]) -> None:
        self.scan_progress.hide()
        self.btn_scan.setText("🔍 Scan Network for Hosts" if self._is_linux_mode() else "🔍 Scan Network for Pis")
        self.btn_scan.setEnabled(True)
        self._scan_results_by_ip = {item["ip"]: item for item in results}
        self.table.setRowCount(len(results))
        for r, item in enumerate(results):
            vals = [
                item["ip"],
                item["mac"],
                item["info"],
                "Open" if item["has_ssh"] else "Closed",
                item["status"],
            ]
            for c, txt in enumerate(vals):
                cell = QTableWidgetItem(txt)
                if item["is_givenergy"]:
                    cell.setForeground(QColor("#FBBF24" if item.get("upgrade_needed") else "#34D399"))
                elif item["is_rpi"] and item["has_ssh"]:
                    cell.setForeground(QColor("#60A5FA"))
                self.table.setItem(r, c, cell)
        self.lbl_status.setText(f"Scanned {subnet} — found {len(results)} candidate device(s).")
        if results and not self.selected_ip_edit.text().strip():
            self.table.selectRow(0)
        self._update_uninstall_button()

    def _on_scan_failed(self, err: str) -> None:
        self.scan_progress.hide()
        self.btn_scan.setText("🔍 Scan Network for Hosts" if self._is_linux_mode() else "🔍 Scan Network for Pis")
        self.btn_scan.setEnabled(True)
        if self.table.rowCount() == 1 and self.table.item(0, 0) and self.table.item(0, 0).text() == "Scanning...":
            self.table.setRowCount(0)
        self.lbl_status.setText(f"Scan failed: {err}")

    def _on_select(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if rows:
            ip = self.table.item(rows[0].row(), 0).text()
            if ip != "Scanning...":
                self.selected_ip_edit.setText(ip)


def _wizard_config_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "GivEnergyLocalControl" / "wizard.config"
    return Path.home() / ".config" / "givenergy-local-control" / "wizard.config"


def _dpapi_protect(plaintext: str) -> str:
    if not plaintext or sys.platform != "win32":
        return ""
    import base64
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    raw = plaintext.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), "GivEnergyWizard", None, None, None, 0, ctypes.byref(blob_out)
    ):
        return ""
    try:
        out_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return "dpapi:" + base64.b64encode(out_bytes).decode("ascii")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(token: str) -> str:
    if not token or not token.startswith("dpapi:") or sys.platform != "win32":
        return ""
    import base64
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    try:
        raw = base64.b64decode(token[6:].encode("ascii"))
    except Exception:
        return ""
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        return ""
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8", errors="replace")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _load_wizard_config() -> dict:
    p = _wizard_config_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        if data.get("pi_pass_dpapi"):
            data["pi_pass"] = _dpapi_unprotect(str(data["pi_pass_dpapi"]))
        hosts = data.get("hosts")
        if isinstance(hosts, dict):
            for h_cfg in hosts.values():
                if isinstance(h_cfg, dict) and h_cfg.get("pi_pass_dpapi"):
                    h_cfg["pi_pass"] = _dpapi_unprotect(str(h_cfg["pi_pass_dpapi"]))
        return data
    except Exception:
        return {}


def _get_saved_host_creds(saved: dict, host: str) -> dict:
    """Return saved credentials/settings for a specific host IP/name, or {} if none."""
    key = (host or "").strip()
    if not key:
        return {}
    hosts = saved.get("hosts")
    if isinstance(hosts, dict) and isinstance(hosts.get(key), dict):
        return dict(hosts[key])
    if str(saved.get("pi_host", "")).strip() == key:
        return {
            "pi_user": saved.get("pi_user", ""),
            "pi_pass": saved.get("pi_pass", ""),
            "install_tailscale": saved.get("install_tailscale", True),
            "storage_mode": saved.get("storage_mode", "sd"),
            "http_port": saved.get("http_port", 80),
            "remote_root": saved.get("remote_root", deploy_to_pi.REMOTE_ROOT),
            "skip_os_tuning": saved.get("skip_os_tuning", False),
        }
    return {}


def _save_wizard_config(
    host: str,
    user: str,
    password: str,
    install_tailscale: bool,
    storage_mode: str,
    remember: bool,
    http_port: int = 80,
    remote_root: str = "",
    skip_os_tuning: bool = False,
) -> None:
    p = _wizard_config_path()
    existing = _load_wizard_config()
    host_key = host.strip()

    # Strip decrypted runtime-only passwords before writing back to disk
    existing.pop("pi_pass", None)
    hosts_map = existing.get("hosts")
    if not isinstance(hosts_map, dict):
        hosts_map = {}
    for h_cfg in hosts_map.values():
        if isinstance(h_cfg, dict):
            h_cfg.pop("pi_pass", None)

    if not remember:
        if host_key:
            hosts_map.pop(host_key, None)
        if str(existing.get("pi_host", "")).strip() == host_key or not host_key:
            for k in ("pi_host", "pi_user", "pi_pass_dpapi", "install_tailscale", "storage_mode"):
                existing.pop(k, None)
        if hosts_map:
            existing["hosts"] = hosts_map
        else:
            existing.pop("hosts", None)
        if existing:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        elif p.exists():
            try:
                p.unlink()
            except Exception:
                pass
        return

    p.parent.mkdir(parents=True, exist_ok=True)
    target_root = (remote_root or deploy_to_pi.REMOTE_ROOT).strip().rstrip("/") or deploy_to_pi.REMOTE_ROOT
    if host_key:
        hosts_map[host_key] = {
            "pi_user": user.strip(),
            "pi_pass_dpapi": _dpapi_protect(password),
            "install_tailscale": bool(install_tailscale),
            "storage_mode": storage_mode,
            "http_port": int(http_port),
            "remote_root": target_root,
            "skip_os_tuning": bool(skip_os_tuning),
        }
    existing["hosts"] = hosts_map
    existing.update(
        {
            "pi_host": host_key,
            "pi_user": user.strip(),
            "pi_pass_dpapi": _dpapi_protect(password),
            "install_tailscale": bool(install_tailscale),
            "storage_mode": storage_mode,
            "http_port": int(http_port),
            "remote_root": target_root,
            "skip_os_tuning": bool(skip_os_tuning),
        }
    )
    p.write_text(json.dumps(existing, indent=2), encoding="utf-8")


def _update_wizard_config(updates: dict) -> None:
    p = _wizard_config_path()
    existing = _load_wizard_config()
    existing.pop("pi_pass", None)
    hosts_map = existing.get("hosts")
    if isinstance(hosts_map, dict):
        for h_cfg in hosts_map.values():
            if isinstance(h_cfg, dict):
                h_cfg.pop("pi_pass", None)
    existing.update(updates)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(existing, indent=2), encoding="utf-8")


class CredentialsPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 5: Pi Credentials & Remote Access")
        self.setSubTitle("Confirm the target Raspberry Pi SSH login and optional Tailscale settings.")
        saved = _load_wizard_config()

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        row_h = 34

        self.grp_ssh = QGroupBox("Raspberry Pi SSH Connection")
        form = QGridLayout(self.grp_ssh)
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(12)
        form.setContentsMargins(14, 18, 14, 12)
        form.setColumnStretch(1, 1)

        self.inp_host = QLineEdit(os.environ.get("GIVENERGY_PI_HOST", "") or str(saved.get("pi_host", "")))
        self.inp_host.setPlaceholderText("e.g. 192.168.0.243 or givenergy-pi.local")
        self.inp_host.setFixedHeight(row_h)
        host_creds = _get_saved_host_creds(saved, self.inp_host.text())
        self.inp_user = QLineEdit(os.environ.get("GIVENERGY_PI_USER", "") or str(host_creds.get("pi_user", "")))
        self.inp_user.setPlaceholderText("Enter Raspberry Pi SSH username")
        self.inp_user.setFixedHeight(row_h)
        self.inp_pass = QLineEdit(os.environ.get("GIVENERGY_PI_PASS", "") or str(host_creds.get("pi_pass", "")))
        self.inp_pass.setPlaceholderText("Enter Raspberry Pi SSH password")
        self.inp_pass.setEchoMode(QLineEdit.Password)
        self.inp_pass.setFixedHeight(row_h)
        self.inp_host.editingFinished.connect(lambda: self._apply_saved_creds_for_host(self.inp_host.text()))

        btn_show = QPushButton("Show")
        btn_show.setCheckable(True)
        btn_show.setFixedHeight(row_h)
        btn_show.toggled.connect(
            lambda chk: self.inp_pass.setEchoMode(QLineEdit.Normal if chk else QLineEdit.Password)
        )
        pw_row = QHBoxLayout()
        pw_row.setSpacing(8)
        pw_row.setContentsMargins(0, 0, 0, 0)
        pw_row.addWidget(self.inp_pass, 1)
        pw_row.addWidget(btn_show)

        self.btn_test = QPushButton("🔌 Test SSH Connection")
        self.btn_test.setFixedHeight(row_h)
        self.btn_test.clicked.connect(self._test_ssh)
        self.lbl_test = QLabel("")
        self.lbl_test.setWordWrap(True)
        self.lbl_test.setMinimumHeight(row_h)
        self.lbl_test.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        test_row = QHBoxLayout()
        test_row.setSpacing(10)
        test_row.setContentsMargins(0, 0, 0, 0)
        test_row.addWidget(self.btn_test)
        test_row.addWidget(self.lbl_test, 1)

        self.chk_remember = QCheckBox("Remember SSH credentials securely on this PC (Windows DPAPI encrypted)")
        self.chk_remember.setChecked(True)

        form.addWidget(QLabel("Pi IP / Hostname:"), 0, 0)
        form.addWidget(self.inp_host, 0, 1)
        form.addWidget(QLabel("SSH Username:"), 1, 0)
        form.addWidget(self.inp_user, 1, 1)
        form.addWidget(QLabel("SSH Password:"), 2, 0)
        form.addLayout(pw_row, 2, 1)
        form.addWidget(self.chk_remember, 3, 0, 1, 2)
        form.addLayout(test_row, 4, 0, 1, 2)
        layout.addWidget(self.grp_ssh)

        grp_ts = QGroupBox("Tailscale Remote Access (Recommended for Phone && Off-Site Access)")
        ts_layout = QGridLayout(grp_ts)
        ts_layout.setVerticalSpacing(8)
        ts_layout.setHorizontalSpacing(12)
        ts_layout.setContentsMargins(14, 18, 14, 12)
        ts_layout.setColumnStretch(1, 1)

        self.chk_tailscale = QCheckBox("Install && configure Tailscale on this Pi")
        self.chk_tailscale.setChecked(bool(saved.get("install_tailscale", True)))

        lbl_ts_info = QLabel(
            "<b>What Tailscale is used for:</b> Enables <b>Tailscale Funnel</b> (HTTPS + Bearer Token) for remote access "
            "via browser or the <b>GivEnergy Control Android app</b> (<code>givenergy-local-control.apk</code>) without "
            "router port-forwarding or Tailscale on your phone.<br>"
            "Step 5 provides a <b>login.tailscale.com</b> link; pair the Android app via the QR code in <b>⚙ Property Setup</b>."
        )
        lbl_ts_info.setWordWrap(True)
        lbl_ts_info.setStyleSheet("color: #94A3B8; font-size: 11.5px;")

        ts_layout.addWidget(self.chk_tailscale, 0, 0, 1, 2)
        ts_layout.addWidget(lbl_ts_info, 1, 0, 1, 2)
        layout.addWidget(grp_ts)

        grp_store = QGroupBox("Storage Media && Filesystem Optimization")
        store_layout = QGridLayout(grp_store)
        store_layout.setVerticalSpacing(8)
        store_layout.setHorizontalSpacing(12)
        store_layout.setContentsMargins(14, 18, 14, 12)
        store_layout.setColumnStretch(1, 1)

        self.cmb_storage = QComboBox()
        self.cmb_storage.setFixedHeight(row_h)
        self.cmb_storage.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_storage.setMinimumContentsLength(28)
        self.cmb_storage.addItem("MicroSD Card (Wear-Protection: RAM logs, 60s DB batch, noatime)", "sd")
        self.cmb_storage.addItem("NVMe / USB SSD (High-Durability: Disk logs, 15s DB flush, fstrim, noatime)", "ssd")
        if saved.get("storage_mode") == "ssd":
            self.cmb_storage.setCurrentIndex(1)
        self.lbl_storage_hint = QLabel(
            "<b>MicroSD:</b> RAM logs &amp; 60s DB batch. <b>NVMe/SSD:</b> disk logs, 15s flush &amp; <code>fstrim</code>. "
            "<i>Test SSH Connection</i> auto-detects."
        )
        self.lbl_storage_hint.setStyleSheet("color: #94A3B8; font-size: 11.5px;")
        self.lbl_storage_hint.setWordWrap(True)
        self.chk_wipe_data = QCheckBox("Wipe existing telemetry history && saved hardware configuration on this Pi")
        self.chk_wipe_data.setChecked(False)

        self.inp_port = QLineEdit(str(int(saved.get("http_port", 80) or 80)))
        self.inp_port.setValidator(QIntValidator(1, 65535, self))
        self.inp_port.setFixedHeight(row_h)
        self.inp_port.setFixedWidth(96)
        self.inp_port.setPlaceholderText("80")
        self.inp_port.setToolTip(
            "HTTP port for GivEnergy Local Control (1–65535). Leave at 80 on a dedicated Pi, or use e.g. 8081 when "
            "running alongside other web apps (Caddy, Nginx, Guacamole, etc.)."
        )

        self.inp_remote_root = QLineEdit(str(saved.get("remote_root", deploy_to_pi.REMOTE_ROOT) or deploy_to_pi.REMOTE_ROOT))
        self.inp_remote_root.setFixedHeight(row_h)
        self.inp_remote_root.setPlaceholderText("/opt/givenergy-web")
        self.inp_remote_root.setToolTip("Directory where GivEnergy Local Control, its .venv, and data/ will be installed.")

        port_dir_row = QHBoxLayout()
        port_dir_row.setSpacing(12)
        port_dir_row.setContentsMargins(0, 0, 0, 0)
        port_dir_row.addWidget(self.inp_port)
        port_dir_row.addSpacing(8)
        port_dir_row.addWidget(QLabel("Install Directory:"))
        port_dir_row.addWidget(self.inp_remote_root, 1)

        self.chk_skip_os_tuning = QCheckBox(
            "Shared-host mode: leave OS settings untouched (skip journald, /etc/fstab, and fstrim.timer changes)"
        )
        self.chk_skip_os_tuning.setChecked(bool(saved.get("skip_os_tuning", False)))

        store_layout.addWidget(QLabel("Boot Storage Type:"), 0, 0)
        store_layout.addWidget(self.cmb_storage, 0, 1)
        store_layout.addWidget(self.lbl_storage_hint, 1, 0, 1, 2)
        store_layout.addWidget(QLabel("HTTP Port:"), 2, 0)
        store_layout.addLayout(port_dir_row, 2, 1)
        store_layout.addWidget(self.chk_skip_os_tuning, 3, 0, 1, 2)
        store_layout.addWidget(self.chk_wipe_data, 4, 0, 1, 2)
        layout.addWidget(grp_store)

        self.registerField("pi_host", self.inp_host)
        self.registerField("pi_user", self.inp_user)
        self.registerField("pi_pass", self.inp_pass)
        self.registerField("install_ts", self.chk_tailscale)
        self.registerField("wipe_data", self.chk_wipe_data)
        self.inp_host.textChanged.connect(lambda: self.completeChanged.emit())
        self.inp_user.textChanged.connect(lambda: self.completeChanged.emit())
        self.inp_pass.textChanged.connect(lambda: self.completeChanged.emit())
        layout.addStretch()

    def isComplete(self) -> bool:
        return bool(self.inp_host.text().strip() and self.inp_user.text().strip() and self.inp_pass.text())

    def selected_port(self) -> int:
        raw = self.inp_port.text().strip()
        try:
            p = int(raw)
            if 1 <= p <= 65535:
                return p
        except ValueError:
            pass
        return 80

    def _run_target_preflight(self, host: str, user: str, pw: str) -> bool:
        """Verify target OS, systemd, apt-get, Python 3.10+, and selected HTTP port availability before deploying."""
        target_port = self.selected_port()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            ssh.connect(host, username=user, password=pw, timeout=8.0)
            cmd = (
                "echo OS=$(uname -s 2>/dev/null || echo unknown); "
                "echo SYSCTL=$(command -v systemctl >/dev/null 2>&1 && echo 1 || echo 0); "
                "echo APT=$(command -v apt-get >/dev/null 2>&1 && echo 1 || echo 0); "
                "echo PY=$(python3 -c 'import sys; print(f\"{sys.version_info.major}.{sys.version_info.minor}\")' 2>/dev/null || echo none); "
                "echo MODEL=$(cat /proc/device-tree/model 2>/dev/null | tr -d '\\0' || true); "
                "echo GIV=$(systemctl is-active givenergy-web.service 2>/dev/null || echo inactive); "
                f"echo PPORT=$( (ss -tln 2>/dev/null || netstat -tln 2>/dev/null) | grep -E '(:|\\.){target_port}[[:space:]]' | head -n 1 || true ); "
                "echo FREEPORT=$(python3 -c 'import subprocess,re; out=subprocess.getoutput(\"ss -tln 2>/dev/null || netstat -tln 2>/dev/null\"); used=set(int(m) for m in re.findall(r\"[:.](\\d+)\\s\", out)); cands=[8081,8082,8000,8080,5000,8888,9000]; print(next((p for p in cands if p not in used), 8081))' 2>/dev/null || echo 8081)"
            )
            _, stdout, _ = ssh.exec_command(cmd, timeout=8.0)
            raw = stdout.read().decode("utf-8", errors="replace")
        except Exception as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(
                self,
                "SSH Connection Failed",
                f"Could not connect to {user}@{host}:\n{exc}",
            )
            return False
        finally:
            ssh.close()
            QApplication.restoreOverrideCursor()

        info: dict[str, str] = {}
        for line in raw.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                info[k.strip()] = v.strip()

        errors: list[str] = []
        if info.get("OS") != "Linux":
            errors.append(f"• Unsupported OS: {info.get('OS', 'unknown')} (Linux required).")
        if info.get("SYSCTL") != "1":
            errors.append("• systemd (systemctl) was not found on this device.")
        if info.get("APT") != "1":
            errors.append("• apt-get was not found (Debian / Raspberry Pi OS required).")

        py_ver = info.get("PY", "none")
        py_ok = False
        if "." in py_ver:
            try:
                maj, min_v = (int(x) for x in py_ver.split(".", 1))
                py_ok = (maj, min_v) >= (3, 10)
            except ValueError:
                py_ok = False
        if not py_ok:
            errors.append(f"• Python 3.10+ is required (found: {py_ver}).")

        if errors:
            QMessageBox.critical(
                self,
                "Incompatible Target Device",
                f"Cannot deploy GivEnergy Local Control to {host}:\n\n" + "\n".join(errors),
            )
            return False

        is_linux = bool(self.wizard() is not None and self.wizard().property("target_os") == "linux")
        warnings: list[str] = []
        model = info.get("MODEL", "")
        if not is_linux and "raspberry pi" not in model.lower():
            label = model or "generic Linux host"
            warnings.append(f"• Hardware does not appear to be a Raspberry Pi ({label}).")

        if info.get("PPORT") and info.get("GIV") != "active":
            free_port = int(info.get("FREEPORT") or 8081)
            ans = QMessageBox.warning(
                self,
                "Port Already In Use",
                f"Port {target_port} is already in use by another service on {host}.\n\n"
                f"Switch to available port {free_port} (detected free on the host) and enable Shared-host mode?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if ans == QMessageBox.Yes:
                self.inp_port.setText(str(free_port))
                self.chk_skip_os_tuning.setChecked(True)
                target_port = free_port
            else:
                warnings.append(
                    f"• Port {target_port} is already in use by another service on this device."
                )

        already_confirmed = (
            self.wizard() is not None
            and self.wizard().property("preflight_confirmed_ip") == host
        )
        if warnings and not already_confirmed:
            ans = QMessageBox.warning(
                self,
                "Target Device Warning",
                f"Pre-flight check on {host} raised the following warning(s):\n\n"
                + "\n".join(warnings)
                + "\n\nDo you still want to proceed with deployment?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            return ans == QMessageBox.Yes

        return True

    def validatePage(self) -> bool:
        host = self.inp_host.text().strip()
        user = self.inp_user.text().strip()
        pw = self.inp_pass.text()
        raw_port = self.inp_port.text().strip()
        try:
            port_val = int(raw_port)
        except ValueError:
            port_val = 0
        if not (1 <= port_val <= 65535):
            QMessageBox.warning(self, "Invalid HTTP Port", "Please enter a valid HTTP port between 1 and 65535.")
            return False
        if not self._run_target_preflight(host, user, pw):
            return False
        _save_wizard_config(
            host=host,
            user=user,
            password=pw,
            install_tailscale=self.chk_tailscale.isChecked(),
            storage_mode=self.cmb_storage.currentData() or "sd",
            remember=self.chk_remember.isChecked(),
            http_port=port_val,
            remote_root=self.inp_remote_root.text().strip() or deploy_to_pi.REMOTE_ROOT,
            skip_os_tuning=self.chk_skip_os_tuning.isChecked(),
        )
        return super().validatePage()

    def _apply_saved_creds_for_host(self, host: str, default_storage_idx: int | None = None) -> None:
        creds = _get_saved_host_creds(_load_wizard_config(), host)
        env_user = os.environ.get("GIVENERGY_PI_USER", "")
        env_pass = os.environ.get("GIVENERGY_PI_PASS", "")
        self.inp_user.setText(env_user or str(creds.get("pi_user", "")))
        self.inp_pass.setText(env_pass or str(creds.get("pi_pass", "")))
        if "install_tailscale" in creds:
            self.chk_tailscale.setChecked(bool(creds["install_tailscale"]))
        if "storage_mode" in creds:
            idx = self.cmb_storage.findData(creds["storage_mode"])
            if idx >= 0:
                self.cmb_storage.setCurrentIndex(idx)
        elif default_storage_idx is not None:
            self.cmb_storage.setCurrentIndex(default_storage_idx)
        if "http_port" in creds:
            try:
                self.inp_port.setText(str(int(creds["http_port"])))
            except (TypeError, ValueError):
                pass
        if "remote_root" in creds and str(creds["remote_root"]).strip():
            self.inp_remote_root.setText(str(creds["remote_root"]).strip())
        if "skip_os_tuning" in creds:
            self.chk_skip_os_tuning.setChecked(bool(creds["skip_os_tuning"]))

    def initializePage(self) -> None:
        is_linux = bool(self.wizard() is not None and self.wizard().property("target_os") == "linux")
        if is_linux:
            self.setTitle("Step 6: Linux Host SSH & Deployment Options")
            self.setSubTitle("Confirm the target Linux host SSH login, storage mode, and optional Tailscale settings.")
            self.grp_ssh.setTitle("Linux Host SSH Connection")
            self.inp_host.setPlaceholderText("e.g. 192.168.0.150 or ubuntu-server.local")
            self.inp_user.setPlaceholderText("Enter Linux SSH username (with sudo)")
            self.inp_pass.setPlaceholderText("Enter Linux SSH password")
            self.chk_tailscale.setText("Install && configure Tailscale on this Linux host")
            self.chk_wipe_data.setText("Wipe existing telemetry history && saved hardware configuration on this Linux host")
        else:
            self.setTitle("Step 6: Pi Credentials & Remote Access")
            self.setSubTitle("Confirm the target Raspberry Pi SSH login and optional Tailscale settings.")
            self.grp_ssh.setTitle("Raspberry Pi SSH Connection")
            self.inp_host.setPlaceholderText("e.g. 192.168.0.243 or givenergy-pi.local")
            self.inp_user.setPlaceholderText("Enter Raspberry Pi SSH username")
            self.inp_pass.setPlaceholderText("Enter Raspberry Pi SSH password")
            self.chk_tailscale.setText("Install && configure Tailscale on this Pi")
            self.chk_wipe_data.setText("Wipe existing telemetry history && saved hardware configuration on this Pi")
        detected = self.field("detected_ip")
        if detected and str(detected).strip():
            self.inp_host.setText(str(detected).strip())
        self._apply_saved_creds_for_host(self.inp_host.text(), default_storage_idx=1 if is_linux else 0)
        if self.wizard() is not None:
            s_ip = str(self.wizard().property("suggested_port_ip") or "").strip()
            if s_ip and s_ip == self.inp_host.text().strip():
                s_port = self.wizard().property("suggested_port")
                if s_port and self.selected_port() == 80:
                    self.inp_port.setText(str(int(s_port)))
                if self.wizard().property("suggested_shared_host"):
                    self.chk_skip_os_tuning.setChecked(True)
        self.completeChanged.emit()
        self.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()

    def _test_ssh(self) -> None:
        host = self.inp_host.text().strip()
        user = self.inp_user.text().strip()
        pw = self.inp_pass.text()
        self.lbl_test.setText("Connecting...")
        QApplication.processEvents()
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            ssh.connect(host, username=user, password=pw, timeout=6.0)
            _, o, _ = ssh.exec_command(
                "cat /proc/device-tree/model 2>/dev/null | tr -d '\\0'; echo ''; "
                "python3 --version; findmnt -n -o SOURCE / 2>/dev/null"
            )
            lines = [l.strip() for l in o.read().decode("utf-8", errors="replace").splitlines() if l.strip()]
            root_dev = lines[-1] if len(lines) >= 3 else ""
            info = " • ".join(lines[:2]) if len(lines) >= 2 else " • ".join(lines)
            if root_dev:
                if "nvme" in root_dev or "/dev/sd" in root_dev:
                    self.cmb_storage.setCurrentIndex(1)
                    self.lbl_storage_hint.setText(f"Auto-detected SSD/Drive root ({root_dev}) — selected NVMe / USB SSD mode.")
                elif "mmcblk" in root_dev:
                    self.cmb_storage.setCurrentIndex(0)
                    self.lbl_storage_hint.setText(f"Auto-detected MicroSD root ({root_dev}) — selected Wear-Protection mode.")
            self.lbl_test.setStyleSheet("color: #34D399;")
            self.lbl_test.setText(f"✓ Connected! {info}")
        except Exception as exc:
            self.lbl_test.setStyleSheet("color: #FB7185;")
            self.lbl_test.setText(f"✗ Failed: {exc}")
        finally:
            ssh.close()


class _OctopusFetchWorker(QThread):
    loaded = Signal(dict)
    failed = Signal(str)

    def run(self) -> None:
        try:
            self.loaded.emit(fetch_octopus_products())
        except Exception as exc:
            self.failed.emit(str(exc))


class _PostcodeWorker(QThread):
    resolved = Signal(str)
    failed = Signal(str)

    def __init__(self, postcode: str) -> None:
        super().__init__()
        self.postcode = postcode

    def run(self) -> None:
        try:
            self.resolved.emit(lookup_gsp_by_postcode(self.postcode))
        except Exception as exc:
            self.failed.emit(str(exc))


class _OctopusRateWorker(QThread):
    loaded = Signal(str, dict)
    failed = Signal(str, str)

    def __init__(self, side: str, product_code: str, region: str) -> None:
        super().__init__()
        self.side = side
        self.product_code = product_code
        self.region = region

    def run(self) -> None:
        try:
            res = fetch_octopus_product_summary(self.product_code, self.region)
            self.loaded.emit(self.side, res)
        except Exception as exc:
            self.failed.emit(self.side, str(exc))


class TariffSetupPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 4: Energy Tariff & Cost Monitoring (Optional)")
        self.setSubTitle("Pre-configure your UK import & export tariff, or leave unchecked to keep existing Pi settings / configure later.")
        self._octopus_data: dict | None = None
        self._oct_worker: _OctopusFetchWorker | None = None
        self._pc_worker: _PostcodeWorker | None = None
        self._rate_workers: dict[str, _OctopusRateWorker] = {}

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        self.chk_enable = QCheckBox("Configure / overwrite UK Energy Tariff settings on target host")
        self.chk_enable.setChecked(False)
        self.chk_enable.toggled.connect(self._on_toggle_enable)
        layout.addWidget(self.chk_enable)

        self.container = QWidget()
        self.container.setEnabled(False)
        self._opacity_fx = QGraphicsOpacityEffect(self.container)
        self._opacity_fx.setOpacity(0.38)
        self.container.setGraphicsEffect(self._opacity_fx)
        cl = QVBoxLayout(self.container)
        cl.setContentsMargins(0, 0, 4, 0)
        cl.setSpacing(6)

        row_h = 28

        # Region & Currency (DNO/GSP applies to Octopus Live API regional pricing)
        grp_reg = QGroupBox("Currency && UK Region (Octopus Live API)")
        rl = QGridLayout(grp_reg)
        rl.setVerticalSpacing(6)
        rl.setHorizontalSpacing(10)
        rl.setContentsMargins(12, 8, 12, 8)
        rl.setColumnMinimumWidth(0, 170)
        rl.setColumnStretch(1, 1)

        self.lbl_region = QLabel("DNO / GSP Region:")
        self.cmb_region = QComboBox()
        self.cmb_region.setFixedHeight(row_h)
        for code, name in UK_GSP_REGIONS.items():
            self.cmb_region.addItem(f"{code} — {name}", code)
        idx_h = self.cmb_region.findData("H")
        if idx_h >= 0:
            self.cmb_region.setCurrentIndex(idx_h)
        self.cmb_region.currentIndexChanged.connect(self._on_region_changed)

        self.lbl_postcode = QLabel("Postcode Lookup:")
        self.inp_postcode = QLineEdit()
        self.inp_postcode.setFixedHeight(row_h)
        self.inp_postcode.setPlaceholderText("e.g. SW1A 1AA")
        self.btn_lookup = QPushButton("Lookup Region")
        self.btn_lookup.setFixedHeight(row_h)
        self.btn_lookup.clicked.connect(self._lookup_postcode)
        self.lbl_pc_status = QLabel("")
        self.lbl_pc_status.setStyleSheet("color: #94A3B8; font-size: 11px;")
        self.lbl_pc_status.setVisible(False)

        self.cmb_currency = QComboBox()
        self.cmb_currency.setFixedHeight(row_h)
        self.cmb_currency.addItem("£ (p)", ("£", "p"))
        self.cmb_currency.addItem("€ (c)", ("€", "c"))
        self.cmb_currency.addItem("$ (¢)", ("$", "¢"))

        cur_row = QHBoxLayout()
        cur_row.setSpacing(8)
        cur_row.addWidget(self.cmb_region, 1)
        cur_row.addWidget(QLabel("Currency:"))
        cur_row.addWidget(self.cmb_currency)

        rl.addWidget(self.lbl_region, 0, 0)
        rl.addLayout(cur_row, 0, 1, 1, 2)
        rl.addWidget(self.lbl_postcode, 1, 0)
        rl.addWidget(self.inp_postcode, 1, 1)
        rl.addWidget(self.btn_lookup, 1, 2)
        rl.addWidget(self.lbl_pc_status, 2, 1, 1, 2)
        cl.addWidget(grp_reg)

        # Import Tariff (includes Standing Charge & Dual Rate)
        grp_imp = QGroupBox("Import Tariff (Grid In)")
        il = QGridLayout(grp_imp)
        il.setVerticalSpacing(6)
        il.setHorizontalSpacing(10)
        il.setContentsMargins(12, 8, 12, 8)
        il.setColumnMinimumWidth(0, 170)
        il.setColumnStretch(1, 1)

        self.cmb_imp_mode = QComboBox()
        self.cmb_imp_mode.setFixedHeight(row_h)
        self.cmb_imp_mode.addItem("Custom Flat Rate", "custom_flat")
        self.cmb_imp_mode.addItem("Custom Dual Rate (Day / Off-Peak)", "custom_dual")
        self.cmb_imp_mode.addItem("UK Supplier Preset (E.ON, EDF, BG, OVO, Octopus)", "preset")
        self.cmb_imp_mode.addItem("Octopus Energy (Live Half-Hourly API)", "octopus_api")
        self.cmb_imp_mode.currentIndexChanged.connect(lambda: self._on_mode_change("imp"))

        self.lbl_imp_plan = QLabel("Plan / Product:")
        self.cmb_imp_plan = QComboBox()
        self.cmb_imp_plan.setFixedHeight(row_h)
        self.cmb_imp_plan.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_imp_plan.setMinimumContentsLength(24)
        self.cmb_imp_plan.currentIndexChanged.connect(lambda: self._on_plan_change("imp"))

        self.lbl_imp_rate = QLabel("Day / Flat Rate (p/kWh):")
        self.inp_imp_rate = QLineEdit("24.50")
        self.inp_imp_rate.setFixedHeight(row_h)

        self.lbl_imp_offpeak = QLabel("Off-Peak Rate & Window:")
        self.wid_imp_offpeak = QWidget()
        self.wid_imp_offpeak.setFixedHeight(row_h)
        opl = QHBoxLayout(self.wid_imp_offpeak)
        opl.setContentsMargins(0, 0, 0, 0)
        opl.setSpacing(6)
        self.inp_imp_offpeak_rate = QLineEdit("7.00")
        self.inp_imp_offpeak_rate.setFixedSize(72, row_h)
        self.inp_imp_start = QLineEdit("00:00")
        self.inp_imp_start.setFixedSize(64, row_h)
        self.inp_imp_end = QLineEdit("07:00")
        self.inp_imp_end.setFixedSize(64, row_h)
        opl.addWidget(self.inp_imp_offpeak_rate)
        opl.addWidget(QLabel("p  from"))
        opl.addWidget(self.inp_imp_start)
        opl.addWidget(QLabel("to"))
        opl.addWidget(self.inp_imp_end)
        opl.addStretch()

        self.inp_standing = QLineEdit("60.00")
        self.inp_standing.setFixedHeight(row_h)
        self.inp_imp_desc = QLineEdit()
        self.inp_imp_desc.setFixedHeight(row_h)
        self.inp_imp_desc.setPlaceholderText("Optional description (shown on dashboard)")

        il.addWidget(QLabel("Source:"), 0, 0)
        il.addWidget(self.cmb_imp_mode, 0, 1)
        il.addWidget(self.lbl_imp_plan, 1, 0)
        il.addWidget(self.cmb_imp_plan, 1, 1)
        il.addWidget(self.lbl_imp_rate, 2, 0)
        il.addWidget(self.inp_imp_rate, 2, 1)
        il.addWidget(self.lbl_imp_offpeak, 3, 0)
        il.addWidget(self.wid_imp_offpeak, 3, 1)
        il.addWidget(QLabel("Standing Charge (p/day):"), 4, 0)
        il.addWidget(self.inp_standing, 4, 1)
        il.addWidget(QLabel("Description:"), 5, 0)
        il.addWidget(self.inp_imp_desc, 5, 1)
        cl.addWidget(grp_imp)

        # Export Tariff
        grp_exp = QGroupBox("Export Tariff (Solar / Grid Out)")
        el = QGridLayout(grp_exp)
        el.setVerticalSpacing(6)
        el.setHorizontalSpacing(10)
        el.setContentsMargins(12, 8, 12, 8)
        el.setColumnMinimumWidth(0, 170)
        el.setColumnStretch(1, 1)

        self.cmb_exp_mode = QComboBox()
        self.cmb_exp_mode.setFixedHeight(row_h)
        self.cmb_exp_mode.addItem("Custom Flat Rate", "custom_flat")
        self.cmb_exp_mode.addItem("UK Supplier Preset (Octopus, E.ON, BG, EDF, SEG)", "preset")
        self.cmb_exp_mode.addItem("Octopus Energy (Live API)", "octopus_api")
        self.cmb_exp_mode.setCurrentIndex(1)  # Default to UK Supplier Preset (Octopus Outgoing Fixed)
        self.cmb_exp_mode.currentIndexChanged.connect(lambda: self._on_mode_change("exp"))

        self.lbl_exp_plan = QLabel("Plan / Product:")
        self.cmb_exp_plan = QComboBox()
        self.cmb_exp_plan.setFixedHeight(row_h)
        self.cmb_exp_plan.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_exp_plan.setMinimumContentsLength(24)
        self.cmb_exp_plan.currentIndexChanged.connect(lambda: self._on_plan_change("exp"))
        self.lbl_exp_rate = QLabel("Export Rate (p/kWh):")
        self.inp_exp_rate = QLineEdit("15.00")
        self.inp_exp_rate.setFixedHeight(row_h)
        self.inp_exp_desc = QLineEdit()
        self.inp_exp_desc.setFixedHeight(row_h)
        self.inp_exp_desc.setPlaceholderText("Optional description (shown on dashboard)")

        self.chk_sec_exp = QCheckBox("Enable Secondary Export / VPP Tariff (e.g. Axle)")
        self.inp_sec_exp_label = QLineEdit("Axle VPP Export")
        self.inp_sec_exp_label.setFixedHeight(row_h)
        self.inp_sec_exp_rate = QLineEdit("100.00")
        self.inp_sec_exp_rate.setFixedHeight(row_h)
        self.chk_sec_exp.toggled.connect(self._on_sec_exp_toggled)

        el.addWidget(QLabel("Source:"), 0, 0)
        el.addWidget(self.cmb_exp_mode, 0, 1)
        el.addWidget(self.lbl_exp_plan, 1, 0)
        el.addWidget(self.cmb_exp_plan, 1, 1)
        el.addWidget(self.lbl_exp_rate, 2, 0)
        el.addWidget(self.inp_exp_rate, 2, 1)
        el.addWidget(QLabel("Description:"), 3, 0)
        el.addWidget(self.inp_exp_desc, 3, 1)
        el.addWidget(self.chk_sec_exp, 4, 0, 1, 2)
        self.lbl_sec_exp_label = QLabel("VPP Provider Label:")
        self.lbl_sec_exp_rate = QLabel("VPP Export Rate (p/kWh):")
        el.addWidget(self.lbl_sec_exp_label, 5, 0)
        el.addWidget(self.inp_sec_exp_label, 5, 1)
        el.addWidget(self.lbl_sec_exp_rate, 6, 0)
        el.addWidget(self.inp_sec_exp_rate, 6, 1)
        cl.addWidget(grp_exp)
        cl.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(self.container)
        layout.addWidget(scroll, 1)

        self._on_mode_change("imp")
        self._on_mode_change("exp")
        self._on_sec_exp_toggled(False)
        self._on_toggle_enable(False)
        self._load_saved_tariff_setup()

    def _load_saved_tariff_setup(self) -> None:
        saved = _load_wizard_config().get("tariff_setup")
        if not isinstance(saved, dict):
            return
        self._saved_imp_plan_key = str(saved.get("imp_plan_key", ""))
        self._saved_exp_plan_key = str(saved.get("exp_plan_key", ""))
        if "region" in saved:
            idx = self.cmb_region.findData(saved["region"])
            if idx >= 0:
                self.cmb_region.setCurrentIndex(idx)
        if "postcode" in saved:
            self.inp_postcode.setText(str(saved["postcode"]))
        if "currency_symbol" in saved:
            for i in range(self.cmb_currency.count()):
                d = self.cmb_currency.itemData(i)
                if d and d[0] == saved["currency_symbol"]:
                    self.cmb_currency.setCurrentIndex(i)
                    break
        if "standing_charge_p" in saved:
            self.inp_standing.setText(str(saved["standing_charge_p"]))
        for side, cmb_m, cmb_p, inp_r, inp_d in (
            ("imp", self.cmb_imp_mode, self.cmb_imp_plan, self.inp_imp_rate, self.inp_imp_desc),
            ("exp", self.cmb_exp_mode, self.cmb_exp_plan, self.inp_exp_rate, self.inp_exp_desc),
        ):
            mode_val = saved.get(f"{side}_mode")
            if mode_val:
                idx = cmb_m.findData(mode_val)
                if idx >= 0:
                    cmb_m.setCurrentIndex(idx)
            plan_key = saved.get(f"{side}_plan_key", "")
            if plan_key:
                for i in range(cmb_p.count()):
                    pd = cmb_p.itemData(i)
                    if isinstance(pd, dict) and (pd.get("id") == plan_key or pd.get("code") == plan_key):
                        cmb_p.setCurrentIndex(i)
                        break
            if f"{side}_rate" in saved:
                inp_r.setText(str(saved[f"{side}_rate"]))
            if f"{side}_desc" in saved:
                inp_d.setText(str(saved[f"{side}_desc"]))
        if "imp_offpeak_rate" in saved:
            self.inp_imp_offpeak_rate.setText(str(saved["imp_offpeak_rate"]))
        if "imp_start" in saved:
            self.inp_imp_start.setText(str(saved["imp_start"]))
        if "imp_end" in saved:
            self.inp_imp_end.setText(str(saved["imp_end"]))
        self.chk_sec_exp.setChecked(bool(saved.get("sec_exp_enabled", False)))
        if "sec_exp_label" in saved:
            self.inp_sec_exp_label.setText(str(saved["sec_exp_label"]))
        if "sec_exp_rate" in saved:
            self.inp_sec_exp_rate.setText(str(saved["sec_exp_rate"]))
        self.chk_enable.setChecked(bool(saved.get("enabled", False)))

    def validatePage(self) -> bool:
        def _plan_key(cmb: QComboBox) -> str:
            d = cmb.currentData()
            return str(d.get("id") or d.get("code") or "") if isinstance(d, dict) else ""

        cur, _ = self.cmb_currency.currentData() or ("£", "p")
        _update_wizard_config(
            {
                "tariff_setup": {
                    "enabled": self.chk_enable.isChecked(),
                    "region": self.cmb_region.currentData() or "H",
                    "postcode": self.inp_postcode.text().strip().upper(),
                    "currency_symbol": cur,
                    "standing_charge_p": self.inp_standing.text().strip(),
                    "imp_mode": self.cmb_imp_mode.currentData() or "custom_flat",
                    "imp_plan_key": _plan_key(self.cmb_imp_plan),
                    "imp_rate": self.inp_imp_rate.text().strip(),
                    "imp_offpeak_rate": self.inp_imp_offpeak_rate.text().strip(),
                    "imp_start": self.inp_imp_start.text().strip(),
                    "imp_end": self.inp_imp_end.text().strip(),
                    "imp_desc": self.inp_imp_desc.text().strip(),
                    "exp_mode": self.cmb_exp_mode.currentData() or "preset",
                    "exp_plan_key": _plan_key(self.cmb_exp_plan),
                    "exp_rate": self.inp_exp_rate.text().strip(),
                    "exp_desc": self.inp_exp_desc.text().strip(),
                    "sec_exp_enabled": self.chk_sec_exp.isChecked(),
                    "sec_exp_label": self.inp_sec_exp_label.text().strip(),
                    "sec_exp_rate": self.inp_sec_exp_rate.text().strip(),
                }
            }
        )
        return super().validatePage()

    def _on_sec_exp_toggled(self, checked: bool) -> None:
        self.lbl_sec_exp_label.setVisible(checked)
        self.inp_sec_exp_label.setVisible(checked)
        self.lbl_sec_exp_rate.setVisible(checked)
        self.inp_sec_exp_rate.setVisible(checked)

    def _on_toggle_enable(self, checked: bool) -> None:
        self.container.setEnabled(checked)
        self.cmb_currency.setEnabled(checked)
        self._opacity_fx.setOpacity(1.0 if checked else 0.38)
        self._update_region_enabled()

    def _on_region_changed(self) -> None:
        if self.cmb_imp_mode.currentData() == "octopus_api":
            self._on_plan_change("imp")
        if self.cmb_exp_mode.currentData() == "octopus_api":
            self._on_plan_change("exp")

    def _populate_presets(self, side: str) -> None:
        key = "import" if side == "imp" else "export"
        cmb = self.cmb_imp_plan if side == "imp" else self.cmb_exp_plan
        cmb.blockSignals(True)
        cmb.clear()
        for p in UK_TARIFF_PRESETS[key]:
            cmb.addItem(f"{p['supplier']} — {p['name']}", p)
        cmb.blockSignals(False)
        self._on_plan_change(side)

    def _populate_octopus(self, side: str) -> None:
        cmb = self.cmb_imp_plan if side == "imp" else self.cmb_exp_plan
        cmb.blockSignals(True)
        cmb.clear()
        if not self._octopus_data:
            cmb.addItem("Fetching live Octopus products…", None)
            cmb.blockSignals(False)
            self._ensure_octopus_products()
            return
        key = "import_products" if side == "imp" else "export_products"
        for p in self._octopus_data.get(key, []):
            cmb.addItem(f"{p['display_name']} ({p['code']})", p)
        cmb.blockSignals(False)
        self._on_plan_change(side)

    def _ensure_octopus_products(self) -> None:
        if self._oct_worker and self._oct_worker.isRunning():
            return
        self._oct_worker = _OctopusFetchWorker()
        self._oct_worker.loaded.connect(self._on_octopus_loaded)
        self._oct_worker.failed.connect(lambda err: self.lbl_pc_status.setText(f"Octopus fetch failed: {err}"))
        self._oct_worker.start()

    def _on_octopus_loaded(self, data: dict) -> None:
        self._octopus_data = data
        if self.cmb_imp_mode.currentData() == "octopus_api":
            self._populate_octopus("imp")
        if self.cmb_exp_mode.currentData() == "octopus_api":
            self._populate_octopus("exp")

    def _on_mode_change(self, side: str) -> None:
        mode = (self.cmb_imp_mode if side == "imp" else self.cmb_exp_mode).currentData()
        cmb = self.cmb_imp_plan if side == "imp" else self.cmb_exp_plan
        lbl_plan = self.lbl_imp_plan if side == "imp" else self.lbl_exp_plan
        rate_inp = self.inp_imp_rate if side == "imp" else self.inp_exp_rate
        lbl_rate = self.lbl_imp_rate if side == "imp" else self.lbl_exp_rate

        show_plan = mode in ("preset", "octopus_api")
        lbl_plan.setVisible(show_plan)
        cmb.setVisible(show_plan)

        if side == "imp":
            self.lbl_imp_offpeak.setVisible(mode == "custom_dual")
            self.wid_imp_offpeak.setVisible(mode == "custom_dual")
            self.inp_standing.setReadOnly(mode == "octopus_api")

        rate_inp.setReadOnly(mode == "octopus_api")
        if mode == "octopus_api":
            lbl_rate.setText("Current Live Rate (p/kWh):" if side == "imp" else "Current Live Export (p/kWh):")
            self._populate_octopus(side)
        elif mode == "preset":
            lbl_rate.setText("Day / Default Rate (p/kWh):" if side == "imp" else "Export Rate (p/kWh):")
            self._populate_presets(side)
        elif mode == "custom_dual":
            lbl_rate.setText("Day Rate (p/kWh):")
        else:
            lbl_rate.setText("Flat Rate (p/kWh):" if side == "imp" else "Export Rate (p/kWh):")
        self._update_region_enabled()
        self.container.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()

    def _update_region_enabled(self) -> None:
        uses_octopus = self.chk_enable.isChecked() and (
            self.cmb_imp_mode.currentData() == "octopus_api"
            or self.cmb_exp_mode.currentData() == "octopus_api"
        )
        for w in (self.lbl_region, self.cmb_region, self.lbl_postcode, self.inp_postcode, self.btn_lookup, self.lbl_pc_status):
            w.setEnabled(uses_octopus)

    def _on_plan_change(self, side: str) -> None:
        mode = (self.cmb_imp_mode if side == "imp" else self.cmb_exp_mode).currentData()
        cmb = self.cmb_imp_plan if side == "imp" else self.cmb_exp_plan
        p = cmb.currentData()
        if not isinstance(p, dict):
            return

        rate_inp = self.inp_imp_rate if side == "imp" else self.inp_exp_rate
        if mode == "preset":
            rate_inp.setText(f"{float(p.get('default_rate_p', 0.0)):.2f}")
            if side == "imp":
                if "standing_charge_p" in p:
                    self.inp_standing.setText(f"{float(p['standing_charge_p']):.2f}")
                wins = p.get("windows") or []
                has_win = len(wins) > 0
                self.lbl_imp_offpeak.setVisible(has_win)
                self.wid_imp_offpeak.setVisible(has_win)
                if has_win:
                    w = wins[0]
                    self.inp_imp_offpeak_rate.setText(f"{float(w.get('rate_p', 7.0)):.2f}")
                    self.inp_imp_start.setText(str(w.get("start", "00:00")))
                    self.inp_imp_end.setText(str(w.get("end", "07:00")))
                self.container.updateGeometry()
                if self.layout() is not None:
                    self.layout().activate()
        elif mode == "octopus_api":
            prod_code = str(p.get("code", ""))
            region = str(self.cmb_region.currentData() or "H")
            if not prod_code:
                return
            rate_inp.setText("Fetching…")
            if side == "imp":
                self.inp_standing.setText("Fetching…")
            worker = _OctopusRateWorker(side, prod_code, region)
            self._rate_workers[side] = worker
            worker.loaded.connect(self._on_octopus_rate_loaded)
            worker.failed.connect(self._on_octopus_rate_failed)
            worker.start()

    def _on_octopus_rate_loaded(self, side: str, info: dict) -> None:
        mode = (self.cmb_imp_mode if side == "imp" else self.cmb_exp_mode).currentData()
        if mode != "octopus_api":
            return
        rate_inp = self.inp_imp_rate if side == "imp" else self.inp_exp_rate
        cr = info.get("current_rate_p")
        rate_inp.setText(f"{float(cr):.2f}" if cr is not None else "Live API")
        if side == "imp":
            sc = info.get("standing_charge_p")
            if sc is not None:
                self.inp_standing.setText(f"{float(sc):.2f}")

    def _on_octopus_rate_failed(self, side: str, err: str) -> None:
        rate_inp = self.inp_imp_rate if side == "imp" else self.inp_exp_rate
        rate_inp.setText("Sync on Host")
        if side == "imp" and self.inp_standing.text() == "Fetching…":
            self.inp_standing.setText("60.00")

    def _lookup_postcode(self) -> None:
        pc = self.inp_postcode.text().strip()
        if not pc:
            self.lbl_pc_status.setText("Enter a UK postcode first.")
            self.lbl_pc_status.setVisible(True)
            return
        self.btn_lookup.setEnabled(False)
        self.lbl_pc_status.setText("Looking up DNO region…")
        self.lbl_pc_status.setVisible(True)
        self._pc_worker = _PostcodeWorker(pc)
        self._pc_worker.resolved.connect(self._on_postcode_resolved)
        self._pc_worker.failed.connect(self._on_postcode_failed)
        self._pc_worker.start()

    def _on_postcode_resolved(self, region: str) -> None:
        self.btn_lookup.setEnabled(True)
        idx = self.cmb_region.findData(region)
        if idx >= 0:
            self.cmb_region.setCurrentIndex(idx)
        self.lbl_pc_status.setText(f"✓ Detected Region {region} — {UK_GSP_REGIONS.get(region, region)}")

    def _on_postcode_failed(self, err: str) -> None:
        self.btn_lookup.setEnabled(True)
        self.lbl_pc_status.setText(f"Lookup failed: {err}")

    def build_tariff_config(self) -> dict | None:
        if not self.chk_enable.isChecked():
            return None
        cur, sub = self.cmb_currency.currentData() or ("£", "p")
        try:
            standing = float(self.inp_standing.text().strip() or "60.00")
        except ValueError:
            standing = 60.0

        def _side(side: str) -> dict:
            mode = (self.cmb_imp_mode if side == "imp" else self.cmb_exp_mode).currentData()
            cmb = self.cmb_imp_plan if side == "imp" else self.cmb_exp_plan
            rate_inp = self.inp_imp_rate if side == "imp" else self.inp_exp_rate
            try:
                default_rate = float(rate_inp.text().strip() or "0")
            except ValueError:
                default_rate = 24.5 if side == "imp" else 15.0
            data = cmb.currentData()
            desc = (self.inp_imp_desc if side == "imp" else self.inp_exp_desc).text().strip()
            if mode == "octopus_api" and isinstance(data, dict):
                return {
                    "mode": "octopus_api",
                    "preset_id": "",
                    "label": f"{data.get('display_name', data.get('code', ''))}",
                    "description": desc,
                    "octopus_product_code": data.get("code", ""),
                    "octopus_tariff_code": "",
                    "default_rate_p": default_rate,
                    "windows": [],
                }
            if mode == "preset" and isinstance(data, dict):
                wins = list(data.get("windows", []))
                if side == "imp" and wins:
                    try:
                        op_rate = float(self.inp_imp_offpeak_rate.text().strip() or wins[0].get("rate_p", 7.0))
                    except ValueError:
                        op_rate = float(wins[0].get("rate_p", 7.0))
                    wins[0] = {
                        "start": self.inp_imp_start.text().strip() or wins[0].get("start", "00:00"),
                        "end": self.inp_imp_end.text().strip() or wins[0].get("end", "07:00"),
                        "rate_p": op_rate,
                        "label": wins[0].get("label", "Off-Peak"),
                    }
                return {
                    "mode": "preset",
                    "preset_id": data.get("id", ""),
                    "label": f"{data.get('supplier', '')} — {data.get('name', '')}",
                    "description": desc,
                    "octopus_product_code": "",
                    "octopus_tariff_code": "",
                    "default_rate_p": default_rate,
                    "windows": wins,
                }
            if mode == "custom_dual" and side == "imp":
                try:
                    op_rate = float(self.inp_imp_offpeak_rate.text().strip() or "7.0")
                except ValueError:
                    op_rate = 7.0
                return {
                    "mode": "custom",
                    "preset_id": "",
                    "label": "Custom Dual Rate",
                    "description": desc,
                    "octopus_product_code": "",
                    "octopus_tariff_code": "",
                    "default_rate_p": default_rate,
                    "windows": [
                        {
                            "start": self.inp_imp_start.text().strip() or "00:00",
                            "end": self.inp_imp_end.text().strip() or "07:00",
                            "rate_p": op_rate,
                            "label": "Off-Peak",
                        }
                    ],
                }
            return {
                "mode": "custom",
                "preset_id": "",
                "label": "Custom Flat Rate",
                "description": desc,
                "octopus_product_code": "",
                "octopus_tariff_code": "",
                "default_rate_p": default_rate,
                "windows": [],
            }

        try:
            sec_exp_rate = float(self.inp_sec_exp_rate.text().strip() or "100.0")
        except ValueError:
            sec_exp_rate = 100.0

        return {
            "currency_symbol": cur,
            "sub_unit_symbol": sub,
            "region": self.cmb_region.currentData() or "H",
            "postcode": self.inp_postcode.text().strip().upper(),
            "standing_charge_p": standing,
            "import_tariff": _side("imp"),
            "export_tariff": _side("exp"),
            "secondary_export_enabled": self.chk_sec_exp.isChecked(),
            "secondary_export_label": self.inp_sec_exp_label.text().strip() or "Axle VPP Export",
            "secondary_export_rate_p": sec_exp_rate,
            "last_octopus_sync": "",
        }


class SolarForecastSetupPage(QWizardPage):
    _AZIMUTH_PRESETS = [
        ("South (180°)", 180.0),
        ("South-East (135°)", 135.0),
        ("South-West (225°)", 225.0),
        ("East (90°)", 90.0),
        ("West (270°)", 270.0),
        ("North-East (45°)", 45.0),
        ("North-West (315°)", 315.0),
        ("North (0°)", 0.0),
        ("Custom", -1.0),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 5: Solar Forecasting via Open-Meteo (Optional)")
        self.setSubTitle(
            "Pre-configure your solar array location & roof geometry for Open-Meteo forecasting, "
            "or leave unchecked to configure later in the web interface."
        )

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        self.chk_enable = QCheckBox("Configure / overwrite Solar Forecasting (Open-Meteo) settings on target host")
        self.chk_enable.setChecked(False)
        self.chk_enable.toggled.connect(self._on_toggle_enable)
        layout.addWidget(self.chk_enable)

        self.container = QWidget()
        self.container.setEnabled(False)
        self._opacity_fx = QGraphicsOpacityEffect(self.container)
        self._opacity_fx.setOpacity(0.38)
        self.container.setGraphicsEffect(self._opacity_fx)
        cl = QVBoxLayout(self.container)
        cl.setContentsMargins(0, 0, 4, 0)
        cl.setSpacing(10)

        # Instructions Box
        grp_help = QGroupBox("How to Determine Your Solar Parameters")
        hl = QVBoxLayout(grp_help)
        hl.setContentsMargins(14, 18, 14, 12)
        lbl_help = QLabel(
            "• <b>Latitude &amp; Longitude:</b> Open <b>Google Maps</b>, right-click on your house/roof, and click the "
            "coordinates at the top of the menu to copy them (e.g. <code>51.5074, -0.1278</code>). "
            "You can paste both directly into Latitude to auto-fill Longitude.<br>"
            "• <b>Array Capacity (kWp):</b> Total rated DC power of your panels "
            "(e.g. 10 × 400W panels = <code>4.0 kWp</code>). Check your MCS certificate or inverter paperwork.<br>"
            "• <b>Roof Tilt (°):</b> Panel angle from horizontal (<code>0°</code> = flat, <code>90°</code> = vertical). "
            "Typical UK pitched roofs are <code>30°–40°</code> (default <code>35°</code>).<br>"
            "• <b>Azimuth (°):</b> Compass direction the panels face (<code>180°</code> = Due South, "
            "<code>90°</code> = East, <code>270°</code> = West, <code>0°</code> = North).<br>"
            "<i>Tip: As actual solar data is recorded, an adaptive efficiency factor automatically calibrates future forecasts.</i>"
        )
        lbl_help.setWordWrap(True)
        lbl_help.setTextFormat(Qt.RichText)
        lbl_help.setStyleSheet("color: #CBD5E1; font-size: 12px; line-height: 1.45;")
        hl.addWidget(lbl_help)
        cl.addWidget(grp_help)

        row_h = 34

        # Location & Primary Array
        grp_loc = QGroupBox("Location && Primary Solar Array")
        gl = QGridLayout(grp_loc)
        gl.setVerticalSpacing(8)
        gl.setHorizontalSpacing(10)
        gl.setContentsMargins(14, 18, 14, 12)
        gl.setColumnMinimumWidth(0, 180)
        gl.setColumnStretch(1, 1)

        self.edt_lat = QLineEdit()
        self.edt_lat.setFixedHeight(row_h)
        self.edt_lat.setPlaceholderText("e.g. 51.5074 (or paste 'lat, lon')")
        self.edt_lat.textChanged.connect(self._on_lat_text_changed)

        self.edt_lon = QLineEdit()
        self.edt_lon.setFixedHeight(row_h)
        self.edt_lon.setPlaceholderText("e.g. -0.1278")

        self.spn_cap = QDoubleSpinBox()
        self.spn_cap.setFixedHeight(row_h)
        self.spn_cap.setRange(0.1, 200.0)
        self.spn_cap.setDecimals(2)
        self.spn_cap.setSingleStep(0.5)
        self.spn_cap.setSuffix(" kWp")
        self.spn_cap.setValue(5.0)

        self.spn_tilt = QDoubleSpinBox()
        self.spn_tilt.setFixedHeight(row_h)
        self.spn_tilt.setRange(0.0, 90.0)
        self.spn_tilt.setDecimals(1)
        self.spn_tilt.setSuffix(" °")
        self.spn_tilt.setValue(35.0)

        az_row = QHBoxLayout()
        az_row.setSpacing(8)
        self.cmb_az = QComboBox()
        self.cmb_az.setFixedHeight(row_h)
        for label, deg in self._AZIMUTH_PRESETS:
            self.cmb_az.addItem(label, deg)
        self.spn_az = QDoubleSpinBox()
        self.spn_az.setFixedHeight(row_h)
        self.spn_az.setRange(0.0, 360.0)
        self.spn_az.setDecimals(1)
        self.spn_az.setSuffix(" °")
        self.spn_az.setValue(180.0)
        self.cmb_az.currentIndexChanged.connect(lambda: self._sync_az_from_combo(self.cmb_az, self.spn_az))
        self.spn_az.valueChanged.connect(lambda v: self._sync_combo_from_az(self.cmb_az, v))
        az_row.addWidget(self.cmb_az, 1)
        az_row.addWidget(self.spn_az)

        gl.addWidget(QLabel("Latitude / Longitude:"), 0, 0)
        coord_row = QHBoxLayout()
        coord_row.setSpacing(8)
        coord_row.addWidget(self.edt_lat, 1)
        coord_row.addWidget(self.edt_lon, 1)
        gl.addLayout(coord_row, 0, 1)

        gl.addWidget(QLabel("Array Peak Capacity:"), 1, 0)
        gl.addWidget(self.spn_cap, 1, 1)
        gl.addWidget(QLabel("Roof Tilt Angle:"), 2, 0)
        gl.addWidget(self.spn_tilt, 2, 1)
        gl.addWidget(QLabel("Panel Azimuth (Compass):"), 3, 0)
        gl.addLayout(az_row, 3, 1)
        cl.addWidget(grp_loc)

        # Optional Split Roof (String 2)
        grp_a2 = QGroupBox("Optional Second Roof / Split String (e.g. East + West)")
        a2l = QGridLayout(grp_a2)
        a2l.setVerticalSpacing(8)
        a2l.setHorizontalSpacing(10)
        a2l.setContentsMargins(14, 18, 14, 12)
        a2l.setColumnMinimumWidth(0, 180)
        a2l.setColumnStretch(1, 1)

        self.chk_array2 = QCheckBox("Enable Second Array / String 2")
        self.chk_array2.setChecked(False)
        self.chk_array2.toggled.connect(self._on_toggle_array2)
        a2l.addWidget(self.chk_array2, 0, 0, 1, 2)

        self.spn_cap2 = QDoubleSpinBox()
        self.spn_cap2.setFixedHeight(row_h)
        self.spn_cap2.setRange(0.1, 200.0)
        self.spn_cap2.setDecimals(2)
        self.spn_cap2.setSingleStep(0.5)
        self.spn_cap2.setSuffix(" kWp")
        self.spn_cap2.setValue(2.0)

        self.spn_tilt2 = QDoubleSpinBox()
        self.spn_tilt2.setFixedHeight(row_h)
        self.spn_tilt2.setRange(0.0, 90.0)
        self.spn_tilt2.setDecimals(1)
        self.spn_tilt2.setSuffix(" °")
        self.spn_tilt2.setValue(35.0)

        az2_row = QHBoxLayout()
        az2_row.setSpacing(8)
        self.cmb_az2 = QComboBox()
        self.cmb_az2.setFixedHeight(row_h)
        for label, deg in self._AZIMUTH_PRESETS:
            self.cmb_az2.addItem(label, deg)
        idx_w = self.cmb_az2.findData(270.0)
        if idx_w >= 0:
            self.cmb_az2.setCurrentIndex(idx_w)
        self.spn_az2 = QDoubleSpinBox()
        self.spn_az2.setFixedHeight(row_h)
        self.spn_az2.setRange(0.0, 360.0)
        self.spn_az2.setDecimals(1)
        self.spn_az2.setSuffix(" °")
        self.spn_az2.setValue(270.0)
        self.cmb_az2.currentIndexChanged.connect(lambda: self._sync_az_from_combo(self.cmb_az2, self.spn_az2))
        self.spn_az2.valueChanged.connect(lambda v: self._sync_combo_from_az(self.cmb_az2, v))
        az2_row.addWidget(self.cmb_az2, 1)
        az2_row.addWidget(self.spn_az2)

        a2l.addWidget(QLabel("String 2 Capacity:"), 1, 0)
        a2l.addWidget(self.spn_cap2, 1, 1)
        a2l.addWidget(QLabel("String 2 Tilt Angle:"), 2, 0)
        a2l.addWidget(self.spn_tilt2, 2, 1)
        a2l.addWidget(QLabel("String 2 Azimuth:"), 3, 0)
        a2l.addLayout(az2_row, 3, 1)
        self._on_toggle_array2(False)
        cl.addWidget(grp_a2)
        cl.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setWidget(self.container)
        layout.addWidget(scroll, 1)
        self._load_saved_solar_setup()

    def _load_saved_solar_setup(self) -> None:
        saved = _load_wizard_config().get("solar_forecast_setup")
        if not isinstance(saved, dict):
            return
        if "latitude" in saved:
            self.edt_lat.setText(str(saved["latitude"]))
        if "longitude" in saved:
            self.edt_lon.setText(str(saved["longitude"]))
        if "capacity_kwp" in saved:
            self.spn_cap.setValue(float(saved["capacity_kwp"]))
        if "tilt_deg" in saved:
            self.spn_tilt.setValue(float(saved["tilt_deg"]))
        if "azimuth_deg" in saved:
            self.spn_az.setValue(float(saved["azimuth_deg"]))
        self.chk_array2.setChecked(bool(saved.get("array2_enabled", False)))
        if "array2_capacity_kwp" in saved and float(saved["array2_capacity_kwp"]) > 0:
            self.spn_cap2.setValue(float(saved["array2_capacity_kwp"]))
        if "array2_tilt_deg" in saved:
            self.spn_tilt2.setValue(float(saved["array2_tilt_deg"]))
        if "array2_azimuth_deg" in saved:
            self.spn_az2.setValue(float(saved["array2_azimuth_deg"]))
        self.chk_enable.setChecked(bool(saved.get("enabled", False)))

    def _on_toggle_enable(self, checked: bool) -> None:
        self.container.setEnabled(checked)
        self._opacity_fx.setOpacity(1.0 if checked else 0.38)

    def _on_toggle_array2(self, checked: bool) -> None:
        for w in (self.spn_cap2, self.spn_tilt2, self.cmb_az2, self.spn_az2):
            w.setEnabled(checked)

    def _on_lat_text_changed(self, text: str) -> None:
        if "," in text:
            parts = [p.strip() for p in text.split(",", 1)]
            if len(parts) == 2 and parts[0] and parts[1]:
                try:
                    float(parts[0])
                    float(parts[1])
                    self.edt_lat.blockSignals(True)
                    self.edt_lat.setText(parts[0])
                    self.edt_lat.blockSignals(False)
                    self.edt_lon.setText(parts[1])
                except ValueError:
                    pass

    @staticmethod
    def _sync_az_from_combo(cmb: QComboBox, spn: QDoubleSpinBox) -> None:
        deg = float(cmb.currentData())
        if deg >= 0:
            spn.blockSignals(True)
            spn.setValue(deg)
            spn.blockSignals(False)

    @staticmethod
    def _sync_combo_from_az(cmb: QComboBox, val: float) -> None:
        idx = cmb.findData(round(val, 1))
        cmb.blockSignals(True)
        if idx >= 0:
            cmb.setCurrentIndex(idx)
        else:
            custom_idx = cmb.findData(-1.0)
            if custom_idx >= 0:
                cmb.setCurrentIndex(custom_idx)
        cmb.blockSignals(False)

    def validatePage(self) -> bool:
        if not self.chk_enable.isChecked():
            _update_wizard_config(
                {
                    "solar_forecast_setup": {
                        "enabled": False,
                        "latitude": self.edt_lat.text().strip(),
                        "longitude": self.edt_lon.text().strip(),
                        "capacity_kwp": round(self.spn_cap.value(), 2),
                        "tilt_deg": round(self.spn_tilt.value(), 1),
                        "azimuth_deg": round(self.spn_az.value(), 1),
                        "array2_enabled": self.chk_array2.isChecked(),
                        "array2_capacity_kwp": round(self.spn_cap2.value(), 2),
                        "array2_tilt_deg": round(self.spn_tilt2.value(), 1),
                        "array2_azimuth_deg": round(self.spn_az2.value(), 1),
                    }
                }
            )
            return True
        try:
            lat = float(self.edt_lat.text().strip())
            lon = float(self.edt_lon.text().strip())
        except ValueError:
            QMessageBox.warning(
                self,
                "Invalid Coordinates",
                "Please enter valid numeric Latitude and Longitude values (e.g. 51.5074 and -0.1278), "
                "or uncheck Solar Forecasting to configure it later in the web interface.",
            )
            return False
        if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            QMessageBox.warning(
                self,
                "Coordinates Out of Range",
                "Latitude must be between -90 and 90, and Longitude must be between -180 and 180.",
            )
            return False
        _update_wizard_config(
            {
                "solar_forecast_setup": {
                    "enabled": True,
                    "latitude": round(lat, 6),
                    "longitude": round(lon, 6),
                    "capacity_kwp": round(self.spn_cap.value(), 2),
                    "tilt_deg": round(self.spn_tilt.value(), 1),
                    "azimuth_deg": round(self.spn_az.value(), 1),
                    "array2_enabled": self.chk_array2.isChecked(),
                    "array2_capacity_kwp": round(self.spn_cap2.value(), 2),
                    "array2_tilt_deg": round(self.spn_tilt2.value(), 1),
                    "array2_azimuth_deg": round(self.spn_az2.value(), 1),
                }
            }
        )
        return True

    def build_solar_forecast_config(self) -> dict | None:
        if not self.chk_enable.isChecked():
            return None
        lat = float(self.edt_lat.text().strip())
        lon = float(self.edt_lon.text().strip())
        return {
            "enabled": True,
            "latitude": round(lat, 6),
            "longitude": round(lon, 6),
            "capacity_kwp": round(self.spn_cap.value(), 2),
            "tilt_deg": round(self.spn_tilt.value(), 1),
            "azimuth_deg": round(self.spn_az.value(), 1),
            "array2_enabled": self.chk_array2.isChecked(),
            "array2_capacity_kwp": round(self.spn_cap2.value(), 2) if self.chk_array2.isChecked() else 0.0,
            "array2_tilt_deg": round(self.spn_tilt2.value(), 1),
            "array2_azimuth_deg": round(self.spn_az2.value(), 1),
            "base_efficiency": 0.85,
            "forecast_days": 7,
            "last_sync_at": "",
            "last_sync_error": "",
        }

    def nextId(self) -> int:
        if self.wizard() is not None and self.wizard().property("target_os") == "windows":
            return PAGE_DEPLOY
        return PAGE_CREDS


class WindowsDeployWorker(QThread):
    log_line = Signal(str)
    progress = Signal(int)
    finished_deploy = Signal(bool, str, str, str)

    def __init__(
        self,
        *,
        port: int,
        replace_iis: bool,
        add_firewall_rule: bool,
        wipe_existing_data: bool,
        tariff_config_dict: dict | None = None,
        solar_forecast_config_dict: dict | None = None,
    ) -> None:
        super().__init__()
        self.port = port
        self.replace_iis = replace_iis
        self.add_firewall_rule = add_firewall_rule
        self.wipe_existing_data = wipe_existing_data
        self.tariff_config_dict = tariff_config_dict
        self.solar_forecast_config_dict = solar_forecast_config_dict

    def run(self) -> None:
        try:
            res = deploy_windows.install_windows_service(
                port=self.port,
                replace_iis=self.replace_iis,
                add_firewall_rule=self.add_firewall_rule,
                wipe_existing_data=self.wipe_existing_data,
                tariff_config_dict=self.tariff_config_dict,
                solar_forecast_config_dict=self.solar_forecast_config_dict,
                log_cb=self.log_line.emit,
                progress_cb=self.progress.emit,
            )
            self.finished_deploy.emit(True, res["local_url"], "", "")
        except Exception as exc:
            self.log_line.emit(f"\n[ERROR] {exc}")
            self.finished_deploy.emit(False, "", "", "")


class DeployProgressPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Step 7: Provisioning & Installing GivEnergy Web Service")
        self.setSubTitle("Configuring SD-safe RAM logging, Python environment, Tailscale, and systemd service.")
        self._worker: DeployWorker | None = None
        self._done_ok = False
        self._ts_url = ""

        layout = QVBoxLayout(self)
        self.pbar = QProgressBar()
        self.pbar.setRange(0, 100)
        layout.addWidget(self.pbar)

        self.btn_ts_login = QPushButton("🔗 Open Tailscale Login Link in Browser")
        self.btn_ts_login.setObjectName("primaryBtn")
        self.btn_ts_login.setVisible(False)
        self.btn_ts_login.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self._ts_url)))
        layout.addWidget(self.btn_ts_login)

        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        layout.addWidget(self.log_box, 1)

        self.btn_retry = QPushButton("↻ Retry Deployment")
        self.btn_retry.setVisible(False)
        self.btn_retry.clicked.connect(self.start_deploy)
        layout.addWidget(self.btn_retry)

    def isComplete(self) -> bool:
        return self._done_ok

    def initializePage(self) -> None:
        target_os = self.wizard().property("target_os") if self.wizard() is not None else "pi"
        if target_os == "windows":
            self.setSubTitle("Installing Windows Service, configuring firewall, and registering in Windows Settings.")
        elif target_os == "linux":
            self.setSubTitle("Configuring system logging, Python environment, Tailscale, and systemd service.")
        else:
            self.setSubTitle("Configuring SD-safe RAM logging, Python environment, Tailscale, and systemd service.")
        self._done_ok = False
        self.btn_ts_login.setVisible(False)
        self.btn_retry.setVisible(False)
        self.log_box.clear()
        self.pbar.setValue(0)
        self.completeChanged.emit()
        self.start_deploy()

    def start_deploy(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        self.btn_retry.setVisible(False)
        tariff_page = self.wizard().page(PAGE_TARIFF)
        tariff_cfg = tariff_page.build_tariff_config() if hasattr(tariff_page, "build_tariff_config") else None
        solar_page = self.wizard().page(PAGE_SOLAR)
        solar_cfg = solar_page.build_solar_forecast_config() if hasattr(solar_page, "build_solar_forecast_config") else None
        target_os = self.wizard().property("target_os") if self.wizard() is not None else "pi"

        if target_os == "windows":
            win_page = self.wizard().page(PAGE_WIN_PREP)
            self._worker = WindowsDeployWorker(
                port=win_page.selected_port() if hasattr(win_page, "selected_port") else 80,
                replace_iis=win_page.replace_iis() if hasattr(win_page, "replace_iis") else False,
                add_firewall_rule=bool(win_page.chk_firewall.isChecked()) if hasattr(win_page, "chk_firewall") else True,
                wipe_existing_data=bool(win_page.chk_win_wipe.isChecked()) if hasattr(win_page, "chk_win_wipe") else False,
                tariff_config_dict=tariff_cfg,
                solar_forecast_config_dict=solar_cfg,
            )
            self._worker.log_line.connect(self.log_box.append)
            self._worker.progress.connect(self.pbar.setValue)
            self._worker.finished_deploy.connect(self._on_finished)
            self._worker.start()
            return

        cred_page = self.wizard().page(PAGE_CREDS)
        storage_mode = cred_page.cmb_storage.currentData() if hasattr(cred_page, "cmb_storage") else "sd"
        http_port = cred_page.selected_port() if hasattr(cred_page, "selected_port") else 80
        remote_root = (
            cred_page.inp_remote_root.text().strip()
            if hasattr(cred_page, "inp_remote_root")
            else deploy_to_pi.REMOTE_ROOT
        )
        skip_os_tuning = bool(cred_page.chk_skip_os_tuning.isChecked()) if hasattr(cred_page, "chk_skip_os_tuning") else False
        self.wizard().deployed_port = http_port
        self._worker = DeployWorker(
            host=str(self.field("pi_host")).strip(),
            user=str(self.field("pi_user")).strip(),
            password=str(self.field("pi_pass")),
            install_tailscale=bool(self.field("install_ts")),
            tailscale_authkey="",
            storage_mode=storage_mode,
            wipe_existing_data=bool(self.field("wipe_data")),
            tariff_config_dict=tariff_cfg,
            solar_forecast_config_dict=solar_cfg,
            port=http_port,
            remote_root=remote_root,
            skip_os_tuning=skip_os_tuning,
        )
        self._worker.log_line.connect(self.log_box.append)
        self._worker.progress.connect(self.pbar.setValue)
        self._worker.tailscale_url.connect(self._on_ts_url)
        self._worker.finished_deploy.connect(self._on_finished)
        self._worker.start()

    def _on_ts_url(self, url: str) -> None:
        self._ts_url = url
        self.btn_ts_login.setText(f"🔗 Click to Link Pi to Tailscale: {url}")
        self.btn_ts_login.setVisible(True)

    def _on_finished(self, ok: bool, local_url: str, ts_ip: str, ts_dns: str) -> None:
        self._done_ok = ok
        self.wizard().deployed_local_url = local_url
        self.wizard().deployed_ts_ip = ts_ip
        self.wizard().deployed_ts_dns = ts_dns
        self.wizard().deployed_ts_auth_url = self._ts_url
        if not ok:
            self.btn_retry.setVisible(True)
        self.completeChanged.emit()


class FinishPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Deployment Complete!")
        self.setSubTitle("Your Raspberry Pi is now running the GivEnergy Local Control & Historic Telemetry service.")

        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        self.lbl_summary = QLabel()
        self.lbl_summary.setWordWrap(True)
        self.lbl_summary.setTextFormat(Qt.RichText)
        self.lbl_summary.setOpenExternalLinks(True)
        layout.addWidget(self.lbl_summary)

        self.btn_open = QPushButton("🌐 Open Deployed Site && Dashboard")
        self.btn_open.setObjectName("successBtn")
        self.btn_open.setFixedHeight(38)
        self.btn_open.clicked.connect(lambda: self._open_site())
        layout.addWidget(self.btn_open)

        self.btn_setup_tab = QPushButton("⚙ Open Directly to Property Setup (Auto-Discover Hardware)")
        self.btn_setup_tab.setObjectName("primaryBtn")
        self.btn_setup_tab.setFixedHeight(38)
        self.btn_setup_tab.clicked.connect(lambda: self._open_site("settings"))
        layout.addWidget(self.btn_setup_tab)
        layout.addStretch()

    def initializePage(self) -> None:
        w = self.wizard()
        target_os = w.property("target_os") if w is not None else "pi"
        if target_os == "windows":
            self.setSubTitle("This Windows PC is now running the GivEnergy Local Control Windows Service.")
        elif target_os == "linux":
            self.setSubTitle("Your Linux host is now running the GivEnergy Local Control & Historic Telemetry service.")
        else:
            self.setSubTitle("Your Raspberry Pi is now running the GivEnergy Local Control & Historic Telemetry service.")
        local_url = getattr(w, "deployed_local_url", "")
        ts_ip = getattr(w, "deployed_ts_ip", "")
        ts_dns = getattr(w, "deployed_ts_dns", "")
        ts_auth = getattr(w, "deployed_ts_auth_url", "")

        deployed_port = int(getattr(w, "deployed_port", 80) or 80)
        port_suffix = "" if deployed_port == 80 else f":{deployed_port}"
        lines = [
            f"<b>Local LAN Dashboard:</b> <a style='color:#60A5FA;' href='{local_url}'>{local_url}</a>",
        ]
        if ts_ip:
            ts_ip_url = f"http://{ts_ip}{port_suffix}"
            lines.append(f"<b>Tailscale IP (Remote):</b> <a style='color:#34D399;' href='{ts_ip_url}'>{ts_ip_url}</a>")
        if ts_dns:
            ts_dns_url = f"http://{ts_dns}{port_suffix}"
            lines.append(f"<b>Tailscale MagicDNS:</b> <a style='color:#34D399;' href='{ts_dns_url}'>{ts_dns_url}</a>")
            lines.append(
                f"<b>Tailscale Funnel (Public HTTPS + Bearer Auth):</b> "
                f"<a style='color:#38BDF8;' href='https://{ts_dns}'>https://{ts_dns}</a>"
            )
        if ts_auth and not ts_ip:
            lines.append(
                f"<b>Tailscale Pending Approval:</b> <a style='color:#FBBF24;' href='{ts_auth}'>{ts_auth}</a>"
            )
        lines.append(
            "<br><b>Next Step:</b> Open <b>⚙ Property Setup</b> below — your local network will be scanned "
            "automatically and any GivEnergy Inverter (<code>:8899</code>) or EV Charger (<code>:502</code>) "
            "found will be configured for you. You can also scan the <b>Android App Pairing QR Code</b> there "
            "to connect <code>givenergy-local-control.apk</code>."
        )
        self.lbl_summary.setText("<br>".join(lines))

    def _open_site(self, tab: str = "") -> None:
        url = getattr(self.wizard(), "deployed_local_url", "").rstrip("/")
        if not url:
            return
        if tab:
            url = f"{url}/?tab={tab}"
        QDesktopServices.openUrl(QUrl(url))


class UninstallWorker(QThread):
    log_line = Signal(str)
    finished_uninstall = Signal(bool, str)

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        backup_path: Path | None,
        reset_tailscale: bool,
    ) -> None:
        super().__init__()
        self.host = host
        self.user = user
        self.password = password
        self.backup_path = backup_path
        self.reset_tailscale = reset_tailscale

    def run(self) -> None:
        try:
            if self.backup_path is not None:
                self.log_line.emit("=== Step 1/2: Taking Backup Before Uninstall ===")
                uninstall_pi.backup_from_pi(
                    self.host,
                    self.user,
                    self.password,
                    self.backup_path,
                    log_cb=self.log_line.emit,
                )
            self.log_line.emit("=== Step 2/2: Removing GivEnergy Local Control from Raspberry Pi ===")
            uninstall_pi.uninstall_from_pi(
                self.host,
                self.user,
                self.password,
                reset_tailscale_funnel=self.reset_tailscale,
                log_cb=self.log_line.emit,
            )
            self.finished_uninstall.emit(True, "Uninstall completed successfully.")
        except Exception as exc:
            self.log_line.emit(f"[ERROR] {exc}")
            self.finished_uninstall.emit(False, str(exc))


class UninstallPiDialog(QDialog):
    def __init__(self, initial_ip: str = "", target_os: str = "pi", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.target_os = target_os
        host_noun = "Linux Host" if target_os == "linux" else "Raspberry Pi"
        self.setWindowTitle(f"Uninstall GivEnergy Local Control from {host_noun}")
        self.resize(560, 440)
        self.uninstalled = False
        self._worker: UninstallWorker | None = None

        saved = _load_wizard_config()
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel(
            "This will stop and remove <b>givenergy-web.service</b>, remove system service rules, "
            f"and delete <code>/opt/givenergy-web</code> from the target {host_noun}."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        target_ip = initial_ip or str(saved.get("pi_host", ""))
        host_creds = _get_saved_host_creds(saved, target_ip)
        self.ip_edit = QLineEdit(target_ip)
        self.ip_edit.setPlaceholderText("e.g. 192.168.1.50")
        self.user_edit = QLineEdit(str(host_creds.get("pi_user", "") or ""))
        self.pass_edit = QLineEdit(str(host_creds.get("pi_pass", "")))
        self.pass_edit.setEchoMode(QLineEdit.Password)
        self.ip_edit.editingFinished.connect(self._load_creds_for_ip)
        self.chk_reset_ts = QCheckBox(f"Also reset Tailscale Funnel configuration on the {host_noun}")
        form.addRow(f"{host_noun} IP / Hostname:", self.ip_edit)
        form.addRow("SSH Username:", self.user_edit)
        form.addRow("SSH Password:", self.pass_edit)
        form.addRow("", self.chk_reset_ts)
        layout.addLayout(form)

        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMinimumHeight(170)
        self.log_box.setPlaceholderText("Uninstall progress log will appear here...")
        layout.addWidget(self.log_box, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.reject)
        self.btn_start = QPushButton("🗑 Uninstall...")
        self.btn_start.setObjectName("dangerBtn")
        self.btn_start.clicked.connect(self._on_start_clicked)
        btn_row.addWidget(self.btn_close)
        btn_row.addWidget(self.btn_start)
        layout.addLayout(btn_row)

    def _load_creds_for_ip(self) -> None:
        creds = _get_saved_host_creds(_load_wizard_config(), self.ip_edit.text())
        self.user_edit.setText(str(creds.get("pi_user", "") or ""))
        self.pass_edit.setText(str(creds.get("pi_pass", "")))

    def _on_start_clicked(self) -> None:
        host = self.ip_edit.text().strip()
        user = self.user_edit.text().strip() or "pi"
        password = self.pass_edit.text()
        if not host or not password:
            host_noun = "Linux host" if self.target_os == "linux" else "Raspberry Pi"
            QMessageBox.warning(self, "Missing Details", f"Please enter both the {host_noun} IP/hostname and SSH password.")
            return

        # 1. Confirmation
        confirm = QMessageBox.question(
            self,
            "Confirm Uninstall",
            f"Are you sure you want to uninstall GivEnergy Local Control from {host}?\n\n"
            "This will stop the web service and delete /opt/givenergy-web (including any on-device data).",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        # 2. Verify installation & data presence on the Pi before prompting for backup
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            install_info = uninstall_pi.check_pi_installation(host, user, password)
        except Exception as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Connection Failed", f"Could not connect to {user}@{host}:\n{exc}")
            return
        finally:
            QApplication.restoreOverrideCursor()

        if not install_info["installed"]:
            QMessageBox.information(
                self,
                "Nothing to Uninstall",
                f"GivEnergy Local Control does not appear to be installed on {host}.",
            )
            return

        # 3. Backup prompt (only if data/config files exist on the Pi)
        backup_path: Path | None = None
        if install_info["has_data"]:
            ask_backup = QMessageBox.question(
                self,
                "Take Backup First?",
                "Would you like to save a backup (.zip) of your configuration and historic database before removing the software?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if ask_backup == QMessageBox.Cancel:
                return
            if ask_backup == QMessageBox.Yes:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                default_name = f"givenergy-backup-{host}-{stamp}.zip"
                chosen, _ = QFileDialog.getSaveFileName(
                    self,
                    "Save Pre-Uninstall Backup",
                    default_name,
                    "Zip Archives (*.zip)",
                )
                if not chosen:
                    return
                backup_path = Path(chosen)

        # 3. Execute backup (if requested) + removal
        self.log_box.clear()
        self.btn_start.setEnabled(False)
        self.btn_close.setEnabled(False)
        self._worker = UninstallWorker(
            host=host,
            user=user,
            password=password,
            backup_path=backup_path,
            reset_tailscale=self.chk_reset_ts.isChecked(),
        )
        self._worker.log_line.connect(self.log_box.append)
        self._worker.finished_uninstall.connect(self._on_finished)
        self._worker.start()

    def _on_finished(self, ok: bool, msg: str) -> None:
        self.btn_close.setEnabled(True)
        self.btn_start.setEnabled(True)
        if ok:
            self.uninstalled = True
            QMessageBox.information(self, "Uninstall Complete", msg)
            self.accept()
        else:
            QMessageBox.critical(self, "Uninstall Failed", f"{msg}\n\nCheck the log output for details.")


class UninstallWindowsDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Uninstall GivEnergy Local Control (Windows Service)")
        self.resize(520, 360)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        lbl = QLabel(
            "This will stop and remove the <b>GivEnergyLocalControl</b> Windows Service, "
            "remove the Windows Firewall rule, remove the Windows Settings entry, and delete installed files."
        )
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        self.chk_remove_data = QCheckBox("Also delete %ProgramData%\\GivEnergyLocalControl (database && config)")
        self.chk_remove_data.setChecked(True)
        layout.addWidget(self.chk_remove_data)

        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("Uninstall progress log will appear here...")
        layout.addWidget(self.log_box, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.btn_close = QPushButton("Cancel")
        self.btn_close.clicked.connect(self.reject)
        self.btn_uninstall = QPushButton("🗑 Uninstall...")
        self.btn_uninstall.setObjectName("dangerBtn")
        self.btn_uninstall.clicked.connect(self._on_uninstall)
        btn_row.addWidget(self.btn_close)
        btn_row.addWidget(self.btn_uninstall)
        layout.addLayout(btn_row)

    def _on_uninstall(self) -> None:
        if not deploy_windows.is_admin():
            import ctypes

            exe = sys.executable
            params = "--uninstall-windows" if getattr(sys, "frozen", False) else f'"{Path(__file__).resolve()}" --uninstall-windows'
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
            if rc > 32:
                self.reject()
            else:
                QMessageBox.warning(self, "Administrator Required", "Administrator privileges are required to uninstall.")
            return

        confirm = QMessageBox.question(
            self,
            "Confirm Uninstall",
            "Are you sure you want to uninstall GivEnergy Local Control from this Windows PC?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        data_dir = deploy_windows.get_data_root() / "data"
        has_data = data_dir.exists() and any(data_dir.iterdir())
        if has_data:
            ask_b = QMessageBox.question(
                self,
                "Take Backup First?",
                "Would you like to save a backup (.zip) of your configuration and historic database before uninstalling?",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if ask_b == QMessageBox.Cancel:
                return
            if ask_b == QMessageBox.Yes:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                chosen, _ = QFileDialog.getSaveFileName(
                    self,
                    "Save Pre-Uninstall Backup",
                    f"givenergy-backup-windows-{stamp}.zip",
                    "Zip Archives (*.zip)",
                )
                if not chosen:
                    return
                try:
                    deploy_windows.backup_from_windows(Path(chosen), log_cb=self.log_box.append)
                except Exception as exc:
                    QMessageBox.critical(self, "Backup Failed", f"Backup failed:\n{exc}")
                    return

        self.btn_uninstall.setEnabled(False)
        self.btn_close.setEnabled(False)
        try:
            deploy_windows.uninstall_windows_service(
                remove_data=self.chk_remove_data.isChecked(),
                log_cb=self.log_box.append,
            )
            QMessageBox.information(self, "Uninstall Complete", "GivEnergy Local Control has been uninstalled.")
            self.accept()
        except Exception as exc:
            self.btn_uninstall.setEnabled(True)
            self.btn_close.setEnabled(True)
            QMessageBox.critical(self, "Uninstall Failed", str(exc))


def _app_icon() -> QIcon:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for rel in ("givenergy_web/static/icon.ico", "givenergy_web/static/icon-512.png"):
        p = base / rel
        if p.exists():
            return QIcon(str(p))
    return QIcon()


class GivEnergyDeploymentWizard(QWizard):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"GivEnergy Local Control Deployment Wizard v{APP_VERSION}")
        self.setWindowIcon(_app_icon())
        self.setWizardStyle(QWizard.ClassicStyle)
        self.resize(880, 830)
        self.setMinimumSize(850, 780)
        self.setProperty("target_os", "pi")
        self.deployed_local_url = ""
        self.deployed_ts_ip = ""
        self.deployed_ts_dns = ""
        self.deployed_ts_auth_url = ""

        self.setPage(PAGE_PLATFORM, TargetPlatformPage())
        self.setPage(PAGE_PI_PREP, OSPrepPage())
        self.setPage(PAGE_LINUX_PREP, LinuxPrepPage())
        self.setPage(PAGE_WIN_PREP, WindowsPrepPage())
        self.setPage(PAGE_DISCOVER, DiscoverPiPage())
        self.setPage(PAGE_TARIFF, TariffSetupPage())
        self.setPage(PAGE_SOLAR, SolarForecastSetupPage())
        self.setPage(PAGE_CREDS, CredentialsPage())
        self.setPage(PAGE_DEPLOY, DeployProgressPage())
        self.setPage(PAGE_FINISH, FinishPage())
        self.setStartId(PAGE_PLATFORM)
        self.currentIdChanged.connect(self._hide_top_back_arrow)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._hide_top_back_arrow()

    def _hide_top_back_arrow(self) -> None:
        for btn in self.findChildren(QAbstractButton):
            if btn.metaObject().className() == "QAbstractButton" and not btn.text() and not btn.objectName():
                btn.setFixedSize(0, 0)
                btn.hide()


def main() -> int:
    if "--service" in sys.argv:
        return windows_service.run_as_windows_service()
    if "--console" in sys.argv:
        return windows_service.run_console()

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setWindowIcon(_app_icon())
    app.setStyleSheet(WIZARD_STYLESHEET)

    if "--uninstall-windows" in sys.argv:
        dlg = UninstallWindowsDialog()
        dlg.show()
        return app.exec()

    wiz = GivEnergyDeploymentWizard()
    wiz.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
