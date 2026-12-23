"""Opt-in live CLI test. Uses public fixtures and charges the configured Codex account.

python -B -X utf8 -m tests.web_search_acceptance --output test-artifacts/web-search-live
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from tests.test_dependency_web import INDEX, WebFixture, cli, coordination, flow, review_web, workspace

CASES = ("safe", "regression", "nuget", "transitive", "usage", "private", "offline")


def fixture(test, case):
    if case == "nuget":
        def project(version):
            return ('<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>'
                    '<ItemGroup><PackageReference Include="Newtonsoft.Json" Version="' + version +
                    '"/></ItemGroup></Project>')
        config = ('<configuration><packageSources><clear/><add key="nuget.org" '
                  'value="https://api.nuget.org/v3/index.json"/></packageSources></configuration>')
        return test.begin({"Example.csproj": project("13.0.2"), "NuGet.Config": config},
                          {"Example.csproj": project("13.0.3")})
    if case == "transitive":
        def lock(version):
            return json.dumps({"lockfileVersion": 3, "packages": {
                "": {"dependencies": {"driver": "1.0.0"}},
                "node_modules/driver": {"version": "1.0.0", "dependencies": {"axios": "^1.7.0"}},
                "node_modules/axios": {"version": version, "resolved":
                    f"https://registry.npmjs.org/axios/-/axios-{version}.tgz"}}})
        return test.begin({"package.json": '{"dependencies":{"driver":"1.0.0"}}',
                           "package-lock.json": lock("1.7.8")}, {"package-lock.json": lock("1.7.9")})
    if case == "private":
        index = "--index-url https://packages.internal/simple\n"
        return test.begin({"requirements.txt": index + "internal-fixture==1.0.0\n"},
                          {"requirements.txt": index + "internal-fixture==1.1.0\n"})
    if case == "usage":
        return test.begin({"requirements.txt": INDEX + "httpx==0.28.0\n"}, {"app.py": "import httpx\n"})
    if case in ("safe", "regression"):
        starlette = "0.37.2" if case == "safe" else "0.36.3"
        def pins(version):
            return INDEX + f"httpx=={version}\nstarlette=={starlette}\n"
        return test.begin({"requirements.txt": pins("0.27.2"),
                           "app.py": "import httpx\nfrom starlette.applications import Starlette\napp = Starlette()\n",
                           "test_app.py": "from starlette.testclient import TestClient\nfrom app import app\n"
                                          "def test_client():\n    with TestClient(app):\n        pass\n",
                           ".github/workflows/test.yml": "jobs:\n  test:\n    steps:\n"
                               "      - run: python -m pip install -r requirements.txt pytest\n"
                               "      - run: python -m pytest\n"},
                          {"requirements.txt": pins("0.28.0")})
    return test.begin(offline=case == "offline")


def observe(raw):
    events = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        item = event.get("item", {})
        if event.get("type") != "item.completed" or item.get("type") != "web_search":
            continue
        action = item.get("action", {})
        results = item.get("results") or []
        events.append({"type": "item.completed", "item_type": "web_search",
                       "id": item.get("call_id") or item["id"], "action": action["type"],
                       "queries": action.get("queries") or ([action["query"]] if action.get("query") else []),
                       "result_count": len(results),
                       "urls": [cli.canonical_url(r.get("url")) for r in results
                                if action["type"] != "search" and r.get("type") == "text_result"
                                and not cli.ERROR_PAGE.search(str(r.get("title", "")))]})
    return events


def exercise(test, case, out, result):
    calls = result["calls"]
    result["plan"] = fixture(test, case)
    test.assertFalse(calls)
    test.run_seed()
    if case == "usage":
        test.assertFalse(calls)
        item = {"change_id": "CH-0001", "line": 1, "path": "requirements.txt", "ecosystem": "python",
                "package": "httpx", "version": "0.28.0"}
        step = flow.step(test.runtime, test.request, [{"id": "use", "op": "dependency-web-search", "items": [item]}])
        test.assertTrue(step["complete"], step.get("error"))
    previous = len(calls)
    test.run_seed()
    test.assertEqual(previous, len(calls))
    manifest = workspace.load(test.context)
    view, _ = review_web.prepare(test.context, manifest, {})
    rows = view.get("web_search_evidence", [])
    result.update(request_id=test.request, policy=manifest["review_policy"]["version"], evidence=rows,
                  summary=review_web.summary(rows), repeat_calls=len(calls) - previous)
    if case in ("private", "offline"):
        test.assertTrue(manifest["dependency_candidates"])
        test.assertFalse(calls)
        test.assertFalse(result["summary"]["required"])
        return
    expected = 1 if case == "usage" else 2
    test.assertEqual(expected, result["summary"]["required"])
    test.assertEqual(expected, result["summary"]["verified"])
    for row in rows:
        attempt = row["attempts"][-1]
        test.assertTrue(any(
            search["id"] == q["event_id"] and search["action"] == "search" and search["result_count"]
            and q["query"] in search["queries"] and page["action"] in ("open_page", "find_in_page")
            and page["id"] == p["event_id"] and p["url"] in page["urls"]
            for q in attempt["queries"] for p in attempt["pages"] for c in calls
            for i, search in enumerate(c["events"]) for page in c["events"][i+1:]))
    if case in ("safe", "nuget"):
        draft = test.reviewed() if case == "safe" else test.draft(test.context, test.manifest)
        if case == "safe":
            row = draft["dependency_reviews"][0]
            row["reason"] = "驗收夾具使用 Starlette 0.37.2 的 TestClient，保留固定版本和呼叫位置。"
            row["assessment"].update(trigger="TestClient(app)", usage_evidence=[test.ref("test_app.py", 4)])
            for source in row["assessment"]["sources"]:
                source["scope"] = "HTTPX 更新與 Starlette TestClient 呼叫"
        coordination.atomic(test.context / "draft.json", draft)
        checked, code = flow.check(test.runtime, test.request)
        test.assertEqual(0 if case == "safe" else 3, code, checked.get("errors"))
        published, code = flow.finish(test.runtime, test.request)
        test.assertEqual(0, code, published)
        outcome = flow.status(test.runtime, test.request)["review_outcome"]
        summary = flow.status(test.runtime, test.request, summary=True)["review_outcome"]
        test.assertEqual(outcome["dependency_summary"], summary["dependency_summary"])
        test.assertEqual(rows, outcome["web_search_evidence"])
        test.assertEqual(coordination.digest(rows), outcome["web_search_sha256"])
        test.assertEqual(case == "safe", outcome["review_complete"])
        test.assertEqual(expected, outcome["dependency_summary"]["web_search"]["verified"])
        result["publication"] = {key: outcome[key] for key in ("review_complete", "pending_confirmation_count",
                                                                "recommendation", "web_search_sha256")}
        shutil.copyfile(published["report_path"], out / (case + ".md"))


def run(case, output):
    invoke = cli._invoke
    result = {"case": case, "at": datetime.now(timezone.utc).isoformat(), "calls": [], "passed": False}
    test = WebFixture()

    def trace(targets):
        call = {"at": datetime.now(timezone.utc).isoformat(), "events": []}
        result["calls"].append(call)
        if case in ("private", "offline"):
            raise AssertionError("unexpected outgoing CLI invocation")
        raw = invoke(targets)
        call.update(stdout_sha256=hashlib.sha256(raw).hexdigest(), events=observe(raw))
        return raw

    try:
        test.setUp()
        cli._invoke = trace
        exercise(test, case, output, result)
        result["passed"] = True
    except Exception as exc:
        result["failure"] = f"{type(exc).__name__}: {exc}"[:400]
    finally:
        cli._invoke = invoke
        test.doCleanups()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    args.output.mkdir(exist_ok=True, parents=True)
    version = subprocess.check_output([cli._executable(), "--version"], text=True).strip()
    summary = {"cli": version, "cases": []}
    for case in args.case or CASES:
        result = run(case, args.output)
        summary["cases"].append(result)
        (args.output / "results.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(case, len(result["calls"]), result.get("summary"), result.get("failure", "PASS"), flush=True)
    return int(not all(r["passed"] for r in summary["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
