CREATE SCHEMA cast_fixture;
SET search_path TO cast_fixture, pg_catalog;

CREATE DOMAIN customer_key AS bigint CHECK (VALUE > 0);
CREATE TYPE order_state AS ENUM ('pending', 'closed');
CREATE TYPE payload AS (id bigint, note text);

CREATE TABLE customers (
    id bigint PRIMARY KEY,
    code varchar(20) NOT NULL,
    created_at timestamp NOT NULL,
    tag_ids integer[],
    domain_id customer_key,
    state order_state,
    attributes payload
);
CREATE INDEX customers_code_idx ON customers (code);
CREATE INDEX customers_cast_expr ON customers ((id::numeric));
CREATE TABLE orders (id numeric(16,2), customer_small integer, code text, ordered_on date);
CREATE TABLE events (id bigint, customer_id integer REFERENCES customers(id)) PARTITION BY RANGE (id);
CREATE TABLE events_p0 PARTITION OF events FOR VALUES FROM (0) TO (100);
CREATE TABLE "Quoted Table" ("Customer Id" bigint);

CREATE VIEW numeric_join AS
    SELECT c.id FROM customers c JOIN orders o ON c.id = o.id;
CREATE VIEW compatible_join AS
    SELECT c.id FROM customers c JOIN orders o ON c.id = o.customer_small;
CREATE VIEW text_join AS
    SELECT c.id FROM customers c JOIN orders o ON c.code = o.code;
CREATE VIEW temporal_join AS
    SELECT c.id FROM customers c JOIN orders o ON c.created_at = o.ordered_on;
CREATE VIEW domain_join AS
    SELECT c.id FROM customers c JOIN orders o ON c.domain_id = o.customer_small;
CREATE VIEW nested_join AS
    WITH x AS (SELECT t."Customer Id" AS id FROM cast_fixture."Quoted Table" t)
    SELECT c.id FROM customers c WHERE EXISTS (SELECT 1 FROM x JOIN orders o ON x.id = o.id WHERE x.id = c.id);
CREATE MATERIALIZED VIEW cast_view AS SELECT id::numeric AS promoted FROM customers WITH NO DATA;

CREATE FUNCTION find_numeric(p_id numeric) RETURNS bigint
LANGUAGE sql SET search_path TO cast_fixture, pg_catalog
AS $$ SELECT c.id FROM customers c WHERE c.id = $1 $$;

CREATE FUNCTION find_local(p_id numeric) RETURNS bigint
LANGUAGE plpgsql SET search_path TO cast_fixture, pg_catalog AS $$
DECLARE v_id numeric := p_id;
DECLARE result_id bigint;
BEGIN
    SELECT c.id INTO result_id FROM customers c WHERE c.id = v_id;
    RETURN result_id;
END $$;

CREATE FUNCTION find_cursor(p_id numeric) RETURNS bigint
LANGUAGE plpgsql SET search_path TO cast_fixture, pg_catalog AS $$
DECLARE c CURSOR (cursor_id numeric) FOR SELECT t.id FROM customers t WHERE t.id = cursor_id;
DECLARE result_id bigint;
BEGIN
    OPEN c(p_id);
    FETCH c INTO result_id;
    RETURN result_id;
END $$;

CREATE PROCEDURE dynamic_case(p_id numeric, statement text)
LANGUAGE plpgsql SET search_path TO cast_fixture, pg_catalog AS $$
BEGIN
    EXECUTE 'SELECT c.id FROM customers c WHERE c.id = $1' USING p_id;
    EXECUTE statement;
END $$;

CREATE FUNCTION inline_body(p_id numeric) RETURNS bigint
LANGUAGE sql RETURN (SELECT c.id FROM cast_fixture.customers c WHERE c.id = p_id);

INSERT INTO customers(id, code, created_at) SELECT i, i::text, timestamp '2026-01-01'
FROM generate_series(1,1000) g(i);
INSERT INTO orders VALUES (42,42,'42',date '2026-01-01');
ANALYZE customers;
ANALYZE orders;
RESET search_path;
