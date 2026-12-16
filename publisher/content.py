"""Render submitted copy without changing or generating editorial content."""
from html import escape
from html.parser import HTMLParser

import markdown


def as_html(variant):
    if variant["format"] == "html":
        return variant["body"]
    return markdown.markdown(variant["body"], extensions=["tables", "fenced_code", "sane_lists", "nl2br"])


class ImageRewriter(HTMLParser):
    """Keep source markup intact outside image tags, including entities and code samples."""
    def __init__(self, resolve):
        super().__init__(convert_charrefs=False)
        self.resolve = resolve
        self.parts = []

    def start(self, tag, attrs):
        values = dict(attrs)
        if tag in {"picture", "source"} or (tag == "img" and "srcset" in values):
            raise ValueError("use one img src per frozen image")
        if tag != "img":
            self.parts.append(self.get_starttag_text())
            return
        src = values.get("data-src") or values.get("src")
        if not src:
            raise ValueError("image is missing src")
        for k in ("src", "data-src", "data-srcset"):
            values.pop(k, None)
        values["src"] = self.resolve(src)
        self.parts.append("<img" + "".join(
            f' {k}="{escape(v or "", quote=True)}"' for k, v in values.items()) + ">")

    handle_starttag = start
    handle_startendtag = start

    def handle_endtag(self, tag):
        self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        self.parts.append(data)

    def handle_entityref(self, name):
        self.parts.append(f"&{name};")

    def handle_charref(self, name):
        self.parts.append(f"&#{name};")

    def handle_comment(self, data):
        self.parts.append(f"<!--{data}-->")


def rewrite_images(html, resolve):
    parser = ImageRewriter(resolve)
    parser.feed(html)
    parser.close()
    return "".join(parser.parts)
