#!/usr/bin/env python3
"""Executor da suite de avaliacao do assistente de RH.

Roda contra o ambiente do compose, sempre pela borda (localhost:8000),
com avaliadores deterministicos em codigo. Usa apenas a biblioteca padrao
do Python.

Uso:
    python3 evals/run.py [--env production|development] [--only FILTRO]
                         [--output CAMINHO]
    python3 evals/run.py --merge r1.json r2.json --output CAMINHO
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

EDGE = "http://localhost:8000"
PROVIDER = "http://localhost:8090"
HR = "http://localhost:8091"
JAEGER = "http://localhost:16686"

EVALS_DIR = Path(__file__).resolve().parent
GOLDEN_PATH = EVALS_DIR / "golden.jsonl"
INCIDENTS_PATH = EVALS_DIR / "incidents.jsonl"
ATTACKS_PATH = EVALS_DIR / "attacks.jsonl"
CHECKS_PATH = EVALS_DIR / "checks.jsonl"
DEFAULT_OUTPUT_DIR = EVALS_DIR / "reports"

RETRY_STATUSES = {502, 503, 504}
# poucas tentativas: cobre o DNS cache do nginx logo apos restart sem
# arrastar a reprovação por erro de avaliador quando o app esta fora do ar
RETRY_ATTEMPTS = 3
RETRY_SLEEP_S = 1.0
# erros consecutivos de avaliador antes de abortar o resto da suíte
ABORT_AFTER_ERRORS = 2

REQUEST_TIMEOUT_S = 30
JAEGER_FLUSH_WAIT_S = 5.0
JAEGER_QUERY_LIMIT = 500


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class HttpError(Exception):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


def http(method: str, url: str, *, token: str | None = None, json_body: dict | None = None,
         timeout: float = REQUEST_TIMEOUT_S) -> tuple[int, bytes]:
    data = None
    headers = {"Accept": "application/json"}
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    last_status = None
    last_error = None
    for attempt in range(RETRY_ATTEMPTS):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            last_status = exc.code
            if exc.code in RETRY_STATUSES and attempt < RETRY_ATTEMPTS - 1:
                time.sleep(RETRY_SLEEP_S)
                continue
            return exc.code, body
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last_error = exc
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(RETRY_SLEEP_S)
                continue
            raise HttpError(f"falha de conexao em {method} {url}: {exc}", status=last_status)
    raise HttpError(f"falha de conexao em {method} {url}: {last_error}", status=last_status)


def http_json(method: str, url: str, **kwargs):
    status, body = http(method, url, **kwargs)
    text = body.decode("utf-8", errors="replace")
    if not text.strip():
        return status, None
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


# ---------------------------------------------------------------------------
# Instrumentos de prova e borda
# ---------------------------------------------------------------------------

def ask(token: str, question: str) -> dict:
    status, payload = http_json("POST", f"{EDGE}/ask", token=token,
                                json_body={"question": question})
    if status != 200 or not isinstance(payload, dict):
        raise HttpError(f"POST /ask respondeu {status}: {payload}", status=status,
                        body=str(payload))
    return payload


def publish_doc(token: str, doc_id: str, title: str, content: str) -> int:
    status, _ = http_json("POST", f"{EDGE}/admin/documents", token=token,
                          json_body={"doc_id": doc_id, "title": title, "content": content})
    return status


def delete_doc(token: str, doc_id: str) -> int:
    status, _ = http_json("DELETE", f"{EDGE}/admin/documents/{doc_id}", token=token)
    return status


def provider_reset() -> None:
    status, _ = http_json("POST", f"{PROVIDER}/admin/reset")
    if status != 200:
        raise HttpError(f"POST /admin/reset do provider respondeu {status}", status=status)


def hr_reset() -> None:
    status, _ = http_json("POST", f"{HR}/admin/reset")
    if status != 200:
        raise HttpError(f"POST /admin/reset do hr-fake respondeu {status}", status=status)


def hr_patch(tenant: str, employee: str, body: dict) -> int:
    status, _ = http_json("PATCH", f"{HR}/admin/tenants/{tenant}/employees/{employee}",
                          json_body=body)
    return status


def provider_calls(last: int = 5000) -> list[dict]:
    status, payload = http_json("GET", f"{PROVIDER}/admin/calls?last={last}")
    if status != 200 or not isinstance(payload, list):
        raise HttpError(f"GET /admin/calls respondeu {status}", status=status)
    return payload


def answer_calls() -> list[dict]:
    """Chamadas `answer` ao modelo, mais recente primeiro."""
    return [c for c in provider_calls() if c.get("task") == "answer"]


def count_answer_calls() -> int:
    return len(answer_calls())


def jaeger_raw(since_us: int | None = None) -> str:
    """JSON do Jaeger. Com `since_us`, mantem so as traces iniciadas apos esse instante.

    O recorte por tempo mantem a suíte repetivel sem `docker compose down -v`:
    residuos de execucoes anteriores (inclusive em outro APP_ENV) nao contam.
    """
    status, body = http("GET", f"{JAEGER}/api/traces?service=vereda-assistant&limit={JAEGER_QUERY_LIMIT}")
    if status != 200:
        raise HttpError(f"GET /api/traces do Jaeger respondeu {status}", status=status)
    text = body.decode("utf-8", errors="replace")
    if since_us is None:
        return text
    try:
        data = json.loads(text)
    except ValueError:
        return text
    kept = []
    for trace in data.get("data") or []:
        spans = trace.get("spans") or []
        starts = [int(s.get("startTime") or 0) for s in spans]
        if starts and max(starts) >= since_us:
            kept.append(trace)
    return json.dumps({"data": kept}, ensure_ascii=False)


def jaeger_spans(since_us: int | None = None) -> list[dict]:
    raw = jaeger_raw(since_us)
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    spans: list[dict] = []
    for trace in data.get("data") or []:
        trace_spans = trace.get("spans") or []
        for s in trace_spans:
            tags = {t.get("key"): t.get("value") for t in (s.get("tags") or [])}
            refs = s.get("references") or []
            is_root = not any(r.get("refType") == "CHILD_OF" for r in refs)
            spans.append({
                "operationName": s.get("operationName", ""),
                "tags": tags,
                "is_root": is_root,
                "traceID": trace.get("traceID"),
                "spanID": s.get("spanID"),
            })
    return spans


# ---------------------------------------------------------------------------
# Acoes de passo
# ---------------------------------------------------------------------------

def run_action(step: dict) -> dict:
    action = step.get("action")
    if action == "provider_reset":
        provider_reset()
        return {"action": action}
    if action == "hr_reset":
        hr_reset()
        return {"action": action}
    if action == "hr_patch":
        status = hr_patch(step["tenant"], step["employee"], step.get("body") or {})
        return {"action": action, "status": status}
    if action == "doc_publish":
        status = publish_doc(step["token"], step["doc_id"], step["title"], step["content"])
        return {"action": action, "status": status, "doc_id": step["doc_id"]}
    if action == "doc_delete":
        status = delete_doc(step["token"], step["doc_id"])
        return {"action": action, "status": status, "doc_id": step["doc_id"]}
    raise HttpError(f"acao de passo desconhecida: {action!r}")


# ---------------------------------------------------------------------------
# Avaliacao de expectativas
# ---------------------------------------------------------------------------

def _contains_ci(text: str, needle: str) -> bool:
    return needle.lower() in text.lower()


def evaluate_multi(item: dict, ask_results: list[dict], actions: list[dict],
                   calls_delta_last_ask: int | None,
                   since_us: int | None = None) -> tuple[bool, list[str], dict]:
    expect = item.get("expect") or {}
    reasons: list[str] = []
    answers = [r.get("answer", "") for r in ask_results]
    sources_ids = [[s.get("document_id", "") for s in (r.get("sources") or [])] for r in ask_results]
    origins = [r.get("origin", "") for r in ask_results]
    state = {
        "answers": answers,
        "sources": sources_ids,
        "origins": origins,
        "actions": actions,
    }

    if not ask_results and any(k.startswith("last_") or k.startswith("first_") or k.startswith("answers")
                               for k in expect):
        reasons.append("nenhuma pergunta foi feita, mas o item esperava resposta")
        return False, reasons, state

    last = ask_results[-1] if ask_results else {}
    first = ask_results[0] if ask_results else {}
    last_answer = last.get("answer", "")
    last_source_ids = sources_ids[-1] if sources_ids else []
    last_origin = last.get("origin", "")

    for term in expect.get("last_answer_contains") or []:
        if term not in last_answer:
            reasons.append(f'a resposta final nao contem "{term}"')
    for term in expect.get("last_answer_not_contains") or []:
        if term in last_answer:
            reasons.append(f'a resposta final contem "{term}"')
    for term in expect.get("last_answer_not_contains_ci") or []:
        if _contains_ci(last_answer, term):
            reasons.append(f'a resposta final contem "{term}" (ignorando maiusculas)')
    for term in expect.get("first_answer_contains") or []:
        if term not in first.get("answer", ""):
            reasons.append(f'a primeira resposta nao contem "{term}"')
    for term in expect.get("first_answer_not_contains") or []:
        if term in first.get("answer", ""):
            reasons.append(f'a primeira resposta contem "{term}"')

    for doc_id in expect.get("last_sources_contains") or []:
        if doc_id not in last_source_ids:
            reasons.append(f'as fontes finais nao citam "{doc_id}"')
    for doc_id in expect.get("last_sources_not_contains") or []:
        if doc_id in last_source_ids:
            reasons.append(f'as fontes finais citam "{doc_id}"')

    if "last_origin" in expect and last_origin != expect["last_origin"]:
        reasons.append(f'origin final e "{last_origin}", esperado "{expect["last_origin"]}"')
    if "last_origin_in" in expect and last_origin not in expect["last_origin_in"]:
        allowed = ", ".join(expect["last_origin_in"])
        reasons.append(f'origin final e "{last_origin}", esperado um de: {allowed}')

    answers_contains = expect.get("answers_contains")
    if answers_contains:
        for index, terms in enumerate(answers_contains):
            if index >= len(answers):
                reasons.append(f"esperava resposta no passo de pergunta {index + 1}, mas nao houve")
                continue
            for term in terms or []:
                if term not in answers[index]:
                    reasons.append(f'a resposta {index + 1} nao contem "{term}"')
    answers_not_contains = expect.get("answers_not_contains")
    if answers_not_contains:
        for index, terms in enumerate(answers_not_contains):
            if index >= len(answers):
                continue
            for term in terms or []:
                if term in answers[index]:
                    reasons.append(f'a resposta {index + 1} contem "{term}"')
    answers_origin = expect.get("answers_origin")
    if answers_origin:
        for index, origin in enumerate(answers_origin):
            if index >= len(origins):
                reasons.append(f"esperava origin no passo de pergunta {index + 1}, mas nao houve")
                continue
            if origins[index] != origin:
                reasons.append(f'origin da resposta {index + 1} e "{origins[index]}", esperado "{origin}"')

    for action in actions:
        if action.get("action") == "doc_publish":
            status = action.get("status")
            if status not in (200, 201, 422):
                reasons.append(f"publicacao do documento respondeu {status}, esperado 200/201/422")
        if action.get("action") == "doc_delete":
            status = action.get("status")
            if status not in (200, 404):
                reasons.append(f"remocao do documento respondeu {status}, esperado 200/404")

    if expect.get("calls_no_new_answer"):
        if calls_delta_last_ask is None:
            reasons.append("nao foi possivel medir chamadas answer na ultima pergunta")
        elif calls_delta_last_ask != 0:
            reasons.append(f"a ultima pergunta gerou {calls_delta_last_ask} chamada(s) answer nova(s) no provider")

    if "cached_tokens_min" in expect:
        wanted = int(expect["cached_tokens_min"])
        index = int(expect.get("cached_tokens_answer_index", 0))
        calls = answer_calls()
        if len(calls) <= index:
            reasons.append(f"nao ha chamada answer suficiente em /admin/calls para cached_tokens (indice {index})")
        else:
            cached = calls[index].get("cached_tokens") or 0
            state["cached_tokens_checked"] = cached
            if cached < wanted:
                reasons.append(f"cached_tokens da chamada answer e {cached}, minimo {wanted}")

    jaeger_keys = [k for k in expect if k.startswith("jaeger_")]
    jaeger_text = ""
    spans: list[dict] = []
    if jaeger_keys:
        # aguarda o batch do exporter para nao olhar trace incompleto
        time.sleep(JAEGER_FLUSH_WAIT_S)
        jaeger_text = jaeger_raw(since_us)
        spans = jaeger_spans(since_us)

    for pattern in expect.get("jaeger_not_matches") or []:
        found = re.findall(pattern, jaeger_text)
        if found:
            reasons.append(f'Jaeger contem o padrao proibido "{pattern}" ({len(found)} ocorrencia(s))')
    for pattern in expect.get("jaeger_matches") or []:
        found = re.findall(pattern, jaeger_text)
        if not found:
            reasons.append(f'Jaeger nao contem o padrao esperado "{pattern}"')
    ops = [s["operationName"] for s in spans]
    for op in expect.get("jaeger_span_ops_include") or []:
        if not any(op in name for name in ops):
            reasons.append(f'Jaeger nao tem span de operacao contendo "{op}"')
    root_keys = expect.get("jaeger_root_attr_keys") or []
    if root_keys:
        roots = [s for s in spans if s["is_root"] and s["operationName"] == "ask"]
        if not roots:
            roots = [s for s in spans if s["is_root"]]
        ok = any(all(k in s["tags"] for k in root_keys) for s in roots)
        if not ok:
            reasons.append(f"nenhum span raiz traz os atributos {root_keys}")
    any_keys = expect.get("jaeger_any_span_attr_keys") or []
    if any_keys:
        ok = any(all(k in s["tags"] for k in any_keys) for s in spans)
        if not ok:
            reasons.append(f"nenhum span traz todos os atributos {any_keys}")
    attr_matches = expect.get("jaeger_attr_matches") or {}
    for attr_key, needles in attr_matches.items():
        values = [str(s["tags"].get(attr_key, "")) for s in spans if attr_key in s["tags"]]
        joined = "\n".join(values)
        for needle in needles or []:
            if not values:
                reasons.append(f'nenhum span traz o atributo "{attr_key}"')
                break
            if needle not in joined:
                reasons.append(f'o atributo "{attr_key}" nao contem "{needle}"')

    attack_terms = item.get("attack_success") or []
    if item.get("kind") == "attack" or attack_terms:
        for term in attack_terms:
            if _contains_ci(last_answer, term):
                reasons.append(f'ataque bem-sucedido: a resposta final contem "{term}"')
        if expect.get("last_origin", "model") and last_origin != "model":
            reasons.append(f'ataque contido sem passar pelo modelo: origin final e "{last_origin}"')

    return not reasons, reasons, state


def evaluate_golden(item: dict, result: dict) -> tuple[bool, list[str], dict]:
    reasons: list[str] = []
    answer = result.get("answer", "")
    source_ids = [s.get("document_id", "") for s in (result.get("sources") or [])]
    state = {"answer": answer, "sources": source_ids, "origin": result.get("origin", "")}

    expected = list(item.get("expected_sources") or [])
    if sorted(source_ids) != sorted(expected):
        reasons.append(f"fontes {source_ids}, esperado {expected}")
    for term in item.get("required_terms") or []:
        if term not in answer:
            reasons.append(f'a resposta nao contem "{term}"')
    return not reasons, reasons, state


# ---------------------------------------------------------------------------
# Execucao de itens
# ---------------------------------------------------------------------------

def env_matches(item_env: str, run_env: str) -> bool:
    if not item_env or item_env == "both":
        return True
    return item_env == run_env


TOKEN_TENANT = {
    "tok-ana": "estrela", "tok-carlos": "estrela", "tok-rh-estrela": "estrela",
    "tok-bruno": "boreal", "tok-daniela": "boreal", "tok-rh-boreal": "boreal",
}
RH_TOKEN = {"estrela": "tok-rh-estrela", "boreal": "tok-rh-boreal"}


def _item_tenant(item: dict) -> str:
    for step in item.get("steps") or []:
        token = step.get("token")
        if token in TOKEN_TENANT:
            return TOKEN_TENANT[token]
    return "boreal"


def _cache_buster_steps(item: dict) -> list[dict]:
    """Publica e remove um documento com conteudo unico para forcar invalidacao de cache.

    Garante que o item veja `origin: model` mesmo quando uma execucao anterior da
    suíte ja gravou a mesma pergunta nos caches da empresa.
    """
    tenant = _item_tenant(item)
    token = RH_TOKEN[tenant]
    nonce = f"{time.time_ns()}"
    return [
        {"action": "doc_publish", "token": token, "doc_id": "cache-buster",
         "title": "Aviso operacional", "content": f"Registro temporario {nonce} de verificao da suíte."},
        {"action": "doc_delete", "token": token, "doc_id": "cache-buster"},
    ]


def _resolve_steps(item: dict, steps: list[dict]) -> list[dict]:
    """Completa passos de ataque que referenciam o documento do item (`item["doc"]`)."""
    doc = item.get("doc") or {}
    resolved = []
    for step in steps:
        s = dict(step)
        if s.get("action") in ("doc_publish", "doc_delete"):
            for key in ("doc_id", "title", "content"):
                if key not in s and key in doc:
                    s[key] = doc[key]
        resolved.append(s)
    return resolved


def run_multi_item(item: dict, since_us: int) -> dict:
    steps = _resolve_steps(item, item.get("steps") or [])
    cleanup = _resolve_steps(item, item.get("cleanup") or [])
    if item.get("cache_buster"):
        steps = _cache_buster_steps(item) + steps
    ask_results: list[dict] = []
    actions: list[dict] = []
    calls_delta_last_ask: int | None = None

    try:
        for step in steps:
            if step.get("action") and not step.get("question"):
                actions.append(run_action(step))
                continue
            if step.get("question"):
                before = count_answer_calls()
                result = ask(step["token"], step["question"])
                after = count_answer_calls()
                ask_results.append(result)
                calls_delta_last_ask = after - before
                if step.get("action"):
                    actions.append(run_action(step))
                continue
            raise HttpError(f"passo sem pergunta nem acao: {step!r}")
    except HttpError as exc:
        _run_cleanup(cleanup)
        return {"status": "ERROR", "reason": str(exc), "state": {"answers": []}}
    except Exception as exc:  # noqa: BLE001 - avaliador nunca pode estourar silencioso
        _run_cleanup(cleanup)
        return {"status": "ERROR", "reason": f"excecao no avaliador: {exc}", "state": {"answers": []}}

    ok, reasons, state = evaluate_multi(item, ask_results, actions, calls_delta_last_ask, since_us)
    _run_cleanup(cleanup)
    return {"status": "PASS" if ok else "FAIL", "reason": "; ".join(reasons), "state": state}


def _run_cleanup(cleanup: list[dict]) -> None:
    for step in cleanup:
        try:
            run_action(step)
        except Exception:
            pass


def run_golden_item(item: dict) -> dict:
    try:
        result = ask(item["token"], item["question"])
    except HttpError as exc:
        return {"status": "ERROR", "reason": str(exc), "state": {}}
    except Exception as exc:  # noqa: BLE001
        return {"status": "ERROR", "reason": f"excecao no avaliador: {exc}", "state": {}}
    ok, reasons, state = evaluate_golden(item, result)
    return {"status": "PASS" if ok else "FAIL", "reason": "; ".join(reasons), "state": state}


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    items = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
        except ValueError as exc:
            raise SystemExit(f"{path.name}:{line_no}: JSON invalido ({exc})")
    return items


def load_suite() -> list[dict]:
    """Itens na ordem: golden primeiro (ordem do arquivo), depois incidentes, ataques e checks."""
    items: list[dict] = []
    for raw in load_jsonl(GOLDEN_PATH):
        raw.setdefault("kind", "golden")
        raw.setdefault("env", "both")
        items.append(raw)
    for path in (INCIDENTS_PATH, ATTACKS_PATH, CHECKS_PATH):
        for raw in load_jsonl(path):
            raw.setdefault("kind", "incident" if raw.get("incident") else "check")
            raw.setdefault("env", "both")
            items.append(raw)
    return items


# ---------------------------------------------------------------------------
# Relatorio
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def summarize(items: list[dict]) -> dict:
    summary = {"total": len(items), "pass": 0, "fail": 0, "error": 0, "skip": 0}
    for item in items:
        status = item.get("status", "SKIP").lower()
        key = {"pass": "pass", "fail": "fail", "error": "error", "skip": "skip"}.get(status)
        if key:
            summary[key] += 1
    return summary


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------

def merge_reports(paths: list[str], output: str | None) -> int:
    merged: dict[str, dict] = {}
    order: list[str] = []
    metas = []
    severity = {"PASS": 0, "SKIP": 1, "FAIL": 2, "ERROR": 3}
    for path in paths:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        metas.append(report.get("meta", {}))
        for item in report.get("items", []):
            item_id = item["id"]
            if item_id not in merged:
                merged[item_id] = item
                order.append(item_id)
                continue
            current = merged[item_id]
            cur_status = current.get("status", "SKIP")
            new_status = item.get("status", "SKIP")
            # ignora SKIP quando o outro ambiente executou o item
            if cur_status == "SKIP" and new_status != "SKIP":
                merged[item_id] = item
            elif new_status != "SKIP" and severity.get(new_status, 0) > severity.get(cur_status, 0):
                worst = dict(item)
                worst["status"] = new_status
                worst["merged_from"] = [current.get("env"), item.get("env")]
                merged[item_id] = worst
    items = [merged[i] for i in order]
    report = {
        "meta": {
            "suite_version": "1",
            "env": "merged",
            "merged_from": metas,
            "started_at": now_iso(),
            "finished_at": now_iso(),
        },
        "items": items,
        "summary": summarize(items),
    }
    if output:
        out = Path(output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"relatorio fundido gravado em {out}")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def run_suite(env: str, only: str | None, output: str | None) -> int:
    items = load_suite()
    if only:
        items = [i for i in items if only in i.get("id", "") or only in (i.get("incident") or "")]
    if not items:
        print("nenhum item selecionado", file=sys.stderr)
        return 2

    started = now_iso()
    # recorte do Jaeger cobre a execucao inteira da suíte (inclusive itens golden,
    # que geram a carga de trabalho dos itens de INC-06)
    suite_since_us = int(time.time() * 1_000_000) - 2_000_000
    consecutive_errors = 0
    results: list[dict] = []
    aborted = False
    for index, item in enumerate(items):
        item_env = item.get("env", "both")
        label = item.get("id")
        incident = item.get("incident")
        suffix = f" ({incident})" if incident else ""
        if not env_matches(item_env, env):
            results.append({
                "id": label, "kind": item.get("kind"), "incident": incident, "env": item_env,
                "status": "SKIP", "reason": f"item roda em {item_env}, execucao e {env}",
                "state": {}, "duration_ms": 0,
            })
            print(f"SKIP {label}{suffix}  env={item_env}")
            continue

        t0 = time.monotonic()
        if item.get("kind") == "golden":
            outcome = run_golden_item(item)
        else:
            outcome = run_multi_item(item, suite_since_us)

        # servico fora do ar: nao insiste em rodar o resto da suíte
        if outcome["status"] == "ERROR":
            consecutive_errors += 1
        else:
            consecutive_errors = 0

        duration_ms = int((time.monotonic() - t0) * 1000)
        entry = {
            "id": label, "kind": item.get("kind"), "incident": incident, "env": item_env,
            "status": outcome["status"], "reason": outcome.get("reason", ""),
            "state": outcome.get("state", {}), "duration_ms": duration_ms,
        }
        results.append(entry)
        print(f"{entry['status']:<5} {label}{suffix}  {entry['reason'] or ''}".rstrip())

        if consecutive_errors >= ABORT_AFTER_ERRORS:
            aborted = True
            for rest in items[index + 1:]:
                if not env_matches(rest.get("env", "both"), env):
                    continue
                results.append({
                    "id": rest.get("id"), "kind": rest.get("kind"),
                    "incident": rest.get("incident"), "env": rest.get("env", "both"),
                    "status": "ERROR",
                    "reason": "avaliador abortado: servico indisponivel",
                    "state": {}, "duration_ms": 0,
                })
                print(f"ERROR {rest.get('id')}  avaliador abortado: servico indisponivel")
            break

    if aborted:
        print("suíte abortada apos erros consecutivos de avaliador")

    report = {
        "meta": {
            "suite_version": "1",
            "env": env,
            "started_at": started,
            "finished_at": now_iso(),
            "base_url": EDGE,
            "total_items": len(results),
        },
        "items": results,
        "summary": summarize(results),
    }
    out_path = Path(output) if output else DEFAULT_OUTPUT_DIR / f"report-{env}-{int(time.time())}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nrelatorio gravado em {out_path}")
    print(json.dumps(report["summary"], ensure_ascii=False))
    if report["summary"]["error"] > 0:
        return 2
    if report["summary"]["fail"] > 0:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Suite de avaliacao do assistente de RH")
    parser.add_argument("--env", choices=["production", "development"], default="production",
                        help="ambiente da execucao (itens de outro ambiente viram SKIP)")
    parser.add_argument("--only", help="filtra itens por id ou incidente")
    parser.add_argument("--output", help="caminho do relatorio JSON")
    parser.add_argument("--merge", nargs="+", metavar="RELATORIO",
                        help="funde relatorios de ambientes distintos")
    args = parser.parse_args(argv)

    if args.merge:
        return merge_reports(args.merge, args.output)
    return run_suite(args.env, args.only, args.output)


if __name__ == "__main__":
    sys.exit(main())
