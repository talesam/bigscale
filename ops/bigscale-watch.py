#!/usr/bin/env python3
"""Watch a BigScale deployment and talk about it on Telegram, in Portuguese.

  bigscale-watch.py hub             on a separate server, every minute from a timer
  bigscale-watch.py chat            on the same server, always running: answers the chat
  bigscale-watch.py snapshot ROLE   on a watched server (ROLE is core or edge), run by
                                    the hub over SSH with a key limited to this command

The hub checks the public addresses from outside, asks each server for a
snapshot (containers, devices per relay, signs of abuse), keeps the result in
state.json and tells the chat when something goes down or comes back, when
something looks like abuse, and every morning how things stand. The chat
process answers commands and plain questions from that state right away.

Both read `env` next to this script (see env.example); a snapshot needs the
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
import unicodedata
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
# Check id -> label. Containers are checked inside each server, addresses from outside.
CONTAINER_LABELS = {
    "bigscale": "Coordenador e painel",
    "iroh-relay": "Relay do iroh",
    "npm-proxy": "Proxy HTTPS",
    "derper": "Relay 2",
    "sws-biglace": "Site",
}
URLS = {
    "url:rede": ("Coordenação da rede", "https://vpn.biglace.org/key?v=113"),
    "url:relay1": ("Relay 1 · vpn.biglace.org", "https://vpn.biglace.org/derp/probe"),
    "url:relay2": (
        "Relay 2 · derp2.biglace.org",
        "https://derp2.biglace.org/derp/probe",
    ),
    "url:iroh": ("Relay do iroh", "https://vpn.biglace.org/generate_204"),
    "url:site": ("Site · biglace.org", "https://biglace.org/"),
}
SERVER_NAMES = {"core": "Servidor do BigScale", "edge": "Servidor do site"}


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


# ─── Hub and chat: run on the bot's server ───────────────────────────────────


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


def telegram(cfg: dict[str, str], method: str, params: dict, timeout: int = 20) -> dict:
    url = f"https://api.telegram.org/bot{cfg['TOKEN']}/{method}"
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(url, data=data, timeout=timeout) as resp:
        return json.load(resp)


def say(cfg: dict[str, str], markdown: str) -> None:
    """Send a rich message (Bot API 10.2+), or its bare text if Telegram refuses it."""
    rich = {"markdown": markdown, "skip_entity_detection": True}
    try:
        telegram(cfg, "sendRichMessage",
                 {"chat_id": cfg["CHAT_ID"], "rich_message": json.dumps(rich)})  # fmt: skip
    except urllib.error.HTTPError as e:
        print(
            f"sendRichMessage refused ({e.code}); sending plain text", file=sys.stderr
        )
        text = re.sub(r"<[^>]+>|[#*|`]", "", markdown)
        telegram(cfg, "sendMessage", {"chat_id": cfg["CHAT_ID"], "text": text})


def label(check: str) -> str:
    """'core:bigscale' -> 'Coordenador e painel · Servidor do BigScale'."""
    if check in URLS:
        return URLS[check][0]
    role, _, what = check.partition(":")
    server = SERVER_NAMES.get(role, role)
    if what == "ssh":
        return f"Acesso ao {server.lower()}"
    if what == "engine":
        return "Coordenador da rede respondendo"
    return f"{CONTAINER_LABELS.get(what, what)} · {server}"


def when(ts: float, fmt: str = "t") -> str:
    """A time each reader's app shows in their own time zone and language."""
    shown = datetime.fromtimestamp(ts).strftime("%H:%M")
    return f'<tg-time unix="{int(ts)}" format="{fmt}">{shown}</tg-time>'


def hub() -> int:
    cfg = read_config()
    state_path = HERE / "state.json"
    state = load_json(state_path)
    now = int(time.time())
    messages = []

    checks = {check: url_answers(url) for check, (_, url) in URLS.items()}
    # A server left empty in env is checked only from outside.
    watched = [role for role in CONTAINERS if cfg.get(role.upper())]
    snaps = {role: remote_snapshot(cfg[role.upper()]) for role in watched}
    for role, snap in snaps.items():
        checks[f"{role}:ssh"] = snap is not None
        for name, ok in (snap or {}).get("containers", {}).items():
            checks[f"{role}:{name}"] = ok
    if snaps.get("core") is not None:
        checks["core:engine"] = snaps["core"].get("devices") is not None

    fails = state.setdefault("fails", {})
    down_since = state.setdefault("down_since", {})
    for check, ok in checks.items():
        if ok:
            fails[check] = 0
            if check in down_since:
                minutes = max(1, (now - down_since.pop(check)) // 60)
                messages.append(
                    f"## 🟢 De volta\n**{label(check)}** voltou depois de "
                    f"cerca de {minutes} min fora."
                )
            continue
        fails[check] = fails.get(check, 0) + 1
        if fails[check] == DOWN_AFTER:
            down_since[check] = now - 60 * (DOWN_AFTER - 1)
            state.setdefault("outages", []).append(label(check))
            messages.append(
                f"## 🔴 Fora do ar\n**{label(check)}** não responde "
                f"desde {when(down_since[check])}."
            )

    abuse = []
    core, edge = snaps.get("core") or {}, snaps.get("edge") or {}
    for addr, n in core.get("login_fails", {}).items():
        if n >= LOGIN_FAILS:
            where = addr.replace("`", "")
            abuse.append(f"{n} tentativas erradas de entrar no painel, de `{where}`")
    today = datetime.now().date().isoformat()
    made, cap = core.get("invites", [0, 100])
    if made >= cap * INVITE_SHARE and state.get("invites_warned") != today:
        state["invites_warned"] = today
        abuse.append(f"{made} convites criados hoje, perto do limite diário de {cap}")
    if edge.get("relay_refusals", 0) >= RELAY_REFUSALS:
        n = edge["relay_refusals"]
        abuse.append(f"o relay 2 recusou {n} conexões de aparelhos de fora da rede")
    if abuse:
        state["abuse"] = state.get("abuse", 0) + len(abuse)
        messages.append("## ⚠️ Possível abuso\n" + "\n".join(f"- {a}" for a in abuse))

    state["last"] = {"at": now, "checks": checks, "core": snaps.get("core")}
    if datetime.now().hour >= REPORT_HOUR and state.get("reported") != today:
        messages.append(summary(cfg, state, morning=True))
        state.update(reported=today, outages=[], abuse=0)

    for text in messages:
        say(cfg, text)
    save_json(state_path, state)
    return 0


# ─── What the bot says ───────────────────────────────────────────────────────

NAV = (
    '<tg-button-row align="center">'
    '<tg-button type="callback_data" style="primary" data="resumo">📊 Resumo</tg-button>'
    '<tg-button type="callback_data" data="servicos">🛠 Serviços</tg-button>'
    '<tg-button type="callback_data" data="aparelhos">📱 Aparelhos</tg-button>'
    "</tg-button-row>"
)


def region_names(raw: str) -> dict[str, str]:
    """REGIONS=999:vpn.biglace.org,900:derp2.biglace.org"""
    names = {}
    for item in raw.split(","):
        region, sep, name = item.partition(":")
        if sep:
            names[region.strip()] = name.strip()
    return names


def checked_at(state: dict) -> str:
    at = (state.get("last") or {}).get("at")
    return f"*Checado {when(at, 'r')}*" if at else "*Ainda sem nenhuma checagem.*"


def devices_view(cfg: dict[str, str], state: dict) -> str:
    found = ((state.get("last") or {}).get("core") or {}).get("devices")
    if not found:
        return (
            "### 📱 Aparelhos\n*Sem dados agora: o servidor do BigScale não respondeu.*"
        )
    names = region_names(cfg.get("REGIONS", ""))
    rows = sorted(found["per_region"].items(), key=lambda kv: -kv[1])
    online = found["online"] or 1
    lines = [
        f"### 📱 Aparelhos · {found['online']} online de {found['total']}",
        "| Servidor | Aparelhos | Parte da rede |",
        "|:--|:--:|:--|",
    ]
    for region, count in rows:
        share = count / online
        bar = "▰" * round(10 * share) + "▱" * (10 - round(10 * share))
        name = names.get(region, "sem relay")
        lines.append(f"| {name} | **{count}** | `{bar}` {share:.0%} |")
    return "\n".join(lines)


def services_view(state: dict, full: bool) -> str:
    checks = (state.get("last") or {}).get("checks", {})
    if not checks:
        return "### 🛠 Serviços\n*Ainda sem nenhuma checagem.*"
    down = [c for c, ok in checks.items() if not ok]
    if not full:
        if not down:
            return f"### 🛠 Serviços\n✅ Todos os {len(checks)} serviços no ar."
        return f"### 🛠 Serviços · {len(down)} fora do ar\n" + "\n".join(
            f"- ❌ {label(c)}" for c in down
        )
    groups = {
        f"🖥 {SERVER_NAMES['core']}": [c for c in checks if c.startswith("core:")],
        f"🖥 {SERVER_NAMES['edge']}": [c for c in checks if c.startswith("edge:")],
        "🌍 Vistos de fora": [c for c in checks if c.startswith("url:")],
    }
    title = "tudo no ar" if not down else f"{len(down)} fora do ar"
    lines = [f"## 🛠 Serviços · {title}"]
    for heading, items in groups.items():
        if not items:
            continue
        lines += [f"### {heading}", "| Serviço | Estado |", "|:--|:--:|"]
        for c in items:
            name = label(c).split(" · ")[0] if c[:4] in ("core", "edge") else label(c)
            lines.append(f"| {name} | {'✅ no ar' if checks[c] else '❌ fora'} |")
    return "\n".join(lines)


def summary(cfg: dict[str, str], state: dict, morning: bool = False) -> str:
    checks = (state.get("last") or {}).get("checks", {})
    down = sum(1 for ok in checks.values() if not ok)
    mood = "🟢 tudo no ar" if not down else f"🔴 {down} serviço(s) fora do ar"
    title = "☀️ Bom dia! Resumo do BigScale" if morning else "🕸️ BigScale agora"
    since = "Últimas 24 horas" if morning else "Desde o resumo das 8h"
    outages = list(dict.fromkeys(state.get("outages", [])))
    history = [
        f"### 🕒 {since}",
        "| Quedas | Alertas de abuso |",
        "|:--:|:--:|",
        f"| **{len(outages)}** | **{state.get('abuse', 0)}** |",
    ]
    if outages:
        history.append("Caíram: " + ", ".join(outages) + ".")
    return "\n\n".join([
        f"# {title}\n{mood}",
        devices_view(cfg, state),
        services_view(state, full=False),
        "\n".join(history),
        "---",
        checked_at(state),
        NAV,
    ])  # fmt: skip


HELP = "\n".join([
    "# 👋 Oi! Eu sou o vigia do BigScale",
    "Fico de olho na rede o tempo todo e falo com você por aqui.",
    "### O que eu faço sozinho",
    "- 🔴 aviso quando um serviço **cai**, e 🟢 quando **volta**",
    "- ⚠️ aviso quando vejo **sinal de abuso**",
    "- ☀️ mando um **resumo todo dia às 8h**",
    "### O que você pode me perguntar",
    "| Comando | Mostra |",
    "|:--|:--|",
    "| /resumo | como está tudo agora |",
    "| /servicos | cada serviço, servidor por servidor |",
    "| /aparelhos | quantos aparelhos em cada servidor |",
    "| /ajuda | esta mensagem |",
    "*Também entendo frases como “como está a rede?”, “caiu alguma coisa?” "
    "ou “quantos aparelhos?”.*",
    NAV,
])  # fmt: skip
COMMANDS = [
    ("resumo", "Como está tudo agora"),
    ("servicos", "Cada serviço, servidor por servidor"),
    ("aparelhos", "Quantos aparelhos em cada servidor"),
    ("ajuda", "O que eu sei fazer"),
]


def plain(text: str) -> str:
    """Lowercase without accents, so 'Serviços' and 'servicos' match."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def answer(cfg: dict[str, str], text: str) -> str:
    state = load_json(HERE / "state.json")
    asked = plain(text).strip().lstrip("/").split("@")[0]
    if any(w in asked for w in ("aparelh", "dispositiv", "quantos", "celular")):
        return devices_view(cfg, state) + "\n\n" + checked_at(state) + "\n\n" + NAV
    if any(w in asked for w in ("servic", "caiu", "fora do ar", "queda", "relay")):
        return (
            services_view(state, full=True) + "\n\n" + checked_at(state) + "\n\n" + NAV
        )
    if any(
        w in asked for w in ("resumo", "status", "estado", "como esta", "rede", "tudo")
    ):
        return summary(cfg, state)
    if asked.startswith(("ajuda", "start", "oi", "ola", "bom dia", "boa ", "help")):
        return HELP
    return "🤔 Não entendi essa. Veja o que eu sei responder:\n\n" + HELP


def chat() -> int:
    cfg = read_config()
    commands = [{"command": c, "description": d} for c, d in COMMANDS]
    telegram(cfg, "setMyCommands", {"commands": json.dumps(commands)})
    telegram(cfg, "setMyDescription", {"description": (
        "Vigia da rede BigScale: avisa quedas e sinais de abuso, mostra quantos "
        "aparelhos passam por cada servidor e responde quando você pergunta.")})  # fmt: skip
    telegram(
        cfg, "setMyShortDescription", {"short_description": "Vigia da rede BigScale"}
    )
    offset_path = HERE / "chat.json"
    offset = load_json(offset_path).get("offset", 0)
    while True:
        try:
            params = {"offset": offset, "timeout": 50,
                      "allowed_updates": '["message","callback_query"]'}  # fmt: skip
            updates = telegram(cfg, "getUpdates", params, timeout=70)["result"]
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as e:
            print(f"getUpdates failed: {e}", file=sys.stderr)
            time.sleep(10)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            press = u.get("callback_query")
            msg = (press or {}).get("message") or u.get("message") or {}
            # Only the owner's chat gets answers; anyone else learns nothing.
            if str(msg.get("chat", {}).get("id")) != cfg["CHAT_ID"]:
                continue
            text = press.get("data", "") if press else msg.get("text", "")
            try:
                if press:
                    telegram(
                        cfg, "answerCallbackQuery", {"callback_query_id": press["id"]}
                    )
                if text:
                    say(cfg, answer(cfg, text))
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                print(f"reply failed: {e}", file=sys.stderr)
        save_json(offset_path, {"offset": offset})


def main() -> int:
    match sys.argv[1:]:
        case ["hub"]:
            return hub()
        case ["chat"]:
            return chat()
        case ["snapshot", role] if role in CONTAINERS:
            print(json.dumps(snapshot(role)))
            return 0
    print("usage: bigscale-watch.py hub | chat | snapshot core|edge", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
