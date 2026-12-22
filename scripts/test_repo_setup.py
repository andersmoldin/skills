#!/usr/bin/env python3
"""Tests for github-repo-setup's repo-setup.sh: audit on an advisory repo (private on GitHub Free) and the
Actions policy that public repos need for pr-review. GitHub is faked (fakegh.py).
Run: python3 -m unittest discover -s scripts"""
import json
import pathlib
import subprocess
import unittest

from fakegh import FakeGh

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "github" / "github-repo-setup" / "scripts" / "repo-setup.sh"
REPO = "o/r"


def advisory_repo() -> dict:
    """An advisory repo whose settings and files are what the skill sets up."""
    return {"api": {
        f"GET repos/{REPO}": {"body": {
            "visibility": "private", "default_branch": "main", "allow_squash_merge": True, "allow_merge_commit": False,
            "allow_rebase_merge": False, "allow_auto_merge": False, "delete_branch_on_merge": True,
            "squash_merge_commit_title": "PR_TITLE", "squash_merge_commit_message": "PR_BODY"}},
        f"GET repos/{REPO}/rulesets": {"status": 403, "body": {
            "message": "Upgrade to GitHub Pro or make this repository public to enable this feature."}},
        f"GET repos/{REPO}/actions/permissions/workflow": {"body": {
            "default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}},
        f"GET repos/{REPO}/actions/permissions": {"body": {"enabled": True, "sha_pinning_required": True}},
        f"GET repos/{REPO}/labels/needs-captain": {"body": {"name": "needs-captain"}},
        f"GET repos/{REPO}/contents/.github/workflows?ref=main": {"body": []},
        f"GET repos/{REPO}/contents/*": {"body": {"type": "file"}},
    }}


LIST_POLICIES = f"GET repos/{REPO}/actions/policies?per_page=100&has_parents=false"
CREATE_POLICY = f"POST repos/{REPO}/actions/policies"
# Same content as the policy created by hand in the other repos, which has a different name; the name here is the template's.
POLICY = {
    "name": "pr-review: allow pull_request_target",
    "enforcement": "active",
    "conditions": {"workflow_path": {"include": [".github/workflows/pr-review.yml"], "exclude": []}},
    "rules": [{"type": "restrict_action_events",
               "parameters": {"allowed_events": ["pull_request_target", "issue_comment"]}}],
}


def public_repo(*policies: dict) -> dict:
    """A public repo that accepts every write and already has these Actions policies."""
    api = {
        f"GET repos/{REPO}": {"body": {"visibility": "public", "default_branch": "main"}},
        f"GET repos/{REPO}/labels/needs-captain": {"body": {"name": "needs-captain"}},
        f"GET repos/{REPO}/environments/pr-review/deployment-branch-policies": {
            "body": {"branch_policies": [{"name": "main"}]}},
        f"GET repos/{REPO}/rulesets": {"body": []},
        # The list carries no conditions or rules; only the single policy does.
        LIST_POLICIES: {"body": {"total_count": len(policies), "policies": [
            {"id": i, "name": p["name"], "enforcement": p["enforcement"]} for i, p in enumerate(policies, 1)]}},
        CREATE_POLICY: {"status": 201, "body": {"id": 99}},
        "PATCH *": {}, "PUT *": {}, "POST *": {},
    }
    for i, p in enumerate(policies, 1):
        api[f"GET repos/{REPO}/actions/policies/{i}"] = {"body": {"id": i, "source_type": "Repository", **p}}
    return {"api": api}


class RepoSetup(unittest.TestCase):
    def run_script(self, command: str, scenario: dict) -> subprocess.CompletedProcess:
        self.gh = FakeGh(scenario)
        self.addCleanup(self.gh.cleanup)
        return subprocess.run(["bash", str(SCRIPT), command, REPO, "--checks", "ci,pr-title"],
                              env=self.gh.env, capture_output=True, text=True)

    def policy_calls(self) -> list[list[str]]:
        return [c for c in self.gh.calls() if any("actions/policies" in a for a in c)]


class ApplyActionsPolicy(RepoSetup):
    def test_a_public_repo_without_the_policy_gets_it(self):
        result = self.run_script("apply", public_repo())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.gh.bodies(CREATE_POLICY), [POLICY])

    def test_an_equivalent_policy_is_not_duplicated_whatever_its_name_and_order(self):
        by_hand = json.loads(json.dumps(POLICY))
        by_hand["name"] = "added by hand"
        by_hand["rules"][0]["parameters"]["allowed_events"].reverse()
        result = self.run_script("apply", public_repo(by_hand))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.gh.bodies(CREATE_POLICY), [])
        self.assertIn("ok   Actions policy", result.stdout)

    def test_a_policy_with_our_name_and_other_content_is_reported_and_left_alone(self):
        for change in ({"enforcement": "disabled"},
                       {"conditions": {"workflow_path": {"include": ["~ALL"], "exclude": []}}}):
            with self.subTest(change=change):
                result = self.run_script("apply", public_repo({**POLICY, **change}))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("has other content, not overwritten", result.stderr)
                self.assertIn(json.dumps(change, separators=(",", ":"))[1:-1], result.stderr)
                self.assertIn("FAILED: Actions policy for pr-review", result.stderr)
                self.assertEqual([c for c in self.policy_calls() if "-X" in c], [])

    def test_a_failed_call_shows_githubs_response_and_the_rest_is_still_applied(self):
        refusal = {"status": 422, "body": {"message": "Validation failed", "errors": ["no such event"]}}
        for call, creates in ((LIST_POLICIES, 0), (f"GET repos/{REPO}/actions/policies/1", 0), (CREATE_POLICY, 1)):
            with self.subTest(call=call):
                scenario = public_repo(*([] if creates else [POLICY]))
                scenario["api"][call] = refusal
                result = self.run_script("apply", scenario)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("no such event", result.stderr)
                self.assertIn("FAILED: Actions policy for pr-review", result.stderr)
                self.assertIn("ok   ruleset created", result.stdout)
                self.assertEqual(len(self.gh.bodies(CREATE_POLICY)), creates)

    def test_an_unreadable_visibility_stops_before_anything_is_changed(self):
        scenario = public_repo()
        readable = scenario["api"][f"GET repos/{REPO}"]
        # level reads it first; the next read fails
        scenario["api"][f"GET repos/{REPO}"] = [readable, {"status": 502, "body": {"message": "Bad Gateway"}}]
        result = self.run_script("apply", scenario)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Bad Gateway", result.stderr)
        self.assertEqual([c for c in self.gh.calls() if "-X" in c], [])

    def test_private_and_internal_repos_get_no_policy(self):
        for visibility in ("private", "internal"):
            with self.subTest(visibility=visibility):
                scenario = public_repo()
                scenario["api"][f"GET repos/{REPO}"]["body"]["visibility"] = visibility
                result = self.run_script("apply", scenario)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.policy_calls(), [])


class PublicAudit(RepoSetup):
    """Only the policy lines: the rest of this repo is deliberately bare."""

    def audit(self, *policies: dict, override: dict | None = None) -> subprocess.CompletedProcess:
        scenario = public_repo(*policies)
        scenario["api"].update({
            f"GET repos/{REPO}/actions/permissions/workflow": {"body": {}},
            f"GET repos/{REPO}/actions/permissions": {"body": {}},
            f"GET repos/{REPO}/actions/secrets": {"body": {"secrets": []}},
            f"GET repos/{REPO}/contents/.github/workflows?ref=main": {"body": []},
            f"GET repos/{REPO}/contents/*": {"body": {"type": "file"}},
            **(override or {}),
        })
        return self.run_script("audit", scenario)

    def test_flags_a_missing_policy_and_creates_nothing(self):
        result = self.audit()
        self.assertIn("DRIFT: Actions policy for pr-review missing", result.stdout, result.stderr)
        self.assertEqual(self.gh.bodies(CREATE_POLICY), [])

    def test_accepts_the_policy(self):
        result = self.audit(POLICY)
        self.assertIn("DRIFT: ruleset", result.stdout, result.stderr)  # the audit ran to its report
        self.assertNotIn("Actions policy", result.stdout)

    def test_flags_a_policy_with_our_name_and_other_content(self):
        result = self.audit({**POLICY, "enforcement": "disabled"})
        self.assertIn("DRIFT: Actions policy with our name differs", result.stdout, result.stderr)
        self.assertIn('"enforcement":"disabled"', result.stdout)

    def test_flags_policies_it_cannot_read(self):
        result = self.audit(override={LIST_POLICIES: {"status": 500, "body": {"message": "Server Error"}}})
        self.assertEqual(result.returncode, 1)
        self.assertIn("DRIFT: cannot read Actions policies", result.stdout, result.stderr)
        self.assertIn("Server Error", result.stdout)


class AdvisoryAudit(RepoSetup):
    def audit(self, scenario: dict) -> subprocess.CompletedProcess:
        return self.run_script("audit", scenario)

    def test_a_repo_set_up_as_the_skill_says_has_no_drift(self):
        result = self.audit(advisory_repo())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("main not protected (advisory)", result.stdout)
        self.assertIn("no drift", result.stdout)

    def test_flags_auto_merge_turned_on(self):
        scenario = advisory_repo()
        scenario["api"][f"GET repos/{REPO}"]["body"]["allow_auto_merge"] = True
        result = self.audit(scenario)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DRIFT: merge settings", result.stdout)
        self.assertIn('"allow_auto_merge":true', result.stdout)

    def test_flags_a_missing_merge_script(self):
        scenario = advisory_repo()
        scenario["api"][f"GET repos/{REPO}/contents/.github/pr-review/merge.sh?ref=main"] = {
            "status": 404, "body": {"message": "Not Found"}}
        result = self.audit(scenario)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("file missing: .github/pr-review/merge.sh", result.stdout)


if __name__ == "__main__":
    unittest.main()
