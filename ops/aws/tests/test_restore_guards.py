from support import AWS_DIR, OfflineTestCase


class RestoreGuardsTest(OfflineTestCase):
    def test_early_refusals(self):
        archive = self.paths.root / "inert.dump"
        archive.write_bytes(b"inert fixture")
        symlink = self.paths.root / "linked.dump"
        symlink.symlink_to(archive)
        empty = self.paths.root / "empty.dump"
        empty.touch()
        digest = "a" * 64
        staging = "groceries_staging_rehearsal_test"
        for args, active_unit, message in (
            ([], "", "Usage:"),
            (["--production", staging, archive, digest], "", "requires the groceries database"),
            (["groceries", archive, digest], "", "must have a groceries_staging_rehearsal_"),
            ([staging, archive, "invalid"], "", "Expected a lowercase SHA-256 digest"),
            ([staging, symlink, digest], "", "Expected a regular, nonempty archive"),
            ([staging, empty, digest], "", "Expected a regular, nonempty archive"),
            ([staging, archive, digest], "", "Run as the groceries Unix account"),
            *(
                (["--production", "groceries", archive, digest], unit, f"Confirm {unit} is inactive")
                for unit in ("groceries.service", "groceries-backup.timer", "groceries-backup.service")
            ),
        ):
            with self.subTest(args=args, active_unit=active_unit):
                # Fake host commands. Even if a refusal regresses, mktemp cannot start a restore.
                result = self.run_allowed_command(
                    ["bash", "-c", """
                        systemctl() {
                            [[ "$1 $2 $3" == "show --property=ActiveState --value" ]] || exit 98
                            if [[ "$4" == "$ACTIVE_UNIT" ]]; then
                                printf '%s\n' active
                            else
                                printf '%s\n' inactive
                            fi
                        }
                        id() { printf '%s\n' synthetic-user; }
                        mktemp() { exit 99; }
                        PATH="$EMPTY_PATH"
                        source "$@"
                    """, "restore", AWS_DIR / "restore-db.sh", *args],
                    extra_env={"ACTIVE_UNIT": active_unit, "EMPTY_PATH": str(self.paths.root)},
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message, result.stderr)

    def test_static_database_and_archive_contract(self):
        script = (AWS_DIR / "restore-db.sh").read_text()
        for required in (
            'pg_bin=/usr/lib/postgresql/17/bin',
            'cp -- "$archive" "$work_dir/archive"',
            'checksum=$(sha256sum < "$work_dir/archive")',
            '"${checksum%% *}" == "$expected_digest"',
            '"$pg_bin/pg_restore" --format=custom --list "$work_dir/archive"',
            '--use-list="$work_dir/restore.toc" --file="$work_dir/restore.sql" "$work_dir/archive"',
            '"$pg_bin/psql" --no-psqlrc --no-password --quiet --set=ON_ERROR_STOP=1',
            '--host=/var/run/postgresql --port=5432 --username=groceries --dbname="$database"',
            '--set="production=$production" --single-transaction --file=- --file="$work_dir/restore.sql"',
            "SET LOCAL groceries.production_restore = :'production'",
            "server_version_num')::integer NOT BETWEEN 170000 AND 179999",
            "production AND current_setting('listen_addresses') <> 'localhost'",
            "cluster_name') <> 'groceries_restore_rehearsal'",
            "listen_addresses') <> ''",
            "inet_server_addr() IS NOT NULL",
            "pg_try_advisory_xact_lock(901703)",
            "datdba = current_user::regrole",
            "NOT production OR (datname = 'groceries' AND datconnlimit = 1)",
            "grantee = 0 AND privilege_type = 'CONNECT'",
            "pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()",
            "pg_namespace WHERE nspname NOT IN",
            "object.refobjid = 'public'::regnamespace",
            "pg_largeobject_metadata",
            "pg_foreign_server",
            "pg_event_trigger",
            "pg_publication",
        ):
            self.assertIn(required, script)
        self.assertLess(script.index("sha256sum"), script.index('"$pg_bin/pg_restore"'))
        self.assertLess(script.index('--file="$work_dir/restore.sql"'), script.index('"$pg_bin/psql"'))
