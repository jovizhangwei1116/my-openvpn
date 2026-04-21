#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
GLOBAL_ALIYUN_PROFILE = "my-openvpn"
OFFSHORE_REGIONS: list[tuple[str, str]] = [
    ("ap-northeast-1", "Japan (Tokyo)"),
    ("ap-northeast-2", "Korea (Seoul)"),
    ("ap-southeast-1", "Singapore"),
    ("ap-southeast-3", "Malaysia (Kuala Lumpur)"),
    ("ap-southeast-5", "Indonesia (Jakarta)"),
    ("ap-southeast-6", "Philippines (Manila)"),
    ("ap-southeast-7", "Thailand (Bangkok)"),
    ("cn-hongkong", "Hong Kong"),
    ("us-west-1", "US (Silicon Valley)"),
    ("us-east-1", "US (Virginia)"),
    ("eu-west-1", "UK (London)"),
    ("eu-central-1", "Germany (Frankfurt)"),
    ("me-east-1", "UAE (Dubai)"),
    ("na-south-1", "Mexico"),
]


def ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{ts()}] {msg}")


def warn(msg: str) -> None:
    print(f"[WARN] {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    print(f"[ERROR] {msg}", file=sys.stderr)
    raise SystemExit(code)


def shell_quote(s: str) -> str:
    return shlex.quote(s)


def sanitize_slug(s: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", s.lower()).strip("-")
    slug = re.sub(r"-+", "-", slug)
    return slug or "openvpn-ecs"


def ensure_cmd(name: str) -> None:
    if not shutil_which(name):
        die(f"missing command: {name}")


def shutil_which(cmd: str) -> str | None:
    from shutil import which

    return which(cmd)


def run_cmd(
    cmd: list[str],
    *,
    check: bool = True,
    capture: bool = True,
    input_data: bytes | None = None,
    interactive: bool = False,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    if interactive:
        return subprocess.run(cmd, check=check)

    cp = subprocess.run(
        cmd,
        check=False,
        input=input_data,
        capture_output=capture,
        text=(input_data is None),
    )
    if check and cp.returncode != 0:
        stderr = cp.stderr.decode() if isinstance(cp.stderr, bytes) else cp.stderr
        stdout = cp.stdout.decode() if isinstance(cp.stdout, bytes) else cp.stdout
        msg = (stderr or stdout or "").strip()
        raise RuntimeError(f"{' '.join(cmd)} failed: {msg}")
    return cp


def read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        raise FileNotFoundError(f"target config not found: {path}")
    data: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def write_env_file(path: Path, values: dict[str, str], order: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    keys: list[str] = []
    for k in order:
        if k in values:
            keys.append(k)
            seen.add(k)
    rest = sorted(k for k in values.keys() if k not in seen)
    keys.extend(rest)
    lines = [f"{k}={values.get(k, '')}" for k in keys]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def first_non_empty(*vals: str) -> str:
    for v in vals:
        s = v.strip()
        if s:
            return s
    return ""


def parse_bool(s: str) -> bool:
    return s.strip().lower() in {"1", "true", "yes", "on"}


def parse_int(s: str, default: int) -> int:
    s = s.strip()
    if not s:
        return default
    try:
        return int(s)
    except ValueError:
        return default


def split_csv(csv: str) -> list[str]:
    return [x.strip() for x in csv.split(",") if x.strip()]


def choose_offshore_region_interactive() -> str:
    print("Please choose a region (overseas):")
    for i, (region_id, label) in enumerate(OFFSHORE_REGIONS, start=1):
        print(f"  {i:>2}. {region_id:<16} {label}")

    if not sys.stdin.isatty():
        die("missing --region-id and no interactive terminal available")

    while True:
        raw = input("Select region number: ").strip()
        if not raw:
            continue
        if not raw.isdigit():
            print("Invalid input, enter a number.")
            continue
        idx = int(raw)
        if idx < 1 or idx > len(OFFSHORE_REGIONS):
            print("Out of range, try again.")
            continue
        return OFFSHORE_REGIONS[idx - 1][0]


def confirm_action(prompt: str, details: list[str], *, yes: bool = False) -> None:
    print(f"\n{prompt}")
    if details:
        for d in details:
            print(f"  - {d}")
    if yes:
        log("confirmation auto-approved by --yes")
        return
    if not sys.stdin.isatty():
        die("confirmation required, rerun with --yes")
    raw = input("Type 'yes' to continue: ").strip().lower()
    if raw != "yes":
        die("operation cancelled")


class State:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            raw = self.path.read_text(encoding="utf-8").strip()
            self.data: dict[str, Any] = json.loads(raw) if raw else {}
        else:
            self.data = {}
            self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def get_str(self, key: str) -> str:
        v = self.data.get(key, "")
        return v if isinstance(v, str) else ""

    def set_str(self, key: str, value: str) -> None:
        self.data[key] = value
        self.save()

    def get_bool(self, key: str) -> bool:
        v = self.data.get(key, False)
        return bool(v)

    def set_bool(self, key: str, value: bool) -> None:
        self.data[key] = bool(value)
        self.save()

    def del_key(self, key: str) -> None:
        if key in self.data:
            del self.data[key]
            self.save()


@dataclass
class App:
    root: Path
    targets_dir: Path = field(init=False)
    current_target_file: Path = field(init=False)
    remote_bootstrap_script: Path = field(init=False)
    # Keep this aligned with the previously used Japan baseline spec.
    default_instance_type: str = "ecs.e-c2m1.large"
    env_order: list[str] = field(
        default_factory=lambda: [
            "STACK_NAME",
            "REGION_ID",
            "INSTANCE_TYPE",
            "INSTANCE_NAME",
            "CLIENT_NAMES",
            "SSH_SOURCE_CIDR",
            "VPN_SOURCE_CIDR",
            "VPN_PORT",
            "VPN_PROTO",
            "VPN_SUBNET",
            "VPN_DNS_SERVERS",
            "RESOURCE_GROUP_ID",
            "ZONE_ID",
            "VPC_ID",
            "VSWITCH_ID",
            "SECURITY_GROUP_ID",
            "ALLOCATION_ID",
            "IMAGE_FAMILY",
            "IMAGE_ID",
            "EIP_BANDWIDTH",
            "HEALTHCHECK_FAIL_ON_UDP_PROBE",
            "VPC_CIDR",
            "VSWITCH_CIDR",
            "SSH_USER",
            "OPENVPN_IMAGE",
            "OPENVPN_CONTAINER_NAME",
            "OPENVPN_DATA_VOLUME",
            "REMOTE_CLIENT_EXPORT_DIR",
            "SYSTEM_DISK_SIZE",
            "SYSTEM_DISK_CATEGORY",
        ]
    )

    def __post_init__(self) -> None:
        self.targets_dir = self.root / "targets"
        self.current_target_file = self.targets_dir / ".current"
        self.remote_bootstrap_script = self.root / "remote" / "bootstrap-openvpn.sh"
        self.targets_dir.mkdir(parents=True, exist_ok=True)
        self.migrate_all_targets()

    def validate_target_name(self, name: str) -> None:
        if not TARGET_NAME_RE.match(name):
            die(f"invalid target name: {name}")

    def target_dir(self, name: str) -> Path:
        return self.targets_dir / name

    def legacy_target_file(self, name: str) -> Path:
        return self.targets_dir / f"{name}.env"

    def target_file(self, name: str) -> Path:
        return self.target_dir(name) / "config.env"

    def target_exists(self, name: str) -> bool:
        return self.target_file(name).exists() or self.legacy_target_file(name).exists()

    def _discover_target_names_raw(self) -> list[str]:
        names: set[str] = set()
        for p in self.targets_dir.iterdir():
            if p.name == ".current":
                continue
            if p.is_dir() and (p / "config.env").exists():
                names.add(p.name)
            elif p.is_file() and p.suffix == ".env":
                names.add(p.stem)
        return sorted(names)

    def _merge_dir(self, src: Path, dst: Path) -> bool:
        if not src.exists():
            return False
        changed = False
        dst.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            target = dst / item.name
            if target.exists():
                if item.is_dir() and target.is_dir():
                    if self._merge_dir(item, target):
                        changed = True
                continue
            shutil.move(str(item), str(target))
            changed = True
        if src.exists() and not any(src.iterdir()):
            src.rmdir()
        return changed

    def migrate_target(self, name: str) -> None:
        self.validate_target_name(name)
        target_dir = self.target_dir(name)
        target_file = self.target_file(name)
        legacy_file = self.legacy_target_file(name)
        changed = False

        if legacy_file.exists() and not target_file.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy_file), str(target_file))
            changed = True

        if not target_file.exists():
            return

        vals = read_env_file(target_file)
        if "ALIYUN_PROFILE" in vals:
            vals.pop("ALIYUN_PROFILE", None)
            write_env_file(target_file, vals, self.env_order)
            changed = True
        stack_name = first_non_empty(vals.get("STACK_NAME", ""), f"openvpn-{name}")
        stack_slug = sanitize_slug(stack_name)

        old_state_dir = self.root / "state" / stack_slug
        old_state_file = old_state_dir / "resources.json"
        old_ssh_dir = old_state_dir / "ssh"
        old_out_dir = self.root / "out" / stack_slug

        new_state_dir = target_dir / "state"
        new_state_file = new_state_dir / "resources.json"
        new_ssh_dir = target_dir / "ssh"
        new_out_dir = target_dir / "out"

        if old_state_file.exists() and not new_state_file.exists():
            new_state_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_state_file), str(new_state_file))
            changed = True

        if old_ssh_dir.exists() and not new_ssh_dir.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_ssh_dir), str(new_ssh_dir))
            changed = True
        elif old_ssh_dir.exists() and new_ssh_dir.exists():
            if self._merge_dir(old_ssh_dir, new_ssh_dir):
                changed = True

        if old_out_dir.exists():
            if self._merge_dir(old_out_dir, new_out_dir):
                changed = True

        if old_state_dir.exists() and not any(old_state_dir.iterdir()):
            old_state_dir.rmdir()
            changed = True

        # keep old root-level dirs only when still used by other targets
        for d in [self.root / "state", self.root / "out"]:
            if d.exists() and not any(d.iterdir()):
                d.rmdir()

        if changed:
            log(f"migrated target layout to {target_dir}")

    def migrate_all_targets(self) -> None:
        for name in self._discover_target_names_raw():
            self.migrate_target(name)

    def list_target_names(self) -> list[str]:
        self.migrate_all_targets()
        names: list[str] = []
        for p in sorted(self.targets_dir.iterdir()):
            if p.name == ".current":
                continue
            if p.is_dir() and (p / "config.env").exists():
                names.append(p.name)
        return names

    def remove_target(self, name: str) -> None:
        legacy = self.legacy_target_file(name)
        tdir = self.target_dir(name)
        removed = False
        if legacy.exists():
            legacy.unlink()
            removed = True
        if tdir.exists():
            shutil.rmtree(tdir)
            removed = True
        if not removed:
            return

        current = ""
        try:
            current = self.current_target_name()
        except Exception:
            current = ""
        if current == name:
            names = self.list_target_names()
            if names:
                self.set_current_target(names[0])
            elif self.current_target_file.exists():
                self.current_target_file.unlink()

    def current_target_name(self) -> str:
        if not self.current_target_file.exists():
            raise RuntimeError("no current target")
        s = self.current_target_file.read_text(encoding="utf-8").strip()
        if not s:
            raise RuntimeError("no current target")
        return s

    def target_or_default(self, target: str, env: str) -> str:
        return first_non_empty(target, env, "default")

    def set_current_target(self, name: str) -> None:
        self.current_target_file.write_text(name + "\n", encoding="utf-8")

    def default_target_values(self, stack_name: str) -> dict[str, str]:
        slug = sanitize_slug(stack_name)
        return {
            "STACK_NAME": stack_name,
            "REGION_ID": "",
            "INSTANCE_TYPE": self.default_instance_type,
            "INSTANCE_NAME": stack_name,
            "CLIENT_NAMES": "macbook,iphone",
            "SSH_SOURCE_CIDR": "auto",
            "VPN_SOURCE_CIDR": "0.0.0.0/0",
            "VPN_PORT": "1194",
            "VPN_PROTO": "udp",
            "VPN_SUBNET": "192.168.255.0/24",
            "VPN_DNS_SERVERS": "1.1.1.1,8.8.8.8",
            "RESOURCE_GROUP_ID": "",
            "ZONE_ID": "",
            "VPC_ID": "",
            "VSWITCH_ID": "",
            "SECURITY_GROUP_ID": "",
            "ALLOCATION_ID": "",
            "IMAGE_FAMILY": "acs:alibaba_cloud_linux_3_2104_x64",
            "IMAGE_ID": "",
            "EIP_BANDWIDTH": "10",
            "HEALTHCHECK_FAIL_ON_UDP_PROBE": "false",
            "VPC_CIDR": "10.66.0.0/16",
            "VSWITCH_CIDR": "10.66.1.0/24",
            "SSH_USER": "root",
            "OPENVPN_IMAGE": "kylemanna/openvpn",
            "OPENVPN_CONTAINER_NAME": "openvpn",
            "OPENVPN_DATA_VOLUME": f"ovpn-data-{slug}",
            "REMOTE_CLIENT_EXPORT_DIR": "/tmp/openvpn-clients",
            "SYSTEM_DISK_SIZE": "20",
            "SYSTEM_DISK_CATEGORY": "cloud_efficiency",
        }

    def print_target(self, target: str) -> None:
        self.migrate_target(target)
        values = read_env_file(self.target_file(target))
        print(f"Target: {target}")
        print(f"Config: {self.target_file(target)}")
        for k in [
            "STACK_NAME",
            "REGION_ID",
            "INSTANCE_TYPE",
            "SSH_SOURCE_CIDR",
            "VPN_PROTO",
            "VPN_PORT",
            "CLIENT_NAMES",
        ]:
            print(f"{k + ':':<16} {values.get(k, '')}")
        print(f"{'ALIYUN_PROFILE:':<16} {GLOBAL_ALIYUN_PROFILE} (global hardcoded)")


@dataclass
class Cfg:
    target: str
    target_file: Path
    stack_name: str
    stack_slug: str
    region_id: str
    instance_type: str
    instance_name: str
    client_names: str
    ssh_source_cidr: str
    vpn_source_cidr: str
    vpn_port: int
    vpn_proto: str
    vpn_subnet: str
    vpn_dns_servers: str
    resource_group_id: str
    zone_id: str
    vpc_id: str
    vswitch_id: str
    security_group_id: str
    allocation_id: str
    image_family: str
    image_id: str
    eip_bandwidth: int
    output_root: Path
    state_root: Path
    healthcheck_fail_udp: bool
    vpc_cidr: str
    vswitch_cidr: str
    ssh_user: str
    openvpn_image: str
    openvpn_container_name: str
    openvpn_data_volume: str
    remote_client_export_dir: str
    aliyun_profile: str
    system_disk_size: int
    system_disk_category: str
    stack_dir: Path
    state_file: Path
    ssh_dir: Path
    ssh_private_key: Path
    ssh_public_key: Path
    export_dir: Path
    key_pair_name: str
    security_group_name: str
    vpc_name: str
    vswitch_name: str
    eip_name: str
    host_name: str


def cfg_from_values(app: App, target: str, vals: dict[str, str]) -> Cfg:
    stack_name = first_non_empty(vals.get("STACK_NAME", ""), f"openvpn-{target}")
    stack_slug = sanitize_slug(stack_name)
    region = vals.get("REGION_ID", "").strip()
    if not region:
        die("REGION_ID is required in target config")

    target_dir = app.target_dir(target).resolve()
    output_root = target_dir / "out"
    state_root = target_dir / "state"
    stack_dir = target_dir
    ssh_dir = target_dir / "ssh"
    export_dir = output_root
    state_root.mkdir(parents=True, exist_ok=True)
    ssh_dir.mkdir(parents=True, exist_ok=True)
    export_dir.mkdir(parents=True, exist_ok=True)

    return Cfg(
        target=target,
        target_file=app.target_file(target),
        stack_name=stack_name,
        stack_slug=stack_slug,
        region_id=region,
        instance_type=first_non_empty(vals.get("INSTANCE_TYPE", ""), app.default_instance_type),
        instance_name=first_non_empty(vals.get("INSTANCE_NAME", ""), stack_name),
        client_names=first_non_empty(vals.get("CLIENT_NAMES", ""), "macbook,iphone"),
        ssh_source_cidr=first_non_empty(vals.get("SSH_SOURCE_CIDR", ""), "auto"),
        vpn_source_cidr=first_non_empty(vals.get("VPN_SOURCE_CIDR", ""), "0.0.0.0/0"),
        vpn_port=parse_int(vals.get("VPN_PORT", "1194"), 1194),
        vpn_proto=first_non_empty(vals.get("VPN_PROTO", ""), "udp"),
        vpn_subnet=first_non_empty(vals.get("VPN_SUBNET", ""), "192.168.255.0/24"),
        vpn_dns_servers=first_non_empty(vals.get("VPN_DNS_SERVERS", ""), "1.1.1.1,8.8.8.8"),
        resource_group_id=vals.get("RESOURCE_GROUP_ID", "").strip(),
        zone_id=vals.get("ZONE_ID", "").strip(),
        vpc_id=vals.get("VPC_ID", "").strip(),
        vswitch_id=vals.get("VSWITCH_ID", "").strip(),
        security_group_id=vals.get("SECURITY_GROUP_ID", "").strip(),
        allocation_id=vals.get("ALLOCATION_ID", "").strip(),
        image_family=first_non_empty(vals.get("IMAGE_FAMILY", ""), "acs:alibaba_cloud_linux_3_2104_x64"),
        image_id=vals.get("IMAGE_ID", "").strip(),
        eip_bandwidth=parse_int(vals.get("EIP_BANDWIDTH", "10"), 10),
        output_root=output_root,
        state_root=state_root,
        healthcheck_fail_udp=parse_bool(vals.get("HEALTHCHECK_FAIL_ON_UDP_PROBE", "false")),
        vpc_cidr=first_non_empty(vals.get("VPC_CIDR", ""), "10.66.0.0/16"),
        vswitch_cidr=first_non_empty(vals.get("VSWITCH_CIDR", ""), "10.66.1.0/24"),
        ssh_user=first_non_empty(vals.get("SSH_USER", ""), "root"),
        openvpn_image=first_non_empty(vals.get("OPENVPN_IMAGE", ""), "kylemanna/openvpn"),
        openvpn_container_name=first_non_empty(vals.get("OPENVPN_CONTAINER_NAME", ""), "openvpn"),
        openvpn_data_volume=first_non_empty(vals.get("OPENVPN_DATA_VOLUME", ""), f"ovpn-data-{stack_slug}"),
        remote_client_export_dir=first_non_empty(vals.get("REMOTE_CLIENT_EXPORT_DIR", ""), "/tmp/openvpn-clients"),
        aliyun_profile=GLOBAL_ALIYUN_PROFILE,
        system_disk_size=parse_int(vals.get("SYSTEM_DISK_SIZE", "20"), 20),
        system_disk_category=first_non_empty(vals.get("SYSTEM_DISK_CATEGORY", ""), "cloud_efficiency"),
        stack_dir=stack_dir,
        state_file=state_root / "resources.json",
        ssh_dir=ssh_dir,
        ssh_private_key=ssh_dir / "id_ed25519",
        ssh_public_key=ssh_dir / "id_ed25519.pub",
        export_dir=export_dir,
        key_pair_name=f"vpn-{stack_slug}-key",
        security_group_name=f"vpn-{stack_slug}-sg",
        vpc_name=f"vpn-{stack_slug}-vpc",
        vswitch_name=f"vpn-{stack_slug}-vsw",
        eip_name=f"vpn-{stack_slug}-eip",
        host_name=f"vpn-{stack_slug}",
    )


def aliyun_cmd(cfg: Cfg, *args: str) -> list[str]:
    cmd = ["aliyun"]
    if cfg.aliyun_profile:
        cmd += ["--profile", cfg.aliyun_profile]
    if cfg.region_id:
        cmd += ["--region", cfg.region_id]
    cmd += list(args)
    return cmd


def aliyun_raw(cfg: Cfg, *args: str) -> list[str]:
    cmd = ["aliyun"]
    if cfg.aliyun_profile:
        cmd += ["--profile", cfg.aliyun_profile]
    cmd += list(args)
    return cmd


def aliyun_json(cfg: Cfg, *args: str) -> dict[str, Any]:
    cp = run_cmd(aliyun_cmd(cfg, *args), capture=True)
    out = cp.stdout if isinstance(cp.stdout, str) else cp.stdout.decode()
    out = out.strip()
    if not out:
        return {}
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"failed to parse aliyun json output: {e}\n{out}") from e


def ensure_oauth_login(cfg: Cfg) -> None:
    profile = cfg.aliyun_profile or "default"
    try:
        run_cmd(aliyun_raw(cfg, "--region", cfg.region_id, "sts", "GetCallerIdentity"), capture=True)
        log(f"aliyun OAuth login verified (profile: {profile})")
        return
    except Exception:
        warn(f"aliyun OAuth is not ready (profile: {profile}), starting login flow")
    run_cmd(["aliyun", "configure", "--mode", "OAuth", "--profile", profile], interactive=True)
    run_cmd(aliyun_raw(cfg, "--region", cfg.region_id, "sts", "GetCallerIdentity"), capture=True)
    log(f"aliyun OAuth login completed (profile: {profile})")


def ensure_local_ssh_key(cfg: Cfg) -> None:
    if cfg.ssh_private_key.exists() and cfg.ssh_public_key.exists():
        return
    log(f"generating local SSH key under {cfg.ssh_dir}")
    cfg.ssh_dir.mkdir(parents=True, exist_ok=True)
    run_cmd([
        "ssh-keygen",
        "-t",
        "ed25519",
        "-N",
        "",
        "-f",
        str(cfg.ssh_private_key),
        "-C",
        cfg.key_pair_name,
    ])


def resolve_auto_cidr(cidr: str) -> str:
    if cidr != "auto":
        return cidr
    providers = [
        "https://api64.ipify.org",
        "https://api.ipify.org",
        "https://ipv4.icanhazip.com",
        "https://ifconfig.me/ip",
    ]
    last_err: Exception | None = None
    for url in providers:
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                ip = resp.read().decode().strip()
            if not ip:
                raise RuntimeError("empty response")
            try:
                socket.inet_pton(socket.AF_INET, ip)
                return f"{ip}/32"
            except OSError:
                socket.inet_pton(socket.AF_INET6, ip)
                return f"{ip}/128"
        except Exception as e:
            last_err = e
            warn(f"failed to detect public IP via {url}: {e}")
            continue

    raise RuntimeError(
        "failed to detect public IP for cidr=auto; please pass --ssh-source-cidr <your-ip>/32"
    ) from last_err


def get_zone_candidates(cfg: Cfg) -> list[str]:
    zones_json = aliyun_json(cfg, "ecs", "DescribeZones", "--RegionId", cfg.region_id)
    candidates: list[str] = []
    for z in zones_json.get("Zones", {}).get("Zone", []):
        rt = z.get("AvailableResourceCreation", {}).get("ResourceTypes", []) or []
        if "VSwitch" not in rt:
            continue
        its = z.get("AvailableInstanceTypes", {}).get("InstanceTypes", []) or []
        if cfg.instance_type not in its:
            continue
        zone_id = z.get("ZoneId", "")
        if zone_id:
            candidates.append(zone_id)
    return candidates


def zone_has_available_instance_type(cfg: Cfg, zone_id: str) -> bool:
    try:
        j = aliyun_json(
            cfg,
            "ecs",
            "DescribeAvailableResource",
            "--RegionId",
            cfg.region_id,
            "--DestinationResource",
            "InstanceType",
            "--ZoneId",
            zone_id,
            "--InstanceChargeType",
            "PostPaid",
            "--IoOptimized",
            "optimized",
            "--NetworkCategory",
            "vpc",
        )
    except Exception:
        return False

    zones = j.get("AvailableZones", {}).get("AvailableZone", []) or []
    for z in zones:
        ars = z.get("AvailableResources", {}).get("AvailableResource", []) or []
        for r in ars:
            if r.get("Type") != "InstanceType":
                continue
            srs = r.get("SupportedResources", {}).get("SupportedResource", []) or []
            for sr in srs:
                if sr.get("Value") != cfg.instance_type:
                    continue
                status = str(sr.get("Status", ""))
                cat = str(sr.get("StatusCategory", ""))
                if status == "Available" or cat == "WithStock":
                    return True
    return False


def auto_select_zone(cfg: Cfg) -> str:
    candidates = get_zone_candidates(cfg)
    if not candidates:
        die(f"failed to auto-select a zone supporting {cfg.instance_type} in {cfg.region_id}")
    for z in candidates:
        if zone_has_available_instance_type(cfg, z):
            return z
    die(
        f"no zone with available stock for {cfg.instance_type} in {cfg.region_id}, "
        "please change instance type or zone"
    )


def assert_instance_stock(cfg: Cfg, zone_id: str) -> None:
    if not zone_has_available_instance_type(cfg, zone_id):
        die(f"instance type {cfg.instance_type} is not available in zone {zone_id} ({cfg.region_id})")


def wait_for_vpc_status(cfg: Cfg, vpc_id: str, expect: str, timeout_sec: int = 300) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        j = aliyun_json(cfg, "vpc", "DescribeVpcs", "--RegionId", cfg.region_id, "--VpcId", vpc_id)
        status = (((j.get("Vpcs") or {}).get("Vpc") or [{}])[0]).get("Status", "")
        if status == expect:
            return
        time.sleep(3)
    die(f"VPC {vpc_id} did not reach status {expect} within {timeout_sec}s")


def ensure_network(cfg: Cfg, st: State) -> None:
    vpc_id = cfg.vpc_id or st.get_str("vpc_id")
    vsw_id = cfg.vswitch_id or st.get_str("vswitch_id")
    zone_id = cfg.zone_id or st.get_str("zone_id")

    if not zone_id:
        zone_id = auto_select_zone(cfg)
        log(f"auto-selected zone {zone_id}")
    else:
        assert_instance_stock(cfg, zone_id)

    if vsw_id:
        j = aliyun_json(cfg, "vpc", "DescribeVSwitchAttributes", "--RegionId", cfg.region_id, "--VSwitchId", vsw_id)
        vpc_id = j.get("VpcId", "")
        zone_id = zone_id or j.get("ZoneId", "")
        if not vpc_id:
            die(f"failed to resolve vpc from vswitch {vsw_id}")
        log(f"reusing vSwitch {vsw_id}")
    else:
        if not vpc_id:
            log(f"creating dedicated VPC {cfg.vpc_name}")
            args = ["vpc", "CreateVpc", "--RegionId", cfg.region_id, "--VpcName", cfg.vpc_name, "--CidrBlock", cfg.vpc_cidr]
            if cfg.resource_group_id:
                args += ["--ResourceGroupId", cfg.resource_group_id]
            j = aliyun_json(cfg, *args)
            vpc_id = j.get("VpcId", "")
            if not vpc_id:
                die("failed to create vpc")
            st.set_bool("created_vpc", True)

        wait_for_vpc_status(cfg, vpc_id, "Available", 300)
        log(f"creating vSwitch {cfg.vswitch_name}")
        j = aliyun_json(
            cfg,
            "vpc",
            "CreateVSwitch",
            "--RegionId",
            cfg.region_id,
            "--ZoneId",
            zone_id,
            "--VpcId",
            vpc_id,
            "--VSwitchName",
            cfg.vswitch_name,
            "--CidrBlock",
            cfg.vswitch_cidr,
        )
        vsw_id = j.get("VSwitchId", "")
        if not vsw_id:
            die("failed to create vswitch")
        st.set_bool("created_vswitch", True)

    st.set_str("vpc_id", vpc_id)
    st.set_str("vswitch_id", vsw_id)
    st.set_str("zone_id", zone_id)


def authorize_rule_if_needed(cfg: Cfg, sg_id: str, proto: str, port: int, cidr: str, description: str) -> None:
    try:
        aliyun_json(
            cfg,
            "ecs",
            "AuthorizeSecurityGroup",
            "--RegionId",
            cfg.region_id,
            "--SecurityGroupId",
            sg_id,
            "--IpProtocol",
            proto,
            "--PortRange",
            f"{port}/{port}",
            "--SourceCidrIp",
            cidr,
            "--NicType",
            "intranet",
            "--Policy",
            "accept",
            "--Priority",
            "1",
            "--Description",
            description,
        )
    except Exception as e:
        if "InvalidPermission.Duplicate" in str(e):
            warn(f"security group rule already exists: {proto}/{port} {cidr}")
            return
        raise


def ensure_security_group(cfg: Cfg, st: State) -> None:
    sg_id = cfg.security_group_id or st.get_str("security_group_id")
    if not sg_id:
        vpc_id = st.get_str("vpc_id")
        log(f"creating security group {cfg.security_group_name}")
        args = [
            "ecs",
            "CreateSecurityGroup",
            "--RegionId",
            cfg.region_id,
            "--VpcId",
            vpc_id,
            "--SecurityGroupName",
            cfg.security_group_name,
            "--Description",
            f"Managed by {cfg.stack_name}",
        ]
        if cfg.resource_group_id:
            args += ["--ResourceGroupId", cfg.resource_group_id]
        j = aliyun_json(cfg, *args)
        sg_id = j.get("SecurityGroupId", "")
        if not sg_id:
            die("failed to create security group")
        st.set_bool("created_security_group", True)
    else:
        log(f"reusing security group {sg_id}")

    ssh_cidr = resolve_auto_cidr(cfg.ssh_source_cidr)
    vpn_cidr = resolve_auto_cidr(cfg.vpn_source_cidr)
    authorize_rule_if_needed(cfg, sg_id, "tcp", 22, ssh_cidr, "ssh access")
    authorize_rule_if_needed(cfg, sg_id, cfg.vpn_proto, cfg.vpn_port, vpn_cidr, "openvpn access")

    st.set_str("security_group_id", sg_id)
    st.set_str("ssh_source_cidr", ssh_cidr)
    st.set_str("vpn_source_cidr", vpn_cidr)


def ensure_key_pair(cfg: Cfg, st: State) -> None:
    local_pub = cfg.ssh_public_key.read_text(encoding="utf-8").strip()
    j = aliyun_json(cfg, "ecs", "DescribeKeyPairs", "--RegionId", cfg.region_id, "--IncludePublicKey", "true", "--KeyPairName", cfg.key_pair_name)
    items = ((j.get("KeyPairs") or {}).get("KeyPair") or [])
    if items:
        remote_pub = items[0].get("PublicKeyBody") or items[0].get("PublicKey") or ""
        if remote_pub and remote_pub != local_pub:
            die(f"key pair {cfg.key_pair_name} exists with different public key")
        log(f"reusing key pair {cfg.key_pair_name}")
    else:
        log(f"importing key pair {cfg.key_pair_name}")
        args = [
            "ecs",
            "ImportKeyPair",
            "--RegionId",
            cfg.region_id,
            "--KeyPairName",
            cfg.key_pair_name,
            "--PublicKeyBody",
            local_pub,
        ]
        if cfg.resource_group_id:
            args += ["--ResourceGroupId", cfg.resource_group_id]
        aliyun_json(cfg, *args)
        st.set_bool("created_key_pair", True)

    st.set_str("key_pair_name", cfg.key_pair_name)
    st.set_str("ssh_private_key", str(cfg.ssh_private_key))


def newest_image_id(images: list[dict[str, Any]]) -> str:
    images = sorted(images, key=lambda x: str(x.get("CreationTime", "")), reverse=True)
    for i in images:
        iid = str(i.get("ImageId", ""))
        if iid:
            return iid
    return ""


def resolve_image_id(cfg: Cfg, st: State) -> str:
    if cfg.image_id:
        st.set_str("image_id", cfg.image_id)
        return cfg.image_id

    if cfg.image_family:
        j = aliyun_json(
            cfg,
            "ecs",
            "DescribeImages",
            "--RegionId",
            cfg.region_id,
            "--ImageFamily",
            cfg.image_family,
            "--ImageOwnerAlias",
            "system",
            "--OSType",
            "linux",
            "--IsSupportCloudinit",
            "true",
            "--PageSize",
            "50",
        )
        arr = (j.get("Images") or {}).get("Image") or []
        iid = newest_image_id(arr)
        if iid:
            st.set_str("image_id", iid)
            return iid
        warn(f"IMAGE_FAMILY={cfg.image_family} not found in {cfg.region_id}, falling back to regional image")

    j = aliyun_json(
        cfg,
        "ecs",
        "DescribeImages",
        "--RegionId",
        cfg.region_id,
        "--ImageOwnerAlias",
        "system",
        "--OSType",
        "linux",
        "--IsSupportCloudinit",
        "true",
        "--PageSize",
        "100",
    )
    arr = (j.get("Images") or {}).get("Image") or []
    filtered: list[dict[str, Any]] = []
    for x in arr:
        if str(x.get("Architecture", "")).lower() != "x86_64":
            continue
        if str(x.get("Status", "")) != "Available":
            continue
        fam = str(x.get("ImageFamily", "")).lower()
        if any(k in fam for k in ["gpu", "cuda", "aiext"]):
            continue
        filtered.append(x)
    iid = newest_image_id(filtered)
    if not iid:
        die(f"failed to resolve fallback x86 image in {cfg.region_id}")
    st.set_str("image_id", iid)
    return iid


def instance_exists(cfg: Cfg, instance_id: str) -> bool:
    j = aliyun_json(cfg, "ecs", "DescribeInstances", "--RegionId", cfg.region_id, "--InstanceIds", json.dumps([instance_id]))
    arr = ((j.get("Instances") or {}).get("Instance") or [])
    return len(arr) > 0


def get_instance_status(cfg: Cfg, instance_id: str) -> str:
    j = aliyun_json(cfg, "ecs", "DescribeInstances", "--RegionId", cfg.region_id, "--InstanceIds", json.dumps([instance_id]))
    arr = ((j.get("Instances") or {}).get("Instance") or [])
    if not arr:
        return ""
    return str((arr[0] or {}).get("Status", ""))


def wait_for_instance_status(cfg: Cfg, instance_id: str, expect: str, timeout_sec: int = 900) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        status = get_instance_status(cfg, instance_id)
        if status == expect:
            return
        time.sleep(5)
    die(f"instance {instance_id} did not reach status {expect} within {timeout_sec}s")


def ensure_instance(cfg: Cfg, st: State) -> None:
    instance_id = st.get_str("instance_id")
    if instance_id and instance_exists(cfg, instance_id):
        status = get_instance_status(cfg, instance_id)
        log(f"reusing instance {instance_id} (status={status or 'unknown'})")
        if status == "Running":
            return
        if status == "Stopped":
            log(f"starting instance {instance_id}")
            aliyun_json(cfg, "ecs", "StartInstance", "--RegionId", cfg.region_id, "--InstanceId", instance_id)
            wait_for_instance_status(cfg, instance_id, "Running", 600)
            return
        if status == "Stopping":
            wait_for_instance_status(cfg, instance_id, "Stopped", 600)
            log(f"starting instance {instance_id}")
            aliyun_json(cfg, "ecs", "StartInstance", "--RegionId", cfg.region_id, "--InstanceId", instance_id)
            wait_for_instance_status(cfg, instance_id, "Running", 600)
            return
        wait_for_instance_status(cfg, instance_id, "Running", 600)
        return

    image_id = resolve_image_id(cfg, st)
    zone_id = st.get_str("zone_id")
    log(f"creating ECS instance {cfg.instance_name} with image {image_id}")

    base_args = [
        "ecs",
        "RunInstances",
        "--RegionId",
        cfg.region_id,
        "--ImageId",
        image_id,
        "--InstanceType",
        cfg.instance_type,
        "--SecurityGroupId",
        st.get_str("security_group_id"),
        "--VSwitchId",
        st.get_str("vswitch_id"),
        "--KeyPairName",
        cfg.key_pair_name,
        "--InstanceChargeType",
        "PostPaid",
        "--InternetMaxBandwidthOut",
        "0",
        "--SystemDisk.Size",
        str(cfg.system_disk_size),
        "--InstanceName",
        cfg.instance_name,
        "--HostName",
        cfg.host_name,
        "--ZoneId",
        zone_id,
    ]
    if cfg.resource_group_id:
        base_args += ["--ResourceGroupId", cfg.resource_group_id]

    # Try disk categories from lower cost to higher cost, then provider auto/default.
    raw_disk_candidates = [
        cfg.system_disk_category,
        "cloud_efficiency",
        "cloud",
        "cloud_essd_entry",
        "cloud_ssd",
        "cloud_essd",
        "cloud_auto",
        "",
    ]
    disk_rank = {
        "cloud_efficiency": 10,
        "cloud": 20,
        "cloud_essd_entry": 30,
        "cloud_ssd": 40,
        "cloud_essd": 50,
        "cloud_auto": 90,
        "": 100,
    }
    deduped: list[str] = []
    for c in raw_disk_candidates:
        c = c.strip()
        if c not in deduped:
            deduped.append(c)
    disk_category_candidates = sorted(deduped, key=lambda x: disk_rank.get(x, 999))
    first_choice = disk_category_candidates[0] if disk_category_candidates else ""

    j: dict[str, Any] | None = None
    last_err: Exception | None = None
    for disk_category in disk_category_candidates:
        args = list(base_args)
        if disk_category:
            args += ["--SystemDisk.Category", disk_category]
        try:
            j = aliyun_json(cfg, *args)
            st.set_str("system_disk_category", disk_category if disk_category else "auto")
            if disk_category != first_choice:
                warn(f"system disk category fallback: {first_choice or '<default>'} -> {disk_category or '<default>'}")
            elif not disk_category:
                warn("system disk category fallback to provider default (auto)")
            break
        except Exception as e:
            last_err = e
            msg = str(e)
            if (
                "InvalidSystemDiskCategory" in msg
                or "InvalidSystemDiskCategory.ValueNotSupported" in msg
                or "InvalidDiskCategory" in msg
                or "InvalidDiskCategory.NotSupported" in msg
            ):
                warn(
                    f"system disk category {disk_category or '<default>'} not supported, trying next fallback"
                )
                continue
            raise

    if j is None:
        if last_err is not None:
            raise last_err
        die("failed to create ECS instance")

    ids = ((j.get("InstanceIdSets") or {}).get("InstanceIdSet") or [])
    if not ids:
        die("failed to create ECS instance")
    instance_id = str(ids[0])
    st.set_str("instance_id", instance_id)
    st.set_bool("created_instance", True)
    wait_for_instance_status(cfg, instance_id, "Running", 900)


def eip_exists(cfg: Cfg, allocation_id: str) -> bool:
    j = aliyun_json(cfg, "vpc", "DescribeEipAddresses", "--RegionId", cfg.region_id, "--AllocationId", allocation_id)
    arr = ((j.get("EipAddresses") or {}).get("EipAddress") or [])
    return len(arr) > 0


def ensure_eip(cfg: Cfg, st: State) -> None:
    allocation = cfg.allocation_id or st.get_str("allocation_id")
    if not allocation:
        log(f"allocating EIP {cfg.eip_name}")
        j = aliyun_json(
            cfg,
            "vpc",
            "AllocateEipAddress",
            "--RegionId",
            cfg.region_id,
            "--Bandwidth",
            str(cfg.eip_bandwidth),
            "--InternetChargeType",
            "PayByTraffic",
            "--Name",
            cfg.eip_name,
        )
        allocation = j.get("AllocationId", "")
        if not allocation:
            die("failed to allocate EIP")
        st.set_bool("created_eip", True)

    st.set_str("allocation_id", allocation)
    instance_id = st.get_str("instance_id")

    j = aliyun_json(cfg, "vpc", "DescribeEipAddresses", "--RegionId", cfg.region_id, "--AllocationId", allocation)
    eip0 = (((j.get("EipAddresses") or {}).get("EipAddress") or [{}])[0])
    current_instance = eip0.get("InstanceId", "")
    if current_instance and current_instance != instance_id:
        die(f"EIP {allocation} is associated with another instance: {current_instance}")
    if current_instance != instance_id:
        log(f"associating EIP {allocation} to instance {instance_id}")
        aliyun_json(
            cfg,
            "ecs",
            "AssociateEipAddress",
            "--RegionId",
            cfg.region_id,
            "--AllocationId",
            allocation,
            "--InstanceId",
            instance_id,
            "--InstanceType",
            "EcsInstance",
        )

    deadline = time.time() + 300
    while time.time() < deadline:
        j = aliyun_json(cfg, "vpc", "DescribeEipAddresses", "--RegionId", cfg.region_id, "--AllocationId", allocation)
        eip0 = (((j.get("EipAddresses") or {}).get("EipAddress") or [{}])[0])
        ip = eip0.get("IpAddress", "")
        status = eip0.get("Status", "")
        if ip and status == "InUse":
            st.set_str("eip_address", ip)
            return
        time.sleep(3)
    die(f"EIP {allocation} was not ready within 300s")


def ssh_base_opts(cfg: Cfg) -> list[str]:
    return [
        "-i",
        str(cfg.ssh_private_key),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ServerAliveInterval=30",
    ]


def wait_for_ssh(cfg: Cfg, host: str, timeout_sec: int = 600) -> None:
    deadline = time.time() + timeout_sec
    log(f"waiting for SSH on {host}")
    while time.time() < deadline:
        cp = run_cmd(["ssh", *ssh_base_opts(cfg), f"{cfg.ssh_user}@{host}", "echo ready"], check=False)
        if cp.returncode == 0:
            return
        time.sleep(5)
    die(f"SSH did not become ready on {host} within {timeout_sec}s")


def bootstrap_remote(cfg: Cfg, host: str) -> None:
    if not cfg.target_file.exists():
        die(f"target config not found: {cfg.target_file}")
    script = (Path(__file__).resolve().parent / "remote" / "bootstrap-openvpn.sh")
    if not script.exists():
        script = (cfg.target_file.parent.parent / "../remote/bootstrap-openvpn.sh").resolve()
    if not script.exists():
        die("remote/bootstrap-openvpn.sh not found")

    envs = {
        "OPENVPN_IMAGE": cfg.openvpn_image,
        "OPENVPN_CONTAINER_NAME": cfg.openvpn_container_name,
        "OPENVPN_DATA_VOLUME": cfg.openvpn_data_volume,
        "VPN_PROTO": cfg.vpn_proto,
        "VPN_PORT": str(cfg.vpn_port),
        "VPN_SUBNET": cfg.vpn_subnet,
        "VPN_DNS_SERVERS": cfg.vpn_dns_servers,
        "VPN_PUBLIC_HOST": host,
        "CLIENT_NAMES": cfg.client_names,
        "CLIENT_EXPORT_DIR": cfg.remote_client_export_dir,
        "EXPORT_OWNER": cfg.ssh_user,
    }
    exp = "; ".join([f"export {k}={shell_quote(v)}" for k, v in sorted(envs.items())])
    runner = "bash -s --" if cfg.ssh_user == "root" else "sudo bash -s --"
    remote = f"{exp}; {runner}"
    log(f"bootstrapping OpenVPN container on {host}")
    run_cmd(
        ["ssh", *ssh_base_opts(cfg), f"{cfg.ssh_user}@{host}", remote],
        input_data=script.read_bytes(),
    )


def download_profiles(cfg: Cfg, host: str) -> None:
    for c in split_csv(cfg.client_names):
        log(f"downloading client profile {c}.ovpn")
        remote = f"{cfg.ssh_user}@{host}:{cfg.remote_client_export_dir}/{c}.ovpn"
        local = str(cfg.export_dir / f"{c}.ovpn")
        run_cmd(["scp", *ssh_base_opts(cfg), remote, local])


def fetch_profiles(cfg: Cfg, st: State, ensure_eip_if_missing: bool = True) -> None:
    instance_id = st.get_str("instance_id")
    allocation = st.get_str("allocation_id")
    eip = st.get_str("eip_address")
    if not instance_id:
        die("no instance_id found in state")
    if not allocation:
        die("no allocation_id found in state")
    if not eip and ensure_eip_if_missing:
        ensure_eip(cfg, st)
        eip = st.get_str("eip_address")
    if not eip:
        die("no eip_address found in state")

    wait_for_ssh(cfg, eip, 600)
    bootstrap_remote(cfg, eip)
    download_profiles(cfg, eip)


def remote_exec(cfg: Cfg, host: str, cmd: str) -> str:
    cp = run_cmd(["ssh", *ssh_base_opts(cfg), f"{cfg.ssh_user}@{host}", cmd])
    out = cp.stdout if isinstance(cp.stdout, str) else cp.stdout.decode()
    return out.strip()


def probe_tcp(host: str, port: int, timeout: float = 5.0) -> None:
    with socket.create_connection((host, port), timeout=timeout):
        return


def probe_udp(host: str, port: int, timeout: float = 3.0) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(b"ping", (host, port))
    finally:
        s.close()


def healthcheck(cfg: Cfg, st: State) -> None:
    instance_id = st.get_str("instance_id")
    allocation = st.get_str("allocation_id")
    eip = st.get_str("eip_address")
    if not instance_id:
        die("healthcheck failed: no instance_id in state")
    if not allocation:
        die("healthcheck failed: no allocation_id in state")
    if not eip:
        die("healthcheck failed: no eip_address in state")

    j = aliyun_json(cfg, "ecs", "DescribeInstances", "--RegionId", cfg.region_id, "--InstanceIds", json.dumps([instance_id]))
    status = (((j.get("Instances") or {}).get("Instance") or [{}])[0]).get("Status", "")
    if status != "Running":
        die(f"healthcheck failed: instance status is {status}")
    log(f"healthcheck: instance {instance_id} is Running")

    j = aliyun_json(cfg, "vpc", "DescribeEipAddresses", "--RegionId", cfg.region_id, "--AllocationId", allocation)
    eip0 = (((j.get("EipAddresses") or {}).get("EipAddress") or [{}])[0])
    eip_status = eip0.get("Status", "")
    eip_instance = eip0.get("InstanceId", "")
    if eip_status != "InUse" or eip_instance != instance_id:
        die(f"healthcheck failed: EIP mismatch status={eip_status} instance={eip_instance}")
    log(f"healthcheck: EIP {allocation} is attached to {instance_id}")

    wait_for_ssh(cfg, eip, 120)
    log(f"healthcheck: SSH is reachable on {eip}:22")

    docker_ps = remote_exec(cfg, eip, "docker ps --format '{{.Names}}|{{.Status}}|{{.Ports}}'")
    if f"{cfg.openvpn_container_name}|Up" not in docker_ps:
        die(f"healthcheck failed: container {cfg.openvpn_container_name} is not running")
    if f"{cfg.vpn_port}/{cfg.vpn_proto}" not in docker_ps.lower():
        die(f"healthcheck failed: container not publishing {cfg.vpn_port}/{cfg.vpn_proto}")

    sock_out = remote_exec(cfg, eip, f"ss -lun | grep -E '[:.]{cfg.vpn_port}[[:space:]]' || true")
    if not sock_out.strip():
        die(f"healthcheck failed: no UDP listener found on {cfg.vpn_port}")

    logs = remote_exec(cfg, eip, f"docker logs --tail 50 {cfg.openvpn_container_name} 2>&1")
    if "Initialization Sequence Completed" not in logs:
        die("healthcheck failed: OpenVPN startup marker not found")

    try:
        probe_tcp(eip, 22, 5.0)
    except Exception as e:
        die(f"healthcheck failed: local TCP probe failed: {e}")

    try:
        probe_udp(eip, cfg.vpn_port, 3.0)
    except Exception as e:
        if cfg.healthcheck_fail_udp:
            die(f"healthcheck failed: local UDP probe failed: {e}")
        warn("healthcheck: local UDP probe failed, but remote checks passed")

    print("\nHealthcheck passed.\n")
    print(f"Instance ID:  {instance_id}")
    print(f"EIP:          {eip}")
    print(f"VPN Endpoint: {cfg.vpn_proto}://{eip}:{cfg.vpn_port}")


def wait_until_instance_gone(cfg: Cfg, instance_id: str, timeout_sec: int = 900) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if not instance_exists(cfg, instance_id):
            return
        time.sleep(5)
    warn(f"instance {instance_id} still exists after {timeout_sec}s")


def wait_until_eip_available(cfg: Cfg, allocation_id: str, timeout_sec: int = 300) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        j = aliyun_json(cfg, "vpc", "DescribeEipAddresses", "--RegionId", cfg.region_id, "--AllocationId", allocation_id)
        eip0 = (((j.get("EipAddresses") or {}).get("EipAddress") or [{}])[0])
        if eip0.get("Status", "") == "Available" and not eip0.get("InstanceId", ""):
            return
        time.sleep(3)
    warn(f"EIP {allocation_id} did not become available within {timeout_sec}s")


def is_not_found_error(msg: str) -> bool:
    s = msg.lower()
    patterns = [
        "notfound",
        "not found",
        "notexist",
        "not exist",
        "invalidinstanceid.notfound",
        "invalidallocationid.notfound",
        "invalidvswitchid.notfound",
        "invalidvpcid.notfound",
        "invalidsecuritygroupid.notfound",
        "invalidkeypair.notfound",
    ]
    return any(p in s for p in patterns)


def stop_instance(cfg: Cfg, instance_id: str) -> str:
    if not instance_exists(cfg, instance_id):
        die(f"instance not found: {instance_id}")

    status = get_instance_status(cfg, instance_id)
    if status == "Stopped":
        log(f"instance {instance_id} is already stopped")
        return status
    if status == "Stopping":
        wait_for_instance_status(cfg, instance_id, "Stopped", 600)
        return "Stopped"
    if status not in {"Running", "Starting"}:
        die(f"instance {instance_id} is in unexpected status: {status}")

    log(f"stopping instance {instance_id}")
    try:
        aliyun_json(
            cfg,
            "ecs",
            "StopInstance",
            "--RegionId",
            cfg.region_id,
            "--InstanceId",
            instance_id,
            "--StoppedMode",
            "StopCharging",
            "--ForceStop",
            "true",
        )
    except Exception as e:
        msg = str(e)
        if "StoppedMode" in msg or "InvalidParameter" in msg:
            warn("StopCharging mode not supported, retrying normal stop")
            aliyun_json(
                cfg,
                "ecs",
                "StopInstance",
                "--RegionId",
                cfg.region_id,
                "--InstanceId",
                instance_id,
                "--ForceStop",
                "true",
            )
        else:
            raise

    wait_for_instance_status(cfg, instance_id, "Stopped", 600)
    return "Stopped"


def destroy_resources(cfg: Cfg, st: State) -> bool:
    instance_id = st.get_str("instance_id")
    allocation = st.get_str("allocation_id")
    sg_id = cfg.security_group_id or st.get_str("security_group_id")
    vsw_id = cfg.vswitch_id or st.get_str("vswitch_id")
    vpc_id = cfg.vpc_id or st.get_str("vpc_id")
    key_pair_name = st.get_str("key_pair_name") or cfg.key_pair_name

    cleanup_failed = False

    if allocation and instance_id and eip_exists(cfg, allocation) and instance_exists(cfg, instance_id):
        log(f"disassociating EIP {allocation}")
        try:
            aliyun_json(
                cfg,
                "vpc",
                "UnassociateEipAddress",
                "--RegionId",
                cfg.region_id,
                "--AllocationId",
                allocation,
                "--InstanceId",
                instance_id,
                "--InstanceType",
                "EcsInstance",
            )
        except Exception as e:
            msg = str(e)
            if is_not_found_error(msg) or "IncorrectEipStatus" in msg:
                warn(f"EIP {allocation} already disassociated or missing, skipping")
            else:
                cleanup_failed = True

    if instance_id and instance_exists(cfg, instance_id):
        log(f"deleting instance {instance_id}")
        try:
            aliyun_json(
                cfg,
                "ecs",
                "DeleteInstance",
                "--RegionId",
                cfg.region_id,
                "--InstanceId",
                instance_id,
                "--Force",
                "true",
                "--ForceStop",
                "true",
            )
            wait_until_instance_gone(cfg, instance_id, 900)
        except Exception as e:
            msg = str(e)
            if is_not_found_error(msg):
                warn(f"instance {instance_id} already deleted, skipping")
            else:
                cleanup_failed = True

    if allocation and eip_exists(cfg, allocation):
        wait_until_eip_available(cfg, allocation, 300)
        log(f"releasing EIP {allocation}")
        try:
            aliyun_json(cfg, "vpc", "ReleaseEipAddress", "--RegionId", cfg.region_id, "--AllocationId", allocation)
        except Exception as e:
            msg = str(e)
            if is_not_found_error(msg):
                warn(f"EIP {allocation} already released, skipping")
            else:
                cleanup_failed = True

    if st.get_bool("created_security_group") and sg_id:
        log(f"deleting security group {sg_id}")
        try:
            aliyun_json(cfg, "ecs", "DeleteSecurityGroup", "--RegionId", cfg.region_id, "--SecurityGroupId", sg_id)
        except Exception as e:
            msg = str(e)
            if is_not_found_error(msg):
                warn(f"security group {sg_id} already deleted, skipping")
            else:
                cleanup_failed = True

    if st.get_bool("created_vswitch") and vsw_id:
        log(f"deleting vSwitch {vsw_id}")
        try:
            aliyun_json(cfg, "vpc", "DeleteVSwitch", "--RegionId", cfg.region_id, "--VSwitchId", vsw_id)
        except Exception as e:
            msg = str(e)
            if is_not_found_error(msg):
                warn(f"vSwitch {vsw_id} already deleted, skipping")
            else:
                cleanup_failed = True

    if st.get_bool("created_vpc") and vpc_id:
        log(f"deleting VPC {vpc_id}")
        try:
            aliyun_json(cfg, "vpc", "DeleteVpc", "--RegionId", cfg.region_id, "--VpcId", vpc_id)
        except Exception as e:
            msg = str(e)
            if is_not_found_error(msg):
                warn(f"VPC {vpc_id} already deleted, skipping")
            else:
                cleanup_failed = True

    if st.get_bool("created_key_pair") and key_pair_name:
        log(f"deleting key pair {key_pair_name}")
        try:
            aliyun_json(
                cfg,
                "ecs",
                "DeleteKeyPairs",
                "--RegionId",
                cfg.region_id,
                "--KeyPairNames",
                json.dumps([key_pair_name]),
            )
        except Exception as e:
            msg = str(e)
            if is_not_found_error(msg):
                warn(f"key pair {key_pair_name} already deleted, skipping")
            else:
                cleanup_failed = True

    if cleanup_failed:
        warn(f"cleanup was not fully successful, keeping state file: {st.path}")
    else:
        if st.path.exists():
            st.path.unlink()
    return not cleanup_failed


def parse_ops_target(app: App, args: argparse.Namespace) -> str:
    target = app.target_or_default(getattr(args, "target", "") or "", getattr(args, "env", "") or "")
    app.validate_target_name(target)
    app.migrate_target(target)
    tf = app.target_file(target)
    if not tf.exists():
        die(f"target config not found: {tf}")
    return target


def make_cfg_for_ops(app: App, args: argparse.Namespace) -> tuple[Cfg, State]:
    if getattr(args, "config", None):
        die("--config is managed by target config")
    if getattr(args, "region_id", None):
        die("--region-id is managed by target config")
    if getattr(args, "stack_name", None):
        die("--stack-name is managed by target config")

    target = parse_ops_target(app, args)
    values = read_env_file(app.target_file(target))
    cfg = cfg_from_values(app, target, values)

    if getattr(args, "instance_type", None):
        cfg.instance_type = args.instance_type
    if getattr(args, "zone_id", None):
        cfg.zone_id = args.zone_id
    if getattr(args, "client_names", None):
        cfg.client_names = args.client_names
    if getattr(args, "ssh_source_cidr", None):
        cfg.ssh_source_cidr = args.ssh_source_cidr

    st = State(cfg.state_file)
    state_region = st.get_str("region_id")
    if state_region and state_region != cfg.region_id:
        die(f"state region ({state_region}) differs from config REGION_ID ({cfg.region_id})")
    st.set_str("region_id", cfg.region_id)
    return cfg, st


def add_common_target_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--target", default="")
    p.add_argument("--env", default="")


def add_ops_common_args(p: argparse.ArgumentParser) -> None:
    add_common_target_args(p)
    p.add_argument("--instance-type", default="")
    p.add_argument("--zone-id", default="")
    p.add_argument("--client-names", default="")
    p.add_argument("--ssh-source-cidr", default="")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--config", default="")
    p.add_argument("--region-id", default="")
    p.add_argument("--stack-name", default="")


def command_init(app: App, args: argparse.Namespace) -> None:
    target = app.target_or_default(args.target, args.env)
    app.validate_target_name(target)
    app.migrate_target(target)
    tf = app.target_file(target)
    tf.parent.mkdir(parents=True, exist_ok=True)
    if tf.exists() and not args.force:
        log(f"target already exists, skip init: {target}")
        app.set_current_target(target)
        app.print_target(target)
        return

    region_id = args.region_id.strip()
    if not region_id:
        region_id = choose_offshore_region_interactive()
        log(f"selected region: {region_id}")

    stack_name = first_non_empty(args.stack_name, f"openvpn-{target}")
    vals = app.default_target_values(stack_name)
    vals["REGION_ID"] = region_id
    vals["INSTANCE_TYPE"] = first_non_empty(args.instance_type, app.default_instance_type)

    write_env_file(tf, vals, app.env_order)
    app.set_current_target(target)
    log(f"target initialized: {target}")
    app.print_target(target)


def command_use(app: App, args: argparse.Namespace) -> None:
    target = app.target_or_default(args.target, args.env)
    app.validate_target_name(target)
    app.migrate_target(target)
    tf = app.target_file(target)
    if not tf.exists():
        die(f"target config not found: {tf}")
    app.set_current_target(target)
    log(f"current target set: {target}")


def command_list(app: App, _args: argparse.Namespace) -> None:
    names = app.list_target_names()
    current = ""
    try:
        current = app.current_target_name()
    except Exception:
        current = ""

    if not names:
        print("No targets yet. Run: my-openvpn init --target default")
        return

    for name in names:
        prefix = "*" if name == current else " "
        print(f"{prefix} {name}")


def command_show(app: App, args: argparse.Namespace) -> None:
    target = app.target_or_default(args.target, args.env)
    app.validate_target_name(target)
    app.migrate_target(target)
    app.print_target(target)


def command_up(app: App, args: argparse.Namespace) -> None:
    cfg, st = make_cfg_for_ops(app, args)
    ensure_oauth_login(cfg)
    ensure_local_ssh_key(cfg)

    if not cfg.zone_id:
        cfg.zone_id = auto_select_zone(cfg)
        log(f"auto-selected zone {cfg.zone_id}")
    else:
        assert_instance_stock(cfg, cfg.zone_id)

    ensure_network(cfg, st)
    ensure_security_group(cfg, st)
    ensure_key_pair(cfg, st)
    ensure_instance(cfg, st)
    ensure_eip(cfg, st)
    fetch_profiles(cfg, st, ensure_eip_if_missing=True)
    healthcheck(cfg, st)

    print("\nDeployment finished.\n")
    print(f"Target:          {cfg.target}")
    print(f"Stack:           {cfg.stack_name}")
    print(f"Region:          {cfg.region_id}")
    print(f"Instance ID:     {st.get_str('instance_id')}")
    print(f"EIP Allocation:  {st.get_str('allocation_id')}")
    print(f"VPN Endpoint:    {cfg.vpn_proto}://{st.get_str('eip_address')}:{cfg.vpn_port}")
    print(f"Profiles:        {cfg.export_dir}")
    print(f"SSH key:         {cfg.ssh_private_key}")


def command_check(app: App, args: argparse.Namespace) -> None:
    cfg, st = make_cfg_for_ops(app, args)
    ensure_oauth_login(cfg)
    healthcheck(cfg, st)


def command_fetch(app: App, args: argparse.Namespace) -> None:
    cfg, st = make_cfg_for_ops(app, args)
    ensure_oauth_login(cfg)
    ensure_local_ssh_key(cfg)
    fetch_profiles(cfg, st, ensure_eip_if_missing=False)
    print("\nClient profiles refreshed.\n")
    print(f"VPN Endpoint: {cfg.vpn_proto}://{st.get_str('eip_address')}:{cfg.vpn_port}")
    print(f"Profiles:     {cfg.export_dir}")


def command_down(app: App, args: argparse.Namespace) -> None:
    target = app.target_or_default(args.target, args.env)
    app.validate_target_name(target)
    app.migrate_target(target)
    if not app.target_file(target).exists():
        log(f"target not found, nothing to stop: {target}")
        return

    cfg, st = make_cfg_for_ops(app, args)
    instance_id = st.get_str("instance_id")
    if not instance_id:
        log(f"no instance_id found in state, already down: {st.path}")
        return

    ensure_oauth_login(cfg)
    if not instance_exists(cfg, instance_id):
        warn(f"instance {instance_id} no longer exists, treating as already down")
        st.del_key("instance_id")
        return

    status = get_instance_status(cfg, instance_id)
    if status == "Stopped":
        log(f"instance {instance_id} is already stopped")
        return

    confirm_action(
        "This will stop the ECS instance:",
        [
            f"target: {cfg.target}",
            f"region: {cfg.region_id}",
            f"instance_id: {instance_id}",
            f"current_status: {status or 'unknown'}",
        ],
        yes=bool(getattr(args, "yes", False)),
    )
    final_status = stop_instance(cfg, instance_id)
    print("\nShutdown finished.\n")
    print(f"Target:       {cfg.target}")
    print(f"Instance ID:  {instance_id}")
    print(f"Status:       {final_status}")
    print("ECS resources were kept. Use `clean` to fully delete them.")


def command_clean(app: App, args: argparse.Namespace) -> None:
    target = app.target_or_default(args.target, args.env)
    app.validate_target_name(target)
    app.migrate_target(target)
    if not app.target_file(target).exists():
        log(f"target not found, already clean: {target}")
        return

    cfg, st = make_cfg_for_ops(app, args)
    instance_id = st.get_str("instance_id")
    allocation_id = st.get_str("allocation_id")
    security_group_id = cfg.security_group_id or st.get_str("security_group_id")
    vswitch_id = cfg.vswitch_id or st.get_str("vswitch_id")
    vpc_id = cfg.vpc_id or st.get_str("vpc_id")
    key_pair_name = st.get_str("key_pair_name") or cfg.key_pair_name

    confirm_lines = [
        f"target: {cfg.target}",
        f"region: {cfg.region_id}",
        f"instance_id: {instance_id or '(none)'}",
        f"allocation_id: {allocation_id or '(none)'}",
        f"security_group_id: {security_group_id or '(none)'}",
        f"vswitch_id: {vswitch_id or '(none)'}",
        f"vpc_id: {vpc_id or '(none)'}",
        f"key_pair_name: {key_pair_name or '(none)'}",
        f"local target dir to delete: {app.target_dir(target)}",
    ]
    confirm_action(
        "This will delete tracked cloud resources and remove the local target directory:",
        confirm_lines,
        yes=bool(getattr(args, "yes", False)),
    )

    has_cloud_resources = any([instance_id, allocation_id, security_group_id, vswitch_id, vpc_id, key_pair_name])
    cleanup_ok = True
    if has_cloud_resources:
        ensure_oauth_login(cfg)
        cleanup_ok = destroy_resources(cfg, st)
    else:
        log(f"no tracked cloud resources in {st.path}, skipping cloud cleanup")

    if cleanup_ok:
        app.remove_target(target)
        print("\nClean finished.\n")
        print(f"Target removed: {app.target_dir(target)}")
    else:
        warn("cloud cleanup incomplete; target directory is kept for retry")
        print("\nClean partially finished.\n")
        print(f"Target kept: {app.target_dir(target)}")
    if not cleanup_ok:
        warn("some cloud resources may still exist; please verify in Aliyun console")

    return

def command_rebuild(app: App, args: argparse.Namespace) -> None:
    cfg, st = make_cfg_for_ops(app, args)
    ensure_oauth_login(cfg)
    if (
        not st.get_str("instance_id")
        and not st.get_str("allocation_id")
        and not st.get_str("security_group_id")
        and not st.get_str("vswitch_id")
        and not st.get_str("vpc_id")
    ):
        pass
    elif st.path.exists() and st.data:
        destroy_resources(cfg, st)
    command_up(app, args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="my-openvpn", add_help=True)
    sub = p.add_subparsers(dest="command")

    p_init = sub.add_parser("init")
    add_common_target_args(p_init)
    p_init.add_argument("--region-id", default="")
    p_init.add_argument("--instance-type", default="")
    p_init.add_argument("--stack-name", default="")
    p_init.add_argument("--force", action="store_true")

    p_use = sub.add_parser("use")
    add_common_target_args(p_use)

    p_list = sub.add_parser("list")

    p_show = sub.add_parser("show")
    add_common_target_args(p_show)

    for name in ["up", "check", "fetch", "down", "clean", "rebuild", "deploy", "destroy", "status", "clients"]:
        pp = sub.add_parser(name)
        add_ops_common_args(pp)

    return p


def main() -> None:
    root = Path(__file__).resolve().parent
    app = App(root=root)

    ensure_cmd("aliyun")
    ensure_cmd("ssh")
    ensure_cmd("scp")
    ensure_cmd("ssh-keygen")

    parser = build_parser()
    args = parser.parse_args()
    cmd = args.command or "up"
    alias = {
        "deploy": "up",
        "destroy": "clean",
        "status": "check",
        "clients": "fetch",
    }
    cmd = alias.get(cmd, cmd)

    if cmd == "init":
        command_init(app, args)
    elif cmd == "use":
        command_use(app, args)
    elif cmd == "list":
        command_list(app, args)
    elif cmd == "show":
        command_show(app, args)
    elif cmd == "up":
        command_up(app, args)
    elif cmd == "check":
        command_check(app, args)
    elif cmd == "fetch":
        command_fetch(app, args)
    elif cmd == "down":
        command_down(app, args)
    elif cmd == "clean":
        command_clean(app, args)
    elif cmd == "rebuild":
        command_rebuild(app, args)
    else:
        parser.print_help()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        die(str(e))
