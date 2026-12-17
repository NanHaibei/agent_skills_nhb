import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pool_status as pool
import task_node as node
import task_sync as sync
from reuse_asset import identify


class Pool(unittest.TestCase):
    def test_disk_and_unknown(self):
        args = pool.parse_args(["--workload", "train", "--disk-gib", "70"])
        args.roots = {"labX": "/node"}
        host = {
            "id": "labX",
            "observed_at": 100,
            "online": True,
            "docker": {"available": True},
            "disks": [
                {"path": "/", "free": 500 * pool.GIB},
                {"path": "/node", "free": 69 * pool.GIB},
            ],
            "gpus": [
                {
                    "index": 0,
                    "uuid": "uuid",
                    "occupancy_known": True,
                    "busy": False,
                    "memory_total_mb": 20000,
                    "memory_used_mb": 0,
                }
            ],
        }

        def count(tasks=()):
            return pool.summarize([host], tasks, args, 100)["candidate_count"]

        self.assertEqual(count(), 0)
        host["disks"][1]["free"] = 70 * pool.GIB
        self.assertEqual(count(), 1)
        self.assertEqual(
            count([{"state": "UNKNOWN", "spec": {"host": "labX", "gpus": ["uuid"]}}]), 0
        )
        args.reserve_gib = 1
        self.assertEqual(count(), 0)
        args.reserve_gib = 0
        host["disks"] = []
        self.assertEqual(count(), 0)

    def test_docker_unavailable(self):
        with (
            patch(
                "task_node.subprocess.check_output",
                side_effect=subprocess.TimeoutExpired("docker", 15),
            ),
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            node.check_stopped("a" * 32, Path("/tmp/test"))

    def test_running(self):
        with (
            patch(
                "task_node.subprocess.check_output",
                side_effect=["abc", "running task user"],
            ),
            self.assertRaises(RuntimeError),
        ):
            node.check_stopped("a" * 32, Path("/tmp/test"))


class Transfer(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.base = Path(storage.name).resolve()
        self.dest = self.base / "dest"
        self.ledger = self.base / "ledger"
        self.dest.mkdir()
        self.ledger.mkdir()
        task = self.task = object.__new__(sync.Task)
        task.host = "test"
        task.ssh = []
        task.tid = "a" * 32
        task.source = self.base / "runs" / task.tid
        task.source.mkdir(parents=True)
        (self.base / "locks").mkdir()
        (self.base / "locks" / (task.tid + ".lock")).touch()
        task.status = lambda: "SUCCEEDED"
        task.node = lambda action, verified=None: node.main(
            {
                "root": str(self.base),
                "id": task.tid,
                "action": action,
                "verified": verified,
            }
        )
        self.receipt = self.ledger / "verified.json"

    def create(self, name):
        p = self.task.source / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_bytes(b"example")
        return p

    @patch("task_node.check_stopped")
    def test_live_and_final(self, _):
        model = self.create("run 1/weights.pt")
        self.create("log.csv")
        self.create(".nv/ComputeCache/a.cubin")
        self.create(".cache/in/test.pt")
        self.create(".env")

        def go(old, final=False):
            return sync.sync(self.task, self.dest, self.ledger, old, final)

        first = go({})
        self.assertFalse((self.dest / "run 1/weights.pt").exists())
        self.assertTrue((self.dest / "log.csv").exists())
        second = go(first)
        self.assertEqual(
            (self.dest / "run 1/weights.pt").read_bytes(), model.read_bytes()
        )
        self.assertFalse((self.dest / ".nv").exists())
        self.assertFalse((self.dest / ".env").exists())
        (self.dest / "log.csv").write_bytes(b"changed")
        go(second, True)
        self.assertEqual((self.dest / "log.csv").read_bytes(), b"example")
        self.assertTrue(self.receipt.exists())
        (self.dest / "run 1/weights.pt").write_bytes(b"changed")
        with self.assertRaises(RuntimeError):
            sync.cleanup(self.task, self.receipt)
        self.assertTrue((self.task.source / ".nv/ComputeCache/a.cubin").exists())
        go(second, True)
        self.task.status = lambda: "UNKNOWN"
        with self.assertRaises(ValueError):
            sync.cleanup(self.task, self.receipt)
        self.task.status = lambda: "SUCCEEDED"
        model.write_bytes(b"new version")
        with self.assertRaises(RuntimeError):
            sync.cleanup(self.task, self.receipt)
        go(second, True)
        self.assertEqual(
            sync.cleanup(self.task, self.receipt)[".nv/ComputeCache"]["files"], 1
        )
        self.assertEqual(
            sync.cleanup(self.task, self.receipt)[".nv/ComputeCache"]["files"], 0
        )

    def test_link_and_unknown_files(self):
        path = self.create(".cache/cuda/kernel.cubin")
        for name in [
            "config.json",
            "weights.bin",
            "output.pt",
            "unknown.toml",
            "run.log",
        ]:
            self.create(".cache/cuda/" + name)
        (path.parent / "link.so").symlink_to(path)
        os.link(path, path.parent / "hardlink.so")
        self.assertEqual(node.clean(self.task.source, True)[".cache/cuda"]["files"], 0)
        self.assertTrue(path.exists())
        (path.parent.parent / "triton").symlink_to(self.dest)
        with self.assertRaises(OSError):
            node.clean(self.task.source, True)

    def test_open_cache(self):
        path = self.create(".cache/warp/kernel.cubin")
        with path.open("rb"):
            self.assertEqual(
                node.clean(self.task.source, True)[".cache/warp"]["files"], 0
            )
        self.assertTrue(path.exists())

    def test_bundle(self):
        f = self.create("run.py")
        key = identify(self.task.source, "a")
        self.assertNotEqual(key, identify(self.task.source, "b"))
        f.write_bytes(b"changed")
        self.assertNotEqual(key, identify(self.task.source, "a"))
        self.create(".env")
        with self.assertRaises(ValueError):
            identify(self.task.source, "a")


if __name__ == "__main__":
    unittest.main()
