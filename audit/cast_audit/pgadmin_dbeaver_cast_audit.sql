/*
Purpose: Read-only catalog report for PostgreSQL data types, equality operators and index-key risks.
Usage: Run the entire statement in pgAdmin Query Tool, DBeaver SQL Editor or psql.
       Start with requested_binds for a slow parameterized query, or requested_pairs for a join.
       Use the exact names and the bind type reported by the driver, not the displayed literal type.
       Or paste existing EXPLAIN (VERBOSE, FORMAT JSON) output into supplied_plans.
       Empty schema array means all non-system schemas. Choose one schema first on large catalogs.
Sample Output:
section              | severity | schema_name  | object_name   | finding
11_BIND_CHECK        | HIGH     | cast_fixture | customers.id  | Conversion may obstruct a plain index search key
20_FOREIGN_KEY       | LOW      | cast_fixture | events_...    | Declared types differ; FK equality operator recorded by PostgreSQL
30_TYPE_HOTSPOT      | INFO     | cast_fixture | customers.id  | Repeated declared type differences within checked pairs
Notes: One result grid, no extensions, no writes, no application data scans, no plan execution.
       Manually supplied column pairs model built-in '=' only. They are not discovered joins.
       Routine/view/index definitions are inventory or opt-in review material, not parsed findings.
       A search-family match is not a guarantee of index use. Validate with plain EXPLAIN.
*/
WITH RECURSIVE
settings AS (
    SELECT ARRAY[]::text[] AS schemas, false AS include_inventory, false AS include_source,
           10000::numeric AS min_rows_removed_for_p1
    -- Example schema selection: ARRAY['app','reporting']::text[]
),
requested_pairs(pair, left_schema, left_table, left_column, right_schema, right_table, right_column) AS (
    VALUES
        (NULL::text, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text)
        -- ,('order join','app','customers','id','app','orders','customer_id')
),
requested_binds(label, schema_name, table_name, column_name, actual_bind_type) AS (
    VALUES
        (NULL::text, NULL::text, NULL::text, NULL::text, NULL::text)
        -- ,('customer lookup $1','app','customers','id','pg_catalog.numeric')
),
supplied_plans(label, payload) AS (
    VALUES (NULL::text, NULL::jsonb)
    -- ,('slow query', $audit_plan$PASTE THE COMPLETE JSON DOCUMENT HERE$audit_plan$::jsonb)
),
relations AS (
    SELECT c.oid, n.nspname AS schema_name, c.relname AS object_name, c.relkind,
           cardinality(s.schemas) = 0 OR n.nspname::text = ANY (s.schemas) AS in_scope
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN settings s
    WHERE c.relkind IN ('r','p','v','m','f','c')
      AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
),
domain_chain(declared_oid, base_oid) AS (
    SELECT oid, typbasetype FROM pg_catalog.pg_type WHERE typtype = 'd'
    UNION ALL
    SELECT dc.declared_oid, t.typbasetype FROM domain_chain dc
    JOIN pg_catalog.pg_type t ON t.oid = dc.base_oid WHERE t.typtype = 'd'
),
domains AS (
    SELECT dc.declared_oid, dc.base_oid FROM domain_chain dc
    JOIN pg_catalog.pg_type t ON t.oid = dc.base_oid WHERE t.typtype <> 'd'
),
cols AS (
    SELECT r.*, a.attnum, a.attname, a.atttypid, a.attnotnull,
           pg_catalog.format_type(a.atttypid, a.atttypmod) AS declared_type, t.typnamespace,
           bt.oid AS base_oid, bt.typcategory AS category, bt.typelem AS element_oid,
           information_schema._pg_numeric_precision(
               information_schema._pg_truetypid(a,t), information_schema._pg_truetypmod(a,t)) AS precision,
           information_schema._pg_numeric_scale(
               information_schema._pg_truetypid(a,t), information_schema._pg_truetypmod(a,t)) AS scale,
           information_schema._pg_numeric_precision_radix(
               information_schema._pg_truetypid(a,t), information_schema._pg_truetypmod(a,t)) AS precision_radix
    FROM relations r JOIN pg_catalog.pg_attribute a ON a.attrelid = r.oid
    JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
    LEFT JOIN domains d ON d.declared_oid = t.oid
    JOIN pg_catalog.pg_type bt ON bt.oid = coalesce(d.base_oid, t.oid)
    WHERE a.attnum > 0 AND NOT a.attisdropped
),
manual AS (
    SELECT p.pair, l.oid AS left_oid, l.attnum AS left_num, r.oid AS right_oid, r.attnum AS right_num,
           pg_catalog.format('%I.%I.%I',coalesce(p.left_schema,''),coalesce(p.left_table,''),
               coalesce(p.left_column,'')) AS left_label,
           pg_catalog.format('%I.%I.%I',coalesce(p.right_schema,''),coalesce(p.right_table,''),
               coalesce(p.right_column,'')) AS right_label
    FROM requested_pairs p
    LEFT JOIN cols l ON (l.schema_name::text,l.object_name::text,l.attname::text)
                     = (p.left_schema,p.left_table,p.left_column)
    LEFT JOIN cols r ON (r.schema_name::text,r.object_name::text,r.attname::text)
                     = (p.right_schema,p.right_table,p.right_column)
    WHERE p.pair IS NOT NULL
),
binds AS (
    SELECT b.*, c.oid AS relid, c.attnum,
           pg_catalog.to_regtype(b.actual_bind_type)::oid AS bind_oid
    FROM requested_binds b
    LEFT JOIN cols c ON (c.schema_name::text,c.object_name::text,c.attname::text)
                     = (b.schema_name,b.table_name,b.column_name)
    WHERE b.label IS NOT NULL
),
pair_input AS (
    SELECT '10_COLUMN_PAIR'::text AS section, m.pair, m.left_oid, m.left_num, m.right_oid, m.right_num,
           NULL::oid AS fk_operator, NULL::oid AS constraint_oid, NULL::bigint AS key_position,
           NULL::text AS constraint_name, NULL::text AS constraint_schema, NULL::oid AS bind_oid
    FROM manual m WHERE m.left_oid IS NOT NULL AND m.right_oid IS NOT NULL
    UNION ALL
    SELECT '11_BIND_CHECK', b.label, b.relid, b.attnum, NULL, NULL, NULL, NULL, NULL,
           NULL, NULL, b.bind_oid
    FROM binds b WHERE b.relid IS NOT NULL AND b.bind_oid IS NOT NULL
    UNION ALL
    -- conpfeqop compares the referenced column (left) to the referencing column (right).
    SELECT '20_FOREIGN_KEY', k.conname::text, k.confrelid, part.parent_num, k.conrelid, part.child_num,
           part.equality_op, k.oid, part.pos, k.conname::text, r.schema_name::text, NULL
    FROM pg_catalog.pg_constraint k JOIN relations r ON r.oid = k.conrelid AND r.in_scope
    CROSS JOIN LATERAL ROWS FROM (pg_catalog.unnest(k.confkey), pg_catalog.unnest(k.conkey),
           pg_catalog.unnest(k.conpfeqop))
           WITH ORDINALITY AS part(parent_num, child_num, equality_op, pos)
    WHERE k.contype = 'f' AND k.conparentid = 0
),
pairs AS (
    SELECT p.*, l.schema_name AS lhs_schema, l.object_name AS lhs_table, l.attname AS lhs_column,
           l.declared_type AS lhs_type, l.atttypid AS lhs_declared, l.base_oid AS lhs_base, l.category AS lhs_category,
           l.relkind AS lhs_kind, l.typnamespace AS lhs_type_namespace,
           r.schema_name AS rhs_schema, r.object_name AS rhs_table, r.attname AS rhs_column, r.relkind AS rhs_kind,
           coalesce(r.declared_type,pg_catalog.format_type(p.bind_oid,NULL)) AS rhs_type,
           coalesce(r.atttypid,p.bind_oid) AS rhs_declared,
           coalesce(r.base_oid,d.base_oid,p.bind_oid) AS rhs_base,
           coalesce(r.category,bt.typcategory) AS rhs_category, t.typnamespace AS bind_type_namespace
    FROM pair_input p JOIN cols l ON (l.oid,l.attnum) = (p.left_oid,p.left_num)
    LEFT JOIN cols r ON (r.oid,r.attnum) = (p.right_oid,p.right_num)
    LEFT JOIN pg_catalog.pg_type t ON t.oid=p.bind_oid
    LEFT JOIN domains d ON d.declared_oid=t.oid
    LEFT JOIN pg_catalog.pg_type bt ON bt.oid=coalesce(d.base_oid,t.oid)
    WHERE (r.oid IS NOT NULL OR p.bind_oid IS NOT NULL)
      AND (p.fk_operator IS NULL OR l.atttypid <> r.atttypid)
),
index_keys AS (
    SELECT i.indrelid, x.relname AS index_name, am.amname AS access_method,
           k.attnum, k.pos, f.oid AS family, f.opfname AS family_name,
           i.indisvalid AND i.indisready AND i.indislive AS valid_ready_live,
           i.indpred IS NOT NULL AS partial_index, i.indexprs IS NOT NULL AS has_expression
    FROM pg_catalog.pg_index i
    JOIN pg_catalog.pg_class x ON x.oid = i.indexrelid
    JOIN pg_catalog.pg_am am ON am.oid = x.relam
    CROSS JOIN LATERAL pg_catalog.unnest(i.indkey) WITH ORDINALITY AS k(attnum,pos)
    JOIN pg_catalog.pg_opclass oc ON oc.oid = i.indclass[(k.pos - 1)::integer]
    JOIN pg_catalog.pg_opfamily f ON f.oid = oc.opcfamily
    WHERE k.pos <= i.indnkeyatts
),
pair_operators AS (
    SELECT p.*, op.oid AS op_oid, op.oprleft, op.oprright, op.oprcom,
           CASE WHEN op.oid IS NOT NULL THEN pg_catalog.format('%I.%s(%s, %s)',n.nspname,op.oprname,
               pg_catalog.format_type(op.oprleft,NULL),pg_catalog.format_type(op.oprright,NULL)) END AS operator_signature,
           CASE WHEN p.lhs_declared = op.oprleft THEN 'none'
                WHEN p.lhs_base = op.oprleft THEN 'domain unwrap'
                WHEN lc.castmethod = 'b' THEN 'binary relabel'
                WHEN lc.castmethod = 'f' THEN 'cast function'
                WHEN lc.castmethod = 'i' THEN 'I/O conversion' END AS left_conversion,
           CASE WHEN p.rhs_declared = op.oprright THEN 'none'
                WHEN p.rhs_base = op.oprright THEN 'domain unwrap'
                WHEN rc.castmethod = 'b' THEN 'binary relabel'
                WHEN rc.castmethod = 'f' THEN 'cast function'
                WHEN rc.castmethod = 'i' THEN 'I/O conversion' END AS right_conversion
    FROM pairs p
    LEFT JOIN LATERAL (
        SELECT min(candidate.oid) AS oid
        FROM (
            SELECT o.oid, rank() OVER (ORDER BY
                ((o.oprleft = p.lhs_declared AND o.oprright = p.rhs_declared)) DESC,
                ((o.oprleft = p.lhs_base)::integer + (o.oprright = p.rhs_base)::integer) DESC,
                ((o.oprleft <> p.lhs_base AND lt.typispreferred AND lt.typcategory = p.lhs_category)::integer
                 + (o.oprright <> p.rhs_base AND rt.typispreferred AND rt.typcategory = p.rhs_category)::integer) DESC
            ) AS preference
            FROM pg_catalog.pg_operator o
            JOIN pg_catalog.pg_type lt ON lt.oid = o.oprleft
            JOIN pg_catalog.pg_type rt ON rt.oid = o.oprright
            LEFT JOIN pg_catalog.pg_cast c1 ON (c1.castsource,c1.casttarget,c1.castcontext)
                                            = (p.lhs_base,o.oprleft,'i')
            LEFT JOIN pg_catalog.pg_cast c2 ON (c2.castsource,c2.casttarget,c2.castcontext)
                                            = (p.rhs_base,o.oprright,'i')
            WHERE p.fk_operator IS NULL
              AND o.oprnamespace = 'pg_catalog'::pg_catalog.regnamespace AND o.oprname = '='
              AND ((o.oprleft,o.oprright) = (p.lhs_declared,p.rhs_declared)
                   OR (p.lhs_category NOT IN ('A','C','E','P','R','U')
                       AND p.rhs_category NOT IN ('A','C','E','P','R','U')
                       AND (o.oprleft = p.lhs_base OR c1.oid IS NOT NULL)
                       AND (o.oprright = p.rhs_base OR c2.oid IS NOT NULL)))
        ) candidate
        WHERE candidate.preference = 1
        GROUP BY candidate.preference HAVING count(*) = 1
    ) predicted ON true
    LEFT JOIN pg_catalog.pg_operator op ON op.oid = coalesce(p.fk_operator,predicted.oid)
    LEFT JOIN pg_catalog.pg_namespace n ON n.oid = op.oprnamespace
    LEFT JOIN pg_catalog.pg_cast lc ON (lc.castsource,lc.casttarget,lc.castcontext) = (p.lhs_base,op.oprleft,'i')
    LEFT JOIN pg_catalog.pg_cast rc ON (rc.castsource,rc.casttarget,rc.castcontext) = (p.rhs_base,op.oprright,'i')
),
pair_evidence AS (
    SELECT p.*, e.index_evidence, e.affected_indexes, coalesce(e.converted_key,false) AS converted_key,
           CASE WHEN p.section='11_BIND_CHECK' AND p.op_oid IS NOT NULL AND p.lhs_kind IN ('r','p')
                     AND p.bind_type_namespace='pg_catalog'::pg_catalog.regnamespace
                     AND pg_catalog.current_setting('server_version_num')::integer >= 160000
                THEN pg_catalog.format('EXPLAIN (GENERIC_PLAN, VERBOSE) SELECT * FROM %I.%I WHERE %I OPERATOR(pg_catalog.=) $1::%s;',
                    p.lhs_schema,p.lhs_table,p.lhs_column,p.rhs_type)
                WHEN p.section='10_COLUMN_PAIR' AND p.op_oid IS NOT NULL
                     AND p.lhs_kind IN ('r','p') AND p.rhs_kind IN ('r','p')
                THEN pg_catalog.format('EXPLAIN (VERBOSE) SELECT 1 FROM %I.%I l JOIN %I.%I r ON l.%I OPERATOR(pg_catalog.=) r.%I;',
                    p.lhs_schema,p.lhs_table,p.rhs_schema,p.rhs_table,p.lhs_column,p.rhs_column)
           END AS plan_check,
           CASE WHEN p.section='11_BIND_CHECK' AND p.left_conversion IN ('cast function','I/O conversion')
                     AND p.lhs_kind IN ('r','p') AND p.bind_type_namespace='pg_catalog'::pg_catalog.regnamespace
                     AND p.lhs_type_namespace='pg_catalog'::pg_catalog.regnamespace
                     AND pg_catalog.current_setting('server_version_num')::integer >= 160000
                THEN pg_catalog.format('EXPLAIN (GENERIC_PLAN, VERBOSE) SELECT * FROM %I.%I WHERE %I OPERATOR(pg_catalog.=) $1::%s;',
                    p.lhs_schema,p.lhs_table,p.lhs_column,pg_catalog.format_type(p.lhs_declared,NULL))
           END AS alternative_plan_check
    FROM pair_operators p
    CROSS JOIN LATERAL (
        SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                   'side', side.name,'index', k.index_name, 'position', k.pos, 'method', k.access_method,
                   'family',k.family_name,'partial',k.partial_index,'contains_expression',k.has_expression,
                   'valid_ready_live',k.valid_ready_live,'assessment',
                   CASE WHEN NOT k.valid_ready_live THEN 'index state requires review'
                        WHEN side.conversion IN ('cast function','I/O conversion') THEN 'conversion may obstruct this plain search key'
                        WHEN side.conversion IS NULL OR side.search_operator IS NULL THEN 'unresolved'
                        WHEN amop.amopopr IS NOT NULL THEN 'search operator is in key family'
                        ELSE 'search operator is not in key family for this orientation' END
               ) ORDER BY side.name, k.index_name, k.pos),'[]'::jsonb) AS index_evidence,
               bool_or(k.valid_ready_live AND side.conversion IN ('cast function','I/O conversion')) AS converted_key,
               pg_catalog.string_agg(DISTINCT k.index_name::text, ', ' ORDER BY k.index_name::text) FILTER (
                   WHERE k.valid_ready_live AND side.conversion IN ('cast function','I/O conversion')) AS affected_indexes
        FROM (VALUES ('left', p.left_oid, p.left_num, p.left_conversion, p.op_oid),
                     ('right',p.right_oid,p.right_num,p.right_conversion,nullif(p.oprcom,0)))
             AS side(name,rel,num,conversion,search_operator)
        JOIN index_keys k ON (k.indrelid,k.attnum) = (side.rel,side.num)
        LEFT JOIN pg_catalog.pg_amop amop ON amop.amopfamily = k.family
                  AND amop.amopopr = side.search_operator AND amop.amoppurpose = 's'
    ) e
),
hotspots AS (
    SELECT c.schema_name, c.object_name, c.attname, count(*) AS checked_differences
    FROM pairs p
    CROSS JOIN LATERAL (SELECT p.left_oid, p.left_num UNION SELECT p.right_oid,p.right_num) AS side(rel,num)
    JOIN cols c ON (c.oid,c.attnum) = (side.rel,side.num) AND c.in_scope
    WHERE p.lhs_declared <> p.rhs_declared
    GROUP BY c.schema_name,c.object_name,c.attname
    HAVING count(*) > 1
),
routines AS (
    SELECT p.oid, n.nspname AS schema_name, p.proname AS object_name, p.prokind, l.lanname
    FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    JOIN pg_catalog.pg_language l ON l.oid = p.prolang CROSS JOIN settings s
    WHERE p.prokind IN ('f','p') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
      AND (cardinality(s.schemas) = 0 OR n.nspname::text = ANY(s.schemas))
),
plan_input AS (
    SELECT label,
           CASE jsonb_typeof(payload) WHEN 'array' THEN payload->0->'Plan'
                                     WHEN 'object' THEN payload->'Plan' END AS root
    FROM supplied_plans WHERE label IS NOT NULL
),
plan_nodes(label, node_path, node) AS (
    SELECT label, ARRAY[1]::bigint[], root FROM plan_input
    WHERE jsonb_typeof(root) = 'object' AND root ? 'Node Type'
    UNION ALL
    SELECT parent.label, parent.node_path || child.position, child.node
    FROM plan_nodes parent
    CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
        CASE WHEN jsonb_typeof(parent.node->'Plans') = 'array' THEN parent.node->'Plans' ELSE '[]'::jsonb END
    ) WITH ORDINALITY AS child(node,position)
    WHERE jsonb_typeof(child.node) = 'object' AND child.node ? 'Node Type'
),
plan_predicates AS (
    SELECT n.*, clause.name AS clause, n.node->>clause.name AS predicate,
           CASE WHEN jsonb_typeof(n.node->'Actual Loops')='number' THEN (n.node->>'Actual Loops')::numeric END AS loops,
           CASE WHEN jsonb_typeof(n.node->clause.removed_field)='number'
                THEN (n.node->>clause.removed_field)::numeric END AS rows_removed_per_loop
    FROM plan_nodes n CROSS JOIN (VALUES
        ('Filter','Rows Removed by Filter'),('Join Filter','Rows Removed by Join Filter'),
        ('Recheck Cond','Rows Removed by Index Recheck'),('Index Cond',NULL),
        ('Hash Cond',NULL),('Merge Cond',NULL)
    ) AS clause(name,removed_field)
    WHERE pg_catalog.strpos(n.node->>clause.name,'::') > 0
),
plan_evidence AS (
    SELECT p.*, p.loops*p.rows_removed_per_loop AS approx_rows_removed,
           side.columns AS column_cast_candidates
    FROM plan_predicates p
    CROSS JOIN LATERAL (
        -- Recognize simple parenthesized references in deparsed text, not general SQL.
        -- Skip quoted identifiers and backslash escapes rather than guessing a binding.
        SELECT pg_catalog.array_agg(DISTINCT c.attname::text ORDER BY c.attname::text) AS columns
        FROM pg_catalog.regexp_matches(
            CASE WHEN pg_catalog.strpos(p.predicate, '"')=0 AND pg_catalog.strpos(p.predicate, pg_catalog.chr(92))=0
                 THEN pg_catalog.regexp_replace(p.predicate, $rx$'([^']|'')*'$rx$, '', 'g') END,
            $rx$[(](([a-z_][a-z_0-9]*[.])?)([a-z_][a-z_0-9]*)[)][[:space:]]*::$rx$, 'g'
        ) AS token(parts)
        JOIN cols c ON c.schema_name::text = p.node->>'Schema'
                   AND c.object_name::text = p.node->>'Relation Name' AND c.attname::text = token.parts[3]
                   AND (token.parts[1] = '' OR token.parts[1] = (p.node->>'Alias') || '.')
    ) side
),
report(section,severity,schema_name,object_name,finding,evidence,next_action) AS (
    SELECT '00_SUMMARY','INFO',NULL::text,pg_catalog.current_database()::text,
           CASE WHEN NOT EXISTS (SELECT FROM pairs) AND NOT EXISTS (SELECT FROM plan_nodes)
                THEN 'No comparisons checked; this is not a clean bill of health'
                ELSE 'Comparison and supplied plan findings; no application queries were run' END,
           pg_catalog.jsonb_build_object('postgresql',pg_catalog.current_setting('server_version'),
               'selected_schemas',s.schemas,'relations',(SELECT count(*) FROM relations WHERE in_scope),
               'columns',(SELECT count(*) FROM cols WHERE in_scope),'routines',(SELECT count(*) FROM routines),
               'checked_pairs',(SELECT count(*) FROM pairs),
               'requested_joins',(SELECT count(*) FROM manual),
               'requested_binds',(SELECT count(*) FROM binds),
               'supplied_plans',(SELECT count(*) FROM plan_input),
               'supplied_plan_nodes',(SELECT count(*) FROM plan_nodes),
               'unresolved_pairs',(SELECT count(*) FROM pair_evidence WHERE left_conversion IS NULL OR right_conversion IS NULL)
                   + (SELECT count(*) FROM manual WHERE left_oid IS NULL OR right_oid IS NULL)
                   + (SELECT count(*) FROM binds WHERE relid IS NULL OR bind_oid IS NULL),
               'indexed_conversion_risks',(SELECT count(*) FROM pair_evidence WHERE converted_key)),
           CASE WHEN NOT EXISTS (SELECT FROM manual) AND NOT EXISTS (SELECT FROM binds) AND NOT EXISTS (SELECT FROM plan_input)
                THEN 'Paste a slow query plan into supplied_plans, or enter a known predicate in requested_binds or requested_pairs.'
                ELSE 'Review P1 first. Inspect conversion side and affected indexes; compare plans before changing SQL or types.' END
    FROM settings s
    UNION ALL
    SELECT '01_SCOPE','UNRESOLVED',name,NULL,'Requested schema is missing or excluded from non-system scope',
           '{}'::jsonb,'Check the exact schema name in settings.'
    FROM settings s CROSS JOIN LATERAL pg_catalog.unnest(s.schemas) AS selected(name)
    WHERE NOT EXISTS (SELECT FROM pg_catalog.pg_namespace n WHERE n.nspname::text = name
                      AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema')
    UNION ALL
    SELECT '10_COLUMN_PAIR','UNRESOLVED',NULL,pair,'Requested column could not be bound',
           pg_catalog.jsonb_build_object('left',left_label,'right',right_label,
               'left_found',left_oid IS NOT NULL,'right_found',right_oid IS NOT NULL),
           'Check names, exact case, and whether the relations are in the current database.'
    FROM manual WHERE left_oid IS NULL OR right_oid IS NULL
    UNION ALL
    SELECT '11_BIND_CHECK','UNRESOLVED',schema_name,label,
           'Requested bind type or column could not be resolved',
           pg_catalog.jsonb_build_object('requested_column',column_name,'requested_table',table_name,
               'bind_type',actual_bind_type,'column_found',relid IS NOT NULL,'type_found',bind_oid IS NOT NULL),
           'Use the exact catalog names and a PostgreSQL type name from the driver, such as pg_catalog.numeric.'
    FROM binds WHERE relid IS NULL OR bind_oid IS NULL
    UNION ALL
    SELECT p.section,
           CASE WHEN p.left_conversion IS NULL OR p.right_conversion IS NULL THEN 'UNRESOLVED'
                WHEN p.converted_key THEN 'HIGH'
                WHEN p.left_conversion IN ('cast function','I/O conversion')
                  OR p.right_conversion IN ('cast function','I/O conversion') THEN 'MEDIUM'
                WHEN p.lhs_declared <> p.rhs_declared THEN 'LOW' ELSE 'INFO' END,
           coalesce(p.constraint_schema,p.lhs_schema::text),
           coalesce(p.constraint_name,pg_catalog.format('%I.%I',p.lhs_table,p.lhs_column)),
           CASE WHEN p.converted_key THEN 'Conversion may obstruct a plain index search key'
                WHEN p.fk_operator IS NOT NULL THEN 'Foreign key uses different types; catalog equality operator shown'
                WHEN p.op_oid IS NULL THEN 'Built-in equality could not be resolved by this catalog model'
                WHEN p.section='11_BIND_CHECK' AND p.left_conversion IN ('none','domain unwrap','binary relabel')
                    THEN 'No cast function on the column for this bind type'
                WHEN p.lhs_declared <> p.rhs_declared THEN 'Built-in equality: declared types differ'
                ELSE 'Built-in equality: same declared type OID (typmods may differ)' END,
           pg_catalog.jsonb_build_object('pair',p.pair,'key_position',p.key_position,
               'left',pg_catalog.format('%I.%I.%I',p.lhs_schema,p.lhs_table,p.lhs_column),'left_type',p.lhs_type,
               'right',CASE WHEN p.bind_oid IS NOT NULL THEN p.pair
                            ELSE pg_catalog.format('%I.%I.%I',p.rhs_schema,p.rhs_table,p.rhs_column) END,
               'right_type',p.rhs_type,
               'operator',CASE WHEN p.op_oid IS NOT NULL THEN p.operator_signature END,
               'operator_evidence',CASE WHEN p.fk_operator IS NULL THEN 'built-in equality prediction' ELSE 'pg_constraint.conpfeqop' END,
               'left_conversion',p.left_conversion,'right_conversion',p.right_conversion,'plain_index_keys',p.index_evidence,
               'affected_indexes',p.affected_indexes,'plan_check',p.plan_check,'alternative_plan_check',p.alternative_plan_check),
           CASE WHEN p.converted_key AND p.section='11_BIND_CHECK'
                     THEN pg_catalog.format('%s If values fit %s and comparison semantics are preserved, test binding as %s on the original query before changing the application. Do not alter the column based on this report.',
                            CASE WHEN p.alternative_plan_check IS NOT NULL
                                 THEN 'Compare the two generated plans for Index Cond vs Filter.'
                                 ELSE 'Use the original query and compare plans with the current bind type and the column type.' END,
                            p.lhs_type,p.lhs_type)
                WHEN p.converted_key THEN 'Check which operand is converted and whether the listed plain index can supply an Index Cond. Verify ranges and semantics before aligning types; check expression indexes separately.'
                WHEN p.left_conversion IS NULL OR p.right_conversion IS NULL THEN 'Verify custom operators, domains, casts, or runtime bind types manually.'
                WHEN p.left_conversion IN ('cast function','I/O conversion') OR p.right_conversion IN ('cast function','I/O conversion')
                     THEN 'Check the converted expression in the original plan; this report found no plain indexed key on that side.'
                ELSE 'No change based on type difference alone. If the query is slow, check join cardinality, selectivity and the original plan.' END
    FROM pair_evidence p
    UNION ALL
    SELECT '12_PLAN_INPUT','UNRESOLVED',NULL,plan.label,'Input is not a PostgreSQL JSON plan',
           '{}'::jsonb,'Paste the whole JSON result from EXPLAIN (VERBOSE, FORMAT JSON).'
    FROM plan_input plan
    WHERE plan.root IS NULL OR jsonb_typeof(plan.root) <> 'object' OR NOT plan.root ? 'Node Type'
    UNION ALL
    SELECT '12_PLAN_INPUT','INFO',NULL,plan.label,'Plan nodes reviewed for cast markers in predicates',
           pg_catalog.jsonb_build_object('plan_label',plan.label,
               'nodes_reviewed',(SELECT count(*) FROM plan_nodes n WHERE n.label=plan.label),
               'cast_marker_predicates',(SELECT count(*) FROM plan_predicates p WHERE p.label=plan.label)),
           'No marker does not rule out casts. Review unrecognized expressions and the original query if performance is still poor.'
    FROM plan_input plan WHERE jsonb_typeof(plan.root)='object' AND plan.root ? 'Node Type'
    UNION ALL
    SELECT '13_PLAN_CAST',
           CASE WHEN p.clause='Index Cond' THEN 'LOW'
                WHEN p.clause='Filter' AND p.column_cast_candidates IS NOT NULL
                     AND p.approx_rows_removed >= greatest(s.min_rows_removed_for_p1,1) THEN 'HIGH'
                WHEN p.column_cast_candidates IS NOT NULL THEN 'MEDIUM' ELSE 'INFO' END,
           p.node->>'Schema', coalesce(p.node->>'Relation Name', p.node->>'Node Type'),
           CASE WHEN p.clause='Index Cond' THEN 'Cast marker in Index Cond; this predicate is part of an index search'
                WHEN p.column_cast_candidates IS NOT NULL THEN 'Possible column cast in ' || p.clause
                ELSE 'Cast marker in ' || p.clause || '; operand not bound' END,
           pg_catalog.jsonb_build_object('plan_label',p.label,'node_path',p.node_path,'node_type',p.node->>'Node Type',
               'predicate_kind',p.clause,'predicate',p.predicate,'index_in_plan',p.node->>'Index Name',
               'column_cast_candidates',p.column_cast_candidates,'plan_rows',p.node->'Plan Rows',
               'actual_rows_per_loop',p.node->'Actual Rows','actual_loops',p.loops,
               'rows_removed_per_loop',p.rows_removed_per_loop,'approx_rows_removed',p.approx_rows_removed,
               'shared_read_blocks',p.node->'Shared Read Blocks'),
           CASE WHEN p.clause='Index Cond' THEN 'Do not change types just because a cast appears here; inspect other filters, row counts and the whole plan.'
                WHEN p.column_cast_candidates IS NOT NULL
                     THEN 'Check the shown predicate and driver types. Compare the original plan with aligned operands. Rejected rows describe the whole predicate, not the cost of the cast.'
                ELSE 'Check whether the cast applies to a column, literal, bind or another expression before changing anything.' END
    FROM plan_evidence p CROSS JOIN settings s
    UNION ALL
    SELECT '30_TYPE_HOTSPOT','INFO',schema_name::text,pg_catalog.format('%I.%I',object_name,attname),
           'Repeated declared type differences within checked pairs',
           pg_catalog.jsonb_build_object('checked_differences',checked_differences),
           'Review common column definitions and bind contracts before changing schema.'
    FROM hotspots
    UNION ALL
    SELECT '40_COLUMN_INVENTORY','INFO',c.schema_name::text,pg_catalog.format('%I.%I',c.object_name,c.attname),
           c.declared_type,
           pg_catalog.jsonb_build_object('relation_kind',c.relkind,'position',c.attnum,'not_null',c.attnotnull,
               'type_oid',c.atttypid,'base_type',pg_catalog.format_type(c.base_oid,NULL),
               'is_domain',c.atttypid <> c.base_oid,'numeric_precision',c.precision,'numeric_scale',c.scale,
               'numeric_precision_radix',c.precision_radix,
               'array_element_type',pg_catalog.format_type(nullif(c.element_oid,0),NULL),
               'keys',(SELECT coalesce(pg_catalog.jsonb_agg(k.conname ORDER BY k.conname),'[]'::jsonb)
                       FROM pg_catalog.pg_constraint k WHERE
                           (k.conrelid=c.oid AND c.attnum=ANY(k.conkey) AND k.contype IN ('p','f'))
                        OR (k.confrelid=c.oid AND c.attnum=ANY(k.confkey) AND k.contype='f')),
               'index_search_keys',(SELECT coalesce(pg_catalog.jsonb_agg(k.index_name ORDER BY k.index_name),'[]'::jsonb)
                                    FROM index_keys k WHERE (k.indrelid,k.attnum)=(c.oid,c.attnum))),
           CASE WHEN c.base_oid='pg_catalog.numeric'::pg_catalog.regtype
                THEN 'Before narrowing numeric, validate fractional values, ranges, constraints and all consumers.'
                ELSE 'Compare with the expected application and join-key contract.' END
    FROM cols c CROSS JOIN settings s WHERE c.in_scope AND s.include_inventory
    UNION ALL
    SELECT '50_ROUTINE_INVENTORY','INFO',r.schema_name::text,r.object_name::text,
           CASE r.prokind WHEN 'p' THEN 'Procedure signature' ELSE 'Function signature' END,
           pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object('language',r.lanname,
               'parameters',pg_catalog.pg_get_function_identity_arguments(r.oid),
               'returns',pg_catalog.pg_get_function_result(r.oid),
               'source',CASE WHEN s.include_source THEN pg_catalog.pg_get_functiondef(r.oid) END)),
           'Routine bodies, local variables, cursor predicates and parameter comparisons are not parsed by this report.'
    FROM routines r CROSS JOIN settings s WHERE s.include_inventory
    UNION ALL
    SELECT '60_INDEX_EXPRESSIONS','INFO',r.schema_name::text,i.relname::text,
           'Expression index exists; cast and query-expression matching not analyzed',
           pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object('on_relation',r.object_name,'valid',k.indisvalid,
               'definition',CASE WHEN s.include_source THEN pg_catalog.pg_get_indexdef(k.indexrelid) END)),
           'Compare the exact indexed expression and predicate in a representative plan.'
    FROM pg_catalog.pg_index k JOIN relations r ON r.oid=k.indrelid AND r.in_scope
    JOIN pg_catalog.pg_class i ON i.oid=k.indexrelid CROSS JOIN settings s
    WHERE k.indexprs IS NOT NULL AND s.include_inventory
    UNION ALL
    SELECT '70_VIEW_SOURCE','INFO',v.schema_name::text,v.object_name::text,
           'Deparsed view definition; PostgreSQL may have added casts',
           pg_catalog.jsonb_build_object('definition',pg_catalog.pg_get_viewdef(v.oid)),
           'Inspect predicates for column-side conversions; deparsed source does not establish cast authorship.'
    FROM relations v CROSS JOIN settings s
    WHERE v.in_scope AND v.relkind IN ('v','m') AND s.include_source
)
SELECT section,
       CASE severity WHEN 'HIGH' THEN 'P1' WHEN 'UNRESOLVED' THEN 'CHECK INPUT'
                     WHEN 'MEDIUM' THEN 'P2' ELSE 'NO CHANGE PROVED' END AS priority,
       severity,schema_name,object_name,finding,next_action,
       evidence->>'left_type' AS column_or_left_type,
       evidence->>'right_type' AS bind_or_right_type,
       evidence->>'left_conversion' AS left_conversion,
       evidence->>'right_conversion' AS right_conversion,
       evidence->>'affected_indexes' AS affected_indexes,
       evidence->>'plan_check' AS plan_check,
       evidence->>'alternative_plan_check' AS alternative_plan_check,
       evidence->>'predicate_kind' AS plan_predicate_kind,
       evidence->>'approx_rows_removed' AS approx_plan_rows_removed,
       evidence->>'index_in_plan' AS index_in_plan,
       evidence->>'predicate' AS plan_predicate,
       evidence
FROM report
ORDER BY CASE WHEN section='00_SUMMARY' THEN 0 WHEN severity='HIGH' THEN 1
              WHEN severity='UNRESOLVED' THEN 2 WHEN severity='MEDIUM' THEN 3
              WHEN severity='LOW' THEN 4 ELSE 5 END,
         CASE WHEN section='13_PLAN_CAST' THEN 0 ELSE 1 END,
         (evidence->>'approx_rows_removed')::numeric DESC NULLS LAST,
         section,schema_name,object_name,finding,evidence;
