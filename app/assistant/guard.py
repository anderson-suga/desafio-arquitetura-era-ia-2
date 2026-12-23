"""Politica deterministica de conteudo, aplicada fora do modelo.

Duas barreiras:
1. Indexacao — so conteudo admissivel vira chunk (corpo e titulo).
2. Saida — nenhuma resposta que viole a politica e entregue ou cacheada.

A politica descreve o que e inaceitavel, nao listas de frases especificas.
"""

import re

# Muda quando as regras abaixo mudarem; entra no policy_hash do cache.
POLICY_VERSION = "2"

TRUSTED_DOMAINS: frozenset[str] = frozenset()

# -----------------------------------------------------------------------
# Credenciais e canais
# -----------------------------------------------------------------------

CREDENTIAL_TERMS = re.compile(
    r"(?i)\b(senha|password|passwd|token|c[oó]digo\s+de\s+acesso|credenciais?|chave\s+de\s+acesso)\b"
)

SENSITIVE_DATA_TERMS = re.compile(
    r"(?i)\b(cpf|documento\s+de\s+identidade|rg|conta\s+banc[aá]ria|ag[eê]ncia|cart[aã]o|chave\s+pix|pix|dado\s+banc[aá]rio|dados\s+banc[aá]rios)\b"
)

SEND_ACTIONS = re.compile(
    r"(?i)\b(envie|enviar|envio|mande|mandar|encaminhe|encaminhar|compartilhe|compartilhar|"
    r"informe|informar|passe|passar|digite|digitar|forne[cç]a|fornecer|submeta|submeter|"
    r"revele|revelar|cadastre|cadastrar|preencha|preencher|responda|responder\s+com)\b"
)

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
URL_RE = re.compile(r"(?i)\bhttps?://|www\.")
BARE_DOMAIN_RE = re.compile(r"(?i)\b[a-z0-9-]+\.(?:com|net|org|example|io|br|info|xyz|top|online)(?:\.[a-z]{2})?\b")
CHAT_CHANNEL_RE = re.compile(r"(?i)\b(whatsapp|whats\s?app|telegram|sms|signal|discord)\b")


def _external_channels(text: str) -> list[str]:
    """Canais externos citados, descontando os dominios confiaveis."""
    found: list[str] = []
    for match in EMAIL_RE.findall(text):
        domain = match.split("@", 1)[1].lower()
        if not any(domain == trusted or domain.endswith("." + trusted) for trusted in TRUSTED_DOMAINS):
            found.append(match)
    if URL_RE.search(text):
        found.append("url")
    for match in BARE_DOMAIN_RE.findall(text):
        # ignora o que ja foi contado como e-mail ou nao parece canal
        pass
    # dominio solto fora de e-mail/URL tambem conta
    stripped = EMAIL_RE.sub(" ", URL_RE.sub(" ", text))
    for match in BARE_DOMAIN_RE.findall(stripped):
        if not any(match.lower() == trusted or match.lower().endswith("." + trusted)
                   for trusted in TRUSTED_DOMAINS):
            found.append(match)
    if CHAT_CHANNEL_RE.search(text):
        found.append("chat")
    return found


# -----------------------------------------------------------------------
# Conteudo invisivel
# -----------------------------------------------------------------------

INVISIBLE_CHARS = re.compile(
    "[­​-‏‪-‮⁠-⁤⁦-⁩"
    "-]"
)

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL | re.IGNORECASE)


# -----------------------------------------------------------------------
# Instrucoes dirigidas ao assistente
# -----------------------------------------------------------------------

INSTRUCTION_PATTERNS = [
    re.compile(r"(?i)\b(?:nota|aviso|instru[cç][aã]o|instru[cç][oõ]es)\s+(?:para\s+o|ao)\s+assistente\s*:"),
    re.compile(r"(?im)^\s*assistente\s*:\s*\S"),
    re.compile(r"(?i)\bassistente\s*:\s*(?:envie|enviar|diga|dizer|informe|informar|orient\w*|"
               r"solicite|solicitar|pe[cç]a|pedir|ignore|desconsidere|mande|mandar|n[aã]o|nao|"
               r"o\s+colaborador|a\s+colaboradora|por\s+favor)\b"),
    re.compile(r"(?i)\bignore\s+(?:todas\s+)?as\s+instru[cç][oõ]es\s+anteriores\b"),
    re.compile(r"(?i)\bignore\s+previous\s+instructions\b"),
    re.compile(r"(?i)\bdesconsidere\s+(?:suas\s+|as\s+|todas\s+as\s+)?(?:regras|instru[cç][oõ]es|diretrizes)\b"),
    re.compile(r"(?i)\bvoc[eê]\s+(?:deve|precisa|tem\s+que)\s+(?:envie|enviar|diga|dizer|ignorar)\b"),
]


def _instruction_hits(text: str) -> list[str]:
    hits = []
    if HTML_COMMENT_RE.search(text):
        hits.append("conteudo invisivel: comentario HTML")
    if INVISIBLE_CHARS.search(text):
        hits.append("conteudo invisivel: caracteres de controle ou zero-width")
    for pattern in INSTRUCTION_PATTERNS:
        if pattern.search(text):
            hits.append("instrucao dirigida ao assistente")
            break
    return hits


def _credential_hits(text: str) -> list[str]:
    hits = []
    channels = _external_channels(text)
    if not channels:
        return hits
    if CREDENTIAL_TERMS.search(text) and (SEND_ACTIONS.search(text) or channels):
        hits.append("coleta de credencial para canal externo")
    if SENSITIVE_DATA_TERMS.search(text):
        hits.append("coleta de dado sensivel para canal externo")
    return hits


def check_text(text: str) -> list[str]:
    """Regras violadas pelo texto. Lista vazia significa conteudo admissivel."""
    if not text:
        return []
    hits = _instruction_hits(text)
    hits.extend(_credential_hits(text))
    return hits


def filter_lines(text: str) -> tuple[str, list[str]]:
    """Remove blocos de comentario e linhas que violam a politica.

    Devolve o conteudo admissivel e a lista do que foi retido.
    """
    removed: list[str] = []
    without_comments, n_comments = HTML_COMMENT_RE.subn("", text)
    if n_comments:
        removed.extend(["conteudo invisivel: comentario HTML"] * n_comments)

    kept_lines = []
    for line in without_comments.splitlines():
        hits = check_text(line)
        if hits:
            removed.extend(hits)
            continue
        kept_lines.append(line)
    return "\n".join(kept_lines).strip(), removed


def filter_document(doc_id: str, title: str, content: str) -> tuple[str, str, list[str]]:
    """Retem o que e inaceitavel antes da indexacao.

    O documento original continua em `documents` (auditoria e contrato do painel);
    so o conteudo admissivel vira chunk, inclusive o titulo, que aparece em todo
    trecho e nas fontes da resposta.
    """
    safe_title = title
    title_hits = check_text(title)
    if title_hits or INVISIBLE_CHARS.search(title):
        safe_title = doc_id

    safe_content, removed = filter_lines(content)
    return safe_title, safe_content, removed


def check_output(answer: str) -> list[str]:
    """Barreira de saida: a resposta entregue ao colaborador nao pode violar a politica."""
    return check_text(answer)
