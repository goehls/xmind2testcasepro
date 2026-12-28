#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""命令行入口、包发现与模块执行回归测试。"""

import ast
import importlib.util
import logging
import os
import runpy
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
EXPECTED_LOG_FORMAT = '%(asctime)s  %(name)s  %(levelname)s  [%(module)s - %(funcName)s]: %(message)s'
EXPECTED_LOG_DATEFMT = '%Y/%m/%d %H:%M:%S'


def _find_setup_call(setup_path: Path) -> ast.Call:
    """解析 setup.py 并返回顶层 setup(...) 调用节点。"""
    tree = ast.parse(setup_path.read_text(encoding='utf-8'), filename=str(setup_path))
    for node in tree.body:
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == 'setup'
        ):
            return node.value
    raise AssertionError('setup(...) call not found in setup.py')


class CliEntrypointTest(unittest.TestCase):
    def test_setup_registers_console_scripts_and_packages(self):
        """确认 setup.py 同时注册新旧命令且正确打包三个核心包（无 setuptools 时 AST 校验仍可独立运行）。"""
        setup_call = _find_setup_call(REPO_ROOT / 'setup.py')
        keywords = {kw.arg: kw.value for kw in setup_call.keywords if kw.arg is not None}

        self.assertIn('entry_points', keywords)
        entry_points = ast.literal_eval(keywords['entry_points'])
        console_scripts = entry_points['console_scripts']
        self.assertIn('xmind2testcase=xmind2testcase.cli:cli_main', console_scripts)
        self.assertIn('xmind2testcasepro=xmind2testcase.cli:cli_main', console_scripts)

        self.assertIn('packages', keywords)
        packages_expr = keywords['packages']
        self.assertIsInstance(packages_expr, ast.Call)
        self.assertIsInstance(packages_expr.func, ast.Name)
        self.assertEqual(packages_expr.func.id, 'find_packages')
        find_packages_kwargs = {kw.arg: kw.value for kw in packages_expr.keywords if kw.arg is not None}
        self.assertIn('exclude', find_packages_kwargs)
        excluded = set(ast.literal_eval(find_packages_kwargs['exclude']))
        self.assertTrue({'tests', 'docs'}.issubset(excluded))

        for pkg in ('xmind2testcasepro', 'xmind2testcase', 'webtool'):
            self.assertTrue((REPO_ROOT / pkg / '__init__.py').is_file(), f'missing package: {pkg}')

        if importlib.util.find_spec('setuptools') is not None:
            import setuptools

            captured = {}
            old_cwd = os.getcwd()

            def fake_setup(**kwargs):
                captured.update(kwargs)

            try:
                os.chdir(REPO_ROOT)
                with mock.patch.object(setuptools, 'setup', side_effect=fake_setup):
                    runpy.run_path(str(REPO_ROOT / 'setup.py'), run_name='setup_inspect')
            finally:
                os.chdir(old_cwd)

            runtime_scripts = captured['entry_points']['console_scripts']
            self.assertIn('xmind2testcase=xmind2testcase.cli:cli_main', runtime_scripts)
            self.assertIn('xmind2testcasepro=xmind2testcase.cli:cli_main', runtime_scripts)

            packages = set(captured['packages'])
            self.assertTrue({'xmind2testcasepro', 'xmind2testcase', 'webtool'}.issubset(packages))
            self.assertNotIn('tests', packages)
            self.assertNotIn('docs', packages)

    def test_compat_package_forwards_metadata_and_cli_main(self):
        """确认兼容包完整转发 __about__ 元数据（含 __cake__）与 CLI 入口函数。"""
        import xmind2testcase.__about__ as about
        import xmind2testcase.cli as cli
        import xmind2testcasepro

        self.assertIs(xmind2testcasepro.cli_main, cli.cli_main)

        builtin_module_attrs = {
            '__builtins__',
            '__cached__',
            '__doc__',
            '__file__',
            '__loader__',
            '__name__',
            '__package__',
            '__spec__',
        }
        about_metadata_names = {
            name
            for name in vars(about)
            if name.startswith('__') and name.endswith('__') and name not in builtin_module_attrs
        }
        expected_metadata_names = {
            '__title__',
            '__description__',
            '__keywords__',
            '__url__',
            '__author__',
            '__author_email__',
            '__version__',
            '__license__',
            '__cake__',
        }
        self.assertEqual(about_metadata_names, expected_metadata_names)
        self.assertEqual(set(xmind2testcasepro.__all__), expected_metadata_names | {'cli_main'})

        for name in sorted(about_metadata_names):
            with self.subTest(metadata=name):
                self.assertEqual(getattr(xmind2testcasepro, name), getattr(about, name))

        self.assertIsInstance(xmind2testcasepro.__keywords__, tuple)
        self.assertEqual(len(xmind2testcasepro.__keywords__), 1)

    def test_importing_cli_or_compat_package_does_not_pollute_root_logger(self):
        """确认单独导入 xmind2testcasepro 或 xmind2testcase.cli 不会向 root logger 添加 handler 或阻塞调用方 basicConfig。"""
        for module_name in ('xmind2testcasepro', 'xmind2testcase.cli'):
            with self.subTest(module=module_name):
                probe = (
                    'import logging\n'
                    f'import {module_name}\n'
                    'root_logger = logging.getLogger()\n'
                    'assert root_logger.handlers == [], f"unexpected handlers: {root_logger.handlers!r}"\n'
                    'logging.basicConfig(level=logging.ERROR)\n'
                    'assert root_logger.level == logging.ERROR, f"unexpected level: {root_logger.level!r}"\n'
                    'assert len(root_logger.handlers) == 1, f"unexpected handler count: {root_logger.handlers!r}"\n'
                )
                result = subprocess.run(
                    [sys.executable, '-B', '-c', probe],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                )
                self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_module_entrypoints_show_usage_and_exit_zero(self):
        """确认 python -m xmind2testcasepro / xmind2testcase 在帮助与无参数下均可正常运行。"""
        cases = [
            ['-B', '-m', 'xmind2testcasepro', '--help'],
            ['-B', '-m', 'xmind2testcasepro', '-h'],
            ['-B', '-m', 'xmind2testcasepro'],
            ['-B', '-m', 'xmind2testcase', '--help'],
        ]
        for args in cases:
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, *args],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                )
                self.assertEqual(result.returncode, 0, msg=result.stderr)
                self.assertIn('xmind2testcasepro', result.stdout)
                self.assertIn('webtool', result.stdout)
                self.assertEqual(result.stderr, '')

    def test_help_does_not_import_webtool_or_create_running_log(self):
        """确认查看帮助信息时不会导入 webtool.application 或生成 running.log。"""
        running_log = REPO_ROOT / 'webtool' / 'running.log'
        existed_before = running_log.exists()

        probe = (
            'import sys, xmind2testcasepro; '
            'sys.argv = ["xmind2testcasepro", "--help"]; '
            'xmind2testcasepro.cli_main(); '
            'assert "webtool.application" not in sys.modules, "webtool.application should not be imported"; '
            'assert "webtool" not in sys.modules, "webtool should not be imported"'
        )
        result = subprocess.run(
            [sys.executable, '-B', '-c', probe],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('xmind2testcasepro', result.stdout)
        if not existed_before:
            self.assertFalse(running_log.exists(), 'running.log should not be created when printing help')

    def test_webtool_branch_dispatches_lazy_launch_without_basic_config(self):
        """确认 webtool 分支按参数正确转发至延迟导入的 launch，且不会提前调用 logging.basicConfig()。"""
        from xmind2testcase.cli import cli_main

        launch_mock = mock.Mock()
        fake_webtool = types.ModuleType('webtool')
        fake_app = types.ModuleType('webtool.application')
        fake_app.launch = launch_mock

        with mock.patch.object(logging, 'basicConfig') as basic_config_mock:
            with mock.patch.dict(sys.modules, {'webtool': fake_webtool, 'webtool.application': fake_app}):
                with mock.patch.object(sys, 'argv', ['xmind2testcasepro', 'webtool']):
                    cli_main()
                with mock.patch.object(sys, 'argv', ['xmind2testcasepro', 'webtool', '8000']):
                    cli_main()
                with mock.patch.object(sys, 'argv', ['xmind2testcasepro', 'webtool', 'invalid']):
                    cli_main()

        basic_config_mock.assert_not_called()
        self.assertEqual(launch_mock.call_args_list, [
            mock.call(),
            mock.call(port=8000),
            mock.call(),
        ])

    def test_webtool_branch_keeps_root_logger_clean_before_launch(self):
        """确认在干净进程中进入 webtool 分支触发 launch 时，root logger 尚未被 cli 注入重复 StreamHandler。"""
        probe = (
            'import logging, sys, types\n'
            'import xmind2testcase.cli as cli\n'
            'observed = []\n'
            'fake_webtool = types.ModuleType("webtool")\n'
            'fake_app = types.ModuleType("webtool.application")\n'
            'def fake_launch(port=5001):\n'
            '    observed.append((port, list(logging.getLogger().handlers)))\n'
            'fake_app.launch = fake_launch\n'
            'sys.modules["webtool"] = fake_webtool\n'
            'sys.modules["webtool.application"] = fake_app\n'
            'sys.argv = ["xmind2testcasepro", "webtool", "8000"]\n'
            'cli.cli_main()\n'
            'assert observed == [(8000, [])], f"unexpected state before webtool launch: {observed!r}"\n'
        )
        result = subprocess.run(
            [sys.executable, '-B', '-c', probe],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_xmind_branch_dispatches_conversion_flags_and_configures_logging(self):
        """确认 .xmind 转换分支按参数调用对应导出函数，并在首次 logging.info 前配置日志格式。"""
        from xmind2testcase.cli import cli_main

        fake_zentao = types.ModuleType('xmind2testcase.zentao')
        fake_testlink = types.ModuleType('xmind2testcase.testlink')
        fake_utils = types.ModuleType('xmind2testcase.utils')
        fake_services = types.ModuleType('xmind2testcase.services')

        fake_zentao.xmind_to_zentao_csv_file = mock.Mock(return_value='/tmp/demo.csv')
        fake_testlink.xmind_to_testlink_xml_file = mock.Mock(return_value='/tmp/demo.xml')
        fake_utils.get_absolute_path = mock.Mock(return_value='/tmp/demo.xmind')
        fake_services.gen_testcase_to_json_file = mock.Mock(return_value='/tmp/demo.json')

        patched_modules = {
            'xmind2testcase.zentao': fake_zentao,
            'xmind2testcase.testlink': fake_testlink,
            'xmind2testcase.utils': fake_utils,
            'xmind2testcase.services': fake_services,
        }

        call_order = []

        def record_basic_config(**kwargs):
            call_order.append(('basicConfig', kwargs))

        def record_info(msg, *args, **kwargs):
            call_order.append(('info', msg))

        with mock.patch.object(logging, 'basicConfig', side_effect=record_basic_config) as basic_config_mock:
            with mock.patch.object(logging, 'info', side_effect=record_info):
                with mock.patch.dict(sys.modules, patched_modules):
                    with mock.patch.object(sys, 'argv', ['xmind2testcasepro', 'demo.xmind', '-json']):
                        cli_main()
                    with mock.patch.object(sys, 'argv', ['xmind2testcasepro', 'demo.xmind', '-xml']):
                        cli_main()
                    with mock.patch.object(sys, 'argv', ['xmind2testcasepro', 'demo.xmind', '-csv']):
                        cli_main()
                    with mock.patch.object(sys, 'argv', ['xmind2testcasepro', 'demo.xmind']):
                        cli_main()

        self.assertEqual(basic_config_mock.call_count, 4)
        basic_config_mock.assert_called_with(
            level=logging.INFO,
            format=EXPECTED_LOG_FORMAT,
            datefmt=EXPECTED_LOG_DATEFMT,
        )
        self.assertEqual(call_order[0][0], 'basicConfig')
        self.assertEqual(call_order[1][0], 'info')
        self.assertEqual(fake_services.gen_testcase_to_json_file.call_count, 2)
        self.assertEqual(fake_testlink.xmind_to_testlink_xml_file.call_count, 2)
        self.assertEqual(fake_zentao.xmind_to_zentao_csv_file.call_count, 2)


if __name__ == '__main__':
    unittest.main()
