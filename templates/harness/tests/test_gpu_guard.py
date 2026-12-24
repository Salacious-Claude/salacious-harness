"""Tests for tool_rules gpu_lease rule and gpu_launch helper.

Run from the repo root:
python3 templates/harness/tests/test_gpu_guard.py
"""
from contextlib import contextmanager
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tool_rules  # noqa: E402

REFUSE_MSG = (
    "Local GPU job: run it as ./hx gpu run -- <cmd> "
    "(it waits in the machine-wide queue). "
    "A CPU-only run: prefix CUDA_VISIBLE_DEVICES=\"\"."
)
STATUS_HINT = "lists nothing in WSL: use ./hx gpu status"


def _bash(cmd, **extra):
    payload = {'tool_name': 'Bash', 'tool_input': {'command': cmd}}
    payload.update(extra)
    return payload


@contextmanager
def _clean_lease_env(value=None):
    had = 'HX_GPU_LEASE' in os.environ
    old = os.environ.get('HX_GPU_LEASE')
    if value is None:
        os.environ.pop('HX_GPU_LEASE', None)
    else:
        os.environ['HX_GPU_LEASE'] = value
    try:
        yield
    finally:
        if had:
            os.environ['HX_GPU_LEASE'] = old
        else:
            os.environ.pop('HX_GPU_LEASE', None)


def _assert_gpu_refused(cmd, root, config=None):
    why = tool_rules.gpu_launch(cmd, root, config)
    assert why == REFUSE_MSG, (cmd, why)
    res = tool_rules.check(_bash(cmd), root, config)
    assert res == ('gpu_lease', REFUSE_MSG), (cmd, res)


def _assert_allowed(cmd, root, config=None):
    why = tool_rules.gpu_launch(cmd, root, config)
    assert why == '', (cmd, why)
    res = tool_rules.check(_bash(cmd), root, config)
    assert res == ('', ''), (cmd, res)


def test_refuses_script_calling_local_ollama():
    with _clean_lease_env(), tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        with open(os.path.join(root, 'ask.py'), 'w') as fh:
            fh.write('import urllib.request\nHOST = "127.0.0.1:11434"\nurllib.request.urlopen("http://" + HOST + "/api/chat")\n')
        _assert_gpu_refused('python3 ask.py look x.png', root, {})
        with open(os.path.join(root, 'ps.py'), 'w') as fh:
            fh.write('import urllib.request\nurllib.request.urlopen("http://127.0.0.1:11434/api/ps")\n')
        _assert_allowed('python3 ps.py', root, {})
        with open(os.path.join(root, 'other.py'), 'w') as fh:
            fh.write('import urllib.request\nurllib.request.urlopen("http://example.com/api/chat")\n')
        _assert_allowed('python3 other.py', root, {})
        with _clean_lease_env('1'):
            _assert_allowed('python3 ask.py look x.png', root, {})
        # a unit test that only asserts the URL of a stubbed call loads no model
        with open(os.path.join(root, 'test_url.py'), 'w') as fh:
            fh.write("class T:\n    def test_url(self):\n"
                     "        self.assertEqual(seen['url'], 'http://127.0.0.1:11434/api/generate')\n"
                     "        assert seen['url'] == 'http://localhost:11434/api/chat'\n")
        _assert_allowed('python3 test_url.py', root, {})


def test_refuses_python_script_importing_torch():
    with _clean_lease_env(), tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        os.makedirs(os.path.join(root, 'pkg'))
        os.makedirs(os.path.join(root, 'tests'))

        with open(os.path.join(root, 'train.py'), 'w') as fh:
            fh.write('import torch\nprint(torch.zeros(1).cuda())\n')
        _assert_gpu_refused('python3 train.py', root, {})
        _assert_gpu_refused('python -u train.py --epochs 2', root, {})

        for mod, code in (
            ('tensorflow', 'import tensorflow as tf\n'),
            ('jax', 'import jax.numpy as jnp\n'),
            ('llama_cpp', 'from llama_cpp import Llama\n'),
            ('vllm', 'from vllm import LLM\n'),
            ('transformers', 'from transformers import AutoModel\n'),
        ):
            fp = os.path.join(root, 'run_%s.py' % mod)
            with open(fp, 'w') as fh:
                fh.write(code)
            _assert_gpu_refused('python3 run_%s.py' % mod, root, {})

        # -m module: direct GPU library and local module importing torch
        _assert_gpu_refused('python3 -m vllm.entrypoints.openai.api_server', root, {})
        with open(os.path.join(root, 'pkg', 'run.py'), 'w') as fh:
            fh.write('import torch\ndev = torch.device("cuda")\n')
        _assert_gpu_refused('python3 -m pkg.run', root, {})

        # pytest test file importing torch vs CPU-only test file
        with open(os.path.join(root, 'tests', 'test_model.py'), 'w') as fh:
            fh.write('import torch\ndef test_ok(): assert torch.cuda.is_available()\n')
        with open(os.path.join(root, 'tests', 'test_cpu.py'), 'w') as fh:
            fh.write('import math\ndef test_ok(): assert math.sqrt(4) == 2\n')
        _assert_gpu_refused('pytest tests/test_model.py', root, {})
        _assert_gpu_refused('pytest tests/test_model.py::test_ok', root, {})
        _assert_gpu_refused('python3 -m pytest tests/test_model.py', root, {})
        _assert_allowed('pytest tests/test_cpu.py', root, {})

        # python -c with GPU import or 'cuda'
        _assert_gpu_refused('python3 -c "import torch; print(torch.cuda.is_available())"', root, {})
        _assert_allowed('python3 -c "import torch; print(torch.__version__)"', root, {})
        _assert_gpu_refused('python3 -c "device = \'cuda:0\'"', root, {})
        _assert_allowed('python3 -c "import os; print(os.name)"', root, {})
        # 2026-12-10: text that only mentions CUDA is data, not a GPU job
        _assert_allowed('python3 -c "a = \'cmake -DCMAKE_CUDA_COMPILER=/usr/bin/nvcc\'; print(a)"', root, {})
        _assert_gpu_refused('python3 -c "import numba; numba.cuda.detect()"', root, {})
        _assert_gpu_refused('python3 -c "x = t.cuda()"', root, {})

        # 200 KB read cap: import past 200 KB is not read; import at top still caught
        with open(os.path.join(root, 'big_late.py'), 'wb') as fh:
            fh.write(b'# ' + b'x' * (205 * 1024) + b'\nimport torch\n')
        _assert_allowed('python3 big_late.py', root, {})
        with open(os.path.join(root, 'big_top.py'), 'wb') as fh:
            fh.write(b'import torch\nd = "cuda"\ns = "' + b'a' * (205 * 1024) + b'"\n')
        _assert_gpu_refused('python3 big_top.py', root, {})

        # No recursion into imported local modules
        with open(os.path.join(root, 'helper.py'), 'w') as fh:
            fh.write('import torch\n')
        with open(os.path.join(root, 'driver.py'), 'w') as fh:
            fh.write('import helper\n')
        _assert_allowed('python3 driver.py', root, {})

        with open(os.path.join(root, 'plain.py'), 'w') as fh:
            fh.write('import json, os\nprint(json.dumps({}))\n')
        _assert_allowed('python3 plain.py', root, {})


def test_torch_without_cuda_is_cpu():
    """20261215-042713: a script or test that imports torch but never asks for CUDA runs on the CPU."""
    with _clean_lease_env(), tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        tt = os.path.join(root, 'tools', 'train')
        os.makedirs(tt)
        with open(os.path.join(tt, 'model.py'), 'w') as fh:
            fh.write('import torch\nfrom torch import nn\nclass M(nn.Module):\n    pass\n')
        with open(os.path.join(tt, 'export_hsw1.py'), 'w') as fh:
            fh.write('import numpy as np\nimport torch\nfrom model import M\nprint(M())\n')
        with open(os.path.join(tt, 'test_export.py'), 'w') as fh:
            fh.write('import unittest\nimport export_hsw1\n')
        py = 'tools/train/.venv/bin/python'
        _assert_allowed(py + ' tools/train/export_hsw1.py --fixture', root, {})
        _assert_allowed(py + ' -m unittest discover -s tools/train -p test_export.py', root, {})
        _assert_allowed('pytest tools/train/test_export.py', root, {})
        # a local module it imports asks for CUDA: GPU job
        with open(os.path.join(tt, 'model.py'), 'a') as fh:
            fh.write('DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")\n')
        _assert_gpu_refused(py + ' tools/train/export_hsw1.py --fixture', root, {})
        # f-string device and a use_gpu flag count too
        with open(os.path.join(root, 'ddp.py'), 'w') as fh:
            fh.write('import torch\nrank = 0\nx = torch.zeros(1).to(f"cuda:{rank}")\n')
        _assert_gpu_refused('python3 ddp.py', root, {})
        with open(os.path.join(root, 'flag.py'), 'w') as fh:
            fh.write('import torch\nuse_gpu = True\n')
        _assert_gpu_refused('python3 flag.py', root, {})
        # libraries that take the GPU by themselves stay GPU jobs without naming CUDA
        with open(os.path.join(root, 'tfrun.py'), 'w') as fh:
            fh.write('import torch\nimport tensorflow as tf\n')
        _assert_gpu_refused('python3 tfrun.py', root, {})


def test_refuses_ollama_vllm_llama_and_configured_runner():
    with _clean_lease_env(), tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        for cmd in (
            'ollama run llama3',
            'ollama serve',
            'vllm serve meta-llama/Llama-3-8B',
            'llama-server -m model.gguf',
            'llama-cli -m model.gguf -p hello',
            './llama.cpp/build/bin/llama-bench -m model.gguf',
            '/opt/llama.cpp/main -m model.gguf',
            'accelerate launch train.py',
        ):
            _assert_gpu_refused(cmd, root, {})

        for cmd in ('ollama list', 'ollama ps', 'accelerate env'):
            _assert_allowed(cmd, root, {})

        cfg = {'gpu_guard': {'patterns': ['demo_exp', r'exp/train']}}
        for cmd in (
            './demo_exp --seed 1',
            'demo_exp run',
            './exp/train.sh',
            'bash exp/train.sh',
            'python3 exp/train.py',
        ):
            _assert_gpu_refused(cmd, root, cfg)
        _assert_allowed('./demo_exp --seed 1', root, {})


def test_allows_hx_gpu_run_wrapped_and_cuda_visible_devices_empty():
    with _clean_lease_env(), tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        with open(os.path.join(root, 'train.py'), 'w') as fh:
            fh.write('import torch\nm = torch.nn.Linear(2, 2).cuda()\n')

        for cmd in (
            './hx gpu run -- python3 train.py',
            './hx gpu run --vram 4096 -- ollama run llama3',
            'hx gpu run -- vllm serve model',
            'python3 .claude/harness/harness.py gpu run -- python3 train.py',
            'python3 templates/harness/harness.py gpu run -- llama-server -m m.gguf',
            'CUDA_VISIBLE_DEVICES= python3 train.py',
            'CUDA_VISIBLE_DEVICES="" python3 train.py',
            'CUDA_VISIBLE_DEVICES=-1 python3 train.py',
            'CUDA_VISIBLE_DEVICES=-1 ollama run llama3',
            'env CUDA_VISIBLE_DEVICES= python3 train.py',
            'export CUDA_VISIBLE_DEVICES= && python3 train.py',
        ):
            _assert_allowed(cmd, root, {})

        # Explicit GPU index is still refused
        _assert_gpu_refused('CUDA_VISIBLE_DEVICES=0 python3 train.py', root, {})

        # Leased environment variable allows inner GPU launches
        with _clean_lease_env('lease-123'):
            _assert_allowed('python3 train.py', root, {})
            _assert_allowed('ollama run llama3', root, {})

        # config gpu_guard.allow allows matching command only
        cfg_allow = {'gpu_guard': {'allow': [r'train\.py --dry-run']}}
        _assert_allowed('python3 train.py --dry-run', root, cfg_allow)
        _assert_gpu_refused('python3 train.py', root, cfg_allow)

        # config tool_rules.off disables the gpu_lease rule
        res = tool_rules.check(
            _bash('ollama run llama3'), root, {'tool_rules': {'off': ['gpu_lease']}}
        )
        assert res == ('', ''), res


def test_allows_grep_pip_and_cat_of_gpu_words():
    with _clean_lease_env(), tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        with open(os.path.join(root, 'train.py'), 'w') as fh:
            fh.write('import torch\n')
        with open(os.path.join(root, 'str_only.py'), 'w') as fh:
            fh.write('# import torch\ns = "import torch\\n"\nprint(s)\n')

        cfg = {'gpu_guard': {'patterns': ['demo_exp', r'exp/train']}}
        for cmd in (
            'git grep torch',
            'git grep "ollama run"',
            'git grep demo_exp',
            'grep -rn vllm .',
            'pip list',
            'pip show torch',
            'python3 -m pip list',
            'cat train.py',
            'head -n 20 train.py',
            'cat exp/train.sh',
            'ls -la demo_exp',
            'echo "ollama run llama3"',
            'nvidia-smi',
            'nvidia-smi --query-gpu=memory.used,utilization.gpu --format=csv',
            "cat <<'EOF'\nollama run llama3\npython3 train.py\nEOF",
            'python3 str_only.py',
        ):
            _assert_allowed(cmd, root, cfg)

        res = tool_rules.check(
            {'tool_name': 'Read', 'tool_input': {'file_path': 'train.py'}}, root, cfg
        )
        assert res == ('', ''), res


def test_refuses_query_compute_apps_with_status_hint():
    with _clean_lease_env(), tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        for cmd in (
            'nvidia-smi --query-compute-apps',
            'nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv',
            '/usr/bin/nvidia-smi --query-compute-apps=pid --format=csv,noheader',
            'bash -c "nvidia-smi --query-compute-apps=pid"',
        ):
            res = tool_rules.check(_bash(cmd), root, {})
            assert res[0] == 'gpu_lease', (cmd, res)
            assert STATUS_HINT in res[1], (cmd, res)

        for cmd in (
            'nvidia-smi',
            'nvidia-smi --query-gpu=memory.used,utilization.gpu --format=csv',
            'git grep query-compute-apps',
            'echo "nvidia-smi --query-compute-apps"',
        ):
            res = tool_rules.check(_bash(cmd), root, {})
            assert res == ('', ''), (cmd, res)

        res = tool_rules.check(
            _bash('nvidia-smi --query-compute-apps=pid'),
            root,
            {'tool_rules': {'off': ['gpu_lease']}},
        )
        assert res == ('', ''), res


def main():
    tests = (
        test_refuses_script_calling_local_ollama,
        test_refuses_python_script_importing_torch,
        test_torch_without_cuda_is_cpu,
        test_refuses_ollama_vllm_llama_and_configured_runner,
        test_allows_hx_gpu_run_wrapped_and_cuda_visible_devices_empty,
        test_allows_grep_pip_and_cat_of_gpu_words,
        test_refuses_query_compute_apps_with_status_hint,
    )
    for fn in tests:
        fn()
    print('gpu_guard: %d passed' % len(tests))


if __name__ == '__main__':
    main()
    sys.exit(0)
