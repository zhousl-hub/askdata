-- 环境初始化：在 mini 的 PostgreSQL 16.16 上建库与角色
-- 依据 02-architecture.md「部署形态」。只在新环境执行一次，不可重复执行（角色与库已存在会报错）
-- 密码经 psql 变量传入，不落在文件里：
--   scripts/psql.sh admin -v dw_owner_pw=... -v dw_ro_pw=... -v app_pw=... -f db/bootstrap/01_roles_and_databases.sql

-- 角色
CREATE ROLE askdata_dw_owner LOGIN PASSWORD :'dw_owner_pw';
CREATE ROLE askdata_dw_ro    LOGIN PASSWORD :'dw_ro_pw';
CREATE ROLE askdata_app      LOGIN PASSWORD :'app_pw';

-- 两个库
CREATE DATABASE askdata_dw  OWNER askdata_dw_owner ENCODING 'UTF8';
CREATE DATABASE askdata_app OWNER askdata_app      ENCODING 'UTF8';

-- 业务库账号不得连数仓库，数仓只读账号不得连业务库
REVOKE CONNECT ON DATABASE askdata_dw  FROM PUBLIC;
REVOKE CONNECT ON DATABASE askdata_app FROM PUBLIC;
GRANT  CONNECT ON DATABASE askdata_dw  TO askdata_dw_owner, askdata_dw_ro;
GRANT  CONNECT ON DATABASE askdata_app TO askdata_app;

-- 只读账号的角色级超时。应用侧连接参数再设一次
ALTER ROLE askdata_dw_ro SET statement_timeout = '30s';
