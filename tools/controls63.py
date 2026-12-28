"""One 7 + 5 = 12 sequence and one isolated Edge counter over loopback WSS."""

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from tools import bench62


def addition(page, desktop, record):
    from tools.bench62_controls import box, calc_result, click, dispatch, node, tree

    def digits(nodes):
        return "".join(ch for ch in calc_result(nodes)["name"] if ch.isdecimal())

    sequence = (
        ("seven", ("七", "Seven", "7"), "7"),
        ("plus", ("加", "加号", "Plus", "Add", "+", "加上"), "7"),
        ("five", ("五", "Five", "5"), "5"),
        ("equals", ("等于", "等号", "Equals", "Equal", "="), "12"),
    )
    for index, (label, names, expected) in enumerate(sequence):
        nodes = tree(page)
        if digits(nodes) != ("0" if index == 0 else sequence[index - 1][2]):
            raise RuntimeError("Unexpected prior result")
        btn = node(nodes, *names)
        if not btn["state"]["enabled"]:
            raise RuntimeError("Calculator control unavailable")
        x, y, w, h = box(calc_result(nodes)["bounds"])
        left, top, right, _ = desktop.verify().rect
        # Include the expression line. Plus changes it but keeps the number.
        bx = max(left + 15, x - 210)
        by = max(top + 40, y - 100)
        region = [bx, by, min(right - 8, x + w + 8) - bx, y + h - by]
        if label == "five":
            action = {"type": "key", "keys": ["5"]}
        elif label == "equals" and "invoke" in btn["actions"]:
            action = {"type": "element", "element_id": btn["id"], "action": "invoke"}
        else:
            action = click(btn)
        result = dispatch(
            page, desktop, record, action, region, optional_timing=label == "plus"
        )
        result["step"] = label
        after = tree(page)
        result["verified"] = digits(after) == expected
        if label == "plus":
            result["expression_updated"] = any(
                ("+" in n["name"] or "加" in n["name"] or "plus" in n["name"].lower())
                and "7" in n["name"]
                for n in after
            )
        if not result["verified"]:
            raise AssertionError("Unexpected calculator result")
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=("61", "63"), required=True)
    parser.add_argument("--real", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--cases",
        nargs="+",
        choices=("calculator", "edge"),
        default=["calculator", "edge"],
    )
    args = parser.parse_args()
    report = {"utc": datetime.now(UTC).isoformat(), "version": args.version, "runs": []}
    with bench62.implementation("61" if args.version == "61" else "62"):
        from unittest.mock import patch

        from playwright.sync_api import sync_playwright

        from tools import bench62_controls as control

        with sync_playwright() as pw, patch.object(control, "digits", addition):
            for case in args.cases:
                row = {"stage": case}
                try:
                    control.run_app(args, case, pw, row, bench62)
                except Exception as exc:  # noqa: BLE001 - no app data or URL
                    row.update(failure=type(exc).__name__, passed=False)
                    tb = exc.__traceback__
                    while tb:
                        src = Path(tb.tb_frame.f_code.co_filename)
                        if src.name in (
                            "controls63.py",
                            "bench62_controls.py",
                            "target_lab.py",
                        ):
                            row["line"] = f"{src.name} {tb.tb_lineno}"
                        tb = tb.tb_next
                report["runs"].append(row)
                args.out.write_text(
                    json.dumps(report, indent=2) + "\n", encoding="utf8"
                )
                print(
                    case,
                    row.get("passed"),
                    row.get("failure"),
                    row.get("line"),
                    flush=True,
                )
                if (
                    not row.get("passed")
                    and row.get("actions")
                    and row["actions"][-1]["status"] == "unknown"
                ):
                    break
                time.sleep(0.35)
    if not all(r.get("passed") for r in report["runs"]):
        sys.exit(1)


if __name__ == "__main__":
    main()
