# PostgreSQL Scripts

SQL scripts for PostgreSQL diagnostics, performance tuning, maintenance, and monitoring.

Browse the numbered folders by topic. Review each script and test it in a non-production environment before use; permissions and PostgreSQL version requirements may vary.

Folder `45_aurora_postgresql_oom_log_forensics` is a Python tool rather than SQL: upload Aurora PostgreSQL log files and it reports each out-of-memory incident, the victim session, the protocol phase it died in (parse/bind/execute) and what to do about it. See its [README](45_aurora_postgresql_oom_log_forensics/README.md).

See [LICENSE](LICENSE) for usage terms.
