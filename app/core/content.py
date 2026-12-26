"""Reassemble visible UIA document fragments. No page fetches, scripts or clipboard reads."""

import re

_AMOUNT = r"\d+(?:[,.]\d+)*"
_PRICE = re.compile(
    rf"(?:[¥￥$€£]|人民币|USD|CNY)\s*{_AMOUNT}|{_AMOUNT}\s*(?:美元|元|港币)"
)


def extract_content(tree):
    rows = tree["nodes"]
    doc = next((row for row in rows if row["type"] == "Document"), None)
    content = {
        "title": (doc or {}).get("name") or tree["window"],
        "url": (doc or {}).get("url", ""),
        "paragraphs": [],
        "prices": [],
        "links": [],
        "images": [],
        "headings": [],
    }
    index = {n["id"]: n for n in rows}
    paragraphs = content["paragraphs"]
    previous = None
    for node in rows:
        parents = []
        ancestor = index.get(node["parent"])
        while ancestor and len(parents) < 64:
            parents.append(ancestor)
            ancestor = index.get(ancestor["parent"])
        if doc and not any(a is doc for a in parents):
            continue
        if any(n["state"]["password"] for n in (node, *parents)):
            continue
        kind = node["type"]
        name = node.get("name") or node.get("text") or ""
        url = node.get("url", "")
        if (node.get("role") == "heading" or kind == "Header") and name:
            content["headings"].append(name)
        if kind == "Image":
            associated = next(
                (p.get("url", "") for p in parents if p["type"] == "Hyperlink"), ""
            )
            content["images"].append(
                {
                    "element_id": node["id"],
                    "name": name,
                    "bounds": node["bounds"],
                    "url": url,
                    "link": associated,
                }
            )
        if kind == "Hyperlink" and url:
            content["links"].append(
                {"element_id": node["id"], "name": name, "url": url}
            )
        if not name or kind not in ("Text", "Hyperlink", "Header"):
            continue
        if any(
            p["type"] in ("Hyperlink", "Button", "Edit", "ComboBox", "Menu", "ToolBar")
            for p in parents
        ):
            continue
        # A text run can be split around inline links. Rejoin adjoining fragments,
        # while keeping columns and visually separate lines apart.
        b = node["bounds"]
        if previous:
            a = previous["bounds"]
            distance = b["x"] - (a["x"] + a["width"])
            same_line = abs(b["y"] - a["y"]) <= 4 and -3 <= distance <= 14
            same_parent = node["parent"] and node["parent"] == previous["parent"]
            wrapped = same_parent and abs(b["y"] - a["y"] - a["height"]) < 10
            # Edge gives a fragment that wraps across lines one bounding box
            # spanning the column. It overlaps its immediate inline neighbours.
            multiline = (
                same_parent
                and max(a["height"], b["height"]) > 1.4 * min(a["height"], b["height"])
                and -4 <= b["y"] - a["y"] <= a["height"] + 4
                and distance <= 14
                and b["x"] + b["width"] >= a["x"] - 14
            )
            if (same_line or wrapped or multiline) and len(paragraphs[-1]) < 3000:
                separator = (
                    " "
                    if re.search(r"[A-Za-z0-9]$", paragraphs[-1])
                    and re.match(r"[A-Za-z]", name)
                    else ""
                )
                paragraphs[-1] += separator + name
                previous = node
                continue
        paragraphs.append(name)
        previous = node
    content["prices"] = list(dict.fromkeys(_PRICE.findall("\n".join(paragraphs))))[:100]
    return content
