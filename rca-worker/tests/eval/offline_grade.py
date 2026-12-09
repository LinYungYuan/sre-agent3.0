"""Grade agents-cli fixture traces without initializing the cloud Eval SDK."""

import argparse
import json
from pathlib import Path

import evidence_metric
import schema_metric


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path(__file__).parent / "datasets/basic-dataset.json",
    )
    parser.add_argument(
        "--output", type=Path, default=Path("artifacts/offline-eval-results.json")
    )
    args = parser.parse_args()
    expected = {
        case["eval_case_id"]
        for case in json.loads(args.dataset.read_text(encoding="utf-8-sig"))[
            "eval_cases"
        ]
    }
    cases = json.loads(args.trace.read_text(encoding="utf-8-sig"))["eval_cases"]
    observed = [case["eval_case_id"] for case in cases]
    if set(observed) != expected or len(observed) != len(expected):
        parser.exit(1, "FAIL: trace has missing or duplicate dataset cases\n")
    results = []
    for case in cases:
        responses = case.get("responses", [])
        if not responses:
            parser.exit(1, "FAIL: trace case has no response\n")
        instance = {**case, "response": responses[0]["response"]}
        metrics = {
            "schema_correctness": schema_metric.evaluate(instance),
            "evidence_correctness": evidence_metric.evaluate(instance),
        }
        results.append({"case": case["eval_case_id"], "metrics": metrics})
        print(
            case["eval_case_id"],
            {name: value["score"] for name, value in metrics.items()},
        )
    passed = all(
        metric["score"] == 1.0
        for result in results
        for metric in result["metrics"].values()
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {
                "mode": "offline_fixture",
                "passed": passed,
                "cases": results,
                "live_model_quality_evaluated": False,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        "RESULT:",
        "PASS" if passed else "FAIL",
        "(local fixture schema/evidence checks; live model quality not evaluated)",
    )
    raise SystemExit(0 if passed else 1)


if __name__ == "__main__":
    main()
