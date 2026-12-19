"""Validate Render's static publish directory. No service or credentials required."""
import argparse
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import xml.etree.ElementTree as ET

SITE = Path(__file__).resolve().parents[1] / "public-site"
APP = "https://taffybop-api-1061605672294.asia-south1.run.app"
ROUTES = {
    "documents": "documents", "studio": "documents", "parse": "documents",
    "extract": "extract", "knowledge": "knowledge", "legacy": "legacy",
    "sign-in": "sign-in", "sign-up": "sign-up",
}
REDIRECTS = {f"{source}/index.html": f"{APP}/{target}" for source, target in ROUTES.items()}
PAGES = {"index.html", "privacy/index.html", "404.html", *REDIRECTS}
FILES = PAGES | {"icon.svg", "robots.txt", "site.css"}
MANIFEST = "site-manifest.json"


def require(valid, reason):
    if not valid:
        raise ValueError(reason)


class Page(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.ids = set()
        self.fragments = set()
        self.links = []
        self.refresh = []
        self.no_referrer = False
        self.styles = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        require(tag not in {"script", "base", "form", "iframe", "input", "object", "embed", "style"}
                and not any(key.startswith("on") or key in {"style", "srcset", "ping"} for key in attr),
                f"Unexpected active content in {self.path}")
        if "id" in attr:
            require(attr["id"] not in self.ids, f"Duplicate ID in {self.path}")
            self.ids.add(attr["id"])
        if "src" in attr:
            require(tag == "img" and attr["src"] == "/icon.svg", f"Unexpected asset in {self.path}")
        if "href" in attr:
            href = attr["href"]
            if href.startswith("#"):
                self.fragments.add(href[1:])
            elif tag == "a":
                self.links.append(href)
            elif tag == "link" and attr.get("rel") == "stylesheet":
                self.styles.append(href)
            else:
                require(tag == "link" and (attr.get("rel"), href) in {
                    ("icon", "/icon.svg"), ("canonical", "https://taffybop.io/"),
                    ("canonical", "https://taffybop.io/privacy"),
                }, f"Unexpected linked resource in {self.path}")
        if tag == "meta":
            if attr.get("http-equiv", "").lower() == "refresh":
                self.refresh.append(attr.get("content"))
            if attr.get("name") == "referrer" and attr.get("content") == "no-referrer":
                self.no_referrer = True


def validate():
    require(SITE.is_dir() and not SITE.is_symlink(), "Expected a real public-site directory")
    files = set()
    for path in SITE.rglob("*"):
        require(not path.is_symlink(), f"Symlink in public site: {path.name}")
        if not path.is_dir():
            require(path.is_file(), "Expected regular files only")
            files.add(path.relative_to(SITE).as_posix())
    require(files - {MANIFEST} == FILES, "Unexpected or missing public site files")
    for name in PAGES:
        page = Page(name)
        page.feed((SITE / name).read_text(encoding="utf-8"))
        page.close()
        require(page.no_referrer and page.fragments <= page.ids, f"Privacy or anchor issue in {name}")
        if name in REDIRECTS:
            target = REDIRECTS[name]
            require(page.refresh == [f"0;url={target}"] and page.links == [target] and not page.styles,
                    f"Unexpected destination in {name}")
            continue
        require(not page.refresh and page.styles == ["/site.css"], f"Unexpected route or style in {name}")
        if name == "index.html":
            expected = ["/", APP + "/sign-in", APP + "/sign-up", APP + "/sign-up",
                        APP + "/sign-up", "/", "/privacy", APP + "/sign-in"]
        elif name == "privacy/index.html":
            expected = ["/", "/"]
        else:
            expected = ["/", APP + "/documents"]
        require(page.links == expected, f"Wrong links in {name}")
    css = (SITE / "site.css").read_text().lower()
    require("url(" not in css and "@import" not in css, "Unexpected CSS resource")
    image = ET.parse(SITE / "icon.svg")
    require(all(item.tag.split("}")[-1] in {"svg", "rect", "path"} for item in image.iter()),
            "Unexpected favicon content")


def manifest():
    files = []
    for name in sorted(FILES):
        data = (SITE / name).read_bytes()
        files.append({"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
    return json.dumps({"schemaVersion": 1, "generatedBy": "deploy/verify-public-site.py", "files": files},
                      indent=2) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Update the manifest after intentional edits.")
    args = parser.parse_args()
    validate()
    output = manifest()
    if args.write:
        (SITE / MANIFEST).write_text(output, encoding="utf-8")
    require((SITE / MANIFEST).read_bytes() == output.encode("utf-8"), "Public site manifest mismatch")
    print(f"Verified {len(FILES)} static files. Manifest SHA-256 {hashlib.sha256(output.encode()).hexdigest()}")
