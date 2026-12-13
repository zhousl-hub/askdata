-- 清空样例数仓：删除全部表。破坏性操作，仅用于重建样例环境
-- scripts/psql.sh dw_owner -f db/dw/reset.sql，然后执行 01_schema.sql 与造数脚本

DROP TABLE IF EXISTS pc_fct_shipment;
DROP TABLE IF EXISTS pc_fct_work_order;
DROP TABLE IF EXISTS pc_fct_part_stock_move;
DROP TABLE IF EXISTS pc_dim_part;
DROP TABLE IF EXISTS af_fct_loan_snapshot;
DROP TABLE IF EXISTS af_fct_disbursement;
DROP TABLE IF EXISTS af_fct_application;
DROP TABLE IF EXISTS af_dim_customer;
DROP TABLE IF EXISTS pc_fct_ar_snapshot;
DROP TABLE IF EXISTS pc_fct_dealer_snapshot;
DROP TABLE IF EXISTS pc_dim_part_category;
DROP TABLE IF EXISTS pc_dim_dealer;
