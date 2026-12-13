-- T03 业务库扩展
-- CREATE EXTENSION vector 需要超级用户：scripts/psql.sh admin_app -f db/bootstrap/02_app_extensions.sql
-- 向量索引表本身归 T10（M2 术语理解）建，这里只启用扩展

CREATE EXTENSION IF NOT EXISTS vector;
