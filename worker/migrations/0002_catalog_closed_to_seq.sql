-- Keep this migration number for databases that already applied it. Building the
-- optional index in one D1 statement can time out on populated catalogs. The
-- publisher now repairs future boundaries during the required removal scan.
SELECT 1;
