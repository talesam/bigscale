#!/usr/bin/env python3
"""Watch a BigScale deployment and report to Telegram.

Runs once per minute from a systemd timer on each server:
  bigscale-watch.py core   on the coordinator's server (engine, panel, main relay)
  bigscale-watch.py edge   on a server that runs an extra relay

Reports when a service goes down or comes back, when something looks like
abuse, and how many devices go through each server (a daily summary, and on
"/status" sent to the bot from the configured chat). Needs Python 3.10 and the
docker CLI; reads its settings from ~/.config/bigscale-watch/env.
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

CONFIG = Path.home() / ".config/bigscale-watch/env"
STATE = Path.home() / ".local/state/bigscale-watch/state.json"
DOWN_AFTER = 2  # consecutive failed runs before a service counts as down
LOGIN_FAILS = 5  # failed panel sign-ins in one run
RELAY_REFUSALS = 30  # relay connections refused in one run
INVITE_SHARE = 0.8  # share of the network's daily invite cap
REPORT_HOUR = 8

ROLES = {
    "core": {
        "containers": ["bigscale", "iroh-relay", "npm-proxy"],
        "urls": {
            "relay 2 (derp2.biglace.org)": "https://derp2.biglace.org/derp/probe",
            "site (biglace.org)": "https://biglace.org/",
        },
    },
    "edge": {
        "containers": ["derper", "npm-proxy", "sws-biglace"],
        "urls": {
            "network (vpn.biglace.org)": "https://vpn.biglace.org/key?v=113",
            "relay 1 (vpn.biglace.org)": "https://vpn.biglace.org/derp/probe",
            "iroh relay": "https://vpn.biglace.org/generate_204",
        },
    },
}


def read_config() -> dict[str, str]:
    values = {}
    for line in CONFIG.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.lstrip().startswith("#"):
            values[key.strip()] = value.strip()
    return values


def run(argv: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, capture_output=True, encoding="utf-8", timeout=timeout, check=False
    )


def container_running(name: str) -> bool:
    r = run(["docker", "inspect", "-f", "{{.State.Running}}", name])
    return r.returncode == 0 and r.stdout.strip() == "true"


def url_answers(url: str) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": "bigscale-watch"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status < 400
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def engine_nodes() -> list[dict] | None:
    """Nodes as the engine lists them; None when it does not answer."""
    r = run(["docker", "exec", "bigscale", "headscale", "nodes", "list", "-o", "json"])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def preferred_relays(db: Path) -> dict[int, int]:
    """Node id -> relay region the device picked as its home."""
    out = {}
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        for node_id, host_info in conn.execute("SELECT id, host_info FROM nodes"):
            try:
                region = (json.loads(host_info or "{}").get("NetInfo") or {}).get(
                    "PreferredDERP"
                )
            except json.JSONDecodeError:
                continue
            if isinstance(region, int):
                out[node_id] = region
    return out


def relay_names(raw: str) -> dict[int, str]:
    """REGIONS=999:vpn.biglace.org,900:derp2.biglace.org"""
    names = {}
    for item in raw.split(","):
        region, sep, name = item.partition(":")
        if sep and region.strip().isdigit():
            names[int(region)] = name.strip()
    return names


def device_summary(cfg: dict[str, str], nodes: list[dict]) -> str:
    homes = preferred_relays(Path(cfg["BIGSCALE_DB"]))
    names = relay_names(cfg.get("REGIONS", ""))
    online = [n for n in nodes if n.get("online")]
    per_relay = Counter(homes.get(int(n["id"])) for n in online)
    lines = [f"Aparelhos: {len(online)} online de {len(nodes)}"]
    for region, count in per_relay.most_common():
        label = (
            names.get(region, f"região {region}")
            if region is not None
            else "sem relay conhecido"
        )
        lines.append(f"  {label}: {count}")
    return "\n".join(lines)


def count_since(container: str, since: int, pattern: str) -> int:
    r = run(["docker", "logs", "--since", str(since), container])
    return len(re.findall(pattern, r.stdout + r.stderr))


def failed_logins(since: int) -> Counter[str]:
    """Panel sign-ins the panel refused, per client address, in the proxy log."""
    r = run(
        [
            "docker",
            "exec",
            "npm-proxy",
            "tail",
            "-n",
            "2000",
            "/data/logs/proxy-host-3_access.log",
        ]
    )
    fails: Counter[str] = Counter()
    for line in r.stdout.splitlines():
        m = re.match(
            r"\[([^\]]+)\] - (\d{3}) .*\"/api/auth/login\" \[Client ([^\]]+)\]", line
        )
        if not m or m.group(2) not in ("401", "403", "429"):
            continue
        at = datetime.strptime(m.group(1), "%d/%b/%Y:%H:%M:%S %z").timestamp()
        if at >= since:
            fails[m.group(3)] += 1
    return fails


def invites_today() -> tuple[int, int]:
    """Invites created since local midnight, and the network's daily cap."""
    r = run(["docker", "exec", "bigscale", "cat", "/data/invites.json"])
    invites = json.loads(r.stdout) if r.returncode == 0 else []
    s = run(["docker", "exec", "bigscale", "cat", "/data/network-settings.json"])
    cap = json.loads(s.stdout).get("dailyNetwork", 100) if s.returncode == 0 else 100
    midnight = (
        datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    )
    made = sum(
        1
        for i in invites
        if datetime.fromisoformat(i["createdAt"].replace("Z", "+00:00")) >= midnight
    )
    return made, cap


def send(cfg: dict[str, str], text: str) -> None:
    data = urllib.parse.urlencode({"chat_id": cfg["CHAT_ID"], "text": text}).encode()
    url = f"https://api.telegram.org/bot{cfg['TOKEN']}/sendMessage"
    with urllib.request.urlopen(url, data=data, timeout=20):
        pass


def status_requested(cfg: dict[str, str], state: dict) -> bool:
    """Whether the owner's chat sent /status since the last run."""
    query = urllib.parse.urlencode(
        {"offset": state.get("update_offset", 0), "timeout": 0}
    )
    url = f"https://api.telegram.org/bot{cfg['TOKEN']}/getUpdates?{query}"
    with urllib.request.urlopen(url, timeout=20) as resp:
        updates = json.load(resp).get("result", [])
    asked = False
    for u in updates:
        state["update_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) == cfg["CHAT_ID"] and msg.get(
            "text", ""
        ).startswith("/status"):
            asked = True
    return asked


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, STATE)


def main() -> int:
    role = sys.argv[1] if len(sys.argv) == 2 else ""
    if role not in ROLES:
        print("usage: bigscale-watch.py core|edge", file=sys.stderr)
        return 2
    cfg = read_config()
    state = load_state()
    now = int(time.time())
    since = state.get("last_run", now - 60)
    host = cfg.get("HOST_LABEL", role)
    messages = []

    checks = {
        f"{name} ({host})": container_running(name)
        for name in ROLES[role]["containers"]
    }
    checks.update({name: url_answers(url) for name, url in ROLES[role]["urls"].items()})
    nodes = engine_nodes() if role == "core" else None
    if role == "core":
        checks["coordenador da rede"] = nodes is not None

    fails = state.setdefault("fails", {})
    down_since = state.setdefault("down_since", {})
    for name, ok in checks.items():
        if ok:
            fails[name] = 0
            if name in down_since:
                minutes = (now - down_since.pop(name)) // 60
                messages.append(f"🟢 {name} voltou (ficou fora ~{minutes} min)")
            continue
        fails[name] = fails.get(name, 0) + 1
        if fails[name] == DOWN_AFTER:
            down_since[name] = now - 60 * (DOWN_AFTER - 1)
            state.setdefault("outages_today", []).append(name)
            messages.append(f"🔴 {name} fora do ar")

    abuse = []
    if role == "core":
        for addr, n in failed_logins(since).items():
            if n >= LOGIN_FAILS:
                abuse.append(
                    f"{n} tentativas erradas de login no painel vindas de {addr}"
                )
        made, cap = invites_today()
        if (
            made >= cap * INVITE_SHARE
            and state.get("invites_warned") != datetime.now().date().isoformat()
        ):
            state["invites_warned"] = datetime.now().date().isoformat()
            abuse.append(f"{made} convites criados hoje (limite diário {cap})")
    else:
        refused = count_since("derper", since, r"rejected: admission controller")
        if refused >= RELAY_REFUSALS:
            abuse.append(
                f"relay 2 recusou {refused} conexões de aparelhos de fora da rede"
            )
    if abuse:
        state["abuse_today"] = state.get("abuse_today", 0) + len(abuse)
        messages.append("⚠️ Possível abuso:\n" + "\n".join(f"• {a}" for a in abuse))

    if role == "core" and nodes is not None:
        today = datetime.now().date().isoformat()
        daily = datetime.now().hour >= REPORT_HOUR and state.get("reported") != today
        if daily or status_requested(cfg, state):
            outages = state.get("outages_today", [])
            report = [
                "📊 BigScale",
                device_summary(cfg, nodes),
                f"Quedas desde o último resumo: {len(outages)}"
                + (f" ({', '.join(outages)})" if outages else ""),
                f"Alertas de abuso desde o último resumo: {state.get('abuse_today', 0)}",
            ]
            messages.append("\n".join(report))
            if daily:
                state.update(reported=today, outages_today=[], abuse_today=0)

    for text in messages:
        send(cfg, text)
    state["last_run"] = now
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
