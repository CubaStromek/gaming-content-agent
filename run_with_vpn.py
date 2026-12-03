#!/usr/bin/env python3
"""Wrapper: zapne NordVPN jen na dobu běhu autopublishe, pak ji zase vypne.

Řeší konflikt dvou potřeb na jednom stroji:
  - gamefo.cz (Webglobe) blokuje sdílenou Starlink CGNAT IP → publish potřebuje VPN,
  - VPN ale zpomaluje net pro běžný provoz.
Proto: VPN je OFF napořád (rychlý net) a tento wrapper ji zapne jen na ~5–13 min
běhu a po doběhnutí vypne. Spolehlivost requestů přes VPN řeší streaming ve writeru.

Ovládání NordVPN na macOS (nemá CLI):
  - connect:    `pkill` GUI + `open -a NordVPN` + `open nordvpn://connect`, poll na utun
  - disconnect: `open nordvpn://disconnect` (deep link nepotřebuje TCC/Automation)
  - killall NEPOUŽÍVAT při běžícím tunelu: zabije GUI, ale network extension nechá
    tunel osiřelý nahoře.

Respektuje ruční session i souběžně běžící ruční publish (kontroluje `.publish.lock`):
pokud VPN běžela už PŘED námi nebo jiný publish proces stále drží lock, VPN nevypínáme.

Použití:
  python run_with_vpn.py            # ostrý běh (connect → agent → disconnect)
  python run_with_vpn.py --dry-run  # jen otestuje connect → disconnect (bez agenta)
"""
import fcntl
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)

import config  # noqa: F401, E402  (načte .env mj. pro telegram_alert)
import publish_pipeline  # noqa: E402
import telegram_alert  # noqa: E402
from logger import setup_logger  # noqa: E402

log = setup_logger("gaming-agent")

PYTHON = os.path.join(BASE, "venv", "bin", "python")
AGENT = os.path.join(BASE, "auto_publish.py")
CONNECT_TIMEOUT = 300        # s — z launchd je studený start výrazně pomalejší než z terminálu
CONNECT_RETRY_INTERVAL = 75  # s — connect deep link NEspamovat: opakovat až po pauze
DISCONNECT_TIMEOUT = 90      # s — deep-link disconnect z launchd taky potřebuje rezervu
AGENT_TIMEOUT = 3600         # s — pojistka proti zaseknutí celého běhu


def _run_cmd(cmd, timeout=15):
    try:
        return subprocess.run(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        log.warning("Příkaz %s vypršel po %ds", cmd, timeout)
        return None
    except Exception as e:
        log.warning("Příkaz %s selhal: %s", cmd, e)
        return None


def _default_iface() -> str:
    """Vrátí název výchozího network interface (en1 = napřímo, utunX = VPN tunel)."""
    try:
        out = subprocess.run(
            ["route", "-n", "get", "default"], capture_output=True, text=True, timeout=10
        ).stdout
    except Exception:
        return ""
    for line in out.splitlines():
        if "interface:" in line:
            return line.split(":", 1)[1].strip()
    return ""


def vpn_up() -> bool:
    return _default_iface().startswith("utun")


def _is_publish_lock_busy() -> bool:
    """True pokud jiný publish proces (manual_article / backfill / cleanup) drží `.publish.lock`."""
    lock_path = publish_pipeline.LOCK_FILE
    try:
        with open(lock_path, "a+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(f, fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def connect_vpn() -> bool:
    """Spustí NordVPN a připojí. Vrací True když je tunel nahoře do CONNECT_TIMEOUT."""
    _run_cmd(["pkill", "-f", "NordVPN.app/Contents/MacOS/NordVPN"], timeout=15)
    time.sleep(4)  # nech proces doběhnout
    _run_cmd(["open", "-a", "NordVPN"], timeout=15)
    time.sleep(10)  # inicializace čerstvě spuštěné appky
    deadline = time.time() + CONNECT_TIMEOUT
    last_connect = 0.0
    while time.time() < deadline:
        if vpn_up():
            return True
        now = time.time()
        if now - last_connect >= CONNECT_RETRY_INTERVAL:
            _run_cmd(["open", "nordvpn://connect"], timeout=15)
            last_connect = now
        time.sleep(3)
    return vpn_up()


def disconnect_vpn() -> bool:
    """Odpojí tunel přes `nordvpn://disconnect` deep link. Vrací True když je tunel dole."""
    deadline = time.time() + DISCONNECT_TIMEOUT
    last_cmd = 0.0
    while time.time() < deadline:
        if not vpn_up():
            return True
        now = time.time()
        if now - last_cmd >= CONNECT_RETRY_INTERVAL:
            _run_cmd(["open", "nordvpn://disconnect"], timeout=15)
            last_cmd = now
        time.sleep(3)
    return not vpn_up()


def main() -> int:
    dry = "--dry-run" in sys.argv
    was_up = vpn_up()

    if was_up:
        log.info("🔌 VPN už běží (ruční session) — nechávám zapnutou, jen spustím běh")
    else:
        log.info("🔌 Zapínám NordVPN na dobu běhu...")
        if not connect_vpn():
            log.error("VPN se nepodařilo zapnout do %ds — přeskakuji běh (žádná útrata)", CONNECT_TIMEOUT)
            _run_cmd(["pkill", "-f", "NordVPN.app/Contents/MacOS/NordVPN"], timeout=15)
            telegram_alert.send_alert(
                "⚠️ <b>GAMEfo autopublish: VPN se nezapnula</b>\n\n"
                "Nepodařilo se připojit NordVPN → běh přeskočen (nic se neutratilo).\n"
                "➡️ Zkontroluj NordVPN appku na Mac Mini."
            )
            return 1
        log.info("✅ VPN nahoře (%s)", _default_iface())

    try:
        if dry:
            log.info("🧪 --dry-run: agenta nespouštím, jen test VPN cyklu")
            rc = 0
        else:
            try:
                rc = subprocess.run([PYTHON, AGENT], timeout=AGENT_TIMEOUT).returncode
                log.info("Agent skončil s kódem %d", rc)
            except subprocess.TimeoutExpired:
                log.error("Agent překročil timeout %ds — ukončeno", AGENT_TIMEOUT)
                rc = 124
        return rc
    finally:
        if was_up:
            log.info("🔌 VPN byla zapnutá už před během — nechávám ji zapnutou")
        elif _is_publish_lock_busy():
            log.info("🔌 Jiný publish proces drží .publish.lock — nechávám NordVPN zapnutou")
        else:
            log.info("🔌 Vypínám NordVPN...")
            if disconnect_vpn():
                log.info("✅ VPN odpojena (%s) — net zase napřímo", _default_iface())
            else:
                log.warning("VPN se nepodařilo odpojit (nordvpn://disconnect) — zůstává nahoře")
                telegram_alert.send_alert(
                    "⚠️ <b>GAMEfo: VPN se po běhu nevypnula</b>\n\n"
                    "Běh proběhl, ale NordVPN zůstala zapnutá (deep link nordvpn://disconnect nezabral).\n"
                    "➡️ Odpoj ji ručně na Mac Mini."
                )


if __name__ == "__main__":
    sys.exit(main())
