import json
import os
import urllib.parse

import requests
import snowflake.connector
from flask import Flask, redirect, request, session

app = Flask(__name__)
app.secret_key = os.urandom(24)

# ── Snowflake OAuth 設定（環境変数から取得） ─────────────────
CLIENT_ID     = os.environ["OAUTH_CLIENT_ID"]
CLIENT_SECRET = os.environ["OAUTH_CLIENT_SECRET"]
REDIRECT_URI  = os.environ.get("OAUTH_REDIRECT_URI", "http://localhost:8080/callback")
BASE_URL      = os.environ["SNOWFLAKE_ACCOUNT_URL"]          # e.g. https://<account>.<region>.aws.snowflakecomputing.com
ACCOUNT_ID    = os.environ.get("SNOWFLAKE_ACCOUNT_ID", "")   # e.g. zx48016.ap-northeast-1.aws
FIXED_ROLE    = os.environ.get("OAUTH_FIXED_ROLE", "")       # e.g. MCP_TEST_ROLE
MCP_DB        = os.environ.get("MCP_DATABASE", "MCP_DEMO_DB")
MCP_SCHEMA    = os.environ.get("MCP_SCHEMA", "MCP_DEMO_SCHEMA")
MCP_NAME      = os.environ.get("MCP_SERVER_NAME", "MCP_TEST_SERVER")  # SQL identifier (no hyphens recommended)
AUTH_URL       = f"{BASE_URL}/oauth/authorize"
TOKEN_URL      = f"{BASE_URL}/oauth/token-request"
# REST API v2 path for Snowflake Managed MCP Server (Streamable HTTP)
MCP_SSE_URL    = f"{BASE_URL}/api/v2/databases/{MCP_DB}/schemas/{MCP_SCHEMA}/mcp-servers/{MCP_NAME}"

# ── スタイル ───────────────────────────────────────────────
STYLE = """
<style>
  body { font-family: sans-serif; max-width: 800px; margin: 40px auto; padding: 0 20px; }
  table { border-collapse: collapse; width: 100%; margin-bottom: 16px; }
  th, td { border: 1px solid #ccc; padding: 10px 16px; text-align: left; }
  th { background: #f0f0f0; width: 180px; }
  .badge-ok { background:#d4edda; color:#155724; padding:2px 8px; border-radius:4px; }
  .badge-ng { background:#f8d7da; color:#721c24; padding:2px 8px; border-radius:4px; }
  a.btn { display:inline-block; margin:8px 4px; padding:10px 20px;
          background:#0070d2; color:#fff; text-decoration:none; border-radius:4px; }
  a.btn.secondary { background:#6c757d; }
  textarea { width:100%; height:80px; font-family:monospace; padding:8px;
             border:1px solid #ccc; border-radius:4px; box-sizing:border-box; }
  button { padding:10px 24px; background:#0070d2; color:#fff;
           border:none; border-radius:4px; cursor:pointer; font-size:14px; }
  pre { background:#f8f8f8; padding:12px; border-radius:4px; overflow-x:auto;
        white-space:pre-wrap; word-break:break-all; }
  .section { margin-top: 24px; }
  h3 { margin-bottom: 8px; }
</style>
"""


# ── MCP クライアント (Streamable HTTP transport 2025-03-26) ──
def _parse_sse_events(resp):
    """SSE レスポンスからイベントを全て収集して返す。"""
    events = []
    buf = {}
    raw_lines = []
    for raw in resp.iter_lines(decode_unicode=True):
        line = raw.strip()
        if len(raw_lines) < 30:
            raw_lines.append(repr(line))
        if line.startswith("event:"):
            buf["event"] = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            buf["data"] = line.split(":", 1)[1].strip()
        elif line == "" and buf:
            evt  = buf.get("event", "message")
            data = buf.get("data", "")
            buf  = {}
            try:
                events.append({"event": evt, "data": json.loads(data)})
            except Exception:
                events.append({"event": evt, "data": data})
    return events, raw_lines


def _mcp_post(access_token, payload, timeout=60):
    """
    Streamable HTTP: POSTで JSON-RPC を送り、
    SSE または JSON レスポンスを受け取って返す。
    """
    hdrs = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type":  "application/json",
        "Accept":        "application/json, text/event-stream",
    }
    resp = requests.post(MCP_SSE_URL, headers=hdrs, json=payload,
                         stream=True, timeout=timeout)
    if resp.status_code != 200:
        return None, {
            "error":  f"HTTP {resp.status_code}",
            "detail": resp.text[:500],
        }
    ct = resp.headers.get("Content-Type", "")
    if "text/event-stream" in ct:
        events, raw_lines = _parse_sse_events(resp)
        # 最後の message イベントを結果として返す
        for ev in reversed(events):
            if ev["event"] in ("message", "result"):
                return events, ev["data"]
        return events, {"debug_all_events": events, "debug_raw": raw_lines}
    else:
        return None, resp.json()


def call_mcp_execute_sql(access_token, sql):
    """
    Snowflake Managed MCP Server (Streamable HTTP) に接続し
    sql-exec-tool を呼び出して結果を返す。
    """
    # 1. initialize
    _, init_result = _mcp_post(access_token, {
        "jsonrpc": "2.0", "id": "1", "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities":    {},
            "clientInfo":      {"name": "oauth-scope-test", "version": "1.0"},
        },
    })
    if "error" in init_result:
        return {"step": "initialize", **init_result}

    # 2. initialized 通知 (fire-and-forget)
    _mcp_post(access_token, {
        "jsonrpc": "2.0", "method": "notifications/initialized",
    })

    # 3. tools/call
    # DESCRIBE で取得したツール名は "sql-exec-tool"
    _, tool_result = _mcp_post(access_token, {
        "jsonrpc": "2.0", "id": "2", "method": "tools/call",
        "params": {
            "name":      "sql-exec-tool",
            "arguments": {"sql": sql},
        },
    }, timeout=90)

    return {
        "init": init_result,
        "tool_result": tool_result,
    }


# ── ルーティング ───────────────────────────────────────────

def _render_mcp_result(raw):
    """MCP レスポンスをパースして HTML で返す。"""
    sections = []

    # ── エラー判定 ──────────────────────────────────────────
    tool_result = raw.get("tool_result", {})
    rpc_error   = tool_result.get("error")
    if rpc_error:
        return f"""<div class="section">
          <h3>MCP エラー</h3>
          <pre>{json.dumps(rpc_error, indent=2, ensure_ascii=False)}</pre>
        </div>"""

    content = (tool_result.get("result") or {}).get("content", [])
    is_error = (tool_result.get("result") or {}).get("isError", False)

    # ── テキストコンテンツをパース ───────────────────────────
    table_html = ""
    raw_text   = ""
    for item in content:
        if item.get("type") == "text":
            raw_text = item["text"]
            try:
                payload = json.loads(raw_text)
                rs      = payload.get("result_set", {})
                meta    = rs.get("resultSetMetaData", {})
                cols    = [c["name"] for c in meta.get("rowType", [])]
                rows    = rs.get("data", [])
                qid     = payload.get("query_id", "")

                # テーブル生成
                th = "".join(f"<th>{c}</th>" for c in cols)
                tr_rows = "".join(
                    "<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>"
                    for row in rows
                )
                table_html = f"""
                <p><strong>Query ID:</strong> <code>{qid}</code>
                   &nbsp; <strong>行数:</strong> {len(rows)}</p>
                <table><thead><tr>{th}</tr></thead>
                       <tbody>{tr_rows}</tbody></table>"""
            except Exception:
                pass  # JSON でなければ後段の raw 表示にフォールバック

    status_badge = (
        '<span class="badge-ng">isError: true</span>' if is_error
        else '<span class="badge-ok">成功</span>'
    )

    result_body = table_html if table_html else f"<pre>{raw_text}</pre>"

    # ── init info ──────────────────────────────────────────
    srv = (raw.get("init", {}).get("result") or {}).get("serverInfo", {})
    srv_html = (f'<p>MCP Server: <strong>{srv.get("name","?")}</strong>'
                f' v{srv.get("version","?")} &nbsp; {status_badge}</p>'
                if srv else "")

    return f"""<div class="section">
      <h3>MCP SYSTEM_EXECUTE_SQL 結果</h3>
      {srv_html}
      {result_body}
      <details style="margin-top:12px">
        <summary style="cursor:pointer;color:#666">生 JSON を見る</summary>
        <pre>{json.dumps(raw, indent=2, ensure_ascii=False)}</pre>
      </details>
    </div>"""

@app.route("/")
def index():
    return f"""
    {STYLE}
    <h2>Snowflake OAuth <code>session:role</code> スコープ検証</h2>
    <p>同じユーザーで2パターン認証し、<strong>MCP SYSTEM_EXECUTE_SQL</strong> の実行コンテキストを確認します。</p>
    <a class="btn" href="/login/with-role">
      scope=session:role:MCP_TEST_ROLE で認証
    </a>
    <a class="btn secondary" href="/login/without-role">
      scope 指定なし で認証（デフォルトロール）
    </a>
    """


@app.route("/login/with-role")
def login_with_role():
    params = {"response_type": "code", "client_id": CLIENT_ID,
              "redirect_uri": REDIRECT_URI, "scope": f"session:role:{FIXED_ROLE}",
              "state": "with_role"}
    return redirect(AUTH_URL + "?" + urllib.parse.urlencode(params))


@app.route("/login/without-role")
def login_without_role():
    params = {"response_type": "code", "client_id": CLIENT_ID,
              "redirect_uri": REDIRECT_URI, "state": "without_role"}
    return redirect(AUTH_URL + "?" + urllib.parse.urlencode(params))


@app.route("/callback")
def callback():
    code  = request.args.get("code")
    state = request.args.get("state", "")
    error = request.args.get("error")

    if error:
        return f"{STYLE}<h3>認可エラー</h3><pre>{error}</pre>"

    # Authorization Code → Access Token
    token_resp = requests.post(
        TOKEN_URL, auth=(CLIENT_ID, CLIENT_SECRET),
        data={"grant_type": "authorization_code", "code": code,
              "redirect_uri": REDIRECT_URI},
    )
    token_data = token_resp.json()
    if "access_token" not in token_data:
        return f"{STYLE}<h3>トークン取得失敗</h3><pre>{json.dumps(token_data, indent=2)}</pre>"

    # Python コネクタで接続情報を取得
    access_token = token_data["access_token"]
    try:
        conn = snowflake.connector.connect(
            account=ACCOUNT_ID,
            authenticator="oauth",
            token=access_token,
        )
        cur = conn.cursor()
        cur.execute("SELECT CURRENT_USER(), CURRENT_ROLE(), CURRENT_WAREHOUSE()")
        user, role, wh = cur.fetchone()
        conn.close()
    except Exception as e:
        user, role, wh = "?", "?", str(e)

    # セッションに保存
    session["access_token"] = access_token
    session["state"]        = state
    session["user"]         = user
    session["role"]         = role
    session["wh"]           = wh or ""

    return redirect("/query")


@app.route("/query", methods=["GET", "POST"])
def query():
    if "access_token" not in session:
        return redirect("/")

    state  = session["state"]
    user   = session["user"]
    role   = session["role"]
    wh     = session["wh"] or "(未設定)"
    scope_label = (f"session:role:{FIXED_ROLE}" if state == "with_role"
                   else "指定なし（デフォルトロール）")

    mcp_result_html = ""

    if request.method == "POST":
        sql = request.form.get("sql", "").strip()
        if sql:
            raw = call_mcp_execute_sql(session["access_token"], sql)
            mcp_result_html = _render_mcp_result(raw)

    default_sql = "SELECT CURRENT_USER(), CURRENT_ROLE(), CURRENT_WAREHOUSE()"

    return f"""
    {STYLE}
    <h2>接続コンテキスト確認</h2>
    <table>
      <tr><th>scope</th><td><code>{scope_label}</code></td></tr>
      <tr><th>ユーザー（コネクタ）</th><td>{user}</td></tr>
      <tr><th>ロール（コネクタ）</th><td>{role}</td></tr>
      <tr><th>ウェアハウス（コネクタ）</th><td>{wh}</td></tr>
    </table>

    <div class="section">
      <h3>MCP SYSTEM_EXECUTE_SQL テスト</h3>
      <form method="POST">
        <textarea name="sql">{default_sql}</textarea>
        <br><br>
        <button type="submit">MCP 経由で実行</button>
      </form>
    </div>
    {mcp_result_html}
    <br>
    <a class="btn secondary" href="/">&#8592; 戻る</a>
    """


if __name__ == "__main__":
    print("========================================")
    print(" http://localhost:8080 をブラウザで開いてください")
    print("========================================")
    app.run(port=8080, debug=False)
