"""Unified unittest suite for gemini2all (ssh-tunnel + zcode-orchestrator + secret scan).

Run from the repository root:
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import argparse

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "ssh-tunnel"))
sys.path.insert(0, str(REPO_ROOT / "zcode-orchestrator"))
sys.path.insert(0, str(REPO_ROOT / "session-sync"))

tunnel = importlib.import_module("tunnel")
bootstrap = importlib.import_module("bootstrap")
zcode_runner = importlib.import_module("zcode_runner")
deploy = importlib.import_module("deploy")
gdrive_client = importlib.import_module("gdrive_client")
session_sync = importlib.import_module("sync")

# Assembled at runtime so the banned fragments themselves never appear verbatim in this file.
BANNED_FRAGMENTS = ["".join(parts) for parts in (
    ("7f36", "59dae4"),
    ("0369", "cda34d"),
    ("pusn", "LypO"),
    ("U3Wv", "A6Ar"),
    ("jt_A", "59F"),
    ("DDJg", "GIg"),
)]


def run_silently(func, *args, **kwargs):
    """Call a command handler with its stdout/stderr captured."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = func(*args, **kwargs)
    return rc, out.getvalue(), err.getvalue()


class TunnelParseTests(unittest.TestCase):
    def test_jump_token_with_colon_and_custom_port(self):
        spec = tunnel.parse_ssh_command(
            "ssh -J dev:TOKEN123@jump.example.com:12345 -p 36000 dev@host.example.com"
        )
        self.assertEqual(spec.jump, "dev:TOKEN123@jump.example.com:12345")
        self.assertEqual((spec.user, spec.host, spec.port), ("dev", "host.example.com", 36000))

    def test_markdown_escapes_are_unescaped(self):
        spec = tunnel.parse_ssh_command(
            r"ssh -J dev:TOKEN\@jump.example.com:12345 dev\@my\_host.example.com"
        )
        self.assertEqual(spec.jump, "dev:TOKEN@jump.example.com:12345")
        self.assertEqual((spec.user, spec.host, spec.port), ("dev", "my_host.example.com", 22))

    def test_destination_port_wins_when_no_p(self):
        spec = tunnel.parse_ssh_command("ssh -J u@jump.example.com dev@host.example.com:36000")
        self.assertEqual(spec.port, 36000)

    def test_identity_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "id_test"
            key.write_text("key", encoding="utf-8")
            spec = tunnel.parse_ssh_command(f"ssh -i {key} -J u@jump.example.com dev@host.example.com")
            self.assertEqual(spec.identity, str(key.resolve()))

    def test_rejects_non_ssh_and_extra_commands(self):
        with self.assertRaises(ValueError):
            tunnel.parse_ssh_command("scp file dev@host.example.com:/tmp/")
        with self.assertRaises(ValueError):
            tunnel.parse_ssh_command("ssh dev@host.example.com ls -la")
        with self.assertRaises(ValueError):
            tunnel.parse_ssh_command("ssh -J u@jump.example.com")


class TunnelArgvTests(unittest.TestCase):
    def test_custom_ports(self):
        spec = tunnel.SshSpec(user="dev", host="host.example.com", port=36000,
                              jump="dev:TOKEN@jump.example.com:12345")
        with mock.patch.object(tunnel.Path, "home", return_value=Path("Z:/nonexistent-home")):
            argv = tunnel.build_tunnel_argv(spec, local_port=22001, proxy_port=7890, remote_proxy_port=17890)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("-N", argv)
        self.assertIn("127.0.0.1:22001:127.0.0.1:36000", argv)
        self.assertIn("127.0.0.1:17890:127.0.0.1:7890", argv)
        self.assertIn("ExitOnForwardFailure=yes", argv)
        self.assertEqual(argv[-3:], ["-p", "36000", "dev@host.example.com"])
        jump_idx = argv.index("-J")
        self.assertEqual(argv[jump_idx + 1], spec.jump)

    def test_identity_added_when_present(self):
        spec = tunnel.SshSpec(user="dev", host="h.example.com", port=22, identity=str(Path("k").resolve()))
        argv = tunnel.build_tunnel_argv(spec)
        self.assertEqual(argv[argv.index("-i") + 1], spec.identity)
        self.assertIn("IdentitiesOnly=yes", argv)


class RunnerSecretTests(unittest.TestCase):
    def test_redact_secrets(self):
        providers = [
            {"id": "p1", "apiKey": "sk-PRIMARYKEY1234567890abcd"},
            {"id": "p2", "apiKey": "short"},
        ]
        text = "using sk-PRIMARYKEY1234567890abcd and short"
        out = zcode_runner.redact_secrets(text, providers)
        self.assertNotIn("sk-PRIMARYKEY1234567890abcd", out)
        self.assertIn("sk-PRI...abcd", out)
        self.assertIn("***", out)
        self.assertEqual(zcode_runner.redact_secrets("nothing", providers), "nothing")
        self.assertEqual(zcode_runner.redact_secrets("x", [{"id": "p"}]), "x")


class RunnerFailoverTests(unittest.TestCase):
    KW = ["429", "rate limit"]

    def test_timeout_does_not_failover(self):
        self.assertFalse(zcode_runner.should_failover(124, "", "Execution timed out after 600s", self.KW))

    def test_429_triggers_failover(self):
        self.assertTrue(zcode_runner.should_failover(1, "", "HTTP 429 rate limit exceeded", self.KW))

    def test_success_never_fails_over(self):
        self.assertFalse(zcode_runner.should_failover(0, "", "429 in leftover log", self.KW))

    def test_nonzero_without_response_fails_over(self):
        self.assertTrue(zcode_runner.should_failover(1, "crash", "boom", self.KW))
        self.assertTrue(zcode_runner.should_failover(1, "", "", self.KW))

    def test_nonzero_with_valid_response_does_not_fail_over(self):
        stdout = json.dumps({"response": "done"})
        self.assertFalse(zcode_runner.should_failover(1, stdout, "", self.KW))


class RunnerProviderConfigTests(unittest.TestCase):
    def test_build_personal_provider_config(self):
        providers = [
            {"id": "bigmodel-api-primary", "name": "Primary", "templateId": "bigmodel-api", "apiKey": "KEY_A"},
            {"id": "bigmodel-api-backup", "apiKey": "KEY_B"},
        ]
        cfg = zcode_runner.build_personal_provider_config(providers, "bigmodel-api-primary", "GLM-5.4", "high")
        self.assertEqual(cfg["schemaVersion"], 1)
        inner = cfg["config"]
        self.assertEqual(inner["providerOrder"], ["bigmodel-api-primary", "bigmodel-api-backup"])
        rules = inner["providerConfigRules"]["providerRules"]
        self.assertEqual([r["providerId"] for r in rules], ["bigmodel-api-primary", "bigmodel-api-backup"])
        self.assertEqual(rules[0]["providerName"], "Primary")
        self.assertEqual(rules[0]["config"]["access"]["apiKey"], "KEY_A")
        self.assertEqual(rules[0]["config"]["access"]["type"], "zhipu-coding-plan-api-key")
        self.assertEqual(rules[1]["templateId"], "bigmodel-api")
        self.assertEqual(rules[1]["providerName"], "bigmodel-api-backup")
        self.assertEqual(inner["defaultModelSelection"],
                         {"providerId": "bigmodel-api-primary", "modelId": "GLM-5.4",
                          "options": {"reasoningLevel": "high"}})

    def test_no_reasoning_level_omits_options(self):
        cfg = zcode_runner.build_personal_provider_config(
            [{"id": "only", "apiKey": "K"}], "only", "GLM-5.4", None)
        self.assertNotIn("options", cfg["config"]["defaultModelSelection"])


class RunnerToggleTests(unittest.TestCase):
    def _toggle(self, state, cwd):
        args = argparse.Namespace(state=state, cwd=cwd)
        return run_silently(zcode_runner.cmd_toggle, args)

    def test_on_status_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / ".glm-mode"
            rc, out, _ = self._toggle("status", tmp)
            self.assertEqual(rc, 0)
            self.assertIn("OFF", out)
            self.assertFalse(marker.exists())

            rc, out, _ = self._toggle("on", tmp)
            self.assertEqual(rc, 0)
            self.assertIn("[ON]", out)
            self.assertTrue(json.loads(marker.read_text(encoding="utf-8"))["enabled"])

            rc, out, _ = self._toggle("status", tmp)
            self.assertIn("ON", out)

            rc, out, _ = self._toggle("off", tmp)
            self.assertEqual(rc, 0)
            self.assertIn("[OFF]", out)
            self.assertFalse(marker.exists())

    def test_off_when_absent_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, _ = self._toggle("off", tmp)
            self.assertEqual(rc, 0)


class DeployConfigTests(unittest.TestCase):
    def test_missing_config_gives_hint_and_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = deploy.check_deploy_config(Path(tmp))
        self.assertNotEqual(rc, 0)
        self.assertIn("config.example.json", err.getvalue())
        self.assertIn("config.json", err.getvalue())

    def test_invalid_json_is_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.json").write_text("{not json", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = deploy.check_deploy_config(Path(tmp))
        self.assertNotEqual(rc, 0)
        self.assertIn("config.example.json", err.getvalue())

    def test_placeholder_key_warns_but_ships(self):
        cfg = json.loads((REPO_ROOT / "zcode-orchestrator" / "config.example.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = deploy.check_deploy_config(Path(tmp))
        self.assertEqual(rc, 0)
        self.assertIn("占位符", err.getvalue())

    def test_main_without_config_does_not_raise(self):
        self.assertFalse((REPO_ROOT / "zcode-orchestrator" / "config.json").exists(),
                         "仓库中不应存在 config.json")
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["deploy.py", "local"]), \
                mock.patch.object(deploy, "PROJECT_ROOT", REPO_ROOT / "zcode-orchestrator"), \
                contextlib.redirect_stderr(err):
            rc = deploy.main()
        self.assertEqual(rc, deploy.EXIT_CONFIG_NOT_READY)
        self.assertIn("config.example.json", err.getvalue())
        # Nothing may be deployed before the config check rejects the run.
        with mock.patch.object(deploy, "deploy_local") as local, \
                mock.patch.object(sys, "argv", ["deploy.py", "local"]), \
                mock.patch.object(deploy, "PROJECT_ROOT", REPO_ROOT / "zcode-orchestrator"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(deploy.main(), rc)
        local.assert_not_called()


class RepoSecurityTests(unittest.TestCase):
    SKIPPED_DIRS = {".git", "__pycache__"}

    def _repo_files(self):
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = sorted(d for d in dirnames if d not in self.SKIPPED_DIRS)
            for name in sorted(filenames):
                yield Path(dirpath) / name

    def test_config_json_absent_from_repo(self):
        offenders = [str(p.relative_to(REPO_ROOT)) for p in self._repo_files() if p.name == "config.json"]
        self.assertEqual(offenders, [], f"仓库中存在 config.json: {offenders}")

    def test_no_secret_fragments_anywhere(self):
        offenders = []
        for path in self._repo_files():
            blob = path.read_bytes()
            for frag in BANNED_FRAGMENTS:
                if frag.encode() in blob or frag.lower().encode() in blob.lower():
                    offenders.append((str(path.relative_to(REPO_ROOT)), frag[:2] + "***"))
        self.assertEqual(offenders, [], f"检测到疑似真实密钥片段: {offenders}")

    def test_gitignore_protects_secrets(self):
        text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in ("config.json", "**/config.json", ".env", ".glm-mode"):
            self.assertIn(pattern, text.splitlines())


class RunnerLiveProgressTests(unittest.TestCase):
    def test_format_rollout_turn_and_tool_summary(self):
        entry = {
            "durationMs": 6200,
            "response": {
                "toolCalls": [
                    {"toolName": "Read", "input": {"file_path": "/workspace/app/main.py"}},
                    {"toolName": "Bash", "input": {"command": "python -m unittest discover -s tests -v"}},
                ],
                "usage": {"inputTokens": 27800, "cacheReadTokens": 12000, "outputTokens": 322},
                "text": "正在检查现有测试并准备修复问题。",
            },
        }
        line, usage = zcode_runner.format_rollout_turn(entry, turn_idx=2, elapsed_sec=65, label="GLM-5.4")
        self.assertIn("[GLM-5.4 | 01:05] Turn #2 (6.2s)", line)
        self.assertIn("Read(main.py)", line)
        self.assertIn("Bash(python -m unittest", line)
        self.assertIn("in=27.8k(cache=12.0k) out=322", line)
        self.assertIn("正在检查现有测试", line)
        self.assertEqual(usage, {"input": 27800, "output": 322, "cache_read": 12000})

    def test_live_progress_watcher_tails_new_rollout_file(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            rollout_dir = Path(td)
            prog_file = Path(td) / "progress.log"
            # Existing old session should be ignored
            (rollout_dir / "model-io-sess_old.jsonl").write_text('{"durationMs":1000}\n', encoding="utf-8")

            watcher = zcode_runner.LiveProgressWatcher(
                model_label="GLM-5.4",
                provider_id="bigmodel-api-primary",
                rollout_dir=rollout_dir,
                progress_file=str(prog_file),
                poll_interval=0.05,
                stream=buf,
            )
            watcher._snapshot()
            watcher._emit("[GLM-5.4 | 00:00] 已派发任务 -> bigmodel-api-primary")

            new_file = rollout_dir / "model-io-sess_new123.jsonl"
            new_file.write_text(
                json.dumps(
                    {
                        "durationMs": 3100,
                        "response": {
                            "toolCalls": [{"toolName": "Edit", "input": {"file_path": "demo.py"}}],
                            "usage": {"inputTokens": 1500, "cacheReadTokens": 500, "outputTokens": 120},
                            "text": "已修改 demo.py",
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            watcher.poll_once()

            out = buf.getvalue()
            self.assertIn("sess_new123", out)
            self.assertIn("Turn #1 (3.1s)", out)
            self.assertIn("Edit(demo.py)", out)
            self.assertEqual(watcher.turns, 1)
            self.assertEqual(watcher.total_in, 1500)
            self.assertEqual(watcher.total_out, 120)
            self.assertIn("Edit(demo.py)", prog_file.read_text(encoding="utf-8"))

    def test_watch_subcommand_json(self):
        with tempfile.TemporaryDirectory() as td:
            zcode_home = Path(td)
            rollout_dir = zcode_home / "cli" / "rollout"
            rollout_dir.mkdir(parents=True)
            (rollout_dir / "model-io-sess_demo.jsonl").write_text(
                json.dumps(
                    {
                        "model": {"providerId": "bigmodel-api-primary", "modelId": "GLM-5.4"},
                        "durationMs": 2500,
                        "response": {
                            "toolCalls": [{"toolName": "Write", "input": {"file_path": "hello.py"}}],
                            "usage": {"inputTokens": 2000, "cacheReadTokens": 800, "outputTokens": 200},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            ns = zcode_runner.build_parser().parse_args(["watch", "--session", "sess_demo", "--json"])
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ZCODE_HOME": str(zcode_home)}), contextlib.redirect_stdout(buf):
                rc = zcode_runner.cmd_watch(ns)
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["sessionId"], "sess_demo")
            self.assertEqual(data["turns"], 1)
            self.assertEqual(data["total_usage"]["totalTokens"], 2200)


class RunnerFanoutTests(unittest.TestCase):
    def test_rotate_providers_balances_keys(self):
        provs = [{"id": "p1"}, {"id": "p2"}]
        self.assertEqual([p["id"] for p in zcode_runner.rotate_providers(provs, 0, True)], ["p1", "p2"])
        self.assertEqual([p["id"] for p in zcode_runner.rotate_providers(provs, 1, True)], ["p2", "p1"])
        self.assertEqual([p["id"] for p in zcode_runner.rotate_providers(provs, 2, True)], ["p1", "p2"])
        self.assertEqual([p["id"] for p in zcode_runner.rotate_providers(provs, 1, False)], ["p1", "p2"])

    def test_parse_fanout_tasks_inline_and_file(self):
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "tasks.json"
            tf.write_text(
                json.dumps([{"name": "from-file", "prompt": "inspect A", "mode": "plan"}]),
                encoding="utf-8",
            )
            tasks = zcode_runner.parse_fanout_tasks(
                tasks_file=str(tf),
                inline_tasks=["inline-b::inspect B", "inspect C"],
                default_cwd=td,
                default_mode="plan",
                default_reasoning="low",
                default_model="GLM-5.4",
                default_timeout=300,
            )
        self.assertEqual([t["name"] for t in tasks], ["from-file", "inline-b", "task-3"])
        self.assertEqual([t["prompt"] for t in tasks], ["inspect A", "inspect B", "inspect C"])

    def test_cmd_fanout_parallel_load_balance_and_out_dir(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "model": "GLM-5.4",
                        "reasoning_level": "low",
                        "default_mode": "plan",
                        "timeout_seconds": 120,
                        "providers": [
                            {"id": "p-primary", "apiKey": "FAKE_KEY_1111111111"},
                            {"id": "p-backup", "apiKey": "FAKE_KEY_2222222222"},
                        ],
                        "failover_error_keywords": ["429"],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = Path(td) / "reports"

            def fake_run_once(**kwargs):
                pid = kwargs["active_provider"]["id"]
                prompt = kwargs["prompt"]
                parsed = {
                    "sessionId": f"sess_{pid}",
                    "response": f"Summary for {prompt} via {pid}",
                    "usage": {
                        "modelRequestCount": 2,
                        "inputTokens": 1000,
                        "cacheReadTokens": 400,
                        "outputTokens": 100,
                        "totalTokens": 1100,
                    },
                }
                return 0, json.dumps(parsed), "", parsed

            ns = zcode_runner.build_parser().parse_args(
                [
                    "--config", str(cfg_path),
                    "fanout",
                    "--cwd", td,
                    "--task", "core::survey core",
                    "--task", "tests::survey tests",
                    "--max-workers", "2",
                    "--out-dir", str(out_dir),
                    "--no-progress",
                    "--json",
                ]
            )
            buf = io.StringIO()
            with mock.patch.object(zcode_runner, "find_zcode_runtime", return_value={"kind": "binary", "cmd": ["zcode"]}), \
                 mock.patch.object(zcode_runner, "run_once", side_effect=fake_run_once), \
                 contextlib.redirect_stdout(buf):
                rc = zcode_runner.cmd_fanout(ns)

            self.assertEqual(rc, 0)
            summary = json.loads(buf.getvalue())
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["succeeded"], 2)
            # Dual-key balancing should assign p-primary to worker 0 and p-backup to worker 1
            self.assertEqual(summary["results"][0]["provider"], "p-primary")
            self.assertEqual(summary["results"][1]["provider"], "p-backup")
            self.assertEqual(summary["total_usage"]["totalTokens"], 2200)
            self.assertEqual(summary["total_usage"]["modelRequestCount"], 4)
            self.assertTrue((out_dir / "summary.json").is_file())
            self.assertTrue((out_dir / "01_core.md").is_file())
            self.assertTrue((out_dir / "02_tests.md").is_file())

    def test_concurrent_watchers_claim_distinct_rollout_files(self):
        import threading

        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td)
            claimed: set[str] = set()
            lock = threading.Lock()
            buf1, buf2 = io.StringIO(), io.StringIO()
            w1 = zcode_runner.LiveProgressWatcher(
                "GLM-5.4", "p1", rollout_dir=rdir, stream=buf1,
                worker_tag="w1", prompt_hint="ALPHA_UNIQUE_PROMPT",
                claimed_files=claimed, claim_lock=lock,
            )
            w2 = zcode_runner.LiveProgressWatcher(
                "GLM-5.4", "p2", rollout_dir=rdir, stream=buf2,
                worker_tag="w2", prompt_hint="BETA_UNIQUE_PROMPT",
                claimed_files=claimed, claim_lock=lock,
            )
            w1._snapshot()
            w2._snapshot()
            (rdir / "model-io-sess_alpha.jsonl").write_text(
                json.dumps({"durationMs": 1000, "request": {"body": {"messages": [{"content": "ALPHA_UNIQUE_PROMPT"}]}}, "response": {"toolCalls": [], "usage": {"inputTokens": 10, "outputTokens": 5}}}) + "\n",
                encoding="utf-8",
            )
            (rdir / "model-io-sess_beta.jsonl").write_text(
                json.dumps({"durationMs": 1000, "request": {"body": {"messages": [{"content": "BETA_UNIQUE_PROMPT"}]}}, "response": {"toolCalls": [], "usage": {"inputTokens": 20, "outputTokens": 6}}}) + "\n",
                encoding="utf-8",
            )
            w1.poll_once()
            w2.poll_once()
            self.assertEqual(w1.session_id, "sess_alpha")
            self.assertEqual(w2.session_id, "sess_beta")


class BootstrapUniversalTests(unittest.TestCase):
    def test_ephemeral_jump_detection(self):
        self.assertFalse(bootstrap.is_ephemeral_jump(""))
        self.assertFalse(bootstrap.is_ephemeral_jump("ops@bastion.example.com:22"))
        self.assertTrue(bootstrap.is_ephemeral_jump("user:TEMP_TOKEN@jump.example.com:2234"))
        self.assertTrue(bootstrap.is_ephemeral_jump("jt_SESSION_ID@jump.example.com:2234"))

    def test_remote_setup_script_has_noninteractive_proxy_and_pubkey(self):
        script = bootstrap.build_remote_setup_script("ssh-ed25519 AAAA_TEST_KEY demo@pc", 7897)
        self.assertIn("authorized_keys", script)
        self.assertIn("AAAA_TEST_KEY", script)
        self.assertIn("~/.curlrc", script)
        self.assertIn("~/.wgetrc", script)
        self.assertIn("~/.local-proxy.sh", script)
        self.assertIn("/etc/environment", script)
        self.assertIn("http://127.0.0.1:7897", script)

    def test_upsert_ssh_config_direct_and_tunnel_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "config"
            cfg_file.write_text("Host github.com\n    User git\n", encoding="utf-8")

            spec_direct = tunnel.parse_ssh_command("ssh -p 10021 root@gpu.example.com")
            blk1 = bootstrap.format_ssh_config_block(
                alias="my-gpu",
                spec=spec_direct,
                identity_file=Path.home() / ".ssh" / "id_ed25519",
                mode="direct",
                local_port=22222,
                local_proxy_port=7897,
                remote_proxy_port=7897,
            )
            bootstrap.upsert_ssh_config(cfg_file, "my-gpu", blk1)
            txt1 = cfg_file.read_text(encoding="utf-8")
            self.assertIn("Host github.com", txt1)
            self.assertIn("Host my-gpu", txt1)
            self.assertIn("RemoteForward 7897 127.0.0.1:7897", txt1)

            # Re-upserting same alias updates port cleanly without duplicating Host block
            blk2 = blk1.replace("Port 10021", "Port 10099")
            bootstrap.upsert_ssh_config(cfg_file, "my-gpu", blk2)
            txt2 = cfg_file.read_text(encoding="utf-8")
            self.assertEqual(txt2.count("Host my-gpu"), 1)
            self.assertIn("Port 10099", txt2)
            self.assertNotIn("Port 10021", txt2)

            # Tunnel mode block points to 127.0.0.1:22222
            spec_tun = tunnel.parse_ssh_command("ssh -J user:TOK@jump.example.com:2234 root@10.0.0.9")
            blk_tun = bootstrap.format_ssh_config_block(
                alias="dev-tun",
                spec=spec_tun,
                identity_file=Path.home() / ".ssh" / "id_ed25519",
                mode="tunnel",
                local_port=22222,
                local_proxy_port=7897,
                remote_proxy_port=7897,
            )
            self.assertIn("HostName 127.0.0.1", blk_tun)
            self.assertIn("Port 22222", blk_tun)

    def test_askpass_context_creates_and_cleans_up_helper(self):
        helper_path = None
        with bootstrap.AskPassContext("demo-secret") as env:
            self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "force")
            self.assertEqual(env["AGY_SSH_PASS"], "demo-secret")
            helper_path = Path(env["SSH_ASKPASS"])
            self.assertTrue(helper_path.is_file())
        self.assertFalse(helper_path.exists())


class SessionSyncCrossDeviceTests(unittest.TestCase):
    def _seed_surface_conv(
        self,
        gemini_root: Path,
        surface: str,
        cid: str,
        title: str,
        steps: int,
        workspace_uri: str,
        project_id: str = "",
    ) -> None:
        import sqlite3

        s_root = gemini_root / surface
        (s_root / "conversations").mkdir(parents=True, exist_ok=True)
        (s_root / "annotations").mkdir(parents=True, exist_ok=True)
        brain_c = s_root / "brain" / cid
        (brain_c / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)
        (brain_c / "browser_sandbox").mkdir(parents=True, exist_ok=True)

        # Conversation SQLite DB in WAL mode
        conv_db = s_root / "conversations" / f"{cid}.db"
        c = sqlite3.connect(str(conv_db))
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, payload TEXT)")
        for i in range(steps):
            c.execute("INSERT OR REPLACE INTO steps (idx, payload) VALUES (?, ?)", (i, f"step-{i}"))
        c.commit()
        c.close()

        # Brain user artifact + transcript + transient browser cache
        (brain_c / "plan.md").write_text(f"# Plan for {title}\nSteps={steps}\n", encoding="utf-8")
        (brain_c / ".system_generated" / "logs" / "transcript.jsonl").write_text('{"turn":1}\n', encoding="utf-8")
        (brain_c / "browser_sandbox" / "hud.txt").write_text("transient", encoding="utf-8")
        (s_root / "annotations" / f"{cid}.pbtxt").write_text(f'title: "{title}"\n', encoding="utf-8")

        if project_id:
            proj_dir = gemini_root / "config" / "projects"
            proj_dir.mkdir(parents=True, exist_ok=True)
            (proj_dir / f"{project_id}.json").write_text(
                json.dumps({"id": project_id, "name": "demo", "folderUri": workspace_uri}),
                encoding="utf-8",
            )

        sum_db = s_root / "conversation_summaries.db"
        sc = sqlite3.connect(str(sum_db))
        sc.executescript(session_sync.SUMMARY_TABLE_DDL)
        sc.execute(
            """INSERT OR REPLACE INTO conversation_summaries
               (conversation_id, title, preview, step_count, last_modified_time,
                workspace_uris, status, project_id, last_user_input_time, app_data_dir, raw_summary)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                cid,
                title,
                f"preview-{steps}",
                steps,
                f"2026-12-01 10:{steps:02d}:00+00:00",
                json.dumps([workspace_uri]),
                "CASCADE_RUN_STATUS_RUNNING",
                project_id,
                "2026-12-01 10:00:00+00:00",
                surface,
                b"\x08\x01rawproto",
            ),
        )
        sc.commit()
        sc.close()

    def test_bidirectional_cross_pc_sync_and_conflict_guard(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pc_a = base / "pc_a_gemini"
            pc_b = base / "pc_b_gemini"
            gdrive_dir = base / "fake_google_drive" / "AntigravitySessionSync"
            backend = gdrive_client.LocalFolderBackend(gdrive_dir)

            # Seed PC-A (both Desktop 2.0 and IDE) and PC-B (an independent local session)
            self._seed_surface_conv(
                pc_a,
                "antigravity",
                "conv-shared-1",
                "Shared Feature",
                steps=5,
                workspace_uri="file:///c%3A/Users/alice/projects/demo",
                project_id="proj-1",
            )
            self._seed_surface_conv(
                pc_a,
                "antigravity-ide",
                "conv-ide-1",
                "IDE Refactor",
                steps=3,
                workspace_uri="file:///c%3A/Users/alice/projects/demo",
            )
            self._seed_surface_conv(
                pc_b,
                "antigravity",
                "conv-only-b",
                "PC-B Local Chat",
                steps=4,
                workspace_uri="file:///c%3A/Users/bob/projects/other",
            )

            # 1. PC-A pushes to Google Drive
            with mock.patch.object(session_sync, "home_file_uri", return_value="file:///c%3A/Users/alice"):
                st1 = session_sync.do_push(backend, pc_a, ("antigravity", "antigravity-ide"))
                self.assertEqual(st1["pushed"], 2)
                # Second push with no changes is a 0-upload incremental no-op
                st2 = session_sync.do_push(backend, pc_a, ("antigravity", "antigravity-ide"))
                self.assertEqual(st2["pushed"], 0)
                self.assertEqual(st2["skipped"], 2)

            # 2. PC-B pulls from Google Drive (with automatic alice -> bob home URI remapping) & pushes its own session
            with mock.patch.object(session_sync, "home_file_uri", return_value="file:///c%3A/Users/bob"):
                pull_b = session_sync.do_pull(
                    backend, pc_b, ("antigravity", "antigravity-ide"), force_while_running=True
                )
                self.assertEqual(pull_b["pulled"], 2)
                push_b = session_sync.do_push(backend, pc_b, ("antigravity", "antigravity-ide"))
                self.assertEqual(push_b["pushed"], 1)  # conv-only-b uploaded!

            # Verify PC-B received artifacts, transient browser_sandbox excluded, status normalized to IDLE, and URI remapped!
            self.assertTrue((pc_b / "antigravity" / "brain" / "conv-shared-1" / "plan.md").is_file())
            self.assertFalse((pc_b / "antigravity" / "brain" / "conv-shared-1" / "browser_sandbox").exists())
            self.assertTrue((pc_b / "antigravity-ide" / "conversations" / "conv-ide-1.db").is_file())

            proj_b = (pc_b / "config" / "projects" / "proj-1.json").read_text(encoding="utf-8")
            self.assertIn("Users/bob/projects/demo", proj_b)

            conn_b = sqlite3.connect(str(pc_b / "antigravity" / "conversation_summaries.db"))
            row_b = conn_b.execute(
                "SELECT step_count, workspace_uris, status, raw_summary FROM conversation_summaries WHERE conversation_id='conv-shared-1'"
            ).fetchone()
            conn_b.close()
            self.assertEqual(row_b[0], 5)
            self.assertIn("Users/bob/projects/demo", row_b[1])
            self.assertEqual(row_b[2], "CASCADE_RUN_STATUS_IDLE")
            self.assertEqual(row_b[3], b"\x08\x01rawproto")

            # 3. PC-B continues conv-shared-1 to 12 steps and pushes; PC-A must NOT overwrite 12 with stale 5!
            self._seed_surface_conv(
                pc_b,
                "antigravity",
                "conv-shared-1",
                "Shared Feature",
                steps=12,
                workspace_uri="file:///c%3A/Users/bob/projects/demo",
                project_id="proj-1",
            )
            with mock.patch.object(session_sync, "home_file_uri", return_value="file:///c%3A/Users/bob"):
                self.assertEqual(session_sync.do_push(backend, pc_b, ("antigravity",))["pushed"], 1)

            with mock.patch.object(session_sync, "home_file_uri", return_value="file:///c%3A/Users/alice"):
                stale_push = session_sync.do_push(backend, pc_a, ("antigravity",))
                self.assertEqual(stale_push["pushed"], 0)
                self.assertEqual(stale_push["remote_ahead"], 1)
                catchup_pull = session_sync.do_pull(
                    backend, pc_a, ("antigravity",), force_while_running=True
                )
                self.assertEqual(catchup_pull["pulled"], 2)  # upgraded conv-shared-1 (12 steps) + conv-only-b!


class UpgradeRegressionTests(unittest.TestCase):
    def test_tunnel_pause_handles_eof_safely(self):
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        with mock.patch.object(sys, "stdin", fake_stdin), mock.patch("builtins.input", side_effect=EOFError):
            tunnel.pause("press enter")  # must not raise

    def test_bootstrap_container_reverse_tunnel_script(self):
        script = bootstrap.build_container_reverse_tunnel_script(
            pub_key="ssh-rsa AAAAB3Nza test@host",
            jump_user="alice",
            jump_internal_ip="10.7.100.13",
            reverse_port=23405,
            container_ssh_port=2222,
            proxy_port=7897,
            persist_dir="/private/xx",
        )
        self.assertIn("Port 2222", script)
        self.assertIn("ssh-rsa AAAAB3Nza test@host", script)
        self.assertIn("-R 23405:127.0.0.1:2222 alice@10.7.100.13", script)
        self.assertIn("/private/xx/.ssh_muxi/id_ed25519", script)
        self.assertIn("http://127.0.0.1:7897", script)

    def test_bootstrap_install_antigravity_skill(self):
        with tempfile.TemporaryDirectory() as td:
            dest = bootstrap.install_antigravity_skill(Path(td))
            self.assertTrue(dest.is_file())
            txt = dest.read_text(encoding="utf-8")
            self.assertIn("name: ssh-bootstrap", txt)
            self.assertIn("ContainerSSH", txt)

    def test_bootstrap_askpass_cmd_fallback_uses_delayed_expansion(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = bootstrap.AskPassContext("p&w%1^2|3")
            with mock.patch.object(Path, "is_file", return_value=False):
                helper = ctx._build_windows_helper(Path(td))
            self.assertEqual(helper.name, "askpass.cmd")
            body = helper.read_text(encoding="utf-8")
            self.assertIn("EnableDelayedExpansion", body)
            self.assertIn("!AGY_SSH_PASS!", body)

    def test_deploy_remote_script_has_conda_python_and_npmmirror_noproxy(self):
        src = (REPO_ROOT / "zcode-orchestrator" / "deploy.py").read_text(encoding="utf-8")
        self.assertIn("/root/miniconda3/bin/python3", src)
        self.assertIn("curl --noproxy '*'", src)
        self.assertIn("https://npmmirror.com/mirrors/node/", src)
        self.assertIn("def resolve_config_path", src)


class GlmSwarm2Tests(unittest.TestCase):
    def test_run_parser_supports_native_workflow_and_target(self):
        parser = zcode_runner.build_parser()
        args = parser.parse_args(
            [
                "run",
                "-p", "refactor module",
                "--workflow-mode", "alwaysOn",
                "--target", "all unit tests pass",
                "--target-replace",
                "--native-team",
            ]
        )
        self.assertEqual(args.workflow_mode, "alwaysOn")
        self.assertEqual(args.target, "all unit tests pass")
        self.assertTrue(args.target_replace)
        self.assertTrue(args.native_team)

    def test_run_once_passes_workflow_mode_target_and_devnull_stdin(self):
        captured = {}

        class FakeProc:
            returncode = 0

            def communicate(self, timeout=None):
                return json.dumps({"sessionId": "sess_1", "response": "OK", "usage": {"totalTokens": 10}}), ""

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            captured["stdin"] = kwargs.get("stdin")
            return FakeProc()

        provs = [{"id": "p1", "apiKey": "dummy-key"}]
        with mock.patch.object(zcode_runner.subprocess, "Popen", side_effect=fake_popen):
            rc, out, err, parsed = zcode_runner.run_once(
                runtime={"cmd": ["node", "zcode.cjs"], "builtin_cfg": None},
                providers=provs,
                active_provider=provs[0],
                prompt="hello",
                cwd=".",
                model="GLM-5.4",
                reasoning="low",
                mode="plan",
                attachments=[],
                resume=None,
                cont=False,
                timeout=30,
                workflow_mode="alwaysOn",
                target="pass checks",
                target_replace=True,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured["stdin"], zcode_runner.subprocess.DEVNULL)
        self.assertIn("--workflow-mode", captured["cmd"])
        self.assertIn("alwaysOn", captured["cmd"])
        self.assertIn("--target", captured["cmd"])
        self.assertIn("pass checks", captured["cmd"])
        self.assertIn("--target-replace", captured["cmd"])
        self.assertEqual(captured["env"].get("ZCODE_DYNAMIC_WORKFLOW_MODE"), "alwaysOn")

    def test_swarm_board_and_plan_overlap_waves(self):
        with tempfile.TemporaryDirectory() as td:
            board = zcode_runner.SwarmBoard(Path(td) / "board.md", goal="Build feature X", topology="full")
            board.post("Phase 1", "scout-1", "Found module A")
            board.post("Phase 1", "scout-2", "Found module B")
            txt = board.read_excerpt()
            self.assertIn("Build feature X", txt)
            self.assertIn("@scout-1", txt)
            self.assertIn("@scout-2", txt)

        raw_plan = (
            "Here is the plan:\n```json\n"
            '{"summary":"Split into 3 shards","verify_cmd":"pytest","shards":['
            '{"id":"coder-1","title":"A","owned_files":["src/a.py"],"instructions":"edit a"},'
            '{"id":"coder-2","title":"B","owned_files":["src/b.py"],"instructions":"edit b"},'
            '{"id":"coder-3","title":"A2","owned_files":["./src\\\\a.py"],"instructions":"polish a"}'
            "]}\n```"
        )
        plan = zcode_runner.parse_architect_plan(raw_plan, fallback_goal="fallback", max_shards=4)
        self.assertEqual(len(plan["shards"]), 3)
        self.assertEqual(plan["verify_cmd"], "pytest")
        overlaps = zcode_runner.detect_shard_file_overlaps(plan["shards"])
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0][:2], ("coder-1", "coder-3"))
        waves = zcode_runner.resolve_non_overlapping_waves(plan["shards"])
        # coder-1 & coder-2 run in parallel in wave 1; coder-3 runs in wave 2!
        self.assertEqual(len(waves), 2)
        self.assertEqual([s["id"] for s in waves[0]], ["coder-1", "coder-2"])
        self.assertEqual([s["id"] for s in waves[1]], ["coder-3"])

    def test_parse_review_verdict(self):
        v1 = zcode_runner.parse_review_verdict('```json\n{"verdict":"REQUEST_CHANGES","summary":"bug","blockers":["null check missing"],"target_shards":["coder-2"]}\n```')
        self.assertFalse(v1["approved"])
        self.assertEqual(v1["blockers"], ["null check missing"])
        self.assertEqual(v1["target_shards"], ["coder-2"])

        v2 = zcode_runner.parse_review_verdict('```json\n{"verdict":"APPROVE","summary":"all good","blockers":[]}\n```')
        self.assertTrue(v2["approved"])
        self.assertEqual(v2["verdict"], "APPROVE")

    def test_cmd_swarm_full_review_autofix_loop(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_file = td_path / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "model": "GLM-5.4",
                        "providers": [
                            {"id": "p-primary", "apiKey": "k1"},
                            {"id": "p-backup", "apiKey": "k2"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = td_path / "swarm_out"
            calls = []

            def fake_run_once(**kwargs):
                tag = kwargs.get("worker_tag", "")
                calls.append({"tag": tag, "provider": kwargs["active_provider"]["id"], "resume": kwargs.get("resume")})
                if "architect" in tag:
                    resp = '```json\n{"summary":"two files","verify_cmd":"","shards":[{"id":"coder-1","title":"A","owned_files":["a.py"],"instructions":"do a"},{"id":"coder-2","title":"B","owned_files":["b.py"],"instructions":"do b"}]}\n```'
                elif "reviewer-r1" in tag:
                    resp = '```json\n{"verdict":"REQUEST_CHANGES","summary":"fix edge case","blockers":["handle empty"],"target_shards":["coder-1"]}\n```'
                elif "reviewer-r2" in tag:
                    resp = '```json\n{"verdict":"APPROVE","summary":"clean now","blockers":[]}\n```'
                else:
                    resp = f"Done by {tag}"
                return (
                    0,
                    json.dumps({"sessionId": f"sess_{len(calls)}", "response": resp, "usage": {"modelRequestCount": 1, "totalTokens": 100}}),
                    "",
                    {"sessionId": f"sess_{len(calls)}", "response": resp, "usage": {"modelRequestCount": 1, "totalTokens": 100}},
                )

            parser = zcode_runner.build_parser()
            args = parser.parse_args(
                [
                    "--config", str(cfg_file),
                    "swarm",
                    "--cwd", str(td_path),
                    "--topology", "full",
                    "--workers", "2",
                    "--max-review-rounds", "2",
                    "--out-dir", str(out_dir),
                    "--no-progress",
                    "--json",
                    "-p", "Add feature A and B",
                ]
            )
            buf = io.StringIO()
            with (
                mock.patch.object(zcode_runner, "find_zcode_runtime", return_value={"kind": "node-cjs", "cmd": ["node", "zcode.cjs"], "builtin_cfg": None}),
                mock.patch.object(zcode_runner, "run_once", side_effect=fake_run_once),
                contextlib.redirect_stdout(buf),
            ):
                rc = zcode_runner.cmd_swarm(args)

            self.assertEqual(rc, 0)
            summary = json.loads(buf.getvalue())
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["verdict"]["verdict"], "APPROVE")
            # 2 scouts + 1 architect + 2 coders + 1 reviewer-r1 + 1 fixer-r1 + 1 reviewer-r2 = 8 agent runs
            self.assertEqual(summary["agent_runs"], 8)
            # Verify dual-key balancing was used across both providers!
            self.assertIn("p-primary", summary["provider_breakdown"])
            self.assertIn("p-backup", summary["provider_breakdown"])
            # Verify fixer-r1 resumed coder-1's sessionId!
            coder1_idx = next(i for i, c in enumerate(calls) if c["tag"] == "swarm:coder-1")
            fixer_call = next(c for c in calls if c["tag"] == "swarm:fixer-r1")
            self.assertEqual(fixer_call["resume"], f"sess_{coder1_idx + 1}")
            self.assertTrue((out_dir / "board.md").is_file())
            self.assertTrue((out_dir / "final_report.md").is_file())
            self.assertTrue((out_dir / "summary.json").is_file())


class GlmSwarm3DynamicTests(unittest.TestCase):
    def test_live_board_html_events_and_human_inbox(self):
        sys.path.insert(0, str(REPO_ROOT / "zcode-orchestrator"))
        import swarm_engine

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            board = swarm_engine.LiveSwarmBoard(out_dir=out_dir, goal="Optimize vLLM", topology="dynamic", cwd=td, enable_html=True)
            board.set_member("coordinator", role="Lead", state="working", mode="plan")
            board.set_member("kernel-dev", role="CUDA Expert", state="waiting", mode="yolo", worktree=True, deep=True)
            board.post("coordinator", "Spawning @kernel-dev", mentions=["kernel-dev"])
            board.record_usage("bigmodel-api-primary", {"modelRequestCount": 2, "inputTokens": 20000, "cacheReadTokens": 15000, "outputTokens": 500, "totalTokens": 20500})

            # Simulate human mid-flight interjection
            (out_dir / "human_inbox.md").write_text("Focus on FP8 path first!\n", encoding="utf-8")
            got = board.poll_human_inbox()
            self.assertEqual(got, "Focus on FP8 path first!")
            self.assertIsNone(board.poll_human_inbox())  # already consumed

            html_txt = (out_dir / "live_board.html").read_text(encoding="utf-8")
            self.assertIn("@kernel-dev", html_txt)
            self.assertIn("native-workflow", html_txt)
            self.assertIn("Focus on FP8 path first!", html_txt)
            self.assertIn("75%", html_txt)  # cache hit ratio
            events = [json.loads(l) for l in (out_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertTrue(any(e.get("type") == "post" and e["message"]["author"] == "human" for e in events))

    def test_dynamic_swarm_spawn_peer_mention_deep_workflow_and_finish(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_file = td_path / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "model": "GLM-5.4",
                        "providers": [
                            {"id": "p-primary", "apiKey": "k1"},
                            {"id": "p-backup", "apiKey": "k2"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = td_path / "swarm3_out"
            calls = []
            coord_turn = {"n": 0}
            dev_turn = {"n": 0}

            def fake_run_once(**kwargs):
                tag = kwargs.get("worker_tag", "")
                calls.append(
                    {
                        "tag": tag,
                        "provider": kwargs["active_provider"]["id"],
                        "resume": kwargs.get("resume"),
                        "workflow_mode": kwargs.get("workflow_mode"),
                        "target": kwargs.get("target"),
                    }
                )
                sid = f"sess_{len(calls)}"
                if tag == "swarm:coordinator":
                    coord_turn["n"] += 1
                    if coord_turn["n"] == 1:
                        resp = (
                            "```json\n"
                            '{"thought":"Recruit @api-dev (deep) and @test-eng","actions":['
                            '{"type":"spawn","name":"api-dev","role":"API Coder","mode":"yolo","deep":true,"target":"API clean","brief":"Implement API"},'
                            '{"type":"spawn","name":"test-eng","role":"Test Engineer","mode":"plan","brief":"Inspect tests"}'
                            "]}\n```"
                        )
                    else:
                        resp = (
                            "```json\n"
                            '{"thought":"Peer alignment finished, wrapping up.","actions":['
                            '{"type":"finish","report":"Actual changes verified by @api-dev and @test-eng."}'
                            "]}\n```"
                        )
                elif tag == "swarm:api-dev":
                    dev_turn["n"] += 1
                    resp = (
                        "```json\n"
                        '{"status":"working","message":"Changed signature to v2, asking @test-eng to verify","mentions":[{"to":"test-eng","message":"Please check v2 signature"}]}\n```'
                    )
                else:
                    resp = (
                        "```json\n"
                        '{"status":"done","message":"Verified v2 signature with @api-dev!","mentions":[{"to":"coordinator","message":"All aligned"}]}\n```'
                    )
                return (
                    0,
                    json.dumps({"sessionId": sid, "response": resp, "usage": {"modelRequestCount": 1, "totalTokens": 200}}),
                    "",
                    {"sessionId": sid, "response": resp, "usage": {"modelRequestCount": 1, "totalTokens": 200}},
                )

            parser = zcode_runner.build_parser()
            args = parser.parse_args(
                [
                    "--config", str(cfg_file),
                    "swarm",
                    "--cwd", str(td_path),
                    "--topology", "dynamic",
                    "--workers", "6",
                    "--max-events", "12",
                    "--out-dir", str(out_dir),
                    "--no-progress",
                    "--json",
                    "-p", "Design and implement v2 API collaboratively",
                ]
            )
            buf = io.StringIO()
            with (
                mock.patch.object(zcode_runner, "find_zcode_runtime", return_value={"kind": "node-cjs", "cmd": ["node", "zcode.cjs"], "builtin_cfg": None}),
                mock.patch.object(zcode_runner, "run_once", side_effect=fake_run_once),
                contextlib.redirect_stdout(buf),
            ):
                rc = zcode_runner.cmd_swarm(args)

            self.assertEqual(rc, 0)
            summary = json.loads(buf.getvalue())
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["topology"], "dynamic")
            # api-dev had deep=true -> must unlock inner ZCode workflow_mode="alwaysOn" and target="API clean"!
            api_call = next(c for c in calls if c["tag"] == "swarm:api-dev")
            self.assertEqual(api_call["workflow_mode"], "alwaysOn")
            self.assertEqual(api_call["target"], "API clean")
            # test-eng must have been woken a SECOND time via peer @mention from api-dev with --resume!
            test_calls = [c for c in calls if c["tag"] == "swarm:test-eng"]
            self.assertEqual(len(test_calls), 2)
            self.assertIsNotNone(test_calls[1]["resume"])
            # Default mode is plain-text only (live_board.html opt-in via --html)
            self.assertIsNone(summary["html_path"])
            self.assertFalse((out_dir / "live_board.html").exists())
            self.assertTrue((out_dir / "board.md").is_file())
            self.assertTrue((out_dir / "events.jsonl").is_file())
            self.assertTrue((out_dir / "human_inbox.md").is_file())
            # Also verify ensure_zcode_agent_presets creates the 4 bundled specialist agent files cleanly
            import swarm_engine
            created = swarm_engine.ensure_zcode_agent_presets(td_path / "home_sim")
            self.assertEqual(len(created), 4)
            self.assertTrue((td_path / "home_sim" / ".zcode" / "agents" / "swarm-debugger.md").is_file())

    def test_extract_json_block_tolerates_trailing_commas_and_prefers_actions(self):
        raw = (
            '```json\n{"thought": "go", "actions": [{"type": "spawn", "name": "a",},],}\n```\n'
            '```json\n{"plan": "secondary exit-plan block"}\n```'
        )
        obj = zcode_runner.extract_json_block(raw)
        self.assertIsNotNone(obj)
        self.assertIn("actions", obj)
        self.assertEqual(obj["actions"][0]["name"], "a")


if __name__ == "__main__":
    unittest.main()
