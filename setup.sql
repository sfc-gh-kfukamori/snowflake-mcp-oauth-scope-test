-- ============================================================
-- Snowflake Managed MCP Server + OAuth scope 検証用セットアップ
-- ============================================================
-- 実行ロール: ACCOUNTADMIN
-- 事前に対象のデータベース・スキーマが存在していることを前提とします。
-- 各 <PLACEHOLDER> は自身の環境に合わせて書き換えてください。

USE ROLE ACCOUNTADMIN;

-- ── 1. テスト用ロール ────────────────────────────────────────
CREATE ROLE IF NOT EXISTS MCP_TEST_ROLE
  COMMENT = 'OAuth scope 検証用ロール';

-- ── 2. テスト用ウェアハウス ──────────────────────────────────
CREATE WAREHOUSE IF NOT EXISTS MCP_TEST_WH
  WAREHOUSE_SIZE   = 'X-SMALL'
  AUTO_SUSPEND     = 60
  AUTO_RESUME      = TRUE
  INITIALLY_SUSPENDED = TRUE
  COMMENT = 'MCP Server 固定 WH 検証用';

GRANT USAGE ON WAREHOUSE MCP_TEST_WH TO ROLE MCP_TEST_ROLE;

-- ── 3. MCP Server 用データベース・スキーマ ───────────────────
-- 既存の DB/Schema を使う場合はスキップしてください。
CREATE DATABASE IF NOT EXISTS MCP_DEMO_DB;
CREATE SCHEMA IF NOT EXISTS MCP_DEMO_DB.MCP_DEMO_SCHEMA;

GRANT USAGE ON DATABASE MCP_DEMO_DB          TO ROLE MCP_TEST_ROLE;
GRANT USAGE ON SCHEMA   MCP_DEMO_DB.MCP_DEMO_SCHEMA TO ROLE MCP_TEST_ROLE;

-- ── 4. Managed MCP Server 作成 ──────────────────────────────
-- ポイント: config.warehouse で実行 WH を固定できる (undocumented)
CREATE MCP SERVER IF NOT EXISTS MCP_DEMO_DB.MCP_DEMO_SCHEMA.MCP_TEST_SERVER
FROM SPECIFICATION $$
tools:
  - title: "SQL Execution Tool"
    name: "sql_exec_tool"
    type: "SYSTEM_EXECUTE_SQL"
    description: "Execute SQL with a fixed warehouse"
    config:
      read_only: false
      query_timeout: 60
      warehouse: "MCP_TEST_WH"
$$;

GRANT USAGE ON MCP SERVER MCP_DEMO_DB.MCP_DEMO_SCHEMA.MCP_TEST_SERVER
  TO ROLE MCP_TEST_ROLE;

-- ── 5. OAuth Security Integration (Custom Client) ──────────
-- redirect_uri は検証アプリの URL に合わせてください。
CREATE OR REPLACE SECURITY INTEGRATION MCP_TEST_INTEGRATION
  TYPE = OAUTH
  OAUTH_CLIENT = CUSTOM
  OAUTH_CLIENT_TYPE = 'CONFIDENTIAL'
  OAUTH_REDIRECT_URI = 'http://localhost:8080/callback'
  OAUTH_ISSUE_REFRESH_TOKENS = TRUE
  OAUTH_REFRESH_TOKEN_VALIDITY = 86400
  OAUTH_ALLOW_NON_TLS_REDIRECT_URI = TRUE   -- ローカル開発用 (本番では FALSE)
  BLOCKED_ROLES_LIST = ('ACCOUNTADMIN', 'SECURITYADMIN')
  ENABLED = TRUE;

-- クライアント ID / Secret の取得
-- 以下の出力結果を環境変数 OAUTH_CLIENT_ID / OAUTH_CLIENT_SECRET に設定してください。
SELECT SYSTEM$SHOW_OAUTH_CLIENT_SECRETS('MCP_TEST_INTEGRATION');

-- ── 6. ユーザーへのロール付与 ────────────────────────────────
-- <YOUR_USERNAME> を自身のユーザー名に置き換えてください。
-- GRANT ROLE MCP_TEST_ROLE TO USER <YOUR_USERNAME>;
