"""Check packaging and source constraints for the offline transfer preview."""

import re
import tomllib
import unittest
from html.parser import HTMLParser
from importlib.resources import files
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "ratatoss"
PYPROJECT = ROOT / "pyproject.toml"
IN_CHECKOUT = PYPROJECT.is_file()
STATIC = files("ratatoss").joinpath("static")
PREVIEW = STATIC.joinpath("preview")


class PreviewMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.stylesheets = []
        self.images = []
        self.ids = set()
        self.violations = []
        self.visible_text = []
        self.raw_text_element = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.add(attrs["id"])
        self.violations.extend(name for name in attrs if name == "style" or name.startswith("on"))
        if tag == "style":
            self.violations.append(tag)
        if tag in ("script", "style"):
            self.raw_text_element = tag
        if tag == "script":
            self.scripts.append(attrs.get("src"))
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.stylesheets.append(attrs.get("href"))
        if tag == "img":
            self.images.append(attrs.get("src"))

    def handle_endtag(self, tag):
        if tag == self.raw_text_element:
            self.raw_text_element = None

    def handle_data(self, data):
        if not data.strip():
            return
        if self.raw_text_element is None:
            self.visible_text.append(data.strip())
        else:
            self.violations.append(self.raw_text_element)


class TransferUITests(unittest.TestCase):
    @unittest.skipUnless(IN_CHECKOUT, "The demo files only ship in the checkout")
    def test_preview_loads_local_assets_without_inline_code(self):
        preview = PACKAGE / "static" / "preview"
        parser = PreviewMarkup()
        parser.feed((preview / "transfer.html").read_text(encoding="utf-8"))
        parser.close()
        self.assertEqual(parser.violations, [])
        self.assertIn("DEMO", parser.visible_text)
        self.assertEqual(parser.scripts, ["../transfer-ui.js", "demo-data.js"])
        self.assertEqual(parser.stylesheets, ["../theme.css", "../elements.css", "../transfer-ui.css"])
        for path in parser.scripts + parser.stylesheets:
            with self.subTest(path=path):
                self.assertTrue((preview / path).is_file())

    def test_javascript_uses_no_markup_insertion_sinks(self):
        sources = [STATIC.joinpath("transfer-ui.js"), STATIC.joinpath("transfer-flow.js")]
        if IN_CHECKOUT:
            sources.extend(PREVIEW.joinpath(name) for name in
                           ("demo-data.js", "paired-transfer-demo.js", "transfer-flow-demo.js"))
        for path in sources:
            with self.subTest(path=path.name):
                self.assertNotRegex(path.read_text(encoding="utf-8"),
                                    r"\b(?:innerHTML|insertAdjacentHTML)\b")

    def test_wheel_asset_globs_include_renderers_and_exclude_preview_files(self):
        names = {
            "index.html", "app.js", "style.css", "theme.css", "theme-init.js", "elements.css",
            "transfer-ui.js", "transfer-ui.css", "transfer-flow.js", "transfer-flow.css",
            "ratatoss-logo.webp", "ratatoss-favicon.png",
        }
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(STATIC.joinpath(name).is_file())
        if not IN_CHECKOUT:
            self.assertFalse(PREVIEW.is_dir())
            return

        config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        patterns = config["tool"]["setuptools"]["package-data"]["ratatoss"]
        assets = {path for pattern in patterns for path in PACKAGE.glob(pattern) if path.is_file()}
        source_static = PACKAGE / "static"
        self.assertTrue({source_static / name for name in names} <= assets)
        self.assertTrue(assets.isdisjoint((source_static / "preview").glob("*")))

    @unittest.skipUnless(IN_CHECKOUT, "The demo files only ship in the checkout")
    def test_synthetic_data_covers_required_cases(self):
        source = PREVIEW.joinpath("demo-data.js").read_text(encoding="utf-8")
        self.assertIn("TỔNG HỢP", source)
        cases = set(re.findall(r"^    (\w+): \{", source, re.MULTILINE))
        self.assertTrue({
            "pending", "sending", "expired", "revoked",
            "downloading", "peer_offline", "controller_offline", "waiting_source",
            "rechecking", "receipt_pending", "verified", "partial",
        } <= cases)

    @unittest.skipUnless(IN_CHECKOUT, "The demo files only ship in the checkout")
    def test_paired_demo_is_opt_in_and_does_not_call_real_endpoints(self):
        app = STATIC.joinpath("app.js").read_text(encoding="utf-8")
        fixture = PREVIEW.joinpath("paired-transfer-demo.js").read_text(encoding="utf-8")
        self.assertIn('location.pathname.endsWith("/index.html")', app)
        self.assertIn('get("demo") === "paired-transfer"', app)
        self.assertNotRegex(fixture, r"\b(?:fetch|XMLHttpRequest|WebSocket)\s*\(")
        self.assertNotIn("csrf_token", fixture)
        self.assertIn('localStorage.setItem', fixture)
        self.assertIn('crypto.subtle.digest("SHA-256"', fixture)

    def test_node_loads_shared_theme_and_keeps_live_views(self):
        parser = PreviewMarkup()
        parser.feed(STATIC.joinpath("index.html").read_text(encoding="utf-8"))
        parser.close()
        self.assertEqual(parser.violations, [])
        self.assertEqual(parser.stylesheets,
                         ["/theme.css", "/elements.css", "/transfer-ui.css", "/style.css", "/transfer-flow.css"])
        # theme-init.js comes first so the saved theme applies before the page paints.
        self.assertEqual(parser.scripts, ["/theme-init.js", "/transfer-ui.js", "/app.js"])
        self.assertEqual(parser.images, ["/ratatoss-logo.webp"])
        self.assertTrue({"tong-quan", "thiet-bi", "gui", "nhan", "tien-do", "tao-luot-gui",
                         "danh-sach-nhan", "danh-sach-tien-do"} <= parser.ids)
        self.assertNotIn("DEMO", parser.visible_text)

    def test_theme_control_is_a_switch(self):
        # UI Kit v1.2 uses a toggle switch; app.js keeps aria-checked in sync with the theme.
        markup = STATIC.joinpath("index.html").read_text(encoding="utf-8")
        control = re.search(r'<button[^>]*id="doi-giao-dien"[^>]*>', markup).group(0)
        self.assertIn('role="switch"', control)
        self.assertIn('aria-checked="false"', control)
        self.assertNotIn("aria-pressed", control)
        script = STATIC.joinpath("app.js").read_text(encoding="utf-8")
        self.assertIn('button.setAttribute("aria-checked"', script)
        elements = STATIC.joinpath("elements.css").read_text(encoding="utf-8")
        self.assertIn('[aria-checked="true"] > .rt-switch', elements)

    def test_live_transfer_flow_ships_without_synthetic_data(self):
        from ratatoss.app import ASSETS

        self.assertEqual(ASSETS["/transfer-flow.js"][0], "transfer-flow.js")
        self.assertEqual(ASSETS["/transfer-flow.css"][0], "transfer-flow.css")
        module = STATIC.joinpath("transfer-flow.js").read_text(encoding="utf-8")
        self.assertIn("export function mountTransferFlow", module)
        self.assertNotIn("DEMO-129", module)
        self.assertNotRegex(module, r"\b(?:fetch|XMLHttpRequest|WebSocket)\s*\(")
        app = STATIC.joinpath("app.js").read_text(encoding="utf-8")
        self.assertIn('import("/transfer-flow.js")', app)
        self.assertIn("flow?.update(state.jobs)", app)
        if IN_CHECKOUT:
            demo = PREVIEW.joinpath("transfer-flow-demo.js").read_text(encoding="utf-8")
            self.assertIn('from "../transfer-flow.js"', demo)

    def test_transfer_flow_diagram_scales_with_node_count(self):
        # UI Kit UI-05: node cards carry a progress bar and percentage, and the layout is computed from the
        # number of Nodes instead of a fixed A/B/C/D grid. Cards never shrink below the UI Kit 117px floor.
        module = STATIC.joinpath("transfer-flow.js").read_text(encoding="utf-8")
        style = STATIC.joinpath("transfer-flow.css").read_text(encoding="utf-8")
        self.assertNotIn("grid-template-areas", style)
        self.assertNotRegex(module, r'\["A", "B", "C", "D"\]')
        self.assertRegex(module, r"const NODE_MIN_MINI = 117;")
        self.assertIn('bar(amount.fraction, "Tiến độ " + node.name)', module)
        self.assertIn('track.setAttribute("role", "progressbar")', module)
        self.assertIn("new ResizeObserver", module)
        if IN_CHECKOUT:
            demo = PREVIEW.joinpath("transfer-flow-demo.js").read_text(encoding="utf-8")
            self.assertIn("const scaleCounts = [8, 16];", demo)
