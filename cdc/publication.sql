-- What the platform captures (0002): the four tables of the product-database contract.
-- users.last_seen_at changes on every request and is left out with a column list
-- (PostgreSQL 15 or later); the key column must be in the list.
\set ON_ERROR_STOP on
drop publication if exists platform;
create publication platform for table
    accounts,
    users (user_id, account_id, email, full_name, role, created_at),
    plans,
    events;

-- Replica identity: every captured table has a primary key, so the default identity
-- (the key) is enough for UPDATE and DELETE records.
select c.relname, c.relreplident as replica_identity,
       (select string_agg(a.attname, ',' order by a.attnum)
          from pg_index i join pg_attribute a on a.attrelid = i.indrelid and a.attnum = any (i.indkey)
         where i.indrelid = c.oid and i.indisprimary) as primary_key
  from pg_class c
 where c.relname in ('accounts', 'users', 'plans', 'events') and c.relkind = 'r'
 order by 1;
select tablename, attnames from pg_publication_tables where pubname = 'platform' order by 1;
