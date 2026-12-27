import ast
import stat

from support import AWS_DIR, OfflineTestCase


REPO_MANIFEST = {
    "bootstrap-host.sh": "bootstrap-host.sh",
    "install-release.sh": "install-release.sh",
    "groceries.service": "groceries.service",
    "install-monitoring.sh": "install-monitoring.sh",
    "health-check.sh": "health-check.sh",
    "backup-db.sh": "backup-db.sh",
    "groceries-backup.service": "groceries-backup.service",
    "groceries-backup.timer": "groceries-backup.timer",
    "backup-storage.py": "backup/storage.py",
    "send-monitoring.py": "monitoring/send_monitoring.py",
}


class HostInstallTest(OfflineTestCase):
    def setUp(self):
        super().setUp()
        self.prepare = (AWS_DIR / "prepare-production.sh").read_text()
        self.monitor = (AWS_DIR / "install-monitoring.sh").read_text()
        self.backup = (AWS_DIR / "backup-db.sh").read_text()
        self.staged = self.paths.root / "staged"
        self.staged.mkdir()
        self.installed = self.paths.root / "installed"
        self.installed.mkdir()

    def stage_repo_files(self):
        uploads = self.prepare.split("for repo_file in", 1)[1].split("# Step 2b", 1)[0]
        result = self.run_allowed_command(
            ["bash", "-c", """
                set -eu
                script_dir=$1
                stage=$2
                upload_file() {
                    cat -- "$1" >"$stage/$2"
                }
                for repo_file in""" + uploads, "staging", AWS_DIR, self.staged],
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def run_install_block(self, commands, source):
        result = self.run_allowed_command(
            ["bash", "-c", """
                set -eu
                fail() { printf '%s\n' "$*" >&2; exit 1; }
                script_dir=$1
                work=$script_dir
                destination=$2
                install() {
                    [[ "$1 $2 $3 $4 $5" == "-o root -g root -m" ]] || exit 98
                    command install -m "$6" "$7" "$destination/${8##*/}"
                }
            """ + commands, "install", source, self.installed],
        )
        return result

    def test_exact_repository_payload_and_backup_install_order(self):
        self.stage_repo_files()
        self.assertEqual({p.name for p in self.staged.iterdir()}, set(REPO_MANIFEST))
        for remote, local in REPO_MANIFEST.items():
            self.assertEqual((self.staged / remote).read_bytes(), (AWS_DIR / local).read_bytes())
        backup_installs = "\n".join(
            line for line in self.prepare.splitlines()
            if line.startswith("install ") and line.rsplit(" ", 1)[-1] in {
                "/usr/local/libexec/groceries/backup-storage.py", "/usr/local/libexec/groceries/backup-db",
            }
        )
        installs = backup_installs.splitlines()
        self.assertEqual(len(installs), 2)
        self.assertTrue(installs[0].endswith("/backup-storage.py"))
        self.assertTrue(installs[1].endswith("/backup-db"))
        self.assertLess(self.prepare.index(installs[1]), self.prepare.index("/backup-db check"))
        self.assertIn("systemctl enable --now groceries-backup.timer", self.prepare)
        self.assertIn("systemctl disable --now groceries-backup.timer", self.prepare)
        result = self.run_install_block(backup_installs, self.staged)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_installed("backup-storage.py", "backup/storage.py", 0o644)
        self.assert_installed("backup-db", "backup-db.sh", 0o755)

    def test_monitoring_installs_checked_out_and_staged_siblings(self):
        self.stage_repo_files()
        resolve = self.monitor.split('pwd)\n', 1)[1].split("export DEBIAN_FRONTEND", 1)[0]
        install_sender = next(line for line in self.monitor.splitlines()
                              if line.startswith("install ") and line.endswith("/send-monitoring.py"))
        for source in (AWS_DIR, self.staged):
            with self.subTest(source=source):
                result = self.run_install_block(resolve + install_sender, source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_installed("send-monitoring.py", "monitoring/send_monitoring.py", 0o644)
        (self.staged / "send-monitoring.py").unlink()
        result = self.run_install_block(resolve + install_sender, self.staged)
        self.assertEqual(result.returncode, 1)
        self.assertIn("send-monitoring.py", result.stderr)

    def test_backup_wrapper_resolves_the_installed_or_checkout_companion(self):
        self.stage_repo_files()
        resolve = self.backup.split("script_dir=$(", 1)[1].split("state_dir=", 1)[0].split("pwd)\n", 1)[1]
        for source, program in (
            (AWS_DIR, AWS_DIR / "backup/storage.py"),
            (self.staged, self.staged / "backup-storage.py"),
        ):
            with self.subTest(source=source):
                result = self.run_install_block(resolve + 'printf "%s\\n" "$storage_program"', source)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(program))
        (self.staged / "backup-storage.py").unlink()
        result = self.run_install_block(resolve, self.staged)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Missing Groceries backup storage program", result.stderr)

    def assert_installed(self, installed, source, mode):
        path = self.installed / installed
        self.assertEqual(path.read_bytes(), (AWS_DIR / source).read_bytes())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_host_interpreters_private_state_and_standalone_imports(self):
        self.assertIn('/usr/bin/python3 -I "$storage_program" "$@"', self.backup)
        self.assertIn('backup/storage.py', self.backup)
        self.assertIn('backup-storage.py', self.backup)
        self.assertNotIn("<<'PYTHON'", self.backup)
        self.assertNotIn("<<'PYTHON'", self.monitor)
        self.assertIn("ExecStart=/usr/bin/python3 -I /usr/local/libexec/groceries/send-monitoring.py $stack",
                      self.monitor)
        self.assertIn("ExecStart=/usr/local/libexec/groceries/health-check", self.monitor)
        self.assertIn("LoadCredential=aws:/etc/groceries/monitoring.credentials", self.monitor)
        self.assertIn("StateDirectoryMode=0700", self.monitor)
        self.assertIn("ProtectSystem=strict", self.monitor)
        self.assertIn("ProtectHome=yes", self.monitor)
        self.assertIn('flock -x 9', self.backup)
        allowed = {
            "base64", "datetime", "hashlib", "json", "os", "pathlib", "re", "secrets", "subprocess",
            "sys", "time", "boto3", "botocore",
        }
        for source in ("backup/storage.py", "monitoring/send_monitoring.py"):
            with self.subTest(source=source):
                for node in ast.walk(ast.parse((AWS_DIR / source).read_text())):
                    if isinstance(node, ast.Import):
                        self.assertLessEqual({alias.name.split(".")[0] for alias in node.names}, allowed)
                    elif isinstance(node, ast.ImportFrom):
                        self.assertEqual(node.level, 0)
                        self.assertIn(node.module.split(".")[0], allowed)
