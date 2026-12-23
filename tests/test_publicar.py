import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publicar  # noqa: E402

REMOTE = "https://example.invalid/pub.git"
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@x", GIT_COMMITTER_NAME="t",
           GIT_COMMITTER_EMAIL="t@x")


os.environ.update({k: v for k, v in ENV.items() if k.startswith("GIT_")})


def git(cwd, *a):
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, env=ENV)
    assert r.returncode == 0, r.stderr
    return r.stdout.decode().strip()


class Base(unittest.TestCase):
    files = {"README.md": "ola\n", "dashboard/a.py": "x = 1\n"}

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        t = Path(self.td.name)
        self.src, self.dest = t / "src", t / "dest"
        for d in (self.src, self.dest):
            d.mkdir()
            git(d, "init", "-q")
        git(self.dest, "remote", "add", "origin", REMOTE)
        self.write_allow(["README.md", "dashboard/*.py"], [])
        for k, v in self.files.items():
            self.put(k, v)
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "c")
        self.commit = git(self.src, "rev-parse", "HEAD")

    def put(self, rel, text):
        p = self.src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def write_allow(self, allow, deny):
        self.alp = Path(self.td.name) / "allow.json"
        self.alp.write_text(json.dumps({"allow": allow, "deny": deny}))
        self.al = publicar.load_allowlist(self.alp)

    def plan(self):
        return publicar.plan(self.src, self.dest, self.commit, self.al)

    def apply(self, **kw):
        args = dict(message="pub", expected_remote=REMOTE, confirm_digest=self.al["digest"],
                    confirm_commit=self.commit)
        args.update(kw)
        return publicar.apply(self.src, self.dest, self.commit, self.al, args["message"],
                              args["expected_remote"], args["confirm_digest"],
                              args["confirm_commit"])


class TestPlan(Base):
    files = {"README.md": "ola\n", "dashboard/a.py": "x = 1\n", ".env": "A=1\n",
             "tokens/t.txt": "z", "data.sqlite": "z", "other.txt": "z"}

    def test_forbidden_and_unlisted_refused(self):
        self.write_allow(["*"], [])
        p = self.plan()
        refused = {r["path"] for r in p["refused"]}
        self.assertTrue({".env", "tokens/t.txt", "data.sqlite"} <= refused)
        self.assertIn("README.md", p["allowed"])

    def test_not_in_allowlist(self):
        self.assertIn("other.txt", {r["path"] for r in self.plan()["refused"]})

    def test_deny_beats_allow(self):
        self.write_allow(["*"], ["dashboard/*"])
        p = self.plan()
        self.assertNotIn("dashboard/a.py", p["allowed"])

    def test_plan_writes_nothing(self):
        self.plan()
        self.assertEqual([p.name for p in self.dest.iterdir()], [".git"])

    def test_classify_traversal_abs_symlink(self):
        al = {"allow": ["*"], "deny": []}
        for rel in ("../x", "a/../../x", "/etc/x", "C:/x", "a\\b"):
            self.assertIsNotNone(publicar.classify(rel, "100644", al), rel)
        self.assertEqual(publicar.classify("a.txt", "120000", al), "link simbolico")

    def test_symlink_in_commit_refused(self):
        git(self.src, "update-index", "--add", "--cacheinfo", "120000,%s,link.md" %
            subprocess.run(["git", "-C", str(self.src), "hash-object", "-w", "--stdin"],
                           input=b"README.md", capture_output=True).stdout.decode().strip())
        git(self.src, "commit", "-qm", "l")
        self.commit = git(self.src, "rev-parse", "HEAD")
        self.write_allow(["*"], [])
        r = {x["path"]: x["reason"] for x in self.plan()["refused"]}
        self.assertEqual(r["link.md"], "link simbolico")


class TestSecrets(Base):
    def test_secret_blocks_all(self):
        self.files = None
        self.put("dashboard/b.py", "k = '" + "ghp_" + "a" * 30 + "'\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "s")
        self.commit = git(self.src, "rev-parse", "HEAD")
        p = self.plan()
        self.assertTrue(p["blocked"])
        self.assertEqual(p["secrets"][0]["path"], "dashboard/b.py")
        with self.assertRaises(publicar.PublishError):
            self.apply()
        self.assertFalse((self.dest / "README.md").exists())

    def test_patterns(self):
        for s in ("AKIA" + "A" * 16, "-----BEGIN RSA PRIVATE KEY-----",
                  "password = 'abcdefghijkl1'", "github_pat_" + "a" * 30, "sk-" + "a" * 30):
            self.assertTrue(publicar.scan_secrets(s.encode()), s)
        self.assertFalse(publicar.scan_secrets(b"password = x"))


class TestApply(Base):
    def test_copies_only_commit_not_working_tree(self):
        self.put("README.md", "SUJO nao commitado\n")
        self.put("novo.md", "nao rastreado\n")
        r = self.apply()
        self.assertTrue(r["committed"])
        self.assertEqual((self.dest / "README.md").read_text(), "ola\n")
        self.assertFalse((self.dest / "novo.md").exists())
        self.assertEqual(git(self.dest, "log", "-1", "--format=%s"), "pub")
        self.assertIn("push", r["suggested_push"])

    def test_dirty_clone_refused(self):
        (self.dest / "x.txt").write_text("sujo")
        with self.assertRaisesRegex(publicar.PublishError, "nao commitadas"):
            self.apply()

    def test_wrong_remote_and_digest(self):
        with self.assertRaisesRegex(publicar.PublishError, "remote"):
            self.apply(expected_remote="https://outro.invalid/x.git")
        with self.assertRaisesRegex(publicar.PublishError, "digest"):
            self.apply(confirm_digest="0" * 64)

    def test_no_push(self):
        calls = []
        orig = publicar.subprocess.run

        def spy(cmd, *a, **k):
            calls.append(cmd)
            return orig(cmd, *a, **k)
        publicar.subprocess.run = spy
        try:
            self.apply()
        finally:
            publicar.subprocess.run = orig
        self.assertFalse(any("push" in c for c in calls))

    def test_cli_plan_and_env_default(self):
        env = dict(ENV, **{publicar.ENV_ALLOWLIST: str(self.alp)})
        cli = str(Path(publicar.__file__))
        r = subprocess.run([sys.executable, "-I", "-B", cli, "plan", "--src", str(self.src),
                            "--dest", str(self.dest), "--commit", self.commit],
                           capture_output=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["allowlist_digest"], self.al["digest"])
        r = subprocess.run([sys.executable, "-I", "-B", cli, "apply", "--src", str(self.src),
                            "--dest", str(self.dest), "--commit", self.commit, "--message", "m",
                            "--expected-remote", REMOTE], capture_output=True, env=env)
        self.assertNotEqual(r.returncode, 0)


AL = {"allow": ["**/*", "*"], "deny": []}


class TestReview(Base):
    def commit_all(self):
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "n")
        self.commit = git(self.src, "rev-parse", "HEAD")

    def test_deny_case_trailing_83_git(self):
        for rel in (".ENV", "Tokens/x", "A.SQLITE", ".env.", ".env ", "x/.env. ", "ENV~1",
                    "PROGRA~1/x", ".GIT/config", "x/.git/config", "x/.Git"):
            self.assertIsNotNone(publicar.classify(rel, "100644", AL), rel)
        self.assertIsNone(publicar.classify("docs/a.md", "100644", AL))

    def test_windows_names_and_control(self):
        for rel in ("a.txt:ads", "CON", "con.txt", "x/NUL.md", "COM1", "lpt9.x", "a/./b",
                    "a//b", "a\x01b", "a/b.", "x/."):
            self.assertIsNotNone(publicar.classify(rel, "100644", AL), repr(rel))

    def test_glob_segments(self):
        al = {"allow": ["dashboard/*.py", "README.md", "*.md", "src/**/*.js"], "deny": []}
        c = lambda r: publicar.classify(r, "100644", al)
        self.assertIsNone(c("dashboard/a.py"))
        self.assertIsNotNone(c("dashboard/sub/a.py"))
        self.assertIsNone(c("README.md"))
        self.assertIsNotNone(c("docs/README.md"))
        self.assertIsNotNone(c("docs/x.md"))
        self.assertIsNone(c("x.md"))
        self.assertIsNone(c("src/a.js"))
        self.assertIsNone(c("src/a/b/c.js"))
        self.assertIsNotNone(c("lib/src/a.js"))
        # allow sem '/' nunca libera diretorio pai
        self.assertIsNotNone(publicar.classify("README.md/x", "100644",
                                               {"allow": ["README.md"], "deny": []}))

    def test_secret_bypass_binary(self):
        self.assertIn("byte_nul", publicar.scan_secrets(b"a\0b"))
        self.assertIn("nao_utf8", publicar.scan_secrets(b"\xff\xfe\xfa"[:1] + b"\x80abc"))
        self.assertEqual(publicar.scan_secrets(b"\x89PNG\0\xff", "a.PNG"), [])
        tok = ("ghp_" + "a" * 30).encode("utf-16")
        self.assertIn("github_token", publicar.scan_secrets(tok, "a.txt"))
        self.assertTrue(publicar.scan_secrets(b"x", "k.pem"))

    def test_new_patterns(self):
        for s in ("gho_" + "a" * 25, "ghs_" + "a" * 25, "ghu_" + "a" * 25, "ghr_" + "a" * 25,
                  "xoxb-" + "1" * 12, "xoxp-" + "1" * 12, "AIza" + "a" * 35,
                  "eyJhbGciOi.eyJzdWIiOi.abc_-", "-----BEGIN PRIVATE KEY-----"):
            self.assertTrue(publicar.scan_secrets(s.encode(), "a.txt"), s)

    def test_binary_blocks_publication(self):
        (self.src / "dashboard").mkdir(exist_ok=True)
        (self.src / "dashboard/b.py").write_bytes(b"a\0b")
        self.commit_all()
        self.assertTrue(self.plan()["blocked"])

    def test_hooks_identity_not_leaked(self):
        marker = Path(self.td.name) / "hook-ran"
        hook = self.dest / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\ntouch '%s'\nexit 1\n" % marker.as_posix())
        hook.chmod(0o755)
        self.apply()
        self.assertFalse(marker.exists())
        for f in ("%ae", "%ce"):
            self.assertEqual(git(self.dest, "log", "-1", "--format=" + f),
                             publicar.DEFAULT_AUTHOR[1])
        self.assertNotIn("t@x", git(self.dest, "log", "-1", "--format=%an %cn"))

    def test_author_override(self):
        publicar.apply(self.src, self.dest, self.commit, self.al, "m", REMOTE,
                       self.al["digest"], self.commit, author=("Dono", "d@x.invalid"))
        self.assertEqual(git(self.dest, "log", "-1", "--format=%ae"), "d@x.invalid")

    def test_push_url_checked(self):
        git(self.dest, "config", "remote.origin.pushurl", "https://outro.invalid/x.git")
        with self.assertRaisesRegex(publicar.PublishError, "push"):
            self.apply()

    def test_other_remote_pushurl_refused(self):
        git(self.dest, "remote", "add", "extra", REMOTE)
        git(self.dest, "config", "remote.extra.pushurl", "https://outro.invalid/x.git")
        with self.assertRaisesRegex(publicar.PublishError, "pushurl"):
            self.apply()

    def test_suggested_push_uses_url_and_branch(self):
        git(self.dest, "checkout", "-q", "-b", "meu-branch")
        r = self.apply()
        self.assertIn(REMOTE, r["suggested_push"])
        self.assertIn("meu-branch", r["suggested_push"])

    def test_literal_pathspecs(self):
        calls = []
        orig = publicar.subprocess.run
        publicar.subprocess.run = lambda cmd, *a, **k: (calls.append(cmd), orig(cmd, *a, **k))[1]
        try:
            self.apply()
        finally:
            publicar.subprocess.run = orig
        add = [c for c in calls if "add" in c][0]
        self.assertIn("--literal-pathspecs", add)
        commit = [c for c in calls if "commit" in c][0]
        self.assertIn("--no-verify", commit)
        self.assertIn("core.fsmonitor=false", commit)

    def test_commit_resolved_and_confirmed(self):
        short = self.commit[:8]
        self.assertEqual(publicar.plan(self.src, self.dest, short, self.al)["commit"], self.commit)
        with self.assertRaises(publicar.PublishError):
            publicar.plan(self.src, self.dest, "--output=x", self.al)
        with self.assertRaisesRegex(publicar.PublishError, "confirm-commit"):
            self.apply(confirm_commit=short)
        with self.assertRaisesRegex(publicar.PublishError, "confirm-commit"):
            self.apply(confirm_commit=None)
        self.assertEqual(self.apply()["commit"], self.commit)


SECRET = "pass" + "word = abcdefghijklmnop123\n"


class TestScanExceptions(Base):
    files = {"README.md": "ola\n", "dashboard/a.py": SECRET}

    def sha(self, text=SECRET):
        return publicar.hashlib.sha256(text.encode()).hexdigest()

    def allow_exc(self, exc, raw=None):
        self.alp = Path(self.td.name) / "allow.json"
        self.alp.write_text(json.dumps({"allow": ["README.md", "dashboard/*.py"], "deny": [],
                                        "scan_exceptions": exc}))
        self.al = publicar.load_allowlist(self.alp)

    def exc(self, **kw):
        e = {"path": "dashboard/a.py", "sha256": self.sha(), "kinds": ["assignment"]}
        e.update(kw)
        return e

    def test_blocked_without_exception(self):
        self.assertTrue(self.plan()["blocked"])

    def test_exception_unblocks_and_is_listed(self):
        self.allow_exc([self.exc()])
        p = self.plan()
        self.assertFalse(p["blocked"])
        self.assertEqual(p["exceptions_used"][0]["path"], "dashboard/a.py")
        self.assertEqual(p["exceptions_unused"], [])

    def test_hash_mismatch_blocks(self):
        self.allow_exc([self.exc(sha256="0" * 64)])
        p = self.plan()
        self.assertTrue(p["blocked"])
        self.assertEqual(p["exceptions_unused"][0]["reason"], "hash diferente")

    def test_file_change_blocks_again(self):
        self.allow_exc([self.exc()])
        self.put("dashboard/a.py", SECRET + "# x\n")
        git(self.src, "commit", "-qam", "m")
        self.commit = git(self.src, "rev-parse", "HEAD")
        self.assertTrue(self.plan()["blocked"])

    def test_new_kind_blocks(self):
        t = SECRET + "k = 'ghp_" + "a" * 30 + "'\n"
        self.put("dashboard/a.py", t)
        git(self.src, "commit", "-qam", "m")
        self.commit = git(self.src, "rev-parse", "HEAD")
        self.allow_exc([self.exc(sha256=self.sha(t))])
        p = self.plan()
        self.assertTrue(p["blocked"])
        self.assertIn("kind novo", p["exceptions_unused"][0]["reason"])

    def test_superset_kinds_ok(self):
        self.allow_exc([self.exc(kinds=["assignment", "jwt"])])
        self.assertFalse(self.plan()["blocked"])

    def test_exception_without_file_is_error(self):
        self.allow_exc([self.exc(path="nao/existe.py")])
        with self.assertRaisesRegex(publicar.PublishError, "sem arquivo"):
            self.plan()

    def test_path_casefold(self):
        self.allow_exc([self.exc(path="Dashboard/A.PY")])
        self.assertFalse(self.plan()["blocked"])

    def test_digest_changes_with_exception(self):
        d0 = self.al["digest"]
        self.allow_exc([self.exc()])
        d1 = self.al["digest"]
        self.allow_exc([self.exc(kinds=["assignment", "jwt"])])
        self.assertEqual(len({d0, d1, self.al["digest"]}), 3)

    def test_apply_requires_digest_and_publishes(self):
        self.allow_exc([self.exc()])
        with self.assertRaisesRegex(publicar.PublishError, "digest"):
            self.apply(confirm_digest="0" * 64)
        self.assertTrue(self.apply()["committed"])

    def test_apply_blocked_without_exception(self):
        with self.assertRaisesRegex(publicar.PublishError, "segredos"):
            self.apply()

    def test_repo_cannot_create_exception(self):
        self.put("publish-allowlist.json", json.dumps({"scan_exceptions": [self.exc()]}))
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "m")
        self.commit = git(self.src, "rev-parse", "HEAD")
        self.assertTrue(self.plan()["blocked"])

    def test_invalid_exceptions_rejected(self):
        for bad in ({"path": "a", "sha256": "xyz", "kinds": ["a"]},
                    {"path": "a", "sha256": "0" * 64, "kinds": []},
                    {"path": "../a", "sha256": "0" * 64, "kinds": ["a"]},
                    {"path": "a", "sha256": "0" * 64}):
            with self.assertRaises(publicar.PublishError):
                self.allow_exc([bad])
        with self.assertRaises(publicar.PublishError):
            self.allow_exc([self.exc(), self.exc(path="DASHBOARD/a.py")])

    def test_propose_prints_without_writing(self):
        before = self.alp.read_bytes()
        out = publicar.propose_exceptions(self.src, self.dest, self.commit, self.al)
        self.assertEqual(out, [self.exc()])
        self.assertEqual(self.alp.read_bytes(), before)

    def test_propose_cli(self):
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = publicar.main(["exceptions-propose", "--src", str(self.src), "--dest",
                                str(self.dest), "--commit", self.commit,
                                "--allowlist", str(self.alp)])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["scan_exceptions"], [self.exc()])


if __name__ == "__main__":
    unittest.main()
