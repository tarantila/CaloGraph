#!/usr/bin/env python3
"""Retain an existing backup agent's opt-in while updating its Compose image."""

from __future__ import annotations

import argparse
import copy
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
from pathlib import Path

ARCHIVE_SOURCES = {
    "SECRETS_SOURCE_FILE": "/backup-input/environment.env",
    "SECRETS_SOURCE_DIR": "/backup-input/secrets",
}
INSPECTION = (
    '{"id":{{json .Id}},"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"oneoff":{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '"running":{{json .State.Running}},"image":{{json .Image}},'
    '"environment":{{json .Config.Env}},"mounts":{{json .Mounts}}}'
)


class UpdateRefused(RuntimeError):
    """An actionable, constant diagnostic that contains no runtime secret values."""


def docker(*arguments: str) -> str:
    # Inspections can contain environment values: never forward their output/errors.
    return subprocess.run(["docker", *arguments], check=True, capture_output=True,
                          text=True).stdout.strip()


def owned_container(project: str, identifier: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{12,64}", identifier):
        raise UpdateRefused("invalid container identity")
    container = json.loads(docker("inspect", "--format", INSPECTION, identifier))
    if container["project"] != project or container["service"] != "backup-agent":
        raise UpdateRefused("backup-agent ownership changed")
    return container


def containers(project: str) -> list[str]:
    return docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={project}",
                  "--filter", "label=com.docker.compose.service=backup-agent").split()


def source_path(value: str, *, directory: bool) -> str:
    path = Path(value)
    if not path.is_absolute() or "\n" in value or "\r" in value:
        raise UpdateRefused("invalid backup source path")
    cursor = Path(path.anchor)
    for component in path.parts[1:]:
        cursor /= component
        if stat.S_ISLNK(cursor.lstat().st_mode):
            raise UpdateRefused("symlink in backup source")
    mode = cursor.stat().st_mode
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)) or not os.access(cursor, os.R_OK):
        raise UpdateRefused("unreadable backup source")
    return str(cursor.resolve(strict=True))


def archive_target(value: str) -> bool:
    normalized = posixpath.normpath("/" + value.lstrip("/"))
    return normalized == "/backup-input" or normalized.startswith("/backup-input/")


def snapshot(container: dict) -> dict:
    environment = dict(item.split("=", 1) for item in container["environment"])
    if environment.get("BACKUP_AGENT_ENABLED") != "true":
        raise UpdateRefused("running backup-agent enablement cannot be verified")
    mode = environment.get("BACKUP_INCLUDE_SECRETS", "false")
    if mode not in {"true", "false"}:
        raise UpdateRefused("unknown backup archive mode")
    archive_mounts = [mount for mount in container["mounts"]
                      if archive_target(mount["Destination"])]
    result = {"include_secrets": mode, "sources": {}}
    if mode == "false":
        if archive_mounts:
            raise UpdateRefused("unexpected backup archive mounts")
        return result
    if len(archive_mounts) != 2:
        raise UpdateRefused("missing or unexpected backup archive mounts")
    for key, target in ARCHIVE_SOURCES.items():
        mounts = [mount for mount in archive_mounts if mount["Destination"] == target]
        if environment.get(key) != target or len(mounts) != 1:
            raise UpdateRefused("unexpected backup archive source")
        mount = mounts[0]
        if mount["Type"] != "bind" or mount["RW"] is not False:
            raise UpdateRefused("backup archive source must be a read-only bind")
        result["sources"][key] = source_path(mount["Source"], directory=key.endswith("DIR"))
    return result


def compose(plan: dict, *arguments: str, all_profiles: bool = False,
            capture: bool = False) -> str:
    environment = dict(os.environ)
    environment["COMPOSE_FILE"] = plan["compose_file"]
    environment["COMPOSE_PATH_SEPARATOR"] = plan["separator"]
    command = ["docker", "compose", "--project-name", plan["project"], "--profile",
               "*" if all_profiles else "backup", *arguments]
    result = subprocess.run(command, env=environment, check=True, text=True,
                            capture_output=capture)
    return result.stdout.strip() if capture else ""


def write_json(path: Path, value: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        os.chmod(path, 0o600)
        json.dump(value, stream)


def prepare(project: str, root: Path) -> None:
    target = json.load(sys.stdin)
    identifiers = containers(project)
    if not identifiers:
        return
    if len(identifiers) != 1:
        raise UpdateRefused("multiple backup-agent containers")
    container = owned_container(project, identifiers[0])
    if str(container.get("oneoff", "false")).lower() == "true" or not container["running"]:
        print("Backup agent is stopped or one-off; leaving its state unchanged.")
        return
    retained = snapshot(container)
    service = target["services"]["backup-agent"]
    image = service["image"]
    if any(archive_target(mount["target"])
           and (retained["include_secrets"] != "true"
                or mount["target"] not in ARCHIVE_SOURCES.values())
           for mount in service.get("volumes", [])):
        raise UpdateRefused("unexpected backup archive access in target Compose configuration")
    environment = {"BACKUP_AGENT_ENABLED": "true", "BACKUP_INCLUDE_SECRETS": retained["include_secrets"]}
    mounts = []
    for key, source in retained["sources"].items():
        destination = ARCHIVE_SOURCES[key]
        environment[key] = destination
        mounts.append({"type": "bind", "source": source.replace("$", "$$"),
                       "target": destination, "read_only": True,
                       "bind": {"create_host_path": False}})
    patch = {"environment": environment}
    if mounts:
        patch["volumes"] = mounts
    override = root / "backup-agent-override.json"
    write_json(override, {"services": {"backup-agent": patch}})
    # Compose resolves COMPOSE_FILE from the shell or .env, including VPN overlays.
    effective = dict(line.split("=", 1) for line in docker("compose", "config", "--environment").splitlines()
                     if line.startswith(("COMPOSE_FILE=", "COMPOSE_PATH_SEPARATOR=")))
    separator = effective.get("COMPOSE_PATH_SEPARATOR", os.pathsep)
    files = effective.get("COMPOSE_FILE") or str(Path.cwd() / "docker-compose.yml")
    if not separator or any(char in files + separator for char in "\r\n"):
        raise UpdateRefused("invalid Compose file selection")
    plan = {"project": project, "container": container["id"], "image": image,
            "retained": retained, "separator": separator,
            "compose_file": files + separator + str(override)}
    resolved = json.loads(compose(plan, "config", "--format", "json", all_profiles=True, capture=True))
    # Adding the private opt-in must not change any other service or resource.
    expected = copy.deepcopy(target)
    expected_service = expected["services"]["backup-agent"]
    expected_service.setdefault("environment", {}).update(environment)
    expected_volumes = {mount["target"]: mount for mount in expected_service.get("volumes", [])}
    for mount in mounts:
        expected_volumes[mount["target"]] = mount
    resolved_service = resolved["services"]["backup-agent"]
    actual_volumes = {mount["target"]: mount for mount in resolved_service.get("volumes", [])}
    # Compose may retain escaped dollars in its rendered bind-source paths.
    for collection in (expected_volumes, actual_volumes):
        for mount in collection.values():
            if mount.get("type") == "bind":
                mount["source"] = mount["source"].replace("$$", "$")
                if mount["target"] in ARCHIVE_SOURCES.values():
                    # Our raw archive override always explicitly sets false; some
                    # Compose versions omit it from the rendered representation.
                    # Do not generalize that omission to other bind mounts.
                    mount.setdefault("bind", {}).setdefault("create_host_path", False)
    expected_service.pop("volumes", None)
    resolved_service.pop("volumes", None)
    if expected_volumes != actual_volumes or expected != resolved:
        raise UpdateRefused("backup opt-in changed target Compose resources")
    write_json(root / "backup-agent-plan.json", plan)
    print("Existing backup agent selected for image update; archive mode and source mounts retained.")


def pull(plan: dict, root: Path) -> None:
    compose(plan, "pull", "backup-agent")
    image_id = docker("image", "inspect", "--format", "{{.Id}}", plan["image"])
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise UpdateRefused("cannot verify prepared backup image")
    with (root / "backup-agent-image").open("x", encoding="utf-8") as stream:
        os.chmod(stream.name, 0o600)
        stream.write(image_id)


def update(plan: dict, root: Path) -> None:
    expected_image = (root / "backup-agent-image").read_text()
    current = containers(plan["project"])
    if len(current) != 1 or current[0] != plan["container"][:len(current[0])]:
        raise UpdateRefused("backup agent changed during update")
    container = owned_container(plan["project"], current[0])
    if (container["id"] != plan["container"] or not container["running"]
            or snapshot(container) != plan["retained"]):
        raise UpdateRefused("backup-agent state changed during update")
    if docker("image", "inspect", "--format", "{{.Id}}", plan["image"]) != expected_image:
        raise UpdateRefused("prepared backup image changed during update")
    compose(plan, "up", "-d", "--no-build", "--pull", "never", "--no-deps", "--wait", "backup-agent")
    current = containers(plan["project"])
    if len(current) != 1:
        raise UpdateRefused("backup-agent update did not retain a single agent")
    container = owned_container(plan["project"], current[0])
    if (not container["running"] or container["image"] != expected_image
            or snapshot(container) != plan["retained"]):
        raise UpdateRefused("backup-agent image or retained configuration verification failed")
    print("Backup agent updated and running with its retained archive configuration.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "pull", "update"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--project")
    args = parser.parse_args()
    if args.action == "prepare":
        if not args.project:
            raise UpdateRefused("missing project identity")
        prepare(args.project, args.directory)
    else:
        path = args.directory / "backup-agent-plan.json"
        if path.exists():
            plan = json.loads(path.read_text())
            (pull if args.action == "pull" else update)(plan, args.directory)


if __name__ == "__main__":
    try:
        main()
    except UpdateRefused as exc:
        print(f"Backup-agent update refused: {exc}.", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("Backup-agent update refused: verify the current project's agent, target configuration, "
              "read-only archive sources, and prepared image. No automatic fallback is used.", file=sys.stderr)
        raise SystemExit(1) from None
