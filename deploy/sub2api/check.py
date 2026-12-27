"""Check the Compose model with synthetic values only. Does not deploy or pull."""
import json
import os
from pathlib import Path
import re
import subprocess

from init_env import settings

HERE = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def render(values):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("S2_", "COMPOSE_"))}
    env.update(values)
    cmd = ["docker", "compose", "--env-file", ".env.example", "-f", "compose.yaml",
           "config", "--format", "json"]
    return subprocess.run(cmd, cwd=HERE, env=env, capture_output=True, timeout=30)


def check():
    values = settings("ops@example.org", 18081)
    keys = {s.split("=", 1)[0] for s in (HERE / ".env.example").read_text("utf8").splitlines()
            if s and not s.startswith("#")}
    require(keys == values.keys(), "Template and initializer disagree")
    report = render(values)
    require(report.returncode == 0, "docker compose config failed. Check your Compose version.")
    cfg = json.loads(report.stdout)
    require(cfg["name"] == "routelens-sub2api", "Unexpected Compose project")
    services = cfg["services"]
    require(set(services) == {"sub2api", "postgres", "redis"}, "Unexpected service set")
    app = services["sub2api"]
    ports = app["ports"]
    require(len(ports) == 1 and ports[0]["host_ip"] == "127.0.0.1"
            and str(ports[0]["published"]) == "18081" and int(ports[0]["target"]) == 8080,
            "Unexpected published port")
    require(cfg["networks"]["storage"]["internal"], "Storage network must be internal")
    for name, service in services.items():
        require(re.search(r"@sha256:[a-f0-9]{64}$", service["image"]), "Unpinned image")
        require(service.get("healthcheck", {}).get("test"), "Missing health check")
        require(all(v["type"] == "volume" for v in service["volumes"]), "Unexpected bind mount")
        if name != "sub2api":
            require(not service.get("ports") and set(service["networks"]) == {"storage"},
                    "Storage must not publish ports or join the gateway network")
            require(app["depends_on"][name]["condition"] == "service_healthy",
                    "Application should wait for storage health")
    require(len(cfg["volumes"]) == 3 and not any(v.get("external") for v in cfg["volumes"].values()),
            "Expected three managed volumes")
    db = services["postgres"]
    store = db["volumes"][0]["target"]
    require(db["environment"]["PGDATA"].startswith(store + "/"), "Database not using its volume")
    require(app["environment"]["DATABASE_PASSWORD"] == db["environment"]["POSTGRES_PASSWORD"]
            == values["S2_DB_PASSWORD"], "Database credential mismatch")
    require(app["environment"]["REDIS_PASSWORD"] == services["redis"]["environment"]["REDISCLI_AUTH"]
            == values["S2_REDIS_PASSWORD"], "Redis credential mismatch")
    missing = render({**values, "S2_ADMIN_PASSWORD": ""})
    require(missing.returncode != 0 and b"S2_ADMIN_PASSWORD" in missing.stderr,
            "Missing admin password should prevent configuration")
    print("Compose configuration passed. No container was started.")


if __name__ == "__main__":
    check()
