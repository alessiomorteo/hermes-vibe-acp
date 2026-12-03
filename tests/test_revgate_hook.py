#!/usr/bin/env python3
"""Tests offline du hook revgate (aucun appel facturé, aucune dépendance hors stdlib).

Exerce assets/vibe/hooks/revgate-hook.py en subprocess avec REVGATE_DIR isolé
(dossier temporaire 0700) et vérifie les durcissements post-0.2 :
- comportement M3 conservé : inactive sans criteria, deny sans verdict frais,
  allow avec verdict frais complet (hash + checks), deny sur stale/hash/rejected ;
- VIBE_FAST=1 seul ne bypass PLUS : deny si le gate est armé sans marqueur fast-ok,
  allow avec le marqueur ;
- GATE_DIR inscriptible au groupe/aux autres → deny ;
- verdict en symlink → deny (lectures O_NOFOLLOW) ;
- post_llm : allow tant que le budget post_agent n'est pas épuisé, deny ensuite
  tant que le verdict n'est pas satisfait (durcissement anti-contournement).

Run : python3 tests/test_revgate_hook.py
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK = HERE.parent / "assets" / "vibe" / "hooks" / "revgate-hook.py"
CRITERIA = "le fichier gate/hello.txt existe et contient le mot salut"


class Gate:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="revgate-test-"))
        os.chmod(self.dir, 0o700)
        self.log = self.dir / "hook.log"

    def arm(self, lines=(CRITERIA,)):
        (self.dir / "criteria.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return self

    def criteria_hash(self):
        return hashlib.sha256((self.dir / "criteria.md").read_bytes()).hexdigest()

    def verdict(self, checks=None, verdict="approved", sha=None, stale=False, name="review-verdict.json"):
        data = {"criteria_sha256": sha or self.criteria_hash(),
                "checks": checks if checks is not None else [
                    {"criterion": CRITERIA, "pass": True, "evidence": "lu et vérifié"}],
                "verdict": verdict}
        path = self.dir / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        if stale:
            stale_path = self.dir / (name + ".stale")
            stale_path.write_text("stale\n", encoding="utf-8")
            future = os.stat(stale_path).st_mtime + 60
            os.utime(stale_path, (future, future))
        return self

    def deny_logs(self, session, count):
        """Simule `count` deny post_agent consécutifs (budget épuisé) dans hook.log."""
        import time
        with self.log.open("a", encoding="utf-8") as fh:
            for _ in range(count):
                fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} session={session} deny: simulation budget\n")


def run_hook(gate, payload=None, env_extra=None):
    env = dict(os.environ)
    env["REVGATE_DIR"] = str(gate.dir)
    for key in ("VIBE_FAST", "XDG_STATE_HOME"):
        env.pop(key, None)
    env.update(env_extra or {})
    if payload is None:
        payload = {"hook_event_name": "post_agent", "session_id": "t1"}
    proc = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0, f"le hook doit toujours sortir en 0 (fail-closed), exit={proc.returncode}: {proc.stderr}"
    return json.loads(proc.stdout)


def expect(name, cond, out):
    print(f"  {'OK ' if cond else 'FAIL'} {name} → {out['decision']}")
    return bool(cond)


def main() -> int:
    results = []

    g = Gate()
    out = run_hook(g)
    results.append(expect("gate inactive sans criteria", out["decision"] == "allow", out))

    g = Gate().arm()
    out = run_hook(g)
    results.append(expect("deny sans verdict", out["decision"] == "deny", out))

    g = Gate().arm().verdict()
    out = run_hook(g)
    results.append(expect("allow avec verdict frais complet", out["decision"] == "allow", out))

    g = Gate().arm().verdict(stale=True)
    out = run_hook(g)
    results.append(expect("deny sur verdict stale", out["decision"] == "deny", out))

    g = Gate().arm().verdict(sha="0" * 64)
    out = run_hook(g)
    results.append(expect("deny sur hash non couvert", out["decision"] == "deny", out))

    g = Gate().arm().verdict(verdict="rejected")
    out = run_hook(g)
    results.append(expect("deny sur verdict rejected", out["decision"] == "deny", out))

    g = Gate().arm().verdict(checks=[{"criterion": CRITERIA, "pass": False, "evidence": "absent"}])
    out = run_hook(g)
    results.append(expect("deny sur check en échec", out["decision"] == "deny", out))

    g = Gate().arm()
    out = run_hook(g, env_extra={"VIBE_FAST": "1"})
    results.append(expect("VIBE_FAST=1 seul (sans marqueur) → deny", out["decision"] == "deny", out))

    g = Gate().arm()
    (g.dir / "fast-ok").write_text("explicit\n", encoding="utf-8")
    out = run_hook(g, env_extra={"VIBE_FAST": "1"})
    results.append(expect("VIBE_FAST=1 + marqueur fast-ok → allow", out["decision"] == "allow", out))

    g = Gate().arm()
    os.chmod(g.dir, 0o777)
    out = run_hook(g)
    results.append(expect("GATE_DIR inscriptible aux autres → deny", out["decision"] == "deny", out))
    os.chmod(g.dir, 0o700)

    g = Gate().arm()
    target = Path(tempfile.mkdtemp(prefix="revgate-symlink-")) / "outside.json"
    target.write_text("{}", encoding="utf-8")
    os.symlink(target, g.dir / "review-verdict.json")
    out = run_hook(g)
    results.append(expect("verdict en symlink → deny", out["decision"] == "deny", out))

    g = Gate().arm()
    run_hook(g)  # 1er deny (sans verdict)
    out = run_hook(g, payload={"hook_event_name": "post_llm", "session_id": "t1"})
    results.append(expect("post_llm, budget non épuisé → allow", out["decision"] == "allow", out))

    g = Gate().arm()
    g.deny_logs("t1", 3)
    out = run_hook(g, payload={"hook_event_name": "post_llm", "session_id": "t1"})
    results.append(expect("post_llm, budget épuisé, sans verdict → deny", out["decision"] == "deny", out))

    g = Gate().arm().verdict()
    g.deny_logs("t1", 3)
    out = run_hook(g, payload={"hook_event_name": "post_llm", "session_id": "t1"})
    results.append(expect("post_llm, budget épuisé, verdict satisfait → allow", out["decision"] == "allow", out))

    ok = all(results)
    print(json.dumps({"ok": ok, "passed": sum(results), "total": len(results)}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
