"""Offline developer setup tests. Git repositories and submodule checkouts are real."""

from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


REPO = Path(__file__).resolve().parents[1]


def write(path, content, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    if executable:
        path.chmod(0o755)


def stub(path, body):
    write(path, "#!/usr/bin/env bash\nset -eu\n" + body + "\n", True)


class DeveloperSetup(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.base = Path(sandbox.name)
        self.root = self.base / "instance"
        self.repo = self.base / "checkout"
        self.log = self.base / "calls"
        self.log.touch()
        self.bin = self.base / "bin"
        self.env = {
            "HOME": str(self.base),
            "FERTILE_ROOT": str(self.root),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "CALLS": str(self.log),
            "TEST_BIN": str(self.bin),
        }
        for command in ("sudo", "apt-get", "curl"):
            stub(self.bin / command, 'echo "unexpected $0" >> "$CALLS"; exit 92')
        stub(self.bin / "dpkg-query", 'echo "install ok installed"')
        stub(self.bin / "df", 'echo "Filesystem"; echo "test 1048576 0 1048576 0% /"')

        vendor = self.init_repo("upstream")
        finance = self.init_repo("finance")
        self.git(finance, "submodule", "add", str(vendor), "vendor/nautilus_trader")
        version = next(
            row.split("=")[1] for row in (REPO / "deploy/toolchain.env").read_text().splitlines()
            if row.startswith("PYTHON_VERSION=")
        )
        write(finance / ".python-version", version + "\n")
        write(finance / "python/fertile_finance/research_runner.py", "# test controller\n")
        write(
            finance / "scripts/sync-toolchain.py",
            'import sys\nassert sys.argv[1:] == ["deploy/toolchain.env", "--check"]\n',
        )
        stub(
            finance / "scripts/bootstrap-research.sh",
            r"""
if [[ ${1:-} == --dry-run ]]; then echo "System packages: gcc"; exit; fi
echo research >> "$CALLS"
mkdir -p "$FINANCE_RESEARCH_TOOLCHAIN_ROOT"
echo 'export PATH="$FINANCE_RESEARCH_TOOLCHAIN_ROOT/cargo/bin:$TEST_BIN:$PATH"' \
  > "$FINANCE_RESEARCH_TOOLCHAIN_ROOT/env.sh"
""",
        )
        stub(
            finance / "scripts/build.sh",
            r"""
test -f "$FINANCE_TOOLCHAIN_ENV"
test -e finance/vendor/nautilus_trader/.git
echo wheel >> "$CALLS"
mkdir -p "$FINANCE_BUILD_ROOT/venv/bin"
ln -sf "$TEST_BIN/venv-python" "$FINANCE_BUILD_ROOT/venv/bin/python"
""",
        )
        self.commit(finance)
        origin = self.init_repo("origin")
        for name in ("finance", "web", "frontend"):
            child = finance if name == "finance" else self.init_repo(name)
            self.git(origin, "submodule", "add", str(child), name)
        self.commit(origin)
        self.git(self.base, "clone", str(origin), str(self.repo))
        for file in (
            "deploy/toolchain.env",
            "deploy/clients.sh",
            "deploy/supervisor-requirements.txt",
            "scripts/dev.sh",
            "scripts/dev-doctor.sh",
            "scripts/colab-tools.sh",
            "scripts/requirements-colab.in",
            "scripts/requirements-colab.txt",
            "scripts/runtime-root.sh",
            "scripts/bootstrap-box.sh",
            "scripts/check-toolchain.sh",
            "scripts/setup-supervisor.sh",
            "scripts/fertile",
        ):
            dst = self.repo / file
            dst.parent.mkdir(exist_ok=True)
            shutil.copy2(REPO / file, dst)
        pin = self.git(vendor, "rev-parse", "HEAD")
        toolchain = self.repo / "deploy/toolchain.env"
        with toolchain.open("a") as stream:
            stream.write(f"\nNAUTILUS_COMMIT={pin}\n")
        self.versions = dict(
            line.split("=", 1)
            for line in toolchain.read_text().splitlines()
            if line and not line.startswith("#")
        )
        stub(self.repo / "scripts/build-release.sh", 'printf "%s\\n" "$@" >> "$CALLS"')

    def git(self, cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, check=True, text=True, capture_output=True
        ).stdout.strip()

    def init_repo(self, name):
        repo = self.base / name
        repo.mkdir()
        self.git(repo, "init", "-q")
        write(repo / "source", name)
        self.commit(repo)
        return repo

    def commit(self, repo):
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "local fixture")

    def invoke(self, *args, rc=0, direct=False, **env):
        cmd = ["./scripts/dev.sh"] if direct else ["bash", "scripts/dev.sh"]
        result = subprocess.run(
            [*cmd, *args], cwd=self.repo, env=self.env | env, text=True, capture_output=True, timeout=20
        )
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assertNotIn("unexpected", self.log.read_text())
        return result.stdout + result.stderr

    def frontend_tools(self):
        v = self.versions
        tools = self.root / "tools"
        stub(tools / f"node-{v['NODE_VERSION']}/bin/node", f"echo v{v['NODE_VERSION']}")
        stub(
            tools / f"pnpm-{v['PNPM_VERSION']}/pnpm",
            f"""
if [[ $1 == --version ]]; then echo {v["PNPM_VERSION"]}; exit; fi
echo "pnpm $*" >> "$CALLS"
test "$PWD" = "$HOME/checkout/frontend"
mkdir -p node_modules/.bin
touch node_modules/.bin/vite
chmod +x node_modules/.bin/vite
""",
        )

    def colab_tools(self):
        tools = self.root / "tools/colab"
        v = self.versions
        stub(
            self.bin / "colab-python",
            f'if [[ $1 == --version ]]; then echo Python {v["PYTHON_VERSION"]}; exit; fi\n'
            + '[[ $* == "-IB - scripts/requirements-colab.txt" ]]',
        )
        stub(
            self.bin / "colab",
            f'[[ $HOME != "{self.base}" && -z ${{CALLS:-}} && $* == version ]]\n'
            + 'echo "Version: 0.8.1"',
        )
        stub(
            tools / f"uv-{v['UV_VERSION']}/uv",
            f'if [[ $1 == --version ]]; then echo uv {v["UV_VERSION"]}; exit; fi\n'
            + r"""
test "$UV_PYTHON_INSTALL_DIR" = "$FERTILE_ROOT/tools/colab/python"
case $1 in
  python)
    if [[ $2 == install ]]; then [[ $* == *"--no-bin"* ]]; exit; fi
    echo "$TEST_BIN/colab-python" ;;
  venv)
    mkdir -p "${!#}/bin"
    touch "${!#}/pyvenv.cfg"
    ln -s "$TEST_BIN/colab-python" "${!#}/bin/python3" ;;
  pip)
    echo "uv $*" >> "$CALLS"
    [[ $2 == sync && $* == *"--only-binary :all: --require-hashes --strict"* ]]
    [[ ${!#} == scripts/requirements-colab.txt ]]
    if [[ -n ${SYNC_STATUS:-} ]]; then exit "$SYNC_STATUS"; fi
    while [[ $1 != --python ]]; do shift; done
    [[ $2 == "$FERTILE_ROOT/tools/colab/cli-"*/bin/python3 ]]
    cp "$TEST_BIN/colab" "$(dirname "$2")/colab" ;;
  *) exit 91 ;;
esac
""",
        )
        rclone = tools / "rclone-1.76.0/rclone"
        stub(
            rclone,
            r"""
[[ $HOME == /dev/null && -z ${RCLONE_CONFIG:-} && $1 == --config && $2 == /dev/null ]]
shift 2
case "$*" in
  version) echo 'rclone v1.76.0' ;;
  'backend help drive') echo '### copyid' ;;
  *) exit 95 ;;
esac
""",
        )
        return rclone

    def native_tools(self, research=False):
        v = self.versions
        tools = self.root / "tools"
        if research:
            tools = tools / "research"
        llvm_root = self.root / "cache/finance/tools" if research else tools
        llvm = llvm_root / f"llvm-{v['LLVM_VERSION']}/bin"
        stub(llvm / "clang", f"echo clang version {v['LLVM_VERSION']}")
        stub(llvm / "ld.lld", f"echo LLD {v['LLVM_VERSION']}")
        stub(tools / "cargo/bin/rustc", f"echo rustc {v['RUST_VERSION']} '(test)'")
        stub(tools / "cargo/bin/rustup", 'echo "rustup $*" >> "$CALLS"')
        stub(
            tools / "cargo/bin/cargo",
            f"""
if [[ $1 == --version ]]; then echo cargo {v["RUST_VERSION"]}; exit; fi
echo "$PWD cargo $*" >> "$CALLS"
""",
        )
        stub(self.bin / "venv-python", "exit 0")
        stub(
            self.bin / "python3",
            f"""
if [[ $1 == --version ]]; then echo Python {v["PYTHON_VERSION"]}; exit; fi
exec "{sys.executable}" "$@"
""",
        )
        uv = tools / f"uv-{v['UV_VERSION']}/uv"
        stub(
            uv,
            f"if [[ $1 == --version ]]; then echo uv {v['UV_VERSION']}; exit; fi\n"
            + r"""
case $1 in
  python) echo "$TEST_BIN/python3" ;;
  venv)
    mkdir -p "${!#}/bin"
    ln -s "$TEST_BIN/venv-python" "${!#}/bin/python" ;;
  pip)
    for name in ruff pyright supervisord; do ln -sf "$TEST_BIN/venv-python" "$(dirname "$4")/$name"; done ;;
  sync)
    echo "uv $*" >> "$CALLS"
    test "$PWD" = "$HOME/checkout/finance"
    test "$UV_PROJECT_ENVIRONMENT" = "$FINANCE_BUILD_ROOT/venv"
    exit "${SYNC_STATUS:-0}" ;;
  *) exit 91 ;;
esac
""",
        )
        if research:
            (self.bin / "uv").symlink_to(uv)
            (tools / "bin").mkdir()
            (tools / "bin/python3").symlink_to(self.bin / "python3")
        else:
            for exe in ("rustfmt", "cargo-clippy"):
                stub(tools / "cargo/bin" / exe, "exit 0")
            postgres = tools / f"postgresql-{v['POSTGRES_VERSION']}/bin"
            for exe in ("pg_ctl", "initdb", "psql"):
                stub(postgres / exe, f"echo '{exe} (PostgreSQL) {v['POSTGRES_VERSION']}'")

    def test_doctor_is_read_only_and_reports_all_missing_tools(self):
        output = self.invoke("doctor", rc=1)
        for message in ("40 GiB", "rustc", "pg_ctl", "pnpm", "setup"):
            self.assertIn(message, output)
        self.assertFalse(self.root.exists())
        self.assertFalse((self.repo / "frontend/.git").exists())
        self.assertEqual(self.log.read_text(), "")
        self.invoke("doctor", "unknown", rc=2)
        self.invoke("setup", "unexpected", rc=2)
        self.invoke("setup", FERTILE_ROOT="/", rc=1)
        self.invoke("setup", FERTILE_ROOT="relative", rc=1)
        self.invoke("setup", FERTILE_ROOT=str(self.repo / "runtime"), rc=1)
        self.invoke("setup-finance", FINANCE_BUILD_ROOT=str(self.repo / "wheel"), rc=1)
        self.assertFalse((self.repo / "runtime").exists())
        self.invoke("build", rc=1)
        self.assertFalse(self.root.exists())

    def test_frontend_repeat_keeps_full_environment_and_developer_branch(self):
        self.frontend_tools()
        write(self.root / "env.sh", "exit 97\n")
        self.invoke("setup-frontend")
        frontend = self.repo / "frontend"
        self.git(frontend, "switch", "-c", "local-change")
        write(frontend / "source", "committed locally")
        self.commit(frontend)
        write(frontend / "source", "still editing")
        self.assertIn("保留当前检出", self.invoke("setup-frontend"))
        self.assertEqual(self.git(frontend, "branch", "--show-current"), "local-change")
        self.assertEqual((frontend / "source").read_text(), "still editing")
        self.assertEqual((self.root / "env.sh").read_text(), "exit 97\n")
        self.assertFalse((self.repo / "finance/.git").exists())
        self.assertFalse((self.repo / "web/.git").exists())
        self.assertFalse((self.root / "data").exists())
        self.assertEqual(self.log.read_text(), "pnpm install --frozen-lockfile\n" * 2)
        output = self.invoke("doctor", "frontend")
        for message in ("pg_ctl", "rustc", "40 GiB"):
            self.assertNotIn(message, output)
        stub(self.root / "bin/pnpm", "echo 0.1")
        self.assertIn("0.1", self.invoke("doctor", "frontend", rc=1))

    def test_doctor_handles_root_precedence_and_missing_system_packages(self):
        stub(self.bin / "dpkg-query", '[[ $3 != bison ]] && echo "install ok installed"')
        output = self.invoke("doctor", rc=1, FERTILE_ROOT="")
        self.assertIn(str(self.base / "fertile-dev"), output)
        self.assertIn("apt 补齐 bison", output)
        self.assertFalse((self.base / "fertile-dev").exists())
        box = self.base / "box"
        output = self.invoke("doctor", "frontend", rc=1, FERTILE_ROOT="", FERTILE_BOX_HOME=str(box))
        self.assertIn(str(box / "fertile"), output)
        self.assertNotIn("bison", output)
        self.assertFalse(box.exists())
        self.assertIn(str(self.root), self.invoke("doctor", "frontend", rc=1, FERTILE_BOX_HOME=str(box)))

    def test_colab_doctor_without_install_is_read_only_and_separate(self):
        output = self.invoke("doctor", "colab", rc=1)
        for message in ("finance", "google-colab-cli", "rclone", "colab-env.sh", "setup-colab"):
            self.assertIn(message, output)
        for message in ("40 GiB", "rustc", "pg_ctl", "pnpm", "Nautilus", "sudo"):
            self.assertNotIn(message, output)
        self.assertFalse(self.root.exists())
        self.assertFalse((self.repo / "finance/.git").exists())
        self.invoke("setup-colab", "unexpected", rc=2)
        self.invoke("doctor", "colab", "extra", rc=2)
        write(self.root / "dev-env.sh", "exit 98\n")
        self.assertIn("缺少 colab-env.sh", self.invoke("doctor", "colab", rc=1))
        self.assertEqual(self.log.read_text(), "")

    def test_colab_setup_is_isolated_and_checks_cli_and_drive_offline(self):
        rclone = self.colab_tools()
        self.env.update(RCLONE_CONFIG="/invalid", FINANCE_BUILD_ROOT=str(self.repo))
        for name in ("env.sh", "finance-env.sh", "dev-env.sh"):
            write(self.root / name, "exit 99\n")
        self.invoke("setup-colab")
        activation = self.root / "colab-env.sh"
        original = activation.read_text()
        self.invoke("setup-colab")
        self.assertEqual(activation.read_text(), original)
        self.assertEqual(self.log.read_text().count("uv pip sync"), 2)
        for name in ("env.sh", "finance-env.sh", "dev-env.sh"):
            self.assertEqual((self.root / name).read_text(), "exit 99\n")
        for name in ("finance/vendor/nautilus_trader", "frontend", "web"):
            self.assertFalse((self.repo / name / ".git").exists())
        for name in ("data", "current", "cache/finance", "tools/supervisor"):
            self.assertFalse((self.root / name).exists())
        subprocess.run(
            ["bash", "-euc", r"""
source "$FERTILE_ROOT/colab-env.sh"
for name in colab rclone python3; do
  [[ $(command -v "$name") == "$FERTILE_ROOT/tools/colab/"* ]]
done
"""],
            env=self.env,
            check=True,
        )
        calls = self.log.read_text()
        self.assertIn("copyid", self.invoke("doctor", "colab"))
        activation.write_text("exit 97\n")
        self.assertIn("colab-env.sh", self.invoke("doctor", "colab", rc=1))
        self.invoke("setup-colab", rc=37, SYNC_STATUS="37")
        self.assertEqual(activation.read_text(), "exit 97\n")
        activation.write_text(original)
        cli = next(self.root.glob("tools/colab/cli-*/bin/colab"))
        stub(cli, "echo 'Version: 0.8.10'")
        self.assertIn("google-colab-cli", self.invoke("doctor", "colab", rc=1))
        self.invoke("setup-colab")
        self.assertIn("--reinstall", self.log.read_text())
        self.invoke("doctor", "colab")
        stub(rclone, "echo 'rclone v1.76.0'")
        self.assertIn("copyid", self.invoke("doctor", "colab", rc=1))
        self.assertEqual(self.log.read_text().count("uv pip sync"), calls.count("uv pip sync") + 2)

    def test_colab_rejects_old_checkout_and_bad_download_before_activation(self):
        self.git(self.repo, "submodule", "update", "--init", "finance")
        finance = self.repo / "finance"
        self.git(finance, "switch", "-c", "local-research")
        version = finance / ".python-version"
        version.write_text("3.11\n")
        self.assertIn("research_runner.py", self.invoke("setup-colab", rc=1))
        self.assertEqual(self.git(finance, "branch", "--show-current"), "local-research")
        self.assertEqual(version.read_text(), "3.11\n")
        version.write_text(self.versions["PYTHON_VERSION"] + "\n")
        stub(self.bin / "curl", 'echo corrupt > "${!#}"')
        self.assertIn("校验失败", self.invoke("setup-colab", rc=1))
        self.assertFalse((self.root / "colab-env.sh").exists())
        self.assertFalse(list(self.root.glob("tools/colab/uv-*/uv")))

    def test_colab_never_syncs_a_redirected_venv(self):
        self.colab_tools()
        self.invoke("setup-colab")
        venv = next(self.root.glob("tools/colab/cli-*"))
        other = self.base / "another-project"
        venv.rename(other)
        venv.symlink_to(other, target_is_directory=True)
        before = self.log.read_text()
        self.assertIn("符号链接", self.invoke("doctor", "colab", rc=1))
        self.assertIn("符号链接", self.invoke("setup-colab", rc=1))
        self.assertEqual(self.log.read_text(), before)

    def test_research_install_and_failed_sync_preserve_activation(self):
        self.native_tools(research=True)
        self.invoke("setup-finance")
        self.invoke("doctor", "finance")
        self.assertFalse((self.repo / "frontend/.git").exists())
        self.assertFalse((self.repo / "web/.git").exists())
        self.assertFalse((self.root / "tools/supervisor").exists())
        calls = self.log.read_text()
        self.assertIn("research\n", calls)
        self.assertIn("finance cargo fetch --locked", calls)
        self.assertIn("wheel\nuv sync --locked --only-group research --inexact", calls)
        activation = self.root / "finance-env.sh"
        activation.write_text("# existing setup\n")
        self.invoke("setup-finance", rc=37, SYNC_STATUS="37")
        self.assertEqual(activation.read_text(), "# existing setup\n")
        self.assertEqual(self.log.read_text().count("research\n"), 1)

    def test_full_setup_reuses_toolchain_and_keeps_build_explicit(self):
        self.frontend_tools()
        self.native_tools()
        self.invoke("setup")
        stub(self.bin / "java", "echo 'openjdk version \"17.0.1\"' >&2")
        stub(self.bin / "javac", 'echo "javac 11.0.1"')
        output = self.invoke("doctor")
        self.assertIn("请检查 javac", output)
        self.assertNotIn("请检查 java\n", output)
        self.invoke("doctor", "frontend")
        self.invoke("doctor", "finance")
        self.invoke("setup-finance")
        self.assertFalse((self.root / "tools/colab").exists())
        self.assertFalse((self.root / "colab-env.sh").exists())
        calls = self.log.read_text()
        self.assertNotIn("research\n", calls)
        for expected in (
            "rustup component add rustfmt clippy",
            "web cargo fetch --locked",
            "finance cargo fetch --locked",
            "pnpm install --frozen-lockfile",
        ):
            self.assertIn(expected, calls)
        self.assertFalse((self.root / "current").exists())
        self.assertFalse((self.root / "data/postgres").exists())
        subprocess.run(
            [
                "bash",
                "-euc",
                r"""
source "$FERTILE_ROOT/dev-env.sh"
test -x "$FERTILE_FINANCE_CHECK_PYTHON"
test "$(command -v ruff)" = "$FERTILE_ROOT/tools/checks-all/bin/ruff"
""",
            ],
            cwd=self.repo,
            env=self.env,
            check=True,
        )
        self.invoke("build", "--ref", "HEAD", "--stage-only")
        self.assertTrue(self.log.read_text().endswith("--ref\nHEAD\n--stage-only\n"))

    def test_all_checks_are_native_and_failed_groups_do_not_mask_later_checks(self):
        self.assertIn("请先初始化", self.invoke("check-web", rc=1))
        self.invoke("test", "other", rc=2)
        self.git(self.repo, "submodule", "update", "--init")
        for exe in ("pnpm", "ruff", "pyright", "cargo", "python"):
            stub(self.bin / exe, r"""
echo "${PWD##*/} ${0##*/} $*" >> "$CALLS"
if [[ $PWD == */finance && ${0##*/} == cargo ]]; then
  test -d "$FERTILE_DATA_ROOT" && test -d "$FERTILE_RESEARCH_ROOT"
  echo "$FERTILE_DATA_ROOT" > "$HOME/temporary"
fi
if [[ $PWD == */web && ${1:-} == clippy ]]; then test "$SQLX_OFFLINE" = true; fi
if [[ ${FAIL_STEP:-} == "${0##*/} $1" ]]; then exit 13; fi
""")
        stub(self.repo / "scripts/contract-diff.sh", 'echo export >> "$CALLS"; exit "${DIFF_STATUS:-0}"')
        stub(self.repo / "tests/contract-drift.sh", 'echo drift >> "$CALLS"')
        out = self.invoke("test", direct=True, rc=1, FAIL_STEP="pnpm lint", DIFF_STATUS="2")
        for name in ("web", "finance", "frontend"):
            self.assertIn(f"{name} HEAD " + self.git(self.repo / name, "rev-parse", "HEAD"), out)
        calls = self.log.read_text()
        for command in ("frontend pnpm typecheck", "web cargo fmt", "web cargo clippy", "finance cargo build",
                        "finance cargo test", "finance python -B -m unittest", "finance pyright", "checkout python -B scripts/check_python_static.py"):
            self.assertIn(command, calls)
        self.assertTrue(calls.endswith("export\ndrift\n"))
        self.assertFalse(Path((self.base / "temporary").read_text().strip()).parent.exists())
        self.assertFalse(self.root.exists())
        self.log.write_text("")
        write(self.repo / "finance/scripts/check_python_static.py", "# static checks\n")
        self.invoke("check-all", direct=True)
        for command in ("frontend pnpm build", "finance python -B scripts/check_python_static.py types"):
            self.assertIn(command, self.log.read_text())
        self.invoke("test", direct=True, rc=1, FAIL_STEP="cargo test")
        self.assertTrue(self.log.read_text().endswith("export\ndrift\n"))

    def test_executable_dispatch_and_argument_boundaries(self):
        self.assertIn("setup-frontend", self.invoke(direct=True))
        self.colab_tools()
        self.invoke("setup-colab", direct=True)
        self.invoke("doctor", "colab", direct=True)
        self.frontend_tools()
        self.invoke("setup-frontend", direct=True)
        self.invoke("doctor", "frontend", direct=True)
        write(self.root / "env.sh", "\n")
        ref = "a; touch should-not-run"
        self.invoke("build", "--stage-only", "--ref", ref, direct=True)
        self.assertTrue(self.log.read_text().endswith(f"--stage-only\n--ref\n{ref}\n"))
        self.assertFalse((self.repo / "should-not-run").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
