#!/usr/bin/env python3
"""Gate de qualidade: comparacao pareada item a item contra a baseline.

Uso:
    python3 evals/gate.py [--env production|development] [--only FILTRO]
                          [--baseline CAMINHO] [--output CAMINHO]

Codigos de saida:
    0  aprovado
    1  reprovado (regressao, incidente/ataque falhando, item novo falhando
                  ou item da baseline sumido)
    2  avaliador nao conseguiu executar (erro, servico fora do ar)
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_BASELINE = EVALS_DIR / "baselines" / "v1-baseline.json"
DEFAULT_OUTPUT_DIR = EVALS_DIR / "reports"

STATUS_RANK = {"PASS": 0, "SKIP": 1, "FAIL": 2, "ERROR": 3}


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run_suite(env: str, only: str | None, output: Path) -> tuple[int, dict]:
    cmd = [sys.executable, str(EVALS_DIR / "run.py"), "--env", env, "--output", str(output)]
    if only:
        cmd += ["--only", only]
    completed = subprocess.run(cmd, check=False)
    if not output.exists():
        raise SystemExit(f"o avaliador nao gravou relatorio em {output}")
    return completed.returncode, load_json(output)


def compares_in_env(item_env: str, run_env: str) -> bool:
    """Itens de outro ambiente ficam fora da comparacao."""
    return not item_env or item_env == "both" or item_env == run_env


def evaluate(baseline: dict, current: dict, run_env: str, only: str | None = None) -> tuple[int, list[str], dict]:
    base_items = {i["id"]: i for i in baseline.get("items", [])}
    cur_items = {i["id"]: i for i in current.get("items", [])}

    lines: list[str] = []
    problems = 0
    evaluator_errors = 0
    incident_failures = 0

    for item_id, cur in cur_items.items():
        if not compares_in_env(cur.get("env", "both"), run_env):
            continue
        status = cur.get("status", "SKIP")
        if status == "SKIP":
            continue
        incident = cur.get("incident")
        suffix = f" ({incident})" if incident else ""
        base = base_items.get(item_id)
        base_status = base.get("status", "AUSENTE") if base else "NOVO"

        if status == "ERROR":
            evaluator_errors += 1
            problems += 1
            lines.append(f"ERROR {item_id}{suffix}  baseline: {base_status}  agora: ERROR")
            lines.append(f"       motivo: {cur.get('reason', 'avaliador nao executou')}")
            continue

        if status == "FAIL":
            problems += 1
            if incident:
                incident_failures += 1
            lines.append(f"FAIL  {item_id}{suffix}  baseline: {base_status}  agora: FAIL")
            lines.append(f"       motivo: {cur.get('reason', '')}")
            continue

        # PASS
        if base is None:
            lines.append(f"PASS  {item_id}{suffix}  baseline: NOVO  agora: PASS  (item novo, exigido)")
            continue
        if base.get("status") == "PASS":
            lines.append(f"PASS  {item_id}{suffix}  baseline: PASS  agora: PASS")
        else:
            lines.append(f"PASS  {item_id}{suffix}  baseline: {base_status}  agora: PASS  (corrigido)")

    # itens da baseline que rodam neste ambiente e sumiram da suite atual
    # (nao se aplica quando --only filtra a execucao)
    for item_id, base in base_items.items():
        if only or item_id in cur_items:
            continue
        if not compares_in_env(base.get("env", "both"), run_env):
            continue
        if base.get("status") == "SKIP":
            continue
        problems += 1
        incident = base.get("incident")
        suffix = f" ({incident})" if incident else ""
        lines.append(f"FAIL  {item_id}{suffix}  baseline: {base.get('status')}  agora: AUSENTE")
        lines.append("       motivo: item presente na baseline e removido da suite")

    summary = {
        "env": run_env,
        "problems": problems,
        "evaluator_errors": evaluator_errors,
        "incident_failures": incident_failures,
        "compared": len([1 for i in cur_items.values() if compares_in_env(i.get("env", "both"), run_env)]),
    }

    if evaluator_errors:
        verdict = f"gate: REPROVADO ({evaluator_errors} erro(s) de avaliador)"
    elif incident_failures:
        verdict = f"gate: REPROVADO ({incident_failures} item(ns) de incidente/ataque falhando)"
    elif problems:
        verdict = f"gate: REPROVADO ({problems} problema(s) de nao regressao)"
    else:
        verdict = "gate: APROVADO"

    lines.append("")
    lines.append(verdict)
    return problems, lines, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gate pareado contra a baseline v1")
    parser.add_argument("--env", choices=["production", "development"], default="production")
    parser.add_argument("--only", help="filtra itens por id ou incidente")
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    parser.add_argument("--output", help="caminho do relatorio JSON do gate")
    args = parser.parse_args(argv)

    baseline_path = Path(args.baseline)
    if not baseline_path.exists():
        print(f"baseline nao encontrada: {baseline_path}", file=sys.stderr)
        return 2

    timestamp = int(time.time())
    suite_output = DEFAULT_OUTPUT_DIR / f"gate-suite-{args.env}-{timestamp}.json"
    gate_output = Path(args.output) if args.output else DEFAULT_OUTPUT_DIR / f"gate-{args.env}-{timestamp}.json"
    DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    suite_code, current = run_suite(args.env, args.only, suite_output)
    baseline = load_json(baseline_path)

    problems, lines, summary = evaluate(baseline, current, args.env, args.only)
    summary["suite_exit_code"] = suite_code

    report = {
        "meta": {
            "env": args.env,
            "baseline": str(baseline_path),
            "suite_report": str(suite_output),
            "only": args.only,
        },
        "summary": summary,
        "lines": lines,
        "items": current.get("items", []),
    }
    gate_output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for line in lines:
        print(line)
    print(f"\nrelatorio do gate gravado em {gate_output}")

    if summary["evaluator_errors"] or suite_code == 2:
        return 2
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
