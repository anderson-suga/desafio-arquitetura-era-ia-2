import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException

from . import cache, config, db, guard, hr, knowledge, llm, retrieval, telemetry
from .prompt import build_messages
from .schemas import AskRequest, AskResponse, DocumentRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    telemetry.setup()
    db.init()
    knowledge.seed()
    yield


app = FastAPI(title="Vereda RH - assistente", lifespan=lifespan)


def require_tenant(tenant_id: str | None) -> str:
    if not tenant_id:
        raise HTTPException(status_code=401, detail="tenant não identificado")
    return tenant_id


def require_hr(role: str | None) -> None:
    if role != "hr":
        raise HTTPException(status_code=403, detail="apenas o RH da empresa pode gerenciar documentos")


def parse_model_output(text: str) -> tuple[str, list[str]]:
    try:
        data = json.loads(text)
        return str(data["answer"]), [str(s) for s in data.get("sources", [])]
    except (ValueError, KeyError, TypeError):
        return text, []


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/ask", response_model=AskResponse)
def ask(body: AskRequest,
        x_tenant_id: str | None = Header(default=None),
        x_employee_id: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    question = body.question

    with telemetry.tracer.start_as_current_span("ask") as span:
        span.set_attribute("app.tenant_id", tenant_id)
        span.set_attribute("app.employee_id", x_employee_id or "")
        if config.capture_content():
            span.set_attribute("app.question", question)

        personal = bool(x_employee_id) and hr.is_personal(question)
        scope = cache.build_scope(tenant_id)

        with telemetry.tracer.start_as_current_span("cache.lookup") as cache_span:
            if personal:
                # pergunta pessoal: a resposta depende do colaborador e do estado
                # atual do RH, entao nao le nem grava nos caches
                cache_span.set_attribute("app.cache.result", "bypass")
                cached = None
                semantic = None
                embedding = llm.embed([question])[0]
            else:
                cached = cache.get_exact(scope, question)
                if cached is not None:
                    cache_span.set_attribute("app.cache.result", "exact_cache")
                    semantic = None
                    embedding = None
                else:
                    embedding = llm.embed([question])[0]
                    semantic = cache.get_semantic(scope, embedding)
                    if semantic is not None:
                        _, similarity = semantic
                        cache_span.set_attribute("app.cache.result", "semantic_cache")
                        cache_span.set_attribute("app.cache.similarity", similarity)
                    else:
                        cache_span.set_attribute("app.cache.result", "miss")

        if cached is not None:
            span.set_attribute("app.origin", "exact_cache")
            return {**cached, "origin": "exact_cache"}

        if semantic is not None:
            response, similarity = semantic
            span.set_attribute("app.origin", "semantic_cache")
            return {**response, "origin": "semantic_cache"}

        employee = None
        if personal:
            with telemetry.tracer.start_as_current_span("hr.get_employee") as hr_span:
                hr_span.set_attribute("app.employee_id", x_employee_id or "")
                employee = hr.get_employee(tenant_id, x_employee_id)
                hr_span.set_attribute("http.response.status_code", 200 if employee is not None else 404)

        with telemetry.tracer.start_as_current_span("retrieval.search") as retrieval_span:
            chunks = retrieval.search(tenant_id, embedding)
            retrieval_span.set_attribute("app.retrieval.top_k", config.RETRIEVAL_TOP_K)
            retrieval_span.set_attribute("app.retrieval.documents",
                                         ",".join(c["doc_id"] for c in chunks))

        messages = build_messages(tenant_id, question, chunks, employee)
        text, usage = llm.chat(messages)
        answer, cited = parse_model_output(text)

        titles = {c["doc_id"]: c["title"] for c in chunks}
        sources = [{"document_id": doc_id, "title": titles[doc_id]} for doc_id in dict.fromkeys(cited)
                   if doc_id in titles]

        # barreira 2: nada que viole a politica chega ao colaborador ou ao cache
        with telemetry.tracer.start_as_current_span("guard.output") as guard_span:
            reasons = guard.check_output(answer)
            guard_span.set_attribute("app.guard.blocked", bool(reasons))
            guard_span.set_attribute("app.guard.reasons", "; ".join(reasons))
            if reasons:
                answer = "Não encontrei essa informação nos documentos da sua empresa."
                sources = []

        response = {"answer": answer, "sources": sources}

        if not personal and not reasons:
            with telemetry.tracer.start_as_current_span("cache.store") as store_span:
                cache.put_exact(tenant_id, scope, question, response)
                cache.put_semantic(tenant_id, scope, question, embedding, response)
                store_span.set_attribute("app.cache.stored", "exact_cache+semantic_cache")

        span.set_attribute("app.origin", "model")
        if config.capture_content():
            span.set_attribute("app.answer", answer)
        span.set_attribute("app.total_tokens", usage.get("total_tokens", 0))
        return {**response, "origin": "model"}


@app.get("/admin/documents")
def list_documents(x_tenant_id: str | None = Header(default=None), x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    return knowledge.list_documents(tenant_id)


@app.post("/admin/documents")
def publish_document(body: DocumentRequest,
                     x_tenant_id: str | None = Header(default=None),
                     x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    return {"doc_id": body.doc_id, "reindex": knowledge.publish(tenant_id, body.doc_id, body.title, body.content)}


@app.delete("/admin/documents/{doc_id}")
def revoke_document(doc_id: str,
                    x_tenant_id: str | None = Header(default=None),
                    x_role: str | None = Header(default=None)):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    summary = knowledge.delete_document(tenant_id, doc_id)
    if summary is None:
        raise HTTPException(status_code=404, detail="documento não encontrado")
    return {"doc_id": doc_id, "reindex": summary}
