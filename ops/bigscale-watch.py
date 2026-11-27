#!/usr/bin/env python3
"""Watch a BigScale deployment and report to Telegram.

  bigscale-watch.py hub             on a separate server, every minute from a timer
  bigscale-watch.py snapshot ROLE   on a watched server (ROLE is core or edge), run by
                                    the hub over SSH with a key limited to this command

The hub checks the public addresses from outside, asks each server for a
snapshot (containers, devices per relay, signs of abuse) and tells the chat when
something goes down or comes back, when something looks like abuse, and how many
devices go through each relay: daily and when the chat sends /status.

The hub reads `env` next to this script (see env.example); a snapshot needs the
docker CLI, plus the engine's database on the core server.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SNAPSHOT_STATE = Path.home() / ".local/state/bigscale-watch/snapshot.json"
BIGSCALE_DB = Path.home() / "Docker/BigScale/data/server/db.sqlite"
DOWN_AFTER = 2  # consecutive failed runs before something counts as down
LOGIN_FAILS = 5  # failed panel sign-ins from one address between two runs
RELAY_REFUSALS = 30  # relay connections refused between two runs
INVITE_SHARE = 0.8  # share of the network's daily invite cap
REPORT_HOUR = 8

CONTAINERS = {
    "core": ["bigscale", "iroh-relay", "npm-proxy"],
    "edge": ["derper", "npm-proxy", "sws-biglace"],
}
URLS = {
    "rede (vpn.biglace.org)": "https://vpn.biglace.org/key?v=113",
    "relay 1 (vpn.biglace.org)": "https://vpn.biglace.org/derp/probe",
    "relay 2 (derp2.biglace.org)": "https://derp2.biglace.org/derp/probe",
    "relay do iroh": "https://vpn.biglace.org/generate_204",
    "site (biglace.org)": "https://biglace.org/",
}
SERVER_NAMES = {"core": "servidor do BigScale", "edge": "servidor do site"}


def run(argv: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, capture_output=True, encoding="utf-8", timeout=timeout, check=False
    )


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


# ─── Snapshot: runs on a watched server ──────────────────────────────────────


def container_running(name: str) -> bool:
    r = run(["docker", "inspect", "-f", "{{.State.Running}}", name])
    return r.returncode == 0 and r.stdout.strip() == "true"


def devices() -> dict | None:
    """Online and total devices, and the online ones per home relay region."""
    r = run(["docker", "exec", "bigscale", "headscale", "nodes", "list", "-o", "json"])
    if r.returncode != 0:
        return None
    try:
        nodes = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None
    homes = {}
    with sqlite3.connect(f"file:{BIGSCALE_DB}?mode=ro", uri=True) as conn:
        for node_id, host_info in conn.execute("SELECT id, host_info FROM nodes"):
            try:
                net = json.loads(host_info or "{}").get("NetInfo") or {}
            except json.JSONDecodeError:
                continue
            homes[str(node_id)] = net.get("PreferredDERP")
    online = [n for n in nodes if n.get("online")]
    per_region = Counter(str(homes.get(str(n["id"]))) for n in online)
    return {"online": len(online), "total": len(nodes), "per_region": per_region}


def failed_logins(since: float) -> Counter[str]:
    """Panel sign-ins refused since `since`, per client address, from the proxy log."""
    r = run(
        ["docker", "exec", "npm-proxy", "tail", "-n", "2000",
         "/data/logs/proxy-host-3_access.log"]
    )  # fmt: skip
    fails: Counter[str] = Counter()
    pattern = r'\[([^\]]+)\] - (\d{3}) .*"/api/auth/login" \[Client ([^\]]+)\]'
    for line in r.stdout.splitlines():
        m = re.match(pattern, line)
        if not m or m.group(2) not in ("401", "403", "429"):
            continue
        at = datetime.strptime(m.group(1), "%d/%b/%Y:%H:%M:%S %z").timestamp()
        if at >= since:
            fails[m.group(3)] += 1
    return fails


def invites_today() -> list[int]:
    """Invites created since local midnight, and the network's daily cap."""
    r = run(["docker", "exec", "bigscale", "cat", "/data/invites.json"])
    invites = json.loads(r.stdout) if r.returncode == 0 else []
    s = run(["docker", "exec", "bigscale", "cat", "/data/network-settings.json"])
    cap = json.loads(s.stdout).get("dailyNetwork", 100) if s.returncode == 0 else 100
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0)
    made = sum(
        1
        for i in invites
        if datetime.fromisoformat(i["createdAt"].replace("Z", "+00:00")) >= midnight
    )
    return [made, cap]


def snapshot(role: str) -> dict:
    state = load_json(SNAPSHOT_STATE)
    now = time.time()
    since = state.get("last", now - 60)
    snap: dict = {"containers": {c: container_running(c) for c in CONTAINERS[role]}}
    if role == "core":
        snap["devices"] = devices()
        snap["login_fails"] = failed_logins(since)
        snap["invites"] = invites_today()
    else:
        r = run(["docker", "logs", "--since", str(int(since)), "derper"])
        snap["relay_refusals"] = (r.stdout + r.stderr).count(
            "rejected: admission controller"
        )
    save_json(SNAPSHOT_STATE, {"last": now})
    return snap


# ─── Hub: runs on the bot's server ───────────────────────────────────────────


def read_config() -> dict[str, str]:
    values = {}
    for line in (HERE / "env").read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.lstrip().startswith("#"):
            values[key.strip()] = value.strip()
    return values


def url_answers(url: str) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": "bigscale-watch"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status < 400
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def remote_snapshot(target: str) -> dict | None:
    """The snapshot of `user@host:port`; its key only runs the snapshot command."""
    login, _, port = target.rpartition(":")
    argv = ["ssh", "-i", str(HERE / "id_ed25519"), "-p", port,
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", f"UserKnownHostsFile={HERE / 'known_hosts'}", login]  # fmt: skip
    try:
        r = run(argv, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    # The snapshot is the last line: a login banner may come before it.
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except json.JSONDecodeError:
        return None


def telegram(cfg: dict[str, str], method: str, params: dict) -> dict:
    url = f"https://api.telegram.org/bot{cfg['TOKEN']}/{method}"
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(url, data=data, timeout=20) as resp:
        return json.load(resp)


def status_requested(cfg: dict[str, str], state: dict) -> bool:
    """Whether the configured chat sent /status since the last run."""
    offset = state.get("update_offset", 0)
    updates = telegram(cfg, "getUpdates", {"offset": offset, "timeout": 0})["result"]
    asked = False
    for u in updates:
        state["update_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        chat = str(msg.get("chat", {}).get("id"))
        asked |= chat == cfg["CHAT_ID"] and msg.get("text", "").startswith("/status")
    return asked


def region_names(raw: str) -> dict[str, str]:
    """REGIONS=999:vpn.biglace.org,900:derp2.biglace.org"""
    names = {}
    for item in raw.split(","):
        region, sep, name = item.partition(":")
        if sep:
            names[region.strip()] = name.strip()
    return names


def report(cfg: dict[str, str], core: dict | None, state: dict) -> str:
    lines = ["📊 BigScale"]
    found = (core or {}).get("devices")
    if found:
        lines.append(f"Aparelhos: {found['online']} online de {found['total']}")
        names = region_names(cfg.get("REGIONS", ""))
        by_count = sorted(found["per_region"].items(), key=lambda kv: -kv[1])
        for region, count in by_count:
            lines.append(f"  {names.get(region, f'sem relay ({region})')}: {count}")
    else:
        lines.append("Aparelhos: o coordenador não respondeu")
    outages = state.get("outages", [])
    listed = f" ({', '.join(outages)})" if outages else ""
    lines.append(f"Quedas desde o último resumo: {len(outages)}{listed}")
    lines.append(f"Alertas de abuso desde o último resumo: {state.get('abuse', 0)}")
    down = list(state.get("down_since", {}))
    if down:
        lines.append("Fora do ar agora: " + ", ".join(down))
    return "\n".join(lines)


def hub() -> int:
    cfg = read_config()
    state_path = HERE / "state.json"
    state = load_json(state_path)
    now = int(time.time())
    messages = []

    checks = {name: url_answers(url) for name, url in URLS.items()}
    snaps = {role: remote_snapshot(cfg[role.upper()]) for role in CONTAINERS}
    for role, snap in snaps.items():
        server = SERVER_NAMES[role]
        checks[f"{server} (acesso)"] = snap is not None
        for name, ok in (snap or {}).get("containers", {}).items():
            checks[f"{name} ({server})"] = ok
    if snaps["core"] is not None:
        checks["coordenador da rede"] = snaps["core"].get("devices") is not None

    fails = state.setdefault("fails", {})
    down_since = state.setdefault("down_since", {})
    for name, ok in checks.items():
        if ok:
            fails[name] = 0
            if name in down_since:
                minutes = max(1, (now - down_since.pop(name)) // 60)
                messages.append(f"🟢 {name} voltou (ficou fora ~{minutes} min)")
            continue
        fails[name] = fails.get(name, 0) + 1
        if fails[name] == DOWN_AFTER:
            down_since[name] = now - 60 * (DOWN_AFTER - 1)
            state.setdefault("outages", []).append(name)
            messages.append(f"🔴 {name} fora do ar")

    abuse = []
    core, edge = snaps["core"] or {}, snaps["edge"] or {}
    for addr, n in core.get("login_fails", {}).items():
        if n >= LOGIN_FAILS:
            abuse.append(f"{n} tentativas erradas de login no painel vindas de {addr}")
    today = datetime.now().date().isoformat()
    made, cap = core.get("invites", [0, 100])
    if made >= cap * INVITE_SHARE and state.get("invites_warned") != today:
        state["invites_warned"] = today
        abuse.append(f"{made} convites criados hoje (limite diário {cap})")
    if edge.get("relay_refusals", 0) >= RELAY_REFUSALS:
        n = edge["relay_refusals"]
        abuse.append(f"relay 2 recusou {n} conexões de aparelhos de fora da rede")
    if abuse:
        state["abuse"] = state.get("abuse", 0) + len(abuse)
        messages.append("⚠️ Possível abuso:\n" + "\n".join(f"• {a}" for a in abuse))

    daily = datetime.now().hour >= REPORT_HOUR and state.get("reported") != today
    if status_requested(cfg, state) or daily:
        messages.append(report(cfg, snaps["core"], state))
        if daily:
            state.update(reported=today, outages=[], abuse=0)

    for text in messages:
        telegram(cfg, "sendMessage", {"chat_id": cfg["CHAT_ID"], "text": text})
    save_json(state_path, state)
    return 0


def main() -> int:
    match sys.argv[1:]:
        case ["hub"]:
            return hub()
        case ["snapshot", role] if role in CONTAINERS:
            print(json.dumps(snapshot(role)))
            return 0
    print("usage: bigscale-watch.py hub | snapshot core|edge", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
