SELECT c.oid AS relation, n.nspname AS schema, c.relname AS object,
       c.relkind AS kind, a.attnum AS number, a.attname AS column,
       a.atttypid AS type_oid, format_type(a.atttypid,a.atttypmod) AS declared,
       t.typbasetype AS domain_base, t.typelem AS element_type,
       information_schema._pg_numeric_precision(
           information_schema._pg_truetypid(a,t), information_schema._pg_truetypmod(a,t)) AS numeric_precision,
       information_schema._pg_numeric_scale(
           information_schema._pg_truetypid(a,t), information_schema._pg_truetypmod(a,t)) AS numeric_scale,
       information_schema._pg_numeric_precision_radix(
           information_schema._pg_truetypid(a,t), information_schema._pg_truetypmod(a,t)) AS numeric_precision_radix,
       coalesce((SELECT array_agg(k.conname ORDER BY k.conname)
         FROM pg_constraint k WHERE
         (k.conrelid=c.oid AND a.attnum=ANY(k.conkey) AND k.contype IN ('p','f'))
         OR (k.confrelid=c.oid AND a.attnum=ANY(k.confkey) AND k.contype='f')),
         ARRAY[]::name[]) AS key_constraints
FROM pg_class c
JOIN pg_namespace n ON n.oid=c.relnamespace
JOIN pg_attribute a ON a.attrelid=c.oid
JOIN pg_type t ON t.oid=a.atttypid
WHERE c.relkind IN ('r','p','v','m','f','c') AND a.attnum>0 AND NOT a.attisdropped
  AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
ORDER BY n.nspname,c.relname,a.attnum
