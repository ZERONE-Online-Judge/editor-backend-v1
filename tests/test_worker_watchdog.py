"""Host watchdog safety tests; every Docker command is synthetic."""
import copy
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location(
    "worker_watchdog", Path(__file__).parents[1] / "deploy/worker_watchdog.py"
)
WATCHDOG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(WATCHDOG)


class FakeDocker:
    selected = "a" * 12
    other = "b" * 12
    database = "d" * 12
    image = "zoj-editor-api:" + "1" * 40
    digest = "sha256:" + "2" * 64

    def __init__(self):
        self.now = 1_800_000_000.0
        self.calls = []
        self.actions = []
        self.fail_start = False
        self.fail_inspection = False
        self.never_ready = False
        self.fail_activation = False
        self.keep_activation_on_start = False
        self.before_queue = None
        self.after_start = None
        self.queue = {"queued": 0, "running": 0, "oldest_queued_age": 0}
        self.markers = {
            "ready_mtime": self.now,
            "drained": False,
            "activated": True,
        }
        self.nodes = {
            self.selected: self.container("worker-blue", "running"),
            self.database: self.container("db", "running"),
        }

    def container(self, service, status):
        return {
            ".Config.Image": self.image,
            ".Image": self.digest,
            ".Config.Cmd": ["python", "-m", "app.worker"],
            ".Config.Entrypoint": None,
            ".Config.Labels": {
                "com.docker.compose.project": "zoj-editor",
                "com.docker.compose.service": service,
            },
            ".State": {
                "Status": status,
                "Running": status == "running",
                "Paused": False,
                "Restarting": status == "restarting",
                "StartedAt": self.timestamp(self.now - 10),
            },
        }

    @staticmethod
    def timestamp(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat().replace(
            "+00:00", "Z"
        )

    def sleep(self, duration):
        self.now += duration

    def clock(self):
        return self.now

    def command(self, args):
        assert args[0] == "/usr/bin/docker", args
        self.calls.append(args)
        op = args[1]
        if self.fail_inspection and op in {"ps", "inspect", "image"}:
            raise WATCHDOG.WatchdogError("docker_unavailable")
        if op == "ps":
            service = next(
                part.split("=", 2)[-1]
                for part in args
                if part.startswith("label=com.docker.compose.service=")
            )
            return "\n".join(
                cid
                for cid, data in self.nodes.items()
                if data[".Config.Labels"]["com.docker.compose.service"] == service
                and (
                    "-a" in args
                    or data[".State"]["Running"]
                    or data[".State"]["Restarting"]
                )
            )
        if op == "inspect":
            field = args[3].removeprefix("{{json ").removesuffix("}}")
            return json.dumps(self.nodes[args[-1]][field])
        if op == "image":
            raise AssertionError(
                "An existing container must not depend on a mutable tag or retained image record"
            )
        if op == "exec":
            if args[2] == self.database:
                assert args[3] == "psql", args
                sql = args[-1]
                assert "BEGIN READ ONLY" in sql
                assert "statement_timeout" in sql
                for mutation in ("UPDATE ", "DELETE ", "INSERT ", "TRUNCATE "):
                    assert mutation not in sql.upper(), sql
                if self.before_queue:
                    self.before_queue()
                return json.dumps(self.queue)
            assert args[2] == self.selected and args[3:5] == ["python", "-c"]
            return json.dumps(self.markers)
        if op == "start":
            self.actions.append(args[1:])
            assert args[2] == self.selected
            if self.fail_start:
                raise WATCHDOG.WatchdogError("docker_command_failed")
            state = self.nodes[self.selected][".State"]
            state.update(Running=True, Status="running", StartedAt=self.timestamp(self.now))
            self.markers.update(
                ready_mtime=self.now - 100 if self.never_ready else self.now,
                drained=not self.keep_activation_on_start,
                activated=self.keep_activation_on_start,
            )
            if self.after_start:
                self.after_start()
            return self.selected
        if op == "kill":
            self.actions.append(args[1:])
            assert args[2:] == ["--signal=SIGUSR2", self.selected]
            if not self.fail_activation:
                self.markers.update(drained=False, activated=True, ready_mtime=self.now)
            return self.selected
        raise AssertionError("Unexpected Docker command: " + repr(args))


class WorkerWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = self.root / "config"
        self.config.mkdir()
        self.ops = self.config / "worker-watchdog"
        self.ops.mkdir(mode=0o700)
        (self.config / "deploy.lock").touch(mode=0o600)
        self.fake = FakeDocker()
        self.write_release()

    def tearDown(self):
        self.temporary.cleanup()

    def write_release(self, **overrides):
        release = {
            "EDITOR_DEPLOY_MODE": "blue-green",
            "EDITOR_WORKER_SERVICE": "worker-blue",
            "EDITOR_BLUE_WORKER_IMAGE": self.fake.image,
        }
        release.update(overrides)
        (self.config / "release.env").write_text(
            "".join(f"{key}={value}\n" for key, value in release.items())
        )

    def run_watchdog(self, **options):
        return WATCHDOG.WorkerWatchdog(
            root=self.root,
            command=self.fake.command,
            clock=self.fake.clock,
            sleep=self.fake.sleep,
            hostname=lambda: "zoj-editor",
        ).run(**options)

    def stop_selected(self):
        self.fake.nodes[self.fake.selected][".State"].update(
            Running=False, Status="exited"
        )

    def assert_no_actions(self, expected):
        result = self.run_watchdog()
        self.assertEqual(result["code"], expected)
        self.assertFalse(self.fake.actions)
        return result

    def test_healthy_worker_is_unchanged_and_logs_only_status_changes(self):
        self.assertTrue(self.run_watchdog()["healthy"])
        before = (self.ops / "watchdog.log").read_bytes()
        self.fake.now += 1
        self.assert_no_actions("healthy")
        self.assertEqual((self.ops / "watchdog.log").read_bytes(), before)
        self.assertEqual((self.ops / "state.json").stat().st_mode & 0o777, 0o600)

    def test_stopped_worker_starts_existing_id_and_resumes_only_after_readiness(self):
        self.stop_selected()
        result = self.run_watchdog()
        self.assertTrue(result["healthy"])
        self.assertEqual(result["code"], "recovered")
        self.assertEqual(
            self.fake.actions,
            [["start", self.fake.selected], ["kill", "--signal=SIGUSR2", self.fake.selected]],
        )

    def test_rebuilt_tag_or_removed_image_record_does_not_replace_the_selected_worker(self):
        # Frontend releases rebuild the same backend SHA tag without replacing
        # the selected worker. Its immutable image can subsequently lose its
        # registry record while Docker can still start the existing container.
        actual_image = "sha256:" + "9" * 64
        self.fake.nodes[self.fake.selected][".Image"] = actual_image
        self.stop_selected()
        result = self.run_watchdog()
        self.assertTrue(result["healthy"])
        self.assertEqual(result["budget_key"], self.fake.selected + ":" + actual_image)
        self.assertEqual(self.fake.nodes[self.fake.selected][".Image"], actual_image)
        self.assertEqual(self.fake.actions[0], ["start", self.fake.selected])
        self.assertFalse(any(arguments[1] == "image" for arguments in self.fake.calls))

    def test_check_mode_never_starts_signals_or_writes_state(self):
        self.stop_selected()
        result = self.run_watchdog(check_only=True)
        self.assertEqual(result["code"], "worker_stopped")
        self.assertFalse(self.fake.actions)
        self.assertFalse((self.ops / "state.json").exists())

    def test_restart_preserving_activation_does_not_signal_a_running_job(self):
        self.stop_selected()
        self.fake.keep_activation_on_start = True
        self.fake.queue.update(running=1)
        self.assertTrue(self.run_watchdog()["healthy"])
        self.assertEqual(self.fake.actions, [["start", self.fake.selected]])

    def test_log_and_state_are_recorded_while_the_deployment_lock_is_held(self):
        class LockCheckedWatchdog(WATCHDOG.WorkerWatchdog):
            def record(inner, result):
                with (self.config / "deploy.lock").open("r+") as handle:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                super().record(result)

        result = LockCheckedWatchdog(
            root=self.root,
            command=self.fake.command,
            clock=self.fake.clock,
            sleep=self.fake.sleep,
            hostname=lambda: "zoj-editor",
        ).run()
        self.assertTrue(result["healthy"])

    def test_unactivated_running_candidate_resumes_without_restart(self):
        self.fake.markers.update(drained=True, activated=False)
        self.assertTrue(self.run_watchdog()["healthy"])
        self.assertEqual(
            self.fake.actions, [["kill", "--signal=SIGUSR2", self.fake.selected]]
        )

    def test_explicit_operator_drain_is_never_undone(self):
        self.fake.markers.update(drained=True, activated=True)
        self.assert_no_actions("operator_drained")

    def test_maintenance_and_recovery_markers_prevent_even_docker_inspection(self):
        for marker, code in (
            (self.ops / "disabled", "maintenance_paused"),
            (self.config / "recovery-required", "deployment_recovery_required"),
        ):
            with self.subTest(code=code):
                marker.touch()
                self.assert_no_actions(code)
                self.assertFalse(self.fake.calls)
                marker.unlink()

    def test_deployment_lock_contention_never_changes_retry_state(self):
        previous = {"start_attempts": 2, "next_start_at": self.fake.now + 60}
        state = self.ops / "state.json"
        state.write_text(json.dumps(previous))
        with (self.config / "deploy.lock").open("r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_no_actions("deployment_or_check_in_progress")
        self.assertEqual(json.loads(state.read_text()), previous)
        self.assertFalse(self.fake.calls)

    def test_wrong_runtime_identity_and_command_fail_closed(self):
        original = copy.deepcopy(self.fake.nodes[self.fake.selected])
        cases = (
            (".Config.Image", "zoj-editor-api:wrong", "worker_image_mismatch"),
            (".Image", "sha256:invalid", "worker_image_digest_mismatch"),
            (".Config.Cmd", ["python", "other.py"], "worker_command_mismatch"),
            (".Config.Entrypoint", ["sh", "-lc"], "worker_entrypoint_mismatch"),
            (".Config.Labels", {"com.docker.compose.project": "wrong", "com.docker.compose.service": "worker-blue"}, "worker_ownership_mismatch"),
        )
        for field, value, code in cases:
            with self.subTest(code=code):
                self.fake.nodes[self.fake.selected] = copy.deepcopy(original)
                self.fake.nodes[self.fake.selected][field] = value
                self.assert_no_actions(code)

    def test_default_or_empty_image_entrypoint_is_accepted(self):
        for entrypoint in (None, []):
            with self.subTest(entrypoint=entrypoint):
                self.fake.nodes[self.fake.selected][".Config.Entrypoint"] = entrypoint
                self.assert_no_actions("healthy")

    def test_invalid_or_legacy_release_never_selects_an_arbitrary_worker(self):
        for override, code in (
            ({"EDITOR_DEPLOY_MODE": "legacy"}, "unsupported_deployment"),
            ({"EDITOR_WORKER_SERVICE": "worker"}, "invalid_worker_selection"),
            ({"EDITOR_BLUE_WORKER_IMAGE": "zoj-editor-api:latest"}, "invalid_worker_image"),
        ):
            with self.subTest(code=code):
                self.write_release(**override)
                self.assert_no_actions(code)

    def test_other_worker_running_paused_or_restarting_blocks_recovery(self):
        self.stop_selected()
        for status in ("running", "paused", "restarting"):
            with self.subTest(status=status):
                data = self.fake.container("worker-green", status)
                if status == "paused":
                    data[".State"].update(Running=True, Paused=True)
                self.fake.nodes[self.fake.other] = data
                self.assert_no_actions("another_worker_running")

    def test_selected_paused_restarting_or_dead_is_never_restarted(self):
        for state, code in (
            ({"Paused": True}, "worker_paused_or_restarting"),
            ({"Paused": False, "Restarting": True}, "worker_paused_or_restarting"),
            ({"Paused": False, "Restarting": False, "Status": "dead"}, "unexpected_worker_state"),
        ):
            with self.subTest(code=code):
                self.fake.nodes[self.fake.selected][".State"].update(state)
                self.assert_no_actions(code)

    def test_missing_or_duplicated_selected_worker_is_never_created(self):
        original = self.fake.nodes.pop(self.fake.selected)
        self.assert_no_actions("selected_worker_missing_or_duplicated")
        self.fake.nodes[self.fake.selected] = original
        self.fake.nodes[self.fake.other] = copy.deepcopy(original)
        self.assert_no_actions("selected_worker_missing_or_duplicated")

    def test_old_stale_or_future_readiness_never_interrupts_a_live_worker(self):
        for mtime in (self.fake.now - 120, self.fake.now + 10, None):
            with self.subTest(mtime=mtime):
                self.fake.markers.update(ready_mtime=mtime, drained=True, activated=False)
                self.assert_no_actions("worker_not_ready")

    def test_prestart_readiness_cannot_activate_a_restarted_worker(self):
        self.stop_selected()
        self.fake.never_ready = True
        result = self.run_watchdog()
        self.assertEqual(result["code"], "worker_not_ready")
        self.assertEqual(self.fake.actions, [["start", self.fake.selected]])
        self.assertEqual(result["start_attempts"], 1)

    def test_running_stalled_queue_is_reported_without_restarting_or_rewriting_it(self):
        self.fake.queue.update(queued=7, running=0, oldest_queued_age=600)
        self.assert_no_actions("queue_stalled")
        self.assertEqual(self.fake.queue["queued"], 7)

    def test_maintenance_or_release_changes_before_start_are_rechecked(self):
        for transition, code in (
            (lambda: (self.ops / "disabled").touch(), "maintenance_paused"),
            (lambda: self.write_release(EDITOR_WORKER_SERVICE="worker-green"), "invalid_worker_image"),
        ):
            with self.subTest(code=code):
                self.write_release()
                (self.ops / "disabled").unlink(missing_ok=True)
                self.stop_selected()
                self.fake.before_queue = transition
                self.assert_no_actions(code)

    def test_other_worker_appearing_during_start_prevents_activation(self):
        self.stop_selected()
        self.fake.after_start = lambda: self.fake.nodes.update(
            {self.fake.other: self.fake.container("worker-green", "running")}
        )
        result = self.run_watchdog()
        self.assertEqual(result["code"], "another_worker_running")
        self.assertEqual(self.fake.actions, [["start", self.fake.selected]])

    def test_start_budget_survives_new_instances_and_temporary_docker_failure(self):
        self.stop_selected()
        self.fake.fail_start = True
        for attempt in range(1, 4):
            result = self.run_watchdog()
            self.assertEqual(result["start_attempts"], attempt)
            self.assertEqual(result["code"], "docker_command_failed")
            if attempt < 3:
                self.fake.now = result["next_start_at"]
        self.assertEqual(len(self.fake.actions), 3)
        self.fake.fail_inspection = True
        self.assertEqual(self.run_watchdog()["code"], "docker_unavailable")
        self.fake.fail_inspection = False
        result = self.run_watchdog()
        self.assertEqual(result["code"], "restart_backoff")
        self.assertEqual(result["start_attempts"], 3)
        self.assertEqual(len(self.fake.actions), 3)

    def test_backoff_allows_bounded_retry_after_thirty_minutes(self):
        self.stop_selected()
        self.fake.fail_start = True
        for attempt in range(3):
            result = self.run_watchdog()
            if attempt < 2:
                self.fake.now = result["next_start_at"]
        self.fake.now = result["next_start_at"]
        result = self.run_watchdog()
        self.assertEqual(result["start_attempts"], 1)
        self.assertEqual(len(self.fake.actions), 4)

    def test_repeated_crashes_after_successful_start_still_use_the_start_budget(self):
        for attempt in range(1, 4):
            self.stop_selected()
            result = self.run_watchdog()
            self.assertTrue(result["healthy"])
            self.assertEqual(result["start_attempts"], attempt)
            if attempt < 3:
                self.fake.now = result["next_start_at"]
        self.stop_selected()
        self.fake.now += 60
        result = self.run_watchdog()
        self.assertEqual(result["code"], "restart_backoff")
        self.assertEqual(len([action for action in self.fake.actions if action[0] == "start"]), 3)

    def test_thirty_minutes_of_stable_uptime_resets_the_start_budget(self):
        self.stop_selected()
        result = self.run_watchdog()
        self.assertEqual(result["start_attempts"], 1)
        self.fake.now += 1800
        self.fake.markers["ready_mtime"] = self.fake.now
        result = self.run_watchdog()
        self.assertTrue(result["healthy"])
        self.assertEqual(result["start_attempts"], 0)
        self.assertEqual(result["next_start_at"], 0)
        self.assertEqual(len([action for action in self.fake.actions if action[0] == "start"]), 1)

    def test_a_new_release_container_gets_its_own_start_budget(self):
        self.stop_selected()
        self.fake.fail_start = True
        for attempt in range(3):
            result = self.run_watchdog()
            if attempt < 2:
                self.fake.now = result["next_start_at"]
        previous = self.fake.nodes.pop(self.fake.selected)
        self.fake.selected = "c" * 12
        self.fake.nodes[self.fake.selected] = previous
        result = self.run_watchdog()
        self.assertEqual(result["code"], "docker_command_failed")
        self.assertEqual(result["start_attempts"], 1)
        self.assertEqual(len(self.fake.actions), 4)

    def test_symlinked_state_is_rejected_without_docker_actions(self):
        target = self.root / "unrelated"
        target.write_text("do not touch")
        (self.ops / "state.json").symlink_to(target)
        result = self.assert_no_actions("unsafe_state_path")
        self.assertFalse(result["healthy"])
        self.assertFalse(self.fake.calls)
        self.assertEqual(target.read_text(), "do not touch")

    def test_unexpected_host_never_inspects_or_operates_docker(self):
        result = WATCHDOG.WorkerWatchdog(
            root=self.root,
            command=self.fake.command,
            hostname=lambda: "another-machine",
        ).run()
        self.assertEqual(result["code"], "unexpected_host")
        self.assertFalse(self.fake.calls)


if __name__ == "__main__":
    unittest.main()
