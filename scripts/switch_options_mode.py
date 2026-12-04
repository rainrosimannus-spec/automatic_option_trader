"""Switch the options account between its two sleeve shapes (Rain 2026-12-04).

    .venv/bin/python scripts/switch_options_mode.py --status
    .venv/bin/python scripts/switch_options_mode.py --to monthly      # PUT-style: one ATM XSP put a month, cash-secured;
                                                                     # new single-name put sales OFF
    .venv/bin/python scripts/switch_options_mode.py --to spread       # back to the 1-3 DTE spread sleeve + single names
    add --no-restart to edit the yaml only (the trader reads settings at start-up)

What `--to monthly` does, and nothing else:
  config/settings.yaml  index_puts.mode: monthly_atm      (was spread)
                        index_puts.enabled: true, dry_run: false
                        strategy.put_selling_enabled: false  (held lots keep their covered calls, stops, unwinds)
  a timestamped copy of settings.yaml is written beside it first
  deploy/restart-trader.sh                                 (trader only; gateways untouched)
Open positions are not touched: open spreads settle at their expiries through the normal manage job, the THC
lot stays with the wheel. The first monthly put is sold at the next 10:10 / 14:10 ET scan in a US session
(expected size today: 3 contracts ≈ $220k notional at NLV ~$200k; the ATM 3rd-Friday bid is ~2% of spot).
`--to spread` reverses the three keys. The portfolio side is never read or written.
"""
from __future__ import annotations
import argparse, re, shutil, subprocess, sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
YAML = ROOT / "config" / "settings.yaml"

MODES = {
    "monthly": {("index_puts", "mode"): "monthly_atm", ("index_puts", "enabled"): "true",
                ("index_puts", "dry_run"): "false", ("strategy", "put_selling_enabled"): "false"},
    "spread": {("index_puts", "mode"): "spread", ("strategy", "put_selling_enabled"): "true"},
}
COMMENT = {
    ("index_puts", "mode"): "spread = 1-3 DTE put spread sleeve | monthly_atm = PUT-style one ATM put a month (scripts/switch_options_mode.py)",
    ("strategy", "put_selling_enabled"): "false = no NEW single-name puts; held lots keep calls/stops/unwinds (switch_options_mode.py)",
}


def set_key(text: str, section: str, key: str, value: str, comment: str | None = None) -> str:
    """Set `key: value` inside the top-level `section:` block, keeping every other line and comment.
    Replaces the key's line when present (its own trailing comment is kept), else inserts it right
    under the section header."""
    lines = text.split("\n")
    try:
        start = next(i for i, l in enumerate(lines) if re.match(rf"^{re.escape(section)}:\s*(#.*)?$", l))
    except StopIteration:
        raise SystemExit(f"section '{section}:' not found in {YAML}")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if re.match(r"^[A-Za-z_]", lines[j]):
            end = j
            break
    pat = re.compile(rf"^(\s+){re.escape(key)}:\s*([^#]*?)(\s*#.*)?$")
    for j in range(start + 1, end):
        m = pat.match(lines[j])
        if m:
            indent, old_comment = m.group(1), (m.group(3) or "")
            lines[j] = f"{indent}{key}: {value}{old_comment}"
            return "\n".join(lines)
    tail = f"   # {comment}" if comment else ""
    lines.insert(start + 1, f"  {key}: {value}{tail}")
    return "\n".join(lines)


def apply(text: str, mode: str) -> str:
    for (section, key), value in MODES[mode].items():
        text = set_key(text, section, key, value, COMMENT.get((section, key)))
    return text


def status() -> dict:
    import yaml
    cfg = yaml.safe_load(YAML.read_text()) or {}
    ip, st = cfg.get("index_puts", {}) or {}, cfg.get("strategy", {}) or {}
    return {"index_puts.mode": ip.get("mode", "spread"), "index_puts.enabled": ip.get("enabled"),
            "index_puts.dry_run": ip.get("dry_run"), "index_puts.monthly_notional_mult": ip.get("monthly_notional_mult", 1.0),
            "strategy.put_selling_enabled": st.get("put_selling_enabled", True)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to", choices=sorted(MODES))
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--no-restart", action="store_true")
    a = ap.parse_args()
    if not a.to:
        for k, v in status().items():
            print(f"  {k:36} {v}")
        return 0
    before = YAML.read_text()
    after = apply(before, a.to)
    if after == before:
        print("settings.yaml already in that mode")
    else:
        backup = YAML.with_name(f"settings.yaml.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(YAML, backup)
        YAML.write_text(after)
        print(f"backup: {backup.name}")
        import difflib
        for l in difflib.unified_diff(before.split("\n"), after.split("\n"), lineterm="", n=0):
            if l[:1] in "+-" and not l.startswith(("+++", "---")):
                print("  " + l[:110])
    print("now:")
    for k, v in status().items():
        print(f"  {k:36} {v}")
    if a.no_restart:
        print("no restart requested — the running trader keeps the OLD settings until deploy/restart-trader.sh")
        return 0
    print("restarting the trader …")
    r = subprocess.run(["bash", str(ROOT / "deploy" / "restart-trader.sh")])
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
