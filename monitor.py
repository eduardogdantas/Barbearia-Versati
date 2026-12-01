"""Monitoramento remoto do sistema pelo Painel Admin.

Cria duas rotas protegidas por MONITOR_TOKEN (variável de ambiente):
  GET  /api/monitor/health    -> status e números do dia/mês (o painel consulta a cada verificação)
  POST /api/monitor/bloqueio  -> liga/desliga o bloqueio de acesso do cliente

Sem MONITOR_TOKEN configurado, ou com token errado, as rotas respondem 404 (ficam "invisíveis").
O estado do bloqueio fica no banco (tabela monitor_estado), então sobrevive a reinícios e deploys.
"""
import hmac
import html
import os
import time

from flask import Response, jsonify, request


def registrar_monitor(app, get_db_connection, hoje_local):
    cache = {"bloqueado": False, "mensagem": "", "lido_em": 0.0, "tabela_ok": False}

    def _token_ok():
        esperado = (os.environ.get("MONITOR_TOKEN") or "").strip()
        auth = request.headers.get("Authorization", "")
        if not esperado or not auth.startswith("Bearer "):
            return False
        return hmac.compare_digest(auth[7:].strip().encode("utf-8"), esperado.encode("utf-8"))

    def _garantir_tabela(cursor):
        if cache["tabela_ok"]:
            return
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS monitor_estado ("
            "id INT PRIMARY KEY, bloqueado TINYINT(1) NOT NULL DEFAULT 0, mensagem VARCHAR(300) NULL)"
        )
        cache["tabela_ok"] = True

    def _estado():
        """Lê o bloqueio do banco, com cache de 10 s. Se o banco falhar, mantém o último valor conhecido."""
        if time.time() - cache["lido_em"] < 10:
            return cache["bloqueado"], cache["mensagem"]
        try:
            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    _garantir_tabela(cur)
                    cur.execute("SELECT bloqueado, mensagem FROM monitor_estado WHERE id = 1")
                    row = cur.fetchone()
                    conn.commit()
            finally:
                conn.close()
            cache["bloqueado"] = bool(row and row["bloqueado"])
            cache["mensagem"] = (row["mensagem"] or "") if row else ""
        except Exception as e:
            app.logger.error("monitor: falha ao ler bloqueio: %s", e)
        cache["lido_em"] = time.time()
        return cache["bloqueado"], cache["mensagem"]

    @app.before_request
    def monitor_aplicar_bloqueio():
        p = request.path
        if p.startswith(("/api/monitor/", "/static/")) or p == "/api/webhook":
            return None  # o monitor e o webhook de pagamento nunca são bloqueados
        bloqueado, msg = _estado()
        if not bloqueado:
            return None
        texto = msg or "Acesso temporariamente suspenso. Entre em contato com o responsável pelo sistema."
        if p.startswith("/api/"):
            return jsonify({"sucesso": False, "mensagem": texto}), 503
        pagina = (
            "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Indisponível</title></head>"
            "<body style='font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;"
            "background:#f1f3f9;color:#1e2a4a'><div style='max-width:420px;padding:24px;text-align:center'>"
            "<h1 style='font-size:22px'>Sistema indisponível</h1><p>" + html.escape(texto) + "</p></div></body></html>"
        )
        return Response(pagina, status=503, mimetype="text/html")

    def _um(cur, sql, params=()):
        try:
            cur.execute(sql, params)
            return cur.fetchone() or {}
        except Exception as e:
            app.logger.warning("monitor: consulta ignorada (%s): %s", sql[:60], e)
            return {}

    @app.route("/api/monitor/health", methods=["GET"])
    def monitor_health():
        if not _token_ok():
            return jsonify({"ok": False}), 404
        hoje = hoje_local()
        ini_mes = hoje.replace(day=1)
        minimo = int(os.environ.get("MONITOR_ESTOQUE_MINIMO", "5") or 5)
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                dia = _um(cur, "SELECT COUNT(*) AS n, IFNULL(SUM(preco), 0) AS v FROM agendamentos "
                               "WHERE LOWER(status) = 'concluido' AND DATE(data) = %s", (hoje,))
                mes = _um(cur, "SELECT COUNT(*) AS n, IFNULL(SUM(preco), 0) AS v FROM agendamentos "
                               "WHERE LOWER(status) = 'concluido' AND DATE(data) BETWEEN %s AND %s", (ini_mes, hoje))
                ultima = _um(cur, "SELECT MAX(concluido_em) AS u FROM agendamentos WHERE LOWER(status) = 'concluido'").get("u")
                if not ultima:
                    ultima = _um(cur, "SELECT MAX(CONCAT(data, ' ', horario)) AS u FROM agendamentos "
                                      "WHERE LOWER(status) = 'concluido'").get("u")
                prod = _um(cur, "SELECT COUNT(*) AS n, IFNULL(SUM(estoque <= %s), 0) AS baixo FROM produtos WHERE ativo = 1", (minimo,))
                equipe = _um(cur, "SELECT COUNT(*) AS n FROM barbeiros WHERE ativo = 1")
                clientes = _um(cur, "SELECT COUNT(*) AS n FROM usuarios")
        finally:
            conn.close()
        return jsonify({
            "ok": True,
            "versao": os.environ.get("APP_VERSION", "1.0"),
            "vendas_hoje": int(dia.get("n") or 0),
            "faturamento_hoje": float(dia.get("v") or 0),
            "vendas_mes": int(mes.get("n") or 0),
            "faturamento_mes": float(mes.get("v") or 0),
            "ultima_venda": str(ultima).replace(" ", "T") if ultima else None,
            "produtos_ativos": int(prod.get("n") or 0),
            "estoque_baixo": int(prod.get("baixo") or 0),
            "usuarios_ativos": int(equipe.get("n") or 0),
            "clientes_cadastrados": int(clientes.get("n") or 0),
            "caixa_aberto": False,  # este sistema não tem caixa
            "bloqueado": bool(_estado()[0]),
        })

    @app.route("/api/monitor/bloqueio", methods=["POST"])
    def monitor_bloqueio():
        if not _token_ok():
            return jsonify({"ok": False}), 404
        dados = request.get_json(silent=True) or {}
        bloquear = bool(dados.get("bloqueado"))
        msg = str(dados.get("mensagem") or "").strip()[:300]
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                _garantir_tabela(cur)
                cur.execute(
                    "INSERT INTO monitor_estado (id, bloqueado, mensagem) VALUES (1, %s, %s) "
                    "ON DUPLICATE KEY UPDATE bloqueado = VALUES(bloqueado), mensagem = VALUES(mensagem)",
                    (1 if bloquear else 0, msg),
                )
                conn.commit()
        finally:
            conn.close()
        cache.update(bloqueado=bloquear, mensagem=msg, lido_em=time.time())
        app.logger.warning("monitor: acesso %s pelo painel", "BLOQUEADO" if bloquear else "liberado")
        return jsonify({"ok": True, "bloqueado": bloquear})