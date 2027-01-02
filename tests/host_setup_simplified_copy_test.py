"""Offline regression tests for #314: simplified deploy/setup UI copy, zero technical
term leaks across 6 UI states, preserved business/risk notices, and ops doc sync.
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SETUP_DIR = REPO / "deploy/setup"


class SimplifiedSetupCopyTests(unittest.TestCase):
    def test_static_setup_html_removes_internal_implementation_jargon_and_keeps_risk_notices(
        self,
    ):
        html = (SETUP_DIR / "index.html").read_text(encoding="utf-8")

        # Exact #314 table examples in static markup
        self.assertIn("<h2>研究调度</h2>", html)
        self.assertNotIn("正式研究调度 · v4", html)
        self.assertNotIn("fertile-v1-*.bin", html)
        self.assertNotIn("scrypt + AES-GCM", html)
        self.assertNotIn("age-keygen -y", html)
        self.assertNotIn("research-dev", html)
        self.assertNotIn("research-in", html)
        self.assertNotIn("research-out", html)
        self.assertNotIn("drive.file", html)
        self.assertNotIn("config/runtime.env", html)
        self.assertNotIn("data/history", html)
        self.assertNotIn("data/universe", html)
        self.assertNotIn("data/macro", html)
        self.assertNotIn("data/fundamentals", html)
        self.assertNotIn("v1.1.1", html)

        # Critical business terms, units, and risk warnings MUST stay visible before action
        for required in (
            "EQUS.MINI",
            "EQUS.SUMMARY",
            "MBP-1",
            "Trades",
            "32 GiB",
            "CU",
            "纽约时间",
            "367 天",
            "导出的 rclone JSON 含 Google Drive 刷新令牌",
            "关闭交易授权会立即阻止新增委托，不会自动撤单或平仓",
            "停止新增委托不会自动撤单或平仓",
            "换月只切行情，不移动持仓",
            "导入策略不等于授权交易",
            "保存后保持停派，不会授予付费权限",
        ):
            self.assertIn(
                required, html, f"missing required business/risk copy: {required}"
            )

    def test_setup_js_and_research_js_do_not_embed_internal_ports_cli_or_env_vars(self):
        setup_js = (SETUP_DIR / "setup.js").read_text(encoding="utf-8")
        research_js = (SETUP_DIR / "research.js").read_text(encoding="utf-8")

        for forbidden in (
            "sudo fertile setup --with-gateway",
            "FERTILE_ENABLE_STRATEGY_SYNC",
            "FERTILE_ENABLE_STRATEGY_PUBLISH",
            "本机 8083 端口",
            "Paper 4002、Live 4001",
            "c.marketReadOnlyPort",
            "c.executionPort",
        ):
            self.assertNotIn(
                forbidden,
                setup_js,
                f"forbidden technical detail in setup.js: {forbidden}",
            )

        self.assertNotIn("v1 历史兼容", research_js)
        self.assertIn("请连接研究目录", research_js)
        self.assertIn("请核对 Colab 账号", research_js)
        self.assertIn("操作未能完成，请刷新状态后重试", setup_js)
        self.assertIn("已保留进度，条件恢复后自动继续", setup_js)
        self.assertIn("行情通道 · ", setup_js)

    def test_ops_host_setup_doc_records_simplified_copy_boundary(self):
        doc = (REPO / "ops/host-setup.md").read_text(encoding="utf-8")
        self.assertRegex(doc, re.compile(r"文案精简|业务状态.*操作后果.*下一步"))
        self.assertIn("行情通道 · Live（只读）", doc)
        self.assertIn("已保留进度，条件恢复后自动继续", doc)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_setup_js_simplified_copy_suite(self):
        script = REPO / "tests/host_setup_simplified_copy_js_test.mjs"
        result = subprocess.run(
            ["node", str(script)],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"node test failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        self.assertIn("PASS #314", result.stdout)


if __name__ == "__main__":
    unittest.main()
